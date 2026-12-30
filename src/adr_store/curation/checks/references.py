"""`dead_reference`: an in-force rule card cites a provision that its own document does not
hold (Phase 6 spec §5). The units build has already looked each reference up
(`units.ecfr.cross_refs`); this check reads its answer."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator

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


def references(units: Iterable[Unit]) -> Iterator[tuple[Unit, dict, int]]:
    """Every reference of the rule cards of `units`, with its card and its number `k` among those
    of one provision to one target, dangling or not, so that repairing one leaves the others' as
    they are."""
    seen: Counter[tuple] = Counter()
    # a document can hold a provision id twice (a marker repeated in the source): its cards are
    # counted through in text order
    for u in sorted((u for u in units if u.type == "rule_card"),
                    key=lambda u: (u.doc_id, u.source_refs[0].start, u.unit_id)):
        for x in u.body["cross_refs"]:
            place = (u.doc_id, u.canonical_ref, x["target_ref"])
            yield u, x, seen[place]
            seen[place] += 1


def dead_reference(ctx: AuditCtx) -> list[Finding]:
    """One finding per dangling reference."""
    return by_id([finding(
        "dead_reference",
        {"doc_id": u.doc_id, "canonical_ref": u.canonical_ref, "target_ref": x["target_ref"],
         "k": k},
        also={"unit_id": u.unit_id}, evidence=[reslice(ctx, u.doc_id, *x["span"])],
        detail=f"{u.canonical_ref} cites {x['target_ref']}, which is not in its document",
        repair=["resolve_ref", "waive"])
        for u, x, k in references(u for u in ctx.units if audited(ctx, u.doc_id))
        if x["resolution"] == "dangling"])


CHECKS["dead_reference"] = dead_reference
