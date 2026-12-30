"""The four typed graph tools (Phase 5 spec §3 constraints 2, 3, 6, 7; §5.3; §6; §10; P8; Task 4):
`graph_find`, `graph_neighbors`, `graph_paths` and `related` in `adr_store.tools.Tools`, on the
caller's visible subgraph (`graph.view.visible`), under the applicability filters, recorded time
(`known_at`) and snapshot handles that name the graph.

The store is `graph_fixtures.make_gov_graph_store`: the gov fixture documents with per-document
access (acme-0 lacks FR 2025-20002, acme-1 lacks FR 2025-20001, both lack the IRM chapter) and
the graph promoted to graph/HEAD. Reference stores hold a graph built from one caller's documents
alone (`build_graph(docs=...)`, the cross edges kept only when all their documents are the
caller's). Every index is lexical-only: no model is loaded. Everything under `tmp_path`."""

from __future__ import annotations

import dataclasses
import json
import shutil
from datetime import date, timedelta

import pytest

from adr_store import acl, cli, handles, tools
from adr_store import tools_graph as tg
from adr_store.applicability import Filters, load_overlay
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.model import node_id
from adr_store.graph.overlay import (
    _set_graph_head,
    load_graph,
    load_graph_shards,
    read_graph_head,
    write_graph,
)
from adr_store.graph.ppr import load_ppr_config
from adr_store.graph.view import visible
from adr_store.tools import ToolError
from tests.store.graph_fixtures import (
    DOC_117_NEW,
    DOC_117_OLD,
    DOC_FR1,
    DOC_FR2,
    DOC_FR3,
    make_gov_graph_store,
)
from tests.store.tables_fixtures import T0

NOW = T0 + timedelta(minutes=1)
AUDITOR = "user:auditor"
WITHOUT_FR2 = "user:acme-0"     # the middle document of the docket paths is hidden
WITHOUT_FR1 = "user:acme-1"
USERS = [AUDITOR, WITHOUT_FR2, WITHOUT_FR1, "user:globex-0"]
FR1, FR2, FR3 = (node_id("fr_document", f"2025-2000{i}") for i in (1, 2, 3))
GRAPH_TOOLS = ("graph_find", "graph_neighbors", "graph_paths", "related")


@pytest.fixture(scope="module")
def gov_store(tmp_path_factory):
    return make_gov_graph_store(tmp_path_factory.mktemp("graph-tools") / "gov")


def tools_as(store, caller: str = AUDITOR) -> tools.Tools:
    return tools.Tools(store.path, acl=True, caller=caller, clock=lambda: NOW)


def view_docs(store_path, caller: str) -> frozenset[str]:
    snap = acl.read_head(store_path)[1]
    ps = set(snap.directory[caller])
    return frozenset(d for d, v in snap.docs.items() if ps & set(v))


def _copy(store, dest, *, graph: bool = False):
    shutil.copytree(store.path, dest, ignore=None if graph else shutil.ignore_patterns("graph"))
    return dest


def view_graph_store(store, caller: str, dest):
    """A copy of the store whose graph/HEAD is built from the caller's documents alone."""
    path = _copy(store, dest)
    docs = view_docs(path, caller)
    built = build_graph(graph_inputs(path), docs=docs)
    built = dataclasses.replace(built, cross={
        k: es for k, es in built.cross.items()
        if all(r.doc_id in docs for e in es for r in e.evidence)})
    graph_id, _ = write_graph(path, built, None)
    _set_graph_head(path, graph_id)
    return path


def tools_on_view_graph(store, caller: str, dest) -> tools.Tools:
    path = view_graph_store(store, caller, dest)
    return tools.Tools(path, acl=True, caller=caller, clock=lambda: NOW)


def log_lines(path) -> list[dict]:
    return [json.loads(x) for x in (path / "log" / "retrieval.jsonl").read_text(
        encoding="utf-8").splitlines()]


def node_by_label(store, label: str, kind: str | None = None) -> str:
    g = load_graph(store.path, read_graph_head(store.path))
    found = sorted(n.node_id for n in g.nodes.values() if label in n.labels
                   and (kind is None or n.kind == kind))
    assert len(found) == 1, (label, found)
    return found[0]


def provisions(store, ref: str) -> list[str]:
    g = load_graph(store.path, read_graph_head(store.path))
    return sorted(i for i, n in g.nodes.items() if n.kind == "provision"
                  and n.attrs["provision_id"] == ref)


def evidence_docs(res) -> set[str]:
    out = set()
    for n in getattr(res, "nodes", []):
        out |= {e["doc_id"] for e in n.evidence}
    for e in getattr(res, "edges", []):
        out |= {x["doc_id"] for x in e.evidence}
    for p in getattr(res, "paths", []):
        out |= {x["doc_id"] for e in p["edges"] for x in e["evidence"]}
    return out


# -- P8: the visible subgraph -----------------------------------------------------------------

def test_view_equals_the_graph_of_the_view_documents(gov_store, tmp_path):   # P8, constraint 6
    g = load_graph(gov_store.path, read_graph_head(gov_store.path), history=True)
    for k, caller in enumerate(USERS):
        docs = view_docs(gov_store.path, caller)
        ref_path = view_graph_store(gov_store, caller, tmp_path / f"ref{k}")
        ref = load_graph(ref_path, read_graph_head(ref_path), history=True)
        mine = visible(g, docs, as_of=None, include_superseded=True, known_at=None)
        theirs = visible(ref, None, as_of=None, include_superseded=True, known_at=None)
        assert mine.nodes == theirs.nodes and mine.out == theirs.out and mine.inn == theirs.inn
        assert all(r.doc_id in docs for n in mine.nodes.values() for r in n.evidence)
        assert all(r.doc_id in docs for es in mine.out.values() for e in es
                   for r in e.evidence)
    everything = visible(g, None, as_of=None, include_superseded=True, known_at=None)
    assert set(everything.nodes) == set(g.nodes)


def test_hidden_documents_hide_labels_evidence_and_edges(gov_store):            # P8
    river = node_by_label(gov_store, "Smith River", "waterway")
    full = tools_as(gov_store).graph_neighbors(river, direction="in")
    assert full.node.labels == ["Smith River", "smith river"]
    assert {e["doc_id"] for e in full.node.evidence} == {DOC_117_NEW, DOC_FR1}
    assert len(full.edges) == 2
    part = tools_as(gov_store, WITHOUT_FR1).graph_neighbors(river, direction="in")
    assert part.node.labels == ["Smith River"]               # FR 2025-20001's spelling is gone
    assert {e["doc_id"] for e in part.node.evidence} == {DOC_117_NEW}
    assert [e.src for e in part.edges] == [e.src for e in full.edges if e.src != FR1]
    assert DOC_FR1 not in evidence_docs(part)
    # the match type follows the visible labels
    assert tools_as(gov_store).graph_find("smith river").match[0] == "exact"
    assert tools_as(gov_store, WITHOUT_FR1).graph_find("smith river").match[0] == "key"


