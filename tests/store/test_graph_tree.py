"""Facet coherence, the per-view navigation tree, `browse`, lint and export (Phase 5 spec §4.3,
§9.1, §9.2, §10, §16.1 N1 and F1; rulings P13 and P16; Review Focus 5; Task 7).

Stores: `graph_fixtures.make_gov_graph_store` (per-document access: acme-0 lacks FR 2025-20002,
acme-1 FR 2025-20001, globex-0 sees the IRM chapter only), the research and bench graph stores
without ACL state, a bench store whose Slack FAQ only group acme/0 sees
(`BENCH_TREE_RULES`), and a bench store whose gmail titles exceed 10 KB (`big_bench_docs`).
Every index is lexical-only: no model is loaded. Everything under `tmp_path`."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from adr_store import cli, tools
from adr_store import tools_graph as tg
from adr_store.graph import facets as fc
from adr_store.graph import tree
from adr_store.graph.model import node_id
from adr_store.graph.overlay import read_graph_head
from adr_store.graph.view import load, visible
from tests.store.graph_fixtures import (
    BENCH_TREE_RULES,
    DOC_FR2,
    MAKERS,
    big_bench_docs,
    make_bench_graph_store,
    make_gov_graph_store,
    promote_graph,
)
from tests.store.tables_fixtures import T0

pytestmark = pytest.mark.usefixtures("layers_on")     # layer code, shipped off or not (P21)

NOW = T0 + timedelta(minutes=1)
AUDITOR = "user:auditor"
USER_WITH_SLACK = "user:acme-0"
USER_WITHOUT_SLACK = "user:acme-1"


@pytest.fixture(scope="module")
def gov_store(tmp_path_factory):
    return make_gov_graph_store(tmp_path_factory.mktemp("tree") / "gov")


@pytest.fixture(scope="module")
def live_gov_store(tmp_path_factory):
    """The gov graph store with its ACL synced at the real clock (the MCP servers and the CLI
    resolve access against it)."""
    from adr_store import acl

    s = make_gov_graph_store(tmp_path_factory.mktemp("tree") / "gov-live")
    config = s.path.parent / f"{s.path.name}-acl"
    acl.sync(s.path, config / "directory.json", config / "policy.json", clock=acl.utc_now)
    return s


@pytest.fixture(scope="module")
def bench_store(tmp_path_factory):
    return make_bench_graph_store(tmp_path_factory.mktemp("tree") / "bench",
                                  rules=BENCH_TREE_RULES)


@pytest.fixture(scope="module")
def bench_store_big(tmp_path_factory):
    return make_bench_graph_store(tmp_path_factory.mktemp("tree") / "bench-big",
                                  big_bench_docs())


@pytest.fixture(scope="module", params=["gov", "research", "bench"])
def any_store(request, tmp_path_factory):
    path = tmp_path_factory.mktemp("tree") / request.param
    store = MAKERS[request.param](path)
    promote_graph(path)
    return store


def tools_as(store, caller: str | None = AUDITOR) -> tools.Tools:
    if caller is None:
        return tools.Tools(store.path)
    return tools.Tools(store.path, acl=True, caller=caller, clock=lambda: NOW)


def browse_as(store, caller: str | None, path: str = "/", **kw) -> tools.BrowseResult:
    return tools_as(store, caller).browse(path, **kw)


def graph_of(store):
    return load(store.path, read_graph_head(store.path))


def views_of(store) -> list:
    """Views of the store's graph: every document, each document alone, and every document but
    one (superseded documents kept)."""
    g = graph_of(store)
    docs = sorted(n.attrs["doc_id"] for n in g.nodes.values() if n.kind == "document")
    sets = [None, *({d} for d in docs), *(set(docs) - {d} for d in docs)]
    return [visible(g, None if s is None else frozenset(s), as_of=None,
                    include_superseded=True, known_at=None) for s in sets]


def facets_for(store, view) -> list[fc.FacetCheck]:
    return fc.view_facets(store.path, graph_of(store), view)


def view_docs(view) -> set[str]:
    return {n.attrs["doc_id"] for n in view.nodes.values() if n.kind == "document"}


def walk(view, facets) -> dict[str, object]:
    """Every listing and leaf reachable from the root through `listing`, by path."""
    out: dict[str, object] = {}
    todo = ["/"]
    while todo:
        path = todo.pop()
        if path in out:
            continue
        got = tree.listing(view, facets, path)
        out[path] = got
        if isinstance(got, tree.Listing):
            todo += [path + name for name, _, _ in got.children]
    return out


# -- Review Focus 5 -------------------------------------------------------------------------------


def test_hidden_group_absent_from_parent_index(bench_store):              # Review Focus 5
    root = browse_as(bench_store, USER_WITHOUT_SLACK).index_text
    assert "slack" not in root.lower()
    # the control: a caller who sees the Slack FAQ has the group, with its count
    seen = browse_as(bench_store, USER_WITH_SLACK)
    assert "slack" in seen.index_text.lower()
    slack = next(c for c in seen.children if c["name"] == "source_system/slack/")
    assert (slack["kind"], slack["count"]) == ("group", 1)
    # every count is a count of visible documents
    counts = {c["name"]: c["count"] for c in
              browse_as(bench_store, USER_WITHOUT_SLACK).children if c["kind"] == "group"}
    assert counts == {"source_system/confluence/": 2, "source_system/jira/": 1}
    with pytest.raises(tools.ToolError) as e:
        browse_as(bench_store, USER_WITHOUT_SLACK, "/source_system/slack/")
    assert str(e.value) == tree.UNKNOWN_PATH


def test_oversized_group_continues_in_index_pages_each_under_limit(bench_store_big):   # RF 5
    t = tools_as(bench_store_big, None)
    first = t.browse("/source_system/gmail/")
    assert first.pages >= 2 and first.kind == "group"
    seen, texts = [], []
    for page in range(1, first.pages + 1):
        res = t.browse("/source_system/gmail/", page=page)
        assert len(res.index_text.encode("utf-8")) <= tree.INDEX_LIMIT
        name = "index.md" if page == 1 else f"index-{page}.md"
        assert t.browse(f"/source_system/gmail/{name}").index_text == res.index_text
        if page < first.pages:   # each page links the next: all reachable from index.md
            assert f"(index-{page + 1}.md)" in res.index_text
        seen += [c["name"] for c in res.children]
        texts.append(res.index_text)
    assert len(seen) == len(set(seen)) == 60
    assert all(c.endswith("/") for c in seen)
    # no coherent facet is left in the group (channel is Slack's only), so no sub-groups
    assert not any("channel" in x for x in texts)
    with pytest.raises(tools.ToolError):
        t.browse("/source_system/gmail/", page=first.pages + 1)
    view = t.tree_view()
    report = tree.lint(view.view, view.facets, view.hidden_titles)
    assert report["oversized"] == 0 and report["broken_links"] == 0 and report["ok"]
    assert report["max_page_bytes"] <= tree.INDEX_LIMIT


# -- N1 ------------------------------------------------------------------------------------------


def test_every_visible_document_reachable_within_four_levels(any_store):   # N1
    for view in views_of(any_store):
        facets = facets_for(any_store, view)
        found = walk(view, facets)
        levels: dict[str, int] = {}
        for got in found.values():
            if isinstance(got, tree.Listing) and got.kind == "document":
                d = got.read[0]
                levels[d] = min(levels.get(d, 99), got.level)
        assert set(levels) == view_docs(view)
        assert all(1 <= x <= tree.MAX_DEPTH for x in levels.values())
        for got in found.values():
            if isinstance(got, tree.Listing):
                assert all(len(p.encode("utf-8")) <= tree.INDEX_LIMIT
                           for p in tree.render_index(got))
        report = tree.lint(view, facets, frozenset())
        assert report["unreachable"] == 0 and report["too_deep"] == 0
        assert report["documents"] == len(view_docs(view)) and report["max_level"] <= 4


def test_lint_finds_no_broken_links_and_no_hidden_titles(any_store):      # N1
    g = graph_of(any_store)
    titles = {n.attrs["doc_id"]: n.labels[0] for n in g.nodes.values() if n.kind == "document"}
    for view in views_of(any_store):
        facets = facets_for(any_store, view)
        shown = {titles[d] for d in view_docs(view)}
        hidden = frozenset(t for d, t in titles.items()
                           if d not in view_docs(view) and not any(t in s for s in shown))
        report = tree.lint(view, facets, hidden)
        assert report["broken_links"] == 0 and report["hidden_titles"] == 0
        assert report["oversized"] == 0 and report["ok"], report
        assert report["links"] > 0
    # the check bites: a title the view shows, called hidden, is found
    view = views_of(any_store)[0]
    shown = frozenset(titles[d] for d in view_docs(view))
    assert tree.lint(view, facets_for(any_store, view), shown)["hidden_titles"] > 0


def test_tree_layout_on_gov(gov_store):
    """The first coherent facet (document type) splits the root; each line is a child's title,
    kind and count, by facet value then title then id; a document holds its section tree, whose
    leaves are read handles."""
    pytest.importorskip("networkx")       # /communities/ is in the tree with the [graph] extra
    t = tools_as(gov_store, AUDITOR)
    root = t.browse("/")
    assert root.kind == "root" and root.pages == 1
    assert [c["name"] for c in root.children] == [
        "doc_type/codified/", "doc_type/final-rule/", "doc_type/guidance/",
        "doc_type/proposed-rule/", "concepts/",          # the pages layer's (Task 8)
        "communities/"]                                  # the communities layer's (Task 9)
    assert [c["count"] for c in root.children][:4] == [2, 2, 1, 1]
    assert root.index_text.startswith("# gov\n")
    rules = t.browse("/doc_type/final-rule/")
    assert [c["kind"] for c in rules.children] == ["document", "document"]
    assert [c["title"] for c in rules.children] == sorted(c["title"] for c in rules.children)
    ecfr = t.browse("/doc_type/codified/")
    doc = t.browse("/doc_type/codified/" + ecfr.children[0]["name"])
    assert doc.kind == "document" and doc.read["doc_id"] == doc.node_id.split(":", 1)[1]
    assert doc.children and all(c["kind"] == "section" for c in doc.children)
    # down to a leaf: a read handle
    path = doc.path
    while True:
        res = t.browse(path)
        child = res.children[0]
        path = res.path + child["name"]
        if child["name"].endswith(".md"):
            break
    leaf = t.browse(path)
    assert leaf.kind == "leaf" and leaf.children == [] and leaf.pages == 1
    assert json.dumps(leaf.read, sort_keys=True) in leaf.index_text
    assert set(leaf.read) == {"doc_id", "start", "end"}
    # a document or section node id browses to its place
    assert t.browse(doc.node_id).path == doc.path
    # what acme-0 cannot see is not there: no proposed rule, no guidance
    acme0 = tools_as(gov_store, "user:acme-0").browse("/")
    assert [c["name"] for c in acme0.children] == ["doc_type/codified/",
                                                    "doc_type/final-rule/", "concepts/",
                                                    "communities/"]


def test_browse_refuses_hidden_and_absent_alike_and_logs(gov_store):
    t = tools_as(gov_store, "user:acme-0")
    hidden, absent = node_id("document", DOC_FR2), node_id("document", "0" * 64)
    for path in (hidden, absent):
        with pytest.raises(tools.ToolError) as e:
            t.browse(path)
        assert str(e.value) == tg.UNKNOWN_NODE
    with pytest.raises(tools.ToolError) as e:
        t.browse(node_id("agency", "x"))
    assert str(e.value) == tree.NOT_IN_TREE
    for bad in ("/nowhere/", "/doc_type/proposed-rule/"):
        with pytest.raises(tools.ToolError) as e:
            t.browse(bad)
        assert str(e.value) == tree.UNKNOWN_PATH
    for page in (0, True, "2"):
        with pytest.raises(tools.ToolError):
            t.browse("/", page=page)
    lines = [json.loads(x) for x in (gov_store.path / "log" / "retrieval.jsonl")
             .read_text(encoding="utf-8").splitlines()]
    mine = [x for x in lines if x["tool"] == "browse"][-8:]
    graph_id = read_graph_head(gov_store.path)
    assert all(x["graph"] == graph_id for x in mine)
    assert hidden in mine[0]["not_visible"] and mine[1]["not_visible"] == []
    res = t.browse("/")
    assert res.graph == graph_id and res.handle["graph"] == graph_id
    assert t.browse("/", handle=res.handle) == res


# -- F1 ------------------------------------------------------------------------------------------


def test_coherence_rules():                                                # F1, P16
    docs = frozenset(f"d{i:02d}" for i in range(20))

    def check(values, multi=False):
        return fc.coherence(values, docs, multi=multi)

    def spread(n_values, n_docs=20):
        return {f"d{i:02d}": (f"v{i % n_values}",) for i in range(n_docs)}

    ok = check(spread(4))
    assert ok.ok and ok.failed == () and ok.non_null == 1.0 and ok.n_values == 4
    assert ok.top_share == 0.25 and ok.exclusive
    # non-null on at least 90%
    assert check(spread(4, 18)).ok and check(spread(4, 18)).non_null == 0.9
    assert check(spread(4, 17)).failed == ("non_null",)
    # between 2 and 50 values
    assert check(spread(1)).failed == ("n_values", "top_share")
    wide = frozenset(f"d{i:02d}" for i in range(51))
    many = {d: (d,) for d in wide}
    assert fc.coherence(many, wide, multi=False).failed == ("n_values",)
    assert fc.coherence({d: (d,) for d in sorted(wide)[:50]}, frozenset(sorted(wide)[:50]),
                        multi=False).ok
    # no value on more than 80% of the documents
    skew = {f"d{i:02d}": ("a" if i < 16 else "b",) for i in range(20)}
    assert check(skew).ok and check(skew).top_share == 0.8
    skew["d16"] = ("a",)
    assert check(skew).failed == ("top_share",)
    # exclusive, or declared multi-valued
    both = {**spread(4), "d00": ("v0", "v1")}
    assert check(both).failed == ("exclusive",) and not check(both).exclusive
    assert check(both, multi=True).ok
    # documents outside the scope do not count
    assert check({**spread(4), "x": ("v9",)}).n_values == 4
    assert fc.coherence({}, frozenset(), multi=False).failed == ("non_null", "n_values")


def test_candidate_facets_and_values(gov_store, tmp_path):
    assert fc.candidate_facets("gov") == ("doc_type", "cfr_part", "subpart", "agency", "year")
    assert fc.candidate_facets("research") == ("topic", "venue", "year", "group")
    assert fc.candidate_facets("bench") == ("source_system", "channel")
    with pytest.raises(ValueError):
        fc.candidate_facets("nope")
    from tests.store.graph_fixtures import DOC_117_NEW, DOC_FR1, DOC_FR3
    parts = fc.facet_values(gov_store.path, "gov", "cfr_part")
    assert parts[DOC_117_NEW] == ("33 CFR 117",)
    assert parts[DOC_FR2] == ("33 CFR 117", "33 CFR 165")
    assert parts[DOC_FR3] == ("47 CFR 73",)
    assert fc.facet_values(gov_store.path, "gov", "doc_type")[DOC_FR1] == ("final_rule",)
    assert fc.facet_values(gov_store.path, "gov", "agency")[DOC_FR1] == ("Coast Guard",)
    assert fc.facet_values(gov_store.path, "gov", "year")[DOC_FR1] == ("2025",)
    with pytest.raises(ValueError):
        fc.facet_values(gov_store.path, "gov", "topic")
    research = MAKERS["research"](tmp_path / "research")
    from tests.store.graph_fixtures import DOC_PAPER
    vals = {f: fc.facet_values(research.path, "research", f) for f in
            fc.candidate_facets("research")}
    assert vals["topic"][DOC_PAPER] == ("01_surveys", "02_agents", "03_data")
    assert vals["group"][DOC_PAPER] == ("Report one",)
    assert vals["year"][DOC_PAPER] == ("2025",)


def test_coherence_report_lists_every_candidate_with_failures(gov_store):   # F1
    report = fc.coherence_report(gov_store.path, "gov")
    assert [c.facet for c in report] == list(fc.candidate_facets("gov"))
    by = {c.facet: c for c in report}
    assert by["doc_type"].ok and by["doc_type"].scope == "gov:/"
    assert not by["subpart"].ok and "non_null" in by["subpart"].failed
    for c in report:
        assert c.ok == (c.failed == ())


def test_facets_hidden_from_a_view_do_not_count(gov_store):
    """Coherence per view, on the view's documents only (P16): globex-0 sees the IRM chapter
    alone, so no facet has two values for it and the root lists the document itself."""
    pytest.importorskip("networkx")       # /communities/ is in the tree with the [graph] extra
    t = tools_as(gov_store, "user:globex-0")
    view = t.tree_view()
    assert all(not c.ok for c in view.facets)
    root = t.browse("/")
    # + the IRM concepts and the communities
    assert [c["kind"] for c in root.children] == ["document", "pages", "scopes"]
    assert view.hidden_titles and not any(x in root.index_text for x in view.hidden_titles)


# -- export --------------------------------------------------------------------------------------


def test_export_matches_browse_byte_for_byte(gov_store, tmp_path):
    pytest.importorskip("networkx")       # /communities/ is in the tree with the [graph] extra
    for caller in (AUDITOR, "user:acme-0"):
        t = tools_as(gov_store, caller)
        tv = t.tree_view()
        out = tmp_path / caller.split(":")[1]
        n = tree.export_tree(tv.view, tv.facets, out, store_path=tv.store_path)
        files = sorted(p for p in out.rglob("*") if p.is_file())
        assert (out / "communities" / "corpus" / "index.md").is_file()
        assert n == len(files) > 5
        for p in files:
            rel = "/" + p.relative_to(out).as_posix()
            assert t.browse(rel).index_text.encode("utf-8") == p.read_bytes(), rel
        assert (out / "index.md").read_bytes() == t.browse("/").index_text.encode("utf-8")
    # an export refuses a directory that is not empty
    with pytest.raises(ValueError):
        tree.export_tree(tv.view, tv.facets, out)


# -- MCP -----------------------------------------------------------------------------------------


def test_browse_over_mcp_with_handle(live_gov_store, tmp_path):             # D1
    pytest.importorskip("mcp")
    pytest.importorskip("networkx")       # it browses /communities/ ([graph] extra)
    from adr_store import mcp_server
    from adr_store.mcp_client import McpTools

    gov_store = live_gov_store
    layers = tmp_path / "layers.json"
    base = dict.fromkeys(tg.LAYER_NAMES, "on")
    layers.write_text(json.dumps(base), encoding="utf-8")
    repo = Path(__file__).parents[2]
    with McpTools(gov_store.path, "user:acme-0", cwd=repo, env={"HF_HUB_OFFLINE": "1"},
                  emb_cache=tmp_path / "emb", layers=layers) as m:
        listed = {x.name: x for x in m.list_tools().tools}
        assert "browse" in listed
        assert listed["browse"].input_schema["additionalProperties"] is False
        py = tools.Tools(gov_store.path, acl=True, caller="user:acme-0")
        first = m.browse("/")
        assert first == py.browse("/")
        assert first.handle["graph"] == read_graph_head(gov_store.path) == first.graph
        assert m.browse("/", handle=first.handle) == first
        sub = m.browse("/" + first.children[0]["name"], handle=first.handle)
        assert sub == py.browse("/" + first.children[0]["name"], handle=first.handle)
        scope = m.browse("/communities/corpus/")       # Task 9: the kinds MCP declares
        assert scope == py.browse("/communities/corpus/") and scope.kind == "scope"
        assert m.browse("/communities/").kind == "communities"
        leaf = "/communities/corpus/" + scope.children[0]["name"]
        assert m.browse(leaf) == py.browse(leaf)
        for path in (node_id("document", DOC_FR2), node_id("document", "0" * 64)):
            with pytest.raises(tools.ToolError) as e:
                m.browse(path)
            assert str(e.value) == tg.UNKNOWN_NODE
        text = "".join(c.text for c in m.call("browse", {"path": "/"}).content
                       if c.type == "text")
        assert text.startswith(first.index_text) and "handle:" in text
    layers.write_text(json.dumps({**base, "tree": "off"}), encoding="utf-8")
    assert "browse" not in mcp_server.served_tools(json.loads(layers.read_text()))
    assert "browse" in mcp_server.served_tools({**base, "tree": "off"}, all_layers=True)
    assert "browse" in mcp_server.served_tools({**base, "graph_tools": "off"})


# -- CLI -----------------------------------------------------------------------------------------


def test_cli_lint_export_and_facets(live_gov_store, tmp_path, capsys):
    gov_store = live_gov_store
    assert cli.main(["graph", "facets", "--store", str(gov_store.path), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["facet"] for r in rows["facets"]] == list(fc.candidate_facets("gov"))
    assert "values" not in rows["facets"][0]
    out = tmp_path / "tree"
    assert cli.main(["graph", "export-tree", "--store", str(gov_store.path), "--as",
                     "user:acme-0", "--out", str(out)]) == 0
    assert (out / "index.md").is_file()
    capsys.readouterr()
    assert cli.main(["graph", "lint", "--store", str(gov_store.path), "--json"]) == 0
    lint = json.loads(capsys.readouterr().out)
    assert lint["ok"] and len(lint["views"]) >= 4
    assert all(v["broken_links"] == 0 and v["hidden_titles"] == 0 for v in lint["views"])
    assert cli.main(["graph", "lint", "--store", str(gov_store.path), "--as",
                     "user:acme-1"]) == 0
    assert "pass" in capsys.readouterr().out


def test_a_layer_subtree_plugs_into_the_root(gov_store, monkeypatch):
    """`/concepts/` and `/communities/` come from their layers (Tasks 8, 9) through
    `tree.SUBTREES`: a builder adds its directories and the root lists it; the pages layer's
    `concepts` (Task 8) and the communities layer's `communities` (Task 9) are there."""
    assert tree.SUBTREES == {"concepts": tree.concepts_subtree,
                             "communities": tree.communities_subtree}

    def concepts(view, t):
        t.add_leaf("/concepts/x.md", "Concept x", "concept:x", ("d", 0, 1), 2)
        t.add_dir("/concepts/", "concepts", "group", 1, [("x.md", "Concept x", "page", 0, None)],
                  count=1)
        return "concepts", "pages", 1

    monkeypatch.setattr(tree, "SUBTREES", {"concepts": concepts})
    view = tools_as(gov_store, AUDITOR).tree_view()
    tree._TREES.clear()
    root = tree.tree_root(view.view, view.facets, "gov")
    assert root.children[-1] == ("concepts/", "pages", 1)
    assert tree.listing(view.view, view.facets, "/concepts/x.md").startswith("# Concept x")
    assert tree.lint(view.view, view.facets, frozenset())["broken_links"] == 0
    tree._TREES.clear()


