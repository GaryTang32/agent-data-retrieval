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
    for later in ("p5-pages", "p5-communities"):
        with pytest.raises(runner.RunError, match="not built yet"):
            phase5.build_system5(later, "gov", cfg)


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


def test_committed_tuning_file_holds_the_defaults():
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
    for corpus in ("gov", "research", "bench"):
        assert {k: data[corpus][k] for k in phase5.DEFAULT_PARAMS} == phase5.DEFAULT_PARAMS
        assert phase5.load_tuning(corpus, real) == phase5.DEFAULT_PARAMS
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
