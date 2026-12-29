"""Decisions of stewards on proposals (Phase 6 spec §7), and the approved set that a build applies.

A decision is one line of `<store>/curation/decisions.jsonl`: canonical JSON, appended with one
write and forced to disk. A line counts once its newline is there. A last line without one is what
a stop left; readers pass over it and the next writer cuts it off. Any other line that is not a
decision, or that decides what cannot be decided (`proposals.NEXT`), is damage and is refused with
its number.

The check of a decision and its line are one step under `curation/decisions.lock`, which `propose`
takes too. It is not the lock of `state.move`: a decision moves no HEAD, and an approval reads the
units, so a joint move would wait for it, and a decision for an apply that held the other lock.

A steward decides on what they see: the role widens no access (§9)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from adr_store.acl import USER
from adr_store.curation.audit import Caller
from adr_store.curation.checks.common import is_text
from adr_store.curation.model import (
    Decision,
    DecisionSet,
    Proposal,
    Stewards,
    canonical,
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
    timestamp,
)
from adr_store.curation.rules import check, label_key
from adr_store.curation.shape import CurationError
from adr_store.curation.state import read_bytes, sync_path, writing
from adr_store.curation.view import View, open_store, reading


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
        find(entries(path, caller), pid)    # an unknown id writes nothing, not even the lock
        with writing(path, LOCK):
            rules = require_steward(path, caller)     # as it is now, after waiting for the lock
            visible = entries(path, caller)
            e = find(visible, pid)
            if (e.status, action) not in NEXT:
                raise CurationError(f"proposal {e.pid} is {e.status}: {action} is not possible")
            own = action == "approve" and e.proposal.proposer == caller.name
            if action == "approve":
                if own and not rules.allow_self_approval:
                    raise CurationError(f"{e.pid} is your own proposal, and this store does not "
                                        f"allow self-approval (curation/stewards.json)")
                _no_conflict(e, visible)
                check(View(path, caller), e.proposal, now.astimezone(UTC).date(), deciding=True)
            open_store(path, caller)        # still at the snapshot of the caller's documents
            d = Decision(proposal_id=e.pid, action=action, steward=caller.name, note=note,
                         decided_at=timestamp(now), self_approved=own)
            append_line(log_path(path), canonical(d), "the decision")
    return d


def require_steward(store_path: Path, caller: Caller) -> Stewards:
    """The store's rules on stewards; CurationError when `caller` is none of them."""
    rules = read_stewards(store_path) if caller.steward else None
    if rules is None or caller.name is None or USER.fullmatch(caller.name) is None or (
            caller.name not in rules.stewards):
        raise CurationError(f"{caller.name} is not a steward of this store")
    return rules


def _changes(p: Proposal) -> set[tuple]:
    """What the proposal sets: two of one kind that share a member set the same thing. A concept
    can be given many aliases and a document many units, each its own."""
    t, c = p.target, p.change
    target = tuple(t[k] for k in sorted(t) if k != "check")
    if p.kind == "add_alias":
        return {(*target, label_key(c["label"]))}
    if p.kind == "add_unit":
        return {(*target, c["type"], label_key(c["title"]))}
    if p.kind == "review":
        return {(*target, k) for k, v in c.items() if v is not None}
    return {target}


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
        unit = p.target.get("unit_id")
        retired = unit is not None and unit == q.target.get("unit_id") and "retire" in (
            p.kind, q.kind)
        if retired or p.kind == q.kind and _changes(p) & _changes(q):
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
