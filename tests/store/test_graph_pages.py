"""Extractive evidence-first pages (Phase 5 spec §9.3, §14.1 `p5-pages`, §16.2 L5; rulings P8, P12
and P23; Task 8): which concepts get a page (by degree in the caller's visible graph, chosen per
view), what a page holds (claims that are verbatim spans, each with its source; labels and
matches from the caller's view only), page candidates in the graph build (`pages.jsonl`, listed
in the manifest, recomputed globally by every full or incremental build), a caller's pages (only
claims from visible evidence, no page without a visible concept and a visible claim),
`/concepts/` in the navigation tree and its N1 lint, and the `p5-pages` retrieval system with
L5's item selection.

The stores are `graph_fixtures.make_gov_graph_store` (per-document access: acme-0 lacks FR
2025-20002, acme-1 FR 2025-20001, globex-0 sees the IRM chapter only) and its copies. Every index
is lexical-only: no model is loaded. Everything under `tmp_path`."""

from __future__ import annotations

import json
import re
import shutil
from datetime import date, timedelta

import pytest

from adr_eval import phase4, phase5
from adr_eval.phase4 import budget_cut, n_tokens
from adr_store import tools
from adr_store import tools_graph as tg
from adr_store.graph import pages as pg
from adr_store.graph import tree
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.model import Edge, EvidenceRef, Node, edge_id, node_id
from adr_store.graph.overlay import (
    Graph,
    load_graph,
    load_graph_manifest,
    read_graph_head,
    write_graph,
)
from adr_store.graph.view import view_of, visible
from adr_store.store import Store
from tests.store.graph_fixtures import (
    DOC_117_NEW,
    DOC_117_OLD,
    DOC_FR1,
    make_gov_graph_store,
)
from tests.store.tables_fixtures import T0
from tests.test_phase5 import graph_store, p5  # noqa: F401  (fixtures)

pytestmark = pytest.mark.usefixtures("layers_on")     # layer code, shipped off or not (P21)

NOW = T0 + timedelta(minutes=1)
AUDITOR = "user:auditor"


@pytest.fixture(scope="module")
def gov_store(tmp_path_factory):
    return make_gov_graph_store(tmp_path_factory.mktemp("pages") / "gov")


def tools_as(store, caller: str = AUDITOR) -> tools.Tools:
    return tools.Tools(store.path, acl=True, caller=caller, clock=lambda: NOW)


def head_graph(store) -> Graph:
    return load_graph(store.path, read_graph_head(store.path), history=True)


# -- a synthetic graph ----------------------------------------------------------------------------

def _concept(i: int, doc: str = "d") -> Node:
    return Node(node_id=f"concept:c{i:03d}", kind="concept", labels=(f"term {i:03d}",),
                evidence=(EvidenceRef(doc_id=doc, start=i, end=i + 1),))


def _provision(i: int, doc: str = "d") -> Node:
    return Node(node_id=f"provision:p{i:03d}", kind="provision", labels=(f"1 CFR 1.{i}",),
                evidence=(EvidenceRef(doc_id=doc, start=i, end=i + 1),))


def _edge(predicate: str, src: str, dst: str, doc: str = "d", at: int = 0, *,
          valid_to: date | None = None) -> Edge:
    ev = (EvidenceRef(doc_id=doc, start=at, end=at + 1),)
    return Edge(edge_id=edge_id(predicate, src, dst, ev), predicate=predicate, src=src, dst=dst,
                evidence=ev, valid_from=None, valid_to=valid_to, valid_reason="envelope",
                recorded_from=1)


def synthetic(corpus: str) -> Graph:
    """60 concepts: c000..c049 with degree 20 (`cites`-free `uses_term` from 20 provisions each
    would be too many rows, so `supersedes` edges among them), c050 with exactly `MIN_USES`
    `uses_term` edges (degree 10), c051 with one fewer, c052..c059 with degree 1."""
    nodes = {n.node_id: n for n in (*(_concept(i) for i in range(60)),
                                    *(_provision(i) for i in range(20)))}
    edges = []
    at = 0
    for i in range(50):                 # each of c000..c049: 20 edges to the next 20 (mod 50)
        for k in range(1, 11):
            at += 1
            edges.append(_edge("supersedes", f"concept:c{i:03d}",
                               f"concept:c{(i + k) % 50:03d}", at=at))
    for c, n_uses in ((50, pg.MIN_USES), (51, pg.MIN_USES - 1)):
        for p in range(n_uses):
            at += 1
            edges.append(_edge("uses_term", f"provision:p{p:03d}", f"concept:c{c:03d}", at=at))
    for c in range(52, 60):
        at += 1
        edges.append(_edge("has_unit", f"provision:p{c - 52:03d}", f"concept:c{c:03d}", at=at))
    return Graph(graph_id="0" * 64, manifest=None, nodes=nodes, edges=tuple(edges), lexicon={})


