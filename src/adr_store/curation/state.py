"""Which decision set, units and graph are in force: three HEADs that move together (Phase 6
spec §8).

    <store>/curation/sets/<curation_id>.json     a decision set (canonical JSON, write-once)
    <store>/curation/HEAD                        the curation id in force
    <store>/curation/base.json                   the snapshot the set was applied to, and the
                                                 uncurated units and graph it was applied from
    <store>/curation/journal.json                only during a move: its token, and the old and
                                                 new ids and bases
    <store>/curation/MOVE                        the token of the last move; never deleted
    <store>/curation/lock                        held (`flock`) by `move` and `recover`; proposals
                                                 and decisions have a lock of their own
    <store>/curation/reports/<units_id[:16]>.json   what a curated units build could not apply
    <store>/applicability/<snapshot>/curated-<curation_id[:16]>.json   the curated validity dates

`move` writes the journal, then `MOVE`, `curation/HEAD`, `units/HEAD`, `graph/HEAD` and
`base.json`, then deletes the journal. The journal is the commit point. While it exists every
reader gets the old ids it names (`serving`), and the next command that moves a HEAD calls
`recover`, which finishes the move, or undoes it when a build the move names is not there. The
journal is on disk before the first HEAD moves, and the HEADs are on disk before it is deleted, so
this also holds after a power failure.

Every move has its own token, on disk in `MOVE` before its first HEAD, so a reader can tell that
moves ran while it read even when they left the files as they were (`read_state`). An undo leaves
the undone move's token there: putting the earlier one back would hide the move. `move` and
`recover` run one at a time, each waiting for the other's lock; readers take no lock. The units and
graph gates also move their own HEAD, one file, without journal, token or lock.

`applicability.py`, `handles.py` and the units and graph builds import this module, so it imports
nothing of the store but `store` and `curation.model`, and checks a build by its manifest's hash
only; whoever loads the build checks its files.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from adr_store.curation.model import DecisionSet, canonical, curation_id, json_bytes
from adr_store.records import _HEX64
from adr_store.store import StoreError, _write_once, write_atomic

CURATION_DIR = "curation"
_TRIES = 20


@dataclass(frozen=True)
class Ids:
    """The ids of the decision set, units build and graph build in force; None: there is none."""

    curation: str | None
    units: str | None
    graph: str | None


@dataclass(frozen=True)
class Base:
    """The uncurated builds a decision set was applied to, and their snapshot."""

    snapshot: str
    units: str
    graph: str | None


@dataclass(frozen=True)
class _Journal:
    token: str
    old: Ids
    new: Ids
    old_base: Base | None
    new_base: Base | None


_BASE = TypeAdapter(Base)
_JOURNAL = TypeAdapter(_Journal)
_SET = TypeAdapter(DecisionSet)


class CurationStateError(StoreError):
    """The curation state is damaged, unsettled, or would have to be overwritten."""


# -- files -----------------------------------------------------------------------------------

def _dir(store_path: Path) -> Path:
    return Path(store_path) / CURATION_DIR


def _journal_path(store_path: Path) -> Path:
    return _dir(store_path) / "journal.json"


def _move_path(store_path: Path) -> Path:
    return _dir(store_path) / "MOVE"


def _state_paths(store_path: Path) -> tuple[Path, Path, Path, Path]:
    """The files a move changes, in the order it changes them."""
    s = Path(store_path)
    return (_dir(s) / "HEAD", s / "units" / "HEAD", s / "graph" / "HEAD", _dir(s) / "base.json")


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise CurationStateError(f"{path} is unreadable: {e}") from e


def _parse[T](path: Path, type_: TypeAdapter[T], data: bytes | None) -> T | None:
    if data is None:
        return None
    try:
        return type_.validate_json(data)
    except ValidationError as e:
        raise CurationStateError(f"{path} is damaged: {e.errors()[0]['msg']}") from e


def sync_path(path: Path) -> None:
    """Force a file's bytes, or a directory's entries, to disk (`write_atomic` does not)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


def _put(path: Path, data: bytes | None) -> None:
    """Replace the file durably; None deletes it."""
    if data is None:
        _remove(path)
    else:
        write_atomic(path, data)
        sync_path(path)
    if path.parent.is_dir():
        sync_path(path.parent)


def _check_id(id_: str) -> str:
    if not re.fullmatch(_HEX64, id_):
        raise CurationStateError(f"not a curation id: {id_!r}")
    return id_


def set_path(store_path: Path, id_: str) -> Path:
    return _dir(store_path) / "sets" / f"{_check_id(id_)}.json"


def report_path(store_path: Path, units_id: str) -> Path:
    """The list of the proposals that a curated units build could not apply."""
    return _dir(store_path) / "reports" / f"{units_id[:16]}.json"


