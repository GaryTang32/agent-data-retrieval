"""`adr export` and `adr import` for any target system (Phase 6B spec §7, §8).

**The export** reads the store once: the row of `identity` holds the id of all others and is written
after them, and the row of `export` last (`backend.Writer`). What tells that a store moved is read
before the first row and after the last; when it differs, the export is removed and made once more.
After an error nothing of it is left. After a kill what was written stays, and has no row of
`export`, so that it cannot be imported.

**The import** makes the store in `NEW.importing-<random>/` beside NEW (`rebuild`, which trusts
nothing). The owner's access files leave it for `NEW-access/` before the store gets its name: the
import can be stopped at any point, and never leaves a store under its name that lacks them without
a word. NEW and `NEW-access` must not hold anything, before and at the end.

**What an error says.** For a view, what goes wrong with the store is one fixed sentence
(`scope.REFUSED`), and the reason, which can name a hidden document, is in `__cause__` only. Nothing
here or in `cli_exchange` prints a cause."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from adr_store import acl
from adr_store.acl import AclDenied, utc_now
from adr_store.exchange.backend import OVERWRITES, Backend, Reader, backend, write_step
from adr_store.exchange.layout import ACCESS_FILES, store_state
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table
from adr_store.exchange.rebuild import IDS, rebuild, refuse_version
from adr_store.exchange.rows import AccessFiles
from adr_store.exchange.scope import REFUSED, Scope, Scoped, scoped
from adr_store.store import StoreError

# the ids of a store's state, in the order of `ids` in both results; the first of `IDS` is that of
# the rows
STATE = IDS[1:]
MOVED = ("the store changed while it was exported, twice; run the command again when nothing "
         "writes to it")


@dataclass(frozen=True)
class ExportResult:
    exchange_id: str
    rows: dict[str, int]
    notes: tuple[str, ...]              # what the caller must be told
    ids: tuple[str | None, ...]         # `STATE`; of a view all None


@dataclass(frozen=True)
class ImportResult:
    ids: tuple[str | None, ...]         # `STATE`
    next_commands: tuple[str, ...]      # shell commands that make the store usable, in order
    exchange_id: str
    rows: dict[str, int]
    notes: tuple[str, ...]


class _Moved(ExchangeError):
    """The store is not in the state in which its rows were read."""


@contextmanager
def _told(what: str) -> Iterator[None]:
    """An error of a library or of the system as an ExchangeError that says where it was."""
    try:
        yield
    except StoreError:
        raise
    except Exception as e:
        text = " ".join(str(e).split())[:500]
        raise ExchangeError(f"{what}: {type(e).__name__}{': ' if text else ''}{text}") from e


def _inside(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder.resolve())


# -- the export ------------------------------------------------------------------------------------

def export_store(store: Path, to: str, target: str, scope: Scope, access: AccessFiles | None, *,
                 clock: Callable[[], datetime] = utc_now) -> ExportResult:
    """Write the store, or one user's view of it, to a new place in the system `to`. ExchangeError
    when that is refused or fails; then nothing of it is left. `access`: the owner's access files
    (`scope.access_files`), for a full export; None leaves them out."""
    store, b = Path(store), backend(to)
    if not store.is_dir():
        raise ExchangeError(f"{store} is no directory of a store")
    if b.is_folder and _inside(Path(target), store):
        raise ExchangeError(f"the target {target} is inside the store; an export does not write "
                            f"there")
    for last in (False, True):
        state = _state(store, scope)
        try:
            return _export(store, state, b, target, scope, access, clock)
        except StoreError as e:     # a move can also show as a file that is not as it was
            if not isinstance(e, _Moved) and _state(store, scope) == state:
                raise
            if last:
                raise ExchangeError(MOVED) from None
    raise AssertionError("not reached")


def _state(store: Path, scope: Scope) -> tuple[str | None, ...]:
    try:
        return store_state(store)
    except Exception as e:      # for a view whatever it is, as in `scope`
        raise ExchangeError(REFUSED if scope.user is not None else
                            f"{store} cannot be read: {e}") from e


def _export(store: Path, state: tuple[str | None, ...], b: Backend, target: str, scope: Scope,
            access: AccessFiles | None, clock: Callable[[], datetime]) -> ExportResult:
    s = scoped(store, scope, access, needs_fresh=b.enforces_access, clock=clock)
    with _told(f"the target {target}"):
        writer = b.create(target)
    try:
        [export] = s.rows["export"]()
        counts, identity = {"export": 1}, []

        def kept(rows: Iterator[Row]) -> Iterator[Row]:
            for row in rows:
                identity.append(row)
                yield row
        for name, rows in s.rows.items():       # `identity` is the last of them
            if name == "export":
                continue
            with _told(f"the export stopped at the table {name}"):
                counts[name] = writer.write(TABLES[name], kept(rows()) if name == "identity" else
                                            rows())
        if _state(store, scope) != state:
            raise _Moved("the store changed while it was exported")
        notes = _notes(store, s, b, target, scope, access, counts, clock)
        with _told("the export could not be finished"):
            # a view has no row rules to enforce, so it is never access-enforced whatever the
            # system; a full export is enforced only where the system enforces access (PostgreSQL)
            access_enforced = export["scope"] == "full" and b.enforces_access
            writer.finish(export | {"access_enforced": access_enforced, "complete": True})
    except BaseException as e:
        try:
            writer.abort()
        except Exception as left:
            raise ExchangeError(f"{e}; and what was written to {target} could not be removed "
                                f"({type(left).__name__}: {left}): remove it by hand") from e
        raise
    [one] = identity
    return ExportResult(one["exchange_id"], counts, notes, tuple(one[i] for i in STATE))


def _notes(store: Path, s: Scoped, b: Backend, target: str, scope: Scope,
           access: AccessFiles | None, counts: dict[str, int], clock: Callable[[], datetime]
           ) -> tuple[str, ...]:
    open_to_all = (f"Nothing in {b.name} protects this export: whoever can open {target} reads all "
                   f"of it.")
    when = f"{s.access_synced_at:%Y-%m-%d %H:%M} UTC"
    if scope.user is not None:
        return (f"This is what {scope.user} may see by the access list of {when}. It cannot be "
                f"imported.", *(() if b.enforces_access else (open_to_all,)))
    out = [f"{s.not_public} of the {counts['documents']} documents are not public."]
    out += [f"{b.name} shows a reader only what their role may see."] if b.enforces_access else [
        open_to_all]
    age = _age(clock() - s.access_synced_at)
    out.append(f"It has the access list of {when} ({age} old) and keeps it: a permission withdrawn "
               f"later is not withdrawn here. Delete the export then, and make a new one.")
    try:
        acl.check_fresh(acl.read_head(store)[1], clock=clock)
    except AclDenied as e:
        out.append(f"The tools would refuse this access list: {e.reason}.")
    if access is None:
        out.append("The owner's access files are not in it. Keep them: `adr acl sync` with others "
                   "would change who may see what in an imported store.")
    return (*out, *b.hints(target))


def _age(d: timedelta) -> str:
    minutes = max(0, int(d.total_seconds() // 60))
    return f"{minutes // 1440} days" if minutes >= 2880 else (
        f"{minutes // 60} hours" if minutes >= 120 else f"{minutes} minutes")


# -- the import ------------------------------------------------------------------------------------

def import_store(from_: str, target: str, store: Path) -> ImportResult:
    """Make the store of a full export in the new directory `store`. ExchangeError when the export
    is refused, or anything exists where the store or its access files go; then nothing is left."""
    b = backend(from_)
    new = Path(os.path.abspath(store))
    beside = new.with_name(f"{new.name}-access") if new.name else new
    if b.is_folder and _inside(new, Path(target)):
        raise ExchangeError(f"{new} is inside the export; an import does not write there")
    with _told(f"{new}"):
        _refuse_existing(new, beside)
    with _told(f"the export {target}"):
        reader = b.open(target)
    staging = new.with_name(f"{new.name}.importing-{secrets.token_hex(6)}")
    kept: dict[str, Row] = {}
    try:
        with _told(f"the export {target}"):
            export = reader.export_row()
        refuse_version(export)
        if export.get("complete") is not True:
            raise ExchangeError(f"export: {target} is not complete: its export was stopped or is "
                                f"still running")
        with _told("the import failed"):
            write_step(f"make {staging}")
            rebuild({name: partial(_rows, reader, t, kept) for name, t in TABLES.items()}, staging)
    finally:
        reader.close()
    has_access = _put_in_place(staging, new, beside)
    one = kept["identity"]
    rows = {t: x["rows"] for t, x in json.loads(one["tables"]).items()}
    commands, notes = _next(new, beside if has_access else None, one, export)
    return ImportResult(tuple(one[i] for i in STATE), commands, one["exchange_id"],
                        {t: rows.get(t, 0) for t in TABLES if t != "identity"} | {"identity": 1},
                        notes)


def _rows(reader: Reader, t: Table, kept: dict[str, Row]) -> Iterator[Row]:
    """The rows of a table, for `rebuild`, which writes the files of the tables read so far before
    it asks for the next."""
    write_step(f"read {t.name}")
    with _told(f"{t.name}: cannot be read"):
        for row in reader.rows(t):
            if t.name == "identity":
                kept[t.name] = row
            yield row


def _refuse_existing(new: Path, beside: Path) -> None:
    if not new.parent.is_dir():
        raise ExchangeError(f"{new.parent} is no directory; make it first")
    if new.is_symlink() or os.path.lexists(new) and not (new.is_dir() and not any(new.iterdir())):
        raise ExchangeError(f"{new} is not an empty directory; {OVERWRITES}")
    if os.path.lexists(beside):
        raise ExchangeError(
            f"{beside} exists, and the access files of the new store go there; {OVERWRITES}. If it "
            f"is of an import that was stopped, there is also a directory "
            f"{new.name}.importing-…: remove both")


def _put_in_place(staging: Path, new: Path, beside: Path) -> bool:
    """Give the store its name, after its access files have theirs; whether there are any. Each is
    one rename, which fails when something with content is there by now."""
    inside = staging / Path(ACCESS_FILES[0]).parent
    has_access = inside.is_dir()
    try:
        with _told(f"the store could not be put in place at {new}"):
            if has_access:
                write_step(f"make {beside}")
                os.rename(inside, beside)
            write_step(f"make {new}")
            os.rename(staging, new)
    except BaseException:
        if staging.is_dir():        # else the store has its name, and Ctrl-C came just after
            moved = has_access and not inside.is_dir()
            shutil.rmtree(staging)
            if moved:
                shutil.rmtree(beside)
        raise
    return has_access


# -- what is left to do ----------------------------------------------------------------------------

def index_command(new: Path, settings: str) -> str | None:
    """`adr index` with the settings of the exported store; None when they are none that it takes.
    No hash proves them, and the owner will run what is printed, so nothing but known words and
    numbers gets into it."""
    from adr_store.tools import SYSTEMS

    s: Any = json.loads(settings)
    if not isinstance(s, dict):
        return None
    system, w_bc, w, lexical = (s.get(k) for k in ("system", "w_bc", "w", "lexical_only"))
    if not isinstance(system, str) or system not in SYSTEMS or type(w_bc) is not int or not (
            0 <= w_bc < 100) or type(lexical) is not bool:
        return None
    if lexical:
        mode = "--lexical-only"
    elif type(w) in (int, float) and 0 <= w <= 1:
        mode = f"--weight {w}"
    else:
        return None
    return f"adr index {shlex.quote(str(new))} --system {system} --w-bc {w_bc} {mode}"


def _next(new: Path, access: Path | None, identity: Row, export: Row
          ) -> tuple[tuple[str, ...], tuple[str, ...]]:
    from adr_store.units.index import load_tuning

    commands, notes, store = [], [], shlex.quote(str(new))
    if (settings := identity["search_settings"]) is not None:
        if (command := index_command(new, settings)) is None:
            notes.append("The search settings of the export are none that `adr index` takes; make "
                         "the index with settings of your own.")
        else:
            commands.append(command)
    if identity["units_id"] is not None:
        try:
            load_tuning(export["corpus"])
            commands.append(f"adr units pin --store {store}")
        except (OSError, ValueError):
            notes.append("The tuning file of this repository does not know the units of this "
                         "store, so they are searched with the default settings.")
    if access is None:
        notes.append("The export has no access files. The tools refuse the store until `adr acl "
                     "sync` with the directory and policy that it was used with; others would "
                     "change who may see what.")
    else:
        directory, policy = (shlex.quote(str(access / Path(f).name)) for f in ACCESS_FILES)
        commands.append(f"adr acl sync --store {store} --directory {directory} --policy {policy}")
        notes.append("The access list keeps its old time, so the tools refuse a user until `adr "
                     "acl sync`. Access may have changed since the export: look at the two files "
                     "first.")
    return tuple(commands), tuple(notes)
