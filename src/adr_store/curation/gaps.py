"""Gaps: what callers looked for and the store could not answer (Phase 6 spec §6, §9).

    <store>/log/retrieval.jsonl       every tool call; read here, never written
    <store>/curation/gaps.jsonl       reported gaps and source requests, one line each (canonical
                                      JSON, appended with one write)
    <store>/curation/gaps.lock        held (`flock`) while a line is checked and appended

**A lookup that found nothing** (`miss_key`) is a line of the log. Lines of one tool and one
normalised term, id or field are one gap. The log only grows, so whether a gap is open is found by
running lookups again: the last one of each caller who made it, with its arguments but without its
handle, as that caller and with their access (`QuietTools`, which writes nothing). It is closed
when all succeed. Callers that the access lists no longer know do not count; when none is known,
the lookup is a miss. A lookup leaves its gap open, and is counted, when it cannot be run
(`failed`: a part of the store is damaged or not in use, the access lists are stale) or is refused
now for another reason than the one it missed for (`refused`: its limit is no longer allowed, or a
second field of the query is unknown).

**Filtered.** A lookup that misses with an `as_of` or a `part` is run once more without them, as
the same caller. When it then succeeds, the term or id is in the store and no repair would close
the gap: its section is `filtered`, it stays open, and it is not in the rate.

**Who sees what.** A caller sees the gaps of their own lookups and their own reported gaps. A
lookup that reaches only documents hidden from them is an ordinary miss, and nothing in their
report says otherwise. A steward sees those of everybody; for them a lookup that misses is run once
more over all documents, and when that succeeds, with its date and part or without them, the gap is
one of access and not of the store (`section`). That it succeeds is all they are told: the role
shows them no document. What would tell a caller of others is left out of their report:
- `malformed`, `failed` and `refused`, which count over the whole log and store;
- a source request made before their own first miss of the same key, since somebody else had
  missed it then;
- that a proposal which they cannot see answers their reported gap: for them it stays open.

The id of a lookup's gap is the hash of its tool and key, so anybody can work it out. Only
`add_request` takes one, and it refuses who is no steward before it looks at the id.

`--since` and `--until` are days in UTC, both included, and choose the lookups, reported gaps and
requests by when they were made. They do not change which lookups are run again.

What is typed by a caller is untrusted: it is bounded when it is stored, a long key or argument is
cut when it is shown, and `cli_curation` prints it escaped."""

from __future__ import annotations

import ast
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cached_property
from itertools import groupby
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter

from adr_store import handles
from adr_store.curation.audit import TRIES, Caller, orphans_of, state_of_store
from adr_store.curation.checks.common import DAMAGED, is_text
from adr_store.curation.checks.parts import head_text
from adr_store.curation.config import curation_config
from adr_store.curation.decide import append_line, require_steward
from adr_store.curation.model import Record, canonical, json_bytes, proposal_id, sha256_hex
from adr_store.curation.proposals import id_prefix, timestamp
from adr_store.curation.shape import CurationError, is_line, utc_time
from adr_store.curation.state import (
    CURATION_DIR,
    load_set,
    read_bytes,
    sync_path,
    writing,
)
from adr_store.curation.view import View, open_store, reading
from adr_store.embedding import EmbeddingCache
from adr_store.records import _HEX64
from adr_store.store import StoreError
from adr_store.tables.parse import base_key
from adr_store.tools import NO_OVERLAY, UNKNOWN_PROCEDURE, UNKNOWN_RULE, ToolError, Tools
from adr_store.units.ecfr import normalise_rule_id

REFUSED = ("the gaps of this store cannot be worked out for you now; the operator is told why")
LOCK = "gaps.lock"
KEY_MAX = 200           # characters of a key; more are cut, and the hash of the whole added
EXAMPLE_MAX = 500       # characters of one argument, as JSON, in an example
CALLER_MAX = 200
# the arguments of a lookup that are passed on when it is run again: all but the handle
_ARGS = {
    "define": ("term", "context", "as_of", "include_superseded"),
    "rule_lookup": ("query", "rule_id", "part", "as_of", "include_superseded", "closure", "limit"),
    "procedure_lookup": ("task", "id", "view", "as_of", "limit"),
    "query_table": ("table", "filters", "op", "fields", "order", "limit", "applicability"),
}