def test_paths_never_pass_through_hidden_nodes(gov_store, tmp_path):            # Review Focus 1
    cfr_117 = node_by_label(gov_store, "33 CFR 117", "cfr_part")
    preds = ["amends_part", "^amends_part", "in_docket", "^in_docket"]
    full = tools_as(gov_store).graph_paths(FR1, preds, end=cfr_117, max_hops=3)
    assert [p["nodes"] for p in full.paths] == [
        [FR1, cfr_117], [FR1, node_by_label(gov_store, "USCG-2025-0101"), FR2, cfr_117]]
    mine = tools_as(gov_store, WITHOUT_FR2).graph_paths(FR1, preds, end=cfr_117, max_hops=3)
    assert [p["nodes"] for p in mine.paths] == [[FR1, cfr_117]]
    ref = tools_on_view_graph(gov_store, WITHOUT_FR2, tmp_path / "ref")
    for call in (lambda t: t.graph_paths(FR1, preds, end=cfr_117, max_hops=3),
                 lambda t: t.graph_paths(FR1, ["in_docket", "^in_docket", "amends_part"]),
                 lambda t: t.graph_paths(FR1, ["issued_by", "^issued_by"]),
                 lambda t: t.graph_paths(FR1, ["^names_waterway", "names_waterway"])):
        a, b = call(tools_as(gov_store, WITHOUT_FR2)), call(ref)
        assert (a.paths, a.nodes) == (b.paths, b.nodes)
        assert DOC_FR2 not in evidence_docs(a)
    # with the middle document visible, the typed walk reaches both parts it amends
    walk = tools_as(gov_store).graph_paths(FR1, ["in_docket", "^in_docket", "amends_part"])
    assert sorted(p["nodes"][-1] for p in walk.paths) == sorted(
        [cfr_117, node_by_label(gov_store, "33 CFR 165", "cfr_part")])
    assert all(len(p["nodes"]) == 4 and p["nodes"][2] == FR2 for p in walk.paths)
    assert tools_as(gov_store, WITHOUT_FR2).graph_paths(
        FR1, ["in_docket", "^in_docket", "amends_part"]).paths == []


def test_cycles_terminate_and_respect_max_hops(gov_store):                     # Review Focus 2
    from adr_store.graph.model import Edge, EvidenceRef, Node, edge_id
    from adr_store.graph.view import view_of

    ev = (EvidenceRef(doc_id="d" * 64, start=0, end=1),)

    def e(s, d):
        return Edge(edge_id=edge_id("cites", s, d, ev), predicate="cites", src=s, dst=d,
                    evidence=ev, valid_from=None, valid_to=None,
                    valid_reason="no_valid_time", recorded_from=1)

    nodes = [Node(node_id=x, kind="provision", labels=(x,), evidence=ev) for x in "abcd"]
    # a 3-cycle a -> b -> c -> a, a chord a -> c and a tail c -> d
    v = view_of("cyc", nodes, [e("a", "b"), e("b", "c"), e("c", "a"), e("a", "c"), e("c", "d")])
    for hops in (1, 2, 3):
        got = tg.all_paths(v, "a", "d", ("cites", "^cites"), hops)
        assert all(len(p) <= hops and len({x for x, _ in p}) == len(p) for p in got)
    assert [[x for x, _ in p] for p in tg.all_paths(v, "a", "d", ("cites",), 3)] == [
        ["c", "d"], ["b", "c", "d"]]
    assert tg.all_paths(v, "a", "a", ("cites", "^cites"), 3) == []    # never back to the start
    assert [(n, [x for x, _ in p]) for n, p in tg.typed_walk(v, "a", ("cites",) * 3)] == [
        ("d", ["b", "c", "d"])]
    # through the tool: the bounds are refused, never truncated silently
    t = tools_as(gov_store)
    (p1081,) = provisions(gov_store, "33 CFR 117.1081(a)(1)")
    for bad in (dict(max_hops=4), dict(max_hops=0)):
        with pytest.raises(ToolError, match="max_hops"):
            t.graph_paths(p1081, ["cites"], end=p1081, **bad)
    with pytest.raises(ToolError, match="predicates"):
        t.graph_paths(p1081, ["cites"] * 4)
    with pytest.raises(ToolError, match="predicate"):
        t.graph_paths(p1081, ["cites", "nope"])
    res = t.graph_paths(p1081, ["cites", "^cites", "cites", "^cites"], end=p1081, max_hops=3)
    assert res.paths == []
    back = t.graph_paths(p1081, ["cites", "^cites"])
    assert all(p["nodes"][-1] != p1081 for p in back.paths)


# -- graph_find ---------------------------------------------------------------------------------

def test_find_normalises_rule_ids_and_entity_names_and_returns_all_matches(gov_store):  # RF 4
    t = tools_as(gov_store)
    both = provisions(gov_store, "33 CFR 117.40(a)")
    assert len(both) == 2
    g = load_graph(gov_store.path, read_graph_head(gov_store.path))
    new = [n for n in both if {r.doc_id for r in g.nodes[n].evidence} == {DOC_117_NEW}]
    for text in ("§117.40(a)", "33 C.F.R. § 117.40 (a)", "117.40(a)"):
        res = t.graph_find(text, include_superseded=True)
        assert sorted(n.node_id for n in res.nodes) == both and set(res.match) == {"alias"}
        assert [n.node_id for n in t.graph_find(text).nodes] == new       # the version in force
    old = t.graph_find("33 CFR 117.40(a)", as_of="2025-09-01")
    assert [n.node_id for n in old.nodes] == sorted(set(both) - set(new))
    assert old.match == ["exact"]
    river = node_by_label(gov_store, "Smith River", "waterway")
    found = t.graph_find("the Smith River")                  # the Phase 3 waterway key
    assert ([n.node_id for n in found.nodes], found.match) == ([river], ["alias"])
    coast = t.graph_find("COAST  guard")
    assert [n.kind for n in coast.nodes] == ["agency"] and coast.match == ["key"]
    rna = t.graph_find("RNA")                                 # a concept's alternate label
    assert [n.kind for n in rna.nodes] == ["concept"] and rna.match == ["alias"]
    # every node a label names: the FR document and its document node; exact before key,
    # then by degree in the view, then id
    title = "Drawbridge Operation Regulation; Smith River, NC"
    res = t.graph_find(title)
    assert sorted(n.node_id for n in res.nodes) == sorted(
        [FR1, node_id("document", DOC_FR1)])
    deg = {n.node_id: len(t.graph_neighbors(n.node_id, direction="both").edges)
           for n in res.nodes}
    assert [n.node_id for n in res.nodes] == sorted(deg, key=lambda i: (-deg[i], i))
    assert [n.kind for n in t.graph_find(title, kinds=["document"]).nodes] == ["document"]
    with pytest.raises(ToolError, match="kinds"):
        t.graph_find(title, kinds=["nope"])
    assert t.graph_find("no such thing").nodes == []
    # a hidden document's node is not found, and is logged as not visible
    assert t.graph_find("2025-20002").nodes[0].node_id == FR2
    assert tools_as(gov_store, WITHOUT_FR2).graph_find("2025-20002").nodes == []
    last = log_lines(gov_store.path)[-1]
    assert last["tool"] == "graph_find" and last["not_visible"] == [FR2]
    assert last["graph"] == read_graph_head(gov_store.path) and last["results"] == []


