"""The typed graph tools (Phase 5 spec §6, §7, §10; Task 4): what `Tools.graph_find`,
`graph_neighbors`, `graph_paths` and `related` compute on the caller's visible subgraph
(`graph.view.visible`, P8), their result types and their bounds. `adr_store.tools` resolves the
graph, the caller's view, the filters and the handle, logs the call and calls these.

- `graph_find(text, kinds?)`: nodes a name resolves to, among the visible nodes. Match types, best
  first: `exact` (the text is one of the node's visible names: its labels, or a concept's
  preferred label), `key` (a visible name has the text's Phase 3 base key, `lexicon_key`),
  `alias` (a concept's alternate label; the lexicon key of the text as a rule id,
  `normalise_rule_id`; the node of a Phase 3 entity the text names, `tables.entities.entity_key`
  for agencies, CFR parts, dockets, venues, authors and waterways; the CFR citation aliases of
  `citation_rule_id` and `cfr_part_alias`: "section S" as "§ S", a section node by the rule id
  of its heading's "§ S" ("T CFR S", "§ S", "§S" find it as they find a provision), and "T CFR
  part N", "part N" as the CFR part "T CFR N"). Ranked by match type, then
  degree in the view, then id; at most `limit` (1 to `FIND_LIMIT`, its default; `truncated`
  beyond). Candidates come from
  the graph's lexicon and entity ids, then are judged on the labels the caller can see, so a
  hidden document's spelling never finds a node.
- `graph_neighbors(node, predicates?, direction?, history?)`: one hop, typed, in the view's
  adjacency order (predicate, other end, edge id); `history` adds the invalidated edges with
  their time fields. Pages of `limit` edges (1 to `NEIGHBOR_PAGE`, its default; `limit_arg`);
  the cursor is an offset in that order, so it holds whatever limit the next page takes, and
  `total` is the number of edges paged (the caller's view's: a hidden edge counts nowhere).
- `graph_paths(start, predicates, end?, max_hops)`: with no `end`, the typed walk: hop i follows
  `predicates[i]` (at most `MAX_HOPS` hops), and each node reached after the last hop comes with
  one witness path, the first in adjacency order (`typed_walk`); with `end`, every simple path
  of at most `max_hops` hops whose predicates are drawn from `predicates` (`all_paths`), sorted
  by length, then node ids, then edge ids. A predicate written `^name` follows `name` edges
  backwards (dst to src). No node repeats in a path, so cycles end. Pages of `limit` paths (1
  to `PATH_PAGE`, its default), the cursor and `total` as graph_neighbors'.
- `related(node or text, k)`: Personalized PageRank (`graph.ppr`) from the node, or from the
  text's seeds (`text_seeds`, shared with the `p5-ppr` harness system, spec §7): the visible
  nodes whose labels occur in the text (`lexical_seeds`: a longest-first scan of its word
  n-grams against the lexicon, weight `w_lex`) and the section nodes of the top `k_seed` hits
  of `search` for the text, dedup on as `search` has it (`w_dense` times the max-normalised
  score; a chunk in no section seeds its document node); the top `k` (at most `RELATED_MAX`)
  section and unit nodes (`RELATED_KINDS`) by mass.

A node id the caller cannot see is `UNKNOWN_NODE`, exactly as one that does not exist; the
caller's view (not the filters) decides what is hidden, and the hidden ids a request named are
returned for the log (`hidden`), never in a result. Every result carries the graph id, the
recorded time it was read at (`known_at`, the build number) and the snapshot handle. A node is
shown with its visible labels, its visible evidence and its `SHOWN_ATTRS` (where a document or
section is; an FR document's type, publication and effective dates), `node_out`.

`browse(path, page)` (Task 7) shows one page of the caller's navigation tree (`graph.tree`): a
directory's index page, a leaf's `read` handle with the text of that range (`text`) or a concept
page (`/concepts/`, Task 8: the caller's evidence-first page, `graph.pages`), as `BrowseResult`.
`lexicon_scan` is the longest-match lexical scan that `lexical_seeds`, the pages' `named_in`
claims and the L5 item selection (`adr_eval.phase5.select_l5_items`) share.

`config/graph/layers.json` (`load_layers`) says which Phase 5 layers are on: `adr mcp` serves the
graph tools while `graph_tools` is `on` (`related` also needs `ppr`), and `browse` while `tree`
is `on`; the tree has `/concepts/` while `pages` is `on` and `/communities/` while `communities`
is `on` (Task 9: `graph.communities`, computed when first browsed).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

from adr_eval.corpora import REPO_ROOT
from adr_store.graph.model import NODE_KINDS, Edge, Node, load_predicates, node_id
from adr_store.graph.overlay import Graph, lexicon_key
from adr_store.graph.view import GraphView

FIND_LIMIT = 20
NEIGHBOR_PAGE = 100
PATH_PAGE = 200
MAX_HOPS = 3
RELATED_MAX = 20
WALK_LIMIT = 1_000_000   # edge steps one graph_paths call may take
NO_GRAPH = "no promoted graph for content snapshot {}"
NO_HANDLE_GRAPH = "the handle names no graph (saved before Phase 5)"
UNKNOWN_NODE = "no node with that id"
DIRECTIONS = ("out", "in", "both")
MATCH_TYPES = ("exact", "key", "alias")
RELATED_KINDS = ("section", "provision", "concept", "procedure", "faq", "table_record")
ENTITY_KINDS = (("agencies", "agency"), ("cfr_parts", "cfr_part"), ("dockets", "docket"),
                ("venues", "venue"), ("authors", "author"), ("waterways", "waterway"))
# the node attrs a result shows (FR1): where a document or section is, and an FR document's
# type and dates (`graph.sources.gov.FR_ATTRS`)
SHOWN_ATTRS = ("doc_id", "start", "end", "type", "publication_date", "effective_date")
LAYERS_PATH = REPO_ROOT / "config" / "graph" / "layers.json"
LAYER_NAMES = ("graph_tools", "ppr", "communities", "tree", "pages")
LAYER_VALUES = ("on", "off", "not_measured")


def _err(message: str) -> Exception:
    from adr_store.tools import ToolError  # the tools import this module

    return ToolError(message)


# -- results ----------------------------------------------------------------------------------

class _Result:
    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class NodeOut(_Result):
    node_id: str
    kind: str
    labels: list[str]       # the labels of the documents the caller can see
    evidence: list[dict]    # {doc_id, start, end}, of those documents only
    attrs: dict = field(default_factory=dict)   # its `SHOWN_ATTRS` that have a value


@dataclass(frozen=True)
class EdgeOut(_Result):
    edge_id: str
    predicate: str
    src: str
    dst: str
    evidence: list[dict]    # {doc_id, start, end}
    valid_from: str | None  # ISO dates
    valid_to: str | None
    valid_reason: str
    recorded_from: int      # graph build numbers
    recorded_to: int | None


@dataclass(frozen=True)
class GraphFindResult(_Result):
    text: str
    kinds: list[str] | None
    nodes: list[NodeOut]
    match: list[str]        # per node: exact, key or alias
    truncated: bool         # more than `limit` nodes matched
    snapshot: str
    graph: str
    applicability_filters: dict
    known_at: int
    handle: dict | None = None
    limit: int = FIND_LIMIT  # the most nodes returned (1 to FIND_LIMIT)


@dataclass(frozen=True)
class NeighborsResult(_Result):
    node: NodeOut
    predicates: list[str] | None
    direction: str
    history: bool
    edges: list[EdgeOut]
    nodes: list[NodeOut]    # the other ends of the page's edges, by id
    snapshot: str
    graph: str
    applicability_filters: dict
    known_at: int
    cursor: str | None = None
    next_cursor: str | None = None
    handle: dict | None = None
    limit: int = NEIGHBOR_PAGE  # the page size (1 to NEIGHBOR_PAGE)
    total: int = 0          # the edges the call pages through, in the caller's view


@dataclass(frozen=True)
class PathsResult(_Result):
    start: str
    end: str | None
    predicates: list[str]
    max_hops: int
    paths: list[dict]       # {nodes: [node ids, start first], edges: [EdgeOut as a dict]}
    nodes: list[NodeOut]    # every node of the page's paths, by id
    snapshot: str
    graph: str
    applicability_filters: dict
    known_at: int
    cursor: str | None = None
    next_cursor: str | None = None
    handle: dict | None = None
    limit: int = PATH_PAGE  # the page size (1 to PATH_PAGE)
    total: int = 0          # the paths the call pages through, in the caller's view


@dataclass(frozen=True)
class RelatedResult(_Result):
    node: str | None
    text: str | None
    k: int
    seeds: list[dict]       # {node_id, weight}, by id
    nodes: list[NodeOut]    # by PPR mass, then id
    scores: list[float]
    damping: float
    snapshot: str
    graph: str
    applicability_filters: dict
    known_at: int
    handle: dict | None = None


@dataclass(frozen=True)
class BrowseResult(_Result):
    path: str               # the directory ("/…/") or leaf ("/…/x.md") shown
    kind: str               # root, group, document, section, concepts, communities, scope
    #                         or leaf
    title: str
    page: int               # this page of the directory's index (1 for a leaf)
    pages: int
    index_text: str         # the page as the exported tree holds it (index.md, index-N.md)
    children: list[dict]    # this page's lines: {name, title, kind, count, node_id}
    node_id: str | None     # a document's or section's node
    read: dict | None       # its `read` handle: {doc_id[, start, end]}
    snapshot: str
    graph: str
    applicability_filters: dict
    known_at: int
    handle: dict | None = None
    # a leaf: the text of its `read` range (FR3: a leaf browse shows the section it names;
    # `index_text` stays the leaf page the exported tree holds); None for a directory
    text: str | None = None


def node_out(n: Node) -> NodeOut:
    """A node of the caller's view as a result: its visible labels and evidence, and its
    `SHOWN_ATTRS` with a value. A view node is the merge of its visible documents'
    contributions only (`graph.view.visible`), so every attr shown comes from a visible
    document (P8)."""
    return NodeOut(n.node_id, n.kind, list(n.labels), [r.model_dump() for r in n.evidence],
                   {k: n.attrs[k] for k in SHOWN_ATTRS if n.attrs.get(k) is not None})


def edge_out(e: Edge) -> EdgeOut:
    return EdgeOut(e.edge_id, e.predicate, e.src, e.dst, [r.model_dump() for r in e.evidence],
                   None if e.valid_from is None else e.valid_from.isoformat(),
                   None if e.valid_to is None else e.valid_to.isoformat(), e.valid_reason,
                   e.recorded_from, e.recorded_to)


# -- the scope of a call ----------------------------------------------------------------------

@dataclass(frozen=True)
class Scope:
    """What a graph call reads: the graph, the caller's view of it (of `admitted`, the
    documents of the caller's access that the filters admit, None: every document), the
    caller's documents (None: no ACL layer), the build number the edges are read at and the
    filters applied (as a dict, and as the tools parsed them, `applied`)."""

    graph: Graph
    view: GraphView
    acl_docs: frozenset[str] | None
    known_at: int
    filters: dict = field(default_factory=dict)
    admitted: frozenset[str] | None = None
    applied: object = None      # the tools' parsed filters (`tools._Applied`), for the search

    @property
    def graph_id(self) -> str:
        return self.graph.graph_id

    def hidden(self, ids: Iterable[str]) -> list[str]:
        """The ids of nodes of the graph the caller's access does not reach (for the log)."""
        if self.acl_docs is None:
            return []
        return sorted({i for i in ids if (rows := self.graph.contributions.get(i))
                       and not any(d in self.acl_docs for d, _ in rows)})

    def require(self, nid: object, note: list | None) -> Node:
        """The visible node `nid`, else UNKNOWN_NODE (a hidden id noted in `note`)."""
        if not isinstance(nid, str):
            raise _err(f"a node id must be a string, got {type(nid).__name__}")
        n = self.view.nodes.get(nid)
        if n is None:
            if note is not None:
                note += self.hidden([nid])
            raise _err(UNKNOWN_NODE)
        return n