def test_page_worthy_selection():
    """P12 by degree, ties by id: the top `TOP_GOV` gov and `TOP_RESEARCH` research concepts,
    plus every concept with at least `MIN_USES` `uses_term` edges (any corpus); on a whole graph
    (`page_worthy`) and on a view (`view_page_worthy`) alike."""
    assert (pg.TOP_GOV, pg.TOP_RESEARCH, pg.MIN_USES, pg.MAX_CLAIMS) == (50, 30, 10, 40)
    g = synthetic("gov")
    deg = pg.degrees(g.edges)
    assert {deg[f"concept:c{i:03d}"] for i in range(50)} == {20}
    gov = pg.page_worthy(g, "gov")
    # c000..c049 (degree 20) fill the top 50; c050 has MIN_USES uses_term edges; c051 one fewer
    assert gov == [f"concept:c{i:03d}" for i in range(51)]
    research = pg.page_worthy(g, "research")
    assert research == [f"concept:c{i:03d}" for i in range(30)] + ["concept:c050"]  # ties by id
    assert pg.page_worthy(g, "bench") == ["concept:c050"]
    # an invalidated edge (recorded_to set) is not in the graph's degree
    gone = g.edges[0].model_copy(update={"recorded_to": 2})
    g2 = Graph(g.graph_id, None, g.nodes, (gone, *g.edges[1:]), {})
    assert pg.degrees(g2.edges)[g.edges[0].src] == 19
    # the same rule on the view of every node and edge
    v = view_of("g", g.nodes.values(), g.edges)
    for corpus in ("gov", "research", "bench"):
        assert pg.view_page_worthy(v, corpus) == pg.page_worthy(g, corpus)


def _doc_node(d: str) -> Node:
    return Node(node_id=node_id("document", d), kind="document", labels=(f"Doc {d}",),
                evidence=(), attrs={"doc_id": d})


def test_selection_is_by_degree_in_the_callers_view(monkeypatch):
    """Selection runs on the caller's view (§9.3 "visible-graph degree"): a concept whose
    `uses_term` edges come mostly from a hidden document is page-worthy in the full view and
    not in the restricted view, where it has no page and no `/concepts/` entry, although its
    definition is visible there; the top-N ranks by visible degree too."""
    text = "x" * 2000
    c, other = _concept(1, doc="d"), _concept(2, doc="d")
    provs = [_provision(i, doc="h" if i < 7 else "d") for i in range(10)]
    edges = [_edge("uses_term", p.node_id, c.node_id, doc=p.evidence[0].doc_id, at=100 + i)
             for i, p in enumerate(provs)]                      # 7 in the hidden h, 3 in d
    edges += [_edge("has_unit", node_id("document", "d"), n.node_id, doc="d", at=10 + k)
              for k, n in enumerate((c, other))]
    nodes = {n.node_id: n for n in (c, other, *provs, _doc_node("d"), _doc_node("h"))}
    cands = pg.pages_of(nodes, edges, "bench", lambda d: text)
    assert {p.concept_id for p in cands} == {c.node_id, other.node_id}   # every concept
    contributions = {n.node_id: tuple((d, n) for d in sorted(
        {r.doc_id for r in n.evidence} | ({n.attrs["doc_id"]} if n.kind == "document"
                                           else set()))) for n in nodes.values()}
    manifest = type("M", (), {"corpus": "bench"})()
    g = Graph("1" * 64, manifest, nodes, tuple(edges), {}, contributions, tuple(cands))
    full = visible(g, None, as_of=None, include_superseded=True, known_at=None)
    mine = visible(g, frozenset({"d"}), as_of=None, include_superseded=True, known_at=None)
    assert pg.view_page_worthy(full, "bench") == [c.node_id]           # 10 uses_term edges
    assert pg.view_page_worthy(mine, "bench") == []                    # 3 visible
    assert [p.concept_id for p in full.pages] == [c.node_id]
    assert mine.pages == () and pg.page_for_view(cands[0], mine) is not None
    monkeypatch.setattr(tg, "LAYERS_PATH", tg.LAYERS_PATH)
    tree._TREES.clear()
    assert [x.node_id for x in tree.tree_of(full, []).leaves.values()] == [c.node_id]
    assert "/concepts/" not in tree.tree_of(mine, []).dirs
    assert not any(k.startswith("/concepts/") for k in tree.tree_of(mine, []).files())
    tree._TREES.clear()
    # top-N by visible degree: with TOP_GOV 1, the concept the view sees most edges of wins
    monkeypatch.setattr(pg, "TOP", {"gov": 1})
    assert pg.view_page_worthy(full, "gov") == [c.node_id]
    hidden_more = view_of("g", [c, other, *provs, _doc_node("d")],
                          [e for e in edges if e.evidence[0].doc_id == "d"
                           and e.dst == other.node_id])
    assert pg.view_page_worthy(hidden_more, "gov") == [other.node_id]