def _in_force_section(store, number: str) -> str:
    g = load_graph(store.path, read_graph_head(store.path))
    (nid,) = [i for i, n in g.nodes.items() if n.kind == "section"
              and n.labels[0].startswith(f"§ {number} ") and n.attrs["doc_id"] == DOC_117_NEW]
    return nid


def test_find_resolves_cfr_section_and_part_citations(gov_store):
    """The CFR citation aliases (Task 15, from the citation grammar): a section node is found by
    the rule id of its heading's "§ S" in every form a provision's rule id is ("T CFR S", "§ S",
    "§S", and "section S" / "Sec. S" for both); a CFR part by "T CFR part N", "T CFR Part N"
    and "part N" (the title from the part, as a bare rule id takes it), besides "T CFR N"."""
    t = tools_as(gov_store)
    sec = _in_force_section(gov_store, "117.40")
    for text in ("33 CFR 117.40", "§ 117.40", "§117.40", "117.40", "section 117.40",
                 "Sec. 117.40", "33 C.F.R. § 117.40"):
        res = t.graph_find(text)
        assert [(n.node_id, m) for n, m in zip(res.nodes, res.match, strict=True)] == [
            (sec, "alias")], text
        assert [n.node_id for n in t.graph_find(text, kinds=["provision"]).nodes] == []
    # every version's section when superseded documents are admitted, in the usual order
    both = t.graph_find("§ 117.40", include_superseded=True)
    assert len(both.nodes) == 2 and sec in {n.node_id for n in both.nodes}
    assert {n.labels[0] for n in both.nodes} == {"§ 117.40 Advance notice for drawbridge opening."}
    assert both.match == ["alias", "alias"]            # one match type: degree, then id
    deg = {n.node_id: len(t.graph_neighbors(n.node_id, direction="both",
                                            include_superseded=True).edges)
           for n in both.nodes}
    assert all(d < tg.NEIGHBOR_PAGE for d in deg.values())     # one page holds every edge
    assert [n.node_id for n in both.nodes] == sorted(deg, key=lambda i: (-deg[i], i))
    # the heading itself stays an exact match; a paragraph stays a provision
    assert t.graph_find("§ 117.40 Advance notice for drawbridge opening.").match == ["exact"]
    assert {n.kind for n in t.graph_find("section 117.40(a)").nodes} == {"provision"}
    part = node_by_label(gov_store, "33 CFR 117", "cfr_part")
    for text in ("33 CFR part 117", "33 CFR Part 117", "33 C.F.R. part 117", "part 117",
                 "Part 117"):
        res = t.graph_find(text)
        assert ([n.node_id for n in res.nodes], res.match) == ([part], ["alias"]), text
    assert t.graph_find("33 CFR 117").match == ["exact"]
    for text in ("part 999", "§ 117.9999", "section", "part", "§§ 117.4-117.5"):
        assert t.graph_find(text).nodes == [], text
    assert tg.cfr_part_alias("47 CFR part 73") == "47 CFR 73"
    assert tg.cfr_part_alias("part 73") == "47 CFR 73"
    assert tg.cfr_part_alias("part 12") is None           # no title for a bare part 12
    assert tg.citation_rule_id("sec. 165.13") == "33 CFR 165.13"


def test_a_hidden_nodes_citation_alias_finds_nothing_and_reveals_nothing(gov_store):
    """A citation alias of a node the caller cannot see finds nothing, exactly as one of a node
    that does not exist: no node, no truncation, the same rendered text; the hidden ids go to
    the log only. globex-0 sees the IRM chapter only."""
    from adr_eval import agent5

    t = tools_as(gov_store, "user:globex-0")
    assert tools_as(gov_store).graph_find("§ 117.40").nodes            # it exists
    for hidden, absent in (("§ 117.40", "§ 117.9999"), ("33 CFR 117.40", "33 CFR 117.9999"),
                           ("section 117.40", "section 117.9999"),
                           ("33 CFR part 117", "33 CFR part 999"), ("part 117", "part 999")):
        a, b = t.graph_find(hidden), t.graph_find(absent)
        assert a.nodes == b.nodes == [] and a.match == b.match == []
        assert a.truncated is b.truncated is False
        assert agent5._render("graph_find", a) == agent5._render("graph_find", b)
        last = log_lines(gov_store.path)[-1]
        assert last["results"] == [] and last["not_visible"] == []    # the absent one
    t.graph_find("§ 117.40")
    last = log_lines(gov_store.path)[-1]
    assert last["results"] == [] and _in_force_section(gov_store, "117.40") in last["not_visible"]


def test_find_is_bounded(gov_store, monkeypatch):
    monkeypatch.setattr(tg, "FIND_LIMIT", 1)
    res = tools_as(gov_store).graph_find("Drawbridge Operation Regulation; Smith River, NC")
    assert len(res.nodes) == 1 and res.truncated


# -- graph_neighbors ----------------------------------------------------------------------------

def test_neighbors_are_typed_and_carry_evidence_and_time(gov_store):
    t = tools_as(gov_store)
    res = t.graph_neighbors(FR1)
    assert res.node.node_id == FR1 and res.direction == "out"
    assert sorted({e.predicate for e in res.edges}) == [
        "amends_part", "in_docket", "issued_by", "names_waterway"]
    assert [(e.predicate, e.dst, e.edge_id) for e in res.edges] == sorted(
        (e.predicate, e.dst, e.edge_id) for e in res.edges)
    e = res.edges[0]
    assert e.valid_from == "2026-01-15" and e.valid_to is None and e.valid_reason == "envelope"
    assert e.recorded_from == 1 and e.recorded_to is None
    assert all(x["doc_id"] == DOC_FR1 for x in e.evidence)
    assert sorted(n.node_id for n in res.nodes) == sorted({x.dst for x in res.edges})
    only = t.graph_neighbors(FR1, ["issued_by"])
    assert {x.predicate for x in only.edges} == {"issued_by"} and len(only.edges) == 2
    back = t.graph_neighbors(node_by_label(gov_store, "USCG-2025-0101"), direction="in")
    assert sorted(x.src for x in back.edges) == [FR1, FR2]
    both = t.graph_neighbors(node_by_label(gov_store, "Coast Guard"), direction="both")
    assert {x.predicate for x in both.edges} == {"issued_by", "part_of_agency"}
    for bad in (dict(direction="up"), dict(predicates=["nope"]), dict(cursor="x")):
        with pytest.raises(ToolError):
            t.graph_neighbors(FR1, **bad)


