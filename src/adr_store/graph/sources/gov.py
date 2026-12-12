"""The gov source builders (Phase 5 spec §4.1, §5.2).

- `provisions_and_closure`: from each rule card (a `provision` node, `common.units_nodes`),
  `cites` per resolved cross-reference (to the cited card's provision, or else to the closure
  `cites` entry of the card that is the target, else the first under it; evidence the
  reference's span), and from its closure entries `exception_of` (card → the provision it is
  an exception of; evidence the card's then the target's span), `context_of` (context
  provision → card; evidence the context's then the card's span) and `defines` (the provision
  holding the definition → the concept, evidence the definition's span: one edge per
  definition, however many cards it applies to), and `uses_term` per `defined_terms` entry
  (card → concept, evidence the card's text). A closure target that is no card (a
  non-modal provision) is a `provision` node at the text version of its span. Closure never
  leaves the card's document (Phase 4 P5), so neither do these edges.
- `fr_links`: from the Phase 3 Federal Register tables, an `fr_document` node per document
  number (attrs `type`, `publication_date` and `effective_date`, `FR_ATTRS`, each value's cell
  span in its evidence) and `amends_part`, `issued_by`, `in_docket` per row with an entity id, and
  `part_of_agency` per agency row whose parent agency is listed in the same document; each
  edge's evidence is the row's cell span.
- `waterways`: `names_waterway` per `waterways` entity row: an FR drawbridge title (evidence the
  title part) or, per 33 CFR 117 section whose heading names it, the section (evidence the
  name in the heading).
- `procedures`: the IRM procedure steps (`common.procedure_steps`) and `mentions` of IRM
  sections, forms and letters in each step's text (`patterns.json`, P6; a letter is a `form`
  node).

Each builder honours `ctx.docs` (a card is processed when its document or a closure entry's
is in it, a table row when its document is; a row's cell spans are in its document).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adr_store.graph.model import Edge, EvidenceRef, Node, node_id
from adr_store.graph.sources.common import (
    edge,
    ev,
    first_ref,
    load_patterns,
    mentions_in,
    node,
    procedure_steps,
    prov_span,
    provision_node_id,
    section_of,
    step_node_id,
    unit_node_id,
)
from adr_store.tables.ecfr import ecfr_sections, heading_waterway_text
from adr_store.tables.provenance import RowRecord
from adr_store.units.ecfr import provisions
from adr_store.units.envelope import text_sha12

if TYPE_CHECKING:
    from adr_store.graph.build import Emitted, SourceCtx


# the FR document node's attrs (FR1) and the `fr_documents` columns they are read from
FR_ATTRS = (("type", "type"), ("publication_date", "publication_date"),
            ("effective_date", "effective_on"))


def _under(ref: str, target: str) -> bool:
    return ref == target or ref.startswith(target + "(")


def provisions_and_closure(ctx: SourceCtx) -> Emitted:
    cards = {u.unit_id: u for u in ctx.units if u.type == "rule_card"}
    nodes: list[Node] = []
    edges: list[Edge] = []

    at_span = {(u.doc_id, r.start, r.end): u for u in cards.values()
               if (r := first_ref(u)) is not None}

    def provision_at(ref: str, doc_id: str, a: int, b: int) -> str:
        """The provision `ref` at [a, b) of `doc_id`: its card's node, else a node of the
        provision at the text version of the span."""
        card = at_span.get((doc_id, a, b))
        if card is not None:
            return unit_node_id(card)
        version = text_sha12(ctx.text(doc_id)[a:b])
        nodes.append(node("provision", f"{ref}@{version}", [ref], [ev(doc_id, a, b)],
                          provision_id=ref, version=version))
        return provision_node_id(ref, version)

    def target(entry: dict) -> str:
        card = cards.get(entry.get("unit_id") or "")
        if card is not None:
            return unit_node_id(card)
        return provision_at(entry["ref"], entry["doc_id"], *entry["span"])

    def definer(entry: dict) -> str | None:
        """The provision holding a `defines` entry's definition span (the innermost)."""
        a, b = entry["span"]
        held = [p for p in _provisions(ctx, entry["doc_id"]) if p.start <= a and b <= p.end]
        if not held:
            return None
        p = min(held, key=lambda p: (p.end - p.start, p.start))
        return provision_at(p.provision_id, p.doc_id, p.start, p.end)

    for u in sorted(cards.values(), key=lambda c: c.unit_id):
        src = unit_node_id(u)
        here = first_ref(u)
        closure = u.body.get("closure", [])
        if here is None or not ctx.touches(u.doc_id, *(e["doc_id"] for e in closure)):
            continue
        for x in u.body.get("cross_refs", []):
            if x["resolution"] != "resolved":
                continue
            span = [ev(u.doc_id, *x["span"])]
            cited = cards.get(x.get("target_unit") or "")
            if cited is not None:
                dst = unit_node_id(cited)
            else:
                under = [e for e in closure if e["relation"] == "cites"
                         and _under(e["ref"], x["target_ref"])]
                if not under:
                    continue
                dst = target(next((e for e in under if e["ref"] == x["target_ref"]), under[0]))
            if dst != src:
                edges.append(edge(ctx, "cites", src, dst, span))
        for e in closure:
            there = ev(e["doc_id"], *e["span"])
            if e["relation"] == "exception_of":
                dst = target(e)
                if dst != src:
                    edges.append(edge(ctx, "exception_of", src, dst, [here, there]))
            elif e["relation"] == "context":
                dst = target(e)
                if dst != src:
                    edges.append(edge(ctx, "context_of", dst, src, [there, here]))
            elif e["relation"] == "defines" and e.get("unit_id"):
                where = definer(e)
                if where is not None:
                    edges.append(edge(ctx, "defines", where, node_id("concept", e["unit_id"]),
                                      [there]))
        for concept_id in u.body.get("defined_terms", []):
            edges.append(edge(ctx, "uses_term", src, node_id("concept", concept_id), [here]))
    return nodes, edges


