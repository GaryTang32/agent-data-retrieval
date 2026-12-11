"""The graph contracts and write-once overlay (Phase 5 Task 1)."""

import json
from datetime import date

import pytest

from adr_store.graph.model import (
    NODE_KINDS,
    PREDICATES_PATH,
    Edge,
    EvidenceRef,
    GraphError,
    Node,
    check_graph,
    edge_id,
    load_predicates,
    node_id,
)
from adr_store.graph.overlay import (
    BuiltGraph,
    _set_graph_head,
    lexicon_key,
    load_graph,
    read_graph_head,
    write_graph,
)
from adr_store.tables.parse import base_key


def ev(doc="d1", s=0, e=5):
    return EvidenceRef(doc_id=doc, start=s, end=e)


def node(kind, key, labels=None, evidence=None):
    labels = [key] if labels is None else labels
    return Node(node_id=node_id(kind, key), kind=kind, labels=tuple(labels),
                evidence=tuple(evidence if evidence is not None else [ev()]))


def edge(pred, src, dst, evidence=None, **kw):
    evidence = tuple(evidence or [ev()])
    f = dict(valid_from=None, valid_to=None, valid_reason="no_valid_time", recorded_from=0)
    f.update(kw)
    return Edge(edge_id=edge_id(pred, src, dst, evidence), predicate=pred, src=src, dst=dst,
                evidence=evidence, **f)


P1, P2, P3 = (node("provision", k) for k in ("a", "b", "c"))
E1 = edge("cites", P1.node_id, P2.node_id)
E2 = edge("cites", P2.node_id, P3.node_id)
E3 = edge("cites", P1.node_id, P3.node_id)


def built(edges, nodes=(P1, P2, P3), doc="d1"):
    return BuiltGraph(corpus="c", snapshot="s", tables_id=None, units_id=None,
                      predicates_sha256="0" * 64, patterns_sha256="1" * 64, cross={},
                      shards={doc: (list(nodes), list(edges))})


def recorded(g, e):
    (found,) = [x for x in g.edges if x.edge_id == e.edge_id]
    return found.recorded_from, found.recorded_to


def test_predicates_file_is_the_closed_vocabulary():
    preds = load_predicates()
    assert set(preds) == {"contains", "cites", "exception_of", "context_of", "defines",
        "uses_term", "supersedes", "amends_part", "issued_by", "in_docket", "part_of_agency",
        "names_waterway", "authored_by", "published_in", "in_topic", "also_listed_in",
        "cites_paper", "next_step", "calls_system", "calls_procedure", "mentions",
        "near_duplicate_of", "has_unit"}
    for p in preds.values():
        assert set(p.domain + p.range) <= set(NODE_KINDS) and p.source
    assert {"document", "section"} <= set(preds["contains"].domain)


def test_check_graph_refuses_unknown_predicate_wrong_range_and_missing_evidence():
    preds = load_predicates()
    nodes = {n.node_id: n for n in (P1, P2)}
    check_graph(nodes, [E1], preds)
    bad = [
        edge("likes", P1.node_id, P2.node_id),
        edge("defines", P1.node_id, P2.node_id),  # range is concept
        Edge(edge_id="x", predicate="cites", src=P1.node_id, dst=P2.node_id, evidence=(),
             valid_from=None, valid_to=None, valid_reason="no_valid_time", recorded_from=1),
        edge("cites", P1.node_id, "provision:missing"),
    ]
    for e in bad:
        with pytest.raises(GraphError):
            check_graph(nodes, [e], preds)
    with pytest.raises(GraphError):  # a provision needs evidence
        check_graph({"provision:z": node("provision", "z", evidence=[])}, [], preds)
    check_graph({"document:z": node("document", "z", evidence=[])}, [], preds)


def test_edge_id_ignores_time_fields():
    a = edge("cites", "provision:a", "provision:b")
    b = edge("cites", "provision:a", "provision:b", recorded_from=9, valid_reason="envelope")
    assert a.edge_id == b.edge_id and len(a.edge_id) == 24
    assert edge_id("cites", "provision:a", "provision:b", (ev(e=6),)) != a.edge_id