def test_nodes_show_their_type_and_dates_from_visible_documents_only(gov_store):     # FR1, P8
    cfr = node_by_label(gov_store, "33 CFR 117", "cfr_part")
    res = tools_as(gov_store).graph_neighbors(cfr, ["amends_part"], direction="in")
    shown = {n.node_id: n.attrs for n in res.nodes}
    assert shown[FR1] == {"doc_id": DOC_FR1, "type": "Rule", "publication_date": "2025-12-01",
                          "effective_date": "2026-01-15"}
    assert shown[FR2] == {"doc_id": DOC_FR2, "type": "Proposed Rule",
                          "publication_date": "2025-08-01"}       # no effective_on: no key
    # a section shows where it is; a provision shows no attrs (only its evidence)
    river = node_by_label(gov_store, "Smith River", "waterway")
    sec = [n for n in tools_as(gov_store).graph_neighbors(river, direction="in").nodes
           if n.kind == "section"]
    assert sec and set(sec[0].attrs) == {"doc_id", "start", "end"}
    prov = tools_as(gov_store).graph_neighbors(provisions(gov_store, "33 CFR 117.5(p1)")[0])
    assert prov.node.attrs == {} and prov.node.evidence
    # a caller without FR 2025-20001 sees neither its node nor its attrs
    part = tools_as(gov_store, WITHOUT_FR1).graph_neighbors(cfr, ["amends_part"], direction="in")
    assert FR1 not in {n.node_id for n in part.nodes}
    assert all(DOC_FR1 not in json.dumps(n.attrs) for n in part.nodes)


def ev(x) -> str:
    return f"{x['doc_id']} [{x['start']}:{x['end']}]"


def check_row(line: str, n, e) -> None:
    """A row shows the other end's id (whose prefix is its kind), its visible labels (those that
    are not its id's key), its shown attrs, where it is (`at`), the edge's first evidence (`ev`,
    its document written once when it is where the node is) and the edge's times."""
    assert n.node_id.startswith(f"{n.kind}:")
    key = n.node_id.split(":", 1)[1]
    first = next((x for x in n.labels if x != key), None)
    assert first is None or first[:40] in line
    a = n.attrs
    for k, name in (("type", "type"), ("publication_date", "published"),
                    ("effective_date", "effective")):
        assert k not in a or f"{name} {a[k]}" in line
    x = e["evidence"][0] if isinstance(e, dict) else e.evidence[0]
    if a.get("doc_id") is not None:
        span = f" [{a['start']}:{a['end']}]" if "start" in a else ""
        assert f" at {a['doc_id']}{span}" in line
    if a.get("doc_id") == x["doc_id"]:
        assert f" ev [{x['start']}:{x['end']}]" in line and line.count(x["doc_id"]) == 1
    else:
        assert f" ev {ev(x)}" in line
    get = e.get if isinstance(e, dict) else lambda k: getattr(e, k)
    assert line.endswith(f" valid {get('valid_from') or '-'}..{get('valid_to') or '-'} rec "
                         f"{get('recorded_from')}..{get('recorded_to') or ''}".rstrip())


def test_renderings_put_the_page_first_and_one_row_per_edge_or_hop(gov_store):    # compact
    """The text an MCP client (and the G graph arm) reads: a header line before any row with
    the counts, the limit and `next_cursor` (or "no more"), so a cut never hides the cursor;
    then one line per edge (graph_neighbors) or hop (graph_paths) carrying the direction, the
    predicate and the other end (`check_row`); no separate node lines."""
    from adr_store import mcp_server

    t = tools_as(gov_store)
    cfr = node_by_label(gov_store, "33 CFR 117", "cfr_part")
    for kw in ({}, {"limit": 1}, {"limit": 1, "cursor": "1"}):
        res = t.graph_neighbors(cfr, ["amends_part"], direction="in", **kw)
        lines = mcp_server.render("graph_neighbors", res).splitlines()
        first = int(kw.get("cursor", 0)) + 1
        more = f"next_cursor: {res.next_cursor}" if res.next_cursor else "no more"
        assert lines[0].startswith(f"edges {first}-{first + len(res.edges) - 1} of "
                                   f"{res.total} (limit {res.limit}), {more}; in of {cfr} ")
        assert len(lines) == 1 + len(res.edges) + 1 and lines[-1].startswith("handle: ")
        nodes = {n.node_id: n for n in res.nodes}
        for k, (line, e) in enumerate(zip(lines[1:-1], res.edges, strict=True)):
            assert line.startswith(f"{first + k}. in amends_part {e.src} ")
            check_row(line, nodes[e.src], e)
    assert "next_cursor: 1" in mcp_server.render(
        "graph_neighbors", t.graph_neighbors(cfr, ["amends_part"], direction="in",
                                             limit=1)).splitlines()[0]
    both = t.graph_neighbors(node_by_label(gov_store, "Coast Guard"), direction="both")
    rows = mcp_server.render("graph_neighbors", both).splitlines()[1:-1]
    assert {r.split()[1] for r in rows} == {"in", "out"}
    for r, e in zip(rows, both.edges, strict=True):
        assert r.split()[1] == ("out" if e.src == both.node.node_id else "in")
    # a section shows where it is, the waterway edge's evidence beside it
    river = node_by_label(gov_store, "Smith River", "waterway")
    near = t.graph_neighbors(river, direction="in")
    rows = mcp_server.render("graph_neighbors", near).splitlines()[1:-1]
    nodes = {n.node_id: n for n in near.nodes}
    assert any(nodes[e.src].kind == "section" for e in near.edges)
    for r, e in zip(rows, near.edges, strict=True):
        check_row(r, nodes[e.src], e)
    # graph_paths: path i, hop j
    for kw in ({}, {"limit": 1}):
        paths = t.graph_paths(FR1, ["in_docket", "^in_docket"], **kw)
        lines = mcp_server.render("graph_paths", paths).splitlines()
        more = f"next_cursor: {paths.next_cursor}" if paths.next_cursor else "no more"
        assert lines[0].startswith(f"paths 1-{len(paths.paths)} of {paths.total} (limit "
                                   f"{paths.limit}), {more}; from {FR1} ")
        nodes = {n.node_id: n for n in paths.nodes}
        hops = [(i, j, p["nodes"][j], p["nodes"][j + 1], e) for i, p in enumerate(paths.paths, 1)
                for j, e in enumerate(p["edges"])]
        assert len(lines) == 1 + len(hops) + 1
        for line, (i, j, a, b, e) in zip(lines[1:-1], hops, strict=True):
            way = "out" if e["src"] == a else "in"
            assert line.startswith(f"{i}.{j + 1} {way} {e['predicate']} {b} ")
            check_row(line, nodes[b], e)
    # graph_find: the header, then one node a line
    found = t.graph_find("2025-20001")
    lines = mcp_server.render("graph_find", found).splitlines()
    assert lines[0].startswith(f"{len(found.nodes)} node(s) (limit {tg.FIND_LIMIT}), no more; ")
    assert FR1 in lines[1] and "type Rule" in lines[1] and DOC_FR1 in lines[1]
    cut = t.graph_find("Drawbridge Operation Regulation; Smith River, NC", limit=1)
    assert mcp_server.render("graph_find", cut).splitlines()[0].startswith(
        "1 node(s) (limit 1), more matched: raise limit (up to 20) or give kinds; ")
    # at the top limit there is no larger one to ask for
    top = dataclasses.replace(cut, limit=tg.FIND_LIMIT)
    assert mcp_server.render("graph_find", top).splitlines()[0].startswith(
        f"1 node(s) (limit {tg.FIND_LIMIT}), more matched: give kinds; ")


