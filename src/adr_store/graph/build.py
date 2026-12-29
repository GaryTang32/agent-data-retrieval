"""Build the statement graph of a store by code (Phase 5 spec §5, P2): read the HEADs
(`graph_inputs`), run the source builders of the corpus in a fixed order (`SOURCES`), merge
what they emit, check it against the closed vocabulary and shard it (`build_graph`).

Every builder takes a `SourceCtx` (the stores, read once) and returns nodes and edges. A node row is
stored as per-document contributions: the rows emitted for one id are grouped by their home document
(a document node's own, a section's document, any other the first document of the row's evidence)
and merged within it (`model.merge_nodes`: the kind must agree, labels keep their first-seen order,
evidence is the sorted union, attrs the union, a conflicting attr refused); that document's shard
holds the contribution. A node that several documents emit (an agency named in many Federal Register
documents) is therefore in each of their shards, and the graph's node is the merge of its
contributions by first label, then document (`merged`, as `overlay.load_graph` does). An edit thus
changes only the shards of the documents it touches. Equal edges (one id) are kept once. The merged
graph must pass `check_graph`. An edge whose evidence lies in one document is in that document's
shard, any other in the cross shard keyed by the first 16 hex of the SHA-256 of its sorted evidence
document ids, one per line. `build_graph(docs=...)` restricts the shards returned to those documents
and the cross shards that touch them; the whole graph is still built and checked. The builders
themselves honour `SourceCtx.docs` (incremental builds, `incremental.py`): with a set of documents
they process only the records, units, table rows and chunks needed to emit every node and edge whose
evidence (for a document or section node, its own document) touches one of them, and may emit more;
`run_sources` runs them unchecked. No
model is called and nothing depends on the clock or on hash order. The build's pages
(`pages.py`) are computed from the merged, checked graph (`graph_pages`); with `docs` they are
the pages of the graph of `docs` alone (`restricted_pages`).
Every mutable input is recorded in `Inputs` and the manifest: the units and tables ids, the
active index and dedup overlay whose chunks the near-duplicates lift (None only when absent;
a damaged or mismatched one fails the build) and the hash of the pattern file.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adr_store import applicability as ap
from adr_store.applicability import Applicability
from adr_store.chunking import StoreChunk
from adr_store.curation.model import set_of
from adr_store.dedup import DedupOverlay
from adr_store.graph.model import (
    PREDICATES_PATH,
    Edge,
    GraphError,
    Node,
    check_graph,
    load_predicates,
    merge_contributions,
    merge_nodes,
)
from adr_store.graph.overlay import BuiltGraph, load_graph_manifest, write_graph
from adr_store.graph.pages import Page, pages_of
from adr_store.graph.sources.common import PATTERNS_PATH
from adr_store.store import Store, StoreError
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.overlay import TablesError
from adr_store.tables.provenance import RowRecord
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit, is_retired

Emitted = tuple[list[Node], list[Edge]]


@dataclass(frozen=True)
class Inputs:
    store_path: Path
    corpus: str
    snapshot: str
    tables_id: str | None
    units_id: str
    index_fingerprint: str | None   # the active index (None: the store has none)
    dedup_id: str | None            # the dedup overlay of its chunks (None: there is none)
    patterns_sha256: str            # config/graph/patterns.json
    curation: str | None = None     # the decision set that the units are of


def _index_and_dedup(store_path: Path, snapshot: str):
    """(the active index, the dedup overlay of its chunks), each None only when absent: no
    `index/active.json`, or no overlay for the index's chunks. Anything else (an index of
    another snapshot, a damaged index or overlay) is a GraphError."""
    from adr_store import dedup, tools
    from adr_store.retrieval.index import chunk_content_sha256

    if not (Path(store_path) / "index" / "active.json").is_file():
        return None, None
    try:
        idx = tools.Tools(store_path).active_index()
    except (tools.ToolError, StoreError, ValueError, OSError) as e:
        raise GraphError(f"{store_path}: the active index cannot be read: {e}") from e
    if idx.snapshot != snapshot:
        raise GraphError(f"{store_path}: the active index is of snapshot {idx.snapshot[:12]}, "
                         f"units/HEAD of {snapshot[:12]}; run `adr index` again")
    try:
        dd = dedup.load_overlay(store_path, snapshot, idx.chunker,
                                chunk_content_sha256(idx.chunks.values()))
    except (StoreError, ValueError, OSError) as e:
        raise GraphError(f"{store_path}: the dedup overlay cannot be read: {e}") from e
    return idx, dd


def graph_inputs(store_path: Path, *, units_id: str | None = None) -> Inputs:
    """The inputs of a graph build: the corpus and snapshot of the units build `units_id` (default
    `units/HEAD`), `tables/HEAD` when there is one, the active index and its dedup overlay when
    there are (`_index_and_dedup`) and the hash of the pattern file. Refuses (GraphError
    NO_UNITS) a store without units/HEAD, and a tables/HEAD of another snapshot."""
    store_path = Path(store_path)
    if units_id is None:
        units_id = units_overlay.read_units_head(store_path)
    if units_id is None:
        raise GraphError(f"NO_UNITS: {store_path} has no units/HEAD; build and promote units "
                         f"first (`adr units build`, `adr units gate`)")
    m = units_overlay.load_units_manifest(store_path, units_id)
    tables_id = tables_overlay.read_head(store_path)
    if tables_id is not None:
        tm = tables_overlay.load_manifest(store_path, tables_id)
        if tm.snapshot != m.snapshot:
            raise GraphError(f"{store_path}: tables/HEAD {tables_id[:12]} describes snapshot "
                             f"{tm.snapshot[:12]}, units/HEAD {units_id[:12]} snapshot "
                             f"{m.snapshot[:12]}")
    idx, dd = _index_and_dedup(store_path, m.snapshot)
    return Inputs(store_path=store_path, corpus=m.corpus, snapshot=m.snapshot,
                  tables_id=tables_id, units_id=units_id,
                  index_fingerprint=None if idx is None else idx.fingerprint,
                  dedup_id=None if dd is None else dd.overlay_id,
                  patterns_sha256=_sha256_file(PATTERNS_PATH), curation=set_of(m))


@dataclass
class SourceCtx:
    inputs: Inputs
    store: Store
    units: list[Unit]
    tables: dict[str, list[RowRecord]]
    applicability: Applicability | None
    dedup: DedupOverlay | None
    docs: frozenset[str] | None          # None: every document; else what touches these
    chunks: Mapping[str, StoreChunk] = field(default_factory=dict)  # the dedup overlay's
    cache: dict[str, Any] = field(default_factory=dict)             # per-build memo

    def touches(self, *doc_ids: str) -> bool:
        """Whether a builder must emit what is stated in (or depends on) these documents:
        always without `docs`, else when one of them is in `docs`."""
        return self.docs is None or any(d in self.docs for d in doc_ids)

    def text(self, doc_id: str) -> str:
        texts = self.cache.setdefault("texts", {})
        if doc_id not in texts:
            texts[doc_id] = self.store.text(doc_id)
        return texts[doc_id]


def _dedup_of(inputs: Inputs) -> tuple[DedupOverlay | None, dict[str, StoreChunk]]:
    """The recorded dedup overlay and the chunks of the recorded index; GraphError when either
    is no longer the one `inputs` names."""
    if inputs.index_fingerprint is None:
        return None, {}
    idx, dd = _index_and_dedup(inputs.store_path, inputs.snapshot)
    found = (None if idx is None else idx.fingerprint, None if dd is None else dd.overlay_id)
    if found != (inputs.index_fingerprint, inputs.dedup_id):
        raise GraphError(f"{inputs.store_path}: the active index or dedup overlay changed since "
                         f"the inputs were read")
    return (None, {}) if dd is None else (dd.overlay, dict(idx.chunks))


def load_ctx(inputs: Inputs, docs: frozenset[str] | None = None) -> SourceCtx:
    """Read the stores a build needs, once."""
    path = inputs.store_path
    store = Store.open(path, inputs.snapshot)
    m = units_overlay.load_units_manifest(path, inputs.units_id)
    # one that a decision retired is no statement of the store
    units = [u for u in units_overlay.load_units(path, m) if not is_retired(u)]
    tables: dict[str, list[RowRecord]] = {}
    if inputs.tables_id is not None:
        tm = tables_overlay.load_manifest(path, inputs.tables_id)
        for t in tm.tables:
            try:
                tables[t.table] = tables_overlay.load_rows(path, tm, t.table)
            except TablesError as e:
                raise GraphError(str(e)) from e
    dd, chunks = _dedup_of(inputs)
    return SourceCtx(inputs=inputs, store=store, units=units, tables=tables,
                     applicability=ap.built_overlay(path, m, inputs.units_id),
                     dedup=dd, docs=docs, chunks=chunks)


# -- merge, check, shard -----------------------------------------------------------------------

def contributions(emitted: Iterable[Node]) -> dict[str, dict[str, Node]]:
    """What each document contributes to each node: the emitted rows grouped by their home
    document (`home`), the rows of one id in one document merged in emission order
    (`merge_nodes`). doc_id -> node id -> node."""
    by_doc: dict[str, list[Node]] = {}
    for n in emitted:
        by_doc.setdefault(home(n), []).append(n)
    return {d: merge_nodes(ns) for d, ns in by_doc.items()}


def merged(contribs: Mapping[str, Mapping[str, Node]]) -> dict[str, Node]:
    """The graph's nodes: every document's contributions merged (`merge_contributions`), as
    `overlay.load_graph` merges the shards."""
    return merge_contributions((d, n) for d, cs in contribs.items() for n in cs.values())


def home(n: Node) -> str:
    """The document whose shard holds an emitted node row: a document node's own, a
    section's document, any other the first document of the row's evidence."""
    if n.kind in ("document", "section"):
        return n.attrs["doc_id"]
    return min(e.doc_id for e in n.evidence)


def shard_key(edge: Edge) -> str | None:
    """The doc id when every evidence document of `edge` is one document; None → cross."""
    docs = {e.doc_id for e in edge.evidence}
    return next(iter(docs)) if len(docs) == 1 else None


def cross_key(edge: Edge) -> str:
    docs = sorted({e.doc_id for e in edge.evidence})
    return hashlib.sha256("\n".join(docs).encode("utf-8")).hexdigest()[:16]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def predicates_sha256(path: Path = PREDICATES_PATH) -> str:
    return _sha256_file(path)


def _sources() -> dict[str, tuple[Callable[[SourceCtx], Emitted], ...]]:
    from adr_store.graph.sources import bench, common, gov, research

    shared = (common.structure, common.units_nodes, common.supersedes, common.near_duplicates)
    return {
        "gov": (*shared, gov.provisions_and_closure, gov.fr_links, gov.waterways,
                gov.procedures),
        "research": (*shared, research.papers, research.paper_citations),
        "bench": (*shared, bench.procedures, bench.mentions),
    }


SOURCES: dict[str, tuple[Callable[[SourceCtx], Emitted], ...]] = _sources()


def run_sources(ctx: SourceCtx) -> tuple[dict[str, dict[str, Node]], dict[str, Edge]]:
    """Every source builder of the corpus on `ctx`, in `SOURCES` order: the node contributions
    by document (`contributions`) and the edges by id, unchecked (with `ctx.docs` an edge may
    name a node not emitted)."""
    if ctx.inputs.corpus not in SOURCES:
        raise GraphError(f"no graph sources for corpus {ctx.inputs.corpus!r}")
    all_nodes: list[Node] = []
    edges: dict[str, Edge] = {}
    for source in SOURCES[ctx.inputs.corpus]:
        ns, es = source(ctx)
        all_nodes += ns
        for e in es:
            edges.setdefault(e.edge_id, e)
    return contributions(all_nodes), edges


def built_graph(inputs: Inputs, shards: Mapping[str, tuple[list[Node], list[Edge]]],
                cross: Mapping[str, list[Edge]], pages: list[Page] | None = None
                ) -> BuiltGraph:
    """A `BuiltGraph` of `inputs` holding these shards, cross shards and pages, in canonical
    order (keys sorted; nodes by node id, edges by edge id, pages by page id, as `write_graph`
    writes them)."""
    def by_id(es: list[Edge]) -> list[Edge]:
        return sorted(es, key=lambda e: e.edge_id)

    return BuiltGraph(corpus=inputs.corpus, snapshot=inputs.snapshot,
                      tables_id=inputs.tables_id, units_id=inputs.units_id,
                      shards={k: (sorted(shards[k][0], key=lambda n: n.node_id),
                                  by_id(shards[k][1])) for k in sorted(shards)},
                      cross={k: by_id(cross[k]) for k in sorted(cross)},
                      predicates_sha256=predicates_sha256(),
                      patterns_sha256=inputs.patterns_sha256,
                      index_fingerprint=inputs.index_fingerprint, dedup_id=inputs.dedup_id,
                      pages=None if pages is None else sorted(pages, key=lambda p: p.page_id),
                      curation=inputs.curation)


def graph_pages(ctx: SourceCtx, nodes: Mapping[str, Node], edges: Iterable[Edge]) -> list[Page]:
    """The pages of the merged graph (`pages.pages_of`): a global artifact, computed from the
    whole graph's nodes and edges by every build, full or incremental."""
    return pages_of(nodes, edges, ctx.inputs.corpus, ctx.text)


