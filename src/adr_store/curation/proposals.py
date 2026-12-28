"""Proposals: their files, their rules, and who sees which (Phase 6 spec §7, §9).

    <store>/curation/proposals/<proposal_id>.json   a proposal (canonical JSON, write-once)
    <store>/curation/decisions.jsonl                the decisions on them (`decide.py` writes it)
    <store>/curation/decisions.lock                 held (`flock`) while either is written

**What a caller can see is all there is, for them.** A target, a quoted document, a finding or a
proposal they cannot see is refused in the words used for one that does not exist, and the search
for an identical open proposal, a list and an id's prefix are worked out on what they see. A
proposal is visible to who sees its target and all its evidence. Two rules keep what it says inside
that: but for a waiver, whose evidence is its finding's, a proposal quotes only its target's
document and the other versions of it, which share its access (P14); and it answers a finding of
the proposer's only when it names every document the finding is about. A waiver without evidence
names no document, so it is visible to those whose own audit has its finding, on the day it was
proposed; one of a check of `STEWARD_ONLY` is visible to stewards only.

**What a proposal is checked against.** A decision set is always applied to the base, the uncurated
units (spec §8), so a target is looked up there and not among the units in use, where an applied
decision has already changed it. A finding is one of the units in use, as `adr audit` reports it,
with or without `--include-superseded`; one that is waived already is still a finding here.

A proposal's text is untrusted. It is stored as it was given and only `escaped` text is printed;
every message of a CurationError is escaped."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ValidationError

from adr_store.acl import AclDenied
from adr_store.applicability import chain_of
from adr_store.curation.audit import Caller
from adr_store.curation.checks import CHECKS, STEWARD_ONLY, AuditCtx, load_audit_ctx
from adr_store.curation.checks.common import UNREADABLE, is_text
from adr_store.curation.checks.references import references
from adr_store.curation.model import (
    Check,
    Decision,
    Finding,
    Kind,
    Proposal,
    Span,
    canonical,
    content_key,
    proposal_id,
)
from adr_store.curation.state import CURATION_DIR, Ids, _bytes, _sync, read_state, writing
from adr_store.records import _HEX64
from adr_store.store import Store, StoreError, _write_once
from adr_store.units.ecfr import provisions
from adr_store.units.envelope import Unit
from adr_store.units.overlay import _model_fields
from adr_store.units.tools_units import labels, reader_text

Status = Literal["open", "approved", "rejected", "withdrawn"]
LOCK = "decisions.lock"
MIN_PREFIX = 8      # characters of an id that stand for the whole of it
LABEL_MAX = 120
REFUSED = ("the proposals of this store cannot be read or checked for you now; a steward or the "
           "operator is told why")
TARGET: dict[Kind, tuple[str, ...]] = {
    "waive": ("finding_id", "check"),
    "set_end": ("doc_id",),
    "resolve_ref": ("doc_id", "canonical_ref", "target_ref", "k"),
    "add_alias": ("unit_id",),
    "retire": ("unit_id",),
    "confirm_field": ("unit_id", "field"),
    "review": ("unit_id",),
    "add_unit": ("doc_id",),
}
CHANGE: dict[Kind, tuple[str, ...]] = {
    "waive": ("reason",),
    "set_end": ("valid_to",),
    "resolve_ref": ("resolved_ref",),
    "add_alias": ("label",),
    "retire": (),
    "confirm_field": ("verdict",),
    "review": ("owner", "reviewed_at", "review_due"),
    "add_unit": ("type", "title", "body"),
}
# (what is done to a proposal of a status) -> its status then; anything else is refused
NEXT: dict[tuple[Status, str], Status] = {
    ("open", "approve"): "approved",
    ("open", "reject"): "rejected",
    ("approved", "withdraw"): "withdrawn",
}
# what a damaged file of the store raises where it is read
_DAMAGED = (StoreError, OSError, UnicodeDecodeError)


def escaped(text: str) -> str:
    """`text` as one line that a terminal shows as it is: control, format and separator characters
    (escape sequences, line breaks, bidirectional overrides) are written as `\\x1b` or `\\u202e`."""
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii")
                   for ch in text)


class CurationError(StoreError):
    """A proposal or decision is refused, for the one reason of the message."""

    def __init__(self, message: str):
        super().__init__(escaped(message))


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


# -- the shape of a proposal -----------------------------------------------------------------------

def _time(value: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.utcoffset() == timedelta(0) else None


def _is_date(v: Any) -> bool:
    if not isinstance(v, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", v, re.ASCII) is None:
        return False
    try:
        return date.fromisoformat(v) is not None
    except ValueError:
        return False


def _is_id(v: Any) -> bool:
    return isinstance(v, str) and re.fullmatch(_HEX64, v) is not None


def _is_line(v: Any) -> bool:
    """One line of text that is not blank."""
    return is_text(v) and v.splitlines() == [v] and bool(v.strip())


def _one_of(*values: str) -> tuple[Callable[[Any], bool], str]:
    return lambda v: v in values, f"one of {', '.join(values)}"


_TEXT = (is_text, "a text")
_DATE_OR_NULL = (lambda v: v is None or _is_date(v), "a date (YYYY-MM-DD) or null")
_VALUES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "finding_id": (_is_id, "the id of a finding (64 hex digits)"),
    "check": _one_of(*get_args(Check)),
    "doc_id": _TEXT, "unit_id": _TEXT, "canonical_ref": _TEXT, "target_ref": _TEXT,
    "k": (lambda v: type(v) is int and v >= 0, "a number from 0"),
    "field": _TEXT,
    "reason": _one_of("source_fault", "not_a_fault", "accepted"),
    "valid_to": (_is_date, "a date (YYYY-MM-DD)"),
    "resolved_ref": _TEXT, "label": _TEXT,
    "verdict": _one_of("verified", "null"),
    "owner": (lambda v: v is None or _is_line(v), "one line of text or null"),
    "reviewed_at": _DATE_OR_NULL, "review_due": _DATE_OR_NULL,
    "type": _one_of("concept", "faq"),
    "title": _TEXT,
    "body": (lambda v: is_text(v) and bool(v.strip()), "a text that is not blank"),
}


def _misshapen(p: Proposal) -> str | None:
    """Why `p` is no proposal of its kind, whatever the store holds, if so. The code that reads
    proposals relies on it."""
    for name, keys, got in (("target", TARGET[p.kind], p.target),
                            ("change", CHANGE[p.kind], p.change)):
        if set(got) != set(keys):
            return (f"the {name} of {p.kind} must be an object of exactly {', '.join(keys)}"
                    if keys else f"the {name} of {p.kind} must be an empty object")
        for key in keys:
            fits, what = _VALUES[key]
            if not fits(got[key]):
                return f"{name}.{key} is not {what}"
    if p.kind == "review" and all(v is None for v in p.change.values()):
        return f"review changes at least one of {', '.join(CHANGE['review'])}"
    if p.reason is not None and not is_text(p.reason):
        return "the reason is not a text"
    if not is_text(p.proposer):
        return "the proposer is not a text"
    if p.answers is not None and not _is_id(p.answers):
        return "what it answers is not an id (64 hex digits): answers"
    if _time(p.proposed_at) is None:
        return "proposed_at is not a time in UTC"
    if not all(is_text(s.doc_id) and is_text(s.quote) for s in p.evidence):
        return "a quote of the evidence is not a text"
    return None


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
    another name (a temporary one that a stop left) is none."""
    try:
        names = sorted(os.listdir(_dir(store_path)))
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise StoreError(f"{_dir(store_path)} is unreadable: {e}") from e
    out = {}
    for name in names:
        pid = name.removesuffix(".json")
        if name == pid or not _is_id(pid):
            continue
        file = _dir(store_path) / name
        data = _bytes(file)
        if data is None or hashlib.sha256(data).hexdigest() != pid:
            raise StoreError(f"{file}: its content does not hash to its name")
        p = _record(Proposal, data, str(file))
        if (problem := _misshapen(p)) is not None:
            raise StoreError(f"{file}: {problem}")
        out[pid] = p
    return out


