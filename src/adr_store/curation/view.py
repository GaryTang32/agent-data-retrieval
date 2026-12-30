"""The store as one caller sees it (Phase 6 spec §9): their documents, the units on them, the
findings of their own audit, and which proposals show to them.

**What a caller can see is all there is, for them.** A target, a quoted document, a finding or a
proposal they cannot see is refused in the words used for one that does not exist, and the search
for an identical open proposal, a list and an id's prefix are worked out on what they see. A
proposal is visible to who sees its target and all its evidence. What it says stays inside that:
- One that is no waiver quotes only its target's document and the other versions of it, which share
  its access (P14), and it answers a finding of the proposer's only when the finding is about no
  other document.
- A waiver may be about a document that it does not quote; `waivers.py` says who then sees it. One
  of a check of `STEWARD_ONLY` is visible to stewards only."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from datetime import date
from functools import cached_property
from pathlib import Path

from adr_store.acl import AclDenied
from adr_store.curation.audit import Caller
from adr_store.curation.checks import STEWARD_ONLY, AuditCtx, load_audit_ctx
from adr_store.curation.checks.common import DAMAGED, UNREADABLE
from adr_store.curation.checks.parts import sets_in_use, units_to_decide_on
from adr_store.curation.model import Check, Finding, Proposal
from adr_store.curation.shape import CurationError, day
from adr_store.curation.state import CurationStateError, Ids, load_set, serving_base
from adr_store.curation.waivers import PARTLY_QUOTED, documents, find_finding
from adr_store.handles import units_manifest
from adr_store.store import Store, StoreError
from adr_store.units.envelope import Unit

REFUSED = ("the proposals of this store cannot be read or checked for you now; the operator is "
           "told why")


class ProposalFileError(StoreError):
    """A proposal's file is damaged. The message names it, and so holds a proposal's id."""


@contextmanager
def reading(caller: Caller, refused: str = REFUSED) -> Iterator[None]:
    """Turn what a damaged store raises into a refusal: with the reason for a steward or the
    operator, and for anyone else the same words, `refused`, whatever the damage, as in an audit.
    A steward gets these words too for a proposal's file, since they may not be able to see that
    proposal."""
    try:
        yield
    except CurationError:
        raise
    except DAMAGED as e:
        text = str(e) if isinstance(e, StoreError) else f"{type(e).__name__}: {e}"
        told = caller.name is None or (
            caller.steward and not isinstance(e, ProposalFileError))
        raise CurationError(text if told else refused) from e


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
        """(The units in use, those a decision set is applied to.) For a steward also beside a
        damaged curation state or damaged units when decisions of a known set are lost, as far as
        the rest of the store tells them (`units_to_decide_on`): what is damaged is repaired only
        after they decided again."""
        try:
            ids, base = serving_base(self.path, self.store.snapshot_id)
        except CurationStateError:
            if (found := self._beside_damage()) is None:
                raise
            return found
        units = (ids.units, ids.units if base is None else base.units)
        if self.caller.steward and any(units_manifest(self.path, i) is None for i in units):
            return self._beside_damage() or units
        return units

    def _beside_damage(self) -> tuple[str, str] | None:
        from adr_store.curation.decide import lost_decisions  # it imports this module

        if not self.caller.steward or (lost := lost_decisions(self.path)) is None or (
                lost.curation is None):
            return None
        return units_to_decide_on(self.path, self.store.snapshot_id)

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

    def finding(self, id_: str, as_of: date, checks: Iterable[Check], p: Proposal | None = None
                ) -> Finding | None:
        """The finding of `checks` with this id, as the caller's audit gives it on `as_of`. With
        `p`, a proposal of the set in use, also one of the base: `p` or another decision of the set
        settled it, and `p` must be decided again when the log lost its decision."""
        checks = [c for c in checks if self.caller.steward or c not in STEWARD_ONLY]
        f = find_finding(self._in_use, id_, as_of, checks)
        if f is None and p is not None and self.base is not self._in_use and self._is_applied(p):
            f = find_finding(self.base, id_, as_of, checks)
        return f

    def _is_applied(self, p: Proposal) -> bool:
        """Whether the decision set in use holds `p`; it may when the set cannot be read."""
        for id_ in (ids := sets_in_use(self.path)):
            with suppress(CurationStateError):
                return p in load_set(self.path, id_).proposals
        return bool(ids)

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
        if not documents(p.target, p.evidence) <= {d[:16] for d in self.docs}:
            return False
        if p.kind != "waive":
            return True
        check = p.target["check"]
        if check in STEWARD_ONLY and not self.caller.steward:
            return False
        if p.evidence and check not in PARTLY_QUOTED:
            return True
        try:
            return self.finding(p.target["finding_id"], day(p), [check], p) is not None
        except DAMAGED:
            return False        # a refusal would tell that there is such a waiver