def build_graph(inputs: Inputs, *, docs: frozenset[str] | None = None) -> BuiltGraph:
    """The graph of `inputs` by code (module docstring); `docs` restricts the shards returned."""
    if inputs.corpus not in SOURCES:
        raise GraphError(f"no graph sources for corpus {inputs.corpus!r}")
    preds = load_predicates()
    ctx = load_ctx(inputs)
    contribs, edges = run_sources(ctx)
    nodes = merged(contribs)
    check_graph(nodes, edges.values(), preds)
    pages = graph_pages(ctx, nodes, edges.values())
    shards: dict[str, tuple[list[Node], list[Edge]]] = {}
    cross: dict[str, list[Edge]] = {}
    for d, cs in contribs.items():
        if docs is None or d in docs:
            shards.setdefault(d, ([], []))[0].extend(cs.values())
    for e in edges.values():
        d = shard_key(e)
        if d is not None:
            if docs is None or d in docs:
                shards.setdefault(d, ([], []))[1].append(e)
        elif docs is None or any(x.doc_id in docs for x in e.evidence):
            cross.setdefault(cross_key(e), []).append(e)
    if docs is not None:
        pages = restricted_pages(shards, cross, frozenset(docs), inputs.corpus, ctx.text)
    return built_graph(inputs, shards, cross, pages)


