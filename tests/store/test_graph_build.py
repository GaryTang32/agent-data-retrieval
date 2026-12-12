"""The code-built graph sources and `adr graph build | stats` (Phase 5 Task 2; spec §4.1, §5.1-5.3,
P2, P5-P8, P10; criteria T1, T3, T4)."""

import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from adr_store import cli
from adr_store.graph.build import build_graph, graph_inputs, merged, shard_key
from adr_store.graph.model import GraphError, check_graph, load_predicates, node_id
from adr_store.graph.overlay import load_graph, read_graph_head, write_graph
from adr_store.graph.sources.common import load_patterns, mention_key
from adr_store.store import Store
from tests.store.graph_fixtures import (
    BENCH_DOCS,
    DOC_117_NEW,
    DOC_117_OLD,
    DOC_INCIDENT,
    DOC_MANIFEST,
    DOC_PAPER,
    DOC_READING,
    MAKERS,
    PAPER_PDF_URI,
)
from tests.store.units_fixtures import make_units_store

_BUILT: dict = {}


@pytest.fixture(scope="module")
def stores(tmp_path_factory):
    root = tmp_path_factory.mktemp("graph-stores")
    return {c: make(root / c) for c, make in MAKERS.items()}


@pytest.fixture(scope="module")
def gov_store(stores):
    return stores["gov"]


@pytest.fixture(scope="module")
def research_store(stores):
    return stores["research"]


@pytest.fixture(scope="module")
def bench_store(stores):
    return stores["bench"]


@pytest.fixture(params=["gov", "research", "bench"])
def any_store(request, stores):
    return stores[request.param]


def built(store: Store):
    if store.path not in _BUILT:
        _BUILT[store.path] = build_graph(graph_inputs(store.path))
    return _BUILT[store.path]


def nodes_of(g) -> dict:
    """The graph's nodes: its shards' contributions merged as `load_graph` merges them."""
    return merged({d: {n.node_id: n for n in ns} for d, (ns, _) in g.shards.items()})


def edges_of(g, predicate: str | None = None) -> list:
    es = [e for _, es in g.shards.values() for e in es] + [e for es in g.cross.values()
                                                            for e in es]
    return [e for e in es if predicate is None or e.predicate == predicate]


def counts(g, predicate: str) -> int:
    return len(edges_of(g, predicate))


def in_force(e, day: date) -> bool:
    """The `as_of` rule on an edge's valid time (open ends admit)."""
    return ((e.valid_from is None or e.valid_from <= day)
            and (e.valid_to is None or day < e.valid_to))


def test_gov_fixture_counts(gov_store):
    g = built(gov_store)
    assert counts(g, "amends_part") == 4 and counts(g, "in_docket") == 4
    assert counts(g, "names_waterway") == 2       # one FR title, one eCFR heading, same waterway
    nodes = nodes_of(g)
    named = edges_of(g, "names_waterway")
    assert len({e.dst for e in named}) == 1
    assert sorted(nodes[e.src].kind for e in named) == ["fr_document", "section"]
    waterway = nodes[named[0].dst]
    assert waterway.labels[0] == "Smith River" and "smith river" in waterway.labels
    assert counts(g, "issued_by") == 5 and counts(g, "part_of_agency") == 2
    assert {nodes[e.dst].labels[0] for e in edges_of(g, "amends_part")} == {
        "33 CFR 117", "33 CFR 165", "47 CFR 73"}
    # every unit is under its section or document; procedures have steps and system calls
    assert counts(g, "has_unit") == _units(gov_store)
    assert counts(g, "next_step") > 0 and counts(g, "calls_system") > 0
    # cites: one edge per resolved reference, in each version that states it
    cites = Counter((nodes[e.src].labels[0], nodes[e.dst].labels[0])
                    for e in edges_of(g, "cites"))
    assert cites == {("33 CFR 117.1081(a)(1)", "33 CFR 117.5(p1)"): 2,
                     ("33 CFR 117.1081(a)(1)", "33 CFR 117.31(a)"): 2,
                     ("33 CFR 117.901(c)", "33 CFR 117.901(b)"): 2}
    assert {nodes[e.dst].labels[0] for e in edges_of(g, "mentions")} <= {
        "IRM 21.4.1", "IRM 21.4.1.3", "IRM 21.4.1.3.2", "Form 3911"}
    # near-duplicates are section pairs (P7): never one section, never a chunk
    dups = edges_of(g, "near_duplicate_of")
    assert dups and all(e.src != e.dst and nodes[e.src].kind == nodes[e.dst].kind == "section"
                        for e in dups)


