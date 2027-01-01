"""Decisions of stewards on proposals (Phase 6 spec §7), and the approved set that a build applies.

A decision is one line of `<store>/curation/decisions.jsonl`: canonical JSON, appended with one
write and forced to disk. A line counts once its newline is there. A last line without one is what
a stop left; readers pass over it and the next writer cuts it off. Any other line that is not a
decision, or that decides what cannot be decided (`proposals.NEXT`), is damage and is refused with
its number.

The check of a decision and its line are one step under `curation/decisions.lock`, which `propose`
takes too. It is not the lock of `state.move`: a decision moves no HEAD, and an approval reads the
units, so a joint move would wait for it, and a decision for an apply that held the other lock.

A steward decides on what they see: the role widens no access (§9). One thing they can do unseen:
withdraw, by its full id, an approved proposal that a steward who may see every document would not
see (`view.stuck`). For any other proposal that they do not see, the words are those for an id that
does not exist."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from adr_store.acl import USER
from adr_store.curation.audit import Caller
from adr_store.curation.checks.common import is_text
from adr_store.curation.checks.parts import sets_in_use, units_to_decide_on
from adr_store.curation.model import (
    STEWARDS_FILE,
    STEWARDS_FORM,
    Decision,
    DecisionSet,
    Stewards,
    canonical,
    curation_id,
    proposal_id,
    read_stewards,
)
from adr_store.curation.proposals import (
    LOCK,
    NEXT,
    Entry,
    all_entries,
    entries,
    find,
    log_path,
    read_log,
    timestamp,
)
from adr_store.curation.rules import check, conflict
from adr_store.curation.shape import CurationError, is_id
from adr_store.curation.state import load_set, read_bytes, start, sync_path, writing
from adr_store.curation.view import View, open_store, reading, stuck
from adr_store.store import Store, StoreError


def decide(store_path: Path, caller: Caller, pid: str,
           action: Literal["approve", "reject", "withdraw"], note: str, now: datetime
           ) -> Decision:
    """Record the decision of the steward `caller` on the proposal that `pid` is or begins.
    CurationError, with nothing written, when they are no steward, cannot see the proposal, or it
    cannot be decided so."""
    path = Path(store_path)
    if caller.name is None:
        raise CurationError("a decision carries a person's name: give it with --as")
    require_steward(path, caller)
    if not is_text(note):
        raise CurationError("the note is not a text")
    with reading(caller):
        # an unknown id writes nothing, not even the lock
        _find(path, entries(path, caller), pid, action)
        with writing(path, LOCK):
            rules = require_steward(path, caller)     # as it is now, after waiting for the lock
            visible = entries(path, caller)
            e = _find(path, visible, pid, action)
            if (e.status, action) not in NEXT:
                raise CurationError(f"proposal {e.pid} is {e.status}: {action} is not possible")
            own = action == "approve" and e.proposal.proposer == caller.name
            if action == "approve":
                if own and not rules.allow_self_approval:
                    raise CurationError(f"{e.pid} is your own proposal, and this store does not "
                                        f"allow self-approval: another steward must decide, or "
                                        f'the operator writes "allow_self_approval": true into '
                                        f"{STEWARDS_FILE}")
                _no_conflict(e, visible)
                check(View(path, caller), e.proposal, now.astimezone(UTC).date(), deciding=True)
            open_store(path, caller)        # still at the snapshot of the caller's documents
            d = Decision(proposal_id=e.pid, action=action, steward=caller.name, note=note,
                         decided_at=timestamp(now), self_approved=own)
            append_line(log_path(path), canonical(d), "the decision")
    return d


def _find(path: Path, visible: list[Entry], pid: str, action: str) -> Entry:
    """`find`, and for a withdrawal also a stuck proposal whose full id is `pid`. A damaged store,
    which does not say what is stuck, is no reason for other words: the steward gets those for an
    unknown id."""
    try:
        return find(visible, pid)
    except CurationError:
        if action != "withdraw" or not is_id(pid):
            raise
        try:
            known = any(s.pid == pid for s in stuck(path))
        except StoreError:
            known = False
        if not known:
            raise
    return find(all_entries(path), pid)


def require_steward(store_path: Path, caller: Caller) -> Stewards:
    """The store's rules on stewards; CurationError when `caller` is none of them. It says how one
    is named, and not who is."""
    if caller.name is None:
        raise CurationError("only a steward of this store may do this: give your name with --as")
    rules = read_stewards(store_path) if caller.steward else None
    if rules is None or USER.fullmatch(caller.name) is None or caller.name not in rules.stewards:
        raise CurationError(f"{caller.name} is not a steward of this store. The operator names the "
                            f"stewards by hand in {STEWARDS_FILE}, in this form: {STEWARDS_FORM}")
    return rules


def _no_conflict(e: Entry, visible: list[Entry]) -> None:
    """Refuse an approval that changes what an approved proposal changes. One that the steward
    cannot see does not count, as if it were not there. That can only be a waiver, since a proposal
    of another kind on the same target has the same readers (`proposals`), and two waivers of one
    finding do no harm."""
    p = e.proposal
    for other in visible:
        q = other.proposal
        if other.status != "approved":
            continue
        if conflict(p, q):
            raise CurationError(f"{e.pid} changes what the approved proposal {other.pid} "
                                f"({q.kind}) changes: withdraw that one first")


def append_line(path: Path, line: bytes, what: str) -> None:
    """Append the line, which holds `what`, in one write, on disk when this returns, after cutting
    off a torn last line; nothing of it stays when it cannot be written."""
    whole = (read_bytes(path) or b"").rfind(b"\n") + 1
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.ftruncate(fd, whole)
            try:
                if os.write(fd, line) != len(line):
                    raise OSError("the disk took only a part of it")
                os.fsync(fd)
            except OSError:
                os.ftruncate(fd, whole)
                raise
        finally:
            os.close(fd)
        sync_path(path.parent)
    except OSError as e:
        raise CurationError(f"{what} could not be written: {e.strerror or e}") from e


def approved_set(store_path: Path) -> DecisionSet:
    """The proposals that are approved and not withdrawn, whoever may see them. The set is sorted
    by proposal id, so the same decisions give the same bytes whatever their order in the log.
    Order carries meaning only between the lines of one proposal, and there only one is possible:
    its approval before its withdrawal."""
    return DecisionSet(format_version="0.1", proposals=[
        e.proposal for e in all_entries(store_path) if e.status == "approved"])


# -- a log that lost decisions ---------------------------------------------------------------------

@dataclass(frozen=True)
class Lost:
    """Decisions that made the set in use what it is, and that the log does not have any more."""

    curation: str | None    # the set; None: which it was, or whether there was one, is not known
    what: str           # what is lost
    remedy: str         # what a steward can do


def lost_decisions(store_path: Path) -> Lost | None:
    """What the decision log lost of the set in use, the first of `parts.sets_in_use` that can be
    read: each of its proposals was approved, so one without any decision had a line that is gone.
    That is no withdrawal, which is a line too. A set whose own file cannot be read is known when
    the approvals and withdrawals in the log gave it at some time. When no decision is approved and
    a damaged state leaves no set to be found, that is given as a loss too: it can be the
    withdrawal of everything or a log that is gone, and only a steward can say which
    (`--withdraw-all`). StoreError when the log cannot be read."""
    path = Path(store_path)
    log = read_log(path)            # first: another decision can come in between
    found, ids = all_entries(path), sets_in_use(path)
    for id_ in ids:
        try:
            return _lost_of(path, id_, load_set(path, id_), found)
        except StoreError:
            if _once_approved(log, found, id_):
                return None
    if not ids:
        if start(path).sound or any(e.status == "approved" for e in found):
            return None
        return Lost(None, "no decision is approved in curation/decisions.jsonl, and the curation "
                    "state is damaged so that nothing tells which decisions were in force",
                    "restore curation/decisions.jsonl from a backup, or, when no decision is to be "
                    "in force, confirm that: give --withdraw-all to the adr curate apply that "
                    "repairs the curation state")
    return Lost(id_, f"the decision log has lost the decisions of decision set {id_[:12]}, "
                f"which is in use, and what that set holds cannot be read either",
                "restore curation/ from a backup. When its proposals are still there, approving "
                "again all that were in force will do too. Without either, the decisions are given "
                "up: move units/HEAD, graph/HEAD and what is left of curation/ away, then build "
                "and promote the units and the graph again (adr units build, adr units gate, adr "
                "graph build, adr graph promote)")


def _lost_of(path: Path, id_: str, s: DecisionSet, found: list[Entry]) -> Lost | None:
    decided = {e.pid: bool(e.decisions) for e in found}
    lost = [p for p in map(proposal_id, s.proposals) if not decided.get(p)]
    if not lost:
        return None
    gone = sum(p not in decided for p in lost)
    n, show = len(lost), "(adr curate list --store S --status open shows them)"
    if gone:
        remedy = (f"the files of {gone} of these proposals are gone too: restore curation/ from a "
                  f"backup")
    elif units_to_decide_on(path, Store.open(path).snapshot_id) is not None:
        remedy = (f"restore curation/decisions.jsonl from a backup, or approve or reject those "
                  f"proposals again {show}")
    else:
        remedy = (f"restore curation/decisions.jsonl from a backup. Without one they cannot be "
                  f"approved again yet, since the units that a proposal is checked on cannot be "
                  f"read or are of another snapshot: do the repair of units first then, and after "
                  f"it approve or reject them {show}")
    return Lost(id_, f"the decision log has lost {n} decision{'s' * (n > 1)}: as many proposals of "
                f"decision set {id_[:12]}, which is in use, have none in curation/decisions.jsonl",
                remedy)


def _once_approved(log: list[Decision], found: list[Entry], id_: str) -> bool:
    """Whether `id_` is the set that was approved after some line of the log."""
    proposals, approved = {e.pid: e.proposal for e in found}, {}
    for d in log:
        if d.action == "approve":
            approved[d.proposal_id] = proposals[d.proposal_id]
        elif d.action == "withdraw":
            approved.pop(d.proposal_id, None)
        if curation_id(DecisionSet(format_version="0.1", proposals=list(approved.values()))) == id_:
            return True
    return False