def _provisions(ctx: SourceCtx, doc_id: str) -> list:
    memo = ctx.cache.setdefault("provisions", {})
    if doc_id not in memo:
        memo[doc_id] = provisions(ctx.store, doc_id)
    return memo[doc_id]


def _fr_ids(ctx: SourceCtx) -> dict[str, str]:
    """doc id → FR document number, from `fr_documents`."""
    return {r.doc_id: str(r.row["id"]) for r in ctx.tables.get("fr_documents", [])
            if r.row.get("id") is not None}


def fr_links(ctx: SourceCtx) -> Emitted:
    nodes: list[Node] = []
    edges: list[Edge] = []
    numbers = _fr_ids(ctx)
    for r in ctx.tables.get("fr_documents", []):
        if not ctx.touches(r.doc_id):
            continue
        span = prov_span(r.prov.get("id"))
        if r.row.get("id") is None or span is None:
            continue
        # its type and dates, each with its cell span as evidence (P8: what the node shows is
        # what its evidence supports); effective_date is the document's `effective_on`
        shown = {attr: (r.row.get(col), prov_span(r.prov.get(col))) for attr, col in FR_ATTRS}
        spans = [span] + [s for v, s in shown.values() if v is not None and s is not None]
        nodes.append(node("fr_document", str(r.row["id"]), [str(r.row["id"]), r.row.get("title")],
                          sorted(set(spans), key=lambda e: (e.doc_id, e.start, e.end)),
                          doc_id=r.doc_id,
                          **{a: v if s is not None else None for a, (v, s) in shown.items()}))

    def link(table: str, id_col: str, kind: str, predicate: str, label_col: str,
             span_col: str) -> None:
        for r in ctx.tables.get(table, []):
            if not ctx.touches(r.doc_id):
                continue
            number, key, span = numbers.get(r.doc_id), r.row.get(id_col), prov_span(
                r.prov.get(span_col))
            if number is None or key is None or span is None:
                continue
            nodes.append(node(kind, key, [r.row.get(label_col)], [span]))
            edges.append(edge(ctx, predicate, node_id("fr_document", number),
                              node_id(kind, key), [span]))

    link("fr_cfr_refs", "cfr_part_id", "cfr_part", "amends_part", "cfr_part", "cfr_part")
    link("fr_agencies", "agency_id", "agency", "issued_by", "name", "name")
    link("fr_dockets", "docket_id", "docket", "in_docket", "docket", "docket")
    by_doc: dict[str, list[RowRecord]] = {}
    for r in ctx.tables.get("fr_agencies", []):
        if ctx.touches(r.doc_id):
            by_doc.setdefault(r.doc_id, []).append(r)
    for rows in by_doc.values():
        for r in rows:
            parent_id = r.row.get("parent_id")
            if parent_id is None or r.row.get("agency_id") is None:
                continue
            parent = next((p for p in rows if p.row.get("fr_agency_id") == parent_id
                           and p.row.get("agency_id") is not None), None)
            a, b = prov_span(r.prov.get("parent_id")), None if parent is None else prov_span(
                parent.prov.get("name"))
            if parent is None or a is None or b is None:
                continue
            edges.append(edge(ctx, "part_of_agency", node_id("agency", r.row["agency_id"]),
                              node_id("agency", parent.row["agency_id"]), [a, b]))
    return nodes, edges