def _read_log(store_path: Path) -> list[Decision]:
    """The decisions, one per line. A last line without its newline is what a stop left of a
    decision that was never reported as made: it is none, and the next writer cuts it off. Any
    other line that is no decision is refused with its number."""
    path = log_path(store_path)
    *lines, _torn = (_bytes(path) or b"").split(b"\n")
    return [_record(Decision, line + b"\n", f"{path}:{n}") for n, line in enumerate(lines, 1)]


def all_entries(store_path: Path) -> list[Entry]:
    """Every proposal of the store with its status, the oldest first, whoever may see it."""
    # the log first: a proposal is written before any decision on it
    log = _read_log(store_path)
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
                  key=lambda e: (_time(e.proposal.proposed_at), e.pid))


# -- what a caller sees ----------------------------------------------------------------------------

@contextmanager
def reading(caller: Caller) -> Iterator[None]:
    """Turn what a damaged store raises into a refusal: with the reason for a steward or the
    operator, and for anyone else the same words whatever the damage, as in an audit."""
    try:
        yield
    except CurationError:
        raise
    except _DAMAGED as e:
        text = str(e) if isinstance(e, StoreError) else f"{type(e).__name__}: {e}"
        raise CurationError(text if caller.steward else REFUSED) from e


def open_store(store_path: Path, caller: Caller) -> Store:
    """The store at its current snapshot; AclDenied F2 when the caller's documents were worked
    out for another."""
    try:
        store = Store.open(store_path)
    except UNREADABLE as e:
        raise StoreError(str(e)) from e
    if caller.docs is not None and caller.snapshot != store.snapshot_id:
        raise AclDenied("F2", f"the store is no longer at content snapshot "
                              f"{str(caller.snapshot)[:12]}, for which the caller's access was "
                              f"worked out; run the command again")
    return store


