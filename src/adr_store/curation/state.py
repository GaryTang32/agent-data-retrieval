"""Which decision set, units and graph are in force: three HEADs that move together (Phase 6
spec §8).

    <store>/curation/sets/<curation_id>.json     a decision set (canonical JSON, write-once)
    <store>/curation/HEAD                        the curation id in force
    <store>/curation/base.json                   the snapshot the set was applied to, and the
                                                 uncurated units and graph it was applied from
    <store>/curation/journal.json                only during a move: the old and new ids and bases
    <store>/applicability/<snapshot>/curated-<curation_id[:16]>.json   the curated validity dates

`move` writes the journal, then `curation/HEAD`, `units/HEAD`, `graph/HEAD` and `base.json`, then
deletes the journal. The journal is the commit point. While it exists every reader gets the old
ids it names (`serving`), and the next writing command calls `recover`, which finishes the move,
or undoes it when a build the move names is not there. The journal is on disk before the first
HEAD moves, and the HEADs are on disk before it is deleted, so this also holds after a power
failure. A store has one writer at a time, as for every other HEAD: `move` and `recover` take no
lock.

`applicability.py`, `handles.py` and the units and graph builds import this module, so it imports
nothing of the store but `store` and `curation.model`, and checks a build by its manifest's hash
only; whoever loads the build checks its files.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from adr_store.curation.model import DecisionSet, _json, canonical, curation_id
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


def _state_paths(store_path: Path) -> tuple[Path, Path, Path, Path]:
    """The files a move changes, in the order it changes them."""
    s = Path(store_path)
    return (_dir(s) / "HEAD", s / "units" / "HEAD", s / "graph" / "HEAD", _dir(s) / "base.json")


def _bytes(path: Path) -> bytes | None:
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


def _sync(path: Path) -> None:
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
        _sync(path)
    if path.parent.is_dir():
        _sync(path.parent)


def _check_id(id_: str) -> str:
    if not re.fullmatch(_HEX64, id_):
        raise CurationStateError(f"not a curation id: {id_!r}")
    return id_


def _set_path(store_path: Path, id_: str) -> Path:
    return _dir(store_path) / "sets" / f"{_check_id(id_)}.json"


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
    path = _set_path(store_path, id_)
    try:
        _write_once(path, canonical(s))
    except StoreError as e:
        raise CurationStateError(f"{path} holds other bytes than the decision set of that id; "
                                 f"it is not replaced") from e
    for p in (path, path.parent, path.parent.parent):
        _sync(p)
    return id_


def load_set(store_path: Path, curation_id: str) -> DecisionSet:
    """The decision set `curation_id`; refused (CurationStateError) unless its hash is the id."""
    path = _set_path(store_path, curation_id)
    data = _bytes(path)
    if data is None:
        raise CurationStateError(f"{path} is missing")
    if hashlib.sha256(data).hexdigest() != curation_id:
        raise CurationStateError(f"{path}: content hash is not the curation id "
                                 f"{curation_id[:12]}")
    return _parse(path, _SET, data)


# -- reading ---------------------------------------------------------------------------------

def _read_journal(store_path: Path) -> _Journal | None:
    path = _journal_path(store_path)
    return _parse(path, _JOURNAL, _bytes(path))


def _read_files(store_path: Path) -> tuple[bytes | None, ...]:
    return tuple(_bytes(p) for p in _state_paths(store_path))


def _state(store_path: Path) -> tuple[Ids, Base | None]:
    """The ids and base in force, all of one move: the journal's old ones while there is a
    journal, otherwise what the files say when two readings in a row agree and no journal
    appeared. A HEAD's text is given as it stands (a units or graph HEAD that names nothing is
    for its loader to refuse), except that a damaged `curation/HEAD` is refused here."""
    for _ in range(_TRIES):
        if j := _read_journal(store_path):
            return j.old, j.old_base
        first = _read_files(store_path)
        if _read_journal(store_path):
            continue
        second = _read_files(store_path)
        if first != second or _read_journal(store_path):
            continue
        curation, units, graph = (None if b is None else b.decode("utf-8", "replace").strip()
                                  for b in second[:3])
        head, *_, base = _state_paths(store_path)
        if curation is not None and not re.fullmatch(_HEX64, curation):
            raise CurationStateError(f"{head} is damaged: it names no decision set")
        return Ids(curation, units or None, graph or None), _parse(base, _BASE, second[3])
    raise CurationStateError(f"{store_path}: the HEADs changed during each of {_TRIES} readings")


def serving(store_path: Path) -> Ids:
    """The ids every reader uses: one consistent set, also during a move."""
    return _state(store_path)[0]


def read_base(store_path: Path) -> Base | None:
    """The base of the decision set in force (during a move, of the old one)."""
    return _state(store_path)[1]


def in_force(store_path: Path, snapshot: str) -> str | None:
    """The curation id in force for `snapshot`, or None: a set applies only to the snapshot it
    was applied to, so after an ingest there is none until it is applied again."""
    ids, base = _state(store_path)
    return ids.curation if base is not None and base.snapshot == snapshot else None


# -- moving ----------------------------------------------------------------------------------

def _hashes_to(path: Path, id_: str) -> bool:
    data = _bytes(path)
    return data is not None and hashlib.sha256(data).hexdigest() == id_


def _absent(store_path: Path, ids: Ids) -> list[str]:
    """The parts of `ids` whose manifest does not exist or does not hash to its id."""
    s = Path(store_path)
    found = {
        "curation": lambda i: [_set_path(s, i)],
        "units": lambda i: (s / "units").glob(f"*/units-{i[:16]}.json"),
        "graph": lambda i: [s / "graph" / "builds" / i / "manifest.json"],
    }
    return [part for part, id_ in asdict(ids).items() if id_ is not None and not (
        re.fullmatch(_HEX64, id_) and any(_hashes_to(p, id_) for p in found[part](id_)))]


def _settle(store_path: Path, ids: Ids, base: Base | None) -> None:
    """With the journal in place: write the HEADs and the base, then delete the journal."""
    heads = [None if i is None else f"{i}\n".encode() for i in (ids.curation, ids.units, ids.graph)]
    data = [*heads, None if base is None else _json(asdict(base))]
    for path, content in zip(_state_paths(store_path), data, strict=True):
        _put(path, content)
    _put(_journal_path(store_path), None)


def move(store_path: Path, new: Ids, base: Base | None) -> None:
    """Move the three HEADs and the base together; an id (or base) of None deletes its file.
    Refused, with nothing changed, when a manifest `new` names is missing or altered, or when an
    earlier move is unfinished (`recover` first)."""
    if _read_journal(store_path):
        raise CurationStateError(f"{store_path}: an earlier move is unfinished; recover it first")
    if absent := _absent(store_path, new):
        raise CurationStateError(f"{store_path}: missing or altered manifest: "
                                 f"{', '.join(absent)}")
    old, old_base = _state(store_path)
    path = _journal_path(store_path)
    part = path.with_name(f"{path.name}.part")
    # on disk before it has its name: a journal is never half written, not even by a power failure
    write_atomic(part, _json(asdict(_Journal(old, new, old_base, base))))
    _sync(part)
    os.replace(part, path)
    _sync(path.parent)
    _sync(Path(store_path))  # `curation/` itself may be new
    _settle(store_path, new, base)


def recover(store_path: Path) -> Literal["none", "finished", "undone"]:
    """Settle a move that was stopped: finish it when every manifest it moves to is there,
    otherwise restore the old ids. Every command that writes calls this first."""
    j = _read_journal(store_path)
    if j is None:
        return "none"
    if _absent(store_path, j.new):
        _settle(store_path, j.old, j.old_base)
        return "undone"
    _settle(store_path, j.new, j.new_base)
    return "finished"
