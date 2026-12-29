"""The system registry, the Phase 1 systems in the harness, and the retrieval track."""

import json
from pathlib import Path

import pytest

from adr_eval import runner, systems
from adr_eval.cli import main
from adr_eval.retrieval.fusion import _GRID, linear
from adr_eval.scoring import evidence_groups
from adr_eval.scoring.retrieval_metrics import ndcg_at_k
from tests.store.test_retrieval import fake_cache, fake_reranker

FIXTURES = Path(__file__).parent / "fixtures"
RECORDED = json.loads((FIXTURES / "baseline_rankings_mini.json").read_text())
P1 = ("p1-struct", "p1-struct-bc", "p1-struct-bc-rr")


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    """Fake embedding model and cross-encoder for the Phase 1 systems; records calls."""
    made = {"caches": [], "rerankers": []}

    def cache(config):
        c = fake_cache(Path(config["embedding_cache_dir"]))
        made["caches"].append(c)
        return c

    def reranker(config):
        r = fake_reranker()
        made["rerankers"].append(r)
        return r

    monkeypatch.setattr(systems, "make_embedding_cache", cache)
    monkeypatch.setattr(systems, "make_reranker", reranker)
    return made


@pytest.fixture
def config(tmp_path):
    cfg = runner.load_config()
    cfg.update(index_dir=str(tmp_path / "index"), store_dir=str(tmp_path / "store"),
               embedding_cache_dir=str(tmp_path / "emb"), cache_dir=str(tmp_path / "llm"))
    return cfg


@pytest.fixture(scope="module")
def mini():
    loaded = runner.load_checked_corpus("mini")
    items = runner.load_golden("mini", loaded)
    return loaded, items, evidence_groups.build_all(items, loaded.docs)


def build(name, mini, config, **kw):
    loaded, items, groups = mini
    return systems.build(name, "mini", loaded, items, groups, config, **kw)


def test_the_registry_names_every_system():
    assert systems.NAMES == ("baseline-rrf", "baseline-linear", *P1)
    with pytest.raises(runner.RunError, match="unknown system"):
        systems.build("nope", "mini", None, [], {}, {})


# -- baselines behind the registry ------------------------------------------------------


@pytest.mark.slow
@pytest.mark.parametrize("name", ["baseline-rrf", "baseline-linear"])
def test_baselines_through_the_registry_give_the_recorded_ranked_lists(name, mini, config):
    """Recorded with the code before the registry (tests/fixtures/baseline_rankings_mini.json).

    The ranked chunk ids must match exactly. Scores are compared to 2e-3: the fixture was
    recorded on one machine, and the dense vectors (ONNX on CPU) differ in the fourth decimal
    on CPUs with other instruction sets, as CI runners do. Determinism on one machine is
    tested elsewhere (identical rankings run to run)."""
    s = build(name, mini, config)
    assert s.fingerprint == RECORDED["fingerprint"]
    assert s.fingerprint == runner.expected_fingerprint(mini[0])
    assert s.w == (RECORDED["linear_w"] if name == "baseline-linear" else None)
    for item in mini[1]:
        got = list(s.retrieve(item.question))
        want = RECORDED["rankings"][item.id][name]
        assert [c for c, _ in got] == [c for c, _ in want], item.id
        assert [sc for _, sc in got] == pytest.approx([sc for _, sc in want], abs=2e-3), item.id
    assert set(s.chunks) >= {c for r in RECORDED["rankings"].values() for c, _ in r[name]}


@pytest.mark.slow
def test_baseline_run_config_is_unchanged(mini, config):
    rrf_ = build("baseline-rrf", mini, config)
    lin = build("baseline-linear", mini, config)
    assert rrf_.source in ("built", "loaded") and lin.source == "loaded"
    assert rrf_.run_config() == {"fusion": "rrf", "rrf_k": 60, "channel_k": 100, "top_n": 10,
                                 "linear_w": None}
    assert lin.run_config() == {"fusion": "linear", "rrf_k": None, "channel_k": 100,
                                "top_n": 10, "linear_w": lin.w}


def test_a_lexical_only_baseline_is_bm25_over_the_baseline_chunks(mini, config, monkeypatch):
    from adr_eval.retrieval.dense import DenseIndex

    monkeypatch.setattr(DenseIndex, "build", lambda *a: pytest.fail("embedded"))
    monkeypatch.setattr(DenseIndex, "model_hash", lambda self: "f" * 64)
    s = build("baseline-linear", mini, config, lexical_only=True)
    assert s.run_config()["lexical_only"] is True and s.w is None
    assert s.fingerprint != runner.expected_fingerprint(mini[0])
    for item in mini[1]:
        assert s.retrieve(item.question) == s.bm25.search(item.question, k=10)


# -- Phase 1 systems --------------------------------------------------------------------


@pytest.mark.parametrize("name", P1)
def test_phase1_systems_have_their_settings(name, mini, config, fakes):
    s = build(name, mini, config)
    rc = s.run_config()
    want = {"p1-struct": (False, False), "p1-struct-bc": (True, False),
            "p1-struct-bc-rr": (True, True)}[name]
    assert (rc["prefix"], rc["rerank"]) == want
    assert rc["fusion"] == "linear" and rc["linear_w"] in _GRID and rc["lexical_only"] is False
    assert rc["w_bc"] == 0 if name == "p1-struct" else rc["w_bc"] in systems.W_BC_GRID
    assert rc["tuning"]["grid_w_bc"] == ([0] if name == "p1-struct" else [0, 1, 2, 3])
    assert rc["store_snapshot"] == s.index.snapshot and len(s.fingerprint) == 64
    for item in mini[1]:
        hits = s.retrieve(item.question)
        assert 0 < len(hits) <= 10 and all(c in s.chunks for c, _ in hits)
    if name == "p1-struct-bc-rr":
        assert fakes["rerankers"][-1]._scorer.calls


def test_the_three_phase1_fingerprints_differ(mini, config, fakes):
    prints = {build(n, mini, config).fingerprint for n in P1}
    assert len(prints) == 3


def test_tuning_takes_the_best_grid_point_with_ties_to_the_smallest(mini, config, fakes):
    s = build("p1-struct-bc", mini, config)
    loaded, items, groups = mini
    dev = [i for i in items if i.split == "dev" and i.evidence and i.qtype != "insufficient"]
    base = s.index.with_settings(w_bc=0)
    best = None
    for w_bc in (0, 1, 2, 3):
        idx = base.with_settings(w_bc=w_bc)
        for w in _GRID:
            score = sum(ndcg_at_k([idx.chunks[c] for c, _ in linear(
                idx.lexical_hits(i.question), idx.dense_hits(i.question), w, top=10)],
                groups[i.id], 10) for i in dev) / len(dev)
            if best is None or score > best[2] + 1e-12:
                best = (w_bc, w, score)
    assert (s.index.settings.w_bc, s.w) == best[:2]
    assert s.run_config()["tuning"]["best_ndcg@10"] == pytest.approx(best[2])


def test_tune_store_tie_rule(monkeypatch):
    """Every grid point scores the same: the smallest w_bc and the smallest w win."""

    class Flat:
        settings = type("S", (), {"w_bc": 0})()
        chunks: dict = {}
        dense = object()

        def with_settings(self, w_bc):
            return self

        def lexical_hits(self, q):
            return []

        def dense_hits(self, q):
            return []

    from adr_eval.models import Evidence

    items = [type("I", (), {"id": "x", "split": "dev", "qtype": "factoid", "question": "q",
                            "evidence": [Evidence(doc_id="d", char_start=0, char_end=1,
                                                  quote="a")]})()]
    w_bc, w, record = systems.tune_store(Flat(), items, {}, "t", (1, 2, 3))
    assert (w_bc, w) == (1, 0.0) and record["best_ndcg@10"] == 0.0


def test_the_store_is_ingested_once_like_adr_ingest(mini, config, fakes, tmp_path):
    from adr_store.cli import main as adr_main

    s = build("p1-struct", mini, config)
    path = Path(config["store_dir"]) / "mini"
    assert (path / "HEAD").is_file() and s.store_path == path
    assert adr_main(["ingest", "mini", "--store", str(tmp_path / "by-cli")]) == 0
    head = (path / "HEAD").read_text()
    assert head == (tmp_path / "by-cli" / "HEAD").read_text()
    assert (path / "compile" / f"{head.strip()}.json").is_file()
    store, how = systems.ensure_store("mini", mini[0], config)
    assert how == "loaded" and store.snapshot_id == head.strip()