def test_fr_document_nodes_carry_type_and_dates_with_their_evidence(gov_store):
    """FR1: an FR document node holds its document's `type`, `publication_date` and
    `effective_date` (from `effective_on`) as attrs, and each value's cell span is in the
    node's evidence (P8: a node shows only what its visible evidence supports)."""
    nodes = nodes_of(built(gov_store))
    final = nodes[node_id("fr_document", "2025-20001")]
    assert {k: final.attrs.get(k) for k in ("type", "publication_date", "effective_date")} == {
        "type": "Rule", "publication_date": "2025-12-01", "effective_date": "2026-01-15"}
    proposed = nodes[node_id("fr_document", "2025-20002")]
    assert (proposed.attrs["type"], proposed.attrs["publication_date"]) == (
        "Proposed Rule", "2025-08-01")
    assert proposed.attrs.get("effective_date") is None      # no effective_on: no value
    text = gov_store.text(final.attrs["doc_id"])
    shown = {text[r.start:r.end].strip('"') for r in final.evidence}
    assert {"2025-20001", "Rule", "2025-12-01", "2026-01-15"} <= shown
    assert {r.doc_id for r in final.evidence} == {final.attrs["doc_id"]}


def _units(store: Store) -> int:
    from adr_store.units import overlay as uo

    m = uo.load_units_manifest(store.path, uo.read_units_head(store.path))
    return len(uo.load_units(store.path, m))


def test_every_edge_and_node_passes_check_graph_and_reslices(any_store, tmp_path):  # T3
    g = built(any_store)
    nodes, edges = nodes_of(g), edges_of(g)
    check_graph(nodes, edges, load_predicates())
    assert len({e.edge_id for e in edges}) == len(edges)
    mentions = load_patterns()["mentions"]
    texts = {d: any_store.text(d) for d in any_store.doc_ids()}
    for x in [*nodes.values(), *edges]:
        for r in x.evidence:
            assert 0 <= r.start < r.end <= len(texts[r.doc_id]), (x, r)
    for e in edges_of(g, "mentions"):
        dst = nodes[e.dst]
        (r,) = e.evidence
        how = mentions[dst.attrs["pattern"]]["key"]
        assert mention_key(texts[r.doc_id][r.start:r.end], how) == dst.labels[0]
    for e in edges_of(g, "names_waterway"):
        (r,) = e.evidence
        assert texts[r.doc_id][r.start:r.end].casefold().endswith("smith river")
    for doc_id, (_, es) in g.shards.items():
        assert all(shard_key(e) == doc_id for e in es)
    assert all(shard_key(e) is None for es in g.cross.values() for e in es)
    # the overlay writes and reloads what was built
    graph_id, m = write_graph(tmp_path, g, None)
    back = load_graph(tmp_path, graph_id)
    assert back.nodes == nodes and sorted(e.edge_id for e in back.edges) == sorted(
        e.edge_id for e in edges)
    assert m.counts["nodes"] == len(nodes) and m.counts["edges"] == len(edges)


def test_research_citations_only_with_arxiv_or_doi(research_store):  # P5
    g = built(research_store)
    cites = edges_of(g, "cites_paper")
    pairs = {(e.src, e.dst) for e in cites}
    assert pairs == {
        (node_id("paper", "2501.00001"), node_id("paper", "10.1000/x")),   # PDF reference list
        (node_id("document", DOC_READING), node_id("paper", "10.1000/y")),  # markdown list item
        (node_id("document", DOC_READING), node_id("paper", "2501.00001"))}
    ids = re.compile(r"(?i)arxiv[:/a-z.]*\d{4}\.\d{4,5}|10\.\d{4,9}/\S+")
    paper_text = research_store.text(DOC_PAPER)
    for e in cites:
        r = e.evidence[0]
        assert ids.fullmatch(research_store.text(r.doc_id)[r.start:r.end])
        if r.doc_id == DOC_PAPER:   # only inside the reference list
            assert r.start > paper_text.index("\nReferences\n")
    # the paper is the catalogue row whose local_file is the PDF; it does not cite itself
    nodes = nodes_of(g)
    assert PAPER_PDF_URI.endswith(nodes[node_id("paper", "2501.00001")].attrs["arxiv_id"]
                                  + ".pdf")
    assert all(e.src != e.dst for e in cites)
    # the catalogue relations come from the tables, one per row
    assert counts(g, "authored_by") > 0 and counts(g, "published_in") > 0
    assert counts(g, "in_topic") > 0 and counts(g, "also_listed_in") > 0


