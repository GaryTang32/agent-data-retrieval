"""The store as one caller sees it (Phase 6 spec §9): their documents, the units on them, the
findings of their own audit, and which proposals show to them.

**What a caller can see is all there is, for them.** A target, a quoted document, a finding or a
proposal they cannot see is refused in the words used for one that does not exist, and the search
for an identical open proposal, a list and an id's prefix are worked out on what they see. A
proposal is visible to who sees its target and all its evidence. Two rules keep what it says inside
that: but for a waiver, whose evidence is its finding's, a proposal quotes only its target's
document and the other versions of it, which share its access (P14); and it answers a finding of
the proposer's only when it names every document the finding is about. A waiver without evidence
names no document, so it is visible to those whose own audit has its finding, on the day it was
proposed; one of a check of `STEWARD_ONLY` is visible to stewards only."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Any

from adr_store.acl import AclDenied
from adr_store.curation.audit import Caller
from adr_store.curation.checks import CHECKS, STEWARD_ONLY, AuditCtx, load_audit_ctx
from adr_store.curation.checks.common import UNREADABLE
from adr_store.curation.model import Check, Finding, Proposal, Span
from adr_store.curation.shape import CurationError, day
from adr_store.curation.state import Ids, read_state
from adr_store.store import Store, StoreError
from adr_store.units.envelope import Unit

REFUSED = ("the proposals of this store cannot be read or checked for you now; a steward or the "
           "operator is told why")
# what a damaged file of the store raises where it is read
DAMAGED = (StoreError, OSError, UnicodeDecodeError)


@contextmanager
def reading(caller: Caller) -> Iterator[None]:
    """Turn what a damaged store raises into a refusal: with the reason for a steward or the
    operator, and for anyone else the same words whatever the damage, as in an audit."""
    try:
        yield
    except CurationError:
        raise
    except DAMAGED as e:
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
                    return self.finding(p.target["finding_id"], day(p), [check]) is not None
                except DAMAGED:
                    return False        # a refusal would tell that there is such a proposal
        return about(p.target, p.evidence) <= {d[:16] for d in self.docs}


def about(named: Mapping[str, Any], evidence: Iterable[Span]) -> set[str]:
    """The documents that a proposal's target or a finding's subject names, and those of the
    evidence, each by the 16 digits that a unit's id ends with."""
    docs = [s.doc_id for s in evidence]
    docs += [r["doc_id"] for r in (named, *named.get("values", ()), *named.get("rows", ()))
             if "doc_id" in r]
    units = [*named.get("unit_ids", ()), *([named["unit_id"]] if "unit_id" in named else ())]
    return {d[:16] for d in docs} | {u.rsplit("/", 1)[-1] for u in units}
