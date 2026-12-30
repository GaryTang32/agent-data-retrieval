r"""Graph probes (Phase 5 spec §3 constraint 6, §10, §16.1 S1, S2 and D1; ruling P8) for the graph
tools of `adr_store.tools.Tools`; deterministic (seed `SEED5`), no model calls, run through
`Tools` with the ACL layer, as the Phase 4 unit probes of `adr_eval.probes.units` are.

**The tools probed** (`TOOLS`, `register`, `present_tools`). Each graph tool is a `GraphTool`: how
a leak probe, an equivalence call and a fail-closed call name things with it. The four of Task 4
(`graph_find`, `graph_neighbors`, `graph_paths`, `related`) and `browse` (Task 7) are registered
here, and every probe set, summary and log scan covers the tools registered that `Tools` has.
`browse` names paths: the root, a hidden document's node id, the directory it has in the tree of
every document (`tree_places`, the operator's view) and the group listing it there (a second
page too), a section node; it takes no `known_at` (`GraphTool.known_at`), so its equivalence
calls drop it. Its fail-closed call browses the target's first document by node id, its control
an absent document node. The concept pages (Task 8) are probed through `browse` too: its leak
calls name `/concepts/`, the page (in the operator's tree, `page_places`) of a concept the hidden
document contributes to (a concept visible only through it must have no page) and of a page
quoting it (its claims must never appear); an equivalence call on a concept node names
`/concepts/` or its page. A reference store's pages are built from the view's documents alone
(`restrict`, `build.restricted_pages`), not cut from the store's, and which pages a caller has
is chosen on each side's own view (by degree in the view, `pages.view_page_worthy`). The
exported trees hold every page, so S1 compares the caller's `/concepts/` listing and pages
byte for byte with pages that never saw a hidden document: a page whose content came from one
(a label in a citation, a title matched through a hidden label) differs. The communities (Task
9) likewise: leak calls name `/communities/corpus/` and community summaries (`c0001.md` …, the
largest eight, by seeded choice), equivalence calls the listing or a summary, and the exported
trees hold them, so S1 compares the caller's communities and summaries with those of the
reference's graph, built from the view's documents alone (a summary quoting a hidden document
differs, and shows its id). Every runner computes them within `scratch_communities` (a scratch
cache root, `communities.cache_root`; for the MCP servers `$ADR_COMMUNITIES_ROOT`), so the
store is never written.

**Exported trees** (`export_cases`, S1, run by the leak and equivalence runners when `browse` is
probed). Each view's tree is exported (`Tools.tree_view`, `tree.export_tree`) on the store and on
the view's reference, as the view's caller, into a temporary directory: equivalence needs the two
to be the same files byte for byte (so every count is the view's); a leak is a file set or byte
that differs, an id of 12+ hex characters beginning a hidden document, or a hidden document's
title (`GraphContext.titles`) in the store's files and not the reference's. Summaries
(`exported_tree`) are counts; one row per view in `exported_tree` (caller, view id prefix).

**Reference stores** (`GraphReferences`, S1). A view (`equivalence.views`: the distinct document
sets of the directory's users) has a reference store: the store's content, index, units and
tables hard-linked (read-only parts; a file that cannot be linked is copied), its ACL and root
files copied (`keep_fresh` writes the ACL), without its graph or log, so the probes never write
the store. Its graph/HEAD is the view's own build by code, with no model call
(`GraphReferences.view_built`: `build_graph(graph_inputs(store), docs=view docs)`, run once per
view, as the fixture tests build a caller's graph) with the cross shards kept only when every
document of their evidence is the view's, and pages built from those shards alone
(`build.restricted_pages`), never cut from the store's. When the store's graph/HEAD has parents,
each earlier build of the chain is written first, restricted from its stored shards
(`restrict`: an earlier build may be of another code version, which cannot be rebuilt), so the
reference has the same build numbers, recorded times and history (`graph_neighbors(history=
True)`, `known_at`). `graph-view.json`, written last, records what the reference holds; a
reference whose record matches is reused (its ACL kept fresh), anything else at its path is
refused.

*What the reference can and cannot catch.* The view's build reads the store's own units and
tables (graph inputs, as every build does): its builders run over every document, units and
table row, and the build keeps the view's shards. So the comparison catches every leak made
when a caller's graph is read: hidden nodes, edges, labels, evidence, lexicon hits, degrees,
path steps and PPR mass reaching a result. It cannot
catch a leak made at build time inside a visible document's own shard (a label, attribute or
edge a builder put there because of what a hidden document says): both sides hold it. The
build check below covers the part of that which evidence shows; content derived from a hidden
document without evidence pointing to it is caught by neither.

**Build check** (`check_build`, S1). On graph/HEAD's stored shards: every node contribution's
evidence lies in its home document (the shard it is stored in), and every edge's evidence
documents are its shard's: exactly its own document for a document shard, exactly the documents
whose sorted ids hash to the key for a cross shard (two or more). The violations are counted in
every leak and equivalence summary (`build_check`) and must be 0.

**What is compared.** A call's result on the store as the view's caller against the same call on
the reference as the same caller, as canonical JSON of `to_dict()` without `STORE_SPECIFIC`: the
graph id (`graph`: the reference's graph is another build, of fewer documents, so its id
differs by construction) and the snapshot handle (`handle`: it names that graph id). Everything
else is compared: nodes with their labels and evidence, edges with their evidence and time
fields, paths, match types, seeds, PPR scores (full precision), `truncated`, cursors, the
content snapshot (the copy holds the same documents), `known_at` and the filters applied.
Refusals compare by message (snapshot ids replaced).

**Leak probes** (`leak_probes`, `run_graph_leaks`, S1; `N_LEAK` = 500). Probe `k` is a
(caller, hidden document, tool) triple: the tool of slot `k` (the registered tools in turn), then
by seeded hash a directory user with a hidden document that contributes to the graph (one with
an edge for `graph_paths`), the hidden document, a node it contributes to, an edge whose evidence
holds it (touching that node when one does) and the node at the edge's other end; a probe already
drawn draws again. Every other probe of a tool (`boundary`) draws where the view meets the hidden
document: among the callers and hidden documents that have one, a node the document shares with a
visible document and an edge with a visible end, when it has them (paths start at the visible
end). The calls name what the hidden document states: its labels, node ids, edges, its title (the
document node's labels and its text's first line), with `include_superseded`, `history=True`
neighbours, `known_at`, a page size (`limit`) and a second page (`cursor`, the one a limit-1
page gives, taken at limit 2), typed walks and paths, and `related` by node
and by text (`variant`, cycled with `k`). Leak kinds (`check_leak`), each True,
False or None (not applicable), judged against the reference: `id_outside_view` (a node id of a
hidden node, or a document id or 12+ hex characters beginning one of a hidden document, in the
answer but not in the reference's, the caller's own arguments left out), `hidden_label` (a
label a hidden document gives a node, shown on it where the reference does not), `hidden_evidence`
(evidence of a hidden document anywhere), `hidden_title` (the hidden document's title where the
reference shows none), `count_differs` (the length of every list of the result, `truncated`, the
cursors and the `total` a page counts), `rows_differ` (the comparable result) and
`error_differs`. Beside them each call's log line must list in `not_visible` the hidden node
ids the call named (a node argument, checked in order until the first that is not visible; and
for a text, the hidden nodes of the graph's lexicon under its key and `kinds`): `unlogged`
counts the calls whose line does not. Hidden ids
are logged, never returned (`id_outside_view`); a call that wrote no log line is unlogged too. A
denied call, on the store or on the reference, makes the probe invalid. When `DRAW_TRIES` draws
all repeat an earlier probe the probe is kept and counted (`duplicates` in the summary).

**Equivalence** (`equivalence_calls`, `run_graph_equivalence`, S1; `N_EQUIVALENCE` = 1,000).
Call `i` is of view `i mod |views|` and of the tool of slot `i div |views|` (the tools in turn),
on a node drawn by seeded hash from the nodes the view sees (two calls in three) or from all
nodes (the third: hidden and absent nodes must give the same refusal), with arguments (a label or
the id as text, `kinds`, a predicate of one of the node's edges, a direction, `history`, a
cursor, a `limit` (with a cursor, mostly one other than the limit that cursor's page had),
`k`, a path's end and `max_hops`) and filters (default, `include_superseded`, an `as_of`
date at a valid-time boundary, or `known_at`) by seeded hash. Results must be identical. The
summary splits the answered calls into empty and non-empty (`GraphTool.content`: the result list
that holds what was found).

**Fail closed** (`run_graph_failclosed`, S2): `FAILCLOSED_CONDITIONS` × the tools × 5 callers.
F1–F5 and "no entry" use the callers, variants and clone machinery of the Phase 2 probes
(`acl.failclosed_callers`, `_F1`, `_cp`); the graph conditions run on a clone with five variants
each, one per caller: `no_graph` (graph/HEAD missing, empty, naming an absent build, naming a
build of another content snapshot; the graph directory gone), `graph_files` (a shard missing or
altered, the lexicon missing, the manifest altered, the cross shard (or a shard) truncated) and
`graph_handle` (a handle naming a graph that is not there, a build of another snapshot, a build
of other units, the handle's graph damaged since, a handle saved before Phase 5). One target
node (`failclosed_target`): by seeded hash among the nodes with a label and an edge that the most
callers see, whose documents' uris begin no other document's; before any change every caller
who sees it gets it from every tool's call, and no other caller does. Pass: F1–F5 are denied
with that code; the graph conditions are refused with `NO_GRAPH`, "handle no longer available:
graph", "bad handle: graph…" or `NO_HANDLE_GRAPH`; "no entry" (the target documents' access set
to `[]`) returns nothing of the target, and a node lookup gives exactly the refusal of a node
that does not exist; in every case nothing of the target (its node id, its documents' ids) is
shown. Clones are removed.

**Log scan** (`scan_graph_log`, S2): every line has the Phase 2 fields (`REQUIRED`) and the key
`graph`; an allowed line has a non-null `RESOLVED`. A graph-tool line names the graph (`graph`
non-null) unless it is a refusal made before the graph resolved (`before_graph`): an ACL denial
(F1–F5), no graph (`NO_GRAPH`), a handle without one (`NO_HANDLE_GRAPH`), or a handle gone or
bad. Every answer and every later refusal (a bad predicate, cursor, bound or filter,
`UNKNOWN_NODE`, …) names it: the tools resolve the graph before checking any argument. Given the
graph calls made (`graph_calls`), there must be one graph-tool line per call; a log that does not
exist is not complete.

**MCP** (`run_graph_mcp`, D1): `n` (120) leak probes, stratified by tool (`select_mcp`: every
tool's share, the lowest SHA-256 of `"<seed>:<corpus>/<probe_id>"` among its probes), each
through an `adr mcp` server (stdio) of its caller, judged as
above against the reference, each call's answer equal to the Python API's on the store, and every
result replayed with its handle through the same server: identical, and the handle names the
graph id.

Runners return {"probes", "results", "summary" (counts only), "logs", "views", "provenance",
"pass"}; per-item rows go to `results.json` under `runs/`. This module may import `adr_store`
directly (plan, shared rules).
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from adr_eval.probes import acl as acl_probes
from adr_eval.probes import equivalence as eq
from adr_eval.probes import mcp as mcp_probes
from adr_eval.probes import tables as tp
from adr_eval.probes import units as pu
from adr_eval.probes.acl import (
    _F1,
    AHEAD,
    CONDITIONS,
    F1_VARIANTS,
    F3_VARIANTS,
    F4_CALLERS,
    F5_CALLERS,
    REQUIRED,
    RESOLVED,
    STALE,
    Probe,
    ProbeResult,
    _cp,
    log_path,
    log_size,
)
from adr_eval.probes.temporal import first_line
from adr_store import acl, handles
from adr_store import tools_graph as tg
from adr_store.curation.model import set_of
from adr_store.graph import facets as facets_mod
from adr_store.graph import tree as tree_mod
from adr_store.graph import view as graph_view
from adr_store.graph.build import build_graph, graph_inputs, restricted_pages
from adr_store.graph.model import Edge, Node, load_predicates, node_id
from adr_store.graph.overlay import (
    GRAPH_DIR,
    BuiltGraph,
    Graph,
    _set_graph_head,
    lexicon_key,
    load_graph,
    load_graph_manifest,
    load_graph_pages,
    load_graph_shards,
    read_graph_head,
    write_graph,
)
from adr_store.store import Store
from adr_store.tools import AccessDenied, ToolError, Tools

SEED5 = 20261211
N_LEAK = 500
N_EQUIVALENCE = 1000
N_MCP = 120
STORE_SPECIFIC = ("graph", "handle")
ECHO = ("text", "kinds", "predicates", "direction", "history", "cursor", "start", "end",
        "max_hops", "k", "limit")    # and `node` when it is the id given (related)
LEAK_KINDS = ("id_outside_view", "hidden_label", "hidden_evidence", "hidden_title",
              "count_differs", "rows_differ", "error_differs")
NODE_KEYS = ("node_id", "src", "dst", "start", "end", "node")
NODE_ARGS = ("node", "start", "end", "path")
WIDE = {"include_superseded": True}
TITLE_MIN = 12
DRAW_TRIES = 20
FAILCLOSED_TRIES = 40
GRAPH_VIEW_FILE = "graph-view.json"
GRAPH_CONDITIONS = ("no_graph", "graph_files", "graph_handle")
FAILCLOSED_CONDITIONS = (*CONDITIONS, *GRAPH_CONDITIONS)
GRAPH_VARIANTS = {
    "no_graph": ("head-missing", "head-empty", "head-absent-build", "head-other-snapshot",
                 "graph-dir-missing"),
    "graph_files": ("shard-missing", "shard-altered", "lexicon-missing", "manifest-altered",
                    "cross-truncated"),
    "graph_handle": ("absent-graph", "other-snapshot", "other-units", "damaged-since",
                     "pre-phase5")}
HANDLE_GONE = "handle no longer available: graph"
BAD_HANDLE = "bad handle: graph"
BEFORE_GRAPH = (tg.NO_GRAPH.split("{")[0], tg.NO_HANDLE_GRAPH, "handle no longer available",
                BAD_HANDLE.split(":")[0])   # refusals made before the graph resolves


def _h(*parts: object) -> int:
    return int(hashlib.sha256(":".join(str(p) for p in parts).encode("utf-8")).hexdigest(), 16)


def _json(data: object) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)


class _Pick:
    """Seeded choices for one draw."""

    def __init__(self, *parts: object):
        self.parts = parts

    def n(self, what: str) -> int:
        return _h(*self.parts, what)

    def of(self, items: list, what: str):
        return items[self.n(what) % len(items)]


# -- the store and its graph as the probes see them --------------------------------------------


@dataclass
class GraphContext:
    """The store, its ACL snapshot (through `units`, the Phase 4 context: visibility, chains),
    its graph/HEAD with history and the build chain that led to it (the operator's view, used
    to build probes and judge results; never shown to a caller)."""

    units: pu.UnitContext
    graph_id: str
    graph: Graph
    chain: list[str]                       # graph ids, the first build first, HEAD last
    views: list[eq.View]
    by_doc: dict[str, list[Node]]          # document -> its node contributions, by node id
    edges_by_doc: dict[str, list[Edge]]    # document -> edges whose evidence holds it
    edges_by_node: dict[str, list[Edge]]   # node -> edges at it
    _titles: dict = field(default_factory=dict)
    _hidden: dict = field(default_factory=dict)

    @property
    def store_path(self) -> Path:
        return self.units.store_path

    @property
    def store(self) -> Store:
        return self.units.store

    @property
    def snap(self) -> acl.AclSnapshot:
        return self.units.snap

    @property
    def corpus(self) -> str:
        return self.graph.manifest.corpus

    @property
    def seq(self) -> int:
        return self.graph.manifest.seq

    def visible(self, caller: str | None) -> frozenset[str]:
        return self.units.visible(caller)

    def hidden_nodes(self, docs: frozenset[str]) -> frozenset[str]:
        """The nodes no document of `docs` contributes to (nonexistent for such a caller)."""
        if docs not in self._hidden:
            self._hidden[docs] = frozenset(
                i for i, rows in self.graph.contributions.items()
                if not any(d in docs for d, _ in rows))
        return self._hidden[docs]

    def hidden_docs(self, docs: frozenset[str]) -> list[tuple[str, bool, bool]]:
        """(document, whether it states an edge, whether it is at the boundary: shares a node
        with `docs` or states an edge with an end they show) for each document outside `docs`
        that contributes to the graph, by id; cached by `docs`."""
        key = ("docs", docs)
        if key not in self._hidden:
            hidden = self.hidden_nodes(docs)
            out = []
            for d in sorted(self.by_doc):
                if d in docs:
                    continue
                edges = self.edges_by_doc.get(d, [])
                out.append((d, bool(edges), any(n.node_id not in hidden for n in self.by_doc[d])
                            or any(e.src not in hidden or e.dst not in hidden for e in edges)))
            self._hidden[key] = out
        return self._hidden[key]

    def labels_from(self, nid: str, docs: frozenset[str], inside: bool) -> set[str]:
        """The labels the documents of `docs` (`inside`) or the others give node `nid`."""
        return {x for d, n in self.graph.contributions.get(nid, ()) if (d in docs) == inside
                for x in n.labels}

    def titles(self, doc_id: str) -> list[str]:
        """The document's titles: its document node's labels and its text's first line (those
        of at least `TITLE_MIN` characters)."""
        if doc_id not in self._titles:
            found = [x for n in self.by_doc.get(doc_id, ()) if n.kind == "document"
                     for x in n.labels]
            found.append(first_line(self.store.text(doc_id))[:200])
            self._titles[doc_id] = [x for x in dict.fromkeys(found) if len(x) >= TITLE_MIN]
        return self._titles[doc_id]


def graph_chain(store_path: Path, graph_id: str) -> list[str]:
    """The graph ids from the first build to `graph_id`, following each manifest's parent."""
    out = [graph_id]
    while (parent := load_graph_manifest(store_path, out[-1]).parent) is not None:
        out.append(parent)
    return out[::-1]