def curated_overlay_path(store_path: Path, snapshot: str, curation_id: str) -> Path:
    """The curated applicability overlay of a decision set, beside the derived one."""
    if not snapshot or Path(snapshot).name != snapshot or snapshot in (".", ".."):
        raise CurationStateError(f"not a snapshot name: {snapshot!r}")
    return (Path(store_path) / "applicability" / snapshot
            / f"curated-{_check_id(curation_id)[:16]}.json")


# -- decision sets ---------------------------------------------------------------------------

def write_set(store_path: Path, s: DecisionSet) -> str:
    """Write the decision set once; returns its curation id."""
    id_ = curation_id(s)
    path = set_path(store_path, id_)
    try:
        _write_once(path, canonical(s))
    except StoreError as e:
        raise CurationStateError(f"{path} holds other bytes than the decision set of that id; "
                                 f"it is not replaced") from e
    for p in (path, path.parent, path.parent.parent):
        sync_path(p)
    return id_


def load_set(store_path: Path, curation_id: str) -> DecisionSet:
    """The decision set `curation_id`; refused (CurationStateError) unless its hash is the id."""
    path = set_path(store_path, curation_id)
    data = read_bytes(path)
    if data is None:
        raise CurationStateError(f"{path} is missing")
    if hashlib.sha256(data).hexdigest() != curation_id:
        raise CurationStateError(f"{path}: content hash is not the curation id "
                                 f"{curation_id[:12]}")
    return _parse(path, _SET, data)


def ends_documents(store_path: Path, curation_id: str) -> bool:
    """Whether the decision set holds a `set_end`: it then has an applicability overlay of its own,
    even when none of them could be applied, and what reads the set needs that file (`overlay_file`
    in `applicability.py`). CurationStateError as `load_set`."""
    path = set_path(store_path, curation_id)
    try:
        st = path.stat()
    except OSError:
        st = None       # `load_set` says why
    version = None if st is None else (st.st_ino, st.st_mtime_ns, st.st_size)
    return _ends_documents(Path(store_path), curation_id, version)


@lru_cache(maxsize=64)
def _ends_documents(store_path: Path, curation_id: str, version: tuple | None) -> bool:
    return any(p.kind == "set_end" for p in load_set(store_path, curation_id).proposals)


# -- reading ---------------------------------------------------------------------------------

def _read_journal(store_path: Path) -> _Journal | None:
    path = _journal_path(store_path)
    return _parse(path, _JOURNAL, read_bytes(path))


def _build_head(path: Path) -> bytes | None:
    """The bytes of a units or graph HEAD; one that cannot be read names nothing."""
    try:
        return read_bytes(path)
    except CurationStateError:
        return None


def _read_files(store_path: Path) -> tuple[bytes | None, ...]:
    head, units, graph, base = _state_paths(store_path)
    return read_bytes(head), _build_head(units), _build_head(graph), read_bytes(base)


def read_state(store_path: Path) -> tuple[Ids, Base | None]:
    """The ids and base in force, all of one move: the journal's old ones while there is a
    journal, otherwise what the files say when no move ran during the second reading of them.

    That is so when there was no journal just before it and the move token is the same after it as
    at the start: a move that changed a file during the reading wrote its journal, and then its
    new token, after that journal check. Two equal readings alone do not show it, since several
    moves can leave the same mix twice; they are compared because the units and graph gates move
    a HEAD without a journal. A HEAD's text is given as it stands (a units or graph HEAD that
    names nothing is for its loader to refuse), except that a damaged `curation/HEAD` is refused
    here."""
    for _ in range(_TRIES):
        if j := _read_journal(store_path):
            return j.old, j.old_base
        token = read_bytes(_move_path(store_path))
        first = _read_files(store_path)
        if _read_journal(store_path):
            continue
        second = _read_files(store_path)
        if (first != second or read_bytes(_move_path(store_path)) != token
                or _read_journal(store_path)):
            continue
        curation, units, graph = (None if b is None else b.decode("utf-8", "replace").strip()
                                  for b in second[:3])
        head, *_, base = _state_paths(store_path)
        if curation is not None and not re.fullmatch(_HEX64, curation):
            raise CurationStateError(f"{head} is damaged: it names no decision set")
        return Ids(curation, units or None, graph or None), _parse(base, _BASE, second[3])
    raise CurationStateError(f"{store_path}: the HEADs changed during each of {_TRIES} readings")


def headless(store_path: Path, base: Base) -> CurationStateError:
    """The refusal of a base beside no `curation/HEAD`: a set was in force and its name is lost."""
    head, *_, file = _state_paths(store_path)
    return CurationStateError(f"{head} is missing: {file.name} names the snapshot "
                              f"{base.snapshot[:12]} that a decision set was applied to")


def serving(store_path: Path, snapshot: str | None = None) -> Ids:
    """The ids every reader uses: one consistent set, also during a move. With `snapshot`, the
    curation id is left out when the set was applied to another snapshot (`in_force`), and a set
    without the base that says so is refused. So is a base without a set, with or without
    `snapshot`: the decisions would be left out without a word."""
    if snapshot is not None:
        return serving_base(store_path, snapshot)[0]
    ids, base = read_state(store_path)
    if ids.curation is None and base is not None:
        raise headless(store_path, base)
    return ids