def test_append_and_invalidate_keeps_recorded_from_and_moves_dropped_edges_to_history(tmp_path):
    g1, m1 = write_graph(tmp_path, built([E1, E2]), parent=None)
    g2, m2 = write_graph(tmp_path, built([E1, E3]), parent=g1)
    h = load_graph(tmp_path, g2, history=True)
    assert m1.seq == 1 and m2.seq == 2 and m2.parent == g1
    assert recorded(h, E1) == (1, None) and recorded(h, E3) == (2, None)
    assert recorded(h, E2) == (1, 2)  # invalidated, not deleted
    live = load_graph(tmp_path, g2)
    assert {e.edge_id for e in live.edges} == {E1.edge_id, E3.edge_id}
    g3, _ = write_graph(tmp_path, built([E1]), parent=g2)
    h3 = load_graph(tmp_path, g3, history=True)
    assert recorded(h3, E2) == (1, 2) and recorded(h3, E3) == (2, 3)


def test_write_is_byte_stable_and_write_once(tmp_path):
    g1, _ = write_graph(tmp_path, built([E1, E2]), parent=None)
    files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    again, _ = write_graph(tmp_path, built([E2, E1], nodes=(P3, P1, P2)), parent=None)
    assert again == g1
    assert files == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    shard = next((tmp_path / "graph" / "builds" / g1 / "shards").iterdir())
    shard.write_bytes(b"other\n")
    with pytest.raises(GraphError):
        load_graph(tmp_path, g1)
    with pytest.raises(GraphError):
        write_graph(tmp_path, built([E1, E2]), parent=None)


def test_lexicon_maps_every_label_key_to_sorted_node_ids(tmp_path):
    n1 = node("concept", "x", labels=["Navigable  Waters.", "nav"])
    n2 = node("concept", "y", labels=["navigable waters"])
    g, m = write_graph(tmp_path, built([], nodes=(n2, n1)), parent=None)
    lex = load_graph(tmp_path, g).lexicon
    assert lex["navigable waters"] == (n1.node_id, n2.node_id)
    assert lex["nav"] == (n1.node_id,) and lexicon_key("Nav.") == base_key("Nav.")
    assert m.counts["labels"] == 2


def test_head_moves_only_to_a_loadable_build(tmp_path):
    assert read_graph_head(tmp_path) is None
    g, _ = write_graph(tmp_path, built([E1]), parent=None)
    assert read_graph_head(tmp_path) is None
    _set_graph_head(tmp_path, g)
    assert read_graph_head(tmp_path) == g
    with pytest.raises(GraphError):
        _set_graph_head(tmp_path, "0" * 64)


def intervals(g, e):
    return sorted((x.recorded_from, x.recorded_to) for x in g.edges if x.edge_id == e.edge_id)


def test_reappearing_edge_keeps_its_closed_intervals(tmp_path):
    a, _ = write_graph(tmp_path, built([E1, E2]), parent=None)
    b, _ = write_graph(tmp_path, built([E1]), parent=a)
    c, _ = write_graph(tmp_path, built([E1, E2]), parent=b)
    h = load_graph(tmp_path, c, history=True)
    assert intervals(h, E2) == [(1, 2), (3, None)]
    d, _ = write_graph(tmp_path, built([E1]), parent=c)
    h = load_graph(tmp_path, d, history=True)
    assert intervals(h, E2) == [(1, 2), (3, 4)] and intervals(h, E1) == [(1, None)]


def two_shards(first, second):
    return BuiltGraph(corpus="c", snapshot="s", tables_id=None, units_id=None,
                      predicates_sha256="0" * 64, patterns_sha256="1" * 64, cross={},
                      shards={"d1": ([first], []), "d2": ([second], [])})


