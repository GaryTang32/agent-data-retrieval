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
  of a check of `STEWARD_ONLY` is visible to stewards only.

**An approved proposal can come to be stuck**: a steward who may see every document would not see
it, since its document left the store, or the finding is gone while which it was shown. `stuck`
finds these, by one rule whoever asks, so that a steward can withdraw them (`decide`). It tells no
more of them than an id, a kind and a reason, and only of those that are stuck for certain. Nearly
all are visible to nobody but the operator, who does not decide. The exception is a waiver without a
quote of a `stale_golden` finding that is there only for who lacks a document: they still see it."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Literal

from adr_store.acl import AclDenied
from adr_store.curation.audit import Caller
from adr_store.curation.checks import STEWARD_ONLY, AuditCtx, load_audit_ctx
from adr_store.curation.checks.common import DAMAGED, UNREADABLE
from adr_store.curation.checks.parts import head_text, sets_in_use, units_to_decide_on
from adr_store.curation.model import Check, Finding, Kind, Proposal
from adr_store.curation.shape import CurationError, day
from adr_store.curation.state import CurationStateError, Ids, load_set, serving_base
from adr_store.curation.waivers import PARTLY_QUOTED, documents, find_finding
from adr_store.handles import units_manifest
from adr_store.store import Store, StoreError
from adr_store.tables.overlay import TABLES_DIR, load_manifest
from adr_store.units.envelope import Unit
from adr_store.units.overlay import load_units_manifest

Gone = Literal["document gone", "finding gone"]
UNTOLD = ("which repairs are stuck cannot be told now: a part of this store that an audit reads is "
          "missing, damaged or of another snapshot; repair it first (a steward's or the operator's "
          "`adr audit` says how)")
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
        try:
            return self.gone(p) is None
        except DAMAGED:
            return False        # a refusal would tell that there is such a waiver

    def gone(self, p: Proposal) -> Gone | None:
        """What the caller's documents do not have, without which they cannot see the proposal. One
        of `DAMAGED` when the store is too damaged to say; `shows` hides that, and `stuck` must
        not take it for a finding that is gone."""
        if not documents(p.target, p.evidence) <= {d[:16] for d in self.docs}:
            return "document gone"
        if p.kind != "waive":
            return None
        check = p.target["check"]
        if check in STEWARD_ONLY and not self.caller.steward:
            return "finding gone"
        if p.evidence and check not in PARTLY_QUOTED:
            return None
        found = self.finding(p.target["finding_id"], day(p), [check], p)
        return "finding gone" if found is None else None


# -- approved, and not visible with every document -----------------------------------------------

@dataclass(frozen=True)
class Stuck:
    """An approved proposal that a steward who may see every document would not see."""

    pid: str
    kind: Kind
    reason: Gone


def stuck(store_path: Path) -> list[Stuck]:
    """The approved proposals that would not be shown even to a steward who may see every document
    of the store, by id. It does not depend on who asks, who must be a steward.

    StoreError when what is read for every proposal (`_Whole`, the log, the files) is damaged,
    whatever is approved. The message is `UNTOLD` whatever the fault, since the fault can name a
    document that the asker does not see; `__cause__` has it. A waiver whose own finding cannot be
    looked up is not known to be stuck. It is left out without a word: a refusal would tell that
    there is one, and keep those that are stuck for certain from being withdrawn."""
    from adr_store.curation.proposals import all_entries  # it imports this module

    try:
        view = _Whole(Path(store_path))
        approved = [e for e in all_entries(view.path) if e.status == "approved"]
    except DAMAGED as e:
        raise StoreError(UNTOLD) from e
    out = []
    for e in approved:
        with suppress(*DAMAGED):
            if (why := view.gone(e.proposal)) is not None:
                out.append(Stuck(e.pid, e.proposal.kind, why))
    return sorted(out, key=lambda s: s.pid)


class _Whole(View):
    """The store as a steward who may see every document has it, for `stuck`. A finding that is not
    there must be gone, not unread. So this raises where `View` makes do with less: beside a damaged
    curation state or damaged units, and for parts that an audit takes for absent when they are
    damaged, or reads although they are of another snapshot.

    Units and tables are read whatever is approved. If only a waiver asked for them, a refusal
    would tell that there is one."""

    def __init__(self, store_path: Path):
        store = open_store(store_path, Caller(None, None, True, None))
        super().__init__(store_path, Caller(None, frozenset(store.doc_ids()), True,
                                            store.snapshot_id))
        self.tables = self._tables_in_use()
        self._in_use, self.base     # noqa: B018  (read now)

    @cached_property
    def _units_ids(self) -> tuple[str | None, str | None]:
        ids, base = serving_base(self.path, self.store.snapshot_id)
        return ids.units, ids.units if base is None else base.units

    def _tables_in_use(self) -> str | None:
        """The tables in use, None when the store never had any. After an ingest, those from before
        lack the rows of the new documents: a finding that is not in them may be back in the
        next."""
        head, units = head_text(self.path / TABLES_DIR / "HEAD"), self._units_ids[0]
        if units is None:
            raise StoreError("the store has no units in use")
        try:
            m = load_units_manifest(self.path, units)
            tables = None if head is None else load_manifest(self.path, head)
        except UNREADABLE as e:
            raise StoreError(f"{type(e).__name__}: {e}") from e
        if tables is None and m.tables_id is not None:
            raise StoreError("tables/HEAD is missing, and the units in use were built with tables")
        # `adr audit` asks nothing of tables of another corpus than the units'
        if tables is not None and tables.corpus == m.corpus and (
                tables.snapshot != self.store.snapshot_id):
            raise StoreError("the tables in use are of another snapshot than the store's")
        return head

    def finding(self, id_: str, as_of: date, checks: Iterable[Check], p: Proposal | None = None
                ) -> Finding | None:
        checks = list(checks)
        f = super().finding(id_, as_of, checks, p)
        if f is None:
            # what each of these reads, and without which it finds nothing and says nothing
            ctx = self._in_use
            unread = {"value_conflict": self.tables is None, "open_ended": not ctx.envelopes,
                      "stale_golden": ctx.golden_missing or ctx.golden_error is not None}
            if lacks := [c for c in checks if unread.get(c)]:
                raise StoreError(f"{lacks[0]}: what this check reads is not there")
        return f