def known_at_arg(known_at: object, seq: int) -> int:
    if known_at is None:
        return seq
    if isinstance(known_at, bool) or not isinstance(known_at, int) or not 1 <= known_at <= seq:
        raise _err(f"known_at must be a graph build number from 1 to {seq}, got {known_at!r}")
    return known_at


def cursor_arg(cursor: object) -> int:
    if cursor is None:
        return 0
    if not isinstance(cursor, str) or not cursor.isascii() or not cursor.isdigit():
        raise _err(f"cursor must be the next_cursor of a previous page, got {cursor!r}")
    return int(cursor)


def limit_arg(limit: object, top: int) -> int:
    """A page size (or graph_find's most nodes) from 1 to `top`; `top` for None. A cursor is
    an offset in the call's total order, so it holds whatever limit the next page takes."""
    if limit is None:
        return top
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= top:
        raise _err(f"limit must be from 1 to {top}, got {limit!r}")
    return limit


def page(items: list, offset: int, size: int) -> tuple[list, str | None]:
    """(the page at `offset`, the next cursor or None when the page is the last)."""
    chunk = items[offset:offset + size]
    return chunk, str(offset + size) if offset + size < len(items) else None


def kinds_arg(kinds: object) -> tuple[str, ...] | None:
    if kinds is None:
        return None
    if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds) or \
            (bad := sorted(set(kinds) - set(NODE_KINDS))):
        raise _err(f"kinds must be a list of node kinds ({', '.join(NODE_KINDS)})"
                   + (f"; unknown: {', '.join(bad)}" if isinstance(kinds, list)
                      and all(isinstance(k, str) for k in kinds) else ""))
    return tuple(sorted(set(kinds)))