FILTERS = ("as_of", "part")     # the arguments that can keep a term or an id from being found

State = Literal["open", "closed"]
Section = Literal["missing", "access", "filtered"]
Key = tuple[str, str]       # (tool, normalised term, id or field)


class QuietTools(Tools):
    """The tools, writing nothing: what would be the log line of the last call is `last`. Made for
    many calls on one state of the store, so it keeps its embedding cache; and `define` suggests
    no labels, which nobody reads here: the time that takes grows with the term, and a caller can
    have asked for one of any length. `unusable` says that the last call was refused for the state
    of the store or of its access lists, and not for its arguments."""

    last: dict | None = None
    unusable = False

    @contextmanager
    def _reading(self) -> Iterator[None]:
        try:
            yield
        except Exception:
            self.unusable = True
            raise

    def _enter(self, *args):
        with self._reading():
            return super()._enter(*args)

    def _units(self, fields: dict):
        with self._reading():
            return super()._units(fields)

    def _tables(self, fields: dict):
        with self._reading():
            return super()._tables(fields)

    def _applicability(self):
        with self._reading():
            return super()._applicability()

    def _nearest(self, key: str, concepts: list) -> list[str]:
        return []

    @cached_property
    def _embedding(self) -> EmbeddingCache:
        return super()._unit_embedding()

    def _unit_embedding(self) -> EmbeddingCache:
        return self._embedding

    def _append_log(self, entry: dict) -> None:
        self.last = entry


@dataclass(frozen=True)
class Gap:
    """The lookups of one key that found nothing. The counts, the times and the `example` (the
    arguments of the last one) are of the days asked for; the state is that of now. A gap of
    `access` or `filtered` is open."""

    gap_id: str
    tool: str
    key: str
    count: int
    callers: int
    first: str
    last: str
    example: dict
    state: State
    section: Section


@dataclass(frozen=True)
class ReportedGap:
    """What a caller said they could not find. There is no lookup to run again: it closes when a
    proposal in force answers it."""

    gap_id: str
    caller: str
    question: str
    tried: list[str]
    at: str
    state: State


@dataclass(frozen=True)
class SourceRequest:
    """A steward's note that a document is missing, on the gap of a lookup; its state and section
    are those of the gap. It is open when the log no longer holds the lookup."""

    gap_id: str
    tool: str
    key: str
    note: str
    at: str
    state: State
    section: Section


@dataclass(frozen=True)
class GapReport:
    """`open` of `total` counts the lookups under `missing` and the reported gaps. `malformed` is
    the lines of the log that could not be read. `failed` is the gaps and reported gaps that could
    not be checked for the state of the store, `refused` the gaps of which a lookup is refused now
    for another reason; they stay open. All three are None for who is no steward."""

    lookups: list[Gap]
    reported: list[ReportedGap]
    requests: list[SourceRequest]
    open: int
    total: int
    malformed: int | None = None
    failed: int | None = None
    refused: int | None = None


# -- what is a miss --------------------------------------------------------------------------------

def miss_key(entry: dict) -> Key | None:
    """(tool, key) of a log line whose lookup found nothing, or None: `define` without a sense, a
    rule or procedure id that is not there, and a table or a field of one that is unknown. A
    question in free text, a refusal for another reason and a blank term are none. The line may be
    of any version of the tools, or by another hand."""
    tool, args, error = (entry.get(k) for k in ("tool", "args", "error"))
    if not isinstance(args, dict):
        return None
    key = None
    if tool == "define" and error is None and entry.get("results") == []:
        if is_text(term := args.get("term")):
            key = base_key(term) or " ".join(term.split())
    elif tool == "rule_lookup" and error == UNKNOWN_RULE:
        if is_text(rule := args.get("rule_id")):
            key = normalise_rule_id(rule) or " ".join(rule.split())
    elif tool == "procedure_lookup" and error == UNKNOWN_PROCEDURE:
        if is_text(id_ := args.get("id")):
            key = id_ if id_.strip() else None      # the tool takes it as it is
    elif tool == "query_table" and isinstance(error, str):
        key = _table_key(args.get("table"), error)
    if not key:
        return None
    return tool, key if len(key) <= KEY_MAX else (
        f"{key[:KEY_MAX]}\u2026 (SHA-256 {sha256_hex(key.encode())})")