def test_a_stale_store_is_ingested_again(mini, config, fakes):
    from adr_store.store import Store

    systems.ensure_store("mini", mini[0], config)
    path = Path(config["store_dir"]) / "mini"
    full = Store.open(path)
    partial = Store(path, None, {d: full._records[d] for d in full.doc_ids()[:2]})
    partial.commit()  # HEAD now names a snapshot with two documents
    store, how = systems.ensure_store("mini", mini[0], config)
    assert how == "ingested" and store.snapshot_id == full.snapshot_id


def test_a_store_whose_text_differs_from_the_corpus_is_refused(mini, config, fakes):
    """Same documents (doc ids are the raw bytes' hashes) but text extracted otherwise, as
    after a change to a corpus adapter: the store is stale, and as its files are addressed by
    doc id it cannot take the new text in place, so it is refused like a store from another
    parser (remove it and it is ingested again)."""
    import shutil
    from dataclasses import replace

    loaded = mini[0]
    first, _ = systems.ensure_store("mini", loaded, config)
    doc_id = first.doc_ids()[0]
    changed = replace(loaded, docs={**loaded.docs, doc_id: replace(
        loaded.docs[doc_id], text=loaded.docs[doc_id].text + "\n")})
    with pytest.raises(runner.RunError, match=f"(?s)1 document.*{doc_id[:12]}.*remove"):
        systems.ensure_store("mini", changed, config)
    shutil.rmtree(first.path)
    store, how = systems.ensure_store("mini", changed, config)
    assert how == "ingested" and store.snapshot_id != first.snapshot_id
    assert store.text(doc_id) == changed.docs[doc_id].text
    assert systems.ensure_store("mini", changed, config)[1] == "loaded"


def test_a_store_from_another_parser_is_refused(mini, config, fakes, monkeypatch):
    systems.ensure_store("mini", mini[0], config)
    monkeypatch.setattr("adr_store.structure.PARSER", "adr_store.structure/0")
    with pytest.raises(runner.RunError, match="remove"):
        systems.ensure_store("mini", mini[0], config)


def test_the_saved_store_index_is_loaded_and_checked(mini, config, fakes):
    first = build("p1-struct-bc", mini, config)
    again = build("p1-struct-bc", mini, config)
    assert (first.source, again.source) == ("built", "loaded")
    assert again.fingerprint == first.fingerprint
    for item in mini[1]:
        assert again.retrieve(item.question) == first.retrieve(item.question)
    meta = Path(config["index_dir"]) / "mini-store-prefix" / "meta.json"
    data = json.loads(meta.read_text())
    meta.write_text(json.dumps({**data, "fingerprint": "0" * 64}))
    with pytest.raises(runner.RunError, match="--rebuild"):
        build("p1-struct-bc", mini, config)
    assert build("p1-struct-bc", mini, config, rebuild=True).source == "built"


def test_a_saved_index_that_load_refuses_is_a_run_error_through_the_cli(
        tmp_path, fakes, monkeypatch, capsys):
    """An edited chunk text keeps meta.json's fingerprint (so the quick staleness check
    passes) but fails load's recomputation: exit 2 with the fix, no traceback."""
    conftest_config = runner.load_config
    index_dir = tmp_path / "index"
    monkeypatch.setattr(runner, "load_config", lambda *a: {**conftest_config(*a),
                                                           "index_dir": str(index_dir)})
    args = ["retrieval", "mini", "--system", "p1-struct-bc", "--split", "test", "--out",
            str(tmp_path / "runs")]
    assert main(args) == 0
    chunks = index_dir / "mini-store-prefix" / "chunks.jsonl"
    rows = [json.loads(line) for line in chunks.read_text().splitlines()]
    rows[0]["text"] += " edited"
    chunks.write_text("".join(json.dumps(r) + "\n" for r in rows))
    capsys.readouterr()
    assert main(args) == 2
    err = capsys.readouterr().err
    assert "fingerprint mismatch" in err and "fix: rerun with --rebuild" in err
    assert "Traceback" not in err
    assert main([*args, "--rebuild"]) == 0


def test_an_index_replaced_between_check_and_load_is_a_run_error(mini, config, fakes,
                                                                 monkeypatch):
    """Another run may save a different index after the staleness check; the loaded index
    must still be the expected one."""
    from adr_store.retrieval import StoreIndex

    build("p1-struct-bc", mini, config)
    real = StoreIndex.load.__func__

    def load(cls, dir, **kw):
        idx = real(cls, dir, **kw)
        idx.fingerprint = "f" * 64
        return idx

    monkeypatch.setattr(StoreIndex, "load", classmethod(load))
    with pytest.raises(runner.RunError, match="--rebuild"):
        build("p1-struct-bc", mini, config)


@pytest.mark.parametrize("change", ["breadcrumb", "version"])
def test_an_index_saved_before_a_chunker_change_is_refused_then_rebuilt_from_the_cache(
        change, mini, config, fakes, monkeypatch):
    """The fingerprint covers what the chunks hold: a saved index from before a breadcrumb
    change (or a CHUNKER_VERSION bump) is stale; rebuilding it embeds nothing new when the
    embedded texts are unchanged (p1-struct embeds the body alone)."""
    from adr_store import chunking

    first = build("p1-struct", mini, config)
    assert first.source == "built" and first.index.dense.n_new > 0
    if change == "breadcrumb":
        real = chunking.breadcrumb
        monkeypatch.setattr(chunking, "breadcrumb",
                            lambda title, path: "Z > " + real(title, path))
    else:
        monkeypatch.setattr(chunking, "CHUNKER_VERSION", chunking.CHUNKER_VERSION + 1)
    with pytest.raises(runner.RunError, match="--rebuild"):
        build("p1-struct", mini, config)
    again = build("p1-struct", mini, config, rebuild=True)
    assert again.source == "built" and again.fingerprint != first.fingerprint
    assert again.index.dense.n_new == 0
    assert build("p1-struct", mini, config).source == "loaded"


def test_a_lexical_only_phase1_system_embeds_nothing(mini, config, fakes):
    full = build("p1-struct", mini, config)
    n_calls = sum(len(c._model.passage.calls) for c in fakes["caches"])
    lex = build("p1-struct", mini, config, lexical_only=True)
    assert sum(len(c._model.passage.calls) for c in fakes["caches"]) == n_calls
    assert lex.fingerprint != full.fingerprint and lex.run_config()["lexical_only"] is True
    assert lex.run_config()["fusion"] is None and lex.w is None
    for item in mini[1]:
        assert lex.retrieve(item.question) == lex.index.lexical_hits(item.question)[:10]


def test_rerank_top_comes_from_the_reranker_module(mini, config, fakes, monkeypatch):
    monkeypatch.setattr("adr_store.retrieval.rerank.RERANK_TOP", 7)
    assert build("p1-struct-bc-rr", mini, config).run_config()["rerank_top"] == 7
    assert build("p1-struct-bc", mini, config).run_config()["rerank_top"] is None


def test_a_reranker_model_that_cannot_be_loaded_is_a_run_error(tmp_path, fakes, monkeypatch,
                                                               capsys):
    from adr_store.retrieval import rerank

    def offline(model_name, cache_dir):
        raise ValueError("Could not load model from any source")

    monkeypatch.setattr(rerank, "load_cross_encoder", offline)
    monkeypatch.setattr(systems, "make_reranker", lambda config: rerank.CrossEncoderReranker(
        model_cache_dir=tmp_path / "no-models"))
    assert main(["retrieval", "mini", "--system", "p1-struct-bc-rr", "--split", "test",
                 "--out", str(tmp_path / "runs")]) == 2
    err = capsys.readouterr().err
    assert "Xenova/ms-marco-MiniLM-L-6-v2" in err and "not available offline" in err
    assert "run once online or drop the reranked system" in err
    assert "Traceback" not in err


