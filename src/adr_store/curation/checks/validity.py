"""Checks of validity dates (Phase 6 spec §5): `open_ended`, a temporary rule that the store
never ends, and `version_overlap`, two texts of one provision in force at once."""

from __future__ import annotations

import json
from datetime import date

from adr_store.applicability import Envelope, _dates_range
from adr_store.curation.checks.common import (
    CHECKS,
    AuditCtx,
    audited,
    by_id,
    finding,
    reslice,
)
from adr_store.curation.model import Finding, Span
from adr_store.units.envelope import Unit


def _dates_text(ctx: AuditCtx, doc_id: str) -> tuple[list[Span], str]:
    """The `dates` value of a Federal Register document as its stored text writes it, when there is
    one and it is found; and what to say of it."""
    text = ctx.store.text(doc_id)
    try:
        dates = json.loads(text).get("dates")
        if not dates:
            return [], "it states no dates"
        span = _dates_range(text, dates, 0, len(dates))
    except ValueError:      # no JSON, or the value is not where the stored form has it
        return [], "its dates could not be located in its stored text"
    return [reslice(ctx, doc_id, *span)], "none was read from its dates"


def open_ended(ctx: AuditCtx) -> list[Finding]:
    """One finding per temporary rule without an end date, whether or not it has begun."""
    out = []
    for doc_id, env in ctx.envelopes.items():
        if env.status != "temporary_rule" or env.valid_to is not None or (
                env.superseded_by is not None and not ctx.include_superseded):
            continue
        evidence, why = _dates_text(ctx, doc_id)
        out.append(finding(
            "open_ended", {"doc_id": doc_id}, also={"version_label": env.version_label},
            evidence=evidence,
            detail=f"temporary rule {env.version_label} has no end date: {why}",
            repair=["set_end", "waive"]))
    return by_id(out)


def _overlap(a: Envelope | None, b: Envelope | None) -> bool:
    """Whether two validity intervals share a day; an unknown start or end is open, and an end is
    exclusive, so versions that meet do not overlap."""
    def begins_before_end(x: Envelope | None, y: Envelope | None) -> bool:
        start: date | None = None if x is None else x.valid_from
        end: date | None = None if y is None else y.valid_to
        return start is None or end is None or start < end

    return begins_before_end(a, b) and begins_before_end(b, a)


def version_overlap(ctx: AuditCtx) -> list[Finding]:
    """One finding per provision (one `canonical_ref` of rule cards) with different texts, in
    different documents, valid on one day; it names every such text. Two texts of one ref in one
    document are a marker repeated in the source, not versions."""
    groups: dict[str, list[Unit]] = {}
    for u in ctx.units:
        if u.type == "rule_card" and audited(ctx, u.doc_id):
            groups.setdefault(u.canonical_ref, []).append(u)
    out = []
    for ref, units in groups.items():
        units.sort(key=lambda u: (u.hashes["text"], u.unit_id))
        hit = [u for u in units if any(
            v.hashes["text"] != u.hashes["text"] and v.doc_id != u.doc_id
            and _overlap(ctx.envelopes.get(u.doc_id), ctx.envelopes.get(v.doc_id))
            for v in units)]
        if not hit:
            continue
        texts = sorted({u.hashes["text"] for u in hit})
        out.append(finding(
            "version_overlap", {"canonical_ref": ref, "texts": texts},
            also={"unit_ids": [u.unit_id for u in hit]},
            evidence=[reslice(ctx, u.doc_id, u.source_refs[0].start, u.source_refs[0].end)
                      for u in hit],
            detail=f"{ref} has {len(texts)} different texts in force at once",
            repair=["set_end", "retire", "waive"]))
    return by_id(out)


CHECKS["open_ended"] = open_ended
CHECKS["version_overlap"] = version_overlap