def _table_key(table: Any, error: str) -> str | None:
    """`table` or `table.field`, as the refusal of `query_table` names what is unknown."""
    if not is_text(table) or not table.strip():
        return None
    if error == f"unknown table {table!r}":
        return table
    head, tail = "unknown column ", f" in table {table}"
    if not (error.startswith(head) and error.endswith(tail)):
        return None
    try:
        name = ast.literal_eval(error[len(head):-len(tail)])
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None
    return f"{table}.{name}" if is_text(name) else None


def _gap_id(key: Key) -> str:
    return sha256_hex(json_bytes(["lookup", *key]))


# -- the log ---------------------------------------------------------------------------------------

@dataclass
class _Miss:
    """The lookups of one key: when the first of the log was made, the last of each caller (its
    time and arguments), and those of the days asked for."""

    began: datetime
    made: dict[str | None, tuple[datetime, dict]] = field(default_factory=dict)
    count: int = 0
    callers: set[str | None] = field(default_factory=set)
    first: datetime | None = None
    last: datetime | None = None
    example: dict = field(default_factory=dict)


def _within(at: datetime, since: date | None, until: date | None) -> bool:
    return (since is None or since <= at.date()) and (until is None or at.date() <= until)


def _lines(path: Path) -> Iterator[bytes]:
    """The lines of the log as long as it is now: what is appended meanwhile is left out."""
    try:
        with path.open("rb") as f:
            left = os.fstat(f.fileno()).st_size
            while left > 0 and (line := f.readline(left)):
                left -= len(line)
                yield line
    except FileNotFoundError:
        return


def _entry(line: bytes) -> tuple[datetime, dict] | None:
    """The time and the fields of a line of the log; None for one that is malformed. The tools'
    lines have a time in UTC, a tool and arguments; those of the first versions name no caller."""
    try:
        text = line.decode("utf-8")
        entry = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not (text.endswith("\n") and isinstance(entry, dict) and isinstance(entry.get("tool"), str)
            and isinstance(entry.get("args"), dict) and isinstance(entry.get("time"), str)
            and isinstance(entry.get("caller"), str | None)):
        return None
    if ("\\ud" in text or "\\uD" in text) and not is_text(json.dumps(entry, ensure_ascii=False)):
        return None     # half of a surrogate pair
    at = utc_time(entry["time"])
    return None if at is None else (at, entry)


def _misses(store_path: Path, caller: Caller, since: date | None, until: date | None
            ) -> tuple[dict[Key, _Miss], int]:
    """The lookups of the log that found nothing, and how many of its lines are malformed: of
    everybody for a steward, else those of the caller."""
    found: dict[Key, _Miss] = {}
    malformed = 0
    for line in _lines(store_path / "log" / "retrieval.jsonl"):
        parsed = _entry(line)
        if parsed is None:
            malformed += 1
            continue
        at, entry = parsed
        who = entry.get("caller")
        if not caller.steward and who != caller.name or (key := miss_key(entry)) is None:
            continue
        args = {k: v for k, v in entry["args"].items() if k in _ARGS[key[0]]}
        m = found.setdefault(key, _Miss(at))
        m.began = min(m.began, at)
        if who not in m.made or at >= m.made[who][0]:       # of two at one time, the later line
            m.made[who] = at, args
        if _within(at, since, until):
            if m.last is None or at >= m.last:
                m.last, m.example = at, args
            m.first = at if m.first is None else min(m.first, at)
            m.count += 1
            m.callers.add(who)
    return found, malformed


# -- running a lookup again ------------------------------------------------------------------------

# of one lookup; "gone" when the access lists do not know who made it
Outcome = Literal["found", "filtered", "elsewhere", "missed", "gone", "refused", "failed"]