# -- `adr-eval run` and the retrieval track ---------------------------------------------


def _forbid_model_clients(monkeypatch):
    import adr_eval.llm as llm

    def boom(*a, **kw):
        raise AssertionError("a model client was created")

    for name in ("AnthropicClient", "ClaudeCodeClient", "OpenAICompatibleClient",
                 "StubClient"):
        monkeypatch.setattr(getattr(llm, name), "__init__", boom)
    for name in ("make_client", "_role_clients", "stub_clients"):
        monkeypatch.setattr(runner, name, boom)


@pytest.mark.parametrize("name", P1)
def test_run_accepts_every_phase1_system(name, tmp_path, fakes, capsys):
    assert main(["run", "mini", "--system", name, "--split", "test", "--dry-run",
                 "--repeats", "1"]) == 0
    assert "dry run" in capsys.readouterr().out
    assert main(["run", "mini", "--system", name, "--split", "test", "--stub", "--repeats",
                 "1", "--out", str(tmp_path / "runs")]) == 0
    run_dir = next((tmp_path / "runs").iterdir())
    cfg = json.loads((run_dir / "config.json").read_text())
    assert cfg["system"] == name and cfg["retrieval"]["w_bc"] in systems.W_BC_GRID
    assert cfg["retrieval"]["prefix"] is (name != "p1-struct")
    assert cfg["w"] == cfg["retrieval"]["linear_w"] and len(cfg["fingerprint"]) == 64
    assert json.loads((run_dir / "compile.json").read_text())["fingerprint"] == cfg["fingerprint"]


def _retrieval(tmp_path, name, split="test", *extra) -> dict:
    out = tmp_path / "runs"
    assert main(["retrieval", "mini", "--system", name, "--split", split, "--out", str(out),
                 *extra]) == 0
    run_dir = sorted(out.iterdir(), key=lambda d: d.stat().st_mtime)[-1]
    assert (run_dir / "retrieval.md").read_text().startswith("# Retrieval: ")
    return json.loads((run_dir / "retrieval.json").read_text()) | {"dir": run_dir}


def test_the_retrieval_track_makes_no_model_client_and_writes_its_files(tmp_path, fakes,
                                                                        monkeypatch, capsys):
    _forbid_model_clients(monkeypatch)
    data = _retrieval(tmp_path, "p1-struct-bc-rr")
    assert "nDCG@10" in capsys.readouterr().out
    cfg = data["config"]
    assert cfg["system"] == "p1-struct-bc-rr" and cfg["metrics_version"] == 2
    assert cfg["track"] == "retrieval" and cfg["split"] == "test" and cfg["n_items"] == 7
    assert cfg["settings"]["rerank"] is True and len(cfg["fingerprint"]) == 64
    assert cfg["snapshot"] == runner.load_checked_corpus("mini").manifest.snapshot()
    assert cfg["settings"]["store_snapshot"] and cfg["wall_clock_s"] >= 0
    rows = {r["item_id"]: r for r in data["rows"]}
    assert set(rows) == {i.id for i in runner.load_golden(
        "mini", runner.load_checked_corpus("mini")) if i.split == "test"}
    assert rows["mini-insufficient-1"]["metrics"] is None
    r = rows["mini-factoid-1"]
    assert {"item_id", "qtype", "rarity", "ranked", "metrics"} <= set(r)
    assert {"recall@10", "ndcg@10", "mrr", "coverage@10", "tokens@10"} <= set(r["metrics"])
    pooled = data["summary"]["pooled"]
    assert pooled["n"] == 6 and pooled["ci"]["ndcg@10"]["n"] == 6
    tokens = pooled["ci"]["tokens@10"]
    assert tokens["n"] == 6 and tokens["mean"] == pytest.approx(pooled["tokens@10"])
    assert tokens["ci95"][0] <= pooled["tokens@10"] <= tokens["ci95"][1]
    for stratum in (*data["summary"]["by_rarity"].values(),
                    *data["summary"]["by_qtype"].values()):
        assert set(stratum["ci"]) == {"recall@10", "ndcg@10", "mrr", "coverage@10",
                                      "tokens@10"}
    md = (data["dir"] / "retrieval.md").read_text()
    pooled_row = next(line for line in md.splitlines() if line.startswith("| pooled |"))
    lo, hi = tokens["ci95"]
    assert f"{pooled['tokens@10']:.1f} [{lo:.1f}, {hi:.1f}]" in pooled_row
    assert set(data["summary"]) == {"pooled", "by_rarity", "by_qtype", "by_rarity_qtype"}


@pytest.mark.slow
def test_the_retrieval_track_of_a_baseline_makes_no_model_client(tmp_path, monkeypatch):
    _forbid_model_clients(monkeypatch)
    data = _retrieval(tmp_path, "baseline-linear")
    assert data["config"]["settings"]["fusion"] == "linear"
    assert data["config"]["fingerprint"] == RECORDED["fingerprint"]
    rows = {r["item_id"]: r for r in data["rows"]}
    for item_id, row in rows.items():
        assert row["ranked"] == [c for c, _ in RECORDED["rankings"][item_id]["baseline-linear"]]


