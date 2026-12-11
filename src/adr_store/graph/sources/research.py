"""The research source builders (Phase 5 spec §4.1, §5.2, P5).

- `papers`: from the Phase 3 `papers` and `paper_authors` tables, a `paper` node per catalogue
  id (rows that repeat an id are one paper), an `author`, `venue` and `topic` node per entity
  id or topic name, and `authored_by`, `published_in`, `in_topic` and `also_listed_in` per
  row; evidence is the row's cell span (an author's own characters where located, else the
  row).
- `paper_citations`: `cites_paper` from a citing paper (a PDF whose path is a catalogue row's
  `local_file`) or document to a catalogue paper, only where a reference list carries an arXiv
  id or DOI that a catalogue row has (P5). A PDF's reference list is the text after its last
  "References" or "Bibliography" heading line; a markdown document's are its list items. A
  paper citing itself is dropped. Evidence is the identifier's span.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adr_store.graph.model import Edge, EvidenceRef, Node, node_id
from adr_store.graph.sources.common import doc_node_id, edge, ev, load_patterns, node
from adr_store.tables.provenance import ValueProv

if TYPE_CHECKING:
    from adr_store.graph.build import Emitted, SourceCtx


def _span(p) -> EvidenceRef | None:
    if not isinstance(p, ValueProv) or p.start is None:
        return None
    return ev(p.doc_id, p.start, p.end)


def papers(ctx: SourceCtx) -> Emitted:
    nodes: list[Node] = []
    edges: list[Edge] = []
    for r in ctx.tables.get("papers", []):
        row, span = r.row, _span(r.prov.get("id"))
        if span is None:
            continue
        paper = node_id("paper", row["id"])
        nodes.append(node("paper", row["id"], [row.get("title"), row["id"]], [span],
                          arxiv_id=row.get("arxiv_id") or None, doi=row.get("doi") or None))
        if row.get("venue_id") and (at := _span(r.prov.get("venue"))) is not None:
            nodes.append(node("venue", row["venue_id"], [row.get("venue")], [at]))
            edges.append(edge(ctx, "published_in", paper, node_id("venue", row["venue_id"]),
                              [at]))
        if row.get("topic") and (at := _span(r.prov.get("topic"))) is not None:
            nodes.append(node("topic", row["topic"], [row["topic"]], [at]))
            edges.append(edge(ctx, "in_topic", paper, node_id("topic", row["topic"]), [at]))
        for topic, p in zip(row.get("also_in_list") or [], r.prov.get("also_in_list") or [],
                            strict=False):
            if (at := _span(p)) is not None:
                nodes.append(node("topic", topic, [topic], [at]))
                edges.append(edge(ctx, "also_listed_in", paper, node_id("topic", topic), [at]))
    for r in ctx.tables.get("paper_authors", []):
        row = r.row
        at = _span(r.prov.get("raw")) or _span(r.prov.get("id"))
        if not row.get("author_id") or at is None:
            continue
        nodes.append(node("author", row["author_id"], [row.get("raw")], [at]))
        edges.append(edge(ctx, "authored_by", node_id("paper", row["id"]),
                          node_id("author", row["author_id"]), [at]))
    return nodes, edges


def _catalogue(ctx: SourceCtx) -> tuple[dict[str, set[str]], dict[str, set[str]],
                                        dict[str, set[str]]]:
    """(arXiv id → paper ids, lower-cased DOI → paper ids, file URI → paper ids)."""
    arxiv: dict[str, set[str]] = {}
    doi: dict[str, set[str]] = {}
    files: dict[str, set[str]] = {}
    for r in ctx.tables.get("papers", []):
        row = r.row
        if row.get("arxiv_id"):
            arxiv.setdefault(row["arxiv_id"].strip(), set()).add(row["id"])
        if row.get("doi"):
            doi.setdefault(row["doi"].strip().lower(), set()).add(row["id"])
        if row.get("local_file"):
            files.setdefault(f"file://{row['local_file']}", set()).add(row["id"])
    return arxiv, doi, files


def _regions(ctx: SourceCtx, doc_id: str, how: str | None) -> list[tuple[int, int]]:
    pats = load_patterns()["citations"]["compiled"]
    text = ctx.text(doc_id)
    if how == "references":
        heads = list(pats["references_heading"].finditer(text))
        return [(heads[-1].end(), len(text))] if heads else []
    if how == "list_items":
        return [m.span() for m in pats["list_item"].finditer(text)]
    return []


def paper_citations(ctx: SourceCtx) -> Emitted:
    cfg = load_patterns()["citations"]
    pats = cfg["compiled"]
    arxiv, doi, files = _catalogue(ctx)
    edges: list[Edge] = []
    for d in ctx.store.doc_ids():
        src = ctx.store.source(d)
        regions = _regions(ctx, d, cfg["scan"].get(src.format))
        if not regions:
            continue
        citing = sorted(files.get(src.uri, ()))
        sources = [node_id("paper", p) for p in citing] or [doc_node_id(d)]
        text = ctx.text(d)
        for start, end in regions:
            hits: list[tuple[int, int, set[str]]] = []
            for m in pats["arxiv"].finditer(text, start, end):
                hits.append((m.start(), m.end(), arxiv.get(m.group(1), set())))
            for m in pats["doi"].finditer(text, start, end):
                value = m.group(0).rstrip(cfg["doi_trailing"])
                hits.append((m.start(), m.start() + len(value), doi.get(value.lower(), set())))
            for a, b, cited in sorted(hits, key=lambda h: (h[0], h[1])):
                for p in sorted(cited):
                    for s in sources:
                        if s != node_id("paper", p):
                            edges.append(edge(ctx, "cites_paper", s, node_id("paper", p),
                                              [ev(d, a, b)]))
    return [], edges
