"""The Phase 5 retrieval harness (spec §7, §14, P11, constraint 3; Task 6): the `p5-ppr` system
(seeds from the question's lexicon matches and `p2-default`'s top chunks, Personalized PageRank
on the auditor's visible subgraph, sections mapped to their chunks and units to their text, cut
at 2,000 tokens), the metrics per golden set, determinism, and the dev-only tuning.

The store is `graph_fixtures.make_gov_graph_store` (per-document access, a lexical index, the
dedup overlay of its chunks, the graph at graph/HEAD) placed where the harness finds the gov p2
store. `p2-default` is a `systems.P2System` over it (the real `systems.build` needs the gov
corpus, so it is monkeypatched as in the Phase 4 harness tests). The graph golden sets and the
gov v0.2 items are small synthetic files under `tmp_path`. Nothing calls a model or reads
`.cache/`."""

from __future__ import annotations

import json
import statistics
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from adr_eval import phase4, phase5, runner, systems
from adr_eval.cli import main as eval_main
from adr_eval.golden import units as gu
from adr_eval.golden.units import RuleItem, write_items
from adr_eval.models import Evidence, Provenance
from adr_eval.phase4 import Piece, budget_cut, n_tokens, rule_recall
from adr_eval.scoring.retrieval_metrics import ndcg_at_k, recall_at_k
from adr_store import tools
from adr_store import tools_graph as tg
from adr_store.applicability import Filters
from adr_store.graph.ppr import load_ppr_config
from adr_store.units.ecfr import provisions
from tests.store.graph_fixtures import DOC_117_NEW, DOC_FR1, make_gov_graph_store
from tests.store.tables_fixtures import T0

NOW = T0 + timedelta(minutes=1)
AUDITOR = "user:auditor"
PROV = Provenance(model="stub", prompt_hash="0" * 64, seed=20261121,
                  created=datetime(2026, 6, 26, tzinfo=UTC))


# -- fixtures --------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def graph_store(tmp_path_factory):
    root = tmp_path_factory.mktemp("p5") / "p2"
    store = make_gov_graph_store(root / "gov")
    return store, root


def fake_build(path: Path):
    def build(name, corpus, loaded, items, groups, config, **kw):
        assert name == "p2-default"
        t = tools.Tools(path)
        caller = config.get("p2_caller")
        searcher = tools.Tools(path, acl=True, caller=caller, clock=lambda: NOW)
        phase1 = SimpleNamespace(w=None, store_path=path,
                                 run_config=lambda: {"system": "p1-struct-bc"})
        return systems.P2System(name, systems.P2Spec(Filters(), as_of=True, dedup=True), t,
                                phase1, "built", None, None, [], caller=caller,
                                searcher=searcher)

    return build


def prov(store, ref: str, doc: str = DOC_117_NEW):
    return next(p for p in provisions(store, doc) if p.provision_id == ref)


def ev(p) -> Evidence:
    return Evidence(doc_id=p.doc_id, char_start=p.start, char_end=p.end, quote=p.text)


def graph_item(n: int, question: str, gold: list[Evidence], split: str = "test") -> dict:
    """A gov-graph item as Task 10 writes it (`golden.graph.GraphItem`)."""
    return {"item_id": f"gov-graph-{n:03d}", "corpus": "gov", "template": "cites_out",
            "params": {"n": n}, "question": question, "answer_type": "provision",
            "gold_ids": [f"g{n}"], "gold_evidence": [e.model_dump(mode="json") for e in gold],
            "as_of": None, "split": split, "prompt_version": "graph_question@1"}


def graph_items(store) -> list[dict]:
    a, b = prov(store, "33 CFR 117.821(a)"), prov(store, "33 CFR 117.821(b)")
    c, d = prov(store, "33 CFR 117.31(a)"), prov(store, "33 CFR 117.40(a)")
    return [
        graph_item(1, "Which drawbridge on the Smith River need not open on weekday mornings?",
                   [ev(a)]),
        graph_item(2, "How much notice does the Smith River Railroad Bridge need?", [ev(b)]),
        graph_item(3, "What must a drawtender do for an emergency vehicle?", [ev(c), ev(d)]),
        graph_item(4, "When may the District Commander authorize advance notice?", [ev(d)],
                   split="dev"),
        graph_item(5, "Which Smith River drawbridge opens on signal?", [ev(b)], split="dev"),
        {**graph_item(6, "unphrased", [ev(a)], split="dev"), "question": None},
    ]


def write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows),
                    encoding="utf-8")
    return path


def v02_item(n: int, question: str, evidence: list[Evidence], split: str = "test",
             qtype: str = "factoid") -> dict:
    return {"id": f"gov-factoid-{n:03d}", "corpus": "gov", "snapshot": "0" * 64, "qtype": qtype,
            "question": question, "as_of": None,
            "answer": {"kind": "text", "value": "x", "accepted_variants": []},
            "evidence": [e.model_dump(mode="json") for e in evidence],
            "gold_query": {"store": "raw", "op": "lookup"}, "rarity": None, "split": split,
            "provenance": PROV.model_dump(mode="json"), "checks": {},
            "status": "auto_verified"}


def rule_items(store) -> list[RuleItem]:
    def item(n, ref, question, split="test"):
        p = prov(store, ref)
        return RuleItem(id=f"gov-rules-{n:03d}", corpus="gov-rules", snapshot=store.snapshot_id,
                        part=p.part, question=question, as_of=None, gold_rules=[ref],
                        closure_rules=[], closure_evidence=[], evidence=[ev(p)], split=split,
                        provenance=PROV, status="auto_verified")

    return [item(1, "33 CFR 117.821(b)", "How much notice does the Smith River Railroad Bridge "
                 "need before it opens on signal?"),
            item(2, "33 CFR 117.31(a)", "What must a drawtender do for an emergency vehicle?"),
            item(3, "33 CFR 117.40(a)", "Who may authorize advance notice?", split="dev")]


@pytest.fixture
def p5(graph_store, tmp_path, monkeypatch):
    """(store, config, out): the graph store as the gov p2 store, the synthetic gov-graph and
    gov v0.2 items and gov-rules items written, `systems.build` giving a `P2System` over it."""
    store, root = graph_store
    monkeypatch.setattr(phase4, "CLOCK", lambda: NOW)
    monkeypatch.setattr(phase4, "_v01", lambda corpus, **kw: (None, [], {}))
    monkeypatch.setattr(systems, "build", fake_build(store.path))
    dirs = {"gov-graph": tmp_path / "golden" / "gov-graph" / "v0.1",
            "research-graph": tmp_path / "golden" / "research-graph" / "v0.1"}
    monkeypatch.setattr(phase5, "GRAPH_DIRS", dirs)
    write_jsonl(dirs["gov-graph"] / "items.jsonl", graph_items(store))
    a, b = ev(prov(store, "33 CFR 117.821(a)")), ev(prov(store, "33 CFR 117.31(a)"))
    v02 = write_jsonl(tmp_path / "golden" / "gov" / "v0.2" / "items.jsonl", [
        v02_item(1, "Which Smith River drawbridge need not open on weekday mornings?", [a]),
        v02_item(2, "What must a drawtender do for an emergency vehicle?", [b]),
        v02_item(3, "Is there a rule about unicorns?", [], qtype="insufficient"),
        v02_item(4, "Which drawbridge opens on signal?", [a], split="dev")])
    monkeypatch.setattr(phase5, "V02_PATH", v02)
    write_items(gu.RULES_DIR, rule_items(store), [])
    cfg = {"p2_store_dir": str(root), "p2_caller": AUDITOR}
    return store, cfg, tmp_path / "runs"


def run_data(path: Path) -> dict:
    return json.loads((Path(path) / "p5.json").read_text(encoding="utf-8"))


# -- the p5-ppr system ----------------------------------------------------------------------------