def test_retrieval_compare_gives_paired_holm_corrected_differences(tmp_path, fakes, capsys):
    a = _retrieval(tmp_path, "p1-struct")
    b = _retrieval(tmp_path, "p1-struct-bc")
    capsys.readouterr()
    assert main(["retrieval-compare", a["dir"].name, b["dir"].name,
                 "--out", str(tmp_path / "runs")]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Retrieval comparison: p1-struct-bc minus p1-struct\n")
    assert "Warning" not in out
    c = json.loads((a["dir"] / f"compare-{b['dir'].name}.json").read_text())
    assert set(c["metrics"]) == {"recall@10", "ndcg@10", "mrr", "coverage@10"}
    assert c["n_pairs"] == 6 and c["difference"] == "run_b - run_a"
    assert (c["lexical_only_a"], c["lexical_only_b"]) == (False, False)
    for m in c["metrics"].values():
        assert m["p_holm"] >= m["p"] and m["mean_diff"] == pytest.approx(m["b"] - m["a"])


def test_retrieval_compare_carries_lexical_only_and_refuses_mixed_runs(tmp_path, fakes,
                                                                        capsys):
    a = _retrieval(tmp_path, "p1-struct")
    b = _retrieval(tmp_path, "p1-struct-bc", "test", "--lexical-only")
    c = _retrieval(tmp_path, "p1-struct", "test", "--lexical-only")
    out = str(tmp_path / "runs")
    capsys.readouterr()
    assert main(["retrieval-compare", a["dir"].name, b["dir"].name, "--out", out]) == 2
    err = capsys.readouterr().err
    assert "lexical-only" in err and "--allow-mixed" in err
    assert not (a["dir"] / f"compare-{b['dir'].name}.json").exists()
    assert main(["retrieval-compare", a["dir"].name, b["dir"].name, "--out", out,
                 "--allow-mixed"]) == 0
    md = capsys.readouterr().out
    first, heading = [line for line in md.splitlines() if line][:2]
    assert first.startswith("> **Warning:**") and "lexical-only" in first
    assert heading == "# Retrieval comparison: p1-struct-bc (lexical only) minus p1-struct"
    data = json.loads((a["dir"] / f"compare-{b['dir'].name}.json").read_text())
    assert (data["lexical_only_a"], data["lexical_only_b"]) == (False, True)
    assert data["allow_mixed"] is True
    assert main(["retrieval-compare", c["dir"].name, b["dir"].name, "--out", out]) == 0
    md = capsys.readouterr().out
    assert md.startswith("# Retrieval comparison: p1-struct-bc (lexical only) minus "
                         "p1-struct (lexical only)\n") and "Warning" not in md


def test_retrieval_compare_refuses_runs_on_other_golden_sets(tmp_path, fakes, capsys):
    a = _retrieval(tmp_path, "p1-struct")
    b = _retrieval(tmp_path, "p1-struct-bc")
    path = b["dir"] / "retrieval.json"
    data = json.loads(path.read_text())
    data["config"]["golden_sha256"] = "0" * 64
    path.write_text(json.dumps(data))
    capsys.readouterr()
    assert main(["retrieval-compare", a["dir"].name, b["dir"].name,
                 "--out", str(tmp_path / "runs")]) == 2
    assert "golden" in capsys.readouterr().err


def test_retrieval_compare_refuses_other_metrics_versions_and_splits(tmp_path, fakes, capsys):
    a = _retrieval(tmp_path, "p1-struct")
    b = _retrieval(tmp_path, "p1-struct", "dev")
    out = str(tmp_path / "runs")
    assert main(["retrieval-compare", a["dir"].name, b["dir"].name, "--out", out]) == 2
    assert "different splits" in capsys.readouterr().err
    c = _retrieval(tmp_path, "p1-struct")
    path = c["dir"] / "retrieval.json"
    data = json.loads(path.read_text())
    data["config"]["metrics_version"] = 1
    path.write_text(json.dumps(data))
    assert main(["retrieval-compare", a["dir"].name, c["dir"].name, "--out", out]) == 2
    assert "different metrics versions" in capsys.readouterr().err
    assert main(["retrieval-compare", a["dir"].name, "nope", "--out", out]) == 2


# -- Phase 2 configurations (spec §10.1) ----------------------------------------------------

P2 = ("p2-identity", "p2-appl", "p2-dedup", "p2-default")


@pytest.fixture
def p2fakes(fakes, monkeypatch):
    """`fakes`, and the same fake embedding model for the `adr_store` tools the Phase 2
    systems search through."""
    from adr_store import tools

    monkeypatch.setattr(tools, "make_embedding_cache",
                        lambda path=None, *, threads=1: fake_cache(Path(path)))
    return fakes


@pytest.fixture
def p2config(config, tmp_path, monkeypatch):
    monkeypatch.setattr(systems, "PHASE1_SUMMARIES", tmp_path / "summaries")
    return {**config, "p2_store_dir": str(tmp_path / "store-p2")}


def test_the_phase2_systems_are_registered_apart_from_phase1():
    assert systems.P2_NAMES == P2
    assert systems.ALL_NAMES == (*systems.NAMES, *P2, *systems.P3_NAMES)
    assert set(systems.P2_SPECS) == set(P2)
    f = {n: systems.P2_SPECS[n].filters for n in P2}
    assert f["p2-identity"].include_superseded and f["p2-dedup"].include_superseded
    assert not f["p2-appl"].include_superseded and not f["p2-default"].include_superseded
    assert [systems.P2_SPECS[n].as_of for n in P2] == [False, True, False, True]
    assert [systems.P2_SPECS[n].dedup for n in P2] == [False, False, True, True]


def test_a_phase2_system_copies_the_store_derives_overlays_and_reuses_the_phase1_index(
        mini, p2config, p2fakes):
    from adr_store import applicability, dedup
    from adr_store.retrieval.index import chunk_content_sha256

    p1 = build("p1-struct-bc", mini, p2config)
    p2 = build("p2-default", mini, p2config)
    path = Path(p2config["p2_store_dir"]) / "mini"
    assert (path / "HEAD").read_text() == (p1.store_path / "HEAD").read_text()
    assert p2.fingerprint == p1.fingerprint and p2.w == p1.w and p2.accepts_as_of
    idx = p2.tools.active_index()
    app = applicability.load_overlay(path, idx.snapshot, curation=None)
    dd = dedup.load_overlay(path, idx.snapshot, idx.chunker,
                            chunk_content_sha256(idx.chunks.values()))
    assert app is not None and dd is not None
    cfg = p2.run_config()
    assert cfg["store"].endswith("store-p2/mini") and cfg["store_snapshot"] == idx.snapshot
    assert cfg["phase1_system"] == "p1-struct-bc" and cfg["caller"] is None
    assert cfg["acl"] is None and cfg["as_of_from_item"] is True
    assert cfg["filters"] == applicability.Filters().to_dict()
    assert (cfg["applicability"], cfg["dedup"]) == (app.overlay_id, dd.overlay_id)
    assert (cfg["w_bc"], cfg["linear_w"]) == (p1.index.settings.w_bc, p1.w)
    assert set(p2.chunks) == set(p1.chunks)
    # a second build loads the copy and its overlays as they are
    again = build("p2-identity", mini, p2config)
    assert again.run_config()["dedup"] is None and again.run_config()["applicability"] == \
        app.overlay_id
    assert again.run_config()["filters"]["include_superseded"] is True


def test_a_phase2_system_refuses_a_recorded_phase1_run_it_does_not_reproduce(
        mini, p2config, p2fakes):
    p1 = build("p1-struct-bc", mini, p2config)
    summaries = systems.PHASE1_SUMMARIES
    recorded = {"config": {"system": "p1-struct-bc", "lexical_only": False, "w": p1.w,
                           "fingerprint": p1.fingerprint,
                           "settings": {"w_bc": p1.index.settings.w_bc,
                                        "store_snapshot": p1.index.snapshot}}}
    d = summaries / "mini-p1-struct-bc-dev-retrieval-20261113T000000"
    d.mkdir(parents=True)
    (d / "retrieval.json").write_text(json.dumps(recorded))
    other = summaries / "mini-p1-struct-bc-rr-dev-retrieval-20261113T000000"  # not the system
    other.mkdir()
    (other / "retrieval.json").write_text(json.dumps({"config": {"w": 0.123}}))
    assert build("p2-identity", mini, p2config).run_config()["phase1_recorded"] == [d.name]
    recorded["config"]["w"] = 0.5 if p1.w != 0.5 else 0.25
    (d / "retrieval.json").write_text(json.dumps(recorded))
    with pytest.raises(runner.RunError, match=f"(?s){d.name}.*w"):
        build("p2-identity", mini, p2config)


# -- recorded Phase 1 tuning when the golden items are gone (Phase 4 ruling P56) -------------


def _record_tuning(path: Path, corpus: str, s, w_bc: int, w: float) -> dict:
    """Write a tuning file at `path` recording `w_bc` and `w` for `corpus` from a run named
    after it, with the fingerprint `s`'s index has at that `w_bc`."""
    idx = s.index.with_settings(w_bc=w_bc)
    entry = {"w_bc": w_bc, "w": w, "run": f"{corpus}-p1-struct-bc-dev-retrieval-20261113T000000",
             "store_snapshot": idx.snapshot, "fingerprint": idx.fingerprint,
             "tuning": {"split": "dev", "n_items": 7, "metric": "ndcg@10", "metrics_version": 2,
                        "best_w_bc": w_bc, "best_w": w, "best_ndcg@10": 0.5}}
    path.write_text(json.dumps({"ruling": "P56", "systems": {"p1-struct-bc": {corpus: entry}}}))
    return entry


def _other(tuned, grid):
    return next(x for x in grid if x != tuned)


def test_without_golden_items_the_reference_takes_the_recorded_tuning(
        mini, config, fakes, tmp_path, monkeypatch):
    loaded = mini[0]
    tuned = build("p1-struct-bc", mini, config)
    w_bc, w = _other(tuned.index.settings.w_bc, systems.W_BC_GRID), _other(tuned.w, _GRID)
    monkeypatch.setattr(systems, "PHASE1_TUNING", tmp_path / "phase1_tuning.json")
    entry = _record_tuning(systems.PHASE1_TUNING, "mini", tuned, w_bc, w)
    monkeypatch.setattr(systems, "tune_store", lambda *a: pytest.fail("tuned"))
    s = systems.build("p1-struct-bc", "mini", loaded, None, None, config)
    assert (s.index.settings.w_bc, s.w) == (w_bc, w)
    assert s.fingerprint == entry["fingerprint"]
    t = s.run_config()["tuning"]
    assert t["source"] == "recorded" and t["recorded_run"] == entry["run"]
    assert t["ruling"] == "P56"
    assert t["recorded_in"] == runner._display_path(systems.PHASE1_TUNING)
    assert (t["best_w_bc"], t["best_w"]) == (w_bc, w)
    assert (s.run_config()["w_bc"], s.run_config()["linear_w"]) == (w_bc, w)


def test_with_golden_items_the_reference_tunes_and_ignores_the_recorded_tuning(
        mini, config, fakes, tmp_path, monkeypatch):
    tuned = build("p1-struct-bc", mini, config)
    monkeypatch.setattr(systems, "PHASE1_TUNING", tmp_path / "phase1_tuning.json")
    _record_tuning(systems.PHASE1_TUNING, "mini", tuned,
                   _other(tuned.index.settings.w_bc, systems.W_BC_GRID), _other(tuned.w, _GRID))
    again = build("p1-struct-bc", mini, config)
    assert (again.index.settings.w_bc, again.w) == (tuned.index.settings.w_bc, tuned.w)
    assert again.run_config() == tuned.run_config() and "source" not in again.tuning


def test_without_golden_items_or_a_recorded_entry_the_reference_is_refused(
        mini, config, fakes, tmp_path, monkeypatch):
    loaded = mini[0]
    monkeypatch.setattr(systems, "PHASE1_TUNING", tmp_path / "phase1_tuning.json")
    (tmp_path / "phase1_tuning.json").write_text(json.dumps(
        {"systems": {"p1-struct-bc": {"bench": {"w_bc": 1, "w": 0.7}}}}))
    with pytest.raises(runner.RunError, match="(?s)records no p1-struct-bc tuning of mini.*P56"):
        systems.build("p1-struct-bc", "mini", loaded, None, None, config)
    with pytest.raises(runner.RunError, match="records no p1-struct-bc-rr tuning of mini"):
        systems.build("p1-struct-bc-rr", "mini", loaded, None, None, config)
    with pytest.raises(runner.RunError, match="lexical-only"):
        systems.build("p1-struct-bc", "mini", loaded, None, None, config, lexical_only=True)
    (tmp_path / "phase1_tuning.json").unlink()
    with pytest.raises(runner.RunError, match="records no p1-struct-bc tuning of mini"):
        systems.build("p1-struct-bc", "mini", loaded, None, None, config)


def test_a_missing_recorded_entry_is_refused_before_any_index_work(mini, config, fakes,
                                                                    tmp_path, monkeypatch):
    def no_store(*a, **k):
        raise AssertionError("the store was opened before the refusal")

    monkeypatch.setattr(systems, "PHASE1_TUNING", tmp_path / "none.json")
    monkeypatch.setattr(systems, "ensure_store", no_store)
    with pytest.raises(runner.RunError, match="records no p1-struct-bc tuning"):
        systems.build("p1-struct-bc", "mini", mini[0], None, None, config)


def test_a_malformed_recorded_tuning_is_a_run_error(mini, config, fakes, tmp_path,
                                                    monkeypatch):
    path = tmp_path / "phase1_tuning.json"
    monkeypatch.setattr(systems, "PHASE1_TUNING", path)
    path.write_text("{not json")
    with pytest.raises(runner.RunError, match="not valid JSON"):
        systems.build("p1-struct-bc", "mini", mini[0], None, None, config)
    path.write_text(json.dumps({"systems": {"p1-struct-bc": {"mini": {"w_bc": 1, "w": 0.5}}}}))
    with pytest.raises(runner.RunError, match="lacks run, tuning"):
        systems.build("p1-struct-bc", "mini", mini[0], None, None, config)


def test_recorded_tuning_of_another_index_is_refused(mini, config, fakes, tmp_path,
                                                     monkeypatch):
    tuned = build("p1-struct-bc", mini, config)
    monkeypatch.setattr(systems, "PHASE1_TUNING", tmp_path / "phase1_tuning.json")
    entry = _record_tuning(systems.PHASE1_TUNING, "mini", tuned, 1, 0.5)
    entry["fingerprint"] = "0" * 64
    systems.PHASE1_TUNING.write_text(json.dumps({"systems": {"p1-struct-bc": {"mini": entry}}}))
    with pytest.raises(runner.RunError, match=f"(?s){entry['run']}.*fingerprint"):
        systems.build("p1-struct-bc", "mini", mini[0], None, None, config)


def test_a_phase2_system_without_golden_items_reuses_the_recorded_tuning(
        mini, p2config, p2fakes, tmp_path, monkeypatch):
    tuned = build("p1-struct-bc", mini, p2config)
    monkeypatch.setattr(systems, "PHASE1_TUNING", tmp_path / "phase1_tuning.json")
    entry = _record_tuning(systems.PHASE1_TUNING, "mini", tuned, 2, 0.6)
    p2 = systems.build("p2-default", "mini", mini[0], None, None, p2config)
    cfg = p2.run_config()
    assert (cfg["w_bc"], cfg["linear_w"]) == (2, 0.6) and p2.fingerprint == entry["fingerprint"]
    assert cfg["tuning"]["source"] == "recorded"
    assert cfg["tuning"]["recorded_run"] == entry["run"]


def test_the_committed_phase1_tuning_is_the_recorded_runs():
    """config/phase1_tuning.json copies each corpus's p1-struct-bc dev run (P56): the weights,
    store snapshot, fingerprint and tuning record of the run it names, which every committed
    p1-struct-bc retrieval summary of the corpus shares."""
    recorded = json.loads(systems.PHASE1_TUNING.read_text(encoding="utf-8"))
    entries = recorded["systems"]["p1-struct-bc"]
    assert set(entries) == set(systems.RECORDED_CORPORA)
    want = {"bench": (1, 0.7), "research": (3, 0.9), "gov": (2, 1.0)}
    for corpus, e in entries.items():
        assert (e["w_bc"], e["w"]) == want[corpus]
        run = systems.PHASE1_SUMMARIES / e["run"] / "retrieval.json"
        cfg = json.loads(run.read_text(encoding="utf-8"))["config"]
        assert cfg["system"] == "p1-struct-bc" and cfg["split"] == "dev"
        assert (cfg["settings"]["w_bc"], cfg["w"]) == (e["w_bc"], e["w"])
        assert cfg["settings"]["tuning"] == e["tuning"]
        assert cfg["settings"]["store_snapshot"] == e["store_snapshot"]
        assert cfg["fingerprint"] == e["fingerprint"]
        for path in systems.phase1_summaries(corpus):
            other = json.loads(path.read_text(encoding="utf-8"))["config"]
            assert (other["settings"]["w_bc"], other["w"], other["fingerprint"]) == (
                e["w_bc"], e["w"], e["fingerprint"])


def test_the_measured_caller_is_the_auditor_and_tests_default_to_none():
    """config/eval.json names the measured caller (Task 8); the tests' config has none, so
    the 2A tests keep searching without the ACL layer unless they opt in."""
    shipped = json.loads((runner.CONFIG_PATH).read_text(encoding="utf-8"))
    assert shipped["p2_caller"] == "user:auditor"
    assert runner.load_config()["p2_caller"] is None


def test_a_phase2_system_searches_as_the_configured_caller(mini, p2config, p2fakes):
    """With `p2_caller` the configuration searches through the ACL layer as that caller
    (indexing stays an operator call without it); the run config records the caller and the
    ACL snapshot; a store without an ACL snapshot, or an unknown caller, is refused before
    any item is searched."""
    from adr_store import acl

    plain = build("p2-default", mini, p2config)  # copies the store, no caller
    path = Path(p2config["p2_store_dir"]) / "mini"
    cfg = {**p2config, "p2_caller": "user:auditor"}
    with pytest.raises(runner.RunError, match=r"(?s)F1.*adr acl sync --store"):
        build("p2-default", mini, cfg)
    res = acl.sync(path)
    p2 = build("p2-default", mini, cfg)
    assert p2.caller == "user:auditor" and p2.searcher is not p2.tools
    rc = p2.run_config()
    assert rc["caller"] == "user:auditor"
    assert rc["acl"]["acl_snapshot"] == res.acl_snapshot and rc["acl"]["sequence"] == 1
    assert rc["acl"]["visible_docs"] == rc["acl"]["store_docs"] == len(mini[0].docs)
    assert p2.fingerprint == plain.fingerprint and set(p2.chunks) == set(plain.chunks)
    log = path / "log" / "retrieval.jsonl"
    before = len(log.read_text(encoding="utf-8").splitlines())
    for item in mini[1]:
        assert [c for c, _ in p2.retrieve(item.question, item.as_of)] == \
            [c for c, _ in plain.retrieve(item.question, item.as_of)]
    lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()[before:]]
    mine = [x for x in lines if x["caller"] is not None]
    assert len(mine) == len(mini[1]) == len(lines) - len(mine)  # and the plain searches'
    assert {(x["caller"], x["acl_decision"], x["acl_snapshot"]) for x in mine} == {
        ("user:auditor", "allowed", res.acl_snapshot)}
    assert {x["acl_decision"] for x in lines if x["caller"] is None} == {"off"}
    with pytest.raises(runner.RunError, match="F4"):
        build("p2-default", mini, {**p2config, "p2_caller": "user:ghost"})