def test_unknown_and_hidden_nodes_get_one_message_and_are_logged(gov_store):
    t = tools_as(gov_store, WITHOUT_FR2)
    for call in (lambda: t.graph_neighbors(FR2), lambda: t.related(FR2),
                 lambda: t.graph_paths(FR2, ["in_docket"]),
                 lambda: t.graph_paths(FR1, ["in_docket"], end=FR2)):
        with pytest.raises(ToolError) as e:
            call()
        assert str(e.value) == tg.UNKNOWN_NODE
        assert log_lines(gov_store.path)[-1]["not_visible"] == [FR2]
    with pytest.raises(ToolError) as e:
        t.graph_neighbors("fr_document:1999-00000")
    assert str(e.value) == tg.UNKNOWN_NODE
    assert log_lines(gov_store.path)[-1]["not_visible"] == []


@pytest.fixture(scope="module")
def two_builds(gov_store, tmp_path_factory):
    """A copy of the store with a second graph build as graph/HEAD: build 1 is the full
    graph, build 2 the same without FR 2025-20003's edges (they move to history)."""
    path = _copy(gov_store, tmp_path_factory.mktemp("two-builds") / "s", graph=True)
    first = read_graph_head(path)
    built = build_graph(graph_inputs(path))
    ns, _ = built.shards[DOC_FR3]
    second, _ = write_graph(path, dataclasses.replace(
        built, shards={**built.shards, DOC_FR3: (ns, [])}), first)
    _set_graph_head(path, second)
    return path, first, second


def test_neighbors_history_returns_invalidated_edges_with_time(two_builds):
    path, _, second = two_builds
    t = tools.Tools(path, acl=True, caller=AUDITOR, clock=lambda: NOW)
    now = t.graph_neighbors(FR3)
    assert now.edges == [] and now.graph == second and now.known_at == 2
    past = t.graph_neighbors(FR3, history=True)
    assert len(past.edges) == 4
    assert {(e.recorded_from, e.recorded_to) for e in past.edges} == {(1, 2)}
    assert {e.predicate for e in past.edges} == {"amends_part", "in_docket", "issued_by"}
    assert all(e.valid_from == "2025-10-01" for e in past.edges)


def test_as_of_and_known_at_filters(gov_store, two_builds):
    path, _, _ = two_builds
    t = tools.Tools(path, acl=True, caller=AUDITOR, clock=lambda: NOW)
    at1 = t.graph_neighbors(FR3, known_at=1)
    assert len(at1.edges) == 4 and at1.known_at == 1
    assert all(e.recorded_to == 2 for e in at1.edges)       # known then, invalidated since
    assert t.graph_neighbors(FR3, known_at=2).edges == []
    for bad in (0, 3, "1", True):
        with pytest.raises(ToolError, match="known_at"):
            t.graph_neighbors(FR3, known_at=bad)
    # as_of: valid time and the documents in force then
    (p5,) = provisions(gov_store, "33 CFR 117.5(p1)")
    g = tools_as(gov_store)
    now = g.graph_neighbors(p5, ["uses_term"])
    then = g.graph_neighbors(p5, ["uses_term"], as_of="2025-09-01")
    assert {e["doc_id"] for x in now.edges for e in x.evidence} == {DOC_117_NEW}
    assert {e["doc_id"] for x in then.edges for e in x.evidence} == {DOC_117_OLD}
    assert all(x.valid_from <= "2025-09-01" < (x.valid_to or "9999") for x in then.edges)
    every = g.graph_neighbors(p5, ["uses_term"], include_superseded=True)
    assert len(every.edges) == 2 and every.applicability_filters["include_superseded"]
    # before any version: nothing of 117 is in force, the provision does not exist
    with pytest.raises(ToolError) as e:
        g.graph_neighbors(p5, as_of="2020-01-01")
    assert str(e.value) == tg.UNKNOWN_NODE
    with pytest.raises(ToolError, match="as_of"):
        g.graph_neighbors(p5, as_of="yesterday")


def test_pagination_is_total_and_stable(gov_store, monkeypatch):
    t = tools_as(gov_store)
    (target,) = provisions(gov_store, "33 CFR 117.31(b)")
    whole = t.graph_neighbors(target, direction="in", include_superseded=True)
    assert len(whole.edges) > 5 and whole.next_cursor is None
    monkeypatch.setattr(tg, "NEIGHBOR_PAGE", 3)
    pages, cursor = [], None
    while True:
        page = t.graph_neighbors(target, direction="in", include_superseded=True,
                                 cursor=cursor, handle=whole.handle)
        assert len(page.edges) <= 3 and page.cursor == cursor
        pages.append(page)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert [e for p in pages for e in p.edges] == whole.edges
    again = t.graph_neighbors(target, direction="in", include_superseded=True,
                              cursor=pages[1].cursor)
    assert again.edges == pages[1].edges
    monkeypatch.setattr(tg, "PATH_PAGE", 1)
    cfr_117 = node_by_label(gov_store, "33 CFR 117", "cfr_part")
    preds = ["amends_part", "^amends_part", "in_docket", "^in_docket"]
    first = t.graph_paths(FR1, preds, end=cfr_117)
    second = t.graph_paths(FR1, preds, end=cfr_117, cursor=first.next_cursor)
    assert len(first.paths) == len(second.paths) == 1 and second.next_cursor is None
    assert [p["nodes"] for p in first.paths + second.paths] == [
        [FR1, cfr_117], [FR1, node_by_label(gov_store, "USCG-2025-0101"), FR2, cfr_117]]
    assert {n.node_id for n in second.nodes} == set(second.paths[0]["nodes"])
    with pytest.raises(ToolError, match="cursor"):
        t.graph_paths(FR1, preds, end=cfr_117, cursor="-1")