def test_ppr_system_ranks_sections_and_cuts_at_budget(p5):
    store, cfg, _ = p5
    system = phase5.build_system5("p5-ppr", "gov", cfg)
    assert system.params == phase5.load_tuning("gov") == phase5.DEFAULT_PARAMS
    item = next(i for i in phase5.load_items("gov-graph") if i.id == "gov-graph-001")
    view = system.view(item)
    chunks = system.base.base.chunks
    # seeds: the question's lexicon matches (w_lex) and the sections of p2-default's top chunks
    seeds = system.seeds(item)
    smith = next(i for i, n in view.nodes.items() if n.kind == "waterway")
    assert seeds[smith] >= system.params["w_lex"]
    top = system.p2_hits(item)[:system.params["k_seed"]]
    assert top and [c for c, _ in top] == [it[0].source for it in system.base.ranked(item)][
        :system.params["k_seed"]]                       # p2-default's own ranking, deduped
    secs = tg.sections_by_doc(view)
    for cid, _ in top:
        c = chunks[cid]
        assert tg.section_of(view, c.doc_id, c.char_start, c.char_end, secs) in seeds
    # rank: section and unit nodes by PPR mass, ties by id
    nodes = system.nodes(item)
    assert nodes and {view.nodes[i].kind for i, _ in nodes} <= set(tg.RELATED_KINDS)
    assert nodes == sorted(nodes, key=lambda x: (-x[1], x[0]))
    by_node = system.ranked_nodes(item)
    ranked = system.ranked(item)
    assert ranked == [pieces for _, pieces in by_node] and all(ranked)
    order = [i for i, _ in nodes]
    assert [order.index(i) for i, _ in by_node] == sorted(order.index(i) for i, _ in by_node)
    seen: dict[str, list[tuple[int, int]]] = {}
    for nid, pieces in by_node:
        n = view.nodes[nid]
        for p in pieces:
            if n.kind == "section":            # a section's chunks (or their untaken parts)
                c = chunks[p.source]
                assert c.doc_id == n.attrs["doc_id"]
                assert n.attrs["start"] <= c.char_start < n.attrs["end"]
                assert c.char_start <= p.char_start and p.char_end <= c.char_end
            else:                              # a unit's text: its visible evidence spans
                assert any(r.doc_id == p.doc_id and r.start <= p.char_start
                           and p.char_end <= r.end for r in n.evidence)
            assert p.text == store.text(p.doc_id)[p.char_start:p.char_end]
            # no character is given twice: pieces never overlap
            assert not any(a < p.char_end and p.char_start < b
                           for a, b in seen.get(p.doc_id, ()))
            seen.setdefault(p.doc_id, []).append((p.char_start, p.char_end))
    assert {view.nodes[i].kind for i, _ in by_node} >= {"section"}
    # the cut: at most the budget, the crossing piece shortened
    pieces = [p for it in ranked for p in it]
    small = replace(system, budget=40, depth=1)
    short = small.ranked(item)
    assert sum(n_tokens(p.text) for it in short[:-1] for p in it) < 40
    assert [p for it in short for p in it] == pieces[:len([p for it in short for p in it])]
    m = phase5.score_item("gov-graph", item, ranked)
    assert m["tokens"] == sum(n_tokens(p.text) for p in budget_cut(pieces, 2000)) <= 2000
    assert m["recall"] == rule_recall(budget_cut(pieces, 2000), list(item.gold))
    assert m["recall"] == 1.0
    cfg_run = system.run_config()
    assert cfg_run["params"] == system.params and cfg_run["iterations"] == 30
    assert cfg_run["predicate_weights"] == phase5.predicate_weights(0.5) == \
        load_ppr_config().all_weights()                 # structural 0.5: ppr.json's weights
    assert cfg_run["fixed"] == {"w_dense": 1.0}
    assert cfg_run["graph"] == system.graph.graph_id and cfg_run["caller"] == AUDITOR


def test_ppr_seeds_and_ranking_agree_with_related(p5):
    """The system and `related(text=)` seed the same way, on the same view: with the PPR
    configuration's parameters their top nodes and seeds are equal."""
    store, cfg, _ = p5
    ppr_cfg = load_ppr_config()
    structural = ppr_cfg.weights["contains"]
    assert ppr_cfg.all_weights() == phase5.predicate_weights(structural)
    params = {"w_lex": ppr_cfg.w_lex, "w_dense": ppr_cfg.w_dense, "k_seed": ppr_cfg.k_seed,
              "damping": ppr_cfg.damping, "structural": structural}
    system = phase5.build_system5("p5-ppr", "gov", {**cfg, "ppr_params": params})
    t = tools.Tools(store.path, acl=True, caller=AUDITOR, clock=lambda: NOW)
    for item in phase5.load_items("gov-graph"):
        res = t.related(text=item.question, k=tg.RELATED_MAX)
        assert [{"node_id": i, "weight": w} for i, w in sorted(system.seeds(item).items())
                ] == res.seeds, item.id
        assert [i for i, _ in system.nodes(item)][:tg.RELATED_MAX] == [
            n.node_id for n in res.nodes], item.id


def test_p5_ppr_sees_only_the_callers_view(p5):
    """Seeds and ranked text come only from the caller's visible documents (P8)."""
    store, cfg, _ = p5
    item = phase5.P5Item("x", "Drawbridge Operation Regulation; Smith River, NC", None, "test")
    full = phase5.build_system5("p5-ppr", "gov", cfg)
    assert any(i.startswith("fr_document:2025-20001") for i in full.seeds(item))
    hidden = phase5.build_system5("p5-ppr", "gov", {**cfg, "p2_caller": "user:acme-1"})
    seeds = hidden.seeds(item)
    assert seeds and not any(i.startswith("fr_document:2025-20001") for i in seeds)
    docs = {p.doc_id for it in hidden.ranked(item) for p in it}
    assert docs and DOC_FR1 not in docs


def test_uncovered_parts_of_a_span():
    assert phase5.uncovered(10, 20, []) == [(10, 20)]
    assert phase5.uncovered(10, 20, [(0, 30)]) == []                   # held: skipped
    assert phase5.uncovered(10, 20, [(15, 30)]) == [(10, 15)]          # overlap: trimmed
    assert phase5.uncovered(10, 20, [(12, 14), (0, 11), (16, 18)]) == [(11, 12), (14, 16),
                                                                         (18, 20)]
    assert phase5.uncovered(10, 20, [(20, 30), (0, 10)]) == [(10, 20)]  # adjacent: untouched


def test_covered_equals_uncovered_over_every_span_given():
    """`Covered` (p5-ppr's spans given in a document, kept as their union) answers exactly
    what `uncovered` answers over the list of every non-empty span added, in any order."""
    import random

    rng = random.Random(20261216)
    for _ in range(300):
        cov, taken = phase5.Covered(), []
        for _ in range(rng.randrange(0, 40)):
            a = rng.randrange(0, 200)
            b = a + rng.randrange(1, 30)       # a piece holds at least one character
            start = rng.randrange(0, 200)
            end = start + rng.randrange(0, 40)
            assert cov.uncovered(start, end) == phase5.uncovered(start, end, taken)
            cov.add(a, b)
            taken.append((a, b))
        assert all(x < y for x, y in zip(cov.ends, cov.starts[1:], strict=False))  # disjoint
        assert all(a < b for a, b in zip(cov.starts, cov.ends, strict=True))


def test_partial_overlaps_are_trimmed_not_counted_twice(p5, monkeypatch):
    """A piece overlapping one already given keeps only its untaken parts (the verbatim
    slices), so the tokens at the cut never count a character twice."""
    store, cfg, _ = p5
    system = phase5.build_system5("p5-ppr", "gov", cfg)
    item = next(i for i in phase5.load_items("gov-graph") if i.id == "gov-graph-002")
    real = phase5.PprSystem._pieces
    doc = DOC_117_NEW
    text = store.text(doc)

    calls: list[int] = []

    def pieces(self, node):   # node k also offers [100 + 20k, 160 + 20k): each overlaps the last
        a = 100 + 20 * len(calls)
        calls.append(a)
        return [*real(self, node), Piece(doc, a, a + 60, text[a:a + 60], node.node_id)]

    monkeypatch.setattr(phase5.PprSystem, "_pieces", pieces)
    by_node = system.ranked_nodes(item)
    out = [p for _, ps in by_node for p in ps]
    assert len(calls) >= 3
    spans = sorted((p.char_start, p.char_end) for p in out if p.doc_id == doc)
    assert all(b <= c for (_, b), (c, _) in zip(spans, spans[1:], strict=False))   # disjoint
    # the offered spans after the first are trimmed to their 20 new characters (or taken
    # whole by an earlier chunk or unit)
    offered = [p for p in out if p.source in {n for n, _ in by_node}
               and p.doc_id == doc and 100 <= p.char_start < calls[-1] + 60]
    assert any(p.char_end - p.char_start == 20 for p in offered)
    pieces_all = [p for _, ps in by_node for p in ps]
    m = phase5.score_item("gov-graph", item, [ps for _, ps in by_node])
    assert m["tokens"] == sum(n_tokens(p.text) for p in budget_cut(pieces_all))
    for p in out:
        assert p.text == store.text(p.doc_id)[p.char_start:p.char_end] and n_tokens(p.text)


def test_structural_weight_changes_the_ranking(p5):
    """`structural` weights `contains` (and `near_duplicate_of`): on the fixture, where
    sections reach their units and neighbours through `contains`, it moves the ranking."""
    store, cfg, _ = p5
    system = phase5.build_system5("p5-ppr", "gov", cfg)
    item = next(i for i in phase5.load_items("gov-graph") if i.id == "gov-graph-003")
    view = system.view(item)
    assert any(e.predicate == "contains" for es in view.out.values() for e in es)
    low = system.with_params({**system.params, "structural": 0.25})
    high = system.with_params({**system.params, "structural": 1.0})
    assert low.weights["contains"] == low.weights["near_duplicate_of"] == 0.25
    assert {k: v for k, v in low.weights.items() if k not in phase5.STRUCTURAL} == dict.fromkeys(
        [k for k in low.weights if k not in phase5.STRUCTURAL], 1.0)
    assert [i for i, _ in low.nodes(item)] != [i for i, _ in high.nodes(item)]
    assert low.nodes(item) != high.nodes(item)


# -- runs and metrics ------------------------------------------------------------------------------

def _stable(data: dict) -> dict:
    cfg = {k: v for k, v in data["config"].items()
           if k not in ("run_id", "started", "finished", "wall_clock_s")}
    return {**data, "config": cfg}