# -- pages of the gov fixture ---------------------------------------------------------------------

_TEMPLATE = (r"# .+", r"", r"page: page:concept:.+", r"concept: concept:.+",
             r"claims: \d+", r"## (definition|used_by|named_in|neighbor)",
             r'- source: \{"doc_id": "[0-9a-f]{64}", "end": \d+, "start": \d+\}( · .+)?')


def test_every_claim_reslices_and_no_free_text(gov_store):
    """Every claim's text is the stored text at its span; a page holds the concept's definition
    and the cards that use it (by citation); the stored pages are `build_pages` of the graph;
    a rendered page is a fixed template and the claims' verbatim text, nothing else."""
    g = head_graph(gov_store)
    store = Store.open(gov_store.path, g.manifest.snapshot)
    assert g.pages and [p.page_id for p in g.pages] == sorted(p.page_id for p in g.pages)
    assert list(g.pages) == pg.build_pages(g, store)
    # a candidate for every concept with a claim (selection is per view)
    assert [p.concept_id for p in g.pages] == sorted(
        n.node_id for n in g.nodes.values() if n.kind == "concept")
    for page in g.pages:
        assert page.page_id == node_id("page", page.concept_id)
        assert g.nodes[page.concept_id].kind == "concept"
        assert page.title == g.nodes[page.concept_id].labels[0]
        assert page.claims and page.claims[0].kind == "definition"
        kinds = [c.kind for c in page.claims]
        assert kinds == sorted(kinds, key=pg.CLAIM_KINDS.index)
        for c in page.claims:
            r = c.evidence
            assert store.text(r.doc_id)[r.start:r.end] == c.text and c.text
            assert c.via is not None
        text = pg.render_page(page)
        quoted = {line for c in page.claims for line in c.text.split("\n")}
        for line in text.split("\n"):
            if line.startswith("  > "):
                assert line[4:] in quoted, line
            else:
                assert any(re.fullmatch(t, line) for t in _TEMPLATE), line
    # the newest Drawbridge: its definition, the cards using it by citation, and the Federal
    # Register title that names it (a heading that re-slices)
    bridge = next(p for p in g.pages if p.title == "Drawbridge"
                  and p.claims[0].evidence.doc_id == DOC_117_NEW)
    # the build stores no label: a definition's or use's other end by id, cited in a view
    assert all(c.cite == "" and c.other for c in bridge.claims
               if c.kind in ("definition", "used_by"))
    assert all(c.keys for c in bridge.claims if c.kind == "named_in")
    shown = pg.page_for_view(bridge, visible(g, None, as_of=None, include_superseded=True,
                                             known_at=None))
    by_kind = {k: [c for c in shown.claims if c.kind == k] for k in pg.CLAIM_KINDS}
    assert by_kind["definition"][0].text.startswith("Drawbridge means")
    assert by_kind["definition"][0].cite == "§ 117.4 Definitions."
    cites = [c.cite for c in by_kind["used_by"]]
    assert "33 CFR 117.5(p1)" in cites and cites == sorted(cites)
    assert any(c.evidence.doc_id == DOC_FR1 and "Drawbridge" in c.text
               for c in by_kind["named_in"])


