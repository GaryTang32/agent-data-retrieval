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
    <store>/applicability/<snapshot>/curated-<curation_id[:16]>-<overlay_id[:16]>.json
                                                 validity dates of a decision set, addressed by
                                                 their content

`move` writes the journal, then `MOVE`, `curation/HEAD`, `units/HEAD`, `graph/HEAD` and
`base.json`, then deletes the journal. The journal is the commit point. While it exists every
reader gets the old ids it names (`serving`), and the next command that moves a HEAD calls
`recover`, which finishes the move, or undoes it when a build the move names is not there. The
journal is on disk before the first HEAD moves, and the HEADs are on disk before it is deleted, so
after a power failure too a move is whole, or its journal is there. The files of the builds are not
forced to disk before a move, so a power failure can take some of them: a manifest that is lost
while the journal is there makes `recover` undo the move, and what else is lost shows as a damaged
build, which `adr audit` reports with its repair.

Every move has its own token, on disk in `MOVE` before its first HEAD, so a reader can tell that
moves ran while it read even when they left the files as they were (`read_state`). An undo leaves
the undone move's token there: putting the earlier one back would hide the move. `move` and
`recover` run one at a time, each waiting for the other's lock; readers take no lock, but for an
audit that asks whether it is free (`stopped`). The units and graph gates move their HEAD by `move`
too (`gate_start`, `gate_move`), except in a store without `curation/`, where they write that one
file, without journal, token or lock.

What moves a HEAD first reads the state (`start`), then works for minutes on what it read. `move`
gets that `Start` and compares it with the files under the lock: when anything changed meanwhile it
refuses. A `Start` can also be of a damaged state. A move from one replaces the damaged files and
keeps them beside the new ones, as `<name>.damaged-<n>`.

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

from adr_store.curation.model import CurationRef, DecisionSet, canonical, curation_id, json_bytes
from adr_store.records import _HEX64
from adr_store.store import Store, StoreError, _write_once, write_atomic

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


@dataclass(frozen=True)
class Start:
    """What the state was when a command began. `ids` and `base` are what its files say, None for
    what a damaged one should have said."""

    ids: Ids
    base: Base | None
    damaged: tuple[Path, ...]       # files of the state itself that say nothing
    unfinished: bool                # a move was stopped, or is running
    files: tuple[tuple[Path, bytes | bool | None], ...]     # as `_raw` gives them

    @property
    def sound(self) -> bool:
        """Whether readers can be served from it; a set and its base belong together."""
        return not self.damaged and (self.ids.curation is None) == (self.base is None)


@dataclass(frozen=True)
class NewBase:
    """What a gate found on the base of a curated candidate that is not the one in force: decisions
    can mask in the candidate what the base lost, and a withdrawal serves the base."""

    id: str
    current: str | None         # the base in force
    flips: tuple[str, ...]      # hit on the base in force, missed by the new one (sorted)
    n: int                      # the cases compared
    note: str | None            # why the two were not compared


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


def _raw(path: Path) -> bytes | bool | None:
    """The bytes of the file; None: there is none; False: it cannot be read."""
    try:
        return read_bytes(path)
    except CurationStateError:
        return False


def _aside(path: Path) -> Path:
    """Move a damaged file or directory to a free name beside it, `<name>.damaged-<n>`."""
    n = 1
    while (to := path.with_name(f"{path.name}.damaged-{n}")).exists():
        n += 1
    os.rename(path, to)
    sync_path(path.parent)
    return to


def _keep_aside(path: Path) -> Path:
    """The damaged file `path` under a free name beside it too (`_aside`), and still under its own
    until it is replaced. One that cannot have two names, a directory or a file on a file system
    without links, is moved."""
    for other in path.parent.glob(f"{path.name}.damaged-*"):
        if other.samefile(path):
            return other        # by a command that was stopped before it replaced the file
    n = 1
    while (to := path.with_name(f"{path.name}.damaged-{n}")).exists():
        n += 1
    try:
        os.link(path, to)
    except OSError:
        return _aside(path)
    sync_path(path.parent)
    return to


def set_aside(store_path: Path, path: Path) -> Path:
    """`path`, a damaged file of the curation layer, moved out of the way of a new one; its new
    name."""
    with writing(store_path):
        return _aside(path)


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