def test_p5_run_is_identical_twice(p5):
    store, cfg, out = p5
    a = run_data(phase5.run_p5("gov-graph", "p5-ppr", "test", cfg, out))
    b = run_data(phase5.run_p5("gov-graph", "p5-ppr", "test", cfg, out))
    assert a["config"]["run_id"] != b["config"]["run_id"]
    assert _stable(a) == _stable(b)
    assert a["config"]["n_items"] == 3 and a["config"]["budget"] == 2000
    assert a["config"]["format"] == phase5.FORMAT and a["config"]["kind"] == "evidence"
    rows = {r["item_id"]: r for r in a["rows"]}
    assert set(rows) == {"gov-graph-001", "gov-graph-002", "gov-graph-003"}
    assert all(set(r["metrics"]) == set(phase5.EVIDENCE_METRICS) for r in rows.values())
    assert a["summary"]["pooled"]["n"] == 3
    assert 0 < a["summary"]["pooled"]["recall"] <= 1
    # the unphrased item is not an item of the set
    assert all(i.question for i in phase5.load_items("gov-graph"))


def test_reference_systems_rank_as_in_run_p4(p5):
    """p2-default, p4-units and p4-unit-search give in run_p5 the rankings and metrics
    run_p4 gives them on the same items."""
    store, cfg, out = p5
    for system in ("p2-default", "p4-units", "p4-unit-search"):
        a = phase4.load_run(out / phase4.run_p4("gov-rules", system, "test", cfg, out))
        b = run_data(phase5.run_p5("gov-rules", system, "test", cfg, out))
        ra = {r["item_id"]: r for r in a["rows"]}
        rb = {r["item_id"]: r for r in b["rows"]}
        assert set(ra) == set(rb) == {"gov-rules-001", "gov-rules-002"}
        for i in ra:
            assert ra[i]["ranked"] == rb[i]["ranked"], (system, i)
            assert {k: rb[i]["metrics"][k] for k in ra[i]["metrics"]} == ra[i]["metrics"]
    with pytest.raises(runner.RunError, match="rule and procedure"):
        phase5.run_p5("gov-graph", "p4-units", "test", cfg, out)


def test_gov_v02_metric_counts_any_piece_by_its_spans(p5):
    store, cfg, out = p5
    items = {i.id: i for i in phase5.load_items("gov-v0.2")}
    assert set(items) == {f"gov-factoid-{n:03d}" for n in (1, 2, 3, 4)}
    item = items["gov-factoid-001"]
    g = item.gold[0]
    text = store.text(g.doc_id)
    unit = Piece(g.doc_id, g.char_start + 2, g.char_start + 9,
                 text[g.char_start + 2:g.char_start + 9], "provision:x")      # a unit piece
    chunk = Piece(g.doc_id, 0, 5, text[:5], "chunk-0")                         # elsewhere
    closure = Piece(g.doc_id, g.char_end - 1, g.char_end + 4,
                    text[g.char_end - 1:g.char_end + 4], "33 CFR x")          # a closure piece
    for ranked, want in (([[chunk]], 0.0), ([[chunk], [unit]], 1.0), ([[chunk, closure]], 1.0)):
        m = phase5.score_item("gov-v0.2", item, ranked)
        assert m["recall"] == want, ranked
        pieces = [p for it in ranked for p in it]
        as_chunks = [phase5.as_chunk(p) for p in pieces]
        groups = [list(x) for x in item.groups]
        assert m["recall@10"] == recall_at_k(as_chunks, groups, 10)
        assert m["ndcg@10"] == ndcg_at_k(as_chunks, groups, 10)
        assert m["tokens"] == sum(n_tokens(p.text) for p in budget_cut(pieces))
    # a piece beyond the budget does not count at 2,000 tokens, but does at 10
    filler = Piece(g.doc_id, 0, 0, " ".join(["w"] * 2000), "filler")
    m = phase5.score_item("gov-v0.2", item, [[filler], [unit]])
    assert m["recall"] == 0.0 and m["recall@10"] == 1.0
    # an item without evidence has no evidence metric
    m = phase5.score_item("gov-v0.2", items["gov-factoid-003"], [[chunk]])
    assert m["recall"] is None and m["recall@10"] is None and m["ndcg@10"] is None
    per_span = {**cfg, "v02_groups": "per-span"}
    data = run_data(phase5.run_p5("gov-v0.2", "p5-ppr", "test", per_span, out))
    assert data["config"]["groups"] == "per-span"
    p = data["summary"]["pooled"]
    assert p["n"] == 3 and p["n_defined"]["recall"] == 2
    assert set(phase5.V02_METRICS) <= set(p)
    data = run_data(phase5.run_p5("gov-v0.2", "p4-unit-search", "test", per_span, out))
    assert data["summary"]["pooled"]["n_defined"]["ndcg@10"] == 2
    with pytest.raises(runner.RunError, match="v02_groups"):
        phase5.run_p5("gov-v0.2", "p5-ppr", "test", {**cfg, "v02_groups": "maybe"}, out)


def test_gov_v02_copy_groups_credit_a_copy_at_10(p5, monkeypatch):
    """copy-groups (the default) reads the items of `V02_PATH` and the gov corpus: a span
    whose text recurs in another document (here § 117.31(a), the same in both 33 CFR 117
    versions) has a group of two, and a piece on the copy counts for Recall@10 and nDCG@10,
    not for recall at 2,000 tokens (spans only). The choice is recorded in the run."""
    from tests.store.graph_fixtures import DOC_117_OLD, GOV_DOCS

    store, cfg, out = p5
    loads: list[str] = []

    def load(corpus):
        loads.append(corpus)
        return SimpleNamespace(docs={d.doc_id: d for d, _ in GOV_DOCS})

    monkeypatch.setattr(runner, "load_checked_corpus", load)
    items = {i.id: i for i in phase5.v02_groups(phase5.load_items("gov-v0.2"), "copy-groups")}
    assert loads == ["gov"]
    item = items["gov-factoid-002"]                       # 117.31(a), on the newer version
    (group,) = item.groups
    assert len(group) == 2 and group[0] == item.gold[0] and group[1].doc_id == DOC_117_OLD
    copy = group[1]
    assert store.text(DOC_117_OLD)[copy.char_start:copy.char_end] == \
        store.text(item.gold[0].doc_id)[item.gold[0].char_start:item.gold[0].char_end]
    on_copy = Piece(DOC_117_OLD, copy.char_start, copy.char_end,
                    store.text(DOC_117_OLD)[copy.char_start:copy.char_end], "chunk-old")
    m = phase5.score_item("gov-v0.2", item, [[on_copy]])
    assert m["recall"] == 0.0 and m["recall@10"] == 1.0 and m["ndcg@10"] == 1.0
    per_span = {i.id: i for i in phase5.v02_groups(phase5.load_items("gov-v0.2"), "per-span")}
    m = phase5.score_item("gov-v0.2", per_span[item.id], [[on_copy]])
    assert m["recall@10"] == 0.0 and per_span[item.id].groups == ((item.gold[0],),)
    data = run_data(phase5.run_p5("gov-v0.2", "p4-unit-search", "test", cfg, out))
    assert data["config"]["groups"] == "copy-groups"


def test_missing_graph_golden_skips_with_a_clear_message(p5, tmp_path, monkeypatch, capsys):
    store, cfg, out = p5
    monkeypatch.setattr(phase5, "GRAPH_DIRS", {"gov-graph": tmp_path / "none",
                                               "research-graph": tmp_path / "none2"})
    with pytest.raises(phase5.GoldenMissing, match="adr-eval golden graph --gen"):
        phase5.load_items("research-graph")
    monkeypatch.setattr(runner, "load_config", lambda *a, **kw: cfg)
    assert eval_main(["p5-retrieval", "--golden", "gov-graph", "--system", "p5-ppr",
                      "--out", str(out)]) == 0
    assert "skipped" in capsys.readouterr().out
    assert not out.exists() or not any(out.iterdir())


# -- tuning ----------------------------------------------------------------------------------------

def test_tuning_uses_dev_only_and_flags_grid_edges(p5, monkeypatch, tmp_path):
    store, cfg, _ = p5
    seen: list[tuple[str, tuple]] = []
    real_ranked = phase5.PprSystem.ranked

    def ranked(self, item):
        seen.append((item.id, tuple(sorted(self.params.items()))))
        return real_ranked(self, item)

    monkeypatch.setattr(phase5.PprSystem, "ranked", ranked)
    path = tmp_path / "tuning.json"
    monkeypatch.setattr(phase5, "TUNING_PATH", path)
    report: dict = {}
    entry = phase5.tune_ppr("gov", ("gov-graph", "gov-rules", "gov-procedures"), config=cfg,
                            report=report)
    grid = phase5.PPR_GRID
    n_points = len(grid["damping"]) * len(grid["w_lex"]) * len(grid["k_seed"]) * len(
        grid["structural"])
    dev = {i.id for g in ("gov-graph", "gov-rules") for i in phase5.load_items(g)
           if i.split == "dev"}
    assert dev == {"gov-graph-004", "gov-graph-005", "gov-rules-003"}
    assert {i for i, _ in seen} == dev                    # dev items only
    assert len({p for _, p in seen}) == n_points          # every grid point
    assert list(report["skipped"]) == ["gov-procedures"]
    assert "not found" in report["skipped"]["gov-procedures"]
    assert set(entry) >= {*phase5.PARAMS, "w_dense", "fixed", "edge", "score", "dev",
                          "by_golden", "objective"}
    for k in phase5.PARAMS:
        assert entry[k] in grid[k]
    assert entry["w_dense"] == 1.0 and entry["fixed"] == {"w_dense": 1.0}
    assert entry["edge"] == [k for k in phase5.PARAMS if entry[k] in (grid[k][0], grid[k][-1])]
    assert "w_dense" not in entry["edge"] and "macro mean" in entry["objective"]
    assert set(entry["by_golden"]) == {"gov-graph", "gov-rules"}
    assert entry["score"] == sum(entry["by_golden"].values()) / 2
    assert json.loads(path.read_text(encoding="utf-8"))["gov"] == entry
    assert phase5.load_tuning("gov", path) == {k: entry[k] for k in phase5.DEFAULT_PARAMS}
    assert phase5.load_tuning("research", path) == phase5.DEFAULT_PARAMS