def test_pages_are_in_the_build_and_its_id(gov_store, tmp_path):
    """`pages.jsonl` is listed in the manifest (its hash in the graph id) and loads back; a
    damaged pages file refuses the build; a build of no pages layer (BuiltGraph.pages None)
    writes no file and loads with none."""
    gid = read_graph_head(gov_store.path)
    m = load_graph_manifest(gov_store.path, gid)
    assert m.pages is not None and m.pages.path == "pages.jsonl"
    assert m.counts["pages"] == m.pages.rows == len(load_graph(gov_store.path, gid).pages)
    copy = tmp_path / "gov"
    shutil.copytree(gov_store.path, copy)
    f = copy / "graph" / "builds" / gid / "pages.jsonl"
    f.write_bytes(f.read_bytes().replace(b"Drawbridge", b"Drawbridgf", 1))
    with pytest.raises(Exception, match="pages.jsonl"):
        load_graph(copy, gid)
    built = build_graph(graph_inputs(gov_store.path))
    assert [p.page_id for p in built.pages] == [p.page_id for p in
                                                load_graph(gov_store.path, gid).pages]
    import dataclasses
    other, om = write_graph(copy, dataclasses.replace(built, pages=None), None)
    assert om.pages is None and "pages" not in json.loads(
        (copy / "graph" / "builds" / other / "manifest.json").read_text())
    assert load_graph(copy, other).pages == ()


def test_page_for_view_drops_hidden_claims_and_empty_pages(gov_store):
    """A caller's page: only claims whose evidence document and source (edge or section) are
    visible; none when the concept is hidden or no claim is visible; the title the concept's
    visible label; at most `MAX_CLAIMS` claims, no span twice."""
    g = head_graph(gov_store)
    docs = frozenset(n.attrs["doc_id"] for n in g.nodes.values() if n.kind == "document")
    bridge = next(p for p in g.pages if p.title == "Drawbridge"
                  and p.claims[0].evidence.doc_id == DOC_117_NEW)
    full = visible(g, docs, as_of=None, include_superseded=True, known_at=None)
    seen = pg.page_for_view(bridge, full)
    assert seen is not None and seen.title == "Drawbridge"
    spans = [(c.evidence.doc_id, c.evidence.start, c.evidence.end) for c in seen.claims]
    assert len(spans) == len(set(spans)) <= pg.MAX_CLAIMS
    # every source visible here: each stored span once, ordered with the view's citations
    assert set(spans) == {(c.evidence.doc_id, c.evidence.start, c.evidence.end)
                          for c in bridge.claims}
    assert list(seen.claims) == sorted(seen.claims, key=pg._sort_key)
    stored = {(c.kind, c.text, c.evidence, c.via) for c in bridge.claims}
    assert all((c.kind, c.text, c.evidence, c.via) in stored for c in seen.claims)
    assert len(bridge.claims) > len(seen.claims)     # the defines span is the definition's
    # FR 2025-20001 hidden: its claims (a title naming the concept) go, the page stays
    no_fr1 = visible(g, docs - {DOC_FR1}, as_of=None, include_superseded=True, known_at=None)
    cut = pg.page_for_view(bridge, no_fr1)
    assert cut is not None and cut.claims
    assert not any(c.evidence.doc_id == DOC_FR1 for c in cut.claims)
    assert any(c.evidence.doc_id == DOC_FR1 for c in seen.claims)
    # the concept's document hidden: the concept is not visible, so no page at all
    no_117 = visible(g, docs - {DOC_117_NEW}, as_of=None, include_superseded=True,
                     known_at=None)
    assert bridge.concept_id not in no_117.nodes
    assert pg.page_for_view(bridge, no_117) is None
    assert bridge.page_id not in {p.page_id for p in no_117.pages}
    # a view's pages are the graph's pages for that view, in the graph's order
    for v in (full, no_fr1, no_117):
        assert list(v.pages) == [x for p in g.pages if (x := pg.page_for_view(p, v))]
    # time: without superseded edges, the old version's definition and uses are gone (their
    # edges ended); the newer version's `supersedes` edge still quotes it, and titles naming
    # it stay (a node is not filtered by valid time) ...
    old = next(p for p in g.pages if p.title == "Drawbridge"
               and p.claims[0].evidence.doc_id == DOC_117_OLD)
    now = visible(g, docs, as_of=None, include_superseded=False, known_at=None)
    assert {c.kind for c in pg.page_for_view(old, full).claims} >= {"definition", "used_by"}
    assert {c.kind for c in pg.page_for_view(old, now).claims} == {"named_in", "neighbor"}
    assert {c.kind for c in pg.page_for_view(bridge, now).claims} >= {"definition", "used_by"}
    # ... and a caller's default view does not admit the superseded document at all
    t = tools_as(gov_store)
    shown = {p.page_id for p in t.tree_view().view.pages}
    assert bridge.page_id in shown and old.page_id not in shown
    assert old.page_id in {p.page_id for p in t.tree_view(include_superseded=True).view.pages}
    # a claim whose source edge is not in the view goes, though its document is visible
    c, p = _concept(1), _provision(1)
    used = _edge("uses_term", p.node_id, c.node_id, at=5)
    ended = _edge("uses_term", p.node_id, c.node_id, at=7, valid_to=date(2020, 1, 1))
    doc = Node(node_id=node_id("document", "d"), kind="document", labels=("D",), evidence=(),
               attrs={"doc_id": "d"})
    page = pg.Page(node_id("page", c.node_id), c.node_id, "term 001", (
        pg.Claim("used_by", "x", used.evidence[0], used.edge_id, other=p.node_id),
        pg.Claim("used_by", "y", ended.evidence[0], ended.edge_id, other=p.node_id)))
    v = view_of("g", [c, p, doc], [used])
    assert [x.text for x in pg.page_for_view(page, v).claims] == ["x"]
    assert pg.page_for_view(page, view_of("g", [c, p, doc], [])) is None
    # the title is the visible label, and MAX_CLAIMS caps the claims
    many = pg.Page(page.page_id, c.node_id, "a hidden label", tuple(
        pg.Claim("used_by", "x", EvidenceRef(doc_id="d", start=i, end=i + 1), used.edge_id,
                 other=p.node_id) for i in range(5, 5 + 2 * pg.MAX_CLAIMS)))
    capped = pg.page_for_view(many, view_of("g", [c, p, doc], [used]))
    assert capped.title == "term 001" and len(capped.claims) == pg.MAX_CLAIMS
    assert {x.cite for x in capped.claims} == {"1 CFR 1.1"}     # the view's label of the card