def walk(call, limits) -> list:
    """Every page of `call(cursor=, limit=)`, the k-th page taken with `limits[k % len]`."""
    pages, cursor = [], None
    while True:
        page = call(cursor=cursor, limit=limits[len(pages) % len(limits)])
        pages.append(page)
        cursor = page.next_cursor
        if cursor is None:
            return pages


def test_limit_sets_the_page_size_and_cursors_hold_across_limits(gov_store):
    """`limit` (1 to the page constant, default the page constant) is the page size of
    graph_neighbors and graph_paths and the most nodes graph_find returns. A cursor is an
    offset in the one total order, so a walk that changes the limit between pages gives the
    whole list once; each result says its limit and the total it pages."""
    t = tools_as(gov_store)
    (target,) = provisions(gov_store, "33 CFR 117.31(b)")
    whole = t.graph_neighbors(target, direction="in", include_superseded=True)
    assert whole.limit == tg.NEIGHBOR_PAGE and whole.total == len(whole.edges) > 5
    one = t.graph_neighbors(target, direction="in", include_superseded=True, limit=2)
    assert (len(one.edges), one.limit, one.total, one.next_cursor) == (2, 2, whole.total, "2")
    for limits in ([1], [2, 3], [3, 1, 2]):
        pages = walk(lambda **kw: t.graph_neighbors(target, direction="in",
                                                    include_superseded=True, **kw), limits)
        assert [e for p in pages for e in p.edges] == whole.edges
        assert all([n.node_id for n in p.nodes] == sorted({e.src for e in p.edges})
                   for p in pages)
        assert {p.total for p in pages} == {whole.total}
    cfr_117 = node_by_label(gov_store, "33 CFR 117", "cfr_part")
    preds = ["amends_part", "^amends_part", "in_docket", "^in_docket"]
    paths = t.graph_paths(FR1, preds, end=cfr_117)
    assert paths.limit == tg.PATH_PAGE and paths.total == len(paths.paths) == 2
    pages = walk(lambda **kw: t.graph_paths(FR1, preds, end=cfr_117, **kw), [1])
    assert [p for x in pages for p in x.paths] == paths.paths and len(pages) == 2
    found = t.graph_find("Drawbridge Operation Regulation; Smith River, NC")
    assert len(found.nodes) > 1 and not found.truncated and found.limit == tg.FIND_LIMIT
    first = t.graph_find("Drawbridge Operation Regulation; Smith River, NC", limit=1)
    assert first.nodes == found.nodes[:1] and first.truncated and first.limit == 1
    for call, top in ((lambda x: t.graph_find("Coast Guard", limit=x), tg.FIND_LIMIT),
                      (lambda x: t.graph_neighbors(FR1, limit=x), tg.NEIGHBOR_PAGE),
                      (lambda x: t.graph_paths(FR1, ["in_docket"], limit=x), tg.PATH_PAGE)):
        for bad in (0, top + 1, True, "3", 2.0):
            with pytest.raises(ToolError, match=f"limit must be from 1 to {top}"):
                call(bad)


def test_limit_paged_walks_equal_the_view_graph(gov_store, tmp_path):        # P8, Review Focus 1
    """A walk paged with small limits over a view with hidden neighbours gives, page for page,
    exactly what the same walk gives on the graph built from the caller's documents alone:
    the rows, the totals and the cursors (a hidden neighbour counts nowhere)."""
    river = node_by_label(gov_store, "Smith River", "waterway")
    cfr_117 = node_by_label(gov_store, "33 CFR 117", "cfr_part")
    preds = ["amends_part", "^amends_part", "in_docket", "^in_docket"]
    calls = [lambda t, **kw: t.graph_neighbors(river, direction="in", **kw),
             lambda t, **kw: t.graph_neighbors(cfr_117, ["amends_part"], direction="in",
                                               include_superseded=True, **kw),
             lambda t, **kw: t.graph_neighbors(node_by_label(gov_store, "Coast Guard"),
                                               direction="both", **kw),
             lambda t, **kw: t.graph_paths(kw.pop("start"), preds, end=cfr_117, max_hops=3,
                                           **kw),
             lambda t, **kw: t.graph_paths(kw.pop("start"), ["issued_by", "^issued_by"], **kw)]
    hidden_somewhere = False
    for caller, doc, start in ((WITHOUT_FR1, DOC_FR1, FR2), (WITHOUT_FR2, DOC_FR2, FR1)):
        ref = tools_on_view_graph(gov_store, caller, tmp_path / caller.split(":")[1])
        mine = tools_as(gov_store, caller)
        for k, plain in enumerate(calls):
            def call(t, plain=plain, k=k, start=start, **kw):   # walks start at a visible node
                return plain(t, **kw, **({"start": start} if k >= 3 else {}))

            for limits in ([1], [2, 1]):
                a = walk(lambda call=call, mine=mine, **kw: call(mine, **kw), limits)
                b = walk(lambda call=call, ref=ref, **kw: call(ref, **kw), limits)
                strip = [{k: v for k, v in p.to_dict().items() if k not in ("graph", "handle")}
                         for p in a]
                assert strip == [{k: v for k, v in p.to_dict().items()
                                  if k not in ("graph", "handle")} for p in b]
                assert doc not in evidence_docs_all(a)
            full = call(tools_as(gov_store))
            hidden_somewhere |= full.total > a[0].total
    assert hidden_somewhere                    # the views do hide neighbours of these calls


def evidence_docs_all(pages) -> set[str]:
    out = set()
    for p in pages:
        out |= evidence_docs(p)
    return out


# -- related ------------------------------------------------------------------------------------

