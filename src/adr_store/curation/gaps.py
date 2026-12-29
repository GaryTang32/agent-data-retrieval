"""Gaps: what callers looked for and the store could not answer (Phase 6 spec §6, §9).

    <store>/log/retrieval.jsonl       every tool call; read here, never written
    <store>/curation/gaps.jsonl       reported gaps and source requests, one line each (canonical
                                      JSON, appended with one write)
    <store>/curation/gaps.lock        held (`flock`) while a line is checked and appended

**A lookup that found nothing** (`miss_key`) is a line of the log. Lines of one tool and one
normalised term, id or field are one gap. The log only grows, so whether a gap is open is found by
running its last lookup again, with its arguments but without its handle, as the caller who made
it and with their access (`QuietTools`, which writes nothing). It is closed when that succeeds. A
caller that the access lists no longer know finds nothing. A lookup that cannot be run (a part of
the store is damaged or not in use, the access lists are stale) leaves its gap open and is counted
in `failed`.

**Who sees what.** A caller sees the gaps of their own lookups and their own reported gaps. A
lookup that reaches only documents hidden from them is an ordinary miss, and nothing in their
report says otherwise. A steward sees those of everybody; for them a lookup that misses is run once
more over all documents, and when that succeeds the gap is one of access and not of the store
(`section`). That it succeeds is all they are told: the role shows them no document. What would
tell a caller of others is left out of their report:
- `malformed` and `failed`, which count over the whole log and store;
- a source request made before their own first miss of the same key, since somebody else had
  missed it then;
- that a proposal which they cannot see answers their reported gap: for them it stays open.

The id of a lookup's gap is the hash of its tool and key, so anybody can work it out. Only
`add_request` takes one, and it refuses who is no steward before it looks at the id.

`--since` and `--until` are days in UTC, both included, and choose the lookups, reported gaps and
requests by when they were made. They do not change which lookup is run again.

What is typed by a caller is untrusted: it is bounded when it is stored, a long key or argument is
cut when it is shown, and `cli_curation` prints it escaped."""

from __future__ import annotations

import ast
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cached_property
from itertools import groupby
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter

