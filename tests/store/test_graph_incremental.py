"""Incremental graph builds and the T5 update measure (Phase 5 Task 3; spec §5.4-§5.5, §16.1
T5, P22). Every store here is a fixture copy under `tmp_path`; no model is called."""

import io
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
    shard_key,
)
from adr_store.graph.incremental import (
    EDIT_SENTENCE,
    UpdateCost,
    build_incremental,
    changed_docs,
    draw_edits,
    edit_documents,
    edit_raw,
    t5_run,
)
from adr_store.graph.model import GraphError
from adr_store.graph.overlay import (
    _set_graph_head,
    load_graph,
    load_graph_manifest,
    write_graph,
)
from adr_store.store import Store
from adr_store.units import overlay as units_overlay
from tests.store.graph_fixtures import (
    DOC_117_NEW,
    DOC_117_OLD,
    DOC_INCIDENT,
    DOC_MANIFEST,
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
    """The documents whose shard in `graph_id` holds a node with evidence in `doc`, or an edge
    whose evidence or endpoint node is in `doc` (the locality set of P22 besides `doc`)."""
    g = load_graph(store, graph_id)

    def docs_of(n) -> set[str]:
        own = {n.attrs["doc_id"]} if n.kind in ("document", "section") else set()
        return own | {r.doc_id for r in n.evidence}

    out = set()
    for n in g.nodes.values():
        home = n.attrs["doc_id"] if n.kind in ("document", "section") else min(
            r.doc_id for r in n.evidence)
        if doc in docs_of(n) and home != doc:
            out.add(home)
    for e in g.edges:
        d = shard_key(e)
        if d is None or d == doc:
            continue
        if any(doc in docs_of(g.nodes[x]) for x in (e.src, e.dst)):
            out.add(d)
    return out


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
    assert cost.rows_total == sum(f.rows for f in (*after.shards.values(),
                                                   *after.cross.values()))
    assert cost.rows_recomputed == sum(after.shards[d].rows for d in cost.shards_rebuilt) + sum(
        after.cross[k].rows for k in cost.cross_rebuilt)
    assert 0 < cost.ratio < 1 and cost.ratio == cost.rows_recomputed / cost.rows_total
    assert cost.seconds >= 0 and isinstance(cost, UpdateCost)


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
    assert new[doc] in cost.shards_rebuilt and doc not in cost.shards_rebuilt
    assert set(cost.shards_rebuilt) <= {new[doc]} | neighbours_of(base, prev, doc)


def test_builders_honour_docs(gov_store):
    """With `docs`, the builders read only those documents (and documents an edge's evidence
    shares with them), yet emit every node and edge whose evidence touches them."""
    inputs = graph_inputs(gov_store.path)
    full_nodes, full_edges = run_sources(load_ctx(inputs))
    ctx = load_ctx(inputs, frozenset({ONE_FR_DOC}))
    nodes, edges = run_sources(ctx)
    assert set(ctx.cache["texts"]) <= {ONE_FR_DOC}
    assert len(nodes) < len(full_nodes) and len(edges) < len(full_edges)
    touching = {i for i, e in full_edges.items() if ONE_FR_DOC in {r.doc_id for r in e.evidence}}
    assert touching and touching <= set(edges)
    for i in touching:
        assert edges[i] == full_edges[i]
    for i, n in full_nodes.items():
        if {r.doc_id for r in n.evidence} == {ONE_FR_DOC} or n.attrs.get("doc_id") == ONE_FR_DOC:
            assert nodes[i] == n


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
    from pypdf import PdfWriter

    buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(200, 200)
    w.write(buf)
    pdf = edit_raw(buf.getvalue(), "pdf")
    assert pdf.startswith(buf.getvalue())                    # an incremental update
    assert extract_text(pdf, "pdf").strip() == EDIT_SENTENCE
    with pytest.raises(GraphError, match="no paragraph"):
        edit_raw(b'{"title": "T"}', "json")


def test_draw_edits_excludes_procedure_documents_and_is_seeded(gov_store):
    drawn, excluded = draw_edits(gov_store.path, 20261108)
    assert excluded == [DOC_IRM]                       # the IRM chapter's procedure units
    assert len(drawn) == 1                             # 1% of six documents, rounded up
    assert not set(drawn) & set(excluded)
    assert draw_edits(gov_store.path, 20261108) == (drawn, excluded)
    seen = {d for s in range(40) for d in draw_edits(gov_store.path, s)[0]}
    assert seen == set(Store.open(gov_store.path).doc_ids()) - {DOC_IRM}   # uniform over rest


def test_t5_run_reports_median_and_max_over_draws(gov_store, tmp_path):
    before = {p: p.read_bytes() for p in sorted(gov_store.path.rglob("*")) if p.is_file()
              and "log" not in p.relative_to(gov_store.path).parts}
    res = t5_run(gov_store.path, tmp_path / "t5", draws=3, gov_config=UNITS_GOV_CONFIG)
    assert [d["seed"] for d in res["draws"]] == [20261108, 20261109, 20261110]
    assert res["excluded"] == [DOC_IRM]
    ratios = [d["ratio"] for d in res["draws"]]
    assert res["median_ratio"] == statistics.median(ratios)
    assert res["max_ratio"] == max(ratios)
    assert all(d["locality_ok"] and d["identical"] for d in res["draws"])
    assert res["locality_ok"] and res["identical"]
    for d in res["draws"]:
        assert len(d["drawn"]) == 1 and d["rows_recomputed"] <= d["rows_total"]
    after = {p: p.read_bytes() for p in sorted(gov_store.path.rglob("*")) if p.is_file()
             and "log" not in p.relative_to(gov_store.path).parts}
    assert after == before                             # the store itself is never written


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
    copy, _ = edit_copy(Store.open(base), tmp_path, [ONE_FR_DOC])
    assert cli.main(["graph", "build", "--store", str(copy), "--since", prev]) == 0
    out = capsys.readouterr().out
    graph_id = out.split()[0]
    full_id, _ = write_graph(copy, build_graph(graph_inputs(copy)), prev)
    assert graph_id == full_id
    assert "rows recomputed" in out
    config = tmp_path / "gov-config.json"
    config.write_text(json.dumps(UNITS_GOV_CONFIG), encoding="utf-8")
    scratch = tmp_path / "t5"
    assert eval_cli.main(["graph-update", "--store", str(gov_store.path), "--scratch",
                          str(scratch), "--draws", "2", "--gov-config", str(config)]) == 0
    totals = json.loads((scratch / "t5.json").read_text(encoding="utf-8"))
    assert len(totals["draws"]) == 2 and totals["locality_ok"] and totals["identical"]
    assert "median" in capsys.readouterr().out