def _two_doc_graph(hidden_heading: str = "On the Secret matter"):
    """A synthetic gov graph of documents d (visible) and h (hidden): a provision p stated in
    both, whose byte-smallest label "A hidden cite" is h's only (its d label is "B visible
    cite"), used by concept c (in d, labels "Term" from d and "Secret" from h); a section of d
    titled `hidden_heading` (naming c only through the hidden label) and one titled
    "Term rules"; d's document holds c's unit (its definition)."""
    text = {"d": "Term means a thing.\nTerm rules\n" + hidden_heading + "\nB visible cite",
            "h": "Secret means it.\nA hidden cite"}
    td, th = text["d"], text["h"]

    def ref(d, part):
        i = text[d].index(part)
        return EvidenceRef(doc_id=d, start=i, end=i + len(part))

    def sec(key, title):
        r = ref("d", title)
        return Node(node_id=node_id("section", key), kind="section", labels=(title,),
                    evidence=(), attrs={"doc_id": "d", "start": r.start, "end": r.end})

    c_d = Node(node_id="concept:c", kind="concept", labels=("Term",),
               evidence=(ref("d", "Term means a thing."),))
    c_h = Node(node_id="concept:c", kind="concept", labels=("Secret",),
               evidence=(ref("h", "Secret means it."),))
    p_d = Node(node_id="provision:p", kind="provision", labels=("B visible cite",),
               evidence=(ref("d", "B visible cite"),))
    p_h = Node(node_id="provision:p", kind="provision", labels=("A hidden cite",),
               evidence=(ref("h", "A hidden cite"),))
    s1, s2 = sec("s1", "Term rules"), sec("s2", hidden_heading)
    rows = [("d", _doc_node("d")), ("h", _doc_node("h")), ("d", c_d), ("h", c_h), ("d", p_d),
            ("h", p_h), ("d", s1), ("d", s2)]
    from adr_store.graph.model import merge_contributions

    nodes = merge_contributions(rows)
    ev = (ref("d", "B visible cite"),)
    uses = Edge(edge_id=edge_id("uses_term", "provision:p", "concept:c", ev),
                predicate="uses_term", src="provision:p", dst="concept:c", evidence=ev,
                valid_from=None, valid_to=None, valid_reason="envelope", recorded_from=1)
    dv = (ref("d", "Term means a thing."),)
    unit = Edge(edge_id=edge_id("has_unit", "document:d", "concept:c", dv), predicate="has_unit",
                src="document:d", dst="concept:c", evidence=dv, valid_from=None, valid_to=None,
                valid_reason="envelope", recorded_from=1)
    cands = pg.pages_of(nodes, [uses, unit], "gov", lambda d: {"d": td, "h": th}[d])
    contributions: dict[str, list] = {}
    for d, n in sorted(rows, key=lambda r: r[0]):
        contributions.setdefault(n.node_id, []).append((d, n))
    manifest = type("M", (), {"corpus": "gov"})()
    return Graph("2" * 64, manifest, nodes, (uses, unit), {},
                 {k: tuple(v) for k, v in contributions.items()}, tuple(cands))