def test_bench_mentions_are_typed_nodes_not_business_relations(bench_store):  # P6
    g = built(bench_store)
    nodes = nodes_of(g)
    assert {e.predicate for e in edges_of(g)} <= {"contains", "has_unit", "next_step",
                                                  "mentions", "supersedes",
                                                  "near_duplicate_of"}
    mentioned = edges_of(g, "mentions")
    assert all(nodes[e.src].kind == "document" for e in mentioned)
    by_kind: dict[str, set[str]] = {}
    for e in mentioned:
        by_kind.setdefault(nodes[e.dst].kind, set()).add(nodes[e.dst].labels[0])
    assert by_kind == {
        "ticket": {"INF-1042", "OPS-77", "INF-1050"},
        "email": {"alice.ng@redwood-inference.example", "ops-team@redwood-inference.example"},
        "channel": {"#inference-oncall", "#gateway-team", "#security-help"},
        "user": {"@bob.k", "@carol"}}
    # each match is its own evidence span: INF-1042 twice in the incident review
    twice = [e for e in mentioned if e.dst == node_id("ticket", "INF-1042")]
    assert len(twice) == 2 and {e.evidence[0].doc_id for e in twice} == {DOC_INCIDENT}
    assert len(nodes[node_id("ticket", "INF-1042")].evidence) == 2


def test_valid_time_from_envelope_and_open_for_research(gov_store, research_store):  # T4
    gov = built(gov_store)
    old = [e for e in edges_of(gov, "has_unit") if e.evidence[0].doc_id == DOC_117_OLD]
    assert old and all((e.valid_from, e.valid_to, e.valid_reason) == (
        date(2025, 6, 27), date(2026, 6, 26), "envelope") for e in old)
    new = [e for e in edges_of(gov, "contains") if e.evidence[0].doc_id == DOC_117_NEW]
    assert new and all((e.valid_from, e.valid_to, e.valid_reason) == (
        date(2026, 6, 26), None, "envelope") for e in new)
    final = [e for e in edges_of(gov, "amends_part")
             if e.src == node_id("fr_document", "2025-20001")]
    assert [(e.valid_from, e.valid_reason) for e in final] == [(date(2026, 1, 15), "envelope")]
    research = edges_of(built(research_store))
    assert research and all((e.valid_from, e.valid_to, e.valid_reason) == (
        None, None, "no_valid_time") for e in research)
    assert any(shard_key(e) is None for e in research)     # cites_paper: several documents


def test_valid_time_of_evidence_in_several_documents(gov_store, research_store):
    """Several evidence documents: `supersedes` holds over the newer version's interval and
    is admitted inside it; a near-duplicate across versions over the union of both; any
    other relation over the intersection (research's cites_paper: no valid time)."""
    g = built(gov_store)

    def across(pred: str) -> list:
        return [e for e in edges_of(g, pred)
                if {r.doc_id for r in e.evidence} == {DOC_117_OLD, DOC_117_NEW}]

    sup = across("supersedes")
    assert sup and all(e.evidence[0].doc_id == DOC_117_NEW for e in sup)
    assert all((e.valid_from, e.valid_to, e.valid_reason) == (
        date(2026, 6, 26), None, "envelope") for e in sup)
    assert all(in_force(e, date(2026, 7, 1)) and not in_force(e, date(2025, 9, 1))
               for e in sup)
    dups = across("near_duplicate_of")
    assert dups and all((e.valid_from, e.valid_to, e.valid_reason) == (
        date(2025, 6, 27), None, "envelope") for e in dups)
    assert all(in_force(e, date(2025, 9, 1)) and in_force(e, date(2026, 7, 1)) for e in dups)
    cites = edges_of(built(research_store), "cites_paper")
    assert cites and all(len({r.doc_id for r in e.evidence}) == 2 and (
        e.valid_from, e.valid_to, e.valid_reason) == (None, None, "no_valid_time")
        for e in cites)


def _slice(store: Store, r) -> str:
    return store.text(r.doc_id)[r.start:r.end]