def test_tuning_picks_the_best_mean_and_breaks_ties_to_the_earlier_point(p5, monkeypatch,
                                                                       tmp_path):
    store, cfg, _ = p5
    monkeypatch.setattr(phase5, "TUNING_PATH", tmp_path / "tuning.json")
    monkeypatch.setattr(phase5.PprSystem, "ranked", lambda self, item: [])
    best = {"damping": 0.65, "w_lex": 0.5, "k_seed": 10, "structural": 0.5, "w_dense": 1.0}
    state: dict = {}

    def score(golden, item, ranked, **kw):
        p = state["params"]
        return {"recall": 1.0 if p == best or p == {**best, "structural": 1.0} else 0.5,
                "tokens": 0}

    real_with = phase5.PprSystem.with_params

    def with_params(self, params):
        state["params"] = dict(params)
        return real_with(self, params)

    monkeypatch.setattr(phase5.PprSystem, "with_params", with_params)
    monkeypatch.setattr(phase5, "score_item", score)
    entry = phase5.tune_ppr("gov", ("gov-graph",), config=cfg)
    assert {k: entry[k] for k in best} == best                 # the earlier of the two
    assert entry["edge"] == [] and entry["score"] == 1.0
    # all equal: the first grid point, every parameter at an edge
    monkeypatch.setattr(phase5, "score_item", lambda *a, **kw: {"recall": 0.5, "tokens": 0})
    entry = phase5.tune_ppr("gov", ("gov-graph",), config=cfg)
    assert {k: entry[k] for k in phase5.PARAMS} == {k: v[0] for k, v in
                                                    phase5.PPR_GRID.items()}
    assert entry["edge"] == list(phase5.PARAMS)
    with pytest.raises(runner.RunError, match="no dev items"):
        phase5.tune_ppr("research", ("research-graph",), config=cfg)


def test_tuning_takes_the_macro_mean_of_the_sets(p5, monkeypatch, tmp_path):
    """Each golden set weighs equally: gov-graph has two dev items and gov-rules one, and the
    point the pooled mean would pick (A) loses to the one the macro mean picks (B)."""
    store, cfg, _ = p5
    monkeypatch.setattr(phase5, "TUNING_PATH", tmp_path / "tuning.json")
    monkeypatch.setattr(phase5.PprSystem, "ranked", lambda self, item: [])
    first, second = phase5.grid_points()[:2]
    state: dict = {}
    real_with = phase5.PprSystem.with_params

    def with_params(self, params):
        state["params"] = dict(params)
        return real_with(self, params)

    def score(golden, item, ranked, **kw):
        # A (first): graph 1.0, 1.0; rules 0.0 -> pooled 0.667, macro 0.5
        # B (second): graph 0.4, 0.4; rules 1.0 -> pooled 0.6, macro 0.7
        # every other point: 0.0
        p = state["params"]
        table = {"gov-graph": {0: 1.0, 1: 0.4}, "gov-rules": {0: 0.0, 1: 1.0}}
        which = 0 if p == first else 1 if p == second else None
        return {"recall": 0.0 if which is None else table[golden][which], "tokens": 0}

    monkeypatch.setattr(phase5.PprSystem, "with_params", with_params)
    monkeypatch.setattr(phase5, "score_item", score)
    entry = phase5.tune_ppr("gov", ("gov-graph", "gov-rules"), config=cfg)
    assert {k: entry[k] for k in phase5.PARAMS} == {k: second[k] for k in phase5.PARAMS}
    assert entry["by_golden"] == {"gov-graph": 0.4, "gov-rules": 1.0}
    assert entry["score"] == pytest.approx(0.7) and entry["dev"] == {"gov-graph": 2,
                                                                     "gov-rules": 1}
    with pytest.raises(runner.RunError, match="gov"):
        phase5.tune_ppr("research", ("gov-graph",), config=cfg)


def test_committed_tuning_file_holds_the_frozen_tuned_values():
    """Task 15's freeze (P25): every corpus's entry is tuned on dev items over the fixed grid,
    its values on the grid and its grid-edge values flagged; the defaults stay the code's."""
    real = phase5.REPO_ROOT / "config" / "graph" / "tuning.json"
    data = json.loads(real.read_text(encoding="utf-8"))
    assert phase5.DEFAULT_PARAMS == {"w_lex": 1.0, "w_dense": 1.0, "k_seed": 10,
                                     "damping": 0.65, "structural": 0.5}
    assert phase5.PPR_GRID == {"damping": (0.5, 0.65, 0.8, 0.9),
                               "w_lex": (0.0, 0.25, 0.5, 1.0, 2.0, 4.0),
                               "k_seed": (5, 10, 20), "structural": (0.25, 0.5, 1.0)}
    assert phase5.FIXED == {"w_dense": 1.0} and "w_dense" not in phase5.PARAMS
    points = phase5.grid_points()
    assert len(points) == 216 and points[0] == {
        "damping": 0.5, "w_lex": 0.0, "k_seed": 5, "structural": 0.25, "w_dense": 1.0}
    frozen = {"gov": {"damping": 0.9, "w_lex": 0.5, "k_seed": 20, "structural": 0.25},
              "research": {"damping": 0.5, "w_lex": 0.0, "k_seed": 5, "structural": 0.25},
              "bench": {"damping": 0.5, "w_lex": 0.0, "k_seed": 5, "structural": 0.25}}
    dev = {"gov": {"gov-graph", "gov-rules", "gov-procedures", "gov-v0.2"},
           "research": {"research-graph"}, "bench": {"bench-procedures"}}
    for corpus, want in frozen.items():
        e = data[corpus]
        assert e["source"] == "tuned" and set(e["dev"]) == dev[corpus]
        assert phase5.load_tuning(corpus, real) == {**want, "w_dense": 1.0}
        assert all(want[k] in phase5.PPR_GRID[k] for k in phase5.PARAMS)
        assert e["edge"] == [k for k in phase5.PARAMS
                             if want[k] in (min(phase5.PPR_GRID[k]), max(phase5.PPR_GRID[k]))]
        assert e["grid"] == {k: list(v) for k, v in phase5.PPR_GRID.items()}
    assert phase5.TUNING_PATH != real                     # tests write a redirected file


def test_every_grid_point_is_a_distinct_configuration():
    """No two points walk alike: the seeds are normalised, so only w_lex / w_dense counts and
    w_dense is fixed, not a grid dimension (scaling both changes nothing)."""
    points = phase5.grid_points()
    assert len({phase5.effective(p) for p in points}) == len(points) == 216
    p = points[50]
    assert phase5.effective({**p, "w_lex": 2 * p["w_lex"], "w_dense": 2.0}) == phase5.effective(p)