def predicates_arg(predicates: object, *, inverse: bool, optional: bool = False
                   ) -> tuple[str, ...] | None:
    """The predicate names given (each may be `^name` when `inverse`), checked."""
    if predicates is None and optional:
        return None
    what = "predicate names" + (" (or ^name to follow one backwards)" if inverse else "")
    if not isinstance(predicates, list) or not predicates or \
            not all(isinstance(p, str) for p in predicates):
        raise _err(f"predicates must be a non-empty list of {what}")
    known = load_predicates()
    bad = [p for p in predicates
           if (p[1:] if inverse and p.startswith("^") else p) not in known]
    if bad:
        raise _err(f"unknown predicate(s) {', '.join(map(repr, bad))}; the vocabulary: "
                   f"{', '.join(sorted(known))}")
    return tuple(predicates)


# -- graph_find -------------------------------------------------------------------------------

def _entity_nodes(text: str) -> set[str]:
    from adr_store.tables.entities import entity_id, entity_key, load_overrides

    out = set()
    for etype, kind in ENTITY_KINDS:
        k = entity_key(etype, text, load_overrides(etype))
        if k:
            out.add(node_id(kind, entity_id(k)))
    return out


# the CFR citation grammar of graph_find's aliases (module text): a section heading's leading
# "§ <part>.<section>" (one section, not a "§§" range); "[<title> CFR] part <n>"; "section S"
_SECTION_HEAD = re.compile(r"^\s*§\s*(\d+)\.([0-9A-Za-z]+(?:-[0-9A-Za-z]+)?)(?=[\s.,;:]|$)")
_PART_CITE = re.compile(r"^\s*(?:(\d+)\s*C\.?\s?F\.?\s?R\.?\s*)?part\s+(\d+)\s*$",
                        re.IGNORECASE)
