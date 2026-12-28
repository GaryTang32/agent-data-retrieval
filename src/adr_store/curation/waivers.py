"""Which documents a waiver was decided on, and so who may know of it (Phase 6 spec §9).

A waiver names a finding, and the finding names its documents. The quotes of nearly every finding
name them all, and then a waiver, which holds these quotes, is visible to who sees the documents
they are from. Two kinds of waiver say less than that: one without a quote, and one of a check of
`PARTLY_QUOTED`, whose finding may name a document that no quote of it is from. Shown by its
quotes alone it would tell a reader that a document they see is in conflict with one they do not.

So these are shown only to a reader whose own audit has the finding, on the day of the proposal,
and who sees every document that it named for the proposer. That is worked out from the access the
proposer has now. Where it is not to be had (they are no user, or have lost the finding) every
document counts that the finding names in the whole store."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import date
from typing import Any

from adr_store import acl
from adr_store.curation.checks import CHECKS, AuditCtx
from adr_store.curation.checks.common import DAMAGED, UNREADABLE
from adr_store.curation.model import Check, Finding, Proposal, Span
from adr_store.curation.shape import utc_time
from adr_store.store import Store

# a row can have no place in its text (`checks.conflicts`)
PARTLY_QUOTED: tuple[Check, ...] = ("value_conflict",)


def documents(named: Mapping[str, Any], evidence: Iterable[Span]) -> set[str]:
    """The documents that a proposal's target or a finding's subject names, and those of the
    evidence, each by the 16 digits that a unit's id ends with. Not those that a finding says are
    absent."""
    docs = [s.doc_id for s in evidence]
    docs += [r["doc_id"] for r in (named, *named.get("values", ()), *named.get("rows", ()))
             if "doc_id" in r]
    units = [*named.get("unit_ids", ()), *([named["unit_id"]] if "unit_id" in named else ())]
    return {d[:16] for d in docs} | {u.rsplit("/", 1)[-1] for u in units}


def find_finding(ctx: AuditCtx, id_: str, as_of: date, checks: Iterable[Check]) -> Finding | None:
    """The finding of `checks` with this id, as an audit of `ctx` gives it on `as_of`: that of the
    default audit, or if there is none, of one with superseded documents."""
    for check in checks:
        for wide in (False, True):
            for f in CHECKS[check](replace(ctx, as_of=as_of, include_superseded=wide)):
                if f.finding_id == id_:
                    return f
    return None


class WaiverReader:
    """Tells which waivers show to a reader of `docs`. `load` gives the audit data of the units in
    use for a set of documents, None being all of them."""

    def __init__(self, store: Store, docs: frozenset[str],
                 load: Callable[[frozenset[str] | None], AuditCtx]):
        self._store, self._docs, self._load = store, docs, load
        self._loaded: dict[frozenset[str] | None, AuditCtx | None] = {}

    def shows(self, p: Proposal) -> bool:
        if not {s.doc_id for s in p.evidence} <= self._docs:
            return False
        if p.evidence and p.target.get("check") not in PARTLY_QUOTED:
            return True
        if self._finding(p, self._docs) is None:
            return False
        try:
            theirs = acl.resolve(self._store.path, p.proposer, self._store.snapshot_id).docs
        except (acl.AclDenied, *UNREADABLE):
            theirs = None
        f = self._finding(p, theirs) or self._finding(p, None)
        return f is not None and documents(f.subject, f.evidence) <= {d[:16] for d in self._docs}

    def _finding(self, p: Proposal, docs: frozenset[str] | None) -> Finding | None:
        """The waived finding on `docs`; None too when it cannot be worked out, since a refusal
        would tell that there is such a waiver."""
        if docs not in self._loaded:
            try:
                self._loaded[docs] = self._load(docs)
            except UNREADABLE:
                self._loaded[docs] = None
        ctx, at, check = self._loaded[docs], utc_time(p.proposed_at), p.target.get("check")
        if ctx is None or at is None or check not in CHECKS:
            return None
        try:
            return find_finding(ctx, p.target.get("finding_id"), at.date(), [check])
        except DAMAGED:
            return None