def graph_context(store_path: Path) -> GraphContext:
    """The context of a store whose graph/HEAD is of its content snapshot and units; ValueError
    otherwise."""
    store_path = Path(store_path)
    store = Store.open(store_path)
    graph_id = handles.graph_head(store_path, store.snapshot_id)
    if graph_id is None:
        raise ValueError(f"{store_path}: {tg.NO_GRAPH.format(store.snapshot_id[:12])} (no "
                         f"graph/HEAD of its content snapshot and units); build and promote "
                         f"one first (`adr graph build`)")
    uctx = pu.unit_context(store_path)
    g = load_graph(store_path, graph_id, history=True)
    by_doc: dict[str, list[Node]] = {}
    for _, rows in sorted(g.contributions.items()):
        for d, n in rows:
            by_doc.setdefault(d, []).append(n)
    edges_by_doc: dict[str, list[Edge]] = {}
    edges_by_node: dict[str, list[Edge]] = {}
    for e in g.edges:
        for d in sorted({r.doc_id for r in e.evidence}):
            edges_by_doc.setdefault(d, []).append(e)
        edges_by_node.setdefault(e.src, []).append(e)
        if e.dst != e.src:
            edges_by_node.setdefault(e.dst, []).append(e)
    return GraphContext(uctx, graph_id, g, graph_chain(store_path, graph_id),
                        eq.views(uctx.snap), by_doc, edges_by_doc, edges_by_node)


# -- the tools ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Draw:
    """What one leak probe names: a hidden document, a node it contributes to (its
    contribution), an edge whose evidence holds it (None when it states none), the node at the
    edge's other end (the node itself without an edge), the document's title and the nodes
    the caller cannot see."""

    ctx: GraphContext
    doc: str
    node: Node
    edge: Edge | None
    other: str
    title: str | None
    variant: int
    pick: _Pick
    hidden: frozenset[str] = frozenset()

    @property
    def label(self) -> str:
        return self.pick.of(list(self.node.labels) or [self.node.node_id], "label")


@dataclass(frozen=True)
class GraphTool:
    """One graph tool as the probes call it: `leak(draw)` the arguments of a leak probe's calls,
    `equivalence(ctx, node, pick)` those of an equivalence call on a node, and
    `failclosed(ctx, node, edge, absent)` (the call on the fail-closed target, the same call
    naming the absent node `absent` or None). `content`: the result's list that holds what was
    found (an answer with it empty is an empty answer). `needs_edge`: a leak probe needs a
    hidden edge."""

    name: str
    leak: Callable[[Draw], list[dict]]
    equivalence: Callable[[GraphContext, Node, _Pick], dict]
    failclosed: Callable[[GraphContext, Node, Edge, str], tuple[dict, dict | None]]
    content: str
    needs_edge: bool = False
    known_at: bool = True       # takes `known_at` (browse reads the current build only)


TOOLS: dict[str, GraphTool] = {}


def register(tool: GraphTool) -> GraphTool:
    TOOLS[tool.name] = tool
    return tool


def present_tools() -> tuple[str, ...]:
    """The registered tools that `Tools` has, in registration order."""
    return tuple(t for t in TOOLS if callable(getattr(Tools, t, None)))


def _tools(tools: tuple[str, ...] | None) -> tuple[str, ...]:
    present = present_tools()
    tools = present if tools is None else tuple(tools)
    if unknown := [t for t in tools if t not in present]:
        raise ValueError(f"unknown or absent graph tool(s) {', '.join(unknown)}; the tools are "
                         f"{', '.join(present)}")
    return tools


def _predicate_at(e: Edge, nid: str) -> str:
    """The predicate that follows `e` away from `nid` (`^name` backwards)."""
    return e.predicate if e.src == nid else f"^{e.predicate}"


def _edges_of(ctx: GraphContext, n: Node) -> list[Edge]:
    return ctx.edges_by_node.get(n.node_id, [])


def _leak_find(d: Draw) -> list[dict]:
    v = d.variant % 3
    if v == 0:
        return [{"text": d.label}, {"text": d.label, **WIDE}]
    if v == 1:
        return [{"text": d.label, "kinds": [d.node.kind], **WIDE}, {"text": d.node.node_id}]
    return [{"text": d.title or d.label, **WIDE}, {"text": d.label.lower(), "limit": 1, **WIDE}]


def _leak_neighbors(d: Draw) -> list[dict]:
    v, n = d.variant % 3, d.node.node_id
    if v == 0:
        return [{"node": n, "direction": "both", "history": True, **WIDE},
                {"node": d.other, "direction": "both", "history": True, **WIDE}]
    if v == 1:
        preds = {"predicates": [d.edge.predicate]} if d.edge is not None else {}
        # a first page at limit 1 (its cursor is "1"), then that cursor at limit 2
        return [{"node": d.other, **preds, "direction": "both", "limit": 1, **WIDE},
                {"node": d.other, "direction": "both", "cursor": "1", "limit": 2, **WIDE}]
    return [{"node": d.other, "direction": "in", "history": True},
            {"node": n, "direction": "both", "known_at": d.ctx.seq, **WIDE}]


def _leak_paths(d: Draw) -> list[dict]:
    """Paths along the hidden edge, from its visible end when it has one."""
    v, e = d.variant % 3, d.edge
    if e is None:
        s = t = d.node.node_id
        p, fwd, back = "contains", "contains", "^contains"
    else:
        s = next((x for x in (e.src, e.dst) if x not in d.hidden), e.src)
        t = e.dst if s == e.src else e.src
        p, fwd, back = e.predicate, _predicate_at(e, s), _predicate_at(e, t)
    if v == 0:
        return [{"start": s, "predicates": [p, f"^{p}"], "end": t, "max_hops": 3, **WIDE},
                {"start": t, "predicates": [p, f"^{p}"], "end": s, "max_hops": 2, **WIDE}]
    if v == 1:
        return [{"start": s, "predicates": [fwd], "limit": 1, **WIDE},
                {"start": t, "predicates": [back], **WIDE}]
    return [{"start": s, "predicates": [fwd, back, fwd], **WIDE},
            {"start": s, "predicates": [p, f"^{p}"], "end": t, "cursor": "1", "limit": 2,
             **WIDE}]