def serving_base(store_path: Path, snapshot: str) -> tuple[Ids, Base | None]:
    """`serving(store_path, snapshot)`, and the base of the decision set when one is in force."""
    ids, base = read_state(store_path)
    if ids.curation is None:
        if base is not None:
            raise headless(store_path, base)
        return ids, None
    if base is None:
        raise CurationStateError(f"{_state_paths(store_path)[3]} is missing: it names the "
                                 f"snapshot of the decision set {ids.curation[:12]} in force")
    return (ids, base) if base.snapshot == snapshot else (replace(ids, curation=None), None)


def read_base(store_path: Path) -> Base | None:
    """The base of the decision set in force (during a move, of the old one)."""
    return read_state(store_path)[1]


def in_force(store_path: Path, snapshot: str) -> str | None:
    """The curation id in force for `snapshot`, or None: a set applies only to the snapshot it
    was applied to, so after an ingest there is none until it is applied again."""
    return serving(store_path, snapshot).curation


# -- moving ----------------------------------------------------------------------------------

def _hashes_to(path: Path, id_: str) -> bool:
    data = read_bytes(path)
    return data is not None and hashlib.sha256(data).hexdigest() == id_


def _absent(store_path: Path, ids: Ids) -> list[str]:
    """The parts of `ids` whose manifest does not exist or does not hash to its id."""
    s = Path(store_path)
    found = {
        "curation": lambda i: [set_path(s, i)],
        "units": lambda i: (s / "units").glob(f"*/units-{i[:16]}.json"),
        "graph": lambda i: [s / "graph" / "builds" / i / "manifest.json"],
    }
    return [part for part, id_ in asdict(ids).items() if id_ is not None and not (
        re.fullmatch(_HEX64, id_) and any(_hashes_to(p, id_) for p in found[part](id_)))]


@contextmanager
def writing(store_path: Path, lock_name: str = "lock") -> Iterator[None]:
    """Hold a lock of the store's `curation/` directory (default: that of `move` and `recover`),
    waiting for it; a process that dies releases it."""
    path = _dir(store_path) / lock_name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _settle(store_path: Path, token: str, ids: Ids, base: Base | None) -> None:
    """With the journal in place: write the move's token, the HEADs and the base, then delete the
    journal."""
    _put(_move_path(store_path), f"{token}\n".encode())
    heads = [None if i is None else f"{i}\n".encode() for i in (ids.curation, ids.units, ids.graph)]
    data = [*heads, None if base is None else json_bytes(asdict(base))]
    for path, content in zip(_state_paths(store_path), data, strict=True):
        _put(path, content)
    _put(_journal_path(store_path), None)


def move(store_path: Path, new: Ids, base: Base | None) -> None:
    """Move the three HEADs and the base together; an id (or base) of None deletes its file.
    Waits for another `move` or `recover` to end. Refused, with nothing changed, when a decision
    set has no base or a base no set (`serving` would refuse either), when a manifest `new` names is
    missing or altered, or when an earlier move is unfinished (`recover` first)."""
    if new.curation is not None and base is None:
        raise CurationStateError(f"{store_path}: a decision set needs the base it was applied to")
    if new.curation is None and base is not None:
        raise CurationStateError(f"{store_path}: a base is that of a decision set, and none is "
                                 f"given")
    if absent := _absent(store_path, new):
        raise CurationStateError(f"{store_path}: missing or altered manifest: "
                                 f"{', '.join(absent)}")
    with writing(store_path):
        if _read_journal(store_path):
            raise CurationStateError(f"{store_path}: an earlier move is unfinished; recover it "
                                     f"first")
        for head in _state_paths(store_path)[1:3]:
            read_bytes(head)  # an unreadable one is refused: the journal must name what it held
        old, old_base = read_state(store_path)
        j = _Journal(uuid.uuid4().hex, old, new, old_base, base)
        path = _journal_path(store_path)
        part = path.with_name(f"{path.name}.part")
        # on disk before it has its name: a journal is never half written, not even by a power
        # failure
        write_atomic(part, json_bytes(asdict(j)))
        sync_path(part)
        os.replace(part, path)
        sync_path(path.parent)
        sync_path(Path(store_path))  # `curation/` itself may be new
        _settle(store_path, j.token, new, base)


def recover(store_path: Path) -> Literal["none", "finished", "undone"]:
    """Settle a move that was stopped: finish it when every manifest it moves to is there,
    otherwise restore the old ids. Waits for a running `move` to end. Every command that
    moves a HEAD calls this first."""
    if not _dir(store_path).is_dir():
        return "none"
    with writing(store_path):
        j = _read_journal(store_path)
        if j is None:
            return "none"
        if _absent(store_path, j.new):
            _settle(store_path, j.token, j.old, j.old_base)
            return "undone"
        _settle(store_path, j.token, j.new, j.new_base)
        return "finished"