def test_closure_relations_direction_and_evidence(gov_store):
    g = built(gov_store)
    nodes = nodes_of(g)

    def pairs(pred: str) -> set[tuple[str, str]]:
        return {(nodes[e.src].labels[0], nodes[e.dst].labels[0]) for e in edges_of(g, pred)}

    # defines: the provision holding the definition → the concept, evidence the definition
    assert pairs("defines") == {
        ("33 CFR 117.4(p2)", "Drawbridge"), ("33 CFR 117.4(p3)", "Drawtender"),
        ("33 CFR 165.5(p2)", "Designated representative"),
        ("33 CFR 165.5(p3)", "Regulated navigation area"),
        ("33 CFR 165.T01(b)", "designated representative")}
    defines = edges_of(g, "defines")
    assert len(defines) == 7     # one per definition: 117.4's two in each version, 165's three
    for e in defines:
        (r,) = e.evidence
        assert r in nodes[e.dst].evidence      # the concept's own definition span
        assert any(x.doc_id == r.doc_id and x.start <= r.start and r.end <= x.end
                   for x in nodes[e.src].evidence)
    # uses_term: the card → the concept, evidence the card's text; never a defines pair
    assert ("33 CFR 117.40(a)", "Drawtender") in pairs("uses_term")
    assert not pairs("uses_term") & pairs("defines")
    for e in edges_of(g, "uses_term"):
        (r,) = e.evidence
        assert r in nodes[e.src].evidence and nodes[e.dst].kind == "concept"
    # exception_of: the card → the provision it is an exception of, evidence card then target
    assert ("33 CFR 117.1081(a)(1)", "33 CFR 117.5(p1)") in pairs("exception_of")
    # context_of: the context provision → the card, evidence context then card
    assert ("33 CFR 117.821(c)", "33 CFR 117.821(a)") in pairs("context_of")
    for e in edges_of(g, "exception_of") + edges_of(g, "context_of"):
        first, last = e.evidence
        assert first in nodes[e.src].evidence and last in nodes[e.dst].evidence
    assert "need not open" in _slice(gov_store, next(
        e for e in edges_of(g, "context_of")
        if nodes[e.dst].labels[0] == "33 CFR 117.821(a)").evidence[1])


def test_citation_evidence_names_the_catalogue_rows(research_store):  # P8
    g = built(research_store)
    nodes = nodes_of(g)
    for e in edges_of(g, "cites_paper"):
        docs = {r.doc_id for r in e.evidence}
        assert DOC_MANIFEST in docs and shard_key(e) is None
        assert set(nodes[e.dst].evidence) & set(e.evidence)   # the matched catalogue row
        if nodes[e.src].kind == "paper":     # and the citing paper's row: the one whose
            manifest = research_store.text(DOC_MANIFEST)              # local_file is the PDF
            rows = [r for r in e.evidence if r in nodes[e.src].evidence]
            assert len(rows) == 1 and PAPER_PDF_URI.removeprefix("file://") in manifest[
                rows[0].start:rows[0].end]
            assert docs == {DOC_PAPER, DOC_MANIFEST}
        else:
            assert docs == {DOC_READING, DOC_MANIFEST}


def test_calls_procedure_across_documents_names_the_target():
    from types import SimpleNamespace

    from adr_store.graph.model import EvidenceRef
    from adr_store.graph.sources.common import procedure_steps
    from tests.store.units_fixtures import D1, D2, sample_unit

    texts = {D1: "Refer to IRM 1.2 now. Refer to IRM 1.3 now. Step three.",
             D2: "The second procedure."}

    def step(i, text, ref, nxt):
        a = texts[D1].index(text)
        return {"id": f"s{i}", "type": "subprocedure", "text": text, "span": [a, a + len(text)],
                "tool": None, "subprocedure_ref": ref, "next": [{"to": n} for n in nxt]}

    caller = sample_unit("procedure", ref="IRM 1.1", text=texts[D1], doc_id=D1, body={"steps": [
        step(1, "Refer to IRM 1.2 now.", "IRM 1.2", ["s2"]),
        step(2, "Refer to IRM 1.3 now.", "IRM 1.3", ["s3"]),
        {"id": "s3", "type": "end", "text": "", "span": None, "next": []}]})
    other = sample_unit("procedure", ref="IRM 1.2", text=texts[D2], doc_id=D2,
                        body={"steps": []})
    local = sample_unit("procedure", ref="IRM 1.3", text="Step three.", doc_id=D1,
                        body={"steps": []})
    ctx = SimpleNamespace(units=[caller, other, local], applicability=None, cache={},
                          text=texts.__getitem__, touches=lambda *docs: True)
    _, edges, _ = procedure_steps(ctx)
    calls = {e.dst: e for e in edges if e.predicate == "calls_procedure"}
    far = calls[node_id("procedure", other.unit_id)]
    assert far.evidence == (EvidenceRef(doc_id=D1, start=9, end=16),
                            EvidenceRef(doc_id=D2, start=0, end=len(texts[D2])))
    near = calls[node_id("procedure", local.unit_id)]
    assert {r.doc_id for r in near.evidence} == {D1} and len(near.evidence) == 1
    ends = [e for e in edges if e.predicate == "next_step" and e.dst.endswith("#s3")]
    assert len(ends) == 1 and len(ends[0].evidence) == 1    # into the end step: its source only