class View:
    """The store as `caller` sees it, each part read when it is first asked for."""

    def __init__(self, store_path: Path, caller: Caller):
        self.path, self.caller = Path(store_path), caller
        self.store = open_store(self.path, caller)
        known = frozenset(self.store.doc_ids())
        self.docs = known if caller.docs is None else known & caller.docs

    @cached_property
    def _units_ids(self) -> tuple[str | None, str | None]:
        """(The units in use, those a decision set is applied to.)"""
        ids, base = read_state(self.path)
        applied = (ids.curation is not None and base is not None
                   and base.snapshot == self.store.snapshot_id)
        return ids.units, base.units if applied else ids.units

    def _load(self, units_id: str | None) -> AuditCtx:
        try:
            ctx = load_audit_ctx(self.path, docs=self.caller.docs, as_of=date.min,
                                 ids=Ids(None, units_id, None), read_golden=self.caller.steward)
        except UNREADABLE as e:
            raise StoreError(str(e) if isinstance(e, StoreError) else
                             f"{type(e).__name__}: {e}") from e
        if ctx.store.snapshot_id != self.store.snapshot_id:
            raise StoreError("the units in use are of another snapshot than the store's; build "
                             "and promote units first (`adr units build`, `adr units gate`)")
        return ctx

    @cached_property
    def _in_use(self) -> AuditCtx:
        return self._load(self._units_ids[0])

    @cached_property
    def base(self) -> AuditCtx:
        in_use, base = self._units_ids
        return self._in_use if base == in_use else self._load(base)

    def finding(self, id_: str, as_of: date, checks: Iterable[Check]) -> Finding | None:
        """The finding of `checks` with this id, as the caller's audit gives it on `as_of`: that
        of the default audit, or if there is none, of one with superseded documents."""
        for check in checks:
            if check in STEWARD_ONLY and not self.caller.steward:
                continue
            for wide in (False, True):
                ctx = replace(self._in_use, as_of=as_of, include_superseded=wide)
                for f in CHECKS[check](ctx):
                    if f.finding_id == id_:
                        return f
        return None

    def unit(self, unit_id: str) -> Unit:
        for u in self.base.units:
            if u.unit_id == unit_id:
                return u
        raise CurationError(f"there is no unit {unit_id}")

    def document(self, doc_id: str) -> str:
        if doc_id not in self.docs:
            raise CurationError(f"there is no document {doc_id}")
        return doc_id

    def shows(self, p: Proposal) -> bool:
        """Whether the caller can see the proposal (module docstring)."""
        if self.caller.docs is None:
            return True
        if p.kind == "waive":
            check = p.target["check"]
            if check in STEWARD_ONLY and not self.caller.steward:
                return False
            if not p.evidence:
                try:
                    return self.finding(p.target["finding_id"], _day(p), [check]) is not None
                except _DAMAGED:
                    return False        # a refusal would tell that there is such a proposal
        return _about(p.target, p.evidence) <= {d[:16] for d in self.docs}