def test_page_content_comes_from_the_view_not_hidden_labels():
    """A node several documents state has the byte-smallest label first in the whole graph,
    possibly a hidden document's: a citation is the label the view shows; a title naming the
    concept only through a label a hidden document gives it is not a claim for that caller;
    the page equals the page built from the visible documents alone."""
    g = _two_doc_graph()
    assert g.nodes["provision:p"].labels[0] == "A hidden cite"        # hidden, byte-smallest
    assert set(g.nodes["concept:c"].labels) == {"Term", "Secret"}
    page = g.pages[0]
    assert all("hidden cite" not in x.cite for x in page.claims)       # nothing stored
    full = visible(g, None, as_of=None, include_superseded=True, known_at=None)
    mine = visible(g, frozenset({"d"}), as_of=None, include_superseded=True, known_at=None)
    cites = {x.cite for x in full.pages[0].claims if x.kind == "used_by"}
    assert cites == {"A hidden cite"}
    seen = mine.pages[0]
    assert {x.cite for x in seen.claims if x.kind == "used_by"} == {"B visible cite"}
    named = [x.text for x in seen.claims if x.kind == "named_in"]
    assert named == ["Term rules"]                                 # not "On the Secret matter"
    assert "On the Secret matter" in [x.text for x in full.pages[0].claims]
    rendered = pg.render_page(seen)
    assert "hidden" not in rendered.lower() and "Secret" not in rendered
    # the same as the page of the graph of d alone, built from d alone
    from adr_store.graph.model import merge_contributions

    alone = merge_contributions((d, n) for rows in g.contributions.values() for d, n in rows
                                if d == "d")
    own = pg.pages_of(alone, g.edges, "gov", lambda d: {"d": _two_doc_text()}[d])
    g_d = Graph("3" * 64, g.manifest, alone, g.edges, {},
                {k: tuple(r for r in v if r[0] == "d") for k, v in g.contributions.items()},
                tuple(own))
    ref = visible(g_d, None, as_of=None, include_superseded=True, known_at=None)
    assert ref.pages == mine.pages


def _two_doc_text() -> str:
    return "Term means a thing.\nTerm rules\nOn the Secret matter\nB visible cite"


def test_lint_reads_page_titles_and_citations_not_quoted_claims():
    """N1's hidden-title check reads a concept page's title, sources and citations but not its
    quoted claim text (re-sliced from visible evidence): a visible document quoting a hidden
    document's title passes; a citation showing it fails."""
    g = _two_doc_graph()
    view = visible(g, frozenset({"d"}), as_of=None, include_superseded=True, known_at=None)
    tree._TREES.clear()
    quoted = "Term means a thing"    # quoted verbatim by the page's definition claim only
    assert any(quoted in x.text for x in view.pages[0].claims)
    assert tree.lint(view, [], frozenset({quoted}))["hidden_titles"] == 0
    cited = "B visible cite"         # shown as a citation (the card's label)
    assert tree.lint(view, [], frozenset({cited}))["hidden_titles"] > 0
    assert not tree.lint(view, [], frozenset({cited}))["ok"]
    tree._TREES.clear()


# -- the tree -------------------------------------------------------------------------------------