def waterways(ctx: SourceCtx) -> Emitted:
    nodes: list[Node] = []
    edges: list[Edge] = []
    fr_rows = {r.doc_id: r for r in ctx.tables.get("fr_documents", [])}
    headings: dict[str, list] = {}
    named: dict[str, tuple[str, set[str], list[EvidenceRef]]] = {}
    for w in ctx.tables.get("waterways", []):
        row, doc = w.row, w.doc_id
        if not ctx.touches(doc):
            continue
        found: list[tuple[str, EvidenceRef]] = []
        if row["source_table"] == "fr_documents":
            fr = fr_rows.get(doc)
            if fr is None or fr.row.get("id") is None:
                continue
            for key, p in zip(fr.row.get(row["source_column"]) or [],
                              fr.prov.get(row["source_column"]) or [], strict=False):
                if key == row["raw"] and (span := prov_span(p)) is not None:
                    found.append((node_id("fr_document", str(fr.row["id"])), span))
                    break
        elif row["source_table"] == "ecfr_headings":
            if doc not in headings:
                headings[doc] = ecfr_sections(ctx.store, doc)
            for s in headings[doc]:
                text = heading_waterway_text(s.heading)
                if s.state is None or text != row["raw"]:
                    continue
                at = s.heading.find(text)
                span = ev(doc, s.heading_span[0] + at, s.heading_span[0] + at + len(text))
                section = section_of(ctx, doc, s.start, s.end)
                if section is not None:
                    found.append((section, span))
        for src, span in found:
            got = named.setdefault((row["entity_id"], doc), (row["key"], set(), []))
            got[1].add(row["raw"])
            got[2].append(span)
            edges.append(edge(ctx, "names_waterway", src, node_id("waterway", row["entity_id"]),
                              [span]))
    # one row per waterway and document (that document's contribution), its names byte-sorted
    for (eid, _), (key, raws, spans) in sorted(named.items()):
        nodes.append(node("waterway", eid, sorted(raws, key=lambda x: x.encode()), spans,
                          entity_key=key))
    return nodes, edges


def procedures(ctx: SourceCtx) -> Emitted:
    nodes, edges, steps = procedure_steps(ctx)
    names = load_patterns()["corpora"]["gov"]["patterns"]
    for u, s in steps:
        ns, es = mentions_in(ctx, step_node_id(u, s["id"]), u.doc_id, *s["span"], names)
        nodes += ns
        edges += es
    return nodes, edges
