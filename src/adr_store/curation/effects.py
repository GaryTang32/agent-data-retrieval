"""What a proposal changes, in words (Phase 6 spec §7: what `adr curate show` prints)."""

from __future__ import annotations

import json
from pathlib import Path

from adr_store.curation.audit import Caller
from adr_store.curation.model import Proposal
from adr_store.curation.shape import one_line
from adr_store.curation.state import read_state
from adr_store.curation.view import View
from adr_store.units.overlay import _model_fields
from adr_store.units.tools_units import labels, reader_text


def before_after(store_path: Path, p: Proposal) -> tuple[str, str]:
    """What the proposal changes, in words: before it is applied, and after. It tells only of the
    target; `p` must be visible to who reads it."""
    t, c = p.target, p.change
    if p.kind == "waive":
        return (f"the audit reports finding {t['finding_id']} of {t['check']}",
                f"the audit lists it as waived ({c['reason']})")
    if p.kind == "add_unit":
        return "there is no such unit", f"{c['type']}: {c['title']}\n{one_line(c['body'])}"
    if p.kind == "resolve_ref":
        return (f"{t['canonical_ref']} cites {t['target_ref']}, which is not in its document",
                f"{t['canonical_ref']} cites {t['target_ref']}, which is read as "
                f"{c['resolved_ref']}")
    base = View(store_path, Caller(None, None, True, None)).base
    if p.kind == "set_end":
        env = base.envelopes.get(t["doc_id"])
        start = "an unknown day" if env is None or env.valid_from is None else env.valid_from
        end = "with no known end" if env is None or env.valid_to is None else (
            f"until {env.valid_to}")
        return f"in force from {start}, {end}", (f"in force from {start}, until {c['valid_to']} "
                                                 f"(no longer on that day)")
    unit = next((u for u in base.units if u.unit_id == t["unit_id"]), None)
    if unit is None:
        return "the unit is not in the store any more", "nothing: it cannot be applied"
    if p.kind == "add_alias":
        # each in quotes, since a label can hold a separator
        now = [json.dumps(x, ensure_ascii=False) for x in [*labels(unit), c["label"]]]
        return f"labels: {'; '.join(now[:-1])}", f"labels: {'; '.join(now)}"
    if p.kind == "retire":
        return f"{unit.title}\n{reader_text(unit)}", (
            "not in the unit index, the unit tools, closures or the graph; the source text stays "
            "searchable and readable")
    if p.kind == "confirm_field":
        field = _model_fields(unit).get(t["field"]) or {"value": None, "status": None}
        value = f"{t['field']}: {json.dumps(field['value'], ensure_ascii=False)}"
        return f"{value} ({field['status']})", f"{value} (verified)" if (
            c["verdict"] == "verified") else f"{t['field']}: null (ungrounded)"
    g = unit.governance

    def said(owner: object, reviewed: object, due: object) -> str:
        return (f"owner: {owner or 'none'}; last reviewed: {reviewed or 'never'}; next review: "
                f"{due or 'none'}")

    return said(g.owner, g.last_verified_at, g.review_due), said(
        c["owner"] or g.owner, c["reviewed_at"] or g.last_verified_at,
        c["review_due"] or g.review_due)


def effect_note(store_path: Path, p: Proposal) -> str | None:
    """What readers will see of a `set_end` (spec §7), which is less than one may expect; None for
    the other kinds."""
    if p.kind != "set_end":
        return None
    note = (f"by default search still returns the document; a question about "
            f"{p.change['valid_to']} or a later day does not")
    if read_state(store_path)[0].graph is not None:
        note += ("; and the graph, by default, drops its relations, because it hides any relation "
                 "that has an end date")
    return note