def test_concepts_in_the_tree(gov_store, monkeypatch, tmp_path):
    """`/concepts/` lists the caller's pages by title then id, each a leaf whose text is
    `render_page` of the caller's page; a concept visible only through a hidden document has no
    page; lint passes with pages present; the `pages` layer off removes `/concepts/`."""
    pytest.importorskip("networkx")       # /communities/ is in the tree with the [graph] extra
    t = tools_as(gov_store)
    root = t.browse("/")
    assert [c["name"] for c in root.children][-2:] == ["concepts/", "communities/"]
    listing = t.browse("/concepts/")
    tv = t.tree_view()
    pages = list(tv.view.pages)
    assert listing.kind == "concepts" and listing.pages == 1
    assert [c["title"] for c in listing.children] == [p.title for p in sorted(
        pages, key=lambda p: (p.title, p.page_id))]
    assert [c["count"] for c in listing.children] == [len(p.claims) for p in sorted(
        pages, key=lambda p: (p.title, p.page_id))]
    first = t.browse("/concepts/" + listing.children[0]["name"])
    want = min(pages, key=lambda p: (p.title, p.page_id))
    assert first.kind == "leaf" and first.index_text == pg.render_page(want)
    assert first.node_id == want.concept_id
    report = tree.lint(tv.view, tv.facets, tv.hidden_titles)
    assert report["ok"], report
    # globex-0 sees the IRM chapter only: no eCFR concept, so no Drawbridge page or path
    g = tools_as(gov_store, "user:globex-0")
    mine = g.tree_view()
    assert not any(p.title == "Drawbridge" for p in mine.view.pages)
    names = [c["name"] for c in g.browse("/").children]
    if mine.view.pages:
        assert "concepts/" in names
        assert not any(c["title"] == "Drawbridge" for c in g.browse("/concepts/").children)
    else:
        assert "concepts/" not in names
    with pytest.raises(tools.ToolError, match=tree.UNKNOWN_PATH):
        g.browse("/concepts/" + listing.children[0]["name"])
    # slugs: repeated titles get -2, -3 …; a title that would name an index page does not
    assert tree._slug_list(["Index", "Index", "index 2", "Drawbridge", "drawbridge"],
                           page_name=True) == ["index-term", "index-term-2", "index-2-term",
                                               "drawbridge", "drawbridge-2"]
    assert tree.lint(mine.view, mine.facets, mine.hidden_titles)["ok"]
    # the layer off: no /concepts/
    layers = tmp_path / "layers.json"
    layers.write_text(json.dumps({**dict.fromkeys(tg.LAYER_NAMES, "on"), "pages": "off"}),
                      encoding="utf-8")
    monkeypatch.setattr(tg, "LAYERS_PATH", layers)
    tree._TREES.clear()
    off = tools_as(gov_store).browse("/")
    assert "concepts/" not in [c["name"] for c in off.children]
    tree._TREES.clear()


# -- p5-pages and L5 ------------------------------------------------------------------------------

def test_p5_pages_counts_pieces_by_quoted_spans(p5):  # noqa: F811
    """`p5-pages`: p4-unit-search's hits and the page index's hits, each pool scaled by its
    best score and merged by score then id; a page's pieces are its visible claims' spans (the
    verbatim text), trimmed to what no earlier piece gave, so recall counts the spans it
    quotes and no character's tokens count twice."""
    store, cfg, _ = p5
    system = phase5.build_system5("p5-pages", "gov", cfg)
    units = phase5.build_system5("p4-unit-search", "gov", cfg)
    item = phase5.P5Item("x", "What does drawbridge mean?", None, "test")
    ranked = system.ranked_items(item)
    page_ids = {p.page_id for p in system.view(item).pages}
    assert any(src in page_ids for src, _, _ in ranked)
    # the unit candidates are p4-unit-search's, in its order, pieces unchanged
    unit_rows = [pieces for src, _, pieces in ranked if src not in page_ids]
    assert unit_rows == units.ranked(item)
    # merged by the pool-scaled score, then id
    keys = [(-score, src) for src, score, _ in ranked]
    assert keys == sorted(keys) and max(s for _, s, _ in ranked) == 1.0
    given: dict[str, list[tuple[int, int]]] = {}
    for src, _, pieces in ranked:
        if src in page_ids:
            page = next(p for p in system.view(item).pages if p.page_id == src)
            claim_spans = [(c.evidence.doc_id, c.evidence.start, c.evidence.end)
                           for c in page.claims]
            for p in pieces:
                assert p.source == src and p.text == store.text(p.doc_id)[
                    p.char_start:p.char_end]
                assert any(d == p.doc_id and a <= p.char_start and p.char_end <= b
                           for d, a, b in claim_spans)
                assert not any(a < p.char_end and p.char_start < b
                               for a, b in given.get(p.doc_id, ()))
        for p in pieces:
            given.setdefault(p.doc_id, []).append((p.char_start, p.char_end))
    assert system.ranked(item) == [pieces for _, _, pieces in ranked if pieces]
    # recall by the spans a page quotes: the definition's span, touched by the page's piece
    bridge = next(p for p in system.view(item).pages if p.title == "Drawbridge")
    d = bridge.claims[0].evidence
    gold = phase5.Evidence(doc_id=d.doc_id, char_start=d.start, char_end=d.end,
                           quote=bridge.claims[0].text)
    probe = phase5.P5Item("x", item.question, None, "test", gold=(gold,), groups=((gold,),))
    m = phase5.score_item("gov-graph", probe, system.ranked(probe))
    assert m["recall"] == 1.0
    pieces = [p for it in system.ranked(probe) for p in it]
    assert m["tokens"] == sum(n_tokens(p.text) for p in budget_cut(pieces))
    # deterministic, and recorded
    assert system.ranked(item) == phase5.build_system5("p5-pages", "gov", cfg).ranked(item)
    rc = system.config()
    assert rc["graph"] == system.graph.graph_id and rc["page_index"]["lexical_only"]
    assert rc["unit_search"] == units.config()


