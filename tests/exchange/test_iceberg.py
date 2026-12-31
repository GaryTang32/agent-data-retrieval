"""Exports to Iceberg: the shared set, and what a copy from elsewhere could do."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from adr_store.exchange.model import TABLES, Row, Table
from adr_store.exchange.run import import_store
from tests.exchange import backend_suite as bs
from tests.exchange import fixtures as fx

bs.needs("pyiceberg", "sqlalchemy")
import pyarrow as pa  # noqa: E402
from pyiceberg.catalog.sql import SqlCatalog  # noqa: E402
from pyiceberg.io.pyarrow import PyArrowFileIO  # noqa: E402
from pyiceberg.manifest import DataFile  # noqa: E402
from pyiceberg.table import DataScan  # noqa: E402

stores, copied = fx.stores, fx.copied
TYPES = {"text": "string", "int": "long", "float": "double", "bool": "boolean", "date": "date",
         "json": "string", "bytes": "binary"}


class Moved(PyArrowFileIO):
    """Reads and writes a copy as if it were still where it was written: `from` and `to`."""

    def _here(self, location: str) -> str:
        return location.replace(self.properties["from"], self.properties["to"], 1)

    def new_input(self, location: str) -> Any:
        return super().new_input(self._here(location))

    def new_output(self, location: str) -> Any:
        file = super().new_output(self._here(location))
        file._location = location       # what the next file names it by
        return file


def _sql(target: str, statement: str, *values) -> list[tuple]:
    con = sqlite3.connect(f"{target}/catalog.db")
    try:
        got = con.execute(statement, values).fetchall()
        con.commit()
        return got
    finally:
        con.close()


def _written_at(target: str) -> str:
    [(location,)] = _sql(target, "SELECT property_value FROM iceberg_namespace_properties WHERE "
                                 "property_key = 'location'")
    return location


@contextmanager
def _table(target: str, name: str) -> Iterator[Any]:
    """The table of a copy, opened to write as any user of pyiceberg can."""
    cat = SqlCatalog("adr", uri=f"sqlite:///{target}/catalog.db", **{
        "py-io-impl": f"{__name__}.Moved", "from": _written_at(target), "to": f"{target}/data"})
    try:
        yield cat.load_table(("adr", name))
    finally:
        cat.close()


def _metadata(target: str, table: str) -> Path:
    """The metadata file in use of the table."""
    [(location,)] = _sql(target, "SELECT metadata_location FROM iceberg_tables WHERE table_name = "
                                 "?", table)
    return Path(target) / "data" / table / "metadata" / Path(location).name


class TestIceberg(bs.FolderSuite):
    name = "iceberg"
    libraries = ("pyiceberg", "pyarrow", "sqlalchemy")
    kills_each_import_step = True
    catalog = "catalog.db"

    def change(self, target: str, table: Table, rows: list[Row], old: Row | None, new: Row | None
               ) -> None:
        rows = [r for r in rows if r is not old] + ([] if new is None else [new])
        with _table(target, table.name) as t:
            schema = t.schema().as_arrow()
            t.overwrite(pa.table([
                pa.array([r[f.name] for r in rows],
                         pa.string() if f.type == pa.date32() else f.type).cast(f.type)
                for f in schema], schema=schema))

    def test_the_columns_have_the_types_of_the_format(self, exported):
        """Read at the place it was written at, with no option of ours."""
        cat = SqlCatalog("adr", uri=f"sqlite:///{exported('folder')[0]}/catalog.db")
        try:
            for t in TABLES.values():
                got = cat.load_table(("adr", t.name)).schema().fields
                assert [(f.name, str(f.field_type), f.required) for f in got] == [
                    (c.name, TYPES[c.type], not c.null) for c in t.columns]
            assert cat.load_table("adr.documents").scan().to_arrow().num_rows == 2
        finally:
            cat.close()

    @pytest.mark.parametrize("where", ["{away}/secret", "{root}/../secret", "{root}/x/../../secret",
                                       "{root}2/secret", "{root}/./secret", "file://{root}/secret",
                                       "s3://bucket/secret", "secret", "{root}", ""])
    @pytest.mark.parametrize("what", ["metadata", "manifest list", "data file"])
    def test_a_file_elsewhere_is_never_read(self, what, where, exported, target, tmp_path,
                                            monkeypatch):
        """A hostile copy must not make the import read other files of the machine."""
        place = self.copy(exported, "folder", target)
        path = where.format(away=Path(place).parent, root=_written_at(place))
        if what == "metadata":
            _sql(place, "UPDATE iceberg_tables SET metadata_location = ?", path)
        elif what == "manifest list":
            file = _metadata(place, "store_files")
            data = json.loads(file.read_text())
            data["snapshots"][-1]["manifest-list"] = path
            file.write_text(json.dumps(data))
        else:
            monkeypatch.setattr(DataFile, "file_path", property(lambda self: path))
        self.refused(place, tmp_path, "outside|no metadata")

    def test_a_copy_does_not_choose_the_code_that_reads_it(self, exported, target, tmp_path):
        """pyiceberg loads the class that a table's own properties name."""
        place = self.copy(exported, "folder", target)
        for t in ("export", "identity", "store_files"):
            file = _metadata(place, t)
            data = json.loads(file.read_text())
            data["properties"] = {"py-io-impl": f"{__name__}.Trap", "DEFAULT_SCHEME": "s3"}
            file.write_text(json.dumps(data))
        import_store("iceberg", place, tmp_path / "new")
        assert not Trap.used

    def test_deleted_rows_are_refused(self, exported, target, tmp_path, monkeypatch):
        """By a delete file, which another program can add: adr does not write one."""
        place = self.copy(exported, "folder", target)
        plan = DataScan.plan_files

        def with_deletes(self):
            tasks = list(plan(self))
            for task in tasks:
                task.delete_files = {"a delete file"}
            return tasks
        monkeypatch.setattr(DataScan, "plan_files", with_deletes)
        self.refused(place, tmp_path, "adr does not write")

    def test_a_table_that_is_listed_twice_is_refused(self, exported, target, tmp_path):
        place = self.copy(exported, "folder", target)
        _sql(place, "INSERT INTO iceberg_tables SELECT 'other', table_namespace, table_name, "
                    "metadata_location, NULL, 'TABLE' FROM iceberg_tables WHERE table_name = "
                    "'units'")
        self.refused(place, tmp_path, "adr does not write")


class Trap(PyArrowFileIO):
    used = False

    def __init__(self, *args, **kwargs):
        type(self).used = True
        super().__init__(*args, **kwargs)
