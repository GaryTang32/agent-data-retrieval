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
  paper citing itself is dropped. Evidence is the identifier's span, then the catalogue rows
  the edge depends on (those whose id or DOI matched, and the citing paper's row): a hidden
  manifest hides the edge, which would otherwise say the id is in the catalogue (P8). The
  edges are therefore in cross shards.

Both honour `ctx.docs`: a table row is processed when its document is in it; a document's
reference list when the document is, or when a catalogue row's document is (every citation's
evidence names catalogue rows).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adr_store.graph.model import Edge, EvidenceRef, Node, node_id
from adr_store.graph.sources.common import (
    doc_node_id,
    edge,
    ev,
    load_patterns,
    node,
    prov_span,
)

if TYPE_CHECKING:
    from adr_store.graph.build import Emitted, SourceCtx


def papers(ctx: SourceCtx) -> Emitted:
    nodes: list[Node] = []
    edges: list[Edge] = []
    for r in ctx.tables.get("papers", []):
        row, span = r.row, prov_span(r.prov.get("id"))
        if span is None or not ctx.touches(r.doc_id):
            continue
        paper = node_id("paper", row["id"])
        nodes.append(node("paper", row["id"], [row.get("title"), row["id"]], [span],
                          arxiv_id=row.get("arxiv_id") or None, doi=row.get("doi") or None))
        if row.get("venue_id") and (at := prov_span(r.prov.get("venue"))) is not None:
            nodes.append(node("venue", row["venue_id"], [row.get("venue")], [at]))
            edges.append(edge(ctx, "published_in", paper, node_id("venue", row["venue_id"]),
                              [at]))
        if row.get("topic") and (at := prov_span(r.prov.get("topic"))) is not None:
            nodes.append(node("topic", row["topic"], [row["topic"]], [at]))
            edges.append(edge(ctx, "in_topic", paper, node_id("topic", row["topic"]), [at]))
        for topic, p in zip(row.get("also_in_list") or [], r.prov.get("also_in_list") or [],
                            strict=False):
            if (at := prov_span(p)) is not None:
                nodes.append(node("topic", topic, [topic], [at]))
                edges.append(edge(ctx, "also_listed_in", paper, node_id("topic", topic), [at]))
    for r in ctx.tables.get("paper_authors", []):
        if not ctx.touches(r.doc_id):
            continue
        row = r.row
        at = prov_span(r.prov.get("raw")) or prov_span(r.prov.get("id"))
        if not row.get("author_id") or at is None:
            continue
        nodes.append(node("author", row["author_id"], [row.get("raw")], [at]))
        edges.append(edge(ctx, "authored_by", node_id("paper", row["id"]),
                          node_id("author", row["author_id"]), [at]))
    return nodes, edges


Rows = dict[str, list[EvidenceRef]]   # paper id -> the catalogue row spans that give it


def _catalogue(ctx: SourceCtx) -> tuple[dict[str, Rows], dict[str, Rows], dict[str, Rows]]:
    """(arXiv id → rows, lower-cased DOI → rows, file URI → rows), each the paper ids with
    the spans of the manifest rows that hold the id, DOI or file."""
    arxiv: dict[str, Rows] = {}
    doi: dict[str, Rows] = {}
    files: dict[str, Rows] = {}
    for r in ctx.tables.get("papers", []):
        row, span = r.row, prov_span(r.prov.get("id"))
        if span is None:
            continue
        for index, value in ((arxiv, (row.get("arxiv_id") or "").strip()),
                             (doi, (row.get("doi") or "").strip().lower()),
                             (files, f"file://{row['local_file']}" if row.get("local_file")
                              else "")):
            if value:
                index.setdefault(value, {}).setdefault(row["id"], []).append(span)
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
    rows_docs = {s.doc_id for index in (arxiv, doi, files) for rows in index.values()
                 for spans in rows.values() for s in spans}
    every = ctx.touches(*rows_docs)     # every edge's evidence names catalogue rows
    edges: list[Edge] = []
    for d in ctx.store.doc_ids():
        if not (every or ctx.touches(d)):
            continue
        src = ctx.store.source(d)
        regions = _regions(ctx, d, cfg["scan"].get(src.format))
        if not regions:
            continue
        citing = files.get(src.uri, {})
        sources = ([(node_id("paper", p), citing[p]) for p in sorted(citing)]
                   or [(doc_node_id(d), [])])
        text = ctx.text(d)
        for start, end in regions:
            hits: list[tuple[int, int, Rows]] = []
            for m in pats["arxiv"].finditer(text, start, end):
                hits.append((m.start(), m.end(), arxiv.get(m.group(1), {})))
            for m in pats["doi"].finditer(text, start, end):
                value = m.group(0).rstrip(cfg["doi_trailing"])
                hits.append((m.start(), m.start() + len(value), doi.get(value.lower(), {})))
            for a, b, cited in sorted(hits, key=lambda h: (h[0], h[1])):
                for p in sorted(cited):
                    for s, own_rows in sources:
                        if s == node_id("paper", p):
                            continue
                        rows = sorted(set(cited[p]) | set(own_rows),
                                      key=lambda r: (r.doc_id, r.start, r.end))
                        edges.append(edge(ctx, "cites_paper", s, node_id("paper", p),
                                          [ev(d, a, b), *rows]))
    return [], edges
