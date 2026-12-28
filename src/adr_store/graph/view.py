"""The caller's visible subgraph (Phase 5 spec §3 constraint 6, §5.3, §10, ruling P8).

`visible(g, docs, ...)` is the graph as a caller whose documents are `docs` (None: every
document) may see it:

- a **node** exists when at least one document of `docs` contributes to it (the shards hold each
  document's own contribution, `overlay.Graph.contributions`); it is the merge
  (`model.merge_contributions`, the one merge rule) of those visible contributions only, each with
  its evidence cut to `docs`, so it shows only the labels and evidence of visible documents;
- an **edge** exists when every document of its evidence is in `docs` and both its ends exist;
- **time**: with `as_of`, only edges valid then (open ends admit); without it, only edges still
  valid (no `valid_to`) unless `include_superseded`. Recorded time: `known_at` None is the
  current build (edges not invalidated); a build number k keeps the edges asserted in build k
  (`recorded_from <= k` and not invalidated by k). `history` holds the visible edges invalidated
  by then (`recorded_to` set, at most k), for `graph_neighbors(history=True)`;
- **pages**: the evidence-first pages of the view's page-worthy concepts, chosen by degree in
  the view (`pages.view_page_worthy`), each as the view sees it (`pages.page_for_view`: only
  claims of visible documents and visible sources; none for a hidden concept), in `pages`.
  The time filter applied, (`as_of`, `include_superseded`, `known_at`), is kept in `time` (the
  community cache's view key reads it, `communities.view_key`).

So a hidden document is nonexistent: the view equals the graph built from `docs` alone, and a
traversal of the view never passes through a hidden node. Adjacency lists are sorted by
(predicate, other end, edge id, recorded_from), so every traversal is in a total order. Views are
kept in an LRU of `VIEW_CACHE` by (graph id, documents, filters, recorded time): a graph id names
its content, so a cached view never changes an answer. Loaded graphs are kept likewise
(`load`, by store and graph id, re-checked against the files' versions).
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from adr_store.graph.model import Edge, Node, merge_contributions
from adr_store.graph.overlay import Graph, _build_dir, files_of, load_graph
from adr_store.graph.pages import Page, pages_for_view

VIEW_CACHE = 16
GRAPH_CACHE = 4

_LOCK = threading.Lock()
_VIEWS: OrderedDict[tuple, GraphView] = OrderedDict()
_GRAPHS: OrderedDict[tuple[str, str], tuple[tuple, Graph]] = OrderedDict()


@dataclass(frozen=True)
class GraphView:
    graph_id: str
    nodes: dict[str, Node]
    out: dict[str, tuple[Edge, ...]]   # by src, sorted by (predicate, dst, edge id, rec. from)
    inn: dict[str, tuple[Edge, ...]]   # by dst, sorted by (predicate, src, edge id, rec. from)
    history: tuple[Edge, ...] = ()     # visible invalidated edges, sorted by (edge id, rec. from)
    pages: tuple[Page, ...] = ()       # the graph's pages as this view sees them (`visible`)
    # the time filter `visible` applied: (as_of ISO date or None, include_superseded, known_at);
    # None for a view made by `view_of` (the community cache's view key reads it)
    time: tuple[str | None, bool, int | None] | None = None

    def degree(self, node: str) -> int:
        return len(self.out.get(node, ())) + len(self.inn.get(node, ()))


def in_time(e: Edge, as_of: date | None, include_superseded: bool) -> bool:
    """The valid-time rule (module docstring)."""
    if as_of is not None:
        return (e.valid_from is None or e.valid_from <= as_of) and (
            e.valid_to is None or as_of < e.valid_to)
    return include_superseded or e.valid_to is None


def known(e: Edge, known_at: int | None) -> bool:
    """Asserted in build `known_at` (None: the current build)."""
    if known_at is None:
        return e.recorded_to is None
    return e.recorded_from <= known_at and (e.recorded_to is None or known_at < e.recorded_to)


def invalidated(e: Edge, known_at: int | None) -> bool:
    """Invalidated by build `known_at` (None: by now)."""
    return e.recorded_to is not None and (known_at is None or e.recorded_to <= known_at)


def _sorted(edges: dict[str, list[Edge]], other: str) -> dict[str, tuple[Edge, ...]]:
    return {k: tuple(sorted(v, key=lambda e: (e.predicate, getattr(e, other), e.edge_id,
                                              e.recorded_from)))
            for k, v in sorted(edges.items())}


def view_of(graph_id: str, nodes: Iterable[Node], edges: Iterable[Edge],
            history: Iterable[Edge] = ()) -> GraphView:
    """The view of these nodes and edges as they are (no filter): an edge whose ends are not
    both among `nodes` is left out."""
    by_id = {n.node_id: n for n in sorted(nodes, key=lambda n: n.node_id)}
    out: dict[str, list[Edge]] = {}
    inn: dict[str, list[Edge]] = {}
    for e in edges:
        if e.src in by_id and e.dst in by_id:
            out.setdefault(e.src, []).append(e)
            inn.setdefault(e.dst, []).append(e)
    past = sorted((e for e in history if e.src in by_id and e.dst in by_id),
                  key=lambda e: (e.edge_id, e.recorded_from))
    return GraphView(graph_id, by_id, _sorted(out, "dst"), _sorted(inn, "src"), tuple(past))


def _cut(n: Node, docs: frozenset[str]) -> Node:
    if all(r.doc_id in docs for r in n.evidence):
        return n
    return n.model_copy(update={"evidence": tuple(r for r in n.evidence if r.doc_id in docs)})


def visible(g: Graph, docs: frozenset[str] | None, *, as_of: date | None,
            include_superseded: bool, known_at: int | None) -> GraphView:
    """The subgraph of `g` visible with documents `docs` (module docstring), LRU-cached."""
    docs = None if docs is None else frozenset(docs)
    key = (g.graph_id, docs, as_of, include_superseded, known_at)
    with _LOCK:
        if key in _VIEWS:
            _VIEWS.move_to_end(key)
            return _VIEWS[key]
    if docs is None:
        nodes: Iterable[Node] = g.nodes.values()
    else:
        nodes = merge_contributions((d, _cut(n, docs)) for rows in g.contributions.values()
                                    for d, n in rows if d in docs).values()

    def shown(e: Edge) -> bool:
        return (docs is None or all(r.doc_id in docs for r in e.evidence)) and \
            in_time(e, as_of, include_superseded)

    view = view_of(g.graph_id, nodes,
                   (e for e in g.edges if known(e, known_at) and shown(e)),
                   (e for e in g.edges if invalidated(e, known_at) and shown(e)))
    view = replace(view, time=(None if as_of is None else as_of.isoformat(),
                               bool(include_superseded), known_at))
    if g.pages:
        corpus = getattr(g.manifest, "corpus", "")
        view = replace(view, pages=pages_for_view(g.pages, view, corpus))
    with _LOCK:
        _VIEWS[key] = view
        while len(_VIEWS) > VIEW_CACHE:
            _VIEWS.popitem(last=False)
    return view


def _stat(path: Path) -> tuple | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _state(store_path: Path, g: Graph) -> tuple:
    """The versions of the files of `g` (its manifest and every file it lists)."""
    d = _build_dir(store_path, g.graph_id)
    return (_stat(d / "manifest.json"), *(_stat(d / f.path) for f in files_of(g.manifest)))


def load(store_path: Path, graph_id: str) -> Graph:
    """The graph `graph_id` with its history (`overlay.load_graph`), checked; reused while
    its files keep the version they had when it was loaded. GraphError when it does not
    load."""
    key = (str(Path(store_path).resolve()), graph_id)
    with _LOCK:
        hit = _GRAPHS.get(key)
        if hit is not None:
            _GRAPHS.move_to_end(key)
    if hit is not None and hit[0] == _state(store_path, hit[1]):
        return hit[1]
    g = load_graph(store_path, graph_id, history=True)
    state = _state(store_path, g)
    if None not in state:
        with _LOCK:
            _GRAPHS[key] = (state, g)
            while len(_GRAPHS) > GRAPH_CACHE:
                _GRAPHS.popitem(last=False)
    return g
