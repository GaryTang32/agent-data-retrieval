"""`stale_golden`: a golden item whose evidence is superseded or absent (Phase 6 spec §5). The
golden file is a file of questions beside the store, so only a steward sees this check."""

from __future__ import annotations

from adr_store.curation.checks.common import (
    CHECKS,
    QUOTE_MAX,
    AuditCtx,
    by_id,
    finding,
    reslice,
)
from adr_store.curation.model import Finding


def stale_golden(ctx: AuditCtx) -> list[Finding]:
    """One finding per item with an evidence document that the store does not hold, or with none
    that is not superseded. An item without evidence (its answer is that there is none) is not
    stale. With `docs`, a document outside it is absent, as in a store that does not hold it."""
    if not ctx.golden:
        return []
    held = set(ctx.store.doc_ids())
    if ctx.docs is not None:
        held &= ctx.docs
    out = []
    for item in ctx.golden:
        docs = {e["doc_id"] for e in item["evidence"]}
        absent = sorted(docs - held)
        superseded = sorted(d for d in docs & held if d in ctx.envelopes
                            and ctx.envelopes[d].superseded_by is not None)
        if not docs or not (absent or len(superseded) == len(docs)):
            continue
        out.append(finding(
            "stale_golden", {"item_id": item["id"]},
            also={"absent": absent, "superseded": superseded},
            evidence=[reslice(ctx, e["doc_id"], e["char_start"],
                              min(e["char_end"], e["char_start"] + QUOTE_MAX))
                      for e in item["evidence"] if e["doc_id"] in superseded],
            detail=f"of the {len(docs)} evidence documents of this item, {len(absent)} are absent "
                   f"and {len(superseded)} superseded", repair=["waive"]))
    return by_id(out)


CHECKS["stale_golden"] = stale_golden