def _day(p: Proposal) -> date:
    at = _time(p.proposed_at)
    assert at is not None       # `_misshapen`
    return at.date()


def _about(named: Mapping[str, Any], evidence: Iterable[Span]) -> set[str]:
    """The documents that a proposal's target or a finding's subject names, and those of the
    evidence, each by the 16 digits that a unit's id ends with."""
    docs = [s.doc_id for s in evidence]
    docs += [r["doc_id"] for r in (named, *named.get("values", ()), *named.get("rows", ()))
             if "doc_id" in r]
    units = [*named.get("unit_ids", ()), *([named["unit_id"]] if "unit_id" in named else ())]
    return {d[:16] for d in docs} | {u.rsplit("/", 1)[-1] for u in units}


def entries(store_path: Path, caller: Caller) -> list[Entry]:
    """The proposals that `caller` can see, the oldest first; all of them for the operator."""
    with reading(caller):
        view = View(store_path, caller)
        return [e for e in all_entries(view.path) if view.shows(e.proposal)]


def find(visible: list[Entry], pid: str) -> Entry:
    """The one of `visible` whose id is or begins with `pid`; CurationError when there is none, or
    more than one."""
    found = [e for e in visible if e.pid.startswith(_prefix(pid, "proposal"))]
    if len(found) == 1:
        return found[0]
    raise CurationError(f"{pid} begins the ids of {len(found)} proposals: give more of it"
                        if found else f"there is no proposal {pid}")


def _prefix(id_: str, what: str) -> str:
    if len(id_) < MIN_PREFIX:
        raise CurationError(f"give at least {MIN_PREFIX} characters of the id of a {what}")
    return id_


def quote(store_path: Path, caller: Caller, doc_id: str, start: int, end: int) -> Span:
    """The span as evidence, quoted from the document that is or begins with `doc_id`."""
    with reading(caller):
        view = View(store_path, caller)
        found = [d for d in view.docs if d.startswith(_prefix(doc_id, "document"))]
        if len(found) != 1:
            raise CurationError(f"{doc_id} begins the ids of {len(found)} documents: give more of "
                                f"it" if found else f"there is no document {doc_id}")
        text = view.store.text(found[0])
        if end > len(text):
            raise CurationError(f"document {doc_id} has {len(text)} characters: it holds no span "
                                f"that ends at {end}")
        return Span(doc_id=found[0], start=start, end=end, quote=text[start:end])


# -- the rules of a proposal -----------------------------------------------------------------------

def _sliced(view: View, evidence: list[Span]) -> None:
    for s in evidence:
        view.document(s.doc_id)
        if not s.quote:
            raise CurationError("a quote of the evidence is empty")
        if view.store.text(s.doc_id)[s.start:s.end] != s.quote:
            raise CurationError(f"document {s.doc_id} does not hold the quote at {s.start}-"
                                f"{s.end}")


