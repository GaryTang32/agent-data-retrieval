"""Exports to DuckLake: the shared set, and what a copy from elsewhere could do."""

from __future__ import annotations

from pathlib import Path

import pytest

from adr_store.exchange import backend as frame
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table
from tests.exchange import backend_suite as bs
from tests.exchange import fixtures as fx

bs.needs("duckdb")
import duckdb  # noqa: E402

stores, copied = fx.stores, fx.copied
TYPES = {"text": "VARCHAR", "int": "BIGINT", "float": "DOUBLE", "bool": "BOOLEAN", "date": "DATE",
         "json": "VARCHAR", "bytes": "BLOB"}


def _quoted(text: str, mark: str = "'") -> str:
    return mark + text.replace(mark, mark * 2) + mark


def _lake(target: str) -> duckdb.DuckDBPyConnection:
    """The export opened to write, as any DuckDB user can."""
    con = duckdb.connect()
    con.execute("LOAD ducklake")
    con.execute(f"ATTACH {_quoted(f'ducklake:{target}/catalog.ducklake')} AS lake (DATA_PATH "
                f"{_quoted(f'{target}/data')}, OVERRIDE_DATA_PATH true, DATA_INLINING_ROW_LIMIT 0)")
    return con


def _catalog(target: str, *statements: str) -> None:
    """Change the catalog itself, which is a DuckDB file."""
    with duckdb.connect(f"{target}/catalog.ducklake") as con:
        for s in statements:
            con.execute(s)


try:
    with duckdb.connect() as _con:
        _con.execute("LOAD ducklake")
except duckdb.Error:
    bs.lacking("DuckDB's extension ducklake")


class TestDuckLake(bs.FolderSuite):
    name = "ducklake"
    libraries = ("duckdb", "pyarrow")
    catalog = "catalog.ducklake"

    def change(self, target: str, table: Table, rows: list[Row], old: Row | None, new: Row | None
               ) -> None:
        name = f"lake.{_quoted(table.name, chr(34))}"
        with _lake(target) as con:      # a new table: DELETE would leave a delete file
            where = " AND ".join(f"{_quoted(k, chr(34))} = ?" for k in table.key)
            con.execute(f"CREATE TEMP TABLE kept AS FROM {name}")
            if old is not None:
                con.execute(f"DELETE FROM kept WHERE {where}", [old[k] for k in table.key])
            if new is not None:
                con.execute(f"INSERT INTO kept VALUES ({', '.join('?' for _ in table.columns)})",
                            [new[c.name] for c in table.columns])
            con.execute(f"CREATE OR REPLACE TABLE {name} AS FROM kept")

    def test_the_columns_have_the_types_of_the_format(self, exported):
        with _lake(exported("folder")[0]) as con:
            for t in TABLES.values():
                got = con.execute(f"DESCRIBE lake.{_quoted(t.name, chr(34))}").fetchall()
                assert [(n, x) for n, x, *_ in got] == [(c.name, TYPES[c.type]) for c in t.columns]

    def test_every_row_is_in_a_data_file(self, exported):
        """None in the catalog, where DuckLake puts small inserts when it may."""
        with duckdb.connect(f"{exported('gov')[0]}/catalog.ducklake", read_only=True) as con:
            assert con.execute("SELECT count(*) FROM ducklake_inlined_data_tables").fetchone() == (
                0,)

    @pytest.mark.parametrize("change", [
        "UPDATE ducklake_data_file SET path = '{secret}', path_is_relative = false",
        "UPDATE ducklake_data_file SET path = '../../../../secret.parquet'",
        "UPDATE ducklake_data_file SET path = 'x/../../../../../secret.parquet'",
        "UPDATE ducklake_table SET path = '{away}/', path_is_relative = false",
        "UPDATE ducklake_table SET path = '../../../'",
        "UPDATE ducklake_schema SET path = '{away}/', path_is_relative = false",
        "UPDATE ducklake_schema SET path = '../../'",
    ])
    def test_a_data_file_elsewhere_is_never_read(self, change, exported, target, tmp_path):
        """A hostile copy must not make the import read other files of the machine."""
        place = self.copy(exported, "folder", target)
        secret = Path(place).parent / "secret.parquet"
        with duckdb.connect() as con:
            con.execute(f"COPY (SELECT 'secret' AS path, 'x'::BLOB AS bytes) TO "
                        f"{_quoted(str(secret))}")
        _catalog(place, change.format(secret=secret, away=secret.parent))
        self.refused(place, tmp_path, "outside")

    @pytest.mark.parametrize("statement", [
        "CREATE VIEW extra AS SELECT * FROM read_text('/etc/hostname')",
        "CREATE MACRO now() AS 1",
        "CREATE MACRO files() AS TABLE SELECT * FROM read_text('/etc/hostname')",
        "INSERT INTO ducklake_view SELECT 99, uuid(), 0, NULL, 0, 'units2', 'duckdb', "
        "'SELECT 1', NULL",
        "INSERT INTO ducklake_macro SELECT 0, 99, 'm', 0, NULL",
        "ALTER TABLE ducklake_tag RENAME TO t2; CREATE VIEW ducklake_tag AS FROM t2",
        "INSERT INTO ducklake_inlined_data_tables SELECT 1, 'x', 0",
    ])
    def test_a_catalog_with_something_to_run_is_refused(self, statement, exported, target,
                                                        tmp_path):
        place = self.copy(exported, "folder", target)
        _catalog(place, statement)
        self.refused(place, tmp_path, "adr does not write")

    def test_deleted_rows_are_refused(self, exported, target, tmp_path):
        place = self.copy(exported, "folder", target)
        with _lake(place) as con:
            con.execute("DELETE FROM lake.elements WHERE \"order\" = 0")
        self.refused(place, tmp_path, "adr does not write")

    def test_the_session_can_do_nothing_else_to_the_machine(self, exported, tmp_path):
        reader = frame.backend("ducklake").open(exported("folder")[0])
        try:
            for s in ("SELECT * FROM read_text('/etc/hostname')", "INSTALL httpfs", "LOAD httpfs",
                      f"COPY (SELECT 1) TO '{tmp_path}/x'", "SET enable_external_access = true",
                      "CREATE TABLE lake.x (a INTEGER)", f"ATTACH '{tmp_path}/y.db'"):
                with pytest.raises(duckdb.Error):
                    reader.con.execute(s)
        finally:
            reader.close()
        assert list(tmp_path.iterdir()) == []

    def test_a_missing_extension_is_named(self, stores, target, monkeypatch):
        """It is asked for once, and the message says what to do; here the network is not there."""
        asked = []

        class NoExtension:
            def execute(self, sql: str) -> None:
                asked.append(sql)
                if "ducklake" in sql:
                    raise duckdb.IOException("Failed to download extension")

            def close(self) -> None:
                asked.append("close")
        monkeypatch.setattr(duckdb, "connect", lambda *a, **k: NoExtension())
        place = target()
        with pytest.raises(ExchangeError, match="INSTALL ducklake"):
            self.export(stores("folder"), place)
        assert [s for s in asked if "ducklake" in s] == ["LOAD ducklake", "INSTALL ducklake"]
        assert asked[-1] == "close" and self.holds(place) is None