def test_inputs_record_the_index_dedup_and_patterns(gov_store, tmp_path):
    import hashlib

    from adr_store.graph.sources.common import PATTERNS_PATH

    inputs = graph_inputs(gov_store.path)
    assert inputs.index_fingerprint and inputs.dedup_id
    assert inputs.patterns_sha256 == hashlib.sha256(PATTERNS_PATH.read_bytes()).hexdigest()
    graph_id, m = write_graph(tmp_path, built(gov_store), None)
    assert (m.index_fingerprint, m.dedup_id, m.patterns_sha256) == (
        inputs.index_fingerprint, inputs.dedup_id, inputs.patterns_sha256)
    # no index at all: absent, recorded as None, and no near-duplicates
    bare = tmp_path / "bare"
    shutil.copytree(gov_store.path, bare, ignore=shutil.ignore_patterns("graph", "index"))
    none = graph_inputs(bare)
    assert (none.index_fingerprint, none.dedup_id) == (None, None)
    assert not edges_of(build_graph(none), "near_duplicate_of")


@pytest.mark.parametrize("damage", ["dedup", "index"])
def test_a_damaged_index_or_dedup_overlay_fails_the_build(gov_store, tmp_path, damage):
    store = tmp_path / "s"
    shutil.copytree(gov_store.path, store, ignore=shutil.ignore_patterns("graph"))
    if damage == "dedup":
        (overlay,) = (store / "dedup").rglob("*.json")
        overlay.write_text("{}", encoding="utf-8")
    else:
        (store / "index" / "active.json").write_text("[]", encoding="utf-8")
    with pytest.raises(GraphError, match="cannot be read"):
        graph_inputs(store)


def test_supersedes_links_versions_and_as_of_picks_the_version_in_force(gov_store):  # T4
    g = built(gov_store)
    nodes = nodes_of(g)
    sup = edges_of(g, "supersedes")
    assert (node_id("document", DOC_117_NEW), node_id("document", DOC_117_OLD)) in {
        (e.src, e.dst) for e in sup}
    assert all(shard_key(e) is None for e in sup)        # both versions: the cross shard

    def provisions(ref: str) -> set[str]:
        return {i for i, n in nodes.items() if n.kind == "provision"
                and n.attrs["provision_id"] == ref}

    changed = provisions("33 CFR 117.40(a)")
    assert len(changed) == 2
    assert any(e.src in changed and e.dst in changed for e in sup)
    (same,) = provisions("33 CFR 117.5(p1)")                # one text in both versions
    assert {r.doc_id for r in nodes[same].evidence} == {DOC_117_OLD, DOC_117_NEW}
    assert all(e.src != e.dst for e in sup)

    def held(day: date, targets: set[str]) -> set[str]:
        return {e.dst for e in edges_of(g, "has_unit") if e.dst in targets and in_force(e, day)}

    before, after = held(date(2025, 9, 1), changed), held(date(2026, 7, 1), changed)
    assert len(before) == len(after) == 1 and before != after
    (old,) = before
    assert {r.doc_id for r in nodes[old].evidence} == {DOC_117_OLD}
    assert held(date(2025, 9, 1), provisions("33 CFR 117.821(a)")) == set()   # added later
    assert held(date(2026, 7, 1), provisions("33 CFR 117.821(a)"))
    assert held(date(2025, 9, 1), {same}) == held(date(2026, 7, 1), {same}) == {same}


