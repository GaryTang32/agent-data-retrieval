"""Proposals: their files, their rules, and who sees which (Phase 6 spec §7, §9).

    <store>/curation/proposals/<proposal_id>.json   a proposal (canonical JSON, write-once)
    <store>/curation/decisions.jsonl                the decisions on them (`decide.py` writes it)
    <store>/curation/decisions.lock                 held (`flock`) while either is written

Who sees which is worked out in `view.py`, what a proposal must hold in `rules.py` and what it
changes in `effects.py`.

A proposal's text is untrusted. It is stored as it was given and only `escaped` text is printed;
every message of a CurationError is escaped."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ValidationError

from adr_store.curation.audit import Caller
from adr_store.curation.effects import before_after, effect_note
from adr_store.curation.model import (
    Decision,
    Proposal,
    Span,
    canonical,
    content_key,
    proposal_id,
)
from adr_store.curation.rules import answers, check
from adr_store.curation.shape import (
    CHANGE,
    TARGET,
    CurationError,
    day,
    escaped,
    is_id,
    misshapen,
    utc_time,
)
from adr_store.curation.state import CURATION_DIR, read_bytes, sync_path, writing
from adr_store.curation.view import REFUSED, ProposalFileError, View, open_store, reading
from adr_store.store import StoreError, _write_once

__all__ = ["CHANGE", "REFUSED", "TARGET", "CurationError", "Entry", "Status", "before_after",
           "content_of", "effect_note", "entries", "escaped", "find", "propose", "quote",
           "timestamp", "validate"]

Status = Literal["open", "approved", "rejected", "withdrawn"]
LOCK = "decisions.lock"
MIN_PREFIX = 8      # characters of an id that stand for the whole of it
# (what is done to a proposal of a status) -> its status then; anything else is refused
NEXT: dict[tuple[Status, str], Status] = {
    ("open", "approve"): "approved",
    ("open", "reject"): "rejected",
    ("approved", "withdraw"): "withdrawn",
}


@dataclass(frozen=True)
class Entry:
    """A proposal with the decisions on it, in the order they were made."""

    pid: str
    proposal: Proposal
    status: Status
    decisions: tuple[Decision, ...]


def timestamp(now: datetime) -> str:
    """The recorded time of a proposal or a decision: UTC, `2026-12-28T10:00:00Z`."""
    if now.utcoffset() is None:
        raise ValueError(f"a time without a zone: {now}")
    return now.astimezone(UTC).isoformat().replace("+00:00", "Z")


# -- the files -------------------------------------------------------------------------------------

def _record[T: BaseModel](type_: type[T], data: bytes, where: str) -> T:
    """The record whose stored bytes are `data`; StoreError, which quotes nothing of them, for
    any other bytes."""
    try:
        record = type_.model_validate_json(data)
        if canonical(record) != data:
            raise StoreError(f"{where}: not canonical JSON (sorted keys, compact, one newline)")
    except ValidationError as e:
        raise StoreError(f"{where}: not a {type_.__name__.lower()} ({e.errors()[0]['msg']})"
                         ) from e
    except UnicodeEncodeError as e:
        raise StoreError(f"{where}: not a {type_.__name__.lower()} (it holds no text)") from e
    return record


def _dir(store_path: Path) -> Path:
    return Path(store_path) / CURATION_DIR / "proposals"


def log_path(store_path: Path) -> Path:
    return Path(store_path) / CURATION_DIR / "decisions.jsonl"


def _read_proposals(store_path: Path) -> dict[str, Proposal]:
    """Every proposal by its id; each file must hold the bytes its name is the hash of. A file of
    another name (a temporary one that a stop left) is none. ProposalFileError for a damaged one."""
    try:
        names = sorted(os.listdir(_dir(store_path)))
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise StoreError(f"{_dir(store_path)} is unreadable: {e}") from e
    out = {}
    for name in names:
        pid = name.removesuffix(".json")
        if name == pid or not is_id(pid):
            continue
        file = _dir(store_path) / name
        try:
            data = read_bytes(file)
            if data is None or hashlib.sha256(data).hexdigest() != pid:
                raise StoreError(f"{file}: its content does not hash to its name")
            p = _record(Proposal, data, str(file))
            if (problem := misshapen(p)) is not None:
                raise StoreError(f"{file}: {problem}")
        except StoreError as e:
            raise ProposalFileError(str(e)) from e
        out[pid] = p
    return out


def read_log(store_path: Path) -> list[Decision]:
    """The decisions, one per line. A last line without its newline is what a stop left of a
    decision that was never reported as made: it is none, and the next writer cuts it off. Any
    other line that is no decision is refused with its number."""
    path = log_path(store_path)
    *lines, _torn = (read_bytes(path) or b"").split(b"\n")
    return [_record(Decision, line + b"\n", f"{path}:{n}") for n, line in enumerate(lines, 1)]


def all_entries(store_path: Path) -> list[Entry]:
    """Every proposal of the store with its status, the oldest first, whoever may see it."""
    # the log first: a proposal is written before any decision on it
    log = read_log(store_path)
    proposals = _read_proposals(store_path)
    status: dict[str, Status] = dict.fromkeys(proposals, "open")
    made: dict[str, list[Decision]] = {pid: [] for pid in proposals}
    for n, d in enumerate(log, 1):
        where = f"{log_path(store_path)}:{n}"
        if d.proposal_id not in proposals:
            raise StoreError(f"{where}: the file of the proposal it decides on is missing")
        next_ = NEXT.get((status[d.proposal_id], d.action))
        if next_ is None:
            raise StoreError(f"{where}: {d.action} of a proposal that is "
                             f"{status[d.proposal_id]}")
        status[d.proposal_id] = next_
        made[d.proposal_id].append(d)
    return sorted((Entry(pid, p, status[pid], tuple(made[pid])) for pid, p in proposals.items()),
                  key=lambda e: (utc_time(e.proposal.proposed_at), e.pid))


# -- what a caller sees ----------------------------------------------------------------------------

def entries(store_path: Path, caller: Caller) -> list[Entry]:
    """The proposals that `caller` can see, the oldest first; all of them for the operator."""
    with reading(caller):
        view = View(store_path, caller)
        return [e for e in all_entries(view.path) if view.shows(e.proposal)]


def find(visible: list[Entry], pid: str) -> Entry:
    """The one of `visible` whose id is or begins with `pid`; CurationError when there is none, or
    more than one."""
    found = [e for e in visible if e.pid.startswith(id_prefix(pid, "proposal"))]
    if len(found) == 1:
        return found[0]
    raise CurationError(f"{pid} begins the ids of {len(found)} proposals: give more of it"
                        if found else f"there is no proposal {pid}")


def id_prefix(id_: str, what: str) -> str:
    if len(id_) < MIN_PREFIX:
        raise CurationError(f"give at least {MIN_PREFIX} characters of the id of a {what}")
    return id_


def quote(store_path: Path, caller: Caller, doc_id: str, start: int, end: int) -> Span:
    """The span as evidence, quoted from the document that is or begins with `doc_id`."""
    with reading(caller):
        view = View(store_path, caller)
        found = [d for d in view.docs if d.startswith(id_prefix(doc_id, "document"))]
        if len(found) != 1:
            raise CurationError(f"{doc_id} begins the ids of {len(found)} documents: give more of "
                                f"it" if found else f"there is no document {doc_id}")
        text = view.store.text(found[0])
        if end > len(text):
            raise CurationError(f"document {doc_id} has {len(text)} characters: it holds no span "
                                f"that ends at {end}")
        return Span(doc_id=found[0], start=start, end=end, quote=text[start:end])


def validate(store_path: Path, caller: Caller, p: Proposal, view: View | None = None) -> None:
    """CurationError, with one reason, unless `caller` can propose `p`. `view` is the store as the
    caller sees it, when it was read already."""
    if caller.name is None:
        raise CurationError("a proposal carries a person's name: give it with --as")
    if p.proposer != caller.name:
        raise CurationError("the proposer is not the caller")
    with reading(caller):
        view = View(store_path, caller) if view is None else view
        if (problem := misshapen(p)) is not None:
            raise CurationError(problem)
        check(view, p, day(p))
        answers(view, p)


def content_of(p: Proposal) -> str:
    """`content_key`, whatever the order of the quotes."""
    return content_key(p.model_copy(update={"evidence": sorted(
        p.evidence, key=lambda s: (s.doc_id, s.start, s.end))}))


def propose(store_path: Path, caller: Caller, p: Proposal, view: View | None = None) -> str:
    """Write the proposal; its id, or that of an open one of the same content that the caller can
    see. CurationError, with nothing written, when it does not hold (`validate`)."""
    validate(store_path, caller, p, view)
    path, pid = Path(store_path), proposal_id(p)
    with reading(caller), writing(path, LOCK):
        for e in entries(path, caller):
            if e.status == "open" and content_of(e.proposal) == content_of(p):
                return e.pid
            if e.pid == pid:
                raise CurationError(f"proposal {pid} was already made, and is {e.status}")
        open_store(path, caller)        # still at the snapshot of the caller's documents
        file = _dir(path) / f"{pid}.json"
        _write_once(file, canonical(p))
        for made in (file, file.parent, file.parent.parent):
            sync_path(made)
    return pid
