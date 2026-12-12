"""Personalized PageRank over a visible subgraph (Phase 5 spec §7, constraint 3, P11; Task 4):
a fixed 30 iterations over adjacency in id order, edges undirected and weighted per predicate
from `config/graph/ppr.json`, the mass of nodes without edges returned to the seeds; results
sorted by (-score, node id) and bit-identical across runs and processes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from adr_store.graph import ppr as ppr_mod
from adr_store.graph.model import Edge, EvidenceRef, Node, edge_id
from adr_store.graph.ppr import ITERATIONS, load_ppr_config, ppr
from adr_store.graph.view import view_of

REPO = Path(__file__).parents[2]
D = "d" * 64


def _node(nid: str, kind: str = "section") -> Node:
    return Node(node_id=nid, kind=kind, labels=(nid,), evidence=(EvidenceRef(doc_id=D, start=0,
                                                                              end=1),))


def _edge(pred: str, src: str, dst: str, k: int = 0) -> Edge:
    evidence = (EvidenceRef(doc_id=D, start=k, end=k + 1),)
    return Edge(edge_id=edge_id(pred, src, dst, evidence), predicate=pred, src=src, dst=dst,
                evidence=evidence, valid_from=date(2025, 1, 1), valid_to=None,
                valid_reason="envelope", recorded_from=1)


def tiny_graph():
    """a - b (contains, 0.5), a - c (cites, 1.0), c - d (cites), b - e (has_unit), f alone."""
    nodes = [_node(x) for x in "abcdef"]
    edges = [_edge("contains", "a", "b"), _edge("cites", "a", "c", 1), _edge("cites", "c", "d", 2),
             _edge("has_unit", "b", "e", 3)]
    return nodes, edges


@pytest.fixture
def tiny_view():
    return view_of("tiny", *tiny_graph())


WEIGHTS = {"contains": 0.5, "near_duplicate_of": 0.5}


def test_ppr_config_is_the_spec_default():
    cfg = load_ppr_config()
    assert cfg.damping == 0.65 and cfg.default_weight == 1.0
    assert cfg.weights == {"contains": 0.5, "near_duplicate_of": 0.5}
    assert cfg.weight("cites") == 1.0 and cfg.weight("contains") == 0.5
    assert ITERATIONS == 30


def test_ppr_is_bit_identical_across_runs_and_sorted(tiny_view):
    runs = [ppr(tiny_view, {"a": 1.0, "d": 0.5}, damping=0.65, weights=WEIGHTS)
            for _ in range(3)]
    assert runs[0] == runs[1] == runs[2]
    assert runs[0] == sorted(runs[0], key=lambda x: (-x[1], x[0]))
    # another process (another hash seed) gives the same floats, bit for bit
    code = ("import json\nfrom tests.store.test_graph_ppr import tiny_graph, WEIGHTS\n"
            "from adr_store.graph.view import view_of\nfrom adr_store.graph.ppr import ppr\n"
            "r = ppr(view_of('tiny', *tiny_graph()), {'a': 1.0, 'd': 0.5}, damping=0.65, "
            "weights=WEIGHTS)\nprint(json.dumps([[n, s.hex()] for n, s in r]))\n")
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(REPO)}
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env=env, cwd=REPO, check=True).stdout
        assert json.loads(out) == [[n, s.hex()] for n, s in runs[0]]


def test_ppr_mass_sums_to_one_and_respects_weights(tiny_view):
    r = dict(ppr(tiny_view, {"a": 1.0}, damping=0.65, weights=WEIGHTS))
    assert abs(sum(r.values()) - 1.0) < 1e-12
    assert r["c"] > r["b"]               # cites weighs 1.0, contains 0.5
    assert "f" not in r                  # unreachable from the seeds: no mass
    even = dict(ppr(tiny_view, {"a": 1.0}, damping=0.65, weights={}))
    assert even["c"] == pytest.approx(even["b"])
    # a node with no edges keeps its seed mass (it returns to the seeds)
    alone = ppr(tiny_view, {"f": 1.0}, damping=0.65, weights=WEIGHTS)
    assert [n for n, _ in alone] == ["f"] and alone[0][1] == pytest.approx(1.0)


def test_ppr_runs_exactly_thirty_iterations(tiny_view):
    """Equal (to rounding) to a plain re-implementation stopped after `ITERATIONS` steps, and
    not to one stopped earlier."""
    nodes, edges = tiny_graph()
    ids = sorted(n.node_id for n in nodes)
    adj: dict[str, dict[str, float]] = {i: {} for i in ids}
    for e in edges:
        w = WEIGHTS.get(e.predicate, 1.0)
        adj[e.src][e.dst] = adj[e.src].get(e.dst, 0.0) + w
        adj[e.dst][e.src] = adj[e.dst].get(e.src, 0.0) + w
    seeds = {"a": 2 / 3, "d": 1 / 3}

    def run(n: int) -> dict[str, float]:
        p = {i: seeds.get(i, 0.0) for i in ids}
        for _ in range(n):
            nxt = {i: (1 - 0.65) * seeds.get(i, 0.0) for i in ids}
            for u in ids:
                total = sum(adj[u].values())
                if total == 0:
                    for s, w in seeds.items():
                        nxt[s] += 0.65 * p[u] * w
                    continue
                for v, w in adj[u].items():
                    nxt[v] += 0.65 * p[u] * w / total
            p = nxt
        return p

    got = dict(ppr(tiny_view, {"a": 1.0, "d": 0.5}, damping=0.65, weights=WEIGHTS))
    want = run(ITERATIONS)
    assert all(got.get(i, 0.0) == pytest.approx(want[i], abs=1e-15) for i in ids)
    assert any(abs(got.get(i, 0.0) - run(ITERATIONS - 1)[i]) > 1e-9 for i in ids)


def test_ppr_ignores_seeds_outside_the_view_and_bad_arguments(tiny_view):
    assert ppr(tiny_view, {"zz": 1.0}, damping=0.65, weights=WEIGHTS) == []
    assert ppr(tiny_view, {}, damping=0.65, weights=WEIGHTS) == []
    assert ppr(tiny_view, {"a": 1.0, "zz": 5.0}, damping=0.65, weights=WEIGHTS) == ppr(
        tiny_view, {"a": 1.0}, damping=0.65, weights=WEIGHTS)
    for bad in ({"a": -1.0}, {"a": float("nan")}):
        with pytest.raises(ValueError):
            ppr(tiny_view, bad, damping=0.65, weights=WEIGHTS)
    with pytest.raises(ValueError):
        ppr(tiny_view, {"a": 1.0}, damping=1.5, weights=WEIGHTS)


def test_ppr_config_refuses_a_bad_file(tmp_path):
    good = json.loads(ppr_mod.PPR_PATH.read_text(encoding="utf-8"))
    for change in ({"damping": 2}, {"weights": {"cites": -1}}, {"weights": {"nope": 1}},
                   {"k_seed": 0}, {"extra": 1}):
        p = tmp_path / "ppr.json"
        p.write_text(json.dumps({**good, **change}), encoding="utf-8")
        with pytest.raises(ValueError):
            load_ppr_config(p)


def test_adjacency_cache_changes_no_float(tiny_view, monkeypatch):
    """The adjacency kept per (view, weights) gives the walk of a fresh build, bit for bit,
    for other weights and other views alike (Task 6: the harness walks one view many times)."""
    other = {"contains": 2.0}
    first = ppr(tiny_view, {"a": 1.0}, damping=0.65, weights=WEIGHTS)
    swapped = ppr(tiny_view, {"a": 1.0}, damping=0.65, weights=other)
    assert swapped != first
    again = view_of("tiny", *tiny_graph())        # an equal view, another object
    assert ppr(again, {"a": 1.0}, damping=0.65, weights=WEIGHTS) == first
    assert ppr(tiny_view, {"a": 1.0}, damping=0.65, weights=WEIGHTS) == first
    monkeypatch.setattr(ppr_mod, "ADJ_CACHE", 0)            # nothing kept: built every time
    ppr_mod._ADJ.clear()
    assert ppr(tiny_view, {"a": 1.0}, damping=0.65, weights=WEIGHTS) == first
    assert ppr(tiny_view, {"a": 1.0}, damping=0.65, weights=other) == swapped
    assert not ppr_mod._ADJ


def test_an_unlisted_predicate_weighs_the_configured_default(tiny_view, monkeypatch):
    """A predicate the weights leave out weighs `default_weight` (given, else ppr.json's),
    not a fixed 1.0."""
    cut = dict(ppr(tiny_view, {"a": 1.0}, damping=0.65, weights={"contains": 0.5},
                   default_weight=0.0))
    assert set(cut) == {"a", "b"}                   # cites and has_unit weigh 0: no walk
    listed = dict(ppr(tiny_view, {"a": 1.0}, damping=0.65,
                      weights={"contains": 0.5, "cites": 0.0, "has_unit": 0.0}))
    assert cut == listed
    cfg = ppr_mod.load_ppr_config()
    monkeypatch.setattr(ppr_mod, "load_ppr_config",
                        lambda *a, **kw: ppr_mod.PprConfig(damping=cfg.damping,
                                                           default_weight=0.0))
    assert dict(ppr(tiny_view, {"a": 1.0}, damping=0.65, weights={"contains": 0.5})) == cut
