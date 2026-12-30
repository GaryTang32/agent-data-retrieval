"""What an agent may write through MCP (Phase 6 spec §6.2, §7, §9): a reported gap, and a proposal
of an alias or of a unit. A person decides on both, and nothing that is served changes.

    <store>/curation/agents.lock    held (`flock`) while the open items of a caller are counted and
                                    one is added

`Tools.report_gap` and `Tools.kb_propose` call this for a caller whose access they resolved. An
agent often runs under a person's name, and that person can be a steward. What it writes carries
that name and `via: "mcp"`; so to a steward of that name it is their own proposal, which they can
approve only where the store allows that (`allow_self_approval`). In a call it has the documents of
the name and not the role: it is refused, and its items are counted, as for a caller of these
documents who is no steward.

**Limits** (`config/curation.json`, read on each call). The text of a call counts as a whole, in
characters, before anything else is looked at. A caller has at most so many open items, reported
gaps and proposals together; each is open as long as `adr gaps` and `adr curate list` show it so to
who is no steward. So the limit tells them nothing of others, nor of a document that is hidden from
them by now. (A steward's own `adr gaps` also counts an answer that they cannot see, so it can show
a gap as closed that is open here.)
- a reported gap is open until a proposal that answers it, and that they can see, is in force (also
  while that cannot be found out);
- a proposal is open until a steward approves or rejects it, whether it came through MCP or not.
Both tools hold the one lock from the count to the write, so calls at once do not pass the limit.
The commands of a person (`adr curate propose`) are not limited and do not take it.

The text of a call is untrusted. A refusal may quote it, so `logged` says what the log gets."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from adr_store.curation import config
from adr_store.curation.audit import Caller
from adr_store.curation.checks.common import is_text
from adr_store.curation.config import CurationConfig
from adr_store.curation.gaps import REFUSED as GAPS_REFUSED
from adr_store.curation.gaps import add_reported, check_report, open_reported
from adr_store.curation.model import Proposal, Span
from adr_store.curation.proposals import entries, propose, timestamp, validate
from adr_store.curation.shape import CurationError
from adr_store.curation.state import writing
from adr_store.curation.view import REFUSED, View, open_store, reading

KINDS = ("add_alias", "add_unit")
LOCK = "agents.lock"
PLACE_MAX = 10**12      # of a character in a document, as `adr curate propose` takes it
NO_CONFIG = "the settings of this tool cannot be read now; the store's operator is told why"
UNSAID = "refused for what the call holds; the reason can quote it and is not logged"


class LimitReached(CurationError):
    """A limit is reached. The message names it and holds nothing of the call."""


def _config() -> CurationConfig:
    try:
        return config.curation_config()
    except (OSError, ValueError) as e:
        raise CurationError(NO_CONFIG) from ValueError(
            f"{config.CONFIG_PATH}: {config.fault_of(e)}")


def logged(e: CurationError) -> str:
    """What the log says of a refusal: the limit, what is damaged (the caller gets fixed words for
    it), or else that there was a reason."""
    if isinstance(e, LimitReached):
        return str(e)
    why = e.__cause__
    return UNSAID if why is None else f"refused: {type(why).__name__}: {why}"


def characters(*values: Any) -> int:
    """The characters of all the texts in `values`, however deep; the keys of an object are none of
    them, since one that is not expected is refused and never kept."""
    n, todo = 0, list(values)
    while todo:
        v = todo.pop()
        if isinstance(v, str):
            n += len(v)
        elif isinstance(v, dict):
            todo.extend(v.values())
        elif isinstance(v, list | tuple):
            todo.extend(v)
    return n


def check_length(n: int) -> None:
    most = _config().max_text
    if n > most:
        raise LimitReached(f"the text of the call is longer than {most} characters in all")


def open_items(store_path: Path, caller: Caller) -> int:
    """How many reported gaps and proposals of the caller are open, as they see them."""
    return open_reported(store_path, caller) + sum(
        e.status == "open" and e.proposal.proposer == caller.name
        for e in entries(store_path, caller))


@contextmanager
def _room(store_path: Path, caller: Caller) -> Iterator[None]:
    """Room for one more open item of the caller, until the end of the block."""
    most = _config().max_open_per_caller
    with writing(store_path, LOCK):
        if open_items(store_path, caller) >= most:
            raise LimitReached(f"you have {most} open item{'s' * (most > 1)} (reported gaps and "
                               f"proposals), the most that one caller can have; a person must "
                               f"settle one first")
        open_store(store_path, caller)      # still at the snapshot of the caller's documents
        yield


def report(store_path: Path, caller: Caller, question: Any, tried: Any, now: datetime) -> None:
    """Record what the caller could not find. CurationError, with nothing written, when it does not
    hold or there is no room."""
    tried = [] if tried is None else tried
    most = _config().max_text
    check_report(caller.name, question, tried, most)
    with reading(caller, GAPS_REFUSED), _room(store_path, caller):
        add_reported(store_path, caller.name, question, tried, now, most)


def offer(store_path: Path, caller: Caller, kind: Any, target: Any, change: Any, evidence: Any,
          reason: Any, now: datetime) -> str:
    """Write the caller's proposal, or find an open one of the same content that they can see; its
    id (`propose`). CurationError, with nothing written, when it does not hold or there is no
    room, also when there is such a one: else the limit would tell of it."""
    p = _proposal(caller, kind, target, change, evidence, reason, now)
    with reading(caller, REFUSED):
        view = View(store_path, caller)
        validate(store_path, caller, p, view)       # reads the units, before others have to wait
        with _room(store_path, caller):
            return propose(store_path, caller, p, view)


def _proposal(caller: Caller, kind: Any, target: Any, change: Any, evidence: Any, reason: Any,
              now: datetime) -> Proposal:
    """The arguments as a proposal of the caller; the values in `target` and `change` are for
    `misshapen` to judge."""
    if kind not in KINDS:
        raise CurationError(f"kind must be {' or '.join(KINDS)}")
    for name, v in (("target", target), ("change", change)):
        if not isinstance(v, dict) or not all(map(is_text, v)):
            raise CurationError(f"the {name} is not an object")
    if not isinstance(evidence, list):
        raise CurationError("the evidence is not a list of quotes")
    for n, q in enumerate(evidence, 1):
        if not _is_quote(q):
            raise CurationError(f"quote {n} of the evidence is not an object of exactly doc_id, "
                                f"start, end and quote: two texts, and the numbers of the first "
                                f"character of the quote and of the one after its last")
    if reason is not None and not is_text(reason):
        raise CurationError("the reason is not a text")
    return Proposal(format_version="0.1", kind=kind, target=target, change=change,
                    evidence=[Span(**q) for q in evidence], answers=None, proposer=caller.name,
                    via="mcp", proposed_at=timestamp(now), reason=reason)


def _is_quote(q: Any) -> bool:
    return (isinstance(q, dict) and set(q) == set(Span.model_fields)
            and all(is_text(q[k]) and q[k] for k in ("doc_id", "quote"))
            and type(q["start"]) is type(q["end"]) is int
            and 0 <= q["start"] <= q["end"] < PLACE_MAX)
