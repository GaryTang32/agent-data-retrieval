"""Incremental graph builds and the T5 update measure (Phase 5 Task 3; spec §5.4-§5.5, §16.1
T5, P22). Every store here is a fixture copy under `tmp_path`; no model is called."""

import json
import shutil
import statistics
from pathlib import Path

import pytest

from adr_eval import cli as eval_cli
from adr_eval.corpora.extract import extract_text
from adr_store import cli
from adr_store.graph.build import (
    build_graph,
    graph_inputs,
    load_ctx,
    run_sources,
)
from adr_store.graph.incremental import (
    EDIT_SENTENCE,
    UpdateCost,
    build_incremental,
    changed_docs,
    draw_edits,
    edit_documents,
    edit_raw,
    locality_set,
    t5_run,
)
from adr_store.graph.model import GraphError
from adr_store.graph.overlay import (
    _set_graph_head,
    load_graph,
    load_graph_manifest,
    load_graph_shards,
    write_graph,
)
from adr_store.store import Store
from adr_store.units import overlay as units_overlay
from tests.store.graph_fixtures import (
    DOC_117_NEW,
    DOC_117_OLD,
    DOC_INCIDENT,
    DOC_MANIFEST,
    DOC_PAPER,
    DOC_READING,
    GRAPH_FR_DOCS,
    MAKERS,
)
from tests.store.units_fixtures import DOC_IRM, UNITS_GOV_CONFIG

ONE_FR_DOC = GRAPH_FR_DOCS[0][0].doc_id      # the Smith River final rule


@pytest.fixture(scope="module")
def stores(tmp_path_factory):
    root = tmp_path_factory.mktemp("graph-inc-stores")
    return {c: make(root / c) for c, make in MAKERS.items()}


@pytest.fixture(scope="module")
def gov_store(stores):
    return stores["gov"]


def promote_fixture_graph(store: Store) -> str:
    """The full graph of the store written and made graph/HEAD (the fixture stands in for the
    graph merge gate, Task 6); the graph id."""
    graph_id, _ = write_graph(store.path, build_graph(graph_inputs(store.path)), None)
    _set_graph_head(store.path, graph_id)
    return graph_id


def edit_copy(store: Store, tmp_path: Path, docs: list[str]) -> tuple[Path, dict[str, str]]:
    """A copy of the store with `docs` edited (`edit_documents`); (copy, old id -> new id)."""
    copy = tmp_path / "copy"
    shutil.copytree(store.path, copy)
    new = edit_documents(copy, docs, gov_config=UNITS_GOV_CONFIG)
    return copy, dict(zip(docs, new, strict=True))


def written(store: Path, built, parent: str) -> tuple[str, dict[str, bytes]]:
    """Write `built` as the child of `parent`; (graph id, its files by relative path)."""
    graph_id, _ = write_graph(store, built, parent)
    root = store / "graph" / "builds" / graph_id
    return graph_id, {p.relative_to(root).as_posix(): p.read_bytes()
                      for p in sorted(root.rglob("*")) if p.is_file()}


def neighbours_of(store: Path, graph_id: str, doc: str) -> set[str]:
    """The documents whose shard in `graph_id` holds a contribution with evidence in `doc`, or
    an edge whose endpoint node has evidence in `doc` (the locality set of P22 besides
    `doc`)."""
    g = load_graph(store, graph_id)
    _, shards, _ = load_graph_shards(store, graph_id)

    def docs_of(n) -> set[str]:
        own = {n.attrs["doc_id"]} if n.kind in ("document", "section") else set()
        return own | {r.doc_id for r in n.evidence}

    return {d for d, (ns, es) in shards.items() if d != doc and (
        any(doc in docs_of(n) for n in ns)
        or any(doc in docs_of(g.nodes[x]) for e in es for x in (e.src, e.dst)))}


def emitted_rows(store: Path, docs) -> int:
    """The rows the builders emit for `docs` (node contributions plus edges)."""
    contribs, edges = run_sources(load_ctx(graph_inputs(store), frozenset(docs)))
    return sum(len(cs) for cs in contribs.values()) + len(edges)