def test_p2_identity_never_uses_the_caller(mini, p2config, p2fakes, tmp_path, capsys):
    """p2-identity is every Phase 2 layer off, the ACL layer included (ruling, Task 8 fix
    round): with `p2_caller` set it still searches without the ACL layer (the Phase 1
    matrix-product path), needs no ACL snapshot, and records no caller."""
    cfg = {**p2config, "p2_caller": "user:auditor"}
    p2 = build("p2-identity", mini, cfg)  # the copied store has no ACL snapshot: no refusal
    assert p2.caller is None and p2.acl is None and p2.searcher is p2.tools
    rc = p2.run_config()
    assert (rc["caller"], rc["acl"]) == (None, None)
    p1 = build("p1-struct-bc", mini, p2config)
    for item in mini[1]:
        assert p2.retrieve(item.question) == p1.retrieve(item.question)  # scores bit for bit
    with pytest.raises(runner.RunError, match="F1"):
        build("p2-appl", mini, cfg)  # the other configurations still search as the caller


def test_a_phase2_store_of_other_documents_is_refused(mini, p2config, p2fakes):
    from adr_store.store import Store

    build("p2-identity", mini, p2config)
    path = Path(p2config["p2_store_dir"]) / "mini"
    full = Store.open(path)
    Store(path, None, {d: full._records[d] for d in full.doc_ids()[:2]}).commit()
    with pytest.raises(runner.RunError, match="(?s)other documents.*remove"):
        build("p2-identity", mini, p2config)