def test_related_ranks_sections_and_units_by_ppr(gov_store):
    t = tools_as(gov_store)
    (p821,) = provisions(gov_store, "33 CFR 117.821(a)")
    res = t.related(p821, k=5)
    assert res.seeds == [{"node_id": p821, "weight": 1.0}]
    assert 0 < len(res.nodes) <= 5 and len(res.scores) == len(res.nodes)
    assert res.scores == sorted(res.scores, reverse=True)
    assert {n.kind for n in res.nodes} <= set(tg.RELATED_KINDS)
    assert res == t.related(p821, k=5)                      # deterministic
    assert t.related(p821, k=5, handle=res.handle) == res
    for bad in (0, tg.RELATED_MAX + 1):
        with pytest.raises(ToolError, match="k"):
            t.related(p821, k=bad)
    with pytest.raises(ToolError, match="node or a text"):
        t.related(p821, text="x")
    by_text = t.related(text="Smith River", k=10)
    seeds = {s["node_id"] for s in by_text.seeds}
    assert node_by_label(gov_store, "Smith River", "waterway") in seeds
    assert any(s.startswith("section:") for s in seeds)      # from the search's top chunks
    assert by_text.nodes and {n.kind for n in by_text.nodes} <= set(tg.RELATED_KINDS)
    # hidden documents move nothing: equal to the same call on the view's graph
    a = tools_as(gov_store, WITHOUT_FR1).related(text="Smith River", k=10)
    assert DOC_FR1 not in evidence_docs(a)
    assert FR1 not in {s["node_id"] for s in a.seeds}


def test_lexical_seeds_scan_the_text_longest_match_first(gov_store):           # §7, P11
    g = load_graph(gov_store.path, read_graph_head(gov_store.path))
    full = visible(g, None, as_of=None, include_superseded=False, known_at=None)
    waterway = node_by_label(gov_store, "Smith River", "waterway")
    drawtender = sorted(i for i, n in g.nodes.items() if n.kind == "concept"
                        and n.labels[0] == "Drawtender")
    drawbridge = sorted(i for i, n in g.nodes.items() if n.kind == "concept"
                        and n.labels[0] == "Drawbridge")
    title = "Drawbridge Operation Regulation; Smith River, NC"
    found, _ = tg.lexical_seeds(g, full, f"Under the {title}, who tells the drawtender?")
    # the longest label wins its words: the FR title, not the waterway or the concept inside it
    assert set(found) == {FR1, node_by_label(gov_store, title, "document"), *drawtender}
    assert waterway not in found and not set(drawbridge) & set(found)
    found, _ = tg.lexical_seeds(g, full, "is the smith river drawbridge open?")
    assert set(found) == {waterway, *drawbridge}
    # stop words alone seed nothing; no text, no seeds
    assert tg.lexical_seeds(g, full, "the of and")[0] == [] == tg.lexical_seeds(g, full, "")[0]
    # a hidden label holds no words: the shorter visible labels inside it match instead
    docs = view_docs(gov_store.path, WITHOUT_FR1)
    hidden = visible(g, docs, as_of=None, include_superseded=False, known_at=None)
    found, candidates = tg.lexical_seeds(g, hidden, f"Under the {title}, who tells the "
                                                    "drawtender?")
    assert set(found) == {waterway, *drawbridge, *drawtender} and FR1 in candidates
    # seeds: w_lex per lexicon match plus w_dense times the normalised score of each hit's
    # section (a hit's score over the best)
    sec = next(n for n in full.nodes.values() if n.kind == "section"
               and n.labels[0] == "§ 117.821 Smith River.")
    a = sec.attrs
    hits = [(a["doc_id"], a["start"], a["start"] + 5, 2.0),
            (a["doc_id"], a["start"] + 5, a["start"] + 9, 1.0)]
    seeds, _ = tg.text_seeds(g, full, "smith river", hits, w_lex=0.5, w_dense=2.0)
    assert seeds == {waterway: 0.5, sec.node_id: 2.0 * (1.0 + 0.5)}


def test_related_text_seeds_from_the_deduped_search(gov_store):                  # §7, P11
    """`related(text=)` seeds from the lexicon scan and the section nodes of the top `k_seed`
    hits of `search` (its dedup on), as `p5-ppr` seeds from `p2-default`'s ranking."""
    t = tools_as(gov_store)
    cfg = load_ppr_config()
    text = "Smith River drawbridge notice"
    res = t.related(text=text, k=10)
    sc_hits = t.search(text, top=cfg.k_seed).hits
    assert t.search(text, top=cfg.k_seed).dedup is not None
    g = load_graph(gov_store.path, read_graph_head(gov_store.path))
    # the default filters leave out the superseded 33 CFR 117 version: the call's view is of
    # the documents they admit
    admitted, excluded = load_overlay(
        gov_store.path, gov_store.snapshot_id, curation=None).allowed_docs(
        gov_store.doc_ids(), Filters())
    assert excluded == 1 and DOC_117_OLD not in admitted
    in_force = visible(g, admitted, as_of=None, include_superseded=False, known_at=None)
    want, _ = tg.text_seeds(g, in_force, text, [(h.doc_id, h.char_start, h.char_end, h.score)
                                            for h in sc_hits],
                            w_lex=cfg.w_lex, w_dense=cfg.w_dense)
    assert res.seeds == [{"node_id": i, "weight": w} for i, w in sorted(want.items())]
    line = log_lines(gov_store.path)[-3]
    assert line["tool"] == "related" and line["dedup"] == t.search(text).dedup


def test_related_equals_the_view_graph(gov_store, tmp_path):
    (p821,) = provisions(gov_store, "33 CFR 117.821(a)")
    for caller in (WITHOUT_FR1, WITHOUT_FR2):
        a = tools_as(gov_store, caller).related(p821, k=20)
        b = tools_on_view_graph(gov_store, caller, tmp_path / caller.split(":")[1]).related(
            p821, k=20)
        assert (a.nodes, a.scores, a.seeds) == (b.nodes, b.scores, b.seeds)


# -- handles, logs, the existing tools -----------------------------------------------------------

def test_results_and_logs_name_the_graph(gov_store):
    t = tools_as(gov_store)
    head = read_graph_head(gov_store.path)
    res = t.graph_neighbors(FR1)
    assert res.graph == head and res.handle["graph"] == head
    assert res.snapshot == res.handle["snapshot"]
    line = log_lines(gov_store.path)[-1]
    assert line["tool"] == "graph_neighbors" and line["graph"] == head
    assert line["handle"] == res.handle and line["acl_decision"] == "allowed"
    assert line["results"] == [e.edge_id for e in res.edges]
    assert {"filters", "applicability", "caller", "view", "not_visible"} <= set(line)
    # a replay with the handle is identical
    assert t.graph_neighbors(FR1, handle=res.handle) == res
    # every existing tool's handle names the graph too
    assert t.search("drawbridge").handle["graph"] == head