def _quotes_from(view: View, p: Proposal, doc_id: str, *, versions: bool = False,
                 needed: bool = True) -> None:
    """The evidence is quotes of `doc_id` or, with `versions`, of a version of it."""
    if needed and not p.evidence:
        raise CurationError(f"{p.kind} needs a quote as evidence")
    _sliced(view, p.evidence)
    chain = chain_of(view.store.source(doc_id)) if versions else None
    for s in p.evidence:
        if s.doc_id != doc_id and (
                chain is None or chain_of(view.store.source(s.doc_id)) != chain):
            raise CurationError(f"{p.kind} takes quotes from the document itself"
                                f"{' or another version of it' if versions else ''} only, not "
                                f"from {s.doc_id}")


def _one_label(what: str, text: str) -> None:
    if not (_is_line(text) and len(text) <= LABEL_MAX and any(ch.isalnum() for ch in text)):
        raise CurationError(f"the {what} must be one line of 1 to {LABEL_MAX} characters with a "
                            f"letter or digit")


def _waive(view: View, p: Proposal, as_of: date, deciding: bool) -> None:
    id_, check = p.target["finding_id"], p.target["check"]
    f = view.finding(id_, as_of, [check])
    if f is None:
        raise CurationError(f"there is no finding {id_} of {check}")
    if "waive" not in f.repair:
        raise CurationError(f"waive does not settle a finding of {check}")
    _sliced(view, p.evidence)
    lacks = [s for s in f.evidence if s not in p.evidence]
    if deciding and lacks:
        # the steward sees more documents than the proposer did
        raise CurationError(
            f"the waiver does not hold all the evidence that finding {id_} has for you; it lacks "
            + ", ".join(f"{s.doc_id[:12]} {s.start}-{s.end}" for s in lacks)
            + "; reject it and propose one that does")
    if not deciding and (lacks or any(s not in f.evidence for s in p.evidence)):
        raise CurationError("the evidence of a waiver must be exactly the evidence of its "
                            "finding, as `adr audit --json` gives it")


def _set_end(view: View, p: Proposal) -> None:
    doc_id = view.document(p.target["doc_id"])
    env = view.base.envelopes.get(doc_id)
    if env is None:
        raise CurationError(f"there are no validity dates of document {doc_id}; run `adr "
                            f"applicability derive` first")
    if env.superseded_by is not None:
        raise CurationError(f"document {doc_id} has a newer version, with which it ends")
    if env.valid_from is not None and date.fromisoformat(p.change["valid_to"]) <= env.valid_from:
        raise CurationError(f"valid_to must be later than {env.valid_from}, the first day of the "
                            f"document")
    _quotes_from(view, p, doc_id)


def _resolve_ref(view: View, p: Proposal) -> None:
    doc_id = view.document(p.target["doc_id"])
    ref, target, k = (p.target[key] for key in ("canonical_ref", "target_ref", "k"))
    if not any((u.canonical_ref, x["target_ref"], n, x["resolution"]) == (
            ref, target, k, "dangling")
            for u, x, n in references(u for u in view.base.units if u.doc_id == doc_id)):
        raise CurationError(f"there is no such dead reference: {ref} to {target}, number {k}, in "
                            f"document {doc_id}")
    # as the units build resolves one: a section is there when a paragraph of it is
    to = p.change["resolved_ref"]
    found = [x for x in provisions(view.store, doc_id)
             if x.provision_id == to or x.provision_id.startswith(f"{to}(")]
    if not found:
        raise CurationError(f"document {doc_id} holds no provision {to}")
    _quotes_from(view, p, doc_id)
    start, end = min(x.start for x in found), max(x.end for x in found)
    if not all(start <= s.start and s.end <= end for s in p.evidence):
        raise CurationError(f"the evidence must be quoted from {to}")