@pytest.mark.parametrize("split", ["dev", "test"])
def test_p2_identity_equals_p1_struct_bc_on_mini(split, tmp_path, p2fakes, capsys):
    """Criterion A5 in CI: ranked ids and exact scores of every item, dev and test."""
    a = _retrieval(tmp_path, "p1-struct-bc", split)
    b = _retrieval(tmp_path, "p2-identity", split)
    ra, rb = ({r["item_id"]: r for r in x["rows"]} for x in (a, b))
    assert set(ra) == set(rb) and ra
    for item_id, row in ra.items():
        assert rb[item_id]["ranked"] == row["ranked"]
        assert rb[item_id]["scores"] == row["scores"]
    assert b["config"]["fingerprint"] == a["config"]["fingerprint"]
    capsys.readouterr()
    assert main(["retrieval-identical", str(a["dir"]), str(b["dir"])]) == 0
    assert "identical" in capsys.readouterr().out


@pytest.mark.parametrize("split", ["dev", "test"])
def test_p2_appl_equals_p1_struct_bc_on_mini_but_the_dated_item_finds_nothing(
        split, tmp_path, p2fakes, capsys):
    """Mini has no chains, so the default filter excludes nothing; its documents' dates are
    unknown, so `as_of` admits none of them (unknown never matches)."""
    a = _retrieval(tmp_path, "p1-struct-bc", split)
    b = _retrieval(tmp_path, "p2-appl", split)
    ra, rb = ({r["item_id"]: r for r in x["rows"]} for x in (a, b))
    dated = {i for i, r in ra.items() if r["qtype"] == "policy_asof"}
    assert len(dated) == 1
    for item_id, row in rb.items():
        if item_id in dated:
            assert row["ranked"] == [] and row["as_of"] is not None
            assert ra[item_id]["ranked"]
        else:
            assert (row["ranked"], row["scores"]) == (ra[item_id]["ranked"],
                                                      ra[item_id]["scores"])
            assert row["as_of"] is None
    assert "as_of" not in next(iter(ra.values()))
    capsys.readouterr()
    assert main(["retrieval-identical", str(a["dir"]), str(b["dir"])]) == 1
    out = capsys.readouterr().out
    assert "1 of" in out and next(iter(dated)) in out


def _forge_one_cluster(path: Path, idx) -> str:
    """Replace the p2 store's dedup overlay by one joining every chunk into one near cluster
    (mini has no copies), so collapse would change every ranking."""
    import hashlib

    from adr_store import dedup
    from adr_store.retrieval.index import chunk_content_sha256

    members = sorted(idx.chunks)
    edges = [(i, i + 1, 0.95) for i in range(len(members) - 1)]
    cluster = dedup.Cluster(cluster_id=hashlib.sha256("\n".join(members).encode()).hexdigest(),
                            members=members, kind="near", min_jaccard=0.95, edges=edges)
    overlay = dedup.DedupOverlay(format_version="0.1", snapshot=idx.snapshot,
                                 chunker=idx.chunker,
                                 chunk_content_sha256=chunk_content_sha256(idx.chunks.values()),
                                 params=dedup.PARAMS, clusters=[cluster], stats={})
    dedup.overlay_path(path, idx.snapshot, idx.chunker,
                       chunk_content_sha256(idx.chunks.values())).unlink()
    return dedup.write_overlay(path, overlay)[0]


def test_p2_identity_equals_p1_struct_bc_even_with_a_dedup_overlay_that_collapses(
        mini, p2config, p2fakes):
    """`p2-identity` and `p2-appl` pass dedup=False (never None), so an overlay in the store
    does not change them; `p2-dedup` and `p2-default` pass dedup=True."""
    p1 = build("p1-struct-bc", mini, p2config)
    first = build("p2-identity", mini, p2config)
    forged = _forge_one_cluster(Path(p2config["p2_store_dir"]) / "mini",
                                first.tools.active_index())
    calls = []
    for name in P2:
        s = build(name, mini, p2config)
        assert s.run_config()["dedup_overlay"] == forged
        real = s.tools.search
        s.tools.search = lambda *a, real=real, name=name, **kw: calls.append(
            (name, kw["dedup"])) or \
            real(*a, **kw)
        for item in mini[1]:
            got = s.retrieve(item.question)
            if name in ("p2-identity", "p2-appl"):
                assert got == p1.retrieve(item.question)
            else:
                assert len(got) == 1  # one cluster: one slot
    assert {(n, d) for n, d in calls} == {("p2-identity", False), ("p2-appl", False),
                                          ("p2-dedup", True), ("p2-default", True)}