from adr_store.curation.audit import TRIES, Caller, state_of_store
from adr_store.curation.checks.common import DAMAGED, is_text
from adr_store.curation.checks.parts import head_text
from adr_store.curation.config import curation_config
from adr_store.curation.decide import append_line, require_steward
from adr_store.curation.model import Record, canonical, json_bytes, sha256_hex
from adr_store.curation.proposals import id_prefix, timestamp
from adr_store.curation.shape import CurationError, is_line, utc_time
from adr_store.curation.state import (
    CURATION_DIR,
    in_force,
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
from adr_store.tools import UNKNOWN_PROCEDURE, UNKNOWN_RULE, ToolError, Tools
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

State = Literal["open", "closed"]
Key = tuple[str, str]       # (tool, normalised term, id or field)


class QuietTools(Tools):
    """The tools, writing nothing: what would be the log line of the last call is `last`. Made for
    many calls on one state of the store, so it keeps its embedding cache; and `define` suggests
    no labels, which nobody reads here: the time that takes grows with the term, and a caller can
    have asked for one of any length."""

    last: dict | None = None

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
    arguments of the last one) are of the days asked for; the state is that of now."""

    gap_id: str
    tool: str
    key: str
    count: int
    callers: int
    first: str
    last: str
    example: dict
    state: State
    section: Literal["missing", "access"]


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
    """A steward's note that a document is missing, on the gap of a lookup; its state is that of
    the gap. It is open when the log no longer holds the lookup."""

    gap_id: str
    tool: str
    key: str
    note: str
    at: str
    state: State


@dataclass(frozen=True)
class GapReport:
    """`open` of `total` counts the lookups under `missing` and the reported gaps. `malformed` is
    the lines of the log that could not be read, `failed` the lookups and reported gaps whose state
    could not be found out, which count as open; both None for who is no steward."""

    lookups: list[Gap]
    reported: list[ReportedGap]
    requests: list[SourceRequest]
    open: int
    total: int
    malformed: int | None = None
    failed: int | None = None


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
    """The lookups of one key: the first and the last of the log, and those of the days asked
    for."""

    began: datetime
    made: datetime
    caller: str | None
    args: dict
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
    if "\\ud" in text and not is_text(json.dumps(entry, ensure_ascii=False)):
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
        m = found.setdefault(key, _Miss(at, at, who, args))
        m.began = min(m.began, at)
        if at >= m.made:        # of two at one time, the later line
            m.made, m.caller, m.args = at, who, args
        if _within(at, since, until):
            if m.last is None or at >= m.last:
                m.last, m.example = at, args
            m.first = at if m.first is None else min(m.first, at)
            m.count += 1
            m.callers.add(who)
    return found, malformed


# -- running a lookup again ------------------------------------------------------------------------

Outcome = Literal["found", "elsewhere", "missed", "failed"]


def _run(tools: QuietTools, tool: str, args: dict) -> Outcome:
    """What the lookup gives now, read from the log line it would have left."""
    tools.last = None
    try:
        getattr(tools, tool)(**args)
    except Exception:       # whatever stops one lookup, the others are run
        pass
    entry = tools.last
    if entry is None:
        return "failed"
    if miss_key(entry) is not None or entry.get("acl_decision") in ("denied:F4", "denied:F5"):
        return "missed"
    return "found" if entry.get("error") is None else "failed"


def _run_again(store_path: Path, caller: Caller, misses: dict[Key, _Miss]) -> dict[Key, Outcome]:
    """The last lookup of each key, run as who made it. For a steward, one that misses is run over
    all documents too, and is "elsewhere" when that succeeds."""
    out: dict[Key, Outcome] = {}

    def who(key: Key) -> tuple[bool, str]:
        name = misses[key].caller
        return name is not None, name or ""

    try:
        everything = QuietTools(store_path)
        for (named, name), keys in groupby(sorted(misses, key=lambda k: (who(k), k)), key=who):
            own = QuietTools(store_path, acl=True, caller=name) if named else everything
            for key in keys:
                args = misses[key].args
                out[key] = _run(own, key[0], args)
                if out[key] == "missed" and named and caller.steward and (
                        _run(everything, key[0], args) == "found"):
                    out[key] = "elsewhere"
    except ToolError as e:
        raise StoreError(str(e)) from e
    return out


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
            if canonical(r) != line + b"\n" or utc_time(r.at) is None:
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


def _bounded(what: str, *texts: str) -> None:
    most = curation_config().max_text
    if sum(map(len, texts)) > most:
        raise CurationError(f"the {what} is longer than {most} characters")


def add_reported(store_path: Path, caller_name: str, question: str, tried: list[str],
                 now: datetime) -> str:
    """Record that `caller_name` could not find the answer to `question`, with what they `tried`;
    the id of the gap. The same report at the same time is written once. CurationError, with
    nothing written, when it does not hold, in fixed words when the file is damaged."""
    if not is_line(caller_name) or len(caller_name) > CALLER_MAX:
        raise CurationError(f"the caller is not one line of 1 to {CALLER_MAX} characters")
    if not is_text(question) or not question.strip():
        raise CurationError("the question is not a text, or is blank")
    if not isinstance(tried, list) or not all(is_text(t) and t.strip() for t in tried):
        raise CurationError("tried is not a list of texts that are not blank")
    _bounded("question with what was tried", question, *tried)
    r = _Reported(kind="reported", caller=caller_name, question=question, tried=tried,
                  at=timestamp(now))
    path = Path(store_path)
    with reading(Caller(caller_name, None, False, None), REFUSED):
        open_store(path, Caller(None, None, True, None))    # there is a store
        with writing(path, LOCK):
            if r not in _records(path):
                _write(path, r)
    return _reported_id(r)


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
    out = {}
    for k, v in args.items():
        text = json.dumps(v)
        out[k] = v if len(text) <= EXAMPLE_MAX else f"{text[:EXAMPLE_MAX]}\u2026"
    return out


def _answered(store_path: Path, caller: Caller, ids: set[str]) -> set[str] | None:
    """Those of `ids` that a proposal in force answers: for who is no steward, one they can see.
    None when it cannot be found out."""
    if not ids:
        return set()
    try:
        view = View(store_path, caller)
        curation = in_force(store_path, view.store.snapshot_id)
        return set() if curation is None else {
            p.answers for p in load_set(store_path, curation).proposals
            if p.answers in ids and (caller.steward or view.shows(p))}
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

    def state_of(key: Key) -> State:
        return "closed" if outcomes.get(key) == "found" else "open"

    lookups = [Gap(
        gap_id=_gap_id(k), tool=k[0], key=k[1], count=m.count, callers=len(m.callers),
        first=timestamp(m.first), last=timestamp(m.last), example=_example(m.example),
        state=state_of(k), section="access" if outcomes[k] == "elsewhere" else "missing")
        for k, m in sorted(wanted.items(), key=lambda x: (-x[1].count, x[0])) if m.count]
    out = [ReportedGap(_reported_id(r), r.caller, r.question, r.tried, r.at,
                       "closed" if _reported_id(r) in (answered or ()) else "open")
           for r in reported]
    rate = [g.state for g in lookups if g.section == "missing"] + [g.state for g in out]
    failed = sum(o == "failed" for o in outcomes.values()) + (
        len(reported) if answered is None else 0)
    return GapReport(
        lookups=lookups, reported=sorted(out, key=lambda g: (g.at, g.gap_id)),
        requests=[SourceRequest(r.gap_id, r.tool, r.key, r.note, r.at, state_of((r.tool, r.key)))
                  for r in sorted(requests, key=lambda r: (r.at, r.gap_id, r.note))],
        open=rate.count("open"), total=len(rate),
        malformed=malformed if caller.steward else None,
        failed=failed if caller.steward else None)