def _add_alias(view: View, p: Proposal) -> None:
    unit, label = view.unit(p.target["unit_id"]), p.change["label"]
    if unit.type != "concept":
        raise CurationError(f"unit {unit.unit_id} is not a concept")
    _one_label("label", label)
    _quotes_from(view, p, unit.doc_id, versions=True)
    if not any(label.casefold() in s.quote.casefold() for s in p.evidence):
        raise CurationError("no quote of the evidence holds the label")


def _retire(view: View, p: Proposal) -> None:
    unit = view.unit(p.target["unit_id"])
    if p.reason is None or not p.reason.strip():
        raise CurationError("retire needs a reason")
    _quotes_from(view, p, unit.doc_id, versions=True, needed=False)


def _confirm_field(view: View, p: Proposal) -> None:
    unit, name = view.unit(p.target["unit_id"]), p.target["field"]
    field = _model_fields(unit).get(name)
    if field is None or field["value"] is None:
        raise CurationError(f"unit {unit.unit_id} has no model-written value {name}")
    _sliced(view, p.evidence)
    if {(s.doc_id, s.start, s.end) for s in p.evidence} != {
            (unit.doc_id, *q["span"]) for q in field["quotes"]}:
        raise CurationError(f"the evidence must be exactly the quotes of {name}")


def _review(view: View, p: Proposal) -> None:
    _quotes_from(view, p, view.unit(p.target["unit_id"]).doc_id, versions=True, needed=False)


def _add_unit(view: View, p: Proposal) -> None:
    doc_id = view.document(p.target["doc_id"])
    if p.change["type"] == "faq" and view.base.corpus != "bench":
        raise CurationError("an FAQ can be added to the bench corpus only")
    if p.change["type"] == "concept":
        _one_label("title", p.change["title"])
    elif not _is_line(p.change["title"]):
        raise CurationError("the title must be one line of text")
    _quotes_from(view, p, doc_id)


_RULES: dict[Kind, Callable[[View, Proposal], None]] = {
    "set_end": _set_end, "resolve_ref": _resolve_ref, "add_alias": _add_alias, "retire": _retire,
    "confirm_field": _confirm_field, "review": _review, "add_unit": _add_unit}


def check(view: View, p: Proposal, as_of: date, *, deciding: bool = False) -> None:
    """CurationError unless `p` holds on what `view` shows, on `as_of`. When a steward is
    `deciding`, a waiver must hold all the evidence they see, and may hold more."""
    if (problem := _misshapen(p)) is not None:
        raise CurationError(problem)
    if p.kind == "waive":
        _waive(view, p, as_of, deciding)
    else:
        _RULES[p.kind](view, p)


def _answers(view: View, p: Proposal) -> None:
    """A finding's id is the hash of what its documents share, so it tells who can work it out
    that the finding exists."""
    if p.answers is None or p.answers == p.target.get("finding_id"):
        return
    f = view.finding(p.answers, _day(p), CHECKS)
    if f is None:
        return      # a gap, or nothing the proposer can see: which of them is not said
    if p.kind not in f.repair:
        raise CurationError(f"{p.kind} does not settle a finding of {f.check}: leave out what it "
                            f"answers")
    if not _about(f.subject, f.evidence) <= _about(p.target, p.evidence):
        raise CurationError("the finding is about documents that this proposal does not name, and "
                            "who sees the proposal need not see them: leave out what it answers")


def validate(store_path: Path, caller: Caller, p: Proposal) -> None:
    """CurationError, with one reason, unless `caller` can propose `p`."""
    if caller.name is None:
        raise CurationError("a proposal carries a person's name: give it with --as")
    if p.proposer != caller.name:
        raise CurationError("the proposer is not the caller")
    with reading(caller):
        view = View(store_path, caller)
        if (problem := _misshapen(p)) is not None:
            raise CurationError(problem)
        check(view, p, _day(p))
        _answers(view, p)


def _content(p: Proposal) -> str:
    """`content_key`, whatever the order of the quotes."""
    return content_key(p.model_copy(update={"evidence": sorted(
        p.evidence, key=lambda s: (s.doc_id, s.start, s.end))}))