def test_build_restricted_to_documents(gov_store):
    g = built(gov_store)
    part = build_graph(graph_inputs(gov_store.path), docs=frozenset({DOC_117_NEW}))
    assert set(part.shards) == {DOC_117_NEW}
    assert part.shards[DOC_117_NEW] == g.shards[DOC_117_NEW]
    assert part.cross == g.cross              # every cross edge here touches the new version


def _adr(store: Path, *args: str, seed: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    return subprocess.run([sys.executable, "-m", "adr_store.cli", "graph", *args, "--store",
                           str(store)], capture_output=True, text=True, env=env, check=True,
                          cwd=Path(__file__).parents[2])


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_build_is_byte_stable_across_processes(gov_store, tmp_path):  # T1
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        shutil.copytree(gov_store.path, d, ignore=shutil.ignore_patterns("graph"))
    ids = [_adr(a, "build", seed="1").stdout.split()[0],
           _adr(b, "build", seed="2").stdout.split()[0]]
    assert ids[0] == ids[1] and re.fullmatch(r"[0-9a-f]{64}", ids[0])
    assert _tree(a / "graph") == _tree(b / "graph")
    assert read_graph_head(a) is None                    # a candidate: HEAD does not move
    again = _adr(a, "build", seed="3").stdout.split()[0]  # the same build again is a no-op
    assert again == ids[0] and _tree(a / "graph") == _tree(b / "graph")


def test_stats_prints_counts_per_kind_and_predicate(gov_store, tmp_path, capsys):
    store = tmp_path / "s"
    shutil.copytree(gov_store.path, store, ignore=shutil.ignore_patterns("graph"))
    assert cli.main(["graph", "build", "--store", str(store)]) == 0
    graph_id = capsys.readouterr().out.split()[0]
    assert cli.main(["graph", "stats", "--store", str(store), "--graph", graph_id]) == 0
    out = capsys.readouterr().out
    g = load_graph(store, graph_id)
    for kind, n in Counter(x.kind for x in g.nodes.values()).items():
        assert re.search(rf"^\s+{kind}\s+{n}$", out, re.MULTILINE), kind
    for pred, n in Counter(e.predicate for e in g.edges).items():
        assert re.search(rf"^\s+{pred}\s+{n}$", out, re.MULTILINE), pred
    assert cli.main(["graph", "stats", "--store", str(store)]) == 2      # no graph/HEAD yet
    assert "graph/HEAD" in capsys.readouterr().err


def test_build_refuses_without_units_head(tmp_path, capsys):
    store = make_units_store(tmp_path / "s", BENCH_DOCS)
    with pytest.raises(GraphError, match="NO_UNITS"):
        graph_inputs(store.path)
    assert cli.main(["graph", "build", "--store", str(store.path)]) == 2
    assert "NO_UNITS" in capsys.readouterr().err
    assert not (store.path / "graph").exists()


def test_evidence_time_rules_by_predicate():
    from types import SimpleNamespace

    from adr_store.graph.model import EvidenceRef
    from adr_store.graph.sources.common import evidence_time

    def env(a, b):
        return SimpleNamespace(valid_from=a, valid_to=b)

    d1, d2, d3, d4 = date(2024, 1, 1), date(2025, 1, 1), date(2026, 1, 1), date(2027, 1, 1)
    ctx = SimpleNamespace(applicability=SimpleNamespace(records={
        "old": env(d1, d3), "new": env(d2, None), "late": env(d4, None),
        "none": env(None, None)}))
    ev = [EvidenceRef(doc_id="new", start=0, end=1), EvidenceRef(doc_id="old", start=0, end=1)]
    assert evidence_time(ctx, ev) == (d2, d3, "envelope")                  # intersection
    assert evidence_time(ctx, ev, "supersedes") == (d2, None, "envelope")  # the newer's
    assert evidence_time(ctx, ev, "near_duplicate_of") == (d1, None, "envelope")   # union
    apart = [EvidenceRef(doc_id="late", start=0, end=1), ev[1]]
    assert evidence_time(ctx, apart) == (d4, d4, "envelope")     # empty: clamped at its start
    mixed = [ev[0], EvidenceRef(doc_id="none", start=0, end=1)]
    for pred in ("", "near_duplicate_of"):
        assert evidence_time(ctx, mixed, pred) == (None, None, "no_valid_time")
    assert evidence_time(ctx, mixed, "supersedes") == (d2, None, "envelope")
