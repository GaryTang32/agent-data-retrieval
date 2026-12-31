"""What `run.py` asks of a target system, and which systems there are (Phase 6B spec §8).

A backend writes rows and reads them back, and knows nothing of a store. Its module has a `BACKEND`
and imports its library inside its functions (`library`), so that no other command needs it.
`tests/exchange/backend_suite.py` is what each of them must do.

**A writer** gets the tables in the order of `model.TABLES`, each once, those without rows too; a
view has no table that only the owner reads, but `identity`. The row of `export` comes last, in
`finish`, with `complete` true: a target without that row is no export, whatever else it holds. A
writer never touches what was there before, and `abort` leaves nothing of its own.

**A reader** gives what is there and judges nothing: columns that this version does not know too,
which `rebuild` looks at. It must not let the export reach anything outside it: a copy can come from
anybody."""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from types import ModuleType
from typing import Protocol

from adr_store.exchange.model import ExchangeError, Row, Table

# each is a module of this package
SYSTEMS = ("ducklake", "iceberg", "postgres", "neo4j")
INSTALL = "install it with: pip install 'adr-eval[export]'"
OVERWRITES = "nothing that exists is overwritten"
# what is in memory at once, beside a single row that is larger
BATCH_ROWS, BATCH_BYTES = 50_000, 32 << 20


class Writer(Protocol):
    def write(self, table: Table, rows: Iterable[Row]) -> int:
        """Make the table and write its rows; their number."""

    def finish(self, export: Row) -> None:
        """Write the row of `export`, last of all, so that nothing of the export is lost after."""

    def abort(self) -> None:
        """Remove what this writer wrote, and nothing else. After `finish` it is not called."""


class Reader(Protocol):
    def export_row(self) -> Row:
        """The one row of `export` (`one_export_row`)."""

    def rows(self, table: Table) -> Iterable[Row]:
        """The rows in any order. ExchangeError when the export has no such table."""

    def close(self) -> None: ...


@dataclass(frozen=True)
class Backend:
    """`create` and `open` take WHERE, as the user gave it, and raise ExchangeError: `create` when
    the place holds anything, `open` when it holds no export. Neither leaves anything behind when it
    fails."""

    name: str
    enforces_access: bool       # so that a full export needs a fresh access list
    create: Callable[[str], Writer]
    open: Callable[[str], Reader]
    is_folder: bool = False     # WHERE is a path, which must not be in the store
    hints: Callable[[str], tuple[str, ...]] = lambda where: ()  # to be told after a full export


def backend(name: str) -> Backend:
    if name not in SYSTEMS:
        raise ExchangeError(f"{name[:40]!r} is no system to export to; one of {', '.join(SYSTEMS)}")
    return importlib.import_module(f"adr_store.exchange.{name}").BACKEND


def library(name: str) -> ModuleType:
    """The library of a target system, which the core install does not have."""
    try:
        return importlib.import_module(name)
    except ImportError as e:
        raise ExchangeError(f"the Python library {name.partition('.')[0]} is missing or cannot be "
                            f"loaded; {INSTALL} ({e})") from e


on_write: Callable[[str], None] | None = None


def write_step(what: str) -> None:
    """Called before each write to a target or a new store. `on_write` is for tests, which raise or
    end the process there."""
    if on_write is not None:
        on_write(what)


def batches(rows: Iterable[Row]) -> Iterator[list[Row]]:
    """The rows in lists of at most `BATCH_ROWS` rows and about `BATCH_BYTES` bytes; a larger row
    is alone."""
    out: list[Row] = []
    held = 0
    for row in rows:
        size = sum(len(v) if isinstance(v, str | bytes) else 8 for v in row.values())
        if out and (held + size > BATCH_BYTES or len(out) >= BATCH_ROWS):
            yield out
            out, held = [], 0
        out.append(row)
        held += size
    if out:
        yield out


def one_export_row(where: str, rows: Iterable[Row]) -> Row:
    found = list(rows)
    if len(found) != 1:
        raise ExchangeError(f"export: {where} has {len(found)} rows there; an export has one")
    return found[0]