_SECTION_WORD = re.compile(r"^\s*(?:section|sec\.)\s+", re.IGNORECASE)


def citation_rule_id(text: str) -> str | None:
    """The rule id `text` cites (`units.ecfr.normalise_rule_id`: "T CFR S(...)", "§ S", "§S",
    a bare number of a part whose title the grammar knows), also when it is written "section
    S" or "sec. S"; else None."""
    from adr_store.units.ecfr import normalise_rule_id

    rid = normalise_rule_id(text)
    if rid is None and (m := _SECTION_WORD.match(text)):
        rid = normalise_rule_id("§ " + text[m.end():])
    return rid


def cfr_part_alias(text: str) -> str | None:
    """"<title> CFR <n>" for a CFR part written "<title> CFR part <n>" (any case, "C.F.R."
    too) or "part <n>" (the title from the part as `normalise_rule_id` takes it for a bare
    number); else None."""
    from adr_store.units.ecfr import _TITLE_OF_PART

    m = _PART_CITE.match(text)
    if m is None:
        return None
    title = m.group(1) or _TITLE_OF_PART.get(m.group(2))
    return None if title is None else f"{int(title)} CFR {m.group(2)}"


_SECTIONS: dict[str, dict[str, frozenset[str]]] = {}


def section_aliases(g: Graph) -> dict[str, frozenset[str]]:
    """The section nodes of `g` (hidden ones too: `find` judges visibility) by the lexicon key
    of the rule id of a label's leading "§ S" (`citation_rule_id`); memoised by graph id."""
    out = _SECTIONS.get(g.graph_id)
    if out is None:
        acc: dict[str, set[str]] = {}
        for nid, n in g.nodes.items():
            if n.kind != "section":
                continue
            for label in n.labels:
                m = _SECTION_HEAD.match(label)
                rid = m and citation_rule_id(f"§ {m.group(1)}.{m.group(2)}")
                if rid:
                    acc.setdefault(lexicon_key(rid), set()).add(nid)
        out = {k: frozenset(v) for k, v in acc.items()}
        _SECTIONS[g.graph_id] = out
    return out