def propose(store_path: Path, caller: Caller, p: Proposal) -> str:
    """Write the proposal; its id, or that of an open one of the same content that the caller can
    see. CurationError, with nothing written, when it does not hold (`validate`)."""
    validate(store_path, caller, p)
    path, pid = Path(store_path), proposal_id(p)
    with reading(caller), writing(path, LOCK):
        for e in entries(path, caller):
            if e.status == "open" and _content(e.proposal) == _content(p):
                return e.pid
            if e.pid == pid:
                raise CurationError(f"proposal {pid} was already made, and is {e.status}")
        open_store(path, caller)        # still at the snapshot of the caller's documents
        file = _dir(path) / f"{pid}.json"
        _write_once(file, canonical(p))
        for made in (file, file.parent, file.parent.parent):
            _sync(made)
    return pid


# -- what it changes -------------------------------------------------------------------------------

def before_after(store_path: Path, p: Proposal) -> tuple[str, str]:
    """What the proposal changes, in words: before it is applied, and after. It tells only of the
    target; `p` must be visible to who reads it."""
    t, c = p.target, p.change
    if p.kind == "waive":
        return (f"the audit reports finding {t['finding_id']} of {t['check']}",
                f"the audit lists it as waived ({c['reason']})")
    if p.kind == "add_unit":
        return "there is no such unit", f"{c['type']}: {c['title']}\n{c['body']}"
    if p.kind == "resolve_ref":
        return (f"{t['canonical_ref']} cites {t['target_ref']}, which is not in its document",
                f"{t['canonical_ref']} cites {t['target_ref']}, which is read as "
                f"{c['resolved_ref']}")
    base = View(store_path, Caller(None, None, True, None)).base
    if p.kind == "set_end":
        env = base.envelopes.get(t["doc_id"])
        start = "an unknown day" if env is None or env.valid_from is None else env.valid_from
        end = "with no known end" if env is None or env.valid_to is None else (
            f"until {env.valid_to}")
        return f"in force from {start}, {end}", (f"in force from {start}, until {c['valid_to']} "
                                                 f"(no longer on that day)")
    unit = next((u for u in base.units if u.unit_id == t["unit_id"]), None)
    if unit is None:
        return "the unit is not in the store any more", "nothing: it cannot be applied"
    if p.kind == "add_alias":
        now = labels(unit)
        return f"labels: {'; '.join(now)}", f"labels: {'; '.join([*now, c['label']])}"
    if p.kind == "retire":
        return f"{unit.title}\n{reader_text(unit)}", (
            "not in the unit index, the unit tools, closures or the graph; the source text stays "
            "searchable and readable")
    if p.kind == "confirm_field":
        field = _model_fields(unit).get(t["field"]) or {"value": None, "status": None}
        value = f"{t['field']}: {json.dumps(field['value'], ensure_ascii=False)}"
        return f"{value} ({field['status']})", f"{value} (verified)" if (
            c["verdict"] == "verified") else f"{t['field']}: null (ungrounded)"
    g = unit.governance

    def said(owner: object, reviewed: object, due: object) -> str:
        return (f"owner: {owner or 'none'}; last reviewed: {reviewed or 'never'}; next review: "
                f"{due or 'none'}")

    return said(g.owner, g.last_verified_at, g.review_due), said(
        c["owner"] or g.owner, c["reviewed_at"] or g.last_verified_at,
        c["review_due"] or g.review_due)


def effect_note(store_path: Path, p: Proposal) -> str | None:
    """What readers will see of a `set_end` (spec §7), which is less than one may expect; None for
    the other kinds."""
    if p.kind != "set_end":
        return None
    note = (f"by default search still returns the document; a question about "
            f"{p.change['valid_to']} or a later day does not")
    if read_state(store_path)[0].graph is not None:
        note += ("; and the graph, by default, drops its relations, because it hides any relation "
                 "that has an end date")
    return note