def test_p2_compare_writes_slots_subsets_and_verdicts(tmp_path, p2fakes, capsys):
    a = _retrieval(tmp_path, "p1-struct-bc")
    b = _retrieval(tmp_path, "p2-default")
    store = systems.p2_store_dir(runner.load_config(), "mini")
    out = tmp_path / "runs"
    capsys.readouterr()
    assert main(["p2-compare", a["dir"].name, b["dir"].name, "--store", str(store),
                 "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("# Phase 2 comparison: p2-default minus p1-struct-bc")
    d = out / f"p2-compare-{a['dir'].name}--{b['dir'].name}"
    c = json.loads((d / "compare.json").read_text())
    assert (d / "compare.md").read_text().startswith("# Phase 2 comparison")
    assert c["margin"] == 0.02 and c["n_resamples"] == 10_000 and c["seed"] == 20261108
    # mini: one dated test item (which p2-default answers with nothing), no chains
    assert c["subset_sizes"] == {"asof": 1, "in_force": 5, "superseded_only": 0, "scored": 6}
    assert c["criteria"]["A4"] == {"subset": "in_force", "pass": True, "n": 5}
    assert c["subsets"]["in_force"]["keys"]["ndcg@10"]["mean_diff"] == 0.0
    assert c["criteria"]["A3"]["subset"] == "asof"
    assert set(c["slots"]) == {"a", "b"}
    assert c["slots"]["b"]["asof"]["n_slots"] == 0
    assert c["slots"]["a"]["all"]["superseded_slots"] == 0
    assert c["applicability"] and c["dedup"]
    # a run of another store snapshot is refused
    path = b["dir"] / "retrieval.json"
    data = json.loads(path.read_text())
    data["config"]["settings"]["store_snapshot"] = "0" * 64
    path.write_text(json.dumps(data))
    assert main(["p2-compare", a["dir"].name, b["dir"].name, "--store", str(store),
                 "--out", str(out)]) == 2
    assert "not the store's HEAD" in capsys.readouterr().err


def test_p2_identity_slot_stats_equal_p1_struct_bc_s_on_dated_items(tmp_path, p2fakes):
    """p2-identity takes a dated item's date but does not apply it, so its rows record none
    and its slots are counted in its own view (the Phase 1 one), as p1-struct-bc's are: with
    one cluster joining every chunk, a dated row counted under its date would admit nothing
    and show no duplicates."""
    import shutil

    from adr_eval import phase2

    a = _retrieval(tmp_path, "p1-struct-bc")
    b = _retrieval(tmp_path, "p2-identity")
    dated = [r for r in b["rows"] if r["qtype"] == "policy_asof"]
    assert dated and all(r["as_of"] is None for r in b["rows"])
    store = tmp_path / "store-copy"
    shutil.copytree(systems.p2_store_dir(runner.load_config(), "mini"), store)
    from adr_store.tools import Tools

    _forge_one_cluster(store, Tools(store).active_index())
    c = phase2.compare(a["dir"], b["dir"], store)
    assert c["subset_sizes"]["asof"] == 1
    assert c["slots"]["a"]["asof"]["duplicate_slots"] > 0
    assert c["slots"]["a"] == c["slots"]["b"]
    # a run whose rows record a date its system did not apply (an older p2-identity run)
    # is refused rather than counted in another view
    path = b["dir"] / "retrieval.json"
    data = json.loads(path.read_text())
    for r in data["rows"]:
        if r["qtype"] == "policy_asof":
            r["as_of"] = "2024-01-01"
    path.write_text(json.dumps(data))
    with pytest.raises(runner.RunError, match="as_of"):
        phase2.compare(a["dir"], b["dir"], store)


def _set(path: Path, edit) -> None:
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data))


def _chunker(**kw):
    def edit(d):
        d["config"]["settings"]["chunker"] = {**d["config"]["settings"]["chunker"], **kw}
    return edit


def _scored_row(d) -> dict:
    return next(r for r in d["rows"] if r["metrics"] and r["qtype"] != "insufficient")


@pytest.mark.parametrize("edit_a,edit_b,match", [
    (None, lambda d: d["config"].update(corpus="gov"), "different corpus"),
    (None, lambda d: d["config"].update(split="dev"), "different split"),
    (None, lambda d: d["config"].update(golden_sha256="0" * 64), "different golden_sha256"),
    (lambda d: d["config"].update(golden_sha256="0" * 64),
     lambda d: d["config"].update(golden_sha256="0" * 64), "changed since the runs"),
    (None, lambda d: d["config"].update(metrics_version=1), "different metrics_version"),
    (None, _chunker(max_tokens=300), "different chunkers"),
    (_chunker(version="0"), _chunker(version="0"), "not this code's"),
    (None, lambda d: d["rows"][0]["ranked"].append("0" * 64), "not chunks of the store"),
    (None, lambda d: _scored_row(d).update(metrics=None), "lack metrics"),
], ids=["corpus", "split", "golden", "golden-changed", "metrics-version", "chunker",
        "chunker-not-this-code", "unknown-chunk", "missing-metrics"])
def test_p2_compare_refuses_runs_it_cannot_compare(tmp_path, p2fakes, capsys, edit_a,
                                                   edit_b, match):
    from adr_eval import phase2

    a = _retrieval(tmp_path, "p1-struct-bc")
    b = _retrieval(tmp_path, "p2-default")
    store = systems.p2_store_dir(runner.load_config(), "mini")
    assert phase2.compare(a["dir"], b["dir"], store)["corpus"] == "mini"  # as made: compared
    for edit, run in ((edit_a, a), (edit_b, b)):
        if edit is not None:
            _set(run["dir"] / "retrieval.json", edit)
    with pytest.raises(runner.RunError, match=match):
        phase2.compare(a["dir"], b["dir"], store)
    capsys.readouterr()
    assert main(["p2-compare", str(a["dir"]), str(b["dir"]), "--store", str(store),
                 "--out", str(tmp_path / "cmp")]) == 2
    assert match in capsys.readouterr().err
    assert not (tmp_path / "cmp").exists()


def test_a_phase2_store_copy_that_loses_a_race_uses_the_winner_s(mini, p2config, p2fakes,
                                                                 monkeypatch):
    """Two builders copy the Phase 1 store at once: each copies into its own part
    directory and renames it into place; the one that loses uses the winner's copy."""
    import shutil

    p1 = build("p1-struct-bc", mini, p2config)
    path = Path(p2config["p2_store_dir"]) / "mini"
    real = shutil.copytree
    calls = []

    def racing(src, dst, *a, **kw):
        if Path(src) != p1.store_path:  # another copy (an index save)
            return real(src, dst, *a, **kw)
        calls.append(Path(dst))
        if len(calls) == 1:  # another builder finishes its copy first
            real(src, path, **kw)
            (path / "winner").write_text("")
        return real(src, dst, **kw)

    monkeypatch.setattr(shutil, "copytree", racing)
    p2 = build("p2-identity", mini, p2config)
    assert calls and calls[0] != path and calls[0].parent == path.parent
    assert (path / "winner").is_file() and p2.tools.store_path == path
    assert (path / "HEAD").read_text() == (p1.store_path / "HEAD").read_text()
    assert sorted(p.name for p in path.parent.iterdir()) == ["mini"]  # no part left


def test_an_interrupted_phase2_store_copy_leaves_no_store(mini, p2config, p2fakes,
                                                          monkeypatch):
    import shutil

    p1 = build("p1-struct-bc", mini, p2config)
    path = Path(p2config["p2_store_dir"]) / "mini"
    real = shutil.copytree

    def failing(src, dst, *a, **kw):
        if Path(src) != p1.store_path:
            return real(src, dst, *a, **kw)
        real(src, dst, *a, **kw)  # the whole copy, HEAD included, then the failure
        raise OSError("no space left on device")

    monkeypatch.setattr(shutil, "copytree", failing)
    with pytest.raises(runner.RunError, match="no space left"):
        build("p2-identity", mini, p2config)
    assert not path.exists() and list(path.parent.iterdir()) == []
    monkeypatch.setattr(shutil, "copytree", real)
    assert build("p2-identity", mini, p2config).tools.store_path == path


def test_the_recorded_corpora_need_a_committed_phase1_summary(monkeypatch, tmp_path):
    from types import SimpleNamespace

    p1 = SimpleNamespace(w=0.5, fingerprint="f" * 64, index=SimpleNamespace(
        settings=SimpleNamespace(w_bc=1), snapshot="5" * 64))
    monkeypatch.setattr(systems, "PHASE1_SUMMARIES", tmp_path / "none")
    for corpus in ("gov", "research", "bench"):
        with pytest.raises(runner.RunError, match=f"(?s)no committed.*{corpus}"):
            systems._check_recorded(corpus, p1, lexical_only=False)
        assert systems._check_recorded(corpus, p1, lexical_only=True) == []
    assert systems._check_recorded("mini", p1, lexical_only=False) == []
    monkeypatch.undo()
    for corpus in systems.RECORDED_CORPORA:  # the committed summaries are there
        assert list(systems.PHASE1_SUMMARIES.glob(
            f"{corpus}-p1-struct-bc-*-retrieval-*/retrieval.json"))