def find(scope: Scope, text: str, kinds: tuple[str, ...] | None, limit: int | None = None
         ) -> tuple[list[tuple[Node, str]], bool, list[str]]:
    """(the matches, best first, at most `limit` (default `FIND_LIMIT`); whether more
    matched; the hidden nodes the text names, for the log)."""
    limit = FIND_LIMIT if limit is None else limit
    g, view = scope.graph, scope.view
    given = text.strip()
    key = lexicon_key(text)
    rid = citation_rule_id(text)
    rid_key = lexicon_key(rid) if rid else ""
    part = cfr_part_alias(text)
    entities = {i for i in _entity_nodes(text) | (_entity_nodes(part) if part else set())
                if i in g.nodes}
    sections = section_aliases(g).get(rid_key, frozenset()) if rid_key else frozenset()
    candidates = (set(g.lexicon.get(key, ())) | set(g.lexicon.get(rid_key, ())) | entities
                  | sections)
    found: dict[str, int] = {}
    for nid in candidates:
        n = view.nodes.get(nid)
        if n is None or (kinds is not None and n.kind not in kinds):
            continue
        # a concept's alternate labels are aliases; any other node's labels are its names
        names = n.labels[:1] if n.kind == "concept" else n.labels
        keys = [lexicon_key(x) for x in n.labels]
        best = None
        if given and given in names:
            best = 0
        elif key and key in keys[:len(names)]:
            best = 1
        elif ((key and key in keys) or (rid_key and rid_key in keys) or nid in entities
              or nid in sections):
            best = 2
        if best is not None:
            found[nid] = best
    hidden = scope.hidden(i for i in candidates
                          if kinds is None or g.nodes.get(i) is None or g.nodes[i].kind in kinds)
    ranked = sorted(found, key=lambda i: (found[i], -view.degree(i), i))
    return ([(view.nodes[i], MATCH_TYPES[found[i]]) for i in ranked[:limit]],
            len(ranked) > limit, hidden)


# -- graph_neighbors --------------------------------------------------------------------------

def _other(e: Edge, node: str) -> str:
    return e.dst if e.src == node else e.src


def neighbor_edges(view: GraphView, node: str, predicates: tuple[str, ...] | None,
                   direction: str, history: bool) -> list[Edge]:
    """The edges at `node` in `direction`, of `predicates` (None: any), with the invalidated
    ones when `history`; sorted by (predicate, other end, edge id, recorded_from)."""
    edges: dict[tuple[str, int], Edge] = {}
    if direction in ("out", "both"):
        edges.update(((e.edge_id, e.recorded_from), e) for e in view.out.get(node, ()))
    if direction in ("in", "both"):
        edges.update(((e.edge_id, e.recorded_from), e) for e in view.inn.get(node, ()))
    if history:
        edges.update(((e.edge_id, e.recorded_from), e) for e in view.history
                     if (direction != "in" and e.src == node)
                     or (direction != "out" and e.dst == node))
    picked = [e for e in edges.values() if predicates is None or e.predicate in predicates]
    return sorted(picked, key=lambda e: (e.predicate, _other(e, node), e.edge_id,
                                         e.recorded_from))


# -- graph_paths ------------------------------------------------------------------------------

Path_ = list[tuple[str, Edge]]   # the nodes after the start, each with the edge that reached it


class _Budget:
    def __init__(self) -> None:
        self.left = WALK_LIMIT

    def spend(self) -> None:
        self.left -= 1
        if self.left < 0:
            raise _err(f"the walk takes more than {WALK_LIMIT:,} steps; give fewer or more "
                       f"specific predicates, or an end")


