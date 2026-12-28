"""Lazy communities of the caller's visible subgraph (Phase 5 spec §8, §9.1, constraint 3;
rulings P14, P15, P17 and P24).

**When.** Only when asked for: a browse under `/communities/` (`tree.communities_subtree`, and
the export or lint of a tree given its store), or the `p5-communities` harness system
(`adr_eval.phase5`). Nothing computes communities on a graph build or insert.

**Which** (`groups`, P14). Louvain modularity (`networkx.community.louvain_communities`, seed
`SEED`, resolution `RESOLUTION`) over the view (`graph.view.visible`, P8: a hidden document's
nodes and edges do not exist) without its `EXCLUDED` edges. The view's nodes are added in id
order, as the integers 0, 1, … of that order, so no set of strings orders anything and the result
is the same under any hash seed; two nodes are joined with the number of visible edges between
them as the weight (self-loops left out), in node order. A community is its node ids, sorted;
communities are ordered by (-size, smallest node id) and named `c0001`, `c0002`, … in that order.

**Summaries** (`summarize`, P15): extractive and at most `SUMMARY_TOKENS` tokens (the harness
count, `adr_eval.phase4.n_tokens`). A fixed template: a heading naming the top three nodes
(`title`); the community's `TOP_NODES` top nodes by degree (`degree`: the node's visible edges
outside `EXCLUDED`), then id, each with its kind and degree; the predicates that connect it (its
inner edges outside `EXCLUDED`, by count then name); then quoted excerpts of its top units (nodes
of the kinds `has_unit` reaches) by Personalized PageRank (`graph.ppr`, the `related` tool's
parameters of `config/graph/ppr.json`) from the top nodes over the community's own inner edges,
by mass then id. An excerpt is the start of the unit's first visible evidence span, at most
`EXCERPT_TOKENS` tokens, its surrounding whitespace left out: a verbatim span of a visible
document, shown after a `source:` line as `pages.QUOTE` lines; a span overlapping one already
quoted is passed over. Lines are added in that order while the whole stays within the bound.
`Community.quoted` holds exactly the quoted spans, in order. Labels are the view's (only
visible labels), each cut to `LABEL_MAX` characters.

**The cache** (`communities`).
`<store>/graph/communities/<graph id>/<view key>/<settings key>/<scope>.json`, canonical JSON,
written once (a temporary file renamed) on the first request; an existing file is read, never
recomputed or rewritten. The settings key (`settings_key`) is the SHA-256 of everything else
that shapes the result (`settings`: the format, Louvain's parameters, the summary bounds, the
unit kinds and the PPR parameters of `config/graph/ppr.json`), so changed settings give a new
file beside the old, each readable under its own settings. The file records the graph, view
key, scope and settings; a file that does not parse or whose record does not match its place
is damaged and refused (GraphError), not replaced. `cache_root(root)` (in process) or
`$ADR_COMMUNITIES_ROOT` (a subprocess) puts the files under another root, `<root>/<graph
id>/…`: the graph probes compute communities there, so they never write the store.

The view key (`view_key`) is the SHA-256 of the canonical JSON of the view's documents (those
whose document node it holds) and its time filter (`GraphView.time`), never a caller's name:
views with equal visibility share a file, views with other visibility never do. Only the
scope `corpus` (`SCOPES`) exists. The last `COMMUNITY_CACHE` results are kept in memory.

**Seeding** (`seeded`, P24): the communities holding the most seed mass (the weights of the seeds
in the view that they hold), by (-mass, cid), those without mass left out, at most `n`.

Only this module imports networkx, inside `groups`, so the core install does not need it
(constraint 9: the optional `graph` extra); `available` says whether it is installed.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import threading
from collections import Counter, OrderedDict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from adr_store.graph.model import Edge, EvidenceRef, GraphError, load_predicates
from adr_store.graph.view import GraphView, view_of

SEED = 20261108
RESOLUTION = 1.0
SUMMARY_TOKENS = 300
LISTING_TOKENS = 2000
TOP_NODES = 8
EXCLUDED = ("contains", "next_step")
SCOPES = ("corpus",)
EXCERPT_TOKENS = 60
MIN_EXCERPT = 5          # an excerpt shorter than this many tokens is not started
LABEL_MAX = 80
TITLE_NODES = 3
FORMAT = "communities@1"
COMMUNITY_CACHE = 8
COMMUNITIES_DIR = "communities"
ROOT_ENV = "ADR_COMMUNITIES_ROOT"    # a cache root outside the store (a subprocess's `cache_root`)
_ROOT: Path | None = None

_LOCK = threading.Lock()
_CACHE: OrderedDict[str, list] = OrderedDict()


@dataclass(frozen=True)
class Community:
    cid: str
    nodes: tuple[str, ...]
    summary: str
    quoted: tuple[EvidenceRef, ...]


def available() -> bool:
    """Whether networkx (the `graph` extra) is installed."""
    return importlib.util.find_spec("networkx") is not None


def view_key(view: GraphView) -> str:
    """The SHA-256 of the canonical JSON of the view's documents and time filter."""
    from adr_store.graph.facets import view_docs

    time = None if view.time is None else dict(
        zip(("as_of", "include_superseded", "known_at"), view.time, strict=True))
    payload = json.dumps({"docs": sorted(view_docs(view)), "time": time}, sort_keys=True,
                         separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# -- which ---------------------------------------------------------------------------------------

def _edges(view: GraphView) -> Iterator[Edge]:
    """The view's edges outside `EXCLUDED`, by source id, in adjacency order."""
    for src in sorted(view.out):
        for e in view.out[src]:
            if e.predicate not in EXCLUDED:
                yield e


def degree(view: GraphView, node: str) -> int:
    """The node's visible edges outside `EXCLUDED`, in or out."""
    return sum(e.predicate not in EXCLUDED
               for e in (*view.out.get(node, ()), *view.inn.get(node, ())))


def groups(view: GraphView) -> list[tuple[str, ...]]:
    """The view's communities (module docstring), each its sorted node ids, by (-size,
    smallest id)."""
    import networkx as nx

    ids = sorted(view.nodes)
    if not ids:
        return []
    index = {nid: i for i, nid in enumerate(ids)}
    weight: Counter = Counter()
    for e in _edges(view):
        if e.src != e.dst:
            weight[tuple(sorted((index[e.src], index[e.dst])))] += 1
    g = nx.Graph()
    g.add_nodes_from(range(len(ids)))
    for (a, b), w in sorted(weight.items()):
        g.add_edge(a, b, weight=float(w))
    parts = nx.community.louvain_communities(g, weight="weight", resolution=RESOLUTION,
                                             seed=SEED)
    return sorted((tuple(ids[i] for i in sorted(p)) for p in parts),
                  key=lambda c: (-len(c), c[0]))


# -- summaries -----------------------------------------------------------------------------------

def _label(view: GraphView, nid: str) -> str:
    n = view.nodes[nid]
    t = " ".join((n.labels[0] if n.labels else nid).split())
    return t if len(t) <= LABEL_MAX else t[:LABEL_MAX - 1] + "…"


def top_nodes(view: GraphView, nodes: tuple[str, ...]) -> list[str]:
    """The community's `TOP_NODES` nodes by degree (`degree`), then id."""
    return sorted(nodes, key=lambda n: (-degree(view, n), n))[:TOP_NODES]


def title(view: GraphView, nodes: tuple[str, ...]) -> str:
    """A community's name: the labels of its top `TITLE_NODES` nodes."""
    return " · ".join(_label(view, n) for n in top_nodes(view, nodes)[:TITLE_NODES])


def _unit_kinds() -> frozenset[str]:
    return frozenset(load_predicates()["has_unit"].range)


def summarize(view: GraphView, nodes: tuple[str, ...], store, walk: tuple | None = None
              ) -> tuple[str, tuple[EvidenceRef, ...]]:
    """(the summary of the community `nodes` of `view`, the spans it quotes), module docstring;
    `store.text(doc_id)` gives a document's stored text. `walk` is `_walk()` read once for many
    communities (None: read here)."""
    from adr_eval.phase4 import _longest_prefix, n_tokens
    from adr_store.graph.pages import QUOTE
    from adr_store.graph.ppr import ppr

    members = set(nodes)
    top = top_nodes(view, nodes)
    inner = [e for n in sorted(nodes) for e in view.out.get(n, ())
             if e.dst in members and e.predicate not in EXCLUDED]
    lines = [f"# Community: {title(view, nodes)}", "",
             f"nodes: {len(nodes)} · inner edges: {len(inner)}"]

    def fits(extra: list[str]) -> bool:
        return n_tokens("\n".join(lines + extra) + "\n") <= SUMMARY_TOKENS

    if fits(["", "top nodes:"]):
        lines += ["", "top nodes:"]
        for n in top:
            line = f"- {_label(view, n)} ({view.nodes[n].kind}, degree {degree(view, n)})"
            if not fits([line]):
                break
            lines.append(line)
    preds = Counter(e.predicate for e in inner)
    if preds:
        line = "predicates: " + " · ".join(f"{p} {k}" for p, k in sorted(
            preds.items(), key=lambda x: (-x[1], x[0])))
        if fits(["", line]):
            lines += ["", line]
    damping, weights, default_weight, kinds = _walk() if walk is None else walk
    sub = view_of(view.graph_id, (view.nodes[n] for n in sorted(nodes)), inner)
    units = [n for n, _ in ppr(sub, dict.fromkeys(top, 1.0), damping=damping, weights=weights,
                               default_weight=default_weight) if view.nodes[n].kind in kinds]
    quoted: list[EvidenceRef] = []
    for n in units:
        node = view.nodes[n]
        if not node.evidence:
            continue
        r = node.evidence[0]
        raw = store.text(r.doc_id)[r.start:r.end]
        start = r.start + len(raw) - len(raw.lstrip())
        text = raw.strip()
        if not text or any(q.doc_id == r.doc_id and q.start < start + len(text)
                           and start < q.end for q in quoted):
            continue
        head = [] if quoted else ["", "quoted:"]
        tail = f" · {_label(view, n)} ({node.kind})"

        def source(ref: EvidenceRef, tail: str = tail) -> str:
            return f"- source: {json.dumps(ref.model_dump(), sort_keys=True)}{tail}"

        whole = EvidenceRef(doc_id=r.doc_id, start=start, end=start + len(text))
        left = SUMMARY_TOKENS - n_tokens("\n".join(lines + head + [source(whole)]) + "\n")
        if left < MIN_EXCERPT:
            break
        text = text[:_longest_prefix(text, min(EXCERPT_TOKENS, left))].rstrip()
        if not n_tokens(text):
            break
        ref = EvidenceRef(doc_id=r.doc_id, start=start, end=start + len(text))
        block = head + [source(ref)] + [QUOTE + x for x in text.split("\n")]
        if not fits(block):
            break
        lines += block
        quoted.append(ref)
    return "\n".join(lines) + "\n", tuple(quoted)


class _Texts:
    """A store's documents' text, each read once."""

    def __init__(self, store) -> None:
        self.store, self.texts = store, {}

    def text(self, doc_id: str) -> str:
        if doc_id not in self.texts:
            self.texts[doc_id] = self.store.text(doc_id)
        return self.texts[doc_id]


# -- the cache -----------------------------------------------------------------------------------

def _json(obj) -> bytes:
    return (json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n").encode("utf-8")


def _walk() -> tuple:
    """(damping, predicate weights, default weight, unit kinds) of the summaries' walk: read
    once per computation (`_compute`), not once per community."""
    cfg = _ppr_config()
    return cfg.damping, cfg.all_weights(), cfg.default_weight, _unit_kinds()


def _ppr_config():
    """The PPR parameters of the `related` tool (`config/graph/ppr.json`, read at call time
    from `ppr.PPR_PATH`)."""
    from adr_store.graph import ppr as ppr_mod

    return ppr_mod.load_ppr_config(ppr_mod.PPR_PATH)


def settings() -> dict:
    """Everything that shapes the communities and their summaries besides the view: the
    format, Louvain's seed, resolution and excluded predicates, the summary bounds, the unit
    kinds and the PPR parameters."""
    cfg = _ppr_config()
    return {"format": FORMAT, "seed": SEED, "resolution": RESOLUTION,
            "excluded": list(EXCLUDED), "top_nodes": TOP_NODES, "title_nodes": TITLE_NODES,
            "summary_tokens": SUMMARY_TOKENS, "excerpt_tokens": EXCERPT_TOKENS,
            "min_excerpt": MIN_EXCERPT, "label_max": LABEL_MAX,
            "unit_kinds": sorted(_unit_kinds()),
            "ppr": {"damping": cfg.damping, "weights": cfg.all_weights()}}


def settings_key(values: dict) -> str:
    """The SHA-256 of the canonical JSON of `settings()`."""
    return hashlib.sha256(_json(values)).hexdigest()


@contextlib.contextmanager
def cache_root(root: Path) -> Iterator[None]:
    """Within the block, cache files go under `root` instead of each store's
    `graph/communities/` (the probes' scratch directory: they never write the store)."""
    global _ROOT
    before, _ROOT = _ROOT, Path(root)
    try:
        yield
    finally:
        _ROOT = before


def cache_path(store_path: Path, graph_id: str, key: str, settings_hex: str,
               scope: str = "corpus") -> Path:
    """`<root>/<graph id>/<view key>/<settings key>/<scope>.json`; the root is the store's
    `graph/communities/` unless `cache_root` or `$ADR_COMMUNITIES_ROOT` names another."""
    from adr_store.graph.overlay import GRAPH_DIR

    root = _ROOT or (Path(os.environ[ROOT_ENV]) if os.environ.get(ROOT_ENV) else
                     Path(store_path) / GRAPH_DIR / COMMUNITIES_DIR)
    return root / graph_id / key / settings_hex / f"{scope}.json"


def _header(graph_id: str, key: str, scope: str) -> dict:
    values = settings()
    return {"graph": graph_id, "view_key": key, "scope": scope,
            "settings_key": settings_key(values), **values}


def _shown(path: Path) -> str:
    """A cache file as an error names it: relative to the store (`graph/communities/<graph
    id>/<view key>/<settings key>/<scope>.json`), never an absolute path a tool caller could
    read."""
    from adr_store.graph.overlay import GRAPH_DIR

    return "/".join((GRAPH_DIR, COMMUNITIES_DIR, *path.parts[-4:]))


def _read(path: Path, header: dict) -> list[Community]:
    try:
        data = json.loads(path.read_bytes())
        got = {k: data[k] for k in header}
        comms = [Community(c["cid"], tuple(c["nodes"]), c["summary"],
                           tuple(EvidenceRef.model_validate(r) for r in c["quoted"]))
                 for c in data["communities"]]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise GraphError(f"{_shown(path)}: not a community file ({e}); it is not replaced"
                         ) from e
    if got != header:
        bad = sorted(k for k in header if got[k] != header[k])
        raise GraphError(f"{_shown(path)}: its recorded {', '.join(bad)} do not match its "
                         f"place; it is damaged and not replaced (remove it to compute it again)")
    return comms


def _compute(store_path: Path, view: GraphView) -> list[Community]:
    from adr_store.graph.overlay import load_graph_manifest
    from adr_store.store import Store

    snapshot = load_graph_manifest(store_path, view.graph_id).snapshot
    texts = _Texts(Store.open(store_path, snapshot))
    out = []
    walk = _walk()
    for i, nodes in enumerate(groups(view), 1):
        summary, quoted = summarize(view, nodes, texts, walk)
        out.append(Community(f"c{i:04d}", nodes, summary, quoted))
    return out


def communities(store_path: Path, view: GraphView, view_key: str, scope: str = "corpus"
                ) -> list[Community]:
    """The communities of `view` with their summaries (module docstring), read from the cache
    file of (graph id, `view_key`, `scope`) or computed and written there once. ValueError for
    a scope other than `corpus`; GraphError for a cache file that is damaged or was made under
    other parameters."""
    from adr_store.store import write_atomic

    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}, got {scope!r}")
    header = _header(view.graph_id, view_key, scope)
    path = cache_path(store_path, view.graph_id, view_key, header["settings_key"], scope)
    key = str(path.resolve())
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return list(_CACHE[key])
    if path.exists():
        comms = _read(path, header)
    else:
        comms = _compute(store_path, view)
        data = _json({**header, "communities": [
            {"cid": c.cid, "nodes": list(c.nodes), "summary": c.summary,
             "quoted": [r.model_dump() for r in c.quoted]} for c in comms]})
        if path.exists():                       # written meanwhile: read, never rewritten
            comms = _read(path, header)
        else:
            write_atomic(path, data)
    with _LOCK:
        _CACHE[key] = comms
        while len(_CACHE) > COMMUNITY_CACHE:
            _CACHE.popitem(last=False)
    return list(comms)


# -- seeding -------------------------------------------------------------------------------------

def seeded(view: GraphView, seeds: Mapping[str, float], comms: list[Community], n: int = 2
           ) -> list[Community]:
    """The `n` communities with the most seed mass (module docstring)."""
    mass = []
    for c in comms:
        m = sum(float(seeds[x]) for x in c.nodes if x in seeds and x in view.nodes)
        if m > 0:
            mass.append((-m, c.cid, c))
    return [c for _, _, c in sorted(mass, key=lambda x: (x[0], x[1]))[:max(n, 0)]]