def test_p2_compare_says_when_the_store_has_no_overlay(tmp_path, p2fakes):
    """Without a dedup or applicability overlay the counts that need it are None, and the
    comparison says why (not silently)."""
    import shutil

    from adr_eval import phase2

    a = _retrieval(tmp_path, "p1-struct-bc")
    b = _retrieval(tmp_path, "p2-identity")
    store = tmp_path / "store-copy"
    shutil.copytree(systems.p2_store_dir(runner.load_config(), "mini"), store)
    shutil.rmtree(store / "dedup")
    c = phase2.compare(a["dir"], b["dir"], store)
    assert c["dedup"] is None and c["slots"]["a"]["all"]["duplicate_slots"] is None
    assert any("no dedup overlay" in n and "adr dedup build" in n for n in c["notes"])
    md = phase2.render_compare_markdown(c)
    assert "no dedup overlay" in md and "duplicate" in md
    shutil.rmtree(store / "applicability")
    c = phase2.compare(a["dir"], b["dir"], store)
    assert c["applicability"] is None and c["slots"]["a"]["all"]["superseded_slots"] is None
    assert any("no applicability overlay" in n for n in c["notes"])
    # with both overlays there is nothing to say
    full = phase2.compare(a["dir"], b["dir"], systems.p2_store_dir(runner.load_config(),
                                                                   "mini"))
    assert full["notes"] == []


# -- ids a re-pin changed (Phase 4 ruling P57) ------------------------------------------------


def _write_summary(summaries: Path, corpus: str, w, w_bc, snapshot, fingerprint) -> Path:
    d = summaries / f"{corpus}-p1-struct-bc-dev-retrieval-20261113T000000"
    d.mkdir(parents=True, exist_ok=True)
    (d / "retrieval.json").write_text(json.dumps({"config": {
        "system": "p1-struct-bc", "lexical_only": False, "w": w, "fingerprint": fingerprint,
        "settings": {"w_bc": w_bc, "store_snapshot": snapshot}}}))
    return d


def _write_map(path: Path, corpus: str, pairs: list[tuple[str, str]]) -> None:
    path.write_text(json.dumps({"ruling": "P57", "corpora": {corpus: {"ids": [
        {"what": "x", "recorded": a, "rebuilt": b} for a, b in pairs]}}}))


def test_a_summary_recorded_before_a_repin_is_checked_through_the_id_map(
        mini, p2config, p2fakes, monkeypatch, tmp_path):
    p1 = build("p1-struct-bc", mini, p2config)
    old_snap, old_fp = "a" * 64, "b" * 64
    d = _write_summary(systems.PHASE1_SUMMARIES, "mini", p1.w, p1.index.settings.w_bc,
                       old_snap, old_fp)
    path = tmp_path / "repinned_ids.json"
    monkeypatch.setattr(systems, "REPINNED_IDS", path)
    with pytest.raises(runner.RunError, match=f"(?s){d.name}.*store_snapshot"):
        build("p2-identity", mini, p2config)            # no map: the old ids differ
    _write_map(path, "mini", [(old_snap, p1.index.snapshot), (old_fp, p1.fingerprint)])
    cfg = build("p2-identity", mini, p2config).run_config()
    assert cfg["phase1_recorded"] == [d.name]
    assert cfg["phase1_repinned"] == {old_snap[:12]: p1.index.snapshot[:12],
                                      old_fp[:12]: p1.fingerprint[:12]}
    assert systems.phase1_fingerprints("mini") == {p1.fingerprint}
    _write_map(path, "mini", [(old_snap, p1.index.snapshot), (old_fp, "c" * 64)])
    with pytest.raises(runner.RunError, match="fingerprint"):
        build("p2-identity", mini, p2config)            # mapped to another index: refused
    _write_map(path, "mini", [(old_snap, p1.index.snapshot), (old_fp, p1.fingerprint)])
    _write_summary(systems.PHASE1_SUMMARIES, "mini", 0.5 if p1.w != 0.5 else 0.25,
                   p1.index.settings.w_bc, old_snap, old_fp)
    with pytest.raises(runner.RunError, match=r"(?s)\bw\b"):
        build("p2-identity", mini, p2config)            # weights are never mapped


def test_without_a_repin_the_run_config_has_no_repinned_field(mini, p2config, p2fakes,
                                                             monkeypatch, tmp_path):
    p1 = build("p1-struct-bc", mini, p2config)
    _write_summary(systems.PHASE1_SUMMARIES, "mini", p1.w, p1.index.settings.w_bc,
                   p1.index.snapshot, p1.fingerprint)
    monkeypatch.setattr(systems, "REPINNED_IDS", tmp_path / "none.json")
    assert systems.repinned_ids("mini") == {}
    assert "phase1_repinned" not in build("p2-identity", mini, p2config).run_config()


@pytest.mark.parametrize("text,match", [
    (json.dumps({"corpora": {"gov": {"ids": [{"recorded": "a"}]}}}), "malformed"),
    ("{not json", "not valid JSON"),
    ("[]", "malformed"),
    (json.dumps({"corpora": {"gov": []}}), "malformed"),
    (json.dumps({"corpora": {"gov": {"ids": [{"recorded": 1, "rebuilt": "b"}]}}}),
     "malformed")])
def test_a_malformed_repin_map_is_a_run_error(monkeypatch, tmp_path, text, match):
    path = tmp_path / "repinned_ids.json"
    path.write_text(text)
    monkeypatch.setattr(systems, "REPINNED_IDS", path)
    with pytest.raises(runner.RunError, match=match):
        systems.repinned_ids("gov")


def test_with_the_map_a_summary_of_rebuilt_ids_passes_and_old_ids_are_refused(
        mini, p2config, p2fakes, monkeypatch, tmp_path):
    """A summary that already names the rebuilt ids is compared unchanged and adds no
    `phase1_repinned`; a store still carrying the recorded (old) ids is refused, the message
    naming both the recorded id and the one it was re-pinned to."""
    p1 = build("p1-struct-bc", mini, p2config)
    path = tmp_path / "repinned_ids.json"
    monkeypatch.setattr(systems, "REPINNED_IDS", path)
    _write_map(path, "mini", [("a" * 64, p1.index.snapshot), ("b" * 64, p1.fingerprint)])
    _write_summary(systems.PHASE1_SUMMARIES, "mini", p1.w, p1.index.settings.w_bc,
                   p1.index.snapshot, p1.fingerprint)
    assert "phase1_repinned" not in build("p2-identity", mini, p2config).run_config()
    assert systems.index_repinned("mini", p1.fingerprint) == {}   # no summary needed the map
    _write_map(path, "mini", [(p1.index.snapshot, "c" * 64), (p1.fingerprint, "d" * 64)])
    with pytest.raises(runner.RunError, match=r"(?s)recorded \(re-pinned to 'ccc"):
        build("p2-identity", mini, p2config)


def test_probe_configs_record_the_repin_only_when_the_map_was_used(monkeypatch):
    from types import SimpleNamespace

    from adr_eval import cli

    monkeypatch.setattr(systems, "repinned_ids", lambda c: {"o" * 64: "n" * 64})
    monkeypatch.setattr(systems, "phase1_repinned", lambda c: {"o" * 12: "n" * 12})
    assert cli._repinned_field("gov", SimpleNamespace(fingerprint="n" * 64), True) == {
        "phase1_repinned": {"o" * 12: "n" * 12}}
    assert cli._repinned_field("gov", SimpleNamespace(fingerprint="x" * 64), True) == {}
    assert cli._repinned_field("gov", SimpleNamespace(fingerprint="n" * 64), False) == {}


def test_the_committed_repin_map_is_the_recorded_and_rebuilt_gov_ids():
    """Every recorded id of the committed map is the store snapshot or fingerprint of a
    committed gov p1-struct-bc summary, and every rebuilt id is the one the rebuild record
    (results/phase4/run-summaries/rebuild/rebuild.json) gives for it."""
    m = systems.repinned_ids("gov")
    assert len(m) == 2
    recorded = set()
    for p in systems.phase1_summaries("gov"):
        cfg = json.loads(p.read_text(encoding="utf-8"))["config"]
        recorded |= {cfg["settings"]["store_snapshot"], cfg["fingerprint"]}
    assert set(m) == recorded
    rebuild = json.loads((runner.REPO_ROOT / "results" / "phase4" / "run-summaries" /
                          "rebuild" / "rebuild.json").read_text(encoding="utf-8"))
    pairs = {(e["recorded"], e["rebuilt"]) for e in rebuild["ids"]
             if isinstance(e.get("rebuilt"), str)}
    assert {(a[:12], b[:12]) for a, b in m.items()} <= pairs
    assert systems.repinned_ids("bench") == systems.repinned_ids("research") == {}
