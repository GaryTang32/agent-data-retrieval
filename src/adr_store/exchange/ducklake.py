"""Exports to DuckLake: `TARGET/catalog.ducklake`, a DuckDB file, and Parquet files in
`TARGET/data/`.

**A moved copy.** The catalog notes the full path of `data/`, so an export is always read with the
path that it has now (`OVERRIDE_DATA_PATH`).

**A copy from elsewhere is not trusted.** The catalog is a database, and can hold views and macros
that run when it is read. So it is looked at first as a plain DuckDB file, and refused when it has
anything but tables, or names a data file outside `data/`. The session itself can reach nothing but
the target: DuckDB's access to other files and to the network is off before the catalog is opened,
and its settings are locked (`_session`)."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from adr_store.exchange.backend import (
    BATCH_BYTES,
    BATCH_ROWS,
    Backend,
    batches,
    library,
    one_export_row,
    write_step,
)
from adr_store.exchange.folder import FOREIGN, Folder, from_arrow, opened, place, to_arrow
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table

CATALOG = "catalog.ducklake"
_TYPES = {"text": "VARCHAR", "json": "VARCHAR", "int": "BIGINT", "float": "DOUBLE",
          "bool": "BOOLEAN", "date": "DATE", "bytes": "BLOB"}
_MANUAL = "python -c \"import duckdb; duckdb.connect().execute('INSTALL ducklake')\""


def _text(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _name(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


def _session(path: Path) -> Any:
    """A DuckDB session that has the extension and can reach the directory `path` and nothing
    else."""
    duckdb = library("duckdb")
    con = duckdb.connect(config={"autoinstall_known_extensions": "false",
                                 "autoload_known_extensions": "false"})
    try:
        try:
            con.execute("LOAD ducklake")
        except duckdb.Error:
            try:
                con.execute("INSTALL ducklake")
                con.execute("LOAD ducklake")
            except duckdb.Error as e:
                raise ExchangeError(
                    f"DuckDB's extension ducklake is not installed, and it could not be "
                    f"downloaded; it is needed once, with a network: {_MANUAL} "
                    f"({str(e)[:300]})") from e
        for setting in (
                "threads = 1",      # the work is in Python; each thread would hold a data file
                "enable_external_file_cache = false", "temp_directory = ''",
                "allow_community_extensions = false", "allow_persistent_secrets = false",
                f"allowed_directories = [{_text(str(path))}]", "enable_external_access = false",
                "lock_configuration = true"):
            con.execute(f"SET {setting}")
    except BaseException:
        con.close()
        raise
    return con


def _refuse_option(where: str) -> None:
    if "?" in str(place(where)):
        raise ExchangeError("DuckDB takes what follows a question mark in a path for an option; "
                            "give a target without one")


class _Writer:
    def __init__(self, where: str):
        _refuse_option(where)
        path = place(where)
        self.con = _session(path)
        try:
            self.folder = Folder(where, CATALOG)
        except BaseException:
            self.con.close()
            raise
        try:
            write_step("make the catalog")
            # without inlining no row is in the catalog, where other readers do not look
            self.con.execute(f"ATTACH {_text(f'ducklake:{path / CATALOG}')} AS lake (DATA_PATH "
                             f"{_text(str(self.folder.data))}, DATA_INLINING_ROW_LIMIT 0)")
            self.con.execute("BEGIN")
            self.held = 0
        except BaseException:
            self.abort()
            raise

    def write(self, table: Table, rows: Iterable[Row]) -> int:
        name, n = f"lake.main.{_name(table.name)}", 0
        write_step(f"make the table {table.name}")
        self.con.execute(f"CREATE TABLE {name} (" + ", ".join(
            f"{_name(c.name)} {_TYPES[c.type]}{'' if c.null else ' NOT NULL'}"
            for c in table.columns) + ")")
        for batch in batches(rows):
            write_step(f"write rows of {table.name} from {n}")
            data = to_arrow(table, batch)
            self.con.register("batch", data)
            self.con.execute(f"INSERT INTO {name} SELECT * FROM batch")
            self.con.unregister("batch")
            n += len(batch)
            self.held += data.nbytes
            if self.held > BATCH_BYTES:
                self._commit()
                self.con.execute("BEGIN")
        return n

    def _commit(self) -> None:
        """A transaction keeps the rows written in it in memory, and each costs a write of the
        catalog: so there is one for many small tables, and several for a large one."""
        write_step("commit")
        self.con.execute("COMMIT")
        self.held = 0

    def finish(self, export: Row) -> None:
        self._commit()      # everything else is in the catalog before the row that says so
        self.con.execute("BEGIN")
        self.write(TABLES["export"], [export])
        self._commit()
        # The export is complete now. A stop here leaves DuckDB's log beside the catalog, which is
        # read with it; to detach writes it into the catalog, or fails.
        self.con.execute("DETACH lake")
        self.con.close()

    def abort(self) -> None:
        self.con.close()
        self.folder.remove()


class _Reader:
    def __init__(self, where: str):
        library("duckdb")
        _refuse_option(where)
        self.path = opened(where, CATALOG)
        self.con = _session(self.path)
        try:
            self.con.execute(f"ATTACH {_text(str(self.path / CATALOG))} AS file (READ_ONLY, TYPE "
                             f"duckdb)")
            self.batch = self._look()
            self.con.execute("DETACH file")
            self.con.execute(f"ATTACH {_text(f'ducklake:{self.path / CATALOG}')} AS lake "
                             f"(READ_ONLY, DATA_PATH {_text(str(self.path / 'data'))}, "
                             f"OVERRIDE_DATA_PATH true)")
            self.con.execute("BEGIN")       # all tables of one version, whatever is written now
        except BaseException as e:
            self.con.close()
            if isinstance(e, library("duckdb").Error):
                raise ExchangeError(f"{self.path / CATALOG} is no catalog of DuckLake that can be "
                                    f"read: {str(e)[:300]}") from e
            raise

    def _all(self, sql: str) -> list[tuple]:
        return self.con.execute(sql).fetchall()

    def _look(self) -> dict[str, int]:
        """Refuse a catalog that could do more than name the tables and their files. For each
        table, how many rows to read at once."""
        for what in ("views", "functions", "triggers"):
            if self._all(f"SELECT 1 FROM duckdb_{what}() WHERE database_name = 'file'"
                         + (" AND NOT internal" if what != "triggers" else "") + " LIMIT 1"):
                raise ExchangeError(f"{self.path / CATALOG} holds {what}, {FOREIGN}")
        tables = {n for (n,) in self._all(
            "SELECT table_name FROM duckdb_tables() WHERE database_name = 'file'")}
        # DuckLake's own views and macros; rows in the catalog; rows deleted by another file
        for name in ("view", "macro", "inlined_data_tables", "delete_file"):
            if f"ducklake_{name}" in tables and self._all(
                    f"SELECT 1 FROM file.ducklake_{name} LIMIT 1"):
                raise ExchangeError(f"{self.path / CATALOG} has rows in ducklake_{name}, {FOREIGN}")
        for name in ("schema", "table", "data_file"):
            for path, relative in self._all(
                    f"SELECT DISTINCT path, path_is_relative FROM file.ducklake_{name}"):
                if not relative or _leaves(path):
                    raise ExchangeError(f"{self.path / CATALOG} names a file outside the export: "
                                        f"{str(path)[:200]!r}; it is not read")
        return {name: max(1, min(BATCH_ROWS, BATCH_BYTES // max(1, 4 * size))) for name, size in
                self._all("SELECT t.table_name, coalesce(max(f.file_size_bytes // greatest("
                          "f.record_count, 1)), 1) FROM file.ducklake_table t LEFT JOIN "
                          "file.ducklake_data_file f USING (table_id) WHERE t.end_snapshot IS NULL "
                          "GROUP BY ALL")}

    def export_row(self) -> Row:
        if "export" not in self.batch:
            raise ExchangeError(f"{self.path} holds no finished export: it has no table `export`, "
                                f"which is written last")
        return one_export_row(str(self.path), self.rows(TABLES["export"]))

    def rows(self, table: Table) -> Iterator[Row]:
        if table.name not in self.batch:
            raise ExchangeError(f"{table.name}: the export has no such table")
        reader = self.con.sql(f"SELECT * FROM lake.main.{_name(table.name)}").to_arrow_reader(
            self.batch[table.name])
        for batch in reader:
            yield from from_arrow(batch)

    def close(self) -> None:
        self.con.close()


def _leaves(path: str | None) -> bool:
    return path is None or path.startswith("/") or ".." in PurePosixPath(path).parts


BACKEND = Backend("ducklake", False, _Writer, _Reader, is_folder=True)