def test_incremental_equals_full_rebuild(gov_store, tmp_path):  # T5
    prev = promote_fixture_graph(gov_store)
    copy, new = edit_copy(gov_store, tmp_path, [ONE_FR_DOC])
    assert changed_docs(load_graph_manifest(copy, prev), graph_inputs(copy)) == {
        ONE_FR_DOC, new[ONE_FR_DOC]}
    inc, cost = build_incremental(graph_inputs(copy), prev)
    full = build_graph(graph_inputs(copy))
    assert inc == full
    inc_id, inc_files = written(copy, inc, prev)
    full_id, full_files = written(copy, full, prev)
    assert inc_id == full_id and inc_files == full_files                     # byte-identical
    assert set(cost.shards_rebuilt) <= {new[ONE_FR_DOC]} | neighbours_of(copy, prev,
                                                                         ONE_FR_DOC)
    assert new[ONE_FR_DOC] in cost.shards_rebuilt
    before, after = load_graph_manifest(copy, prev), load_graph_manifest(copy, inc_id)
    for d, f in after.shards.items():                    # unchanged shards, by reference
        if d not in cost.shards_rebuilt:
            assert before.shards[d] == f
    for key in cost.cross_rebuilt:
        assert key in after.cross
    assert all(k in before.cross for k in after.cross if k not in cost.cross_rebuilt)
    assert ONE_FR_DOC not in after.shards
    # T5 is on shard rows only: the pages are reported apart, never in the rows
    assert cost.rows_total == sum(f.rows for f in (*after.shards.values(),
                                                   *after.cross.values()))
    # the pages are recomputed globally from the merged graph on every build: identical to the
    # full build's, all of them recomputed (`pages_total`) and those that differ from the
    # parent's listed; here the Federal Register title naming "Drawbridge" moved to the edited
    # document's id
    old_pages = {p.page_id: p for p in load_graph(copy, prev).pages}
    new_pages = load_graph(copy, inc_id).pages
    assert new_pages and list(new_pages) == inc.pages == full.pages
    assert cost.pages_changed == tuple(p.page_id for p in new_pages
                                       if old_pages.get(p.page_id) != p)
    assert cost.pages_changed and all("drawbridge" in i for i in cost.pages_changed)
    assert cost.pages_total == len(new_pages) == after.pages.rows
    # every row the builders emitted counts (one round here), far below the whole graph
    assert cost.docs_processed == (new[ONE_FR_DOC],)
    assert cost.rows_recomputed == emitted_rows(copy, cost.docs_processed)
    assert cost.rows_recomputed >= sum(after.shards[d].rows for d in cost.shards_rebuilt)
    assert 0 < cost.ratio < 0.15 and cost.ratio == cost.rows_recomputed / cost.rows_total
    assert cost.seconds >= 0 and isinstance(cost, UpdateCost)


def test_a_hub_node_merges_identically_after_an_edit_to_one_contributor(stores, tmp_path):
    """The Coast Guard agency is named by two FR documents: each shard holds its own
    contribution, and an edit to one rebuilds that shard alone, the merged node as in a full
    build."""
    base = tmp_path / "base"
    shutil.copytree(stores["gov"].path, base)
    prev, _ = write_graph(base, build_graph(graph_inputs(base)), None)
    g = load_graph(base, prev)
    coast = next(n for n in g.nodes.values() if n.kind == "agency"
                 and "Coast Guard" in n.labels)
    _, shards, _ = load_graph_shards(base, prev)
    holding = {d for d, (ns, _) in shards.items() if coast.node_id in {n.node_id for n in ns}}
    assert holding == {GRAPH_FR_DOCS[0][0].doc_id, GRAPH_FR_DOCS[1][0].doc_id}
    copy, new = edit_copy(Store.open(base), tmp_path, [ONE_FR_DOC])
    inc, cost = build_incremental(graph_inputs(copy), prev)
    inc_id, files = written(copy, inc, prev)
    assert (inc_id, files) == written(copy, build_graph(graph_inputs(copy)), prev)
    assert cost.shards_rebuilt == (new[ONE_FR_DOC],)        # not the other FR document's
    merged = load_graph(copy, inc_id).nodes[coast.node_id]
    assert merged.labels == coast.labels
    assert {r.doc_id for r in merged.evidence} == {new[ONE_FR_DOC], GRAPH_FR_DOCS[1][0].doc_id}