def _run(tools: QuietTools, key: Key, args: dict) -> Outcome:
    """What the lookup of `key` gives now, read from the log line it would have left."""
    tools.last, tools.unusable, error = None, False, None
    try:
        getattr(tools, key[0])(**args)
    except Exception as e:      # whatever stops one lookup, the others are run
        error = e
    entry = tools.last
    if entry is None:
        return "failed"
    if miss_key(entry) == key:
        return "missed"
    if entry.get("error") is None:
        return "found"
    if entry.get("acl_decision") in ("denied:F4", "denied:F5"):
        return "gone"
    if (isinstance(error, ToolError) and not isinstance(error.__cause__, StoreError)
            and not tools.unusable and str(error) != NO_OVERLAY):
        return "refused"
    return "failed"


def _run_as(tools: QuietTools, key: Key, args: dict) -> Outcome:
    """What the lookup gives now to its caller: "filtered" when only its date or part keeps it
    from succeeding."""
    out = _run(tools, key, args)
    if out != "missed" or all(args.get(k) is None for k in FILTERS):
        return out
    wider = _run(tools, key, {k: v for k, v in args.items() if k not in FILTERS})
    return {"found": "filtered", "failed": "failed"}.get(wider, "missed")


def _run_again(store_path: Path, caller: Caller, misses: dict[Key, _Miss]
               ) -> dict[Key, set[Outcome]]:
    """What the last lookup of each caller of each key gives now, without those of callers who are
    gone unless all are. For a steward, one that misses is run over all documents too, and is
    "elsewhere" when that succeeds, with its date and part or without: once for the same
    arguments, whoever gave them."""
    out: dict[Key, dict[str | None, Outcome]] = {key: {} for key in misses}
    pairs = sorted(((who is not None, who or "", key) for key, m in misses.items()
                    for who in m.made))
    try:
        everything = QuietTools(store_path)
        for (named, name), group in groupby(pairs, key=lambda p: p[:2]):
            who = name if named else None
            own = QuietTools(store_path, acl=True, caller=name) if named else everything
            for *_, key in group:
                out[key][who] = _run_as(own, key, misses[key].made[who][1])
        for key, by in out.items():
            if set(by.values()) != {"gone"}:
                by = out[key] = {who: o for who, o in by.items() if o != "gone"}
            missed = [who for who, o in by.items() if o in ("missed", "gone")]
            over_all: dict[str, Outcome] = {}
            for who in missed if caller.steward else ():
                args = misses[key].made[who][1]
                text = json.dumps(args, sort_keys=True)
                if who is not None and text not in over_all:
                    over_all[text] = _run_as(everything, key, args)
                if over_all.get(text) in ("found", "filtered"):
                    by[who] = "elsewhere"
    except ToolError as e:
        raise StoreError(str(e)) from e
    return {key: set(by.values()) for key, by in out.items()}


def _verdict(outcomes: set[Outcome]) -> tuple[State, Section]:
    """The state and the section of a gap from what its lookups give; none when the log no longer
    holds them."""
    if outcomes == {"found"}:
        return "closed", "missing"
    if "elsewhere" in outcomes:
        return "open", "access"
    return "open", "filtered" if outcomes and outcomes <= {"found", "filtered"} else "missing"


# -- the file --------------------------------------------------------------------------------------

class _Reported(Record):
    kind: Literal["reported"]
    caller: str
    question: str
    tried: list[str]
    at: str


class _Requested(Record):
    kind: Literal["request"]
    gap_id: str = Field(pattern=_HEX64)
    tool: str
    key: str
    note: str
    steward: str
    at: str


_LINE = TypeAdapter(Annotated[_Reported | _Requested, Field(discriminator="kind")])


def gaps_path(store_path: Path) -> Path:
    return Path(store_path) / CURATION_DIR / "gaps.jsonl"


def _records(store_path: Path) -> list[_Reported | _Requested]:
    """The lines of the file. A last line without its newline is what a stop left: it is none, and
    the next writer cuts it off. Any other line that is no record is refused with its number."""
    path = gaps_path(store_path)
    *lines, _torn = (read_bytes(path) or b"").split(b"\n")
    out = []
    for n, line in enumerate(lines, 1):
        try:
            r = _LINE.validate_json(line)
            at = utc_time(r.at)
            if canonical(r) != line + b"\n" or at is None or timestamp(at) != r.at:
                raise ValueError("not as it is written")
        except ValueError as e:     # also pydantic's, which quotes the line
            raise StoreError(f"{path}:{n}: not a reported gap or a source request") from e
        out.append(r)
    return out