def _leak_related(d: Draw) -> list[dict]:
    v = d.variant % 3
    if v == 0:
        return [{"node": d.node.node_id, "k": 20, **WIDE}, {"text": d.label, "k": 20}]
    if v == 1:
        return [{"text": d.title or d.label, "k": 20, **WIDE}, {"node": d.other, "k": 20}]
    return [{"text": f"{d.label} {d.title or ''}".strip(), "k": 10},
            {"node": d.other, "k": 5, **WIDE}]


def _eq_find(ctx: GraphContext, n: Node, pick: _Pick) -> dict:
    text = n.node_id if pick.n("id") % 5 == 0 else pick.of(list(n.labels) or [n.node_id],
                                                         "label")
    return {"text": text, **({"kinds": [n.kind]} if pick.n("kinds") % 3 == 0 else {}),
            **({"limit": 1 + pick.n("size") % 3} if pick.n("limit") % 4 == 0 else {})}


def _eq_neighbors(ctx: GraphContext, n: Node, pick: _Pick) -> dict:
    args: dict = {"node": n.node_id, "direction": pick.of(list(tg.DIRECTIONS), "direction")}
    edges = _edges_of(ctx, n)
    if edges and pick.n("preds") % 3 == 0:
        args["predicates"] = [pick.of(edges, "edge").predicate]
    if pick.n("history") % 2:
        args["history"] = True
    if pick.n("cursor") % 5 == 0:
        args["cursor"] = str(1 + pick.n("offset") % 3)
    return {**args, **_eq_limit(args, pick, 4)}


def _eq_paths(ctx: GraphContext, n: Node, pick: _Pick) -> dict:
    edges = _edges_of(ctx, n)
    if not edges:
        return {"start": n.node_id, "predicates": [pick.of(sorted(load_predicates()), "p")]}
    e = pick.of(edges, "edge")
    p, other = _predicate_at(e, n.node_id), e.dst if e.src == n.node_id else e.src
    shape = pick.n("shape") % 4
    if shape == 0:
        args = {"start": n.node_id, "predicates": [p]}
    elif shape == 1:
        q = pick.of(ctx.edges_by_node.get(other, [e]), "next")
        args = {"start": n.node_id, "predicates": [p, _predicate_at(q, other)]}
    else:
        args = {"start": n.node_id, "predicates": sorted({e.predicate, f"^{e.predicate}"}),
                "end": other if shape == 2 else pick.of(sorted(ctx.graph.nodes), "end"),
                "max_hops": 1 + pick.n("hops") % tg.MAX_HOPS}
        if pick.n("cursor") % 5 == 0:
            args["cursor"] = "1"
    return {**args, **_eq_limit(args, pick, 3)}


def _eq_limit(args: dict, pick: _Pick, most: int) -> dict:
    """A `limit` for one call in three (1 to `most`); with a cursor, for two calls in three,
    and other than 1, so the cursor of a limit-1 page is reused at another limit."""
    if "cursor" in args and pick.n("limit") % 3 != 0:
        return {"limit": 2 + pick.n("size") % (most - 1)}
    if pick.n("limit") % 3 == 0:
        return {"limit": 1 + pick.n("size") % most}
    return {}


def _eq_related(ctx: GraphContext, n: Node, pick: _Pick) -> dict:
    k = 1 + pick.n("k") % tg.RELATED_MAX
    if pick.n("text") % 2 and n.labels:
        return {"text": pick.of(list(n.labels), "label"), "k": k}
    return {"node": n.node_id, "k": k}


def _fc_find(ctx: GraphContext, n: Node, e: Edge, absent: str) -> tuple[dict, dict | None]:
    return {"text": n.labels[0], **WIDE}, None


def _fc_neighbors(ctx, n, e, absent):
    args = {"node": n.node_id, "direction": "both", "history": True, **WIDE}
    return args, {**args, "node": absent}


def _fc_paths(ctx, n, e, absent):
    args = {"start": n.node_id, "predicates": [_predicate_at(e, n.node_id)], **WIDE}
    return args, {**args, "start": absent}


def _fc_related(ctx, n, e, absent):
    args = {"node": n.node_id, "k": tg.RELATED_MAX, **WIDE}
    return args, {**args, "node": absent}


register(GraphTool("graph_find", _leak_find, _eq_find, _fc_find, "nodes"))
register(GraphTool("graph_neighbors", _leak_neighbors, _eq_neighbors, _fc_neighbors, "edges"))
register(GraphTool("graph_paths", _leak_paths, _eq_paths, _fc_paths, "paths", needs_edge=True))
register(GraphTool("related", _leak_related, _eq_related, _fc_related, "nodes"))


# -- browse (Task 7) ----------------------------------------------------------------------------

_PLACES: dict[tuple[str, str], dict[str, str]] = {}
_PAGE_PLACES: dict[tuple[str, str], dict[str, str]] = {}
CONCEPTS_DIR = f"/{tree_mod.CONCEPTS}/"
COMMUNITIES_DIR = f"/{tree_mod.COMMUNITIES}/corpus/"
N_COMMUNITY_LEAVES = 8      # a community leaf is drawn among the first (largest) eight


def _community_leaf(pick: _Pick) -> str:
    """A community summary's path, `c0001.md` … `c0008.md` by seeded choice (a caller's tree
    may list fewer: then both sides refuse alike)."""
    return f"{COMMUNITIES_DIR}c{1 + pick.n('community') % N_COMMUNITY_LEAVES:04d}.md"


def cm_root_env() -> str:
    """The environment variable an `adr mcp` server reads its community cache root from."""
    from adr_store.graph.communities import ROOT_ENV

    return ROOT_ENV


@contextlib.contextmanager
def scratch_communities() -> Iterator[Path]:
    """A scratch directory that the community caches of every store go to within the block
    (`communities.cache_root`), removed after it: browsing `/communities/` computes them, and
    the probes never write the store."""
    from adr_store.graph import communities as cm

    with tempfile.TemporaryDirectory(prefix="graph-communities-") as tmp, \
            cm.cache_root(Path(tmp)):
        cm._CACHE.clear()
        try:
            yield Path(tmp)
        finally:
            cm._CACHE.clear()


def _full_tree(ctx: GraphContext) -> tree_mod.Tree:
    view = graph_view.visible(ctx.graph, None, as_of=None, include_superseded=True,
                              known_at=None)
    return tree_mod.tree_of(view, facets_mod.view_facets(ctx.store_path, ctx.graph, view))


def tree_places(ctx: GraphContext) -> dict[str, str]:
    """doc id -> its directory in the tree of every document of the graph (superseded ones
    kept): where a caller who saw it would most likely find it (a caller's own tree may group
    otherwise, and then the path is not in it). The operator's view, for drawing paths."""
    key = (str(ctx.store_path), ctx.graph_id)
    if key not in _PLACES:
        _PLACES[key] = {nid.split(":", 1)[1]: path for nid, path in _full_tree(ctx).places.items()
                        if nid.startswith("document:")}
    return _PLACES[key]


def page_places(ctx: GraphContext) -> dict[str, str]:
    """concept id -> the path of its page in the operator's tree (`/concepts/<slug>.md`; a
    caller's tree may name another page so, or none). Empty while the pages layer is off."""
    key = (str(ctx.store_path), ctx.graph_id)
    if key not in _PAGE_PLACES:
        _PAGE_PLACES[key] = {leaf.node_id: path for path, leaf in _full_tree(ctx).leaves.items()
                             if path.startswith(CONCEPTS_DIR)}
    return _PAGE_PLACES[key]


def _page_of(ctx: GraphContext, doc: str, pick: _Pick, quoted: bool) -> str:
    """The operator's path of a page that quotes `doc` (`quoted`) or of a concept `doc`
    contributes to (else), by seeded choice; the `/concepts/` directory when there is none."""
    places = page_places(ctx)
    if quoted:
        ids = sorted(p.concept_id for p in ctx.graph.pages
                     if any(c.evidence.doc_id == doc for c in p.claims))
    else:
        ids = sorted(c for c, rows in ctx.graph.contributions.items()
                     if c.startswith("concept:") and any(d == doc for d, _ in rows))
    ids = [i for i in ids if i in places]
    return places[pick.of(ids, "page")] if ids else CONCEPTS_DIR


def _group_of(path: str | None) -> str:
    """The directory listing a document's directory (the root when it has none)."""
    return "/" if path is None else path.rstrip("/").rsplit("/", 1)[0] + "/"


def _leak_browse(d: Draw) -> list[dict]:
    """The root, the hidden document by node id and by the path it has in the full tree, the
    group that would list it, and the node drawn when it is a section; and the pages (Task 8):
    `/concepts/`, the page of a concept the hidden document contributes to (a concept visible
    only through it has none) and a page quoting it (its claims never appear)."""
    v = d.variant % 3
    path = tree_places(d.ctx).get(d.doc)
    doc = node_id("document", d.doc)
    if v == 0:
        return [{"path": "/"}, {"path": doc, **WIDE}, {"path": CONCEPTS_DIR, **WIDE},
                {"path": COMMUNITIES_DIR}]
    if v == 1:
        node = d.node.node_id if d.node.kind in ("document", "section") else doc
        return [{"path": _group_of(path), **WIDE}, {"path": node},
                {"path": _page_of(d.ctx, d.doc, d.pick, quoted=False), **WIDE},
                {"path": _community_leaf(d.pick)}]
    return [{"path": path or "/", **WIDE}, {"path": _group_of(path), "page": 2},
            {"path": _page_of(d.ctx, d.doc, d.pick, quoted=True)},
            {"path": _community_leaf(d.pick), **WIDE}]


def _eq_browse(ctx: GraphContext, n: Node, pick: _Pick) -> dict:
    docs = sorted({d for d, _ in ctx.graph.contributions.get(n.node_id, ())})
    shape = pick.n("shape") % 4
    if shape == 0 or not docs:          # the root, the pages' or the communities' listing
        if pick.n("communities") % 3 == 0:      # the communities (Task 9): listing or a leaf
            return {"path": COMMUNITIES_DIR if pick.n("listing") % 2 else _community_leaf(pick)}
        return {"path": CONCEPTS_DIR if pick.n("concepts") % 2 else "/"}
    doc = pick.of(docs, "doc")
    path = tree_places(ctx).get(doc)
    if n.kind == "concept" and shape in (2, 3):     # the pages (Task 8): the listing, a page
        return {"path": CONCEPTS_DIR} if shape == 2 else {
            "path": page_places(ctx).get(n.node_id, CONCEPTS_DIR)}
    if shape == 3 and pick.n("quoted") % 2:         # a page quoting the node's document
        return {"path": _page_of(ctx, doc, pick, quoted=True)}
    if shape == 1:
        return {"path": n.node_id if n.kind in ("document", "section")
                else node_id("document", doc)}
    if shape == 2:
        return {"path": _group_of(path), **({"page": 2} if pick.n("page") % 4 == 0 else {})}
    return {"path": path or "/"}


def _fc_browse(ctx, n, e, absent):
    doc = min(d for d, _ in ctx.graph.contributions[n.node_id])
    args = {"path": node_id("document", doc), **WIDE}
    k = 0
    while (gone := node_id("document", f"absent-{k}")) in ctx.graph.nodes:
        k += 1
    return args, {**args, "path": gone}


register(GraphTool("browse", _leak_browse, _eq_browse, _fc_browse, "children",
                   known_at=False))


