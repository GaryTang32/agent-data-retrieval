"""An export that is a directory: a catalog file and `data/` (DuckLake and Iceberg).

**Making it.** The directory is new or empty. It is written in place, since both systems note full
paths in their files, and a stopped export has no row of `export`. `remove` takes away the catalog,
`data/`, and the directory if it was made here; what somebody else put there meanwhile stays.

**Reading it.** `opened` refuses links and special files: with one, a copy from elsewhere could make
the import read another file of the machine. The paths inside the catalog are each backend's to
check.

Both systems take and give Arrow tables; the types are here too."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc

from adr_store.exchange.backend import OVERWRITES
from adr_store.exchange.model import ExchangeError, Row, Table

_TYPES = {"text": pa.string(), "json": pa.string(), "int": pa.int64(), "float": pa.float64(),
          "bool": pa.bool_(), "date": pa.date32(), "bytes": pa.binary()}
FOREIGN = "which adr does not write: another program changed the export, so it is not read"


class Folder:
    """The directory of an export that is being written."""

    def __init__(self, where: str, catalog: str):
        self.path, self.catalog = place(where), catalog
        self.data = self.path / "data"
        if not self.path.parent.is_dir():
            raise ExchangeError(f"{self.path.parent} is no directory; make it first")
        self._made = not os.path.lexists(self.path)
        if self._made:
            self.path.mkdir()
        elif self.path.is_symlink() or not self.path.is_dir() or any(self.path.iterdir()):
            raise ExchangeError(f"{self.path} is not an empty directory; {OVERWRITES}")
        try:
            self.data.mkdir()       # of two exports that start at once, one fails here
        except FileExistsError as e:
            raise ExchangeError(f"{self.path} is not empty; {OVERWRITES}") from e
        except OSError:
            if self._made:
                self.path.rmdir()
            raise

    def remove(self) -> None:
        shutil.rmtree(self.data)
        # and what DuckDB and SQLite keep beside the file
        for end in ("", ".wal", ".wal.checkpoint", ".wal.recovery", "-journal", "-wal", "-shm"):
            (self.path / (self.catalog + end)).unlink(missing_ok=True)
        if self._made and not any(self.path.iterdir()):
            self.path.rmdir()


def place(where: str) -> Path:
    if not where or "\0" in where:
        raise ExchangeError("the target is not the name of a directory")
    return Path(os.path.abspath(where))


def opened(where: str, catalog: str) -> Path:
    """The directory of an export that is to be read."""
    path = place(where)
    if not (path / catalog).is_file() or not (path / "data").is_dir():
        raise ExchangeError(f"{path} holds no export: {catalog} or data/ is missing")

    def failed(e: OSError) -> None:
        raise ExchangeError(f"{path} cannot be read: {e.strerror or e}") from e
    if path.is_symlink():
        raise ExchangeError(f"{path} is a link; give the directory itself")
    for folder, folders, files in os.walk(path, onerror=failed):
        for name in (*folders, *files):
            p = Path(folder, name)
            if p.is_symlink() or not (p.is_dir() or p.is_file()):
                raise ExchangeError(f"{p} is a link or no file: an export has none, and it could "
                                    f"lead the import to other files of this machine")
    return path


# -- rows and Arrow tables -------------------------------------------------------------------------

def schema(t: Table) -> pa.Schema:
    return pa.schema([pa.field(c.name, _TYPES[c.type], c.null) for c in t.columns])


def to_arrow(t: Table, rows: list[Row]) -> pa.Table:
    return pa.table([
        pa.array([r[c.name] for r in rows], pa.string()).cast(pa.date32()) if c.type == "date" else
        pa.array([r[c.name] for r in rows], _TYPES[c.type]) for c in t.columns], schema=schema(t))


def from_arrow(batch: pa.RecordBatch) -> Iterator[Row]:
    """The rows of a batch, each column as its stored type gives it; `check_row` compares that with
    the format. A date becomes its ISO text here: Python has none for the year 10000."""
    columns = [(pc.cast(c, pa.string()) if pa.types.is_date(c.type) else c).to_pylist()
               for c in batch.columns]
    names = batch.schema.names
    if len(set(names)) != len(names):
        raise ExchangeError("the export has a table with two columns of one name")
    for values in zip(*columns, strict=True):
        yield dict(zip(names, values, strict=True))