def test_several_documents_in_one_edit(stores, tmp_path):
    """Both 33 CFR 117 versions in one draw: they share the supersedes cross shard."""
    base = tmp_path / "base"
    shutil.copytree(stores["gov"].path, base)
    prev, _ = write_graph(base, build_graph(graph_inputs(base)), None)
    shared = [k for k, es in load_graph_shards(base, prev)[2].items()
              if {r.doc_id for r in es[0].evidence} == {DOC_117_OLD, DOC_117_NEW}]
    assert shared
    copy, new = edit_copy(Store.open(base), tmp_path, [DOC_117_OLD, DOC_117_NEW, ONE_FR_DOC])
    inc, cost = build_incremental(graph_inputs(copy), prev)
    inc_id, files = written(copy, inc, prev)
    full_id, _ = write_graph(copy, build_graph(graph_inputs(copy)), prev)
    assert inc_id == full_id
    allowed, allowed_cross, changed = locality_set(copy, prev, full_id)
    assert changed == {*new, *new.values()}
    assert set(cost.shards_rebuilt) <= allowed and set(cost.cross_rebuilt) <= allowed_cross
    assert set(new.values()) <= set(cost.shards_rebuilt)
    assert not set(shared) & set(load_graph_manifest(copy, inc_id).cross)


@pytest.mark.parametrize("corpus,doc", [
    ("gov", DOC_117_OLD),      # shared provisions move between versions; supersedes chain
    ("gov", DOC_117_NEW),      # the newest version: waterway heading, cross-version edges
    ("research", DOC_MANIFEST),  # the catalogue: every citation's evidence names its rows
    ("research", DOC_READING),
    ("bench", DOC_INCIDENT),   # mentions shared with no other document
])
def test_incremental_is_identical_for_every_kind_of_edit(stores, tmp_path, corpus, doc):  # T5
    store = stores[corpus]
    base = tmp_path / "base"
    shutil.copytree(store.path, base)
    prev, _ = write_graph(base, build_graph(graph_inputs(base)), None)
    copy, new = edit_copy(Store.open(base), tmp_path, [doc])
    inc, cost = build_incremental(graph_inputs(copy), prev)
    assert written(copy, inc, prev) == written(copy, build_graph(graph_inputs(copy)), prev)
    assert "pages.jsonl" in written(copy, inc, prev)[1]           # pages byte-identical too
    assert new[doc] in cost.shards_rebuilt and doc not in cost.shards_rebuilt
    assert set(cost.shards_rebuilt) <= {new[doc]} | neighbours_of(base, prev, doc)
    allowed, allowed_cross, _ = locality_set(copy, prev, written(copy, inc, prev)[0])
    assert set(cost.shards_rebuilt) <= allowed and set(cost.cross_rebuilt) <= allowed_cross


def test_builders_honour_docs(gov_store):
    """With `docs`, the builders read only those documents (and documents an edge's evidence
    shares with them), yet emit every node and edge whose evidence touches them."""
    inputs = graph_inputs(gov_store.path)
    full_contribs, full_edges = run_sources(load_ctx(inputs))
    ctx = load_ctx(inputs, frozenset({ONE_FR_DOC}))
    contribs, edges = run_sources(ctx)
    assert set(ctx.cache["texts"]) <= {ONE_FR_DOC}
    assert len(edges) < len(full_edges)
    assert set(contribs) == {ONE_FR_DOC}               # its own contributions, and no more
    assert contribs[ONE_FR_DOC] == full_contribs[ONE_FR_DOC]
    touching = {i for i, e in full_edges.items() if ONE_FR_DOC in {r.doc_id for r in e.evidence}}
    assert touching and touching <= set(edges)
    for i in touching:
        assert edges[i] == full_edges[i]


def test_edit_documents_appends_the_sentence_and_rebuilds_upstream(gov_store, tmp_path):
    copy, new = edit_copy(gov_store, tmp_path, [DOC_117_OLD])
    store = Store.open(copy)
    assert DOC_117_OLD not in store.doc_ids() and new[DOC_117_OLD] in store.doc_ids()
    assert set(store.doc_ids()) - {new[DOC_117_OLD]} == set(Store.open(gov_store.path)
                                                          .doc_ids()) - {DOC_117_OLD}
    old_text = Store.open(gov_store.path).text(DOC_117_OLD)
    text = store.text(new[DOC_117_OLD])
    at = text.index(EDIT_SENTENCE)
    assert text[:at].rstrip() + text[at + len(EDIT_SENTENCE):] == old_text   # appended only
    assert store.source(new[DOC_117_OLD]).uri == Store.open(gov_store.path).source(
        DOC_117_OLD).uri
    inputs = graph_inputs(copy)                       # every HEAD moved to the new snapshot
    assert inputs.snapshot == store.snapshot_id
    assert units_overlay.load_units_manifest(copy, inputs.units_id).snapshot == inputs.snapshot
    assert inputs.index_fingerprint is not None and inputs.dedup_id is not None
    assert Store.open(gov_store.path).snapshot_id != store.snapshot_id    # the original kept


