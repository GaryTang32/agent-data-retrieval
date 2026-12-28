"""Checks of what a person should look at again (Phase 6 spec §5): `unverified_field`, a
model-written value that no check confirmed, and `review_overdue`, a review date that has
passed."""

from __future__ import annotations

from adr_store.curation.checks.common import (
    CHECKS,
    AuditCtx,
    audited,
    by_id,
    finding,
    reslice,
)
from adr_store.curation.model import Finding
from adr_store.units.envelope import Unit
from adr_store.units.overlay import _model_fields

QUOTE_MAX = 400     # characters shown of a unit whose review is due: a unit can be a whole paper


def _groups(ctx: AuditCtx, values) -> dict[tuple, list[Unit]]:
    """The audited units by (document, canonical ref, value), for each value of `values(unit)`.
    Units of one document can share a ref (a marker repeated in the source): they then share the
    finding, as they share its key."""
    out: dict[tuple, list[Unit]] = {}
    for u in ctx.units:
        if audited(ctx, u.doc_id):
            for v in values(u):
                out.setdefault((u.doc_id, u.canonical_ref, v), []).append(u)
    return out


def unverified_field(ctx: AuditCtx) -> list[Finding]:
    """One finding per model-written field that is `auto-accepted`, with the field's quotes."""
    out = []
    for (doc_id, ref, name), units in _groups(ctx, lambda u: [
            n for n, f in _model_fields(u).items() if f["status"] == "auto-accepted"]).items():
        out.append(finding(
            "unverified_field", {"doc_id": doc_id, "canonical_ref": ref, "field": name},
            also={"unit_ids": [u.unit_id for u in units]},
            evidence=[reslice(ctx, doc_id, *q["span"]) for u in units
                      for q in u.body[name]["quotes"]],
            detail=f"{name} of {ref} was written by a model and its quotes do not confirm it",
            repair=["confirm_field", "waive"]))
    return by_id(out)


def review_overdue(ctx: AuditCtx) -> list[Finding]:
    """One finding per unit whose review date is before the audit date."""
    out = []
    for (doc_id, ref, due), units in _groups(ctx, lambda u: [
            d.isoformat() for d in [u.governance.review_due]
            if d is not None and d < ctx.as_of]).items():
        out.append(finding(
            "review_overdue", {"doc_id": doc_id, "canonical_ref": ref, "review_due": due},
            also={"unit_ids": [u.unit_id for u in units]},
            evidence=[reslice(ctx, doc_id, r.start, min(r.end, r.start + QUOTE_MAX))
                      for r in (u.source_refs[0] for u in units)],
            detail=f"the review of {ref} was due on {due}", repair=["review"]))
    return by_id(out)


CHECKS["unverified_field"] = unverified_field
CHECKS["review_overdue"] = review_overdue