def test_pre_phase5_handle_refused_by_graph_tools_only(gov_store):          # Review Focus 3
    t = tools_as(gov_store)
    current = t.search("drawbridge").handle
    old = {k: v for k, v in current.items() if k != "graph"}
    (p821,) = provisions(gov_store, "33 CFR 117.821(a)")
    for call in (lambda: t.graph_find("Coast Guard", handle=old),
                 lambda: t.graph_neighbors(FR1, handle=old),
                 lambda: t.graph_paths(FR1, ["issued_by"], handle=old),
                 lambda: t.related(p821, handle=old)):
        with pytest.raises(ToolError) as e:
            call()
        assert str(e.value) == tg.NO_HANDLE_GRAPH
    # the existing tools take it unchanged, and say it names no graph
    assert t.search("drawbridge", handle=old).handle == {**old, "graph": None}
    assert t.search("drawbridge", handle=old).hits == t.search("drawbridge").hits
    assert t.rule_lookup(rule_id="117.5", handle=old).cards
    assert t.define("drawtender", handle=old).senses
    assert t.describe_tables(handle=old).tables
    assert t.read(DOC_FR1, 0, 10, handle=old).text


def test_handles_refuse_a_graph_of_other_parts(gov_store, tmp_path):
    path = _copy(gov_store, tmp_path / "s", graph=True)
    t = tools.Tools(path, acl=True, caller=AUDITOR, clock=lambda: NOW)
    good = t.graph_neighbors(FR1).handle
    with pytest.raises(ToolError, match="^handle no longer available: graph$"):
        t.graph_neighbors(FR1, handle={**good, "graph": "0" * 64})
    built = build_graph(graph_inputs(path))
    other_snapshot, _ = write_graph(path, dataclasses.replace(built, snapshot="f" * 64), None)
    with pytest.raises(ToolError, match="^bad handle: graph"):
        t.graph_neighbors(FR1, handle={**good, "graph": other_snapshot})
    other_units, _ = write_graph(path, dataclasses.replace(built, units_id="e" * 64), None)
    with pytest.raises(ToolError, match="^bad handle: graph"):
        t.graph_neighbors(FR1, handle={**good, "graph": other_units})
    # graph/HEAD built on other units is not the store's graph: no graph is served or named
    _set_graph_head(path, other_units)
    with pytest.raises(ToolError) as e:
        t.graph_neighbors(FR1)
    assert str(e.value) == tg.NO_GRAPH.format(good["snapshot"][:12])
    assert t.search("drawbridge").handle["graph"] is None
    assert handles.current(path, good["snapshot"]).graph is None
    # the old handle still replays its graph
    assert t.graph_neighbors(FR1, handle=good).edges


def test_no_graph(gov_store, tmp_path):
    path = _copy(gov_store, tmp_path / "s")
    t = tools.Tools(path, acl=True, caller=AUDITOR, clock=lambda: NOW)
    snapshot = t.search("drawbridge").handle["snapshot"]
    for name in GRAPH_TOOLS:
        args = {"graph_find": ("x",), "graph_neighbors": (FR1,),
                "graph_paths": (FR1, ["issued_by"]), "related": (FR1,)}[name]
        with pytest.raises(ToolError) as e:
            getattr(t, name)(*args)
        assert str(e.value) == tg.NO_GRAPH.format(snapshot[:12])
    assert t.search("drawbridge").handle["graph"] is None


def test_shards_hold_contributions_the_view_merges(gov_store):
    """`load_graph` exposes the per-document contributions the view merges (P8)."""
    graph_id = read_graph_head(gov_store.path)
    g = load_graph(gov_store.path, graph_id)
    _, shards, _ = load_graph_shards(gov_store.path, graph_id)
    want = {}
    for d, (ns, _) in shards.items():
        for n in ns:
            want.setdefault(n.node_id, []).append((d, n))
    assert {k: sorted(v, key=lambda x: x[0]) for k, v in want.items()} == {
        k: list(v) for k, v in g.contributions.items()}


# -- the debugging CLI ---------------------------------------------------------------------------

def test_cli_find_neighbors_paths(gov_store, capsys):
    base = ["--store", str(gov_store.path), "--json"]
    t = tools.Tools(gov_store.path)
    assert cli.main(["graph", "find", "Coast Guard", *base]) == 0
    got = json.loads(capsys.readouterr().out)
    want = t.graph_find("Coast Guard").to_dict()
    assert got == json.loads(json.dumps(want))
    assert cli.main(["graph", "neighbors", FR1, "--predicate", "issued_by", *base]) == 0
    got = json.loads(capsys.readouterr().out)
    assert [e["dst"] for e in got["edges"]] == [e.dst for e in t.graph_neighbors(
        FR1, ["issued_by"]).edges]
    assert cli.main(["graph", "paths", FR1, "--predicate", "in_docket", "--predicate",
                     "^in_docket", *base]) == 0
    got = json.loads(capsys.readouterr().out)
    assert [p["nodes"][-1] for p in got["paths"]] == [FR2]
    assert cli.main(["graph", "neighbors", FR1, "--store", str(gov_store.path)]) == 0
    out = capsys.readouterr().out
    assert "issued_by" in out and FR1 in out
    assert cli.main(["graph", "neighbors", "nope:x", "--store", str(gov_store.path)]) == 2
    assert tg.UNKNOWN_NODE in capsys.readouterr().err


def test_default_view_matches_dates(gov_store):
    """`date` values: the edges' valid times are ISO strings in results."""
    res = tools_as(gov_store).graph_neighbors(FR1)
    assert all(date.fromisoformat(e.valid_from) for e in res.edges)


def test_refusals_after_the_graph_resolves_name_it(gov_store, tmp_path):            # S2
    """The graph is resolved before any argument is checked: an argument refusal's log line
    names the graph; a refusal before it resolves (no graph) logs `graph: null`."""
    t = tools_as(gov_store)
    head = read_graph_head(gov_store.path)
    for call in (lambda: t.graph_neighbors(FR1, ["nope"]),
                 lambda: t.graph_neighbors(FR1, cursor="x"),
                 lambda: t.graph_neighbors(FR1, direction="up"),
                 lambda: t.graph_paths(FR1, ["cites"], max_hops=9),
                 lambda: t.graph_paths(FR1, ["cites"] * 4),
                 lambda: t.related(FR1, k=99),
                 lambda: t.related(FR1, text="x"),
                 lambda: t.graph_find("x", kinds=["nope"]),
                 lambda: t.graph_find(3),
                 lambda: t.graph_neighbors(FR1, known_at=0),
                 lambda: t.graph_neighbors(FR1, as_of="yesterday")):
        with pytest.raises(ToolError):
            call()
        line = log_lines(gov_store.path)[-1]
        assert line["error"] and line["graph"] == head, line["error"]
    path = _copy(gov_store, tmp_path / "s")
    bare = tools.Tools(path, acl=True, caller=AUDITOR, clock=lambda: NOW)
    with pytest.raises(ToolError) as e:
        bare.graph_neighbors(FR1, ["nope"])         # no graph: refused before the arguments
    assert str(e.value).startswith("no promoted graph")
    assert log_lines(path)[-1]["graph"] is None