def _write(store_path: Path, r: _Reported | _Requested) -> None:
    path = gaps_path(store_path)
    append_line(path, canonical(r), "the gap" if r.kind == "reported" else "the source request")
    sync_path(path.parent.parent)       # `curation/` itself may be new


def _reported_id(r: _Reported) -> str:
    return sha256_hex(canonical(r))


def _bounded(what: str, *texts: str, most: int | None = None) -> None:
    most = curation_config().max_text if most is None else most
    if sum(map(len, texts)) > most:
        raise CurationError(f"the {what} is longer than {most} characters")


def check_report(caller_name: str, question: str, tried: list[str],
                 most: int | None = None) -> None:
    """CurationError unless this can be a reported gap, of at most `most` characters (None: as
    `config/curation.json` says now)."""
    if not is_line(caller_name) or len(caller_name) > CALLER_MAX:
        raise CurationError(f"the caller is not one line of 1 to {CALLER_MAX} characters")
    if not is_text(question) or not question.strip():
        raise CurationError("the question is not a text, or is blank")
    if not isinstance(tried, list) or not all(is_text(t) and t.strip() for t in tried):
        raise CurationError("tried is not a list of texts that are not blank")
    _bounded("question with what was tried", question, *tried, most=most)


def add_reported(store_path: Path, caller_name: str, question: str, tried: list[str],
                 now: datetime, most: int | None = None) -> str:
    """Record that `caller_name` could not find the answer to `question`, with what they `tried`;
    the id of the gap. The same report at the same time is written once. CurationError, with
    nothing written, when it does not hold, in fixed words when the file is damaged. Whether the
    caller is known, and how many gaps they have open, is for `agent.report` to check."""
    check_report(caller_name, question, tried, most)
    r = _Reported(kind="reported", caller=caller_name, question=question, tried=tried,
                  at=timestamp(now))
    path = Path(store_path)
    with reading(Caller(caller_name, None, False, None), REFUSED):
        open_store(path, Caller(None, None, True, None))    # there is a store
        with writing(path, LOCK):
            if r not in _records(path):
                _write(path, r)
    return _reported_id(r)


def open_reported(store_path: Path, caller: Caller) -> int:
    """How many of the gaps that the caller reported are open, as their own report says."""
    own = {_reported_id(r) for r in _records(store_path)
           if r.kind == "reported" and r.caller == caller.name}
    return len(own - (_answered(store_path, caller, own) or set()))


def add_request(store_path: Path, caller: Caller, gap_id: str, note: str, now: datetime) -> str:
    """Record the note of the steward `caller` that a document is missing for the lookup whose gap
    has the id that `gap_id` is or begins; the whole id. CurationError, with nothing written, when
    they are no steward or there is no such gap."""
    path = Path(store_path)
    if caller.name is None:
        raise CurationError("a source request carries a person's name: give it with --as")
    require_steward(path, caller)
    if not is_text(note) or not note.strip():
        raise CurationError("the note is not a text, or is blank")
    _bounded("note", note)
    with reading(caller, REFUSED):
        open_store(path, caller)
        key = _find(_misses(path, caller, None, None)[0], gap_id)
        with writing(path, LOCK):
            require_steward(path, caller)         # as it is now, after waiting for the lock
            _records(path)              # a line is not added to a damaged file
            open_store(path, caller)
            id_ = _gap_id(key)
            _write(path, _Requested(kind="request", gap_id=id_, tool=key[0], key=key[1], note=note,
                                    steward=caller.name, at=timestamp(now)))
    return id_


def _find(misses: dict[Key, _Miss], id_: str) -> Key:
    found = [k for k in misses if _gap_id(k).startswith(id_prefix(id_, "gap"))]
    if len(found) == 1:
        return found[0]
    raise CurationError(f"{id_} begins the ids of {len(found)} gaps: give more of it" if found
                        else f"there is no lookup whose gap is {id_}")


# -- the report ------------------------------------------------------------------------------------

def _state_of(store_path: Path) -> tuple:
    return *state_of_store(store_path), head_text(store_path / "acl" / "HEAD")