def test_contributions_of_one_node_in_two_shards_merge(tmp_path):
    """A node two documents emit is a contribution in each shard; the loaded node is their
    merge, ordered by first label then document: labels first-seen, evidence the union."""
    a = node("waterway", "w", labels=["smith river", "Smith River"], evidence=[ev("d1", 0, 5)])
    b = node("waterway", "w", labels=["Smith River"], evidence=[ev("d2", 3, 9)])
    g, m = write_graph(tmp_path, two_shards(a, b), parent=None)
    got = load_graph(tmp_path, g).nodes[a.node_id]
    assert got.labels == ("Smith River", "smith river")       # byte-smallest first label first
    assert got.evidence == (ev("d1", 0, 5), ev("d2", 3, 9))
    assert m.counts["nodes"] == 1 and m.shards["d1"].rows == m.shards["d2"].rows == 1
    assert load_graph(tmp_path, g).lexicon["smith river"] == (a.node_id,)


def test_contributions_that_disagree_are_refused(tmp_path):
    kind = Node(node_id=P1.node_id, kind="concept", labels=("a",), evidence=(ev(),))
    attrs = (P1.model_copy(update={"attrs": {"version": "1"}}),
             P1.model_copy(update={"attrs": {"version": "2"}}))
    for first, second in ((P1, kind), attrs):
        with pytest.raises(GraphError, match="emitted as|conflicting attrs"):
            write_graph(tmp_path, two_shards(first, second), parent=None)
    b = BuiltGraph(corpus="c", snapshot="s", tables_id=None, units_id=None,
                   predicates_sha256="0" * 64, patterns_sha256="1" * 64, cross={},
                   shards={"d1": ([P1, P1], [])})
    with pytest.raises(GraphError, match="twice"):
        write_graph(tmp_path, b, parent=None)


def test_duplicate_edge_in_a_build_is_refused(tmp_path):
    with pytest.raises(GraphError):
        write_graph(tmp_path, built([E1, E1]), parent=None)


def test_check_graph_other_refusals():
    preds = load_predicates()
    nodes = {n.node_id: n for n in (P1, P2)}
    concept = node("concept", "k")
    nodes[concept.node_id] = concept
    cases = [
        edge("cites", concept.node_id, P2.node_id),  # domain
        E1.model_copy(update={"edge_id": "0" * 24}),  # wrong id
        edge("cites", P1.node_id, P2.node_id, valid_reason="envelope",
             valid_from=date(2020, 1, 2), valid_to=date(2020, 1, 1)),
        edge("cites", P1.node_id, P2.node_id, valid_from=date(2020, 1, 1)),  # no_valid_time
    ]
    for e in cases:
        with pytest.raises(GraphError):
            check_graph(nodes, [e], preds)
    for n in (node("provision", "z", labels=[]), node("bogus", "z")):
        with pytest.raises(GraphError):
            check_graph({n.node_id: n}, [], preds)


def test_load_predicates_refusals(tmp_path):
    good = json.loads(PREDICATES_PATH.read_text(encoding="utf-8"))[0]

    def attempt(rows):
        p = tmp_path / "p.json"
        p.write_text(json.dumps(rows))
        with pytest.raises(GraphError):
            load_predicates(p)
    attempt([good, good])
    attempt([{**good, "domain": ["nonsense"]}])
    attempt([{k: v for k, v in good.items() if k != "cardinality"}])
    attempt([{**good, "cardinality": "some"}])
    assert all(p.cardinality for p in load_predicates().values())


def test_load_refuses_missing_shard_and_non_canonical_manifest(tmp_path):
    g, _ = write_graph(tmp_path, built([E1]), parent=None)
    d = tmp_path / "graph" / "builds" / g
    mpath = d / "manifest.json"
    raw = mpath.read_bytes()
    mpath.write_bytes(json.dumps(json.loads(raw), indent=1).encode())
    with pytest.raises(GraphError):  # hash no longer the id
        load_graph(tmp_path, g)
    mpath.write_bytes(raw)
    next((d / "shards").iterdir()).unlink()
    with pytest.raises(GraphError):
        load_graph(tmp_path, g)
