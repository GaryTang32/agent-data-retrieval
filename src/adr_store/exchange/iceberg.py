"""Exports to Apache Iceberg: `TARGET/catalog.db`, a catalog in SQLite with the namespace `adr`, and
the tables in `TARGET/data/`.

**A moved copy.** Every file of an Iceberg table names the next by its full path. The catalog notes
where `data/` was when it was written (the property `location` of the namespace), and the import
takes that part of each path for the `data/` it has now (`_here`). Other programs have no such
option, so for them an Iceberg export is for use where it was written.

**A copy from elsewhere is not trusted.** A path that is not under the noted `data/` is refused,
whatever it names. The catalog is read with SQLite, read-only, and the tables with a file reader of
ours: pyiceberg would take the class of the reader, and where its files are, from the properties of
the table."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from adr_store.exchange.backend import Backend, batches, library, one_export_row, write_step
from adr_store.exchange.folder import (
    FOREIGN,
    Folder,
    from_arrow,
    opened,
    schema,
    to_arrow,
)
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table

CATALOG, SPACE = "catalog.db", "adr"


class _Writer:
    def __init__(self, where: str):
        sql, engine = library("pyiceberg.catalog.sql"), library("sqlalchemy")
        self.catalog: Any = None
        self.folder = Folder(where, CATALOG)
        try:
            write_step("make the catalog")
            # paths, not `file:` addresses: in those `#` and `?` end the path
            self.catalog = sql.SqlCatalog(SPACE, uri=engine.URL.create(
                "sqlite", database=str(self.folder.path / CATALOG)))
            self.catalog.create_namespace(SPACE, {"location": str(self.folder.data)})
        except BaseException:
            self.abort()
            raise

    def write(self, table: Table, rows: Iterable[Row]) -> int:
        write_step(f"make the table {table.name}")
        made, n = self.catalog.create_table((SPACE, table.name), schema(table)), 0
        with made.transaction() as all_:        # one version of the table, whatever its size
            for batch in batches(rows):
                write_step(f"write rows of {table.name} from {n}")
                all_.append(to_arrow(table, batch))
                n += len(batch)
            if n:
                write_step(f"commit the table {table.name}")
        return n

    def finish(self, export: Row) -> None:
        self.write(TABLES["export"], [export])
        self.catalog.close()

    def abort(self) -> None:
        if self.catalog is not None:
            self.catalog.close()
        self.folder.remove()


def _here(location: str, written_at: str, data: Path) -> str:
    """The path that a file of the export has now. Segments are compared, so neither `..` nor a
    directory whose name only begins like the noted one leads out."""
    root, path = written_at.split("/"), location.split("/")
    rest = path[len(root):]
    if len(root) < 2 or path[:len(root)] != root or not rest or any(
            p in ("", ".", "..") or "\0" in p for p in rest):
        raise ExchangeError(f"the export names a file outside itself: {location[:200]!r}; it is "
                            f"not read")
    return str(data.joinpath(*rest))


def _files(written_at: str, data: Path) -> Any:
    """The file reader of pyiceberg for files of this export only."""
    base = library("pyiceberg.io.pyarrow").PyArrowFileIO

    class Files(base):
        def new_input(self, location: str) -> Any:
            return super().new_input(_here(location, written_at, data))

        def new_output(self, location: str) -> Any:
            raise ExchangeError("an export is not written to while it is read")

        delete = new_output
    return Files()


class _Reader:
    def __init__(self, where: str):
        for name in ("pyiceberg.table", "pyiceberg.io.pyarrow", "sqlalchemy"):
            library(name)
        self.path = opened(where, CATALOG)
        try:
            con = sqlite3.connect((self.path / CATALOG).as_uri() + "?mode=ro", uri=True)
            try:
                tables = con.execute("SELECT table_name, metadata_location FROM iceberg_tables "
                                     "WHERE table_namespace = ?", (SPACE,)).fetchall()
                places = con.execute("SELECT property_value FROM iceberg_namespace_properties "
                                     "WHERE namespace = ? AND property_key = 'location'",
                                     (SPACE,)).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:
            raise ExchangeError(f"{self.path / CATALOG} is no catalog of Iceberg that can be read: "
                                f"{e}") from e
        self.tables = dict(tables)
        if len(self.tables) != len(tables) or len(places) != 1:
            raise ExchangeError(f"{self.path / CATALOG} names a table twice, or not the one place "
                                f"where the export was written, {FOREIGN}")
        if not all(isinstance(x, str) for row in (*tables, *places) for x in row):
            raise ExchangeError(f"{self.path / CATALOG} is damaged: a name or path in it is no "
                                f"text")
        self.files = _files(places[0][0], self.path / "data")

    def export_row(self) -> Row:
        if "export" not in self.tables:
            raise ExchangeError(f"{self.path} holds no finished export: it has no table `export`, "
                                f"which is written last")
        return one_export_row(str(self.path), self.rows(TABLES["export"]))

    def rows(self, table: Table) -> Iterator[Row]:
        if table.name not in self.tables:
            raise ExchangeError(f"{table.name}: the export has no such table")
        # imported here and not through `library`, which `__init__` asked already
        from pyiceberg.catalog.noop import NoopCatalog
        from pyiceberg.expressions import AlwaysTrue
        from pyiceberg.io.pyarrow import ArrowScan
        from pyiceberg.manifest import FileFormat
        from pyiceberg.serializers import FromInputFile
        from pyiceberg.table import StaticTable

        location = self.tables[table.name]
        metadata = FromInputFile.table_metadata(self.files.new_input(location))
        scan = StaticTable((SPACE, table.name), metadata, location, self.files,
                           NoopCatalog(SPACE)).scan()
        read = ArrowScan(metadata, self.files, scan.projection(), AlwaysTrue())
        for task in scan.plan_files():
            if task.delete_files or task.file.file_format != FileFormat.PARQUET:
                raise ExchangeError(f"{table.name}: has deleted rows or a file that is not "
                                    f"Parquet, {FOREIGN}")
            for batch in read.to_record_batches([task]):    # one file in memory, not all
                yield from from_arrow(batch)

    def close(self) -> None:
        """Nothing is open between two calls."""


BACKEND = Backend("iceberg", False, _Writer, _Reader, is_folder=True)
