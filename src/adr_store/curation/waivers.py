"""What a waiver tells of the documents of its finding (Phase 6 spec §9).

A waiver names a finding, and the finding names its documents. The quotes of nearly every finding
name them all, and then a waiver, which holds these quotes, is visible to who sees the documents
they are from. Two kinds of waiver may say less than that: one without a quote, and one of a check
of `PARTLY_QUOTED`, whose finding may name a document that no quote of it is from. Shown by its
quotes alone it could tell a reader that a document they see is in conflict with one they do not.

So these are shown only to a reader whose own audit, too, has the finding, on the day of the
proposal. That the finding is about more documents than they see is not told, neither by the
waiver nor by its absence: who proposed it, and what they see or saw, does not enter into it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date
from typing import Any

from adr_store.curation.checks import CHECKS, AuditCtx
from adr_store.curation.model import Check, Finding, Span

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