def test_cli_p5_retrieval_and_tune(p5, monkeypatch, capsys):
    store, cfg, out = p5
    monkeypatch.setattr(runner, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(phase5, "PPR_GRID", {"damping": (0.5, 0.65), "w_lex": (0.0, 1.0),
                                             "k_seed": (5, 10), "structural": (0.5, 1.0)})
    assert eval_main(["p5-retrieval", "--golden", "gov-graph", "--system", "p5-ppr",
                      "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "p5-retrieval" in printed and "recall" in printed
    assert eval_main(["p5-tune", "--corpus", "gov", "--golden", "gov-graph"]) == 0
    printed = capsys.readouterr().out
    assert "edge" in printed and str(phase5.TUNING_PATH) in printed
    assert json.loads(phase5.TUNING_PATH.read_text(encoding="utf-8"))["gov"]["dev"] == {
        "gov-graph": 2}


# -- comparisons, latency and layer verdicts (Task 13) ---------------------------------------------

def fake_p5_run(root: Path, golden: str, system: str, values: list, tokens: list, *,
                qtypes: list | None = None, l5: bool = False, split: str | None = "test",
                name: str | None = None, graph: str | None = None,
                config: dict | None = None) -> Path:
    """A p5-retrieval run directory (the fields `compare` reads): every metric of `golden` of
    item i is values[i], its tokens tokens[i]; a p5 system's config names the corpus's graph
    (`graph`, default `graph-<corpus>`) unless `config` is given."""
    root.mkdir(parents=True, exist_ok=True)
    d = root / (name or f"{golden}-{system}{'-l5' if l5 else ''}-{len(list(root.iterdir()))}")
    d.mkdir()
    rows = []
    for i, (v, t) in enumerate(zip(values, tokens, strict=True)):
        row = {"item_id": f"{golden}-{i:03d}", "kind": phase5.KIND[golden],
               "metrics": {**dict.fromkeys(phase5.metrics_of(golden), v), "tokens": t}}
        if qtypes:
            row["qtype"] = qtypes[i]
        rows.append(row)
    corpus = phase5.CORPUS[golden]
    system_config = ({"graph": graph or f"graph-{corpus}", "params": {"damping": 0.65}}
                     if system.startswith("p5-") else {"index": "default"})
    cfg = {"run_id": d.name, "format": phase5.FORMAT, "golden": golden, "system": system,
           "split": split, "kind": phase5.KIND[golden], "budget": 2000, "corpus": corpus,
           "system_config": system_config if config is None else config,
           **({"l5_items": {"selected": len(rows)}} if l5 else {})}
    (d / "p5.json").write_text(json.dumps({"config": cfg, "summary": {}, "rows": rows}),
                               encoding="utf-8")
    return d


def fake_agent_run(root: Path, kind: str, arm: str, scores: list, tokens: list, *,
                   summary: dict | None = None, strata: list | None = None) -> Path:
    """An agent comparison run directory (`agent5.run_comparison`'s config, rows and summary:
    complete, every planned item done, served by the profile's model, unless `summary`
    overrides its fields); `strata` gives G rows their pre-registered stratum."""
    d = root / f"{kind}-{arm}"
    d.mkdir(parents=True)
    (d / "summary.json").write_text(json.dumps({
        "format": "agent5-summary@1", "kind": kind, "arm": arm, "status": "complete",
        "items": {"planned": len(scores), "done": len(scores)}, "model": "stub",
        "served_models": ["stub"], **(summary or {})}), encoding="utf-8")
    (d / "config.json").write_text(json.dumps({
        "format": "agent5-config@1", "kind": kind, "arm": arm, "canary": False,
        "prompt_version": f"{kind}@1", "model": "stub", "max_calls_per_item": 3,
        "result_chars": 8000, "meta": {"split": "test"}}), encoding="utf-8")
    rows = []
    for i, (s, t) in enumerate(zip(scores, tokens, strict=True)):
        row = {"item_id": f"{kind}-{i:03d}", "corpus": "gov", "group": "g", "kind": kind,
               "arm": arm, "calls": 1, "prompt_tokens": t - 10, "completion_tokens": 10,
               "seconds": 1.0}
        row |= ({"exact": bool(s), "f1": float(s), "answered": True} if kind == "G"
                else {"found": bool(s), "n_opened": 1})
        if strata is not None:
            row["stratum"] = strata[i]
        rows.append(row)
    (d / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows),
                                  encoding="utf-8")
    return d


def ref_latency(golden: str, system_s: float, ref_s: dict[str, float]) -> dict:
    """A latency record of `system` timed at `system_s` per item and each reference at its
    seconds (every sample the same)."""
    return phase5.latency_summary("p5-ppr", golden, "test", 3, 4, {
        "p5-ppr": [system_s] * 12, **{r: [s] * 12 for r, s in ref_s.items()}})


N10 = 10


def l2_pair(root: Path, golden: str, ppr: float, refs: dict[str, float]) -> dict:
    """{reference: compare(reference, p5-ppr)} on `golden`, constant per-item values."""
    b = fake_p5_run(root, golden, "p5-ppr", [ppr] * N10, [1000] * N10)
    return {r: phase5.compare(fake_p5_run(root, golden, r, [v] * N10, [1000] * N10), b)
            for r, v in refs.items()}


def kept_evidence(root: Path) -> dict:
    """Evidence under which every layer is kept: p4-unit-search the stronger reference on
    gov-graph, p2-default on research-graph."""
    ev = {"G": phase5.compare(fake_agent_run(root, "G", "flat", [1, 0] * 5, [900] * N10),
                              fake_agent_run(root, "G", "graph", [1] * N10, [900] * N10)),
          "N": phase5.compare(fake_agent_run(root, "N", "flat", [1, 0] * 5, [900] * N10),
                              fake_agent_run(root, "N", "tree", [1] * N10, [900] * N10)),
          "N1": {"ok": True, "views": []},
          "F1": {"graph": "g", "caller": None, "facets": [
              {"facet": "agency", "ok": True, "failed": []},
              {"facet": "venue", "ok": False, "failed": ["non_null"]}]}}
    ev["L2"] = {"gov-graph": l2_pair(root, "gov-graph", 0.8, {"p2-default": 0.5,
                                                               "p4-unit-search": 0.6}),
                "research-graph": l2_pair(root, "research-graph", 0.7,
                                          {"p2-default": 0.5, "p4-unit-search": 0.4})}
    for g in phase5.L2_OTHERS:
        ev["L2"][g] = l2_pair(root, g, 0.5, {"p2-default": 0.5, "p4-unit-search": 0.5})
    ev["latency"] = {g: ref_latency(g, 1.5, {"p2-default": 1.0, "p4-unit-search": 1.0})
                     for g in phase5.L2_TARGETS}
    q = ["overview", "factoid"] * 5
    ev["L3"] = phase5.compare(
        fake_p5_run(root, "gov-v0.2", "p2-default", [0.5] * N10, [1000] * N10, qtypes=q),
        fake_p5_run(root, "gov-v0.2", "p5-communities", [0.9, 0.5] * 5, [1000] * N10,
                    qtypes=q))
    ev["L5"] = {"gov-v0.2": phase5.compare(
        fake_p5_run(root, "gov-v0.2", "p4-unit-search", [0.5] * N10, [1000] * N10, l5=True),
        fake_p5_run(root, "gov-v0.2", "p5-pages", [0.6] * N10, [1000] * N10, l5=True)),
        "gov-rules": phase5.compare(
            fake_p5_run(root, "gov-rules", "p4-unit-search", [0.5] * N10, [1000] * N10),
            fake_p5_run(root, "gov-rules", "p5-pages", [0.5] * N10, [700] * N10))}
    return ev


def block(lo: float, diff: float | None = None, name: str = "target") -> dict:
    d = lo + 0.01 if diff is None else diff
    return {"set": name, "headline": "recall", "metrics": {"recall": {
        "n": 10, "mean_a": 0.5, "mean_b": 0.5 + d, "diff": d, "ci": [lo, lo + 0.02]}}}


def test_beats_accuracy_route():
    ok, why = phase5.beats(block(0.03), [], None)
    assert ok and why.startswith("accuracy")
    ok, why = phase5.beats(block(0.02), [], None)       # the bound must be above +0.02
    assert not ok and "accuracy" in why and "no token" in why
    ok, why = phase5.beats(block(0.05), [block(0.0, diff=-0.01, name="gov-rules")],
                           {"median_a": 100, "median_b": 100})
    assert ok and why.startswith("accuracy") and "gov-rules" in why
    assert phase5.MARGIN == 0.02 and phase5.TOKEN_RATIO == 0.8
    assert phase5.LAYERS == ("graph_tools", "ppr", "communities", "tree", "pages")


def test_beats_token_route():
    ok, why = phase5.beats(block(-0.01), [], {"median_a": 1000, "median_b": 800})
    assert ok and why.startswith("token")
    ok, why = phase5.beats(block(-0.01), [], {"median_a": 1000, "median_b": 801})
    assert not ok and "neither" in why and "801" in why
    ok, why = phase5.beats(block(-0.02), [], {"median_a": 1000, "median_b": 500})
    assert not ok and "-0.02" in why


def test_point_loss_elsewhere_blocks(tmp_path):
    loss = block(-0.04, diff=-0.03, name="gov-rules")
    ok, why = phase5.beats(block(0.05), [loss], None)
    assert not ok and "point loss" in why and "gov-rules" in why
    ok, _ = phase5.beats(block(0.05), [block(-0.03, diff=-0.02, name="gov-rules")], None)
    assert ok                                            # a loss of exactly 0.02 is no loss
    ev = kept_evidence(tmp_path)
    assert phase5.verdicts(ev)["ppr"]["verdict"] == "kept"
    ev["L2"]["gov-rules"] = l2_pair(tmp_path / "loss", "gov-rules", 0.47,
                                    {"p2-default": 0.5, "p4-unit-search": 0.4})
    v = phase5.verdicts(ev)["ppr"]
    assert v["verdict"] == "dropped" and "gov-rules" in v["why"]


def test_l2_reference_is_the_stronger_one_per_set(tmp_path):
    ev = kept_evidence(tmp_path)
    v = phase5.verdicts(ev)["ppr"]
    assert v["references"]["gov-graph"] == "p4-unit-search"
    assert v["references"]["research-graph"] == "p2-default"
    # p5-ppr beats p2-default on gov-graph but not the stronger p4-unit-search: dropped
    ev["L2"]["gov-graph"] = l2_pair(tmp_path / "hard", "gov-graph", 0.6,
                                    {"p2-default": 0.4, "p4-unit-search": 0.6})
    v = phase5.verdicts(ev)["ppr"]
    assert v["verdict"] == "dropped" and v["references"]["gov-graph"] == "p4-unit-search"


def test_l1_needs_k2(tmp_path):
    ev = kept_evidence(tmp_path)
    v = phase5.verdicts(ev)["graph_tools"]
    assert v["verdict"] == "kept" and v["k2"] == 1.0
    ev["G"] = phase5.compare(
        fake_agent_run(tmp_path / "k2", "G", "flat", [0] * 10, [900] * N10),
        fake_agent_run(tmp_path / "k2", "G", "graph", [1] * 8 + [0] * 2, [900] * N10))
    v = phase5.verdicts(ev)["graph_tools"]      # beats the flat arm, K2 0.80 < 0.90
    assert v["verdict"] == "dropped" and v["k2"] == 0.8 and "K2" in v["why"]


STRATA10 = ["within_caps"] * 6 + ["cap_bound"] * 4


def test_g_comparison_reports_the_user_strata_beside_k2_and_l1(tmp_path):
    """The user's stratification (Task 15): a G comparison whose rows carry pre-registered
    strata gets a paired comparison per stratum (§14.2, the same bootstrap), and L1 reports
    each stratum and the overall figures beside its verdict; the verdict and K2 read every test
    item and are the same as without strata (P25)."""
    flat = [1, 0, 1, 0, 1, 0, 0, 0, 0, 0]
    graph = [1, 1, 1, 1, 1, 1, 0, 0, 1, 0]
    tok_f, tok_g = [1000] * N10, [400] * 6 + [1200] * 4
    c = phase5.compare(fake_agent_run(tmp_path / "s", "G", "flat", flat, tok_f, strata=STRATA10),
                       fake_agent_run(tmp_path / "s", "G", "graph", graph, tok_g,
                                      strata=STRATA10))
    assert set(c["by_stratum"]) == {"within_caps", "cap_bound"}
    w, cb = c["by_stratum"]["within_caps"], c["by_stratum"]["cap_bound"]
    assert (w["n_items"], cb["n_items"]) == (6, 4)
    assert w["metrics"]["exact"]["mean_a"] == pytest.approx(0.5)
    assert w["metrics"]["exact"]["mean_b"] == pytest.approx(1.0)
    assert cb["metrics"]["exact"]["mean_a"] == 0.0
    assert cb["metrics"]["exact"]["mean_b"] == pytest.approx(0.25)
    assert w["tokens"] == {"median_a": 1000.0, "median_b": 400.0, "ratio": 0.4}
    assert cb["tokens"]["median_b"] == 1200.0
    assert w["metrics"]["exact"]["ci"] is not None           # paired interval per stratum
    assert "stratification" in c and "user" in c["stratification"]
    assert not any(f"G-{i:03d}" in json.dumps(c) for i in range(N10))       # totals only
    # beside L1, never in it: the verdict and K2 equal those of the same runs without strata
    ev = kept_evidence(tmp_path / "k")
    ev["G"] = c
    v = phase5.verdicts(ev)["graph_tools"]
    plain = phase5.compare(fake_agent_run(tmp_path / "p", "G", "flat", flat, tok_f),
                           fake_agent_run(tmp_path / "p", "G", "graph", graph, tok_g))
    ev2 = kept_evidence(tmp_path / "k2")
    ev2["G"] = plain
    v2 = phase5.verdicts(ev2)["graph_tools"]
    assert "stratified" not in v2 and "by_stratum" not in plain
    assert {k: v[k] for k in v if k != "stratified"} == v2
    assert v["k2"] == pytest.approx(0.7) and v["verdict"] == "dropped"     # K2 below 0.90
    st = v["stratified"]
    assert st["label"] == phase5.STRATIFICATION
    assert st["overall"]["n"] == 10 and st["overall"]["exact_graph"] == pytest.approx(0.7)
    assert st["within_caps"]["exact_graph"] == pytest.approx(1.0)
    assert st["within_caps"]["exact_flat"] == pytest.approx(0.5)
    assert st["cap_bound"]["n"] == 4 and st["cap_bound"]["tokens_median_graph"] == 1200.0


def test_g_strata_must_match_across_the_arms(tmp_path):
    other = STRATA10[::-1]
    with pytest.raises(runner.RunError, match="other pre-registered strata"):
        phase5.compare(fake_agent_run(tmp_path, "G", "flat", [1] * N10, [9] * N10,
                                      strata=STRATA10),
                       fake_agent_run(tmp_path, "G", "graph", [1] * N10, [9] * N10,
                                      strata=other))


def test_p5_verdicts_prints_the_strata_beside_l1(tmp_path, capsys):
    from adr_eval.cli import main

    flat = fake_agent_run(tmp_path / "r", "G", "flat", [1, 0] * 5, [900] * N10,
                          strata=STRATA10)
    graph = fake_agent_run(tmp_path / "r", "G", "graph", [1] * N10, [900] * N10,
                           strata=STRATA10)
    manifest = tmp_path / "ev.json"
    manifest.write_text(json.dumps({"G": [str(flat), str(graph)]}), encoding="utf-8")
    assert main(["p5-verdicts", "--evidence", str(manifest)]) == 0
    out = capsys.readouterr().out
    l1 = out.splitlines()[0]
    assert l1.startswith("L1 graph_tools: kept")
    assert "beside it, the user's stratification" in out
    assert "    within_caps: n 6; exact flat 0.500, graph 1.000; diff +0.500" in out
    assert "    cap_bound: n 4;" in out and "    overall: n 10;" in out


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_latency_bounds(p5, monkeypatch):
    store, cfg, out = p5
    clock = FakeClock()
    per_item = {"p5-ppr": [1.0, 2.0, 2.0], "p2-default": [1.0, 1.0, 1.0],
                "p4-unit-search": [0.5, 0.5, 0.5]}
    calls = []

    class Timed:
        def __init__(self, name):
            self.name = name

        def ranked(self, item):
            k = sum(1 for n, _ in calls if n == self.name) % 3
            calls.append((self.name, item.id))
            clock.t += per_item[self.name][k]
            return []

    monkeypatch.setattr(phase5, "build_system5", lambda name, corpus, config: Timed(name))
    lat = phase5.latency("p5-ppr", "gov-graph", "test", runs=2, config=cfg, clock=clock)
    assert lat["n_items"] == 3 and lat["samples"] == 6 and lat["runs"] == 2
    assert lat["seconds"] == {"median": 2.0, "p95": 2.0}
    p2 = lat["references"]["p2-default"]
    assert p2["seconds"] == {"median": 1.0, "p95": 1.0} and p2["acceptable"]   # 2x, 2x
    u = lat["references"]["p4-unit-search"]
    assert not u["acceptable"] and u["median_ratio"] == 4.0
    # every system timed on every test item in every repeat, in the same process
    assert sorted(calls) == sorted((n, i) for n in per_item
                                   for i in ("gov-graph-001", "gov-graph-002", "gov-graph-003")
                                   for _ in range(2))
    assert phase5.latency_acceptable({"median": 2.0, "p95": 3.0}, {"median": 1.0, "p95": 1.0})
    assert not phase5.latency_acceptable({"median": 2.01, "p95": 1.0},
                                         {"median": 1.0, "p95": 1.0})
    assert not phase5.latency_acceptable({"median": 1.0, "p95": 3.01},
                                         {"median": 1.0, "p95": 1.0})
    assert phase5.LAT_MEDIAN == 2.0 and phase5.LAT_P95 == 3.0
    # a slow p5-ppr drops L2 even when it beats on accuracy
    ev = kept_evidence(out.parent / "ev")
    ev["latency"]["research-graph"] = ref_latency("research-graph", 2.5,
                                                  {"p2-default": 1.0, "p4-unit-search": 1.0})
    v = phase5.verdicts(ev)["ppr"]
    assert v["verdict"] == "dropped" and "latency" in v["why"]


def test_missing_comparison_is_not_measured_not_kept(tmp_path):
    every = phase5.verdicts({})
    assert set(every) == set(phase5.LAYERS)
    assert {v["verdict"] for v in every.values()} == {"not_measured"}
    ev = kept_evidence(tmp_path)
    assert {v["verdict"] for v in phase5.verdicts(ev).values()} == {"kept"}
    for path, layer in ((("G",), "graph_tools"), (("N",), "tree"), (("N1",), "tree"),
                        (("F1",), "tree"), (("L3",), "communities"),
                        (("latency", "gov-graph"), "ppr"),
                        (("L2", "gov-rules", "p4-unit-search"), "ppr"),
                        (("L2", "research-graph"), "ppr"), (("L5", "gov-rules"), "pages")):
        e = json.loads(json.dumps(ev))
        parent = e
        for k in path[:-1]:
            parent = parent[k]
        del parent[path[-1]]
        got = phase5.verdicts(e)
        assert got[layer]["verdict"] == "not_measured", path
        assert "missing" in got[layer]["why"]
        assert all(v["verdict"] == "kept" for k, v in got.items() if k != layer), path
    # a comparison of the overview items with none of them: L3 not measured
    q = ["factoid"] * N10
    e = {"L3": phase5.compare(
        fake_p5_run(tmp_path / "q", "gov-v0.2", "p2-default", [0.5] * N10, [1] * N10, qtypes=q),
        fake_p5_run(tmp_path / "q", "gov-v0.2", "p5-communities", [0.9] * N10, [1] * N10,
                    qtypes=q))}
    assert phase5.verdicts(e)["communities"]["verdict"] == "not_measured"
    # a failing N1 drops L4; it is measured
    assert phase5.verdicts({**ev, "N1": {"ok": False}})["tree"]["verdict"] == "dropped"
    # evidence of the wrong systems is refused, not judged
    with pytest.raises(runner.RunError, match="p5-communities"):
        phase5.verdicts({**ev, "L3": ev["L5"]["gov-v0.2"]})


def test_write_layers_turns_dropped_layers_off(tmp_path):
    from adr_store import mcp_server

    committed = tg.LAYERS_PATH.read_bytes()
    assert phase5.LAYERS_PATH == tg.LAYERS_PATH
    assert phase5.LAYERS == tg.LAYER_NAMES
    path = tmp_path / "layers.json"
    v = {"graph_tools": {"verdict": "dropped"}, "ppr": {"verdict": "kept"},
         "communities": {"verdict": "not_measured"}, "tree": {"verdict": "kept"},
         "pages": {"verdict": "dropped"}}
    phase5.write_layers(v, path)
    layers = tg.load_layers(path)
    assert layers == {"graph_tools": "off", "ppr": "on", "communities": "not_measured",
                      "tree": "on", "pages": "off"}
    assert list(json.loads(path.read_text(encoding="utf-8"))) == list(phase5.LAYERS)
    served = set(mcp_server.served_tools(layers))
    assert not served & set(mcp_server.GRAPH_TOOLS) and "browse" in served
    phase5.write_layers({k: {"verdict": "kept"} for k in phase5.LAYERS}, path)
    assert set(tg.load_layers(path).values()) == {"on"}
    # not measured is not served either
    phase5.write_layers(phase5.verdicts({}), path)
    layers = tg.load_layers(path)
    assert set(layers.values()) == {"not_measured"}
    served = set(mcp_server.served_tools(layers))
    assert not served & {*mcp_server.GRAPH_TOOLS, *mcp_server.TREE_TOOLS}
    with pytest.raises(runner.RunError):
        phase5.write_layers({"graph_tools": {"verdict": "maybe"}}, path)
    assert tg.LAYERS_PATH.read_bytes() == committed


def test_compare_pairs_rows_by_item_id(tmp_path):
    a = fake_p5_run(tmp_path, "gov-graph", "p2-default", [0.5, 0.0, 1.0], [100, 200, 300])
    b = fake_p5_run(tmp_path, "gov-graph", "p5-ppr", [1.0, 0.5, 1.0], [50, 100, 400])
    c = phase5.compare(a, b)
    m = c["metrics"]["recall"]
    assert c["headline"] == "recall" and c["set"] == "gov-graph" and c["n_items"] == 3
    assert m["n"] == 3 and m["mean_a"] == 0.5 and m["mean_b"] == pytest.approx(5 / 6)
    assert m == {**phase4._ci([0.5, 0.0, 1.0], [1.0, 0.5, 1.0]), "n": 3}
    assert c["tokens"] == {"median_a": 200, "median_b": 100, "ratio": 0.5}
    assert c["a"]["system"] == "p2-default" and c["b"]["system"] == "p5-ppr"
    assert "gov-graph-000" not in json.dumps(c)                  # totals only
    # rows are paired by id, not by position
    data = json.loads((b / "p5.json").read_text(encoding="utf-8"))
    data["rows"].reverse()
    (b / "p5.json").write_text(json.dumps(data), encoding="utf-8")
    assert phase5.compare(a, b)["metrics"] == c["metrics"]
    # other items: refused with the counts, never intersected
    d = fake_p5_run(tmp_path, "gov-graph", "p5-ppr", [1.0, 0.5], [50, 100], name="short")
    with pytest.raises(runner.RunError, match=r"3 and 2 items.*2 in common"):
        phase5.compare(a, d)
    e = fake_p5_run(tmp_path, "gov-rules", "p5-ppr", [1.0, 0.5, 1.0], [1, 1, 1])
    with pytest.raises(runner.RunError, match="golden"):
        phase5.compare(a, e)
    # agent runs: exact-set accuracy, F1 and tokens
    g = phase5.compare(fake_agent_run(tmp_path, "G", "flat", [0, 1], [100, 300]),
                       fake_agent_run(tmp_path, "G", "graph", [1, 1], [100, 100]))
    assert g["headline"] == "exact" and g["metrics"]["exact"]["mean_b"] == 1.0
    assert g["a"]["system"] == "flat" and g["tokens"]["median_a"] == 200
    with pytest.raises(runner.RunError, match="kind"):
        phase5.compare(fake_agent_run(tmp_path, "N", "flat", [0, 1], [1, 1]),
                       tmp_path / "G-graph")
    # by question type, from the runs' rows
    q = ["overview", "factoid", "overview"]
    v = phase5.compare(
        fake_p5_run(tmp_path, "gov-v0.2", "p2-default", [0.0, 0.0, 0.5], [1, 2, 3], qtypes=q),
        fake_p5_run(tmp_path, "gov-v0.2", "p5-communities", [1.0, 0.0, 0.5], [3, 2, 5],
                    qtypes=q))
    o = v["by_qtype"]["overview"]
    assert o["n_items"] == 2 and o["metrics"]["recall"]["diff"] == 0.5
    assert o["tokens"]["median_b"] == 4 and v["by_qtype"]["factoid"]["n_items"] == 1


def test_p5_rows_record_the_question_type(p5):
    store, cfg, out = p5
    per_span = {**cfg, "v02_groups": "per-span"}
    data = run_data(phase5.run_p5("gov-v0.2", "p2-default", "test", per_span, out))
    assert {r["item_id"]: r["qtype"] for r in data["rows"]} == {
        "gov-factoid-001": "factoid", "gov-factoid-002": "factoid",
        "gov-factoid-003": "insufficient"}
    by = data["summary"]["by_qtype"]
    assert by["factoid"]["n"] == 2 and by["insufficient"]["n_defined"]["recall"] == 0
    data = run_data(phase5.run_p5("gov-graph", "p5-ppr", "test", cfg, out))
    assert "qtype" not in data["rows"][0] and "by_qtype" not in data["summary"]


def test_cli_p5_compare_latency_and_verdicts(p5, monkeypatch, capsys, tmp_path):
    store, cfg, out = p5
    monkeypatch.setattr(runner, "load_config", lambda *a, **kw: cfg)
    runs = tmp_path / "cmp"
    a = fake_p5_run(runs, "gov-graph", "p2-default", [0.5] * 4, [10] * 4)
    b = fake_p5_run(runs, "gov-graph", "p5-ppr", [0.9] * 4, [10] * 4)
    summary = tmp_path / "compare.json"
    assert eval_main(["p5-compare", str(a), str(b), "--summary", str(summary)]) == 0
    printed = capsys.readouterr().out
    assert "p5-ppr minus p2-default" in printed and "recall" in printed
    assert json.loads(summary.read_text(encoding="utf-8")) == phase5.compare(a, b)
    clock = FakeClock()

    class Timed:
        def ranked(self, item):
            clock.t += 1.0
            return []

    monkeypatch.setattr(phase5, "build_system5", lambda name, corpus, config: Timed())
    monkeypatch.setattr(phase5, "LATENCY_CLOCK", clock)
    lat = tmp_path / "latency.json"
    assert eval_main(["p5-latency", "--system", "p5-ppr", "--golden", "gov-graph",
                      "--split", "test", "--runs", "2", "--out", str(lat)]) == 0
    printed = capsys.readouterr().out
    assert "median" in printed and "acceptable" in printed
    assert json.loads(lat.read_text(encoding="utf-8"))["samples"] == 6
    # the evidence file names runs (compared here) and reports
    n1 = tmp_path / "n1.json"
    n1.write_text(json.dumps({"ok": True, "views": []}), encoding="utf-8")
    manifest = {"L3": [str(fake_p5_run(runs, "gov-v0.2", "p2-default", [0.5] * 4, [10] * 4,
                                       qtypes=["overview"] * 4)),
                       str(fake_p5_run(runs, "gov-v0.2", "p5-communities", [0.9] * 4,
                                       [10] * 4, qtypes=["overview"] * 4))],
                "N1": str(n1), "latency": {"gov-graph": str(lat)}}
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps(manifest), encoding="utf-8")
    layers, result = tmp_path / "layers.json", tmp_path / "verdicts.json"
    committed = tg.LAYERS_PATH.read_bytes()
    assert eval_main(["p5-verdicts", "--evidence", str(evidence), "--write", "--layers",
                      str(layers), "--out", str(result)]) == 0
    printed = capsys.readouterr().out
    assert "communities: kept" in printed and "graph_tools: not_measured" in printed
    assert tg.load_layers(layers)["communities"] == "on"
    assert tg.load_layers(layers)["ppr"] == "not_measured"
    assert json.loads(result.read_text(encoding="utf-8"))["communities"]["verdict"] == "kept"
    assert tg.LAYERS_PATH.read_bytes() == committed
    # without --write nothing is written
    layers.unlink()
    assert eval_main(["p5-verdicts", "--evidence", str(evidence), "--layers",
                      str(layers)]) == 0
    assert not layers.exists()


# -- final-review fixes: FR4, FR6 and the Task 13 PRIORITY items -----------------------------------

@pytest.mark.parametrize("bad, message", [
    ({"status": "stopped at budget"}, "complete"),
    ({"status": "failed: ValueError"}, "complete"),
    ({"items": {"planned": 10, "done": 9}}, "9 of 10"),
    ({"served_models": ["stub", "other"]}, "served"),
    ({"served_models": []}, "served"),
])
def test_an_agent_run_that_is_not_complete_and_served_as_profiled_is_refused(tmp_path, bad,
                                                                           message):  # FR4
    flat = fake_agent_run(tmp_path, "G", "flat", [1, 0] * 5, [900] * N10)
    graph = fake_agent_run(tmp_path, "G", "graph", [1] * N10, [900] * N10, summary=bad)
    with pytest.raises(runner.RunError, match=message):
        phase5.compare(flat, graph)
    (graph / "summary.json").unlink()
    with pytest.raises(runner.RunError, match="summary"):
        phase5.compare(flat, graph)


def test_p5_evidence_shares_one_graph_and_system_config(tmp_path):                     # FR6
    a = fake_p5_run(tmp_path, "gov-graph", "p5-ppr", [0.5] * N10, [1] * N10, graph="g1")
    b = fake_p5_run(tmp_path, "gov-graph", "p5-ppr", [0.6] * N10, [1] * N10, graph="g2")
    with pytest.raises(runner.RunError, match="graph"):
        phase5.compare(a, b)
    ev = kept_evidence(tmp_path / "ok")
    assert phase5.verdicts(ev)["ppr"]["verdict"] == "kept"
    # p5-ppr of gov-rules on another gov graph than p5-ppr of gov-graph
    other = fake_p5_run(tmp_path / "g", "gov-rules", "p5-ppr", [0.5] * N10, [1000] * N10,
                        graph="graph-gov-old")
    bad = {**ev, "L2": {**ev["L2"], "gov-rules": {
        r: phase5.compare(fake_p5_run(tmp_path / "g", "gov-rules", r, [0.5] * N10,
                                      [1000] * N10), other) for r in phase5.L2_REFERENCES}}}
    with pytest.raises(runner.RunError, match="one graph"):
        phase5.verdicts(bad)
    # p5-pages on gov on another graph than p5-ppr on gov
    pages = fake_p5_run(tmp_path / "p", "gov-rules", "p5-pages", [0.5] * N10, [700] * N10,
                        graph="graph-gov-old")
    bad = {**ev, "L5": {**ev["L5"], "gov-rules": phase5.compare(
        fake_p5_run(tmp_path / "p", "gov-rules", "p4-unit-search", [0.5] * N10, [1000] * N10),
        pages)}}
    with pytest.raises(runner.RunError, match="one graph"):
        phase5.verdicts(bad)
    # p5-ppr with other params on one set
    tuned = fake_p5_run(tmp_path / "c", "gov-rules", "p5-ppr", [0.5] * N10, [1000] * N10,
                        config={"graph": "graph-gov", "params": {"damping": 0.8}})
    bad = {**ev, "L2": {**ev["L2"], "gov-rules": {
        r: phase5.compare(fake_p5_run(tmp_path / "c", "gov-rules", r, [0.5] * N10,
                                      [1000] * N10), tuned) for r in phase5.L2_REFERENCES}}}
    with pytest.raises(runner.RunError, match="system_config"):
        phase5.verdicts(bad)


def test_l2_compares_one_p5_ppr_run_with_both_references(tmp_path):            # T13 PRIORITY
    ev = kept_evidence(tmp_path)
    two = {r: phase5.compare(
        fake_p5_run(tmp_path / "two", "gov-graph", r, [v] * N10, [1000] * N10),
        fake_p5_run(tmp_path / "two", "gov-graph", "p5-ppr", [0.8] * N10, [1000] * N10))
        for r, v in (("p2-default", 0.5), ("p4-unit-search", 0.6))}
    with pytest.raises(runner.RunError, match="one p5-ppr run"):
        phase5.verdicts({**ev, "L2": {**ev["L2"], "gov-graph": two}})


def test_gates_refuse_a_comparison_without_the_test_split(tmp_path):           # T13 PRIORITY
    ev = kept_evidence(tmp_path)
    q = ["overview", "factoid"] * 5
    ev["L3"] = phase5.compare(
        fake_p5_run(tmp_path / "s", "gov-v0.2", "p2-default", [0.5] * N10, [1000] * N10,
                    qtypes=q, split=None),
        fake_p5_run(tmp_path / "s", "gov-v0.2", "p5-communities", [0.9, 0.5] * 5,
                    [1000] * N10, qtypes=q, split=None))
    with pytest.raises(runner.RunError, match="test"):
        phase5.verdicts(ev)


def test_l3_and_l2_gov_v02_refuse_an_l5_restricted_run(tmp_path):              # T13 PRIORITY
    ev = kept_evidence(tmp_path)
    q = ["overview", "factoid"] * 5
    l3 = phase5.compare(
        fake_p5_run(tmp_path / "l5", "gov-v0.2", "p2-default", [0.5] * N10, [1000] * N10,
                    qtypes=q, l5=True),
        fake_p5_run(tmp_path / "l5", "gov-v0.2", "p5-communities", [0.9, 0.5] * 5,
                    [1000] * N10, qtypes=q, l5=True))
    with pytest.raises(runner.RunError, match="L5"):
        phase5.verdicts({**ev, "L3": l3})
    b = fake_p5_run(tmp_path / "l2", "gov-v0.2", "p5-ppr", [0.5] * N10, [1000] * N10, l5=True)
    l2 = {r: phase5.compare(fake_p5_run(tmp_path / "l2", "gov-v0.2", r, [0.5] * N10,
                                        [1000] * N10, l5=True), b)
          for r in phase5.L2_REFERENCES}
    with pytest.raises(runner.RunError, match="L5"):
        phase5.verdicts({**ev, "L2": {**ev["L2"], "gov-v0.2": l2}})


def test_margins_read_values_on_the_boundary_as_on_it():                       # T13 PRIORITY
    """A bound or difference that is ±0.02 up to float error (0.07 - 0.05 is
    0.020000000000000004) is read at 1e-9: on the boundary, so neither above nor below it."""
    up = 0.07 - 0.05
    assert up > 0.02 and (0.05 - 0.07) < -0.02 and (0.1 - 0.12) > -0.02    # the float error
    ok, why = phase5.beats(block(up), [], None)
    assert not ok and "not above +0.02" in why
    ok, _ = phase5.beats(block(0.05), [block(-0.04, diff=0.05 - 0.07, name="gov-rules")], None)
    assert ok                                         # a loss of 0.02 is no loss
    ok, why = phase5.beats(block(0.1 - 0.12), [], {"median_a": 1000, "median_b": 800})
    assert not ok and "not above -0.02" in why        # the token route needs above -0.02
    ok, _ = phase5.beats(block(-0.01), [], {"median_a": 1000, "median_b": 1000 * (0.7 + 0.1)})
    assert ok                                         # 800.0000000000001 tokens is 0.8 x


def test_bootstrap_bounds_on_the_boundary(tmp_path):                           # T13 PRIORITY
    """Constant per-item values 0.02 apart give a difference and both percentiles on +0.02
    up to float error: the accuracy route does not pass."""
    c = phase5.compare(fake_p5_run(tmp_path, "gov-rules", "p4-unit-search", [0.05] * N10,
                                   [1] * N10),
                       fake_p5_run(tmp_path, "gov-rules", "p5-pages", [0.07] * N10, [1] * N10))
    m = c["metrics"]["recall"]
    assert m["ci"][0] > 0.02 and m["diff"] > 0.02         # float error above the boundary
    ok, why = phase5.beats(c, [], None)
    assert not ok and "not above +0.02" in why


def test_the_committed_real_data_totals_meet_section_16():
    """results/phase5/realdata.json (Task 14, re-run in the final fixes): its pass flags are
    not taken on trust; the totals behind them are checked against §16.1 here. T5: median at
    most 3% and locality in every draw; S1: 0 leaks, every equivalence case identical (1,000
    of 1,000), at least 500 distinct leak probes; S2: every fail-closed case without content,
    complete logs; D1: 0 leaks, every MCP result the Python API's, every replay identical; T2:
    every repeated set identical; K0 on the draws at least 98%."""
    data = json.loads((Path(__file__).parents[1] / "results" / "phase5" / "realdata.json")
                      .read_text(encoding="utf-8"))
    assert data["model_calls"] == 0
    for corpus, c in data["corpora"].items():
        t5 = c["T5"]
        assert t5["threshold"] == 0.03 and t5["median"] <= 0.03, corpus
        assert t5["median"] == pytest.approx(statistics.median(t5["ratios"]), abs=1e-6)
        assert t5["max"] == max(t5["ratios"])
        assert t5["locality_every_draw"] is True and t5["identical_to_full_every_draw"] is True
        assert len(t5["ratios"]) == 10 and t5["per_draw"] >= 1
        s1 = c["S1"]
        assert s1["leak"]["leaks"] == s1["leak"]["exported_tree"]["leaks"] == 0, corpus
        assert s1["leak"]["n"] == 500 and s1["leak"]["distinct"] >= 500
        assert s1["leak"]["invalid"] == s1["leak"]["unlogged"] == 0
        eq = s1["equivalence"]
        assert eq["identical"] == eq["n"] == 1000, corpus
        assert s1["build_check"]["violations"] == 0
        s2 = c["S2"]
        assert s2["failclosed"]["content"] == 0
        assert s2["failclosed"]["passed"] == s2["failclosed"]["n"] > 0
        assert all(log["complete"] and log["graph_missing"] == log["graph_unnamed"] == 0
                   for log in s2["logs"].values())
        d1 = c["D1"]
        assert d1["leaks"] == d1["invalid"] == d1["unlogged"] == 0, corpus
        assert d1["python_equal"][0] == d1["python_equal"][1] > 0
        assert d1["handle_replays_identical"][0] == d1["handle_replays_identical"][1] \
            == d1["handles_naming_graph"] > 0
        assert all(c["T2"]["probe_sets"].values()) and all(c["T2"]["p5_dev_runs"].values())
        assert c["N1"]["oversized"] == c["N1"]["broken_links"] == c["N1"]["hidden_titles"] == 0
        assert c["N1"]["max_index_bytes"] <= c["N1"]["limit_bytes"] == 10240
        assert c["N1"]["max_level"] <= c["N1"]["depth_limit"] == 4
        if corpus in ("gov", "research"):
            k0 = c["K0_draws"]
            assert k0["exact"] / k0["n"] >= 0.98 and k0["threshold"] == 0.98