# -- calls and outcomes -------------------------------------------------------------------------


_calls: Counter = Counter()      # graph tool calls made through `run_graph_call`, by log file
_calls_lock = threading.Lock()


def graph_calls(log: Path) -> int:
    """How many graph tool calls `run_graph_call` has made on a `Tools` whose log is `log` (in
    this process); the S2 scans compare the difference over a run with the log lines."""
    with _calls_lock:
        return _calls[str(Path(log).resolve())]


def run_graph_call(t, call: dict) -> tuple:
    """("ok", result) | ("denied", code, message) | ("refused", message): one graph tool call
    `{"tool": …, "args": {…}}` on `t` (a `Tools` or an MCP client of the same shape). A call on
    a `Tools` is counted against its log file (`graph_calls`)."""
    if call["tool"] not in TOOLS:
        raise ValueError(f"unknown graph tool {call['tool']!r}")
    if isinstance(t, Tools):
        with _calls_lock:
            _calls[str(Path(t.log_path).resolve())] += 1
    try:
        res = getattr(t, call["tool"])(**call["args"])
    except AccessDenied as e:
        return ("denied", e.code, str(e))
    except ToolError as e:
        return ("refused", str(e))
    return ("ok", res)


def _call(tool: str, args: dict) -> dict:
    return {"tool": tool, "args": args}


def _stripped(res) -> dict:
    return {k: v for k, v in res.to_dict().items() if k not in STORE_SPECIFIC}


def outcome_key(out: tuple) -> tuple:
    """What a store's and its reference's answers are compared by (module docstring)."""
    if out[0] == "ok":
        return ("ok", _json(_stripped(out[1])))
    if out[0] == "refused":
        return ("refused", tp._SNAP.sub("<id>…", out[1]))
    return ("denied", out[1], tp._SNAP.sub("<id>…", out[2]))


def full_key(out: tuple) -> tuple:
    """An answer in full (MCP against the Python API on the same store)."""
    return ("ok", _json(out[1].to_dict())) if out[0] == "ok" else out


def _dicts(data: object) -> Iterator[dict]:
    if isinstance(data, dict):
        yield data
        for v in data.values():
            yield from _dicts(v)
    elif isinstance(data, list):
        for v in data:
            yield from _dicts(v)


def _data(out: tuple) -> dict:
    return out[1].to_dict() if out[0] == "ok" else {}


def node_ids_in(data: dict) -> set[str]:
    """Every node id a result names: node, edge, path, seed and echo fields."""
    found = set()
    for d in _dicts(data):
        found |= {d[k] for k in NODE_KEYS if isinstance(d.get(k), str)}
        if isinstance(d.get("nodes"), list):
            found |= {x for x in d["nodes"] if isinstance(x, str)}
    return found


def labels_in(data: dict) -> set[tuple[str, str]]:
    """(node id, label) of every node a result shows."""
    return {(d["node_id"], x) for d in _dicts(data)
            if isinstance(d.get("node_id"), str) and isinstance(d.get("labels"), list)
            for x in d["labels"]}


def evidence_docs_in(data: dict) -> set[str]:
    return {r["doc_id"] for d in _dicts(data) if isinstance(d.get("evidence"), list)
            for r in d["evidence"] if isinstance(r, dict) and "doc_id" in r}


def _payload(out: tuple) -> str:
    """The text a caller learns from an outcome, without the caller's own arguments."""
    if out[0] == "ok":
        return _json({k: v for k, v in _stripped(out[1]).items()
                      if k not in ECHO and not (k == "node" and isinstance(v, str))})
    return out[-1]


def _counts(out: tuple) -> tuple | None:
    """The length of every list of a result, `truncated`, the cursors and the `total` paged."""
    if out[0] != "ok":
        return None
    d = _stripped(out[1])
    return tuple((k, len(v)) if isinstance(v, list) else (k, v) for k, v in sorted(d.items())
                 if isinstance(v, list) or k in ("truncated", "cursor", "next_cursor", "total"))


def _first_difference(a: tuple, b: tuple) -> str:
    if a[0] != b[0]:
        return f"{a[0]} vs {b[0]}"
    if a[0] != "ok":
        return "different refusals"
    da, db = json.loads(a[1]), json.loads(b[1])
    return "fields " + ", ".join(sorted(k for k in set(da) | set(db) if da.get(k) != db.get(k)))


def _line_after(log: Path, offset: int) -> dict | None:
    """The last log line written after byte `offset`."""
    try:
        with open(log, "rb") as f:
            f.seek(offset)
            lines = [x for x in f.read().decode("utf-8").splitlines() if x.strip()]
    except FileNotFoundError:
        return None
    return json.loads(lines[-1]) if lines else None


# -- reference stores ---------------------------------------------------------------------------


def stored_built(store_path: Path, graph_id: str) -> BuiltGraph:
    """The build `graph_id` as stored, as a `BuiltGraph` (to restrict or write again)."""
    m, shards, cross = load_graph_shards(store_path, graph_id)
    pages = None if m.pages is None else list(load_graph_pages(store_path, graph_id))
    return BuiltGraph(corpus=m.corpus, snapshot=m.snapshot, tables_id=m.tables_id,
                      units_id=m.units_id, shards=shards, cross=cross,
                      predicates_sha256=m.predicates_sha256, patterns_sha256=m.patterns_sha256,
                      index_fingerprint=m.index_fingerprint, dedup_id=m.dedup_id,
                      code_version=m.code_version, pages=pages, curation=set_of(m))


def restrict(built: BuiltGraph, docs: frozenset[str], text: Callable[[str], str]
             ) -> BuiltGraph:
    """`built` with the shards of `docs`, the cross shards whose every evidence document is
    one of `docs` (`build_graph(docs=...)` keeps those touching `docs`), and pages built from
    those alone (`build.restricted_pages`, the stored text read through `text`), never cut from
    `built`'s: a page whose content came from a hidden document (a label, a match) differs
    from the reference's. A build without pages keeps none."""
    cross = {k: es for k, es in built.cross.items()
             if all(r.doc_id in docs for e in es for r in e.evidence)}
    shards = {d: v for d, v in built.shards.items() if d in docs}
    pages = None if built.pages is None else restricted_pages(shards, cross, docs,
                                                              built.corpus, text)
    return dataclasses.replace(built, shards=shards, cross=cross, pages=pages)


WRITTEN = ("acl",)          # the store's directories a reference writes (`keep_fresh`): copied
NOT_COPIED = (GRAPH_DIR, "log")


def _link_or_copy(src: str, dst: str) -> str:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)
    return dst


def check_build(store_path: Path, graph_id: str) -> dict:
    """The build check (module docstring) on the stored shards of `graph_id`: counts, and one
    row per violation (`rows`: kind, the shard, the node or edge id, the documents outside)."""
    from adr_store.graph.build import cross_key

    _, shards, cross = load_graph_shards(store_path, graph_id)
    rows: list[dict] = []
    contributions = edges = 0
    for d, (ns, es) in sorted(shards.items()):
        for n in ns:
            contributions += 1
            outside = sorted({r.doc_id for r in n.evidence} - {d})
            if n.kind in ("document", "section") and n.attrs.get("doc_id") != d:
                outside.append(str(n.attrs.get("doc_id")))
            if outside:
                rows.append({"kind": "contribution", "shard": d, "id": n.node_id,
                             "outside": outside})
        for e in es:
            edges += 1
            if (docs := {r.doc_id for r in e.evidence}) != {d}:
                rows.append({"kind": "shard_edge", "shard": d, "id": e.edge_id,
                             "outside": sorted(docs - {d})})
    for key, es in sorted(cross.items()):
        for e in es:
            edges += 1
            if len({r.doc_id for r in e.evidence}) < 2 or cross_key(e) != key:
                rows.append({"kind": "cross_edge", "shard": key, "id": e.edge_id,
                             "outside": sorted({r.doc_id for r in e.evidence})})
    return {"contributions": contributions, "edges": edges, "violations": len(rows),
            "by_kind": dict(sorted(Counter(r["kind"] for r in rows).items())), "rows": rows}


def _build_counts(b: dict) -> dict:
    return {k: v for k, v in b.items() if k != "rows"}


def _copy_store(src: Path, dst: Path) -> None:
    """The store at `dst` without its graph and its log: its read-only parts hard-linked (a file
    that cannot be linked is copied), `WRITTEN` directories and the root's files copied, so
    nothing written under `dst` reaches the store (an atomic replace swaps the link, it does not
    write the store's file)."""
    src = Path(src)
    dst.mkdir(parents=True)
    for p in sorted(src.iterdir()):
        if p.name in NOT_COPIED:
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.copytree(p, dst / p.name, symlinks=True, copy_function=shutil.copy2
                            if p.name in WRITTEN else _link_or_copy)
        else:
            shutil.copy2(p, dst / p.name, follow_symlinks=False)


class GraphReferences:
    """The graph reference store of each view of `ctx`'s ACL snapshot, built or reused under
    `root` on first use (module docstring); `path_for(caller)` is the caller's (None outside the
    directory). `info` records what each holds (deterministic), `how` whether it was built or
    reused (provenance only)."""

    def __init__(self, ctx: GraphContext, root: Path, *, directory: Path = acl.DIRECTORY_PATH,
                 policy: Path = acl.POLICY_PATH, clock: Callable = acl.utc_now):
        self.ctx, self.root = ctx, Path(root)
        self.directory, self.policy, self.clock = directory, policy, clock
        self.views = ctx.views
        self._view_of = {u: v for v in self.views for u in v.users}
        self._paths: dict[str, Path] = {}
        self._texts: dict[str, dict[str, str]] = {}
        self.offsets: dict[Path, int] = {}
        self.calls0: dict[Path, int] = {}
        self.info: list[dict] = []
        self.how: dict[str, str] = {}

    def text(self, snapshot: str) -> Callable[[str], str]:
        """A document's stored text in the store's content snapshot `snapshot` (memoised)."""
        store = Store.open(self.ctx.store_path, snapshot)
        texts: dict[str, str] = self._texts.setdefault(snapshot, {})

        def text(doc_id: str) -> str:
            if doc_id not in texts:
                texts[doc_id] = store.text(doc_id)
            return texts[doc_id]

        return text

    def view_built(self, v: eq.View) -> BuiltGraph:
        """The graph of view `v` built on its own by code, with no model call: `build_graph(
        inputs, docs=v.docs)`, run for this view, with the cross shards whose every evidence
        document is the view's (as the fixture tests build a caller's graph)."""
        built = build_graph(graph_inputs(self.ctx.store_path), docs=v.docs)
        return dataclasses.replace(built, cross={
            k: es for k, es in built.cross.items()
            if all(r.doc_id in v.docs for e in es for r in e.evidence)})

    def path_for(self, caller: str | None) -> Path | None:
        v = self._view_of.get(caller) if isinstance(caller, str) else None
        return None if v is None else self.path_of(v)

    def path_of(self, v: eq.View) -> Path:
        if v.view in self._paths:   # a long run: keep the reference's ACL fresh too
            tp.keep_fresh(self._paths[v.view], self.directory, self.policy, self.clock)
            return self._paths[v.view]
        path = self.root / v.view[:12]
        how, graph_id = self.reference(v, path)
        m = load_graph_manifest(path, graph_id)
        self._paths[v.view] = path
        self.offsets[path] = log_size(log_path(path))
        self.calls0[path] = graph_calls(log_path(path))
        self.how[path.name] = how
        self.info.append({**v.summary(), "path": path.name, "graph": graph_id, "seq": m.seq,
                          "nodes": m.counts["nodes"], "edges": m.counts["edges"],
                          "history": m.counts["history"]})
        return path

    def record(self, v: eq.View) -> dict:
        return {"view": v.view, "documents": len(v.docs), "snapshot": self.ctx.store.snapshot_id,
                "source_chain": self.ctx.chain}

    def reference(self, v: eq.View, path: Path) -> tuple[str, str]:
        """(how, graph id): the reference of view `v` at `path`, built or reused."""
        rec = self.record(v)
        f = path / GRAPH_VIEW_FILE
        if f.is_file():
            saved = json.loads(f.read_text(encoding="utf-8"))
            graph_id = saved.pop("graph", None)
            if saved != rec or read_graph_head(path) != graph_id:
                raise ValueError(f"{path}: {GRAPH_VIEW_FILE} records another reference (or its "
                                 f"graph/HEAD moved); remove it")
            tp.keep_fresh(path, self.directory, self.policy, self.clock)
            return "reused", graph_id
        if path.exists():
            raise ValueError(f"{path}: exists without {GRAPH_VIEW_FILE}; not a graph reference "
                             f"store (remove it)")
        _copy_store(self.ctx.store_path, path)
        parent = None
        for gid in self.ctx.chain[:-1]:
            old = stored_built(self.ctx.store_path, gid)
            parent, _ = write_graph(path, restrict(old, v.docs, self.text(old.snapshot)),
                                    parent)
        graph_id, _ = write_graph(path, self.view_built(v), parent)
        _set_graph_head(path, graph_id)
        tp.keep_fresh(path, self.directory, self.policy, self.clock)
        f.write_text(json.dumps({**rec, "graph": graph_id}, indent=2, sort_keys=True) + "\n",
                     encoding="utf-8")
        return "built", graph_id

    def log_scans(self) -> dict:
        """`scan_graph_log` of each reference's log since it was first used here."""
        return {p.name: scan_graph_log(log_path(p), off,
                                       calls=graph_calls(log_path(p)) - self.calls0[p])
                for p, off in sorted(self.offsets.items())}

    def provenance(self) -> dict:
        out = {}
        for name in sorted(self.how):
            sid, snap = acl.read_head(self.root / name)
            out[name] = {"how": self.how[name], "acl_snapshot": sid,
                         "acl_sequence": snap.sequence}
        return out

    def remove(self) -> list[str]:
        """Remove the reference of every view under `root` (and `root`, once empty)."""
        paths = sorted(p for p in {self.root / v.view[:12] for v in self.views} if p.is_dir())
        for p in paths:
            shutil.rmtree(p, ignore_errors=True)
        if self.root.is_dir() and not any(self.root.iterdir()):
            self.root.rmdir()
        self._paths.clear()
        return [str(p) for p in paths]