def restricted_pages(shards: Mapping[str, tuple[list[Node], list[Edge]]],
                     cross: Mapping[str, list[Edge]], docs: frozenset[str], corpus: str,
                     text: Callable[[str], str]) -> list[Page]:
    """The pages of the graph of `docs` alone, built from it (`pages.pages_of`), not cut from
    the whole graph's: the nodes merged from the contributions of the shards of `docs`, the
    edges of those shards and of the cross shards whose every evidence document is one of
    `docs`. What a build restricted to `docs` holds (`build_graph(docs=...)`, the probes'
    reference stores), so a page built from hidden content differs from it."""
    nodes = merge_contributions((d, n) for d, (ns, _) in sorted(shards.items()) if d in docs
                                for n in ns)
    edges = [e for d, (_, es) in shards.items() if d in docs for e in es] + [
        e for es in cross.values() for e in es if all(r.doc_id in docs for r in e.evidence)]
    return pages_of(nodes, edges, corpus, text)


def without_decisions(store_path: Path, graph_id: str | None) -> str | None:
    """The uncurated graph that the build `graph_id` is, or was made from."""
    m = None if graph_id is None else load_graph_manifest(store_path, graph_id)
    return graph_id if m is None or m.curation is None else m.curation.base


def base_graph(store_path: Path, units_id: str, graph_id: str | None) -> tuple[str, bool]:
    """The graph of the uncurated units `units_id`, which the graph of a decision set is a child of:
    `graph_id` when it is one, else a new child of it. Whether it is new."""
    if graph_id is not None and load_graph_manifest(store_path, graph_id).units_id == units_id:
        return graph_id, False
    built = build_graph(graph_inputs(store_path, units_id=units_id))
    return write_graph(store_path, built, graph_id)[0], True