def test_edit_documents_refuses_procedure_documents_and_unknown_ids(gov_store, tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(gov_store.path, copy)
    head = (copy / "HEAD").read_bytes()
    with pytest.raises(GraphError, match="procedure units"):
        edit_documents(copy, [DOC_IRM], gov_config=UNITS_GOV_CONFIG)
    with pytest.raises(GraphError, match="not in snapshot"):
        edit_documents(copy, ["0" * 64], gov_config=UNITS_GOV_CONFIG)
    assert (copy / "HEAD").read_bytes() == head        # a refusal before ingest writes nothing
    with pytest.raises(GraphError, match="config_sha256"):
        edit_documents(copy, [ONE_FR_DOC], gov_config={"parts": []})


def test_edit_raw_per_format(tmp_path):
    for raw, fmt in ((b"# T\n\nOne para.\n\nLast para.\n\n", "md"),
                     (b"<R><P>First.</P><P>Last <I>x</I>.</P><CITA>c</CITA></R>", "xml"),
                     (b'{"title": "T", "abstract": "An abstract."}', "json"),
                     (b'{"title": "T", "action": "Final rule."}', "json"),
                     (b'a,b\r\n1,"two words"\r\n', "csv")):
        edited = edit_raw(raw, fmt)
        before, after = extract_text(raw, fmt), extract_text(edited, fmt)
        assert EDIT_SENTENCE in after and EDIT_SENTENCE not in before
        assert len(after) > len(before)
        assert edit_raw(raw, fmt) == edited                            # deterministic
    for raw, fmt, why in ((b"%PDF-1.4", "pdf", "format pdf: no deterministic edit"),
                          (b"<R><X>a</X></R>", "xml", "xml: no <P>"),
                          (b"<html><div>a</div></html>", "html", "html: no <p>"),
                          (b"  \n", "md", "md: empty")):
        with pytest.raises(GraphError, match=why):
            edit_raw(raw, fmt)
    with pytest.raises(GraphError, match="json: no abstract or action"):
        edit_raw(b'{"title": "T"}', "json")


def test_draw_edits_excludes_procedure_documents_and_is_seeded(gov_store):
    drawn, excluded = draw_edits(gov_store.path, 20261108)
    assert excluded == [(DOC_IRM, "procedure units")]  # the IRM chapter's procedure units
    assert len(drawn) == 1                             # 1% of six documents, rounded up
    assert not set(drawn) & {d for d, _ in excluded}
    assert draw_edits(gov_store.path, 20261108) == (drawn, excluded)
    seen = {d for s in range(40) for d in draw_edits(gov_store.path, s)[0]}
    assert seen == set(Store.open(gov_store.path).doc_ids()) - {DOC_IRM}   # uniform over rest


def test_t5_run_reports_median_and_max_over_draws(gov_store, tmp_path):
    before = {p: p.read_bytes() for p in sorted(gov_store.path.rglob("*")) if p.is_file()}
    res = t5_run(gov_store.path, tmp_path / "t5", draws=3, gov_config=UNITS_GOV_CONFIG)
    assert [d["seed"] for d in res["draws"]] == [20261108, 20261109, 20261110]
    assert res["excluded"] == [{"doc_id": DOC_IRM, "reason": "procedure units"}]
    assert res["eligible"] == 6 and res["per_draw"] == 1
    ratios = [d["ratio"] for d in res["draws"]]
    assert res["median_ratio"] == statistics.median(ratios)
    assert res["max_ratio"] == max(ratios)
    assert all(d["locality_ok"] and d["identical"] for d in res["draws"])
    assert res["locality_ok"] and res["identical"]
    for d in res["draws"]:
        assert len(d["drawn"]) == 1 and d["rows_recomputed"] <= d["rows_total"]
        # the pages: all recomputed globally every build, reported apart from the shard rows
        assert d["pages_total"] > 0 and 0 <= d["pages_changed"] <= d["pages_total"]
    after = {p: p.read_bytes() for p in sorted(gov_store.path.rglob("*")) if p.is_file()}
    assert after == before                    # the store itself, log/ included, is never written


def test_t5_run_on_research_excludes_the_pdf(stores, tmp_path):
    res = t5_run(stores["research"].path, tmp_path / "t5", draws=2)
    assert {"doc_id": DOC_PAPER, "reason": "format pdf: no deterministic edit"} in res["excluded"]
    assert res["eligible"] == 2 and len(res["draws"]) == 2
    assert res["locality_ok"] and res["identical"]


def test_incremental_refuses_a_parent_with_other_build_inputs(gov_store, tmp_path):
    base = tmp_path / "base"
    shutil.copytree(gov_store.path, base)
    prev, _ = write_graph(base, build_graph(graph_inputs(base)), None)
    from dataclasses import replace

    with pytest.raises(GraphError, match="full build"):
        build_incremental(replace(graph_inputs(base), patterns_sha256="0" * 64), prev)


def test_cli_build_since_and_graph_update(gov_store, tmp_path, capsys):
    base = tmp_path / "base"
    shutil.copytree(gov_store.path, base)
    prev, _ = write_graph(base, build_graph(graph_inputs(base)), None)
    _set_graph_head(base, prev)
    copy, _ = edit_copy(Store.open(base), tmp_path, [ONE_FR_DOC])
    assert cli.main(["graph", "build", "--store", str(copy), "--since", "0" * 64]) == 2
    assert "not graph/HEAD" in capsys.readouterr().err
    assert cli.main(["graph", "build", "--store", str(copy), "--since", prev]) == 0
    out = capsys.readouterr().out
    graph_id = out.split()[0]
    full_id, _ = write_graph(copy, build_graph(graph_inputs(copy)), prev)
    assert graph_id == full_id
    assert "rows recomputed" in out and "pages recomputed globally" in out
    config = tmp_path / "gov-config.json"
    config.write_text(json.dumps(UNITS_GOV_CONFIG), encoding="utf-8")
    scratch = tmp_path / "t5"
    assert eval_cli.main(["graph-update", "--store", str(gov_store.path), "--scratch",
                          str(scratch), "--draws", "2", "--gov-config", str(config)]) == 0
    totals = json.loads((scratch / "t5.json").read_text(encoding="utf-8"))
    assert len(totals["draws"]) == 2 and totals["locality_ok"] and totals["identical"]
    out = capsys.readouterr().out
    assert "median" in out and "excluded 1: procedure units 1" in out
    assert "pages recomputed globally every build" in out


@pytest.mark.parametrize("w_bc_from, passed", [("tuning", 2), ("override", 2),
                                               ("system", None)])
def test_upstream_rebuild_keeps_the_active_index_w_bc(gov_store, tmp_path, monkeypatch,
                                                      w_bc_from, passed):
    """A store whose active index took its w_bc from a tuning record (p1-struct-bc on the real
    stores) or an override is re-indexed with that w_bc; only a system w_bc is left to the
    system (Task 14 carry: a tuned w_bc passed as None fails the null-edit base)."""
    from adr_store import tools
    from adr_store.graph.incremental import _rebuild_upstream

    copy = tmp_path / "copy"
    shutil.copytree(gov_store.path, copy)
    active = copy / "index" / "active.json"
    a = json.loads(active.read_text(encoding="utf-8"))
    active.write_text(json.dumps({**a, "w_bc": 2, "w_bc_from": w_bc_from}), encoding="utf-8")
    seen = []

    def index(self, system, **kw):
        seen.append((system, kw))
        raise RuntimeError("stop after the index call")

    monkeypatch.setattr(tools.Tools, "index", index)
    with pytest.raises(GraphError, match="index and dedup: RuntimeError"):
        _rebuild_upstream(copy, Store.open(copy).snapshot_id, UNITS_GOV_CONFIG,
                          tmp_path / "emb")
    assert seen == [(a["system"], {"lexical_only": True, "w_bc": passed})]