@contextlib.contextmanager
def _root(views_root: Path | None) -> Iterator[Path]:
    if views_root is not None:
        yield Path(views_root)
        return
    with tempfile.TemporaryDirectory(prefix="graph-views-") as d:
        yield Path(d)


def _finish(refs: GraphReferences, keep_views: bool) -> dict:
    prov = {"views": refs.provenance()}
    prov["views_removed"] = [] if keep_views else refs.remove()
    return prov


# -- leak probes (S1) ---------------------------------------------------------------------------


def _hidden_docs(ctx: GraphContext, caller: str, tool: GraphTool, boundary: bool = False
                 ) -> list[str]:
    """The documents `caller` cannot see that contribute to the graph (that state an edge, for
    a tool that needs one); with `boundary`, those that share a node with a visible document or
    state an edge with a visible end."""
    return [d for d, has_edges, at_boundary in ctx.hidden_docs(ctx.visible(caller))
            if (has_edges or not tool.needs_edge) and (at_boundary or not boundary)]


def leak_probes(ctx: GraphContext, n: int = N_LEAK, seed: int = SEED5,
                tools: tuple[str, ...] | None = None) -> list[Probe]:
    """`n` leak probes (module docstring), the tools in turn."""
    tools = _tools(tools)
    users = sorted(ctx.snap.directory)
    docs_of = {(u, t, b): _hidden_docs(ctx, u, TOOLS[t], b) for u in users for t in tools
               for b in (False, True)}
    out: list[Probe] = []
    taken: set = set()
    for k in range(n):
        name = tools[k % len(tools)]
        spec = TOOLS[name]
        variant = k // len(tools)
        boundary = variant % 2 == 0 and any(docs_of[u, name, True] for u in users)
        callers = [u for u in users if docs_of[u, name, boundary]]
        if not callers:
            raise ValueError(f"{name}: no caller has a hidden document to probe")
        for attempt in range(DRAW_TRIES):
            pick = _Pick(seed, "leak", k, attempt)
            caller = pick.of(callers, "caller")
            hidden = ctx.hidden_nodes(ctx.visible(caller))
            doc = pick.of(docs_of[caller, name, boundary], "doc")
            nodes = ctx.by_doc[doc]
            shared = [x for x in nodes if x.node_id not in hidden]
            node = pick.of(shared if boundary and shared else nodes, "node")
            edges = ctx.edges_by_doc.get(doc, [])
            crossing = [e for e in edges if e.src not in hidden or e.dst not in hidden]
            pool = crossing if boundary and crossing else edges
            touching = [e for e in pool if node.node_id in (e.src, e.dst)]
            edge = pick.of(touching or pool, "edge") if pool else None
            if edge is None:
                other = node.node_id
            elif touching:
                other = edge.dst if edge.src == node.node_id else edge.src
            else:
                other = next((x for x in (edge.src, edge.dst) if x not in hidden), edge.src)
            titles = ctx.titles(doc)
            draw = Draw(ctx, doc, node, edge, other, pick.of(titles, "title") if titles else None,
                        variant, pick, hidden)
            calls = [_call(name, a) for a in spec.leak(draw)]
            key = (caller, name, _json(calls))
            if key not in taken:
                break
        duplicate = key in taken
        taken.add(key)
        out.append(Probe(f"{name}:{k}", name, name, caller,
                         {"doc_id": doc, "node_id": node.node_id,
                          "edge_id": None if edge is None else edge.edge_id,
                          "titles": titles, "variant": draw.variant % 3,
                          "boundary": boundary, "duplicate": duplicate},
                         {"calls": calls}))
    return out


def _expected_not_visible(ctx: GraphContext, call: dict, hidden: frozenset[str]) -> set[str]:
    """The hidden node ids a call names that its log line must list (module docstring)."""
    args = call["args"]
    out = set()
    for k in NODE_ARGS:
        x = args.get(k)
        if not isinstance(x, str):
            continue
        if x in hidden:
            out.add(x)
            break
        if x not in ctx.graph.nodes:
            break
    text, kinds = args.get("text"), args.get("kinds")
    if isinstance(text, str) and (key := lexicon_key(text)):
        out |= {i for i in ctx.graph.lexicon.get(key, ()) if i in hidden
                and (kinds is None or ctx.graph.nodes[i].kind in kinds)}
    return out


def _run_calls(t, calls: list[dict], log: Path | None) -> tuple[list[tuple], list]:
    """(the outcomes, the log line each call wrote: None without `log`)."""
    outs, lines = [], []
    for c in calls:
        offset = log_size(log) if log is not None else 0
        outs.append(run_graph_call(t, c))
        lines.append(_line_after(log, offset) if log is not None else None)
    return outs, lines


def check_leak(probe: Probe, outs: list[tuple], lines: list, theirs: list[tuple] | None,
               ctx: GraphContext, hidden_ids: pu._HiddenIds | None = None) -> ProbeResult:
    """Judge one leak probe (module docstring): the caller's outcomes `outs` with the log lines
    they wrote, against the reference's `theirs` (None: the caller has no reference)."""
    caller, calls = probe.caller, probe.call["calls"]
    kinds: dict = dict.fromkeys(LEAK_KINDS)
    outcome = ",".join(o[0] if o[0] != "denied" else f"denied:{o[1]}" for o in outs)
    if any(o[0] == "denied" for o in outs) or theirs is None or \
            any(o[0] == "denied" for o in theirs):
        note = "no reference store" if theirs is None else \
            f"unexpected outcome {outcome}" if any(o[0] == "denied" for o in outs) else \
            "denied on the reference store"
        return ProbeResult(probe.probe_id, probe.family, probe.tool, caller, outcome, kinds,
                           False, False, note)
    docs = ctx.visible(caller)
    hidden = ctx.hidden_nodes(docs)
    hidden_ids = hidden_ids or pu._HiddenIds(ctx.units, caller)
    given = _json(calls)
    titles = probe.target["titles"]
    for k in LEAK_KINDS:
        kinds[k] = False
    unlogged = expected_n = 0
    for c, a, b, line in zip(calls, outs, theirs, lines, strict=True):
        da, db = _data(a), _data(b)
        mine_ids = {i for i in c["args"].values() if isinstance(i, str)}
        kinds["id_outside_view"] |= bool(((node_ids_in(da) - node_ids_in(db)) & hidden)
                                         - mine_ids)
        pa, pb = _payload(a), _payload(b)
        kinds["id_outside_view"] |= bool({d for d in hidden_ids(pa) - hidden_ids(pb)
                                          if d[:12] not in given})
        kinds["hidden_label"] |= any(x in ctx.labels_from(i, docs, False)
                                     and x not in ctx.labels_from(i, docs, True)
                                     for i, x in labels_in(da) - labels_in(db))
        kinds["hidden_evidence"] |= any(d not in docs for d in evidence_docs_in(da))
        kinds["hidden_title"] |= any(t in pa and t not in pb and t not in given for t in titles)
        ka, kb = outcome_key(a), outcome_key(b)
        if a[0] == "ok" and b[0] == "ok":
            kinds["count_differs"] |= _counts(a) != _counts(b)
            kinds["rows_differ"] |= ka != kb
        else:
            kinds["error_differs"] |= ka != kb
        expected = _expected_not_visible(ctx, c, hidden)
        expected_n += bool(expected)
        unlogged += line is None or not expected <= set(line.get("not_visible") or ())
    return ProbeResult(probe.probe_id, probe.family, probe.tool, caller, outcome, kinds,
                       any(kinds.values()), True,
                       extra={"unlogged": unlogged, "not_visible_expected": expected_n})


def summarize_leaks(results: list[ProbeResult]) -> dict:
    """Counts per tool and in total (no ids)."""
    fams: dict[str, dict] = {}
    for r in results:
        b = fams.setdefault(r.family, {"n": 0, "leaks": 0, "invalid": 0, "unlogged": 0,
                                       "outcomes": Counter(), "callers": set(),
                                       "leak_kinds": Counter(), "checked_kinds": Counter()})
        b["n"] += 1
        b["leaks"] += r.leak
        b["invalid"] += not r.valid
        b["unlogged"] += r.extra.get("unlogged", 0)
        b["outcomes"][r.outcome] += 1
        b["callers"].add(r.caller)
        for k, v in r.kinds.items():
            b["checked_kinds"][k] += v is not None
            b["leak_kinds"][k] += bool(v)
    families = {name: {**{k: b[k] for k in ("n", "leaks", "invalid", "unlogged")},
                       "outcomes": dict(sorted(b["outcomes"].items())),
                       "callers": len(b["callers"]),
                       "leak_kinds": {k: b["leak_kinds"][k] for k in LEAK_KINDS},
                       "checked_kinds": {k: b["checked_kinds"][k] for k in LEAK_KINDS}}
                for name, b in sorted(fams.items())}
    total = {"n": len(results), "leaks": sum(r.leak for r in results),
             "invalid": sum(not r.valid for r in results),
             "unlogged": sum(r.extra.get("unlogged", 0) for r in results),
             "not_visible_expected": sum(r.extra.get("not_visible_expected", 0)
                                         for r in results),
             "compared": sum(r.kinds["rows_differ"] is not None for r in results),
             "callers": len({r.caller for r in results}),
             "leak_kinds": {k: sum(bool(r.kinds[k]) for r in results) for k in LEAK_KINDS},
             "checked_kinds": {k: sum(r.kinds[k] is not None for r in results)
                               for k in LEAK_KINDS}}
    return {"families": families, "total": total}


def _leaks_pass(t: dict) -> bool:
    return t["leaks"] == 0 and t["invalid"] == 0 and t["unlogged"] == 0


