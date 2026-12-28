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


def _dates_text(ctx: AuditCtx, doc_id: str) -> list[Span]:
    """The `dates` value of a Federal Register document, as its stored text writes it; none when
    the document gives no such value."""
    text = ctx.store.text(doc_id)
    try:
        dates = json.loads(text).get("dates")
        return [reslice(ctx, doc_id, *_dates_range(text, dates, 0, len(dates)))] if dates else []
    except ValueError:
        return []


def open_ended(ctx: AuditCtx) -> list[Finding]:
    """One finding per temporary rule without an end date, whether or not it has begun."""
    out = []
    for doc_id, env in ctx.envelopes.items():
        if env.status != "temporary_rule" or env.valid_to is not None or (
                env.superseded_by is not None and not ctx.include_superseded):
            continue
        evidence = _dates_text(ctx, doc_id)
        out.append(finding(
            "open_ended", {"doc_id": doc_id}, also={"version_label": env.version_label},
            evidence=evidence,
            detail=f"temporary rule {env.version_label} has no end date: "
                   + ("none was read from its dates" if evidence else "it states no dates"),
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
    """One finding per provision (one `canonical_ref` of one unit type) with different texts valid
    on one day, naming every such text."""
    groups: dict[tuple[str, str], list[Unit]] = {}
    for u in ctx.units:
        if audited(ctx, u.doc_id):
            groups.setdefault((u.type, u.canonical_ref), []).append(u)
    out = []
    for (_, ref), units in groups.items():
        units.sort(key=lambda u: (u.hashes["text"], u.unit_id))
        hit = [u for u in units if any(
            v.hashes["text"] != u.hashes["text"]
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