def curated_overlay_path(store_path: Path, snapshot: str, curation_id: str, overlay_id: str
                         ) -> Path:
    """A curated applicability overlay of a decision set, beside the derived one. One set has
    several when its dates were worked out from other derived dates, or by other code: the units
    built with one name it (`applicability` in their manifest)."""
    if not snapshot or Path(snapshot).name != snapshot or snapshot in (".", ".."):
        raise CurationStateError(f"not a snapshot name: {snapshot!r}")
    return (Path(store_path) / "applicability" / snapshot
            / f"curated-{_check_id(curation_id)[:16]}-{_check_id(overlay_id)[:16]}.json")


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
    moves can leave the same mix twice; they are compared because in a store without
    `curation/` the units and graph gates move a HEAD without a journal. A HEAD's text is given as
    it stands (a units or graph HEAD that names nothing is for its loader to refuse), except that a
    damaged `curation/HEAD` is refused here."""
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


def _moved(ids: Ids, old: Ids | None) -> Ids:
    """`ids` without the parts that are those of `old`: a move leaves these as they are, so it does
    not ask whether they are whole."""
    return ids if old is None else Ids(**{
        part: None if id_ == getattr(old, part) else id_ for part, id_ in asdict(ids).items()})


@contextmanager
def writing(store_path: Path, lock_name: str = "lock") -> Iterator[None]:
    """Hold a lock of the store's `curation/` directory (default: that of `move` and `recover`),
    waiting for it; a process that dies releases it."""
    path = _dir(store_path) / lock_name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _fit(path: Path, data: bytes | bool | None, type_: TypeAdapter | None) -> bool:
    """Whether a file of the curation state that holds `data` (`_raw`) is absent or says what it
    should (`type_` None: a HEAD)."""
    if not isinstance(data, bytes):
        return data is None
    if type_ is None:
        return re.fullmatch(_HEX64, data.decode("utf-8", "replace").strip()) is not None
    try:
        _parse(path, type_, data)
    except CurationStateError:
        return False
    return True


def _damaged(store_path: Path, data: dict[Path, bytes | bool | None]) -> list[Path]:
    """The files of the curation state that are damaged, as their contents `data` say."""
    head, *_, base = _state_paths(store_path)
    move = _move_path(store_path)
    return [move] * (data[move] is False) + [p for p, type_ in (
        (head, None), (base, _BASE), (_journal_path(store_path), _JOURNAL))
        if not _fit(p, data[p], type_)]


def _settle(store_path: Path, token: str, ids: Ids, base: Base | None) -> list[Path]:
    """With the journal in place: write the move's token, the HEADs and the base, then delete the
    journal. Damaged files of the state are kept; their new names."""
    head, *_, file = _state_paths(store_path)
    kept = [_aside(p) for p in _damaged(store_path, {p: _raw(p) for p in (
        _move_path(store_path), _journal_path(store_path), head, file)})]
    _put(_move_path(store_path), f"{token}\n".encode())
    heads = [None if i is None else f"{i}\n".encode() for i in (ids.curation, ids.units, ids.graph)]
    data = [*heads, None if base is None else json_bytes(asdict(base))]
    for path, content in zip(_state_paths(store_path), data, strict=True):
        if content is None and not (_build_head(path) or b"").strip() and path.exists():
            continue        # a units or graph HEAD that names nothing, for `adr audit` to report
        _put(path, content)
    _put(_journal_path(store_path), None)
    return kept


def start(store_path: Path) -> Start:
    """The state as it is, whatever is damaged (`Start`). When a move runs during the reading the
    files may be of two states; `move` then refuses, since the token changed."""
    s = Path(store_path)
    head, units, graph, base = _state_paths(s)
    files = tuple((p, _raw(p)) for p in (_move_path(s), _journal_path(s), head, units, graph, base,
                                         s / "tables" / "HEAD", s / "HEAD"))
    data = dict(files)
    damaged = tuple(_damaged(s, data))
    if data[_journal_path(s)] is not None and _journal_path(s) not in damaged:
        j = _JOURNAL.validate_json(data[_journal_path(s)])
        return Start(j.old, j.old_base, damaged, True, files)

    def text(path: Path) -> str | None:
        content = data[path]
        return None if path in damaged or not content else (
            content.decode("utf-8", "replace").strip() or None)

    return Start(Ids(text(head), text(units), text(graph)),
                 None if base in damaged or data[base] is None else _BASE.validate_json(data[base]),
                 damaged, False, files)


def stopped(store_path: Path) -> bool:
    """Whether a move was stopped and waits for `recover`. One that is running holds the lock."""
    if not _journal_path(store_path).exists():
        return False
    try:
        with (_dir(store_path) / "lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError:
        pass        # without that file nothing runs
    return _journal_path(store_path).exists()


def move(store_path: Path, new: Ids, base: Base | None, *, start: Start | None = None
         ) -> tuple[Path, ...]:
    """Move the three HEADs and the base together; an id (or base) of None deletes its file.
    Waits for another `move` or `recover` to end. Refused, with nothing changed, when a decision
    set has no base or a base no set (`serving` would refuse either), when a manifest that it moves
    to is missing or altered, or when an earlier move is unfinished (`recover` first).

    With `start`, the state that `new` was made from, it is refused too when any file of the state
    changed since, or the HEAD of the store or its tables. Such a move can start from a damaged
    state; it returns the names that the damaged files got.

    When a file cannot be written (a full disk), the CurationStateError says what that left."""
    try:
        return _move(store_path, new, base, start)
    except OSError as e:
        raise CurationStateError(f"{store_path}: {_left(store_path, new, base)} "
                                 f"({e.strerror or e})") from e


def _left(store_path: Path, new: Ids, base: Base | None) -> str:
    """What a move to `new` that could not write a file left."""
    s = start(store_path)
    if s.unfinished:
        return ("the move was stopped half way and is pending. Mend the cause; the next `adr "
                "curate apply`, or another command that builds or promotes units or a graph, then "
                "finishes it")
    if s.sound and (s.ids, s.base) == (new, base):
        return "the move is made, but it is not sure that all of it is on disk"
    return "nothing was moved. Mend the cause, then run the command again"


def _move(store_path: Path, new: Ids, base: Base | None, start: Start | None
          ) -> tuple[Path, ...]:
    if new.curation is not None and base is None:
        raise CurationStateError(f"{store_path}: a decision set needs the base it was applied to")
    if new.curation is None and base is not None:
        raise CurationStateError(f"{store_path}: a base is that of a decision set, and none is "
                                 f"given")
    with writing(store_path):
        if start is not None and (changed := [
                p for p, content in start.files if _raw(p) != content]):
            raise CurationStateError(
                f"{store_path}: {changed[0].relative_to(store_path)} changed since the command "
                f"began; nothing was moved: run the command again")
        journal = _journal_path(store_path)
        if (start is None or journal not in start.damaged) and _read_journal(store_path):
            raise CurationStateError(f"{store_path}: an earlier move is unfinished; recover it "
                                     f"first")
        if absent := _absent(store_path, new if start is None else _moved(new, start.ids)):
            raise CurationStateError(f"{store_path}: missing or altered manifest: "
                                     f"{', '.join(absent)}")
        for head, id_ in zip(_state_paths(store_path)[1:3], (new.units, new.graph), strict=True):
            if start is None or id_ is not None:
                read_bytes(head)  # an unreadable one is refused: it cannot be replaced
        if start is None:
            old, old_base = read_state(store_path)
        elif start.sound:
            old, old_base = start.ids, start.base
        else:       # there is nothing whole to serve, or to return to
            old, old_base = new, base
        j = _Journal(uuid.uuid4().hex, old, new, old_base, base)
        part = journal.with_name(f"{journal.name}.part")
        # on disk before it has its name: a journal is never half written, not even by a power
        # failure
        write_atomic(part, json_bytes(asdict(j)))
        sync_path(part)
        kept = [_keep_aside(journal)] if start is not None and journal in start.damaged else []
        os.replace(part, journal)
        sync_path(journal.parent)
        sync_path(Path(store_path))  # `curation/` itself may be new
        return tuple(kept + _settle(store_path, j.token, new, base))


def gate_start(store_path: Path, candidate: str, of: CurationRef | None, snapshot: str
               ) -> Start | None:
    """The state from which a gate moves the HEAD of a part to `candidate`, a build of `snapshot`
    whose manifest says `of`; None in a store without `curation/`, for a derived candidate: the gate
    then writes that one file. Refused (CurationStateError) when the candidate is not a build of the
    decision set in force for the store's snapshot, or of none when there is none: only `adr curate
    apply` changes which decisions are in force."""
    if of is None and not _dir(store_path).is_dir():
        return None
    s = start(store_path)
    if s.unfinished:
        raise CurationStateError(f"{store_path}: an earlier move is unfinished; recover it first")
    if not s.sound:
        raise CurationStateError(f"{store_path}: the curation state is damaged, so the decision "
                                 f"set in force is not known; `adr audit` says how to repair it "
                                 f"(`adr curate apply`)")
    at = Store.open(store_path).snapshot_id
    wanted = None if s.base is None or s.base.snapshot != at else s.ids.curation
    if (None if of is None else of.id) != wanted or of is not None and snapshot != at:
        raise CurationStateError(
            f"{candidate[:12]} is a build "
            f"{'without decisions' if of is None else f'of decision set {of.id[:12]}'} for "
            f"snapshot {snapshot[:12]}, and in force for the store's snapshot {at[:12]} is "
            f"{'none' if wanted is None else f'decision set {wanted[:12]}'}; HEAD is unchanged "
            f"(only `adr curate apply` changes the decisions in force)")
    return s


def still_without(store_path: Path) -> None:
    """For a gate that began without `curation/`, just before it writes its HEAD itself:
    CurationStateError when the directory is there now, since only a joint move may do so then."""
    if _dir(store_path).exists():
        raise CurationStateError(f"{store_path}: curation/ appeared while the gate compared the "
                                 f"builds; HEAD is unchanged: run the command again")


def gate_move(store_path: Path, part: Literal["units", "graph"], candidate: str,
              of: CurationRef | None, s: Start) -> None:
    """Move the HEAD of `part` to a candidate that a gate passed, from its `gate_start`; what a
    curated candidate was made from becomes the base of that part."""
    new = replace(s.ids, **{part: candidate})
    base = s.base if of is None or s.base is None else replace(s.base, **{part: of.base})
    if (new, base) != (s.ids, s.base):
        move(store_path, new, base, start=s)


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
        if _absent(store_path, _moved(j.new, j.old)):
            _settle(store_path, j.token, j.old, j.old_base)
            return "undone"
        _settle(store_path, j.token, j.new, j.new_base)
        return "finished"