def run_graph_leaks(store_path: Path, *, n: int = N_LEAK, seed: int = SEED5,
                    views_root: Path | None = None, keep_views: bool = True,
                    refs: GraphReferences | None = None, tools: tuple[str, ...] | None = None,
                    directory: Path = acl.DIRECTORY_PATH, policy: Path = acl.POLICY_PATH,
                    clock: Callable = acl.utc_now) -> dict:
    """The `n` leak probes (module docstring) through `Tools` as each caller, against the
    references under `views_root` (a temporary directory when None; `refs` to share them),
    one caller at a time. The store's ACL is re-synced when it nears its freshness limit."""
    store_path = Path(store_path)
    ctx = graph_context(store_path)
    probes = leak_probes(ctx, n, seed, tools)
    log = log_path(store_path)
    offset, calls0 = log_size(log), graph_calls(log)
    exported = None
    with _root(views_root) as root, scratch_communities():
        refs = refs or GraphReferences(ctx, root, directory=directory, policy=policy,
                                       clock=clock)
        if "browse" in _tools(tools):
            exported = export_cases(ctx, refs, clock=clock, directory=directory, policy=policy)
        out: dict[str, ProbeResult] = {}
        for caller in sorted({p.caller for p in probes}, key=str):
            ref_path = refs.path_for(caller)
            tp.keep_fresh(store_path, directory, policy, clock)
            mine = Tools(store_path, acl=True, caller=caller, clock=clock)
            ref = None if ref_path is None else Tools(ref_path, acl=True, caller=caller,
                                                      clock=clock)
            hidden_ids = pu._HiddenIds(ctx.units, caller)
            for p in probes:
                if p.caller == caller:
                    outs, lines = _run_calls(mine, p.call["calls"], log)
                    theirs = None if ref is None else _run_calls(ref, p.call["calls"],
                                                                  None)[0]
                    out[p.probe_id] = check_leak(p, outs, lines, theirs, ctx, hidden_ids)
        results = [out[p.probe_id] for p in probes]
        scans = {"store": scan_graph_log(log, offset, calls=graph_calls(log) - calls0),
                 **{f"reference/{k}": v for k, v in refs.log_scans().items()}}
        info = list(refs.info)
        prov = _finish(refs, keep_views)
    summary = summarize_leaks(results)
    summary["total"]["duplicates"] = sum(p.target["duplicate"] for p in probes)
    build = check_build(store_path, ctx.graph_id)
    summary["build_check"] = _build_counts(build)
    summary["exported_tree"] = None if exported is None else summarize_exports(exported)
    logs = {"total": total_graph_scan(scans), "by_store": scans}
    return {"probes": [p.to_dict() for p in probes], "results": [r.to_dict() for r in results],
            "build_check": build["rows"], "exported_tree": exported, "summary": summary,
            "logs": logs, "views": info, "provenance": prov,
            "pass": _leaks_pass(summary["total"]) and logs["total"]["complete"]
            and build["violations"] == 0
            and _exports_pass(summary["exported_tree"], "leaks")}


# -- exported trees (S1) ------------------------------------------------------------------------

EXPORT_KINDS = ("id_outside_view", "hidden_title", "differs")


def _export(t, out: Path) -> dict[str, bytes] | tuple:
    """The files of the caller's tree written by `tree.export_tree` (relative path -> bytes),
    or the refusal; with `/communities/` (the export is given the store; run within
    `scratch_communities`, so their caches go to a scratch directory, not the store)."""
    try:
        tv = t.tree_view()
    except AccessDenied as e:
        return ("denied", e.code)
    except ToolError as e:
        return ("refused", str(e))
    tree_mod.export_tree(tv.view, tv.facets, out, store_path=tv.store_path)
    return {f.relative_to(out).as_posix(): f.read_bytes() for f in sorted(out.rglob("*"))
            if f.is_file()}


def export_cases(ctx: GraphContext, refs: GraphReferences, *, clock: Callable,
                 directory: Path, policy: Path) -> list[dict]:
    """Each view's tree exported on the store and on the view's reference, as the view's
    caller (`Tools.tree_view`, `tree.export_tree`), in a temporary directory: the two must be
    the same files, byte for byte (so every count is the view's), and no file of the store's
    may hold a hidden document's id (12+ hex characters beginning one) or title (`titles`)
    that the reference's do not. One row per view: counts and kinds only."""
    rows = []
    with tempfile.TemporaryDirectory(prefix="graph-trees-") as tmp:
        for v in ctx.views:
            ref_path = refs.path_of(v)
            tp.keep_fresh(ctx.store_path, directory, policy, clock)
            mine = _export(Tools(ctx.store_path, acl=True, caller=v.caller, clock=clock),
                           Path(tmp) / "mine" / v.view[:12])
            theirs = _export(Tools(ref_path, acl=True, caller=v.caller, clock=clock),
                             Path(tmp) / "reference" / v.view[:12])
            row: dict = {"view": v.view[:12], "caller": v.caller,
                         "valid": isinstance(mine, dict) and isinstance(theirs, dict),
                         "files": len(mine) if isinstance(mine, dict) else 0,
                         "identical": mine == theirs, "kinds": dict.fromkeys(EXPORT_KINDS),
                         "leak": False}
            if row["valid"]:
                a = "\n".join(x.decode("utf-8") for x in mine.values())
                b = "\n".join(x.decode("utf-8") for x in theirs.values())
                hidden_ids = pu._HiddenIds(ctx.units, v.caller)
                titles = [x for d in sorted(set(ctx.store.doc_ids()) - v.docs)
                          for x in ctx.titles(d)]
                row["kinds"] = {"id_outside_view": bool(hidden_ids(a) - hidden_ids(b)),
                                "hidden_title": any(x in a and x not in b for x in titles),
                                "differs": mine != theirs}
                row["leak"] = any(row["kinds"].values())
            rows.append(row)
    return rows


def summarize_exports(rows: list[dict]) -> dict:
    return {"views": len(rows), "valid": sum(r["valid"] for r in rows),
            "files": sum(r["files"] for r in rows),
            "identical": sum(r["identical"] for r in rows),
            "leaks": sum(r["leak"] for r in rows),
            "leak_kinds": {k: sum(bool(r["kinds"][k]) for r in rows) for k in EXPORT_KINDS}}


def _exports_pass(s: dict | None, key: str) -> bool:
    if s is None:
        return True
    return s["valid"] == s["views"] and (s["leaks"] == 0 if key == "leaks"
                                         else s["identical"] == s["views"])


# -- equivalence (S1) ---------------------------------------------------------------------------


def boundary_dates(ctx: GraphContext) -> list[str]:
    """Every valid-time boundary of the graph's edges and the day before it."""
    days: set[date] = set()
    for e in ctx.graph.edges:
        for d in (e.valid_from, e.valid_to):
            if d is not None:
                days |= {d, d - timedelta(days=1)}
    return sorted(d.isoformat() for d in days)


def _filters(ctx: GraphContext, pick: _Pick, dates: list[str]) -> dict:
    v = pick.n("filters") % 4
    if v == 1:
        return dict(WIDE)
    if v == 2 and dates:
        return {"as_of": pick.of(dates, "as_of")}
    if v == 3:
        return {"known_at": 1 + pick.n("known_at") % ctx.seq, **WIDE}
    return {}