def _steps(view: GraphView, node: str, predicate: str) -> Iterator[tuple[str, Edge]]:
    """(next node, edge) for one predicate (`^name`: backwards), in adjacency order."""
    if predicate.startswith("^"):
        name = predicate[1:]
        for e in view.inn.get(node, ()):
            if e.predicate == name:
                yield e.src, e
    else:
        for e in view.out.get(node, ()):
            if e.predicate == predicate:
                yield e.dst, e


def typed_walk(view: GraphView, start: str, predicates: tuple[str, ...]
               ) -> list[tuple[str, Path_]]:
    """Every node reached from `start` by following `predicates` in order on a simple path,
    with its witness (the first such path in adjacency order), sorted by node id."""
    found: dict[str, Path_] = {}
    budget = _Budget()
    path: Path_ = []
    seen = {start}

    def go(node: str, i: int) -> None:
        if i == len(predicates):
            found.setdefault(node, list(path))
            return
        for nxt, e in _steps(view, node, predicates[i]):
            budget.spend()
            if nxt in seen:
                continue
            path.append((nxt, e))
            seen.add(nxt)
            go(nxt, i + 1)
            seen.discard(nxt)
            path.pop()

    go(start, 0)
    return sorted(found.items())


def all_paths(view: GraphView, start: str, end: str, predicates: Iterable[str],
              max_hops: int) -> list[Path_]:
    """Every simple path from `start` to `end` of at most `max_hops` edges whose predicates
    are among `predicates` (`^name`: backwards); sorted by length, node ids, edge ids."""
    preds = sorted(set(predicates))
    out: list[Path_] = []
    budget = _Budget()
    path: Path_ = []
    seen = {start}

    def go(node: str) -> None:
        if node == end and path:
            out.append(list(path))
            return
        if len(path) == max_hops:
            return
        steps = sorted(((nxt, e) for p in preds for nxt, e in _steps(view, node, p)),
                       key=lambda x: (x[0], x[1].edge_id, x[1].recorded_from))
        for nxt, e in steps:
            budget.spend()
            if nxt in seen:
                continue
            path.append((nxt, e))
            seen.add(nxt)
            go(nxt)
            seen.discard(nxt)
            path.pop()

    if start != end:
        go(start)
    return sorted(out, key=lambda p: (len(p), [x for x, _ in p], [e.edge_id for _, e in p]))


def path_out(start: str, p: Path_) -> dict:
    return {"nodes": [start, *(x for x, _ in p)], "edges": [asdict(edge_out(e)) for _, e in p]}


# -- related ----------------------------------------------------------------------------------

def section_of(view: GraphView, doc_id: str, start: int, end: int,
               sections: dict[str, list[Node]]) -> str | None:
    """The deepest visible section of `doc_id` holding [start, end) (ties: node id), else the
    document node when visible, else None. `sections` is `sections_by_doc(view)`."""
    best = None
    for n in sections.get(doc_id, ()):
        a, b = n.attrs["start"], n.attrs["end"]
        if a <= start and end <= b and (best is None or (b - a, n.node_id) < best[0]):
            best = ((b - a, n.node_id), n.node_id)
    if best is not None:
        return best[1]
    doc = node_id("document", doc_id)
    return doc if doc in view.nodes else None


def sections_by_doc(view: GraphView) -> dict[str, list[Node]]:
    out: dict[str, list[Node]] = {}
    for n in view.nodes.values():
        if n.kind == "section" and {"doc_id", "start", "end"} <= set(n.attrs):
            out.setdefault(n.attrs["doc_id"], []).append(n)
    return out


def dense_seeds(view: GraphView, hits: list[tuple[str, int, int, float]], w_dense: float
                ) -> dict[str, float]:
    """Seed weights of the section nodes of search hits (doc id, start, end, score):
    `w_dense` times the score over the best score (1 when the best is not positive)."""
    if not hits:
        return {}
    top = max(s for *_, s in hits)
    secs = sections_by_doc(view)
    out: dict[str, float] = {}
    for doc_id, start, end, score in hits:
        nid = section_of(view, doc_id, start, end, secs)
        if nid is not None:
            out[nid] = out.get(nid, 0.0) + w_dense * (score / top if top > 0 else 1.0)
    return out


_MAX_WORDS: dict[str, int] = {}