def test_select_l5_items_is_deterministic(gov_store, monkeypatch):
    """P23: the items whose question names a page-worthy concept by a lexicon match (the
    longest-match scan of `tools_graph`), chosen by code before any result, in item order."""
    monkeypatch.setattr(phase4, "CLOCK", lambda: NOW)
    g = head_graph(gov_store)
    worthy = phase5.auditor_page_worthy(Store.open(gov_store.path), g, "gov")
    assert worthy == pg.view_page_worthy(tools_as(gov_store).tree_view().view, "gov")

    def item(i, q):
        return phase5.P5Item(f"i{i}", q, None, "test")

    items = [item(1, "What does drawbridge mean in 33 CFR 117?"),
             item(2, "Who is a drawtender?"),
             item(3, "Is there a rule about unicorns?"),
             item(4, "When must DRAWBRIDGES open?"),          # not the label's key: no match
             item(5, "Who operates the Drawbridge?")]
    chosen = phase5.select_l5_items(items, g.lexicon, worthy)
    assert [i.id for i in chosen] == ["i1", "i2", "i5"]
    assert phase5.select_l5_items(list(reversed(items)), g.lexicon, worthy) == list(
        reversed(chosen))
    assert phase5.select_l5_items(items, g.lexicon, []) == []
    # a label matched only through a node that is not page-worthy selects nothing
    no_tender = [c for c in worthy if "drawtender" not in c]
    assert [i.id for i in phase5.select_l5_items(items, g.lexicon, no_tender)] == ["i1", "i5"]


def test_run_p5_pages_on_l5_items(p5, capsys):  # noqa: F811
    """A run restricted to L5's items (`l5_items`): the same items for `p5-pages` and its
    reference `p4-unit-search`, the selection recorded; the run is identical twice."""
    store, cfg, out = p5
    cfg = {**cfg, "l5_items": True, "v02_groups": "per-span"}
    runs = {s: json.loads((phase5.run_p5("gov-v0.2", s, "test", cfg, out) / "p5.json")
                          .read_text(encoding="utf-8"))
            for s in ("p5-pages", "p4-unit-search")}
    for data in runs.values():
        rec = data["config"]["l5_items"]
        assert (rec["of"], rec["selected"]) == (3, 2) and rec["page_worthy"] > 0
        assert [r["item_id"] for r in data["rows"]] == ["gov-factoid-001", "gov-factoid-002"]
    pages = runs["p5-pages"]
    assert pages["config"]["system_config"]["page_index"]["lexical_only"]
    assert any(src.startswith("page:") for r in pages["rows"] for src in r["ranked"])
    again = json.loads((phase5.run_p5("gov-v0.2", "p5-pages", "test", cfg, out) / "p5.json")
                       .read_text(encoding="utf-8"))
    assert again["rows"] == pages["rows"] and again["summary"] == pages["summary"]
    # the CLI's --l5-items
    from adr_eval import runner
    from adr_eval.cli import main as eval_main

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(runner, "load_config", lambda *a, **kw: {**cfg, "l5_items": False})
        assert eval_main(["p5-retrieval", "--golden", "gov-v0.2", "--system", "p5-pages",
                          "--v02-groups", "per-span", "--l5-items", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    run_dir = printed.split(" (p5-retrieval)")[0].split("\n")[-1]
    assert phase5.load_run(run_dir)["config"]["l5_items"]["selected"] == 2