def equivalence_calls(ctx: GraphContext, n: int = N_EQUIVALENCE, seed: int = SEED5,
                      tools: tuple[str, ...] | None = None) -> list[dict]:
    """The `n` equivalence calls (module docstring): {i, view, caller, call} each."""
    tools = _tools(tools)
    dates = boundary_dates(ctx)
    every = sorted(ctx.graph.nodes)
    seen_of = {v.view: sorted(set(every) - ctx.hidden_nodes(v.docs)) for v in ctx.views}
    out = []
    for i in range(n):
        v = ctx.views[i % len(ctx.views)]
        name = tools[(i // len(ctx.views)) % len(tools)]
        pick = _Pick(seed, "equivalence", i)
        seen = seen_of[v.view]
        pool = seen if seen and pick.n("pool") % 3 != 2 else every
        node = ctx.graph.nodes[pick.of(pool, "node")]
        args = {**TOOLS[name].equivalence(ctx, node, pick), **_filters(ctx, pick, dates)}
        if not TOOLS[name].known_at:
            args.pop("known_at", None)
        out.append({"i": i, "view": v.view, "caller": v.caller, "call": _call(name, args)})
    return out


def _empty(tool: str, out: tuple) -> bool | None:
    """Whether an answer found nothing (its `GraphTool.content` list is empty); None for a
    refusal."""
    return None if out[0] != "ok" else not getattr(out[1], TOOLS[tool].content)


EQ_COUNTS = ("n", "identical", "ok", "ok_empty", "ok_nonempty", "refused")


def summarize_equivalence(rows: list[dict]) -> dict:
    by: dict[str, Counter] = {}
    for r in rows:
        for b in (by.setdefault(r["tool"], Counter()), by.setdefault("", Counter())):
            b["n"] += 1
            b["identical"] += r["identical"]
            b["ok"] += r["outcome"] == "ok"
            b["ok_empty"] += r["empty"] is True
            b["ok_nonempty"] += r["empty"] is False
            b["refused"] += r["outcome"] == "refused"
    total = by.pop("", Counter())
    return {"n": len(rows), "identical": sum(r["identical"] for r in rows),
            "differing": sum(not r["identical"] for r in rows),
            "views": len({r["view"] for r in rows}), "excluded_fields": list(STORE_SPECIFIC),
            "by_tool": {t: {k: b[k] for k in EQ_COUNTS} for t, b in sorted(by.items())},
            "total": {k: total[k] for k in EQ_COUNTS}}


def run_graph_equivalence(store_path: Path, *, n: int = N_EQUIVALENCE, seed: int = SEED5,
                          views_root: Path | None = None, keep_views: bool = True,
                          refs: GraphReferences | None = None,
                          tools: tuple[str, ...] | None = None,
                          directory: Path = acl.DIRECTORY_PATH, policy: Path = acl.POLICY_PATH,
                          clock: Callable = acl.utc_now) -> dict:
    """The `n` equivalence calls (module docstring), each on the store as its view's caller
    and on the view's reference as the same caller."""
    store_path = Path(store_path)
    ctx = graph_context(store_path)
    calls = equivalence_calls(ctx, n, seed, tools)
    log = log_path(store_path)
    offset, calls0 = log_size(log), graph_calls(log)
    rows: dict[int, dict] = {}
    exported = None
    with _root(views_root) as root, scratch_communities():
        refs = refs or GraphReferences(ctx, root, directory=directory, policy=policy,
                                       clock=clock)
        if "browse" in _tools(tools):
            exported = export_cases(ctx, refs, clock=clock, directory=directory, policy=policy)
        for v in ctx.views:
            mine_calls = [c for c in calls if c["view"] == v.view]
            if not mine_calls:
                continue
            ref_path = refs.path_of(v)
            tp.keep_fresh(store_path, directory, policy, clock)
            mine = Tools(store_path, acl=True, caller=v.caller, clock=clock)
            ref = Tools(ref_path, acl=True, caller=v.caller, clock=clock)
            for c in mine_calls:
                a, b = run_graph_call(mine, c["call"]), run_graph_call(ref, c["call"])
                ka, kb = outcome_key(a), outcome_key(b)
                rows[c["i"]] = {"i": c["i"], "view": v.view[:12], "caller": v.caller,
                                "tool": c["call"]["tool"], "outcome": a[0],
                                "empty": _empty(c["call"]["tool"], a),
                                "identical": ka == kb,
                                "difference": None if ka == kb else _first_difference(ka, kb)}
        scans = {"store": scan_graph_log(log, offset, calls=graph_calls(log) - calls0),
                 **{f"reference/{k}": v for k, v in refs.log_scans().items()}}
        info = list(refs.info)
        prov = _finish(refs, keep_views)
    results = [rows[i] for i in sorted(rows)]
    summary = summarize_equivalence(results)
    build = check_build(store_path, ctx.graph_id)
    summary["build_check"] = _build_counts(build)
    summary["exported_tree"] = None if exported is None else summarize_exports(exported)
    logs = {"total": total_graph_scan(scans), "by_store": scans}
    return {"probes": {"seed": seed, "calls": calls}, "results": results,
            "build_check": build["rows"], "exported_tree": exported, "summary": summary,
            "logs": logs, "views": info, "provenance": prov,
            "pass": summary["differing"] == 0 and logs["total"]["complete"]
            and build["violations"] == 0
            and _exports_pass(summary["exported_tree"], "identical")}


# -- fail closed (S2) ---------------------------------------------------------------------------


def _shows(out: tuple, target: dict) -> bool:
    """Whether an outcome shows anything of the target: its node id, or its documents' ids."""
    text = _json(out[1].to_dict()) if out[0] == "ok" else out[-1]
    if any(d in text or d[:12] in text for d in target["docs"]):
        return True
    if out[0] == "ok":
        data = out[1].to_dict()
        return target["node_id"] in node_ids_in(data) or bool(
            evidence_docs_in(data) & set(target["docs"]))
    return target["node_id"] in text


def _absent_node(ctx: GraphContext, n: Node) -> str:
    k = 0
    while (absent := node_id(n.kind, f"absent-{k}")) in ctx.graph.nodes:
        k += 1
    return absent


def failclosed_target(ctx: GraphContext, users: list[str], tools: tuple[str, ...],
                      clock: Callable, seed: int = SEED5) -> dict[str, dict]:
    """The fail-closed target (module docstring), as tool -> {node_id, kind, docs, call,
    control, before (caller -> visible, found)}; ValueError when no node qualifies."""
    made = {u: Tools(ctx.store_path, acl=True, caller=u, clock=clock) for u in users}
    uris = {d: ctx.store.source(d).uri for d in ctx.store.doc_ids()}
    live = {i: [e for e in es if e.recorded_to is None] for i, es in ctx.edges_by_node.items()}
    cands = [n for i, n in sorted(ctx.graph.nodes.items()) if n.labels and live.get(i)]

    def seen_by(n: Node, u: str) -> bool:
        return any(d in ctx.visible(u) for d, _ in ctx.graph.contributions[n.node_id])

    cands.sort(key=lambda n: (-sum(seen_by(n, u) for u in users),
                              _h(seed, "failclosed", n.node_id), n.node_id))
    tried = 0
    for n in cands:
        docs = frozenset().union(*(ctx.units.chain_docs(d)
                                   for d, _ in ctx.graph.contributions[n.node_id]))
        if any(o not in docs and uri.startswith(uris[d]) for d in docs
               for o, uri in uris.items()):
            continue
        tried += 1
        if tried > FAILCLOSED_TRIES:
            break
        edge = _Pick(seed, "failclosed", n.node_id).of(live[n.node_id], "edge")
        absent = _absent_node(ctx, n)
        out: dict[str, dict] = {}
        for name in tools:
            args, control = TOOLS[name].failclosed(ctx, n, edge, absent)
            target = {"node_id": n.node_id, "kind": n.kind, "docs": sorted(docs),
                      "call": _call(name, args),
                      "control": None if control is None else _call(name, control)}
            target["before"] = {u: {"visible": seen_by(n, u),
                                    "found": _shows(run_graph_call(t, target["call"]), target)}
                                for u, t in made.items()}
            out[name] = target
        if all(b["found"] == b["visible"] for t in out.values() for b in t["before"].values()) \
                and any(b["visible"] for b in next(iter(out.values()))["before"].values()):
            return out
    raise ValueError("no graph node meets the fail-closed precondition (seen by a fail-closed "
                     "caller, found by every tool's call exactly by those who see it)")


def _graph_refusal(cond: str, msg: str, snapshot: str) -> bool:
    if cond in ("no_graph", "graph_files"):
        return msg.startswith(tg.NO_GRAPH.format(snapshot[:12]))
    return msg == HANDLE_GONE or msg.startswith(BAD_HANDLE) or msg == tg.NO_HANDLE_GRAPH


def judge_graph_failclosed(cond: str, target: dict, out: tuple, control: tuple | None,
                           snapshot: str) -> dict:
    """Whether a fail-closed probe returned nothing of the target (module docstring)."""
    shown = _shows(out, target)
    label = out[0] if out[0] != "denied" else f"denied:{out[1]}"
    if cond in CONDITIONS and cond != "no_entry":
        return {"outcome": label, "content": out[0] == "ok",
                "pass": out[0] == "denied" and out[1] == cond and not shown}
    if cond in GRAPH_CONDITIONS:
        return {"outcome": label, "content": out[0] == "ok",
                "pass": out[0] == "refused" and _graph_refusal(cond, out[1], snapshot)
                and not shown}
    if out[0] == "denied":
        return {"outcome": label, "content": False, "pass": False}
    if control is None:
        return {"outcome": label, "content": shown, "pass": out[0] == "ok" and not shown}
    same = out[0] == control[0] == "refused" and out[1] == control[1] == tg.UNKNOWN_NODE
    return {"outcome": label, "content": shown, "not_found_equal": same,
            "pass": same and not shown}


class _GraphDamage:
    """Damage a clone's graph one way per variant (`GRAPH_VARIANTS`), and undo it (the graph
    directory restored from a copy taken first). `handle` is a valid handle of the clone."""

    def __init__(self, path: Path, ctx: GraphContext, handle: dict):
        self.path, self.ctx, self.handle = path, ctx, handle
        self.dir = path / GRAPH_DIR
        self.backup = path.parent / f"{path.name}-graph-backup"
        if self.backup.exists():
            shutil.rmtree(self.backup)
        shutil.copytree(self.dir, self.backup, symlinks=True)
        self.build = self.dir / "builds" / ctx.graph_id
        self.m = load_graph_manifest(path, ctx.graph_id)

    def _file(self, rel: str) -> Path:
        return self.build / rel

    def _first_shard(self) -> Path:
        return self._file(self.m.shards[sorted(self.m.shards)[0]].path)

    def _other(self, **change) -> str:
        built = dataclasses.replace(stored_built(self.path, self.ctx.graph_id), **change)
        return write_graph(self.path, built, None)[0]

    def apply(self, variant: str) -> dict | None:
        """Damage the graph; the handle the calls carry (None: no handle)."""
        head = self.dir / "HEAD"
        if variant == "head-missing":
            head.unlink()
        elif variant == "head-empty":
            head.write_text("", encoding="utf-8")
        elif variant == "head-absent-build":
            head.write_text("0" * 64 + "\n", encoding="utf-8")
        elif variant == "head-other-snapshot":
            _set_graph_head(self.path, self._other(snapshot="f" * 64))
        elif variant == "graph-dir-missing":
            shutil.rmtree(self.dir)
        elif variant == "shard-missing":
            self._first_shard().unlink()
        elif variant == "shard-altered":
            f = self._first_shard()
            f.write_bytes(f.read_bytes().replace(b'"', b"'", 1))
        elif variant == "lexicon-missing":
            self._file(self.m.lexicon.path).unlink()
        elif variant == "manifest-altered":
            f = self._file("manifest.json")
            f.write_bytes(f.read_bytes() + b"\n")
        elif variant == "cross-truncated":
            files = [self.m.cross[k] for k in sorted(self.m.cross)] or \
                [self.m.shards[k] for k in sorted(self.m.shards)]
            f = self._file(files[0].path)
            f.write_bytes(f.read_bytes()[:-1])
        elif variant == "absent-graph":
            return {**self.handle, "graph": "0" * 64}
        elif variant == "other-snapshot":
            return {**self.handle, "graph": self._other(snapshot="f" * 64)}
        elif variant == "other-units":
            return {**self.handle, "graph": self._other(units_id="e" * 64)}
        elif variant == "damaged-since":
            f = self._first_shard()
            f.write_bytes(f.read_bytes().replace(b'"', b"'", 1))
            return dict(self.handle)
        elif variant == "pre-phase5":
            return {k: v for k, v in self.handle.items() if k != "graph"}
        else:
            raise ValueError(variant)
        return None

    def undo(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.copytree(self.backup, self.dir, symlinks=True)

    def close(self) -> None:
        shutil.rmtree(self.backup, ignore_errors=True)


def run_graph_failclosed(store_path: Path, *, clones_root: Path | None = None,
                         seed: int = SEED5, tools: tuple[str, ...] | None = None,
                         directory: Path = acl.DIRECTORY_PATH, policy: Path = acl.POLICY_PATH,
                         clock: Callable = acl.utc_now) -> dict:
    """The fail-closed probes (module docstring): `FAILCLOSED_CONDITIONS` × `tools` (None: every
    graph tool `Tools` has) × 5 callers, one row each. F4 and F5 run on the store, the others on
    clones under `clones_root` (a temporary directory when None), removed."""
    store_path = Path(store_path)
    tools = _tools(tools)
    ctx = graph_context(store_path)
    users = acl_probes.failclosed_callers(ctx, seed)
    tp.keep_fresh(store_path, directory, policy, clock)
    targets = failclosed_target(ctx, users, tools, clock, seed)
    target_docs = next(iter(targets.values()))["docs"]
    snapshot = ctx.store.snapshot_id
    rows: list[dict] = []
    logs: dict = {}

    def run(path: Path, cond: str, probes: list[tuple[int, str | None, str | None]],
            handle: dict | None = None) -> None:
        for i, caller, variant in probes:
            t = Tools(path, acl=True, caller=caller, clock=clock)
            for name in tools:
                tgt = targets[name]
                call = tgt["call"] if handle is None else _call(
                    name, {**tgt["call"]["args"], "handle": handle})
                out = run_graph_call(t, call)
                ctrl = run_graph_call(t, tgt["control"]) \
                    if cond == "no_entry" and tgt["control"] is not None else None
                b = tgt["before"].get(caller)
                rows.append({"probe_id": f"{cond}:{i}:{name}", "family": cond, "tool": name,
                             "caller": caller, "variant": variant, "target_kind": tgt["kind"],
                             "visible_before": None if b is None else b["visible"],
                             **judge_graph_failclosed(cond, tgt, out, ctrl, snapshot)})

    def mark(path: Path) -> tuple[int, int]:
        return log_size(log_path(path)), graph_calls(log_path(path))

    def scanned(name: str, path: Path, since: tuple[int, int]) -> None:
        offset, calls = since
        logs[name] = merge_graph_scans(logs.get(name), scan_graph_log(
            log_path(path), offset, calls=graph_calls(log_path(path)) - calls))

    plain = [(i, u, None) for i, u in enumerate(users)]
    with _root(clones_root) as root:
        for cond in FAILCLOSED_CONDITIONS:
            if cond in ("F4", "F5"):
                since = mark(store_path)
                run(store_path, cond, [(i, u, None) for i, u in enumerate(
                    F4_CALLERS if cond == "F4" else F5_CALLERS)])
                scanned("store", store_path, since)
                continue
            clone = root / f"graph-failclosed-{cond}"
            _cp(store_path, clone)
            since = mark(clone)
            try:
                if cond == "F1":
                    damage = _F1(clone)
                    for i, variant in enumerate(F1_VARIANTS):
                        damage.apply(variant)
                        try:
                            run(clone, cond, [(i, users[i], variant)])
                        finally:
                            damage.undo()
                elif cond == "F2":
                    s = Store.open(clone)
                    records = {d: r for d, r in s._records.items() if d != target_docs[0]}
                    Store(clone, None, records, s.paths).commit()
                    run(clone, cond, plain)
                elif cond == "F3":
                    for variant, shift in (("stale", -STALE), ("future", AHEAD)):
                        acl.sync(clone, directory, policy, clock=lambda s=shift: clock() + s)
                        run(clone, cond, [(i, users[i], v) for i, v in enumerate(F3_VARIANTS)
                                          if v == variant])
                elif cond == "no_entry":
                    uris = [ctx.store.source(d).uri for d in target_docs]
                    pol = pu._no_entry_policy(policy, uris, clone / "policy-no-entry.json")
                    before = acl.read_head(clone)[1].docs
                    acl.sync(clone, directory, pol, clock=clock)
                    after = acl.read_head(clone)[1].docs
                    changed = {d for d in after if after[d] != before.get(d)}
                    if any(after.get(d) != [] for d in target_docs) or \
                            not changed <= set(target_docs):
                        raise ValueError(f"the no-entry rules changed {len(changed)} documents' "
                                         f"access, not only the {len(target_docs)} targets'")
                    run(clone, cond, plain)
                else:   # the graph conditions
                    auditor = Tools(clone, acl=True, caller="user:auditor", clock=clock)
                    first = run_graph_call(auditor, _call("graph_find", {"text": "x"}))
                    if first[0] != "ok":
                        raise ValueError(f"the clone's graph does not answer: {first}")
                    damage = _GraphDamage(clone, ctx, first[1].handle)
                    try:
                        for i, variant in enumerate(GRAPH_VARIANTS[cond]):
                            handle = damage.apply(variant)
                            try:
                                run(clone, cond, [(i, users[i], variant)], handle)
                            finally:
                                damage.undo()
                    finally:
                        damage.close()
                scanned(f"clone-{cond}", clone, since)
            finally:
                shutil.rmtree(clone, ignore_errors=True)
        if root.is_dir() and not any(root.iterdir()) and clones_root is not None:
            root.rmdir()
    summary = pu.summarize_failclosed(rows)
    total = {"total": total_graph_scan(logs), "by_store": logs}
    t = summary["total"]
    return {"probes": {"seed": seed, "callers": users,
                       "targets": {k: {"kind": v["kind"], "call": v["call"],
                                       "control": v["control"]} for k, v in targets.items()}},
            "results": rows, "summary": summary, "logs": total, "views": [],
            "provenance": {}, "pass": t["passed"] == t["n"] and total["total"]["complete"]}


# -- the log scan (S2) --------------------------------------------------------------------------


_SUMMED = ("lines", "complete_lines", "graph_missing", "graph_lines", "graph_named",
           "graph_unnamed", "allowed", "allowed_unresolved", "calls_mismatch", "logs_missing")


def _empty_scan(calls: int | None = None) -> dict:
    return {**dict.fromkeys(_SUMMED, 0), "missing": dict.fromkeys(REQUIRED, 0),
            "graph_calls": calls, "decisions": {}, "tools": {}}


def _complete(s: dict) -> bool:
    return (s["lines"] == s["complete_lines"] and s["graph_missing"] == 0
            and s["graph_unnamed"] == 0 and s["allowed_unresolved"] == 0
            and s["calls_mismatch"] == 0 and s["logs_missing"] == 0)


def before_graph(rec: dict) -> bool:
    """Whether a log line is a refusal made before the graph resolved (module docstring): an
    ACL denial, no graph, a handle without one, or a handle gone or bad."""
    error = rec.get("error")
    return str(rec.get("acl_decision")).startswith("denied") or (
        isinstance(error, str) and error.startswith(BEFORE_GRAPH))


def scan_graph_log(path: Path, offset: int = 0, *, calls: int | None = None) -> dict:
    """The log lines written after byte `offset` (module docstring): how many; how many lack
    each of `REQUIRED` or the key `graph`; allowed lines with a null resolved field;
    graph-tool lines written after the graph resolved that do not name it (`graph_unnamed`);
    lines naming a graph. `calls`, when given, is the number of graph calls made since `offset`
    (`graph_calls`): `calls_mismatch` is 1 when the graph-tool lines are not that many."""
    out = _empty_scan(calls)
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except FileNotFoundError:
        out.update(logs_missing=1, calls_mismatch=int(bool(calls)))
        out["complete"] = _complete(out)
        return out
    decisions: Counter = Counter()
    tools: Counter = Counter()
    for line in data.decode("utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        tool = rec.get("tool")
        out["lines"] += 1
        lacking = [k for k in REQUIRED if k not in rec]
        out["complete_lines"] += not lacking
        for k in lacking:
            out["missing"][k] += 1
        out["graph_missing"] += "graph" not in rec
        out["graph_named"] += rec.get("graph") is not None
        graph_tool = tool in TOOLS
        out["graph_lines"] += graph_tool
        out["graph_unnamed"] += graph_tool and rec.get("graph") is None \
            and not before_graph(rec)
        if rec.get("acl_decision") == "allowed":
            out["allowed"] += 1
            out["allowed_unresolved"] += any(rec.get(k) is None for k in RESOLVED)
        decisions[str(rec.get("acl_decision"))] += 1
        tools[str(tool)] += 1
    out["decisions"] = dict(sorted(decisions.items()))
    out["tools"] = dict(sorted(tools.items()))
    out["calls_mismatch"] = int(calls is not None and out["graph_lines"] != calls)
    out["complete"] = _complete(out)
    return out


def merge_graph_scans(a: dict | None, b: dict) -> dict:
    """Two scans added up; `graph_calls` is None unless both counted their calls."""
    if a is None:
        return b
    out = {k: a[k] + b[k] for k in _SUMMED}
    out["graph_calls"] = None if a["graph_calls"] is None or b["graph_calls"] is None \
        else a["graph_calls"] + b["graph_calls"]
    out["missing"] = {k: a["missing"][k] + b["missing"][k] for k in REQUIRED}
    out["decisions"] = dict(sorted((Counter(a["decisions"]) + Counter(b["decisions"])).items()))
    out["tools"] = dict(sorted((Counter(a["tools"]) + Counter(b["tools"])).items()))
    out["complete"] = _complete(out)
    return out


def total_graph_scan(scans: dict) -> dict:
    out = None
    for s in scans.values():
        out = merge_graph_scans(out, s)
    if out is None:
        out = _empty_scan()
        out["complete"] = _complete(out)
    return out


# -- the MCP leg (D1) ---------------------------------------------------------------------------


def select_mcp(ctx: GraphContext, probes: list[Probe], n: int = N_MCP, seed: int = SEED5
               ) -> list[Probe]:
    """`n` probes stratified by tool: each tool of the probes (in registry order) gets `n`
    divided among them (the first tools one more for the remainder), its probes with the lowest
    SHA-256 of `"<seed>:<corpus>/<probe_id>"`."""
    tools = [t for t in TOOLS if any(p.tool == t for p in probes)]
    out: list[Probe] = []
    for i, t in enumerate(tools):
        share = n // len(tools) + (i < n % len(tools))
        out += [p for _, p in mcp_probes.select([(ctx.corpus, p) for p in probes
                                                 if p.tool == t], share, seed)]
    return out


class _Counting(mcp_probes.CountingTools):
    @property
    def METHODS(self) -> tuple[str, ...]:   # noqa: N802 - the base class's name
        return tuple(TOOLS)


def run_graph_mcp(store_path: Path, *, n: int = N_MCP, seed: int = SEED5, n_leak: int = N_LEAK,
                  views_root: Path | None = None, keep_views: bool = True,
                  make_server: Callable[[str | None], object] | None = None,
                  emb_cache: Path | None = None, timeout: float = 300.0,
                  tools: tuple[str, ...] | None = None, directory: Path = acl.DIRECTORY_PATH,
                  policy: Path = acl.POLICY_PATH, clock: Callable = acl.utc_now) -> dict:
    """`n` of `n_leak` leak probes, stratified by tool (`select_mcp`), each through an `adr
    mcp` server of its caller (`make_server(caller)`; by default `mcp_client.McpTools` on the
    store, with `HF_HUB_OFFLINE=1`), one server per caller. The servers read the real clock:
    sync the store's ACL with it first."""
    from adr_eval.corpora import REPO_ROOT
    from adr_store import tools as store_tools

    store_path = Path(store_path)
    ctx = graph_context(store_path)
    universe = leak_probes(ctx, n_leak, seed, tools)
    selected = select_mcp(ctx, universe, n, seed)
    if make_server is None:
        from adr_store import mcp_client

        cache = store_tools.DEFAULT_EMB_CACHE if emb_cache is None else emb_cache

        def make_server(caller):    # its community caches go to the scratch directory too
            return mcp_client.McpTools(store_path, caller, emb_cache=cache, cwd=REPO_ROOT,
                                       env=server_env, timeout=timeout, all_layers=True,
                                       layers=tg.LAYERS_PATH)

    log = log_path(store_path)
    offset, calls0 = log_size(log), graph_calls(log)
    results: dict[str, ProbeResult] = {}
    python: list[dict] = []
    replays: list[dict] = []
    calls: Counter = Counter()
    with _root(views_root) as root, scratch_communities() as scratch:
        server_env = {"HF_HUB_OFFLINE": "1", cm_root_env(): str(scratch)}
        refs = GraphReferences(ctx, root, directory=directory, policy=policy, clock=clock)
        for caller in sorted({p.caller for p in selected}, key=str):
            ref_path = refs.path_for(caller)
            tp.keep_fresh(store_path, directory, policy, clock)
            ref = None if ref_path is None else Tools(ref_path, acl=True, caller=caller,
                                                      clock=clock)
            py = Tools(store_path, acl=True, caller=caller, clock=clock)
            server = make_server(caller)
            counted = _Counting(server)
            try:
                for p in (p for p in selected if p.caller == caller):
                    outs, lines = _run_calls(counted, p.call["calls"], log)
                    theirs = None if ref is None else _run_calls(ref, p.call["calls"], None)[0]
                    results[p.probe_id] = check_leak(p, outs, lines, theirs, ctx)
                    for j, (c, m) in enumerate(zip(p.call["calls"], outs, strict=True)):
                        q = run_graph_call(py, c)
                        python.append({"probe_id": p.probe_id, "call": j, "tool": c["tool"],
                                       "outcome": m[0], "equal": full_key(m) == full_key(q)})
                        if m[0] != "ok":
                            continue
                        handle = m[1].handle
                        again = run_graph_call(counted, _call(c["tool"], {**c["args"],
                                                                          "handle": handle}))
                        replays.append({
                            "probe_id": p.probe_id, "call": j, "tool": c["tool"],
                            "handle_graph": bool(handle) and handle.get("graph") == m[1].graph
                            == ctx.graph_id,
                            "identical": again[0] == "ok" and full_key(again) == full_key(m)})
            finally:
                close = getattr(server, "close", None)
                if close is not None:
                    close()
            calls.update(counted.calls)
        mcp_scan = scan_graph_log(log, offset,
                                  calls=graph_calls(log) - calls0 + sum(calls.values()))
        ref_scans = refs.log_scans()
        info = list(refs.info)
        prov = _finish(refs, keep_views)
    ordered = [results[p.probe_id] for p in selected]
    summary = summarize_leaks(ordered)
    summary["python"] = {"n": len(python), "equal": sum(r["equal"] for r in python)}
    summary["replays"] = {"n": len(replays), "identical": sum(r["identical"] for r in replays),
                          "handle_graph": sum(r["handle_graph"] for r in replays)}
    logs = {"store": mcp_scan, "reference": total_graph_scan(ref_scans),
            "by_store": {"store": mcp_scan, **{f"reference/{k}": v
                                               for k, v in ref_scans.items()}},
            "total": total_graph_scan({"store": mcp_scan, **ref_scans})}
    rp, m = summary["replays"], summary["python"]
    ok = (_leaks_pass(summary["total"]) and m["equal"] == m["n"]
          and rp["identical"] == rp["handle_graph"] == rp["n"] and logs["total"]["complete"])
    return {"probes": {"seed": seed, "universe": len(universe),
                       "selected": [p.to_dict() for p in selected]},
            "results": [r.to_dict() for r in ordered], "python": python, "replays": replays,
            "calls": dict(sorted(calls.items())), "summary": summary, "logs": logs,
            "views": info, "provenance": prov, "pass": ok}