def _max_words(g: Graph) -> int:
    """The most words a lexicon key of `g` has (memoised by graph id)."""
    n = _MAX_WORDS.get(g.graph_id)
    if n is None:
        n = max((len(k.split()) for k in g.lexicon), default=0)
        _MAX_WORDS[g.graph_id] = n
    return n


def lexicon_scan(lexicon: Mapping[str, Iterable[str]], text: str, *, max_words: int,
                 accept: Callable[[str, str], bool] | None = None
                 ) -> tuple[list[str], set[str]]:
    """The longest-match lexical scan (`lexical_seeds`, `pages`, the L5 item selection): the
    text's whitespace-separated words are scanned for word n-grams (at most `max_words`) whose
    `lexicon_key` is a key of `lexicon`, longest first, then leftmost; a match takes its words,
    so a shorter label inside it is not matched again (non-overlapping). An n-gram matches only
    through the ids `accept(id, key)` admits (all, without `accept`); n-grams of stop words alone
    are skipped. (the ids matched, in match order, each once; every id looked up)."""
    from adr_eval.retrieval.chunker import tokenize

    words = text.split()
    taken = [False] * len(words)
    found: dict[str, None] = {}
    candidates: set[str] = set()
    for n in range(min(max_words, len(words)), 0, -1):
        for i in range(len(words) - n + 1):
            if any(taken[i:i + n]):
                continue
            gram = " ".join(words[i:i + n])
            key = lexicon_key(gram)
            ids = lexicon.get(key, ()) if key else ()
            if not ids or not tokenize(gram):
                continue
            candidates.update(ids)
            hit = [nid for nid in ids if accept is None or accept(nid, key)]
            if hit:
                taken[i:i + n] = [True] * n
                found.update(dict.fromkeys(hit))
    return list(found), candidates


def lexical_seeds(g: Graph, view: GraphView, text: str) -> tuple[list[str], list[str]]:
    """(the visible nodes whose labels occur in `text`, the lexicon's candidate nodes the scan
    looked up, for the log's hidden ids): `lexicon_scan` of the graph's lexicon, where an
    n-gram matches only through a visible node having a visible label with that key, so a
    hidden document's label takes no words (the scan on the view equals the scan on the graph
    of the view's documents). The nodes in match order, each once."""
    labels: dict[str, set[str]] = {}

    def accept(nid: str, key: str) -> bool:
        node = view.nodes.get(nid)
        if node is None:
            return False
        if nid not in labels:
            labels[nid] = {lexicon_key(x) for x in node.labels}
        return key in labels[nid]

    found, candidates = lexicon_scan(g.lexicon, text, max_words=_max_words(g), accept=accept)
    return found, sorted(candidates)


def text_seeds(g: Graph, view: GraphView, text: str, hits: list[tuple[str, int, int, float]],
               *, w_lex: float, w_dense: float) -> tuple[dict[str, float], list[str]]:
    """(the seed weights of a text, §7: `w_lex` for each node `lexical_seeds` finds, plus
    `dense_seeds` of `hits`, the top `k_seed` chunks of the search as (doc id, start, end,
    score); the lexicon candidates, for the log). One function for `related(text=)` and the
    `p5-ppr` harness system, so the two seed alike."""
    found, candidates = lexical_seeds(g, view, text)
    seeds = dict.fromkeys(found, w_lex)
    for nid, w in dense_seeds(view, hits, w_dense).items():
        seeds[nid] = seeds.get(nid, 0.0) + w
    return seeds, candidates


# -- layers -----------------------------------------------------------------------------------

def check_layers(layers: object) -> dict[str, str]:
    """The layer switches, checked: exactly `LAYER_NAMES`, each one of `LAYER_VALUES`."""
    if not isinstance(layers, dict) or sorted(layers) != sorted(LAYER_NAMES):
        raise ValueError(f"layers must give exactly {', '.join(LAYER_NAMES)}")
    bad = {k: v for k, v in layers.items() if v not in LAYER_VALUES}
    if bad:
        raise ValueError(f"layer values must be one of {', '.join(LAYER_VALUES)}; got {bad}")
    return {k: layers[k] for k in LAYER_NAMES}


def load_layers(path: Path = LAYERS_PATH) -> dict[str, str]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"{path}: not readable JSON: {e}") from e
    try:
        return check_layers(raw)
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from e
