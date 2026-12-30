"""`stale_golden`: a golden item whose evidence is absent, or gone from the newest version of its
document (Phase 6 spec §5). The golden file is a file of questions beside the store, so only a
steward sees this check."""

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
    """One finding per item that the store can no longer answer: (a) the store does not hold an
    evidence document, or (b) every evidence document is superseded and none of the quotes stands
    in the newest version of its document. Not stale: an item with an `as_of` date, by (b), since
    it asks about the version of that day; and an item without evidence (its answer is that there
    is none). With `docs`, a document outside it is absent, as in a store that does not hold it."""
    if not ctx.golden:
        return []
    held = set(ctx.store.doc_ids())
    if ctx.docs is not None:
        held &= ctx.docs
    texts: dict[str, str] = {}

    def stands(quote: str, newest: str | None) -> bool:
        if newest is None:
            return False
        if newest not in texts:
            texts[newest] = _words(ctx.store.text(newest))
        return bool(_words(quote)) and _words(quote) in texts[newest]

    out = []
    for item in ctx.golden:
        docs = {e["doc_id"] for e in item["evidence"]}
        absent = sorted(docs - held)
        superseded = sorted(d for d in docs & held if _newer(ctx, d) is not None)
        newest = {d: _newest(ctx, held, d) for d in superseded}
        if absent:
            newest = {}
            detail = (f"of the {len(docs)} evidence documents of this item, {len(absent)} "
                      f"{'is' if len(absent) == 1 else 'are'} not in the store: "
                      f"{', '.join(absent)}")
        elif docs and len(superseded) == len(docs) and item.get("as_of") is None and not any(
                stands(e["quote"], newest[e["doc_id"]]) for e in item["evidence"]):
            named = sorted({d or "one that the audit does not see" for d in newest.values()})
            detail = ("the evidence of this item is superseded, and no quote of it stands in the "
                      f"newest version: {', '.join(named)}")
        else:
            continue
        out.append(finding(
            "stale_golden", {"item_id": item["id"]},
            also={"absent": absent, "superseded": superseded,
                  "newest": sorted({d for d in newest.values() if d is not None})},
            evidence=[reslice(ctx, e["doc_id"], e["char_start"],
                              min(e["char_end"], e["char_start"] + QUOTE_MAX))
                      for e in item["evidence"] if e["doc_id"] in superseded],
            detail=detail, repair=["waive"]))
    return by_id(out)


def _words(text: str) -> str:
    return " ".join(text.split())


def _newer(ctx: AuditCtx, doc_id: str) -> str | None:
    e = ctx.envelopes.get(doc_id)
    return None if e is None else e.superseded_by


def _newest(ctx: AuditCtx, held: set[str], doc_id: str) -> str | None:
    """The last version of the document's chain; None when the chain leaves `held` (or has no
    end)."""
    seen = {doc_id}
    while (newer := _newer(ctx, doc_id)) is not None:
        if newer not in held or newer in seen:
            return None
        seen.add(doc_id := newer)
    return doc_id


CHECKS["stale_golden"] = stale_golden