def test_a_long_value_gives_a_bounded_path_segment(tmp_path):
    """A facet value or page title of thousands of characters (a real bench Slack document's
    title, taken as its channel) gives a segment of at most `SLUG_MAX` characters that the file
    system accepts; values that agree on their first `SLUG_MAX` characters stay distinct."""
    long = "liz (design): quick sync " + "a11y nits around the retention selector " * 120
    other = long + " and one more line"
    segs = tree._slug_list([long, other, "short"])
    assert segs[0] == re.sub(r"[^a-z0-9]+", "-", long.lower())[:tree.SLUG_MAX].strip("-")
    assert segs[1] == segs[0] + "-2" and segs[2] == "short"
    assert all(len(s) <= tree.SLUG_MAX + 3 for s in segs)
    (tmp_path / segs[0] / segs[1]).mkdir(parents=True)        # no "File name too long"
    assert tree._slug_list(["x" * 500], page_name=True) == ["x" * tree.SLUG_MAX]


def test_a_leaf_browse_shows_its_section_text_beyond_the_index_limit(tmp_path):     # FR3
    """A leaf browse shows the text of its read range beside the leaf page. A leaf is no index
    page: the 10 KB index limit (N1) bounds index pages only, so a leaf's text may exceed it
    while lint passes; the exported leaf stays the leaf page browse shows (`index_text`)."""
    from tests.store.graph_fixtures import bench_md

    body = "\n\n".join(f"Paragraph {i}: " + "the runbook step and its checks " * 8
                       for i in range(60))
    store = make_bench_graph_store(tmp_path / "bench", [bench_md(1, "Long runbook", "confluence",
                                                                 body)])
    t = tools_as(store, None)
    stack, leaf = ["/"], None
    while leaf is None:
        b = t.browse(stack.pop())
        if b.kind == "leaf" and len(b.text or "") > tree.INDEX_LIMIT:
            leaf = b
        elif b.kind != "leaf":
            stack += [b.path + c["name"] for c in b.children]
    whole = store.text(leaf.read["doc_id"])
    assert leaf.text == whole[leaf.read["start"]:leaf.read["end"]]
    assert len(leaf.text.encode("utf-8")) > tree.INDEX_LIMIT          # no index limit on it
    assert leaf.text not in leaf.index_text                         # the page is the handle
    g = graph_of(store)
    view = visible(g, None, as_of=None, include_superseded=False, known_at=None)
    report = tree.lint(view, facets_for(store, view), frozenset())
    assert report["ok"] and report["max_page_bytes"] <= tree.INDEX_LIMIT
    for p in (tmp_path / "export",):
        tree.export_tree(view, facets_for(store, view), p)
        assert (p / leaf.path.lstrip("/")).read_text(encoding="utf-8") == leaf.index_text


def test_visible_values_keep_only_values_every_evidence_document_of_which_is_seen():   # P8
    """A facet value shows for a visible document only when every document its evidence comes
    from is visible: a value read from a hidden document is no value, and a document whose
    values are all hidden has none (not an empty tuple)."""
    rows = {"agency": {"d1": (("Coast Guard", frozenset({"d1"})),
                              ("Navy", frozenset({"d1", "hidden"}))),
                       "d2": (("FCC", frozenset({"hidden"})),),
                       "hidden": (("Secret", frozenset({"hidden"})),)}}
    seen = frozenset({"d1", "d2"})
    assert fc.visible_values(rows, "agency", seen) == {"d1": ("Coast Guard",)}
    assert fc.visible_values(rows, "agency", seen | {"hidden"}) == {
        "d1": ("Coast Guard", "Navy"), "d2": ("FCC",), "hidden": ("Secret",)}
    assert fc.visible_values(rows, "topic", seen) == {}
