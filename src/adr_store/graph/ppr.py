"""Personalized PageRank over a visible subgraph (Phase 5 spec §7, constraint 3, ruling P11).

`ppr(view, seeds, damping=d, weights=w)`: the walk treats every edge of the view as undirected,
weighted by its predicate (`w`; a predicate it does not list weighs `default_weight`, by default
`ppr.json`'s; parallel edges add up; self-loops and edges of
weight 0 are left out). Each step a walker follows an edge with probability `d`, in proportion
to the edge weights at its node, and jumps back to the seeds (the seed weights normalised to sum
1) otherwise; the mass of a node without edges goes back to the seeds, so the mass always sums
to 1. It starts from the seed distribution and runs exactly `ITERATIONS` steps (no convergence
test), over nodes in id order with NumPy arrays built in that order (`numpy.bincount`
accumulates in input order), so the floats are the same in every run and process. Returns the
nodes with mass, sorted by (-score, node id). The adjacency arrays of the last `ADJ_CACHE`
(view, weights) pairs are kept (`_adjacency`), so many walks over one view build them once.

`config/graph/ppr.json` holds the parameters (`load_ppr_config`): `damping` (0.65), the
per-predicate `weights` (`contains` and `near_duplicate_of` 0.5) over `default_weight` (1.0),
and the seed weights of `related`: `w_lex` for lexicon nodes, `w_dense` times the
max-normalised score for the section nodes of the top `k_seed` chunks of a search. The
`p5-ppr` harness system takes `damping`, `w_lex`, `w_dense` and `k_seed` from its dev-tuned
`config/graph/tuning.json` (`adr_eval.phase5`) and the predicate weights from here.
"""

from __future__ import annotations

import json
import math
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from adr_eval.corpora import REPO_ROOT
from adr_store.graph.model import load_predicates
from adr_store.graph.view import GraphView

ITERATIONS = 30
ADJ_CACHE = 8
_ADJ: OrderedDict[tuple, tuple] = OrderedDict()
_ADJ_LOCK = threading.Lock()
PPR_PATH = REPO_ROOT / "config" / "graph" / "ppr.json"
_KEYS = ("damping", "default_weight", "weights", "w_lex", "w_dense", "k_seed")


@dataclass(frozen=True)
class PprConfig:
    damping: float
    default_weight: float
    weights: dict[str, float] = field(default_factory=dict)
    w_lex: float = 1.0
    w_dense: float = 1.0
    k_seed: int = 5

    def weight(self, predicate: str) -> float:
        return self.weights.get(predicate, self.default_weight)

    def all_weights(self) -> dict[str, float]:
        """Every predicate of the vocabulary with its weight."""
        return {p: self.weight(p) for p in sorted(load_predicates())}


def _number(v: object, name: str, *, lo: float = 0.0, hi: float = math.inf) -> float:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) \
            or not lo <= v <= hi:
        raise ValueError(f"{name} must be a number from {lo} to {hi}, got {v!r}")
    return float(v)


def load_ppr_config(path: Path = PPR_PATH) -> PprConfig:
    """The PPR parameters, checked (ValueError naming the first problem)."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"{path}: not readable JSON: {e}") from e
    if not isinstance(raw, dict) or sorted(raw) != sorted(_KEYS):
        raise ValueError(f"{path}: expected exactly the keys {', '.join(_KEYS)}")
    known = load_predicates()
    weights = raw["weights"]
    if not isinstance(weights, dict) or (bad := sorted(set(weights) - set(known))):
        raise ValueError(f"{path}: weights must map predicates of the vocabulary to numbers"
                         + (f"; unknown: {bad}" if isinstance(weights, dict) else ""))
    k = raw["k_seed"]
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError(f"{path}: k_seed must be a positive integer, got {k!r}")
    return PprConfig(damping=_number(raw["damping"], "damping", hi=1.0),
                     default_weight=_number(raw["default_weight"], "default_weight"),
                     weights={p: _number(w, f"weight of {p}") for p, w in sorted(
                         weights.items())},
                     w_lex=_number(raw["w_lex"], "w_lex"),
                     w_dense=_number(raw["w_dense"], "w_dense"), k_seed=k)


def ppr(view: GraphView, seeds: Mapping[str, float], *, damping: float,
        weights: Mapping[str, float], default_weight: float | None = None
        ) -> list[tuple[str, float]]:
    """Personalized PageRank from `seeds` over `view` (module docstring); a predicate
    `weights` does not list weighs `default_weight` (None: `ppr.json`'s). Seeds outside the
    view are ignored; no seed with weight in the view gives []. ValueError for a seed weight
    that is negative or not finite, or a damping outside [0, 1]."""
    d = _number(damping, "damping", hi=1.0)
    for nid, w in seeds.items():
        _number(w, f"seed weight of {nid}")
    dw = (load_ppr_config().default_weight if default_weight is None
          else _number(default_weight, "default_weight"))
    ids, index, frm, to, norm, dangling = _adjacency(view, weights, dw)
    s = np.zeros(len(ids), dtype=np.float64)
    for nid in sorted(seeds):
        if nid in index:
            s[index[nid]] += float(seeds[nid])
    total = float(s.sum())
    if total <= 0.0:
        return []
    s = s / total
    p = s.copy()
    for _ in range(ITERATIONS):
        flow = np.bincount(to, weights=p[frm] * norm, minlength=len(ids))
        p = (1.0 - d) * s + d * flow + (d * float(p[dangling].sum())) * s
    out = [(ids[i], float(p[i])) for i in np.flatnonzero(p > 0.0)]
    return sorted(out, key=lambda x: (-x[1], x[0]))


def _adjacency(view: GraphView, weights: Mapping[str, float], default_weight: float) -> tuple:
    """(node ids in id order, their index, the arrays of the weighted undirected adjacency:
    from, to, normalised weight, which nodes have no edge) of `view` under `weights`. Kept for
    the last `ADJ_CACHE` (view, weights) pairs, by the view object itself, so the walks of
    many seeds over one view (the harness, its tuning) build it once; the arrays are the same
    either way."""
    key = (id(view), tuple(sorted((k, float(v)) for k, v in weights.items())),
           float(default_weight))
    with _ADJ_LOCK:
        hit = _ADJ.get(key)
        if hit is not None and hit[0] is view:
            _ADJ.move_to_end(key)
            return hit[1]
    ids = sorted(view.nodes)
    index = {nid: i for i, nid in enumerate(ids)}
    pairs: list[tuple[int, int, float]] = []
    for src in sorted(view.out):
        for e in view.out[src]:
            w = float(weights.get(e.predicate, default_weight))
            if e.src == e.dst or w <= 0.0:
                continue
            i, j = index[e.src], index[e.dst]
            pairs.append((i, j, w))
            pairs.append((j, i, w))
    pairs.sort(key=lambda x: (x[0], x[1]))      # stable: parallel edges keep their order
    frm = np.array([a for a, _, _ in pairs], dtype=np.int64)
    to = np.array([b for _, b, _ in pairs], dtype=np.int64)
    w = np.array([c for _, _, c in pairs], dtype=np.float64)
    deg = np.bincount(frm, weights=w, minlength=len(ids))
    dangling = deg == 0.0
    norm = w / deg[frm] if len(pairs) else w
    out = (ids, index, frm, to, norm, dangling)
    with _ADJ_LOCK:
        _ADJ[key] = (view, out)
        while len(_ADJ) > ADJ_CACHE:
            _ADJ.popitem(last=False)
    return out