def _theirs(misses: dict[Key, _Miss], r: _Requested) -> bool:
    """Whether the request was made when its gap was already one of the caller's `misses`."""
    m = misses.get((r.tool, r.key))
    return m is not None and m.began < utc_time(r.at)


def _example(args: dict) -> dict:
    """The arguments as valid JSON can hold them: a long one is cut, and a number that is none or
    is infinite is its name."""
    out = {}
    for k, v in args.items():
        text = json.dumps(v)
        v = json.loads(text, parse_constant=str)
        out[k] = v if len(text) <= EXAMPLE_MAX else f"{text[:EXAMPLE_MAX]}\u2026"
    return out


def _answered(store_path: Path, caller: Caller, ids: set[str]) -> set[str] | None:
    """Those of `ids` that a proposal answers which is applied to the units in use: for who is no
    steward, one they can see. One that could not be applied (an orphan) answers nothing. None when
    it cannot be found out."""
    if not ids:
        return set()
    try:
        view = View(store_path, caller)
        served = handles.served(store_path, view.store.snapshot_id)
        if served.curation is None or served.units is None:
            return set()
        orphans = orphans_of(store_path, served.units)
        return {p.answers for p in load_set(store_path, served.curation).proposals
                if p.answers in ids and proposal_id(p) not in orphans
                and (caller.steward or view.shows(p))}
    except DAMAGED:
        return None


def gap_report(store_path: Path, caller: Caller, *, since: date | None, until: date | None
               ) -> GapReport:
    """The gaps that `caller` sees, of the days from `since` to `until`. AclDenied F2 when the
    store is no longer at the snapshot their access was worked out for; CurationError when the log
    or the file of gaps cannot be read, in fixed words for who is no steward, or when the store
    changes during each of `TRIES` runs of the lookups."""
    path = Path(store_path)
    with reading(caller, REFUSED):
        misses, malformed = _misses(path, caller, since, until)
        records = [r for r in _records(path) if _within(utc_time(r.at), since, until)]
        reported = [r for r in records if r.kind == "reported"
                    and (caller.steward or r.caller == caller.name)]
        requests = [r for r in records if r.kind == "request"
                    and (caller.steward or _theirs(misses, r))]
        asked = {(r.tool, r.key) for r in requests}
        wanted = {k: m for k, m in misses.items() if m.count or k in asked}
        for _ in range(TRIES):
            state = _state_of(path)
            open_store(path, caller)
            outcomes = _run_again(path, caller, wanted)
            answered = _answered(path, caller, {_reported_id(r) for r in reported})
            if _state_of(path) == state:
                break
        else:
            raise CurationError(f"the store changed during each of {TRIES} readings; run the "
                                f"command again")

    def verdict(key: Key) -> tuple[State, Section]:
        return _verdict(outcomes.get(key, set()))

    lookups = [Gap(
        gap_id=_gap_id(k), tool=k[0], key=k[1], count=m.count, callers=len(m.callers),
        first=timestamp(m.first), last=timestamp(m.last), example=_example(m.example),
        state=verdict(k)[0], section=verdict(k)[1])
        for k, m in sorted(wanted.items(), key=lambda x: (-x[1].count, x[0])) if m.count]
    out = [ReportedGap(_reported_id(r), r.caller, r.question, r.tried, r.at,
                       "closed" if _reported_id(r) in (answered or ()) else "open")
           for r in reported]
    rate = [g.state for g in lookups if g.section == "missing"] + [g.state for g in out]
    failed = sum("failed" in o for o in outcomes.values()) + (
        len(reported) if answered is None else 0)
    refused = sum("refused" in o for o in outcomes.values())
    return GapReport(
        lookups=lookups, reported=sorted(out, key=lambda g: (g.at, g.gap_id)),
        requests=[SourceRequest(r.gap_id, r.tool, r.key, r.note, r.at, *verdict((r.tool, r.key)))
                  for r in sorted(requests, key=lambda r: (r.at, r.gap_id, r.note))],
        open=rate.count("open"), total=len(rate),
        malformed=malformed if caller.steward else None,
        failed=failed if caller.steward else None, refused=refused if caller.steward else None)
