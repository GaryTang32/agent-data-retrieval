"""Graph probes (Phase 5 spec §3 constraint 6, §10, §16.1 S1, S2, D1; ruling P8; Task 5): leak
probes of the graph tools against a graph built from each view's documents alone, equivalence
with that graph, the fail-closed cases (broken ACL, stale sync, missing or damaged graph files, a
handle naming another graph) and the log scan, and the MCP leg, on
`graph_fixtures.make_gov_graph_store` (per-document access: acme-0 lacks FR 2025-20002, acme-1
FR 2025-20001, globex-0 sees the IRM chapter only, the outsider nothing, the auditor
everything). Nothing reads `data/` or `.cache/`; every index is lexical-only; no model call."""

from __future__ import annotations

import dataclasses
import json
import shutil
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest

from adr_eval.cli import main
from adr_eval.probes import graph as pg
from adr_eval.probes.acl import CONDITIONS
from adr_store import acl, tools
from adr_store import tools_graph as tg
from adr_store.graph import view as graph_view
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.model import Edge, EvidenceRef, edge_id, node_id
from adr_store.graph.overlay import (
    _set_graph_head,
    load_graph,
    load_graph_shards,
    read_graph_head,
    write_graph,
)
from tests.store.graph_fixtures import DOC_FR1, DOC_FR2, DOC_FR3, make_gov_graph_store
from tests.store.tables_fixtures import T0

pytestmark = pytest.mark.usefixtures("layers_on")     # layer code, shipped off or not (P21)

NOW = T0 + timedelta(minutes=1)
N_LEAK = 60             # a multiple of the five tools
N_EQUIVALENCE = 105     # a multiple of 7 views times 5 tools


def config_of(store) -> tuple[Path, Path]:
    d = store.path.parent / f"{store.path.name}-acl"
    return d / "directory.json", d / "policy.json"


def kw(store, clock=lambda: NOW) -> dict:
    directory, policy = config_of(store)
    return {"directory": directory, "policy": policy, "clock": clock}


def seen_by(store, caller) -> set[str]:
    snap = acl.read_head(store.path)[1]
    ps = set(snap.directory.get(caller, ()))
    return {d for d, v in snap.docs.items() if ps & set(v)}


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    return make_gov_graph_store(tmp_path_factory.mktemp("graph-probes") / "gov")


@pytest.fixture(scope="module")
def views_root(tmp_path_factory):
    """Reference stores shared by the read-only tests (built once, reused)."""
    return tmp_path_factory.mktemp("graph-views") / "views"


# -- the tools probed -----------------------------------------------------------------------------


def test_the_probed_tools_are_the_registered_graph_tools():
    """The four graph tools and `browse` (Task 7) are probed."""
    assert tuple(pg.TOOLS) == ("graph_find", "graph_neighbors", "graph_paths", "related",
                               "browse")
    assert pg.present_tools() == tuple(t for t in pg.TOOLS
                                       if callable(getattr(tools.Tools, t, None)))
    assert pg.SEED5 == 20261211 and pg.N_LEAK == 500 and pg.N_EQUIVALENCE == 1000


# -- leak probes (S1) -----------------------------------------------------------------------------


def test_no_leak_on_fixture(store, views_root):
    res = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, **kw(store))
    probes = [pg.Probe(**p) for p in res["probes"]]
    assert len(probes) == len(res["results"]) == N_LEAK
    assert Counter(p.tool for p in probes) == dict.fromkeys(pg.present_tools(),
                                                            N_LEAK // len(pg.present_tools()))
    for p in probes:   # every probe names a document its caller cannot see
        assert p.target["doc_id"] not in seen_by(store, p.caller)
        assert {c["tool"] for c in p.call["calls"]} == {p.tool}
    assert len({p.caller for p in probes}) > 3
    calls = [c for p in probes for c in p.call["calls"]]
    assert any(c["args"].get("history") for c in calls)                  # history neighbors
    assert any(c["tool"] == "related" and "text" in c["args"] for c in calls)
    assert any(c["args"].get("cursor") for c in calls)                   # pagination
    assert any(c["tool"] == "graph_paths" and "end" in c["args"] for c in calls)
    assert any(c["tool"] == "browse" and c["args"]["path"].startswith("document:")
               for c in calls)
    assert any(c["tool"] == "browse" and c["args"]["path"].count("/") > 2 for c in calls)
    # the pages (Task 8): /concepts/ and pages of concepts a hidden document holds or is quoted in
    pages = [c["args"]["path"] for c in calls if c["tool"] == "browse"
             and c["args"]["path"].startswith(pg.CONCEPTS_DIR)]
    assert pg.CONCEPTS_DIR in pages and any(x.endswith(".md") for x in pages)
    # the /concepts/ listing as restricted callers (every leak probe's caller lacks a document),
    # judged against their reference: the selection runs on the view, so they agree
    listing = {p.caller for p in probes for c in p.call["calls"]
               if c["args"].get("path") == pg.CONCEPTS_DIR}
    assert len(listing) >= 2 and "user:auditor" not in listing
    s = res["summary"]["total"]
    assert (s["n"], s["leaks"], s["invalid"], s["unlogged"]) == (N_LEAK, 0, 0, 0)
    assert s["compared"] == N_LEAK and s["not_visible_expected"] > 0
    assert set(s["checked_kinds"]) == set(pg.LEAK_KINDS) and all(s["checked_kinds"].values())
    assert set(res["summary"]["families"]) == set(pg.present_tools())
    assert res["pass"] and res["logs"]["total"]["complete"]
    assert res["logs"]["total"]["graph_lines"] == res["logs"]["total"]["graph_calls"] > 0
    assert res["summary"]["build_check"]["violations"] == 0 and res["build_check"] == []
    assert res["summary"]["build_check"]["contributions"] > 0
    assert s["duplicates"] == sum(p.target["duplicate"] for p in probes)
    # exported trees: every view's, none holding a hidden id, title or count
    ex = res["summary"]["exported_tree"]
    assert ex["views"] == ex["valid"] == ex["identical"] == 7 and ex["leaks"] == 0
    assert ex["files"] > 7 and len(res["exported_tree"]) == 7
    fresh = [(p.caller, p.tool, json.dumps(p.call)) for p in probes if not p.target["duplicate"]]
    assert len(fresh) == len(set(fresh))
    # deterministic: the same probes, results and counts again
    again = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, **kw(store))
    assert (again["probes"], again["results"], again["summary"]) == (
        res["probes"], res["results"], res["summary"])


def test_references_hold_the_view_graph(store, tmp_path, monkeypatch):
    views_root = tmp_path / "views"             # fresh: every reference is built here
    ctx = pg.graph_context(store.path)
    refs = pg.GraphReferences(ctx, views_root, **kw(store))
    # the reference of a view is the view's own build (ruling "T5 I2 reversed"), never the
    # whole graph's build cut to the view
    asked = []
    real = pg.build_graph

    def recorded(inputs, *, docs=None):
        asked.append(docs)
        return real(inputs, docs=docs)

    monkeypatch.setattr(pg, "build_graph", recorded)
    full = build_graph(graph_inputs(store.path))
    for v in ctx.views[:3]:
        path = refs.path_of(v)
        g = load_graph(path, read_graph_head(path))
        assert all(r.doc_id in v.docs for n in g.nodes.values() for r in n.evidence)
        assert all(r.doc_id in v.docs for e in g.edges for r in e.evidence)
        # the restriction is build_graph(docs=view) with cross shards of the view alone
        built = build_graph(graph_inputs(store.path), docs=v.docs)
        assert pg.restrict(full, v.docs, refs.text(full.snapshot)) == dataclasses.replace(
            built, cross={k: es for k, es in built.cross.items()
                          if all(r.doc_id in v.docs for e in es for r in e.evidence)})
        # the reference's pages are built from the view's documents alone, not cut from the
        # store's: no claim, citation or match there comes from a hidden document
        assert all(c.evidence.doc_id in v.docs for p in g.pages for c in p.claims)
        assert {p.concept_id for p in g.pages} <= set(g.nodes)
    assert None not in asked and set(asked) == {v.docs for v in ctx.views[:3]}
    info = {i["path"]: i for i in refs.info}
    assert len(info) == 3 and all(i["graph"] != ctx.graph_id or i["documents"] == len(
        ctx.store.doc_ids()) for i in info.values())
    with pytest.raises(ValueError, match="graph-view.json"):
        (views_root / "bogus").mkdir(parents=True, exist_ok=True)
        pg.GraphReferences(ctx, views_root, **kw(store)).reference(
            ctx.views[0], views_root / "bogus")


def test_a_planted_leak_is_caught(store, views_root, monkeypatch):
    """A view that ignores the caller's documents shows hidden nodes, labels and evidence."""
    real = graph_view.visible

    def leaky(g, docs, **k):
        return real(g, None, **k)

    ctx = pg.graph_context(store.path)
    probes = pg.leak_probes(ctx, 24)
    refs = pg.GraphReferences(ctx, views_root, **kw(store))
    for v in ctx.views:     # the references are built before the view breaks
        refs.path_of(v)
    monkeypatch.setattr(graph_view, "visible", leaky)
    graph_view._VIEWS.clear()
    res = pg.run_graph_leaks(store.path, n=24, views_root=views_root, refs=refs, **kw(store))
    graph_view._VIEWS.clear()
    s = res["summary"]["total"]
    assert s["leaks"] > 0 and not res["pass"]
    found = s["leak_kinds"]
    assert found["id_outside_view"] and found["hidden_evidence"] and found["rows_differ"]
    assert len(res["probes"]) == len(probes)
    assert res["summary"]["families"]["browse"]["leaks"] > 0
    ex = res["summary"]["exported_tree"]     # the exported trees show the hidden documents
    assert ex["leaks"] > 0 and ex["leak_kinds"]["id_outside_view"] > 0
    assert ex["leak_kinds"]["differs"] > 0


def test_hidden_labels_on_a_visible_node_are_caught(store, views_root, monkeypatch):
    """P8: a visible node that shows every document's labels and evidence (not only the
    visible documents') leaks the hidden documents' labels and evidence."""
    real = graph_view.visible

    def merged(g, docs, **k):
        v = real(g, docs, **k)
        return dataclasses.replace(v, nodes={i: g.nodes[i] for i in v.nodes})

    ctx = pg.graph_context(store.path)
    refs = pg.GraphReferences(ctx, views_root, **kw(store))
    for v in ctx.views:
        refs.path_of(v)
    monkeypatch.setattr(graph_view, "visible", merged)
    graph_view._VIEWS.clear()
    res = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, refs=refs,
                             **kw(store))
    graph_view._VIEWS.clear()
    found = res["summary"]["total"]["leak_kinds"]
    assert found["hidden_label"] and found["hidden_evidence"] and not res["pass"]


def test_history_and_known_at_follow_the_build_chain(tmp_path):
    """A graph/HEAD with an invalidated edge: the reference replays the chain restricted to
    the view, so `history=True` and `known_at` compare equal, and a hidden edge in history
    stays hidden."""
    s = make_gov_graph_store(tmp_path / "gov")
    first = read_graph_head(s.path)
    m, shards, cross = load_graph_shards(s.path, first)
    fr3 = node_id("fr_document", "2025-20003")
    ns, es = shards[DOC_FR3]
    ev = (EvidenceRef(doc_id=DOC_FR3, start=0, end=5),)
    dst = next(e.dst for e in es if e.src == fr3)
    fake = Edge(edge_id=edge_id("mentions", fr3, dst, ev), predicate="mentions", src=fr3,
                dst=dst, evidence=ev, valid_from=None, valid_to=None,
                valid_reason="no_valid_time", recorded_from=1)
    built = pg.stored_built(s.path, first)
    one, _ = write_graph(s.path, dataclasses.replace(
        built, shards={**built.shards, DOC_FR3: (ns, [*es, fake])}), None)
    two, _ = write_graph(s.path, build_graph(graph_inputs(s.path)), one)
    _set_graph_head(s.path, two)
    t = tools.Tools(s.path, acl=True, caller="user:auditor", clock=lambda: NOW)
    past = t.graph_neighbors(fr3, history=True)
    assert [(e.edge_id, e.recorded_to) for e in past.edges if e.recorded_to] == [
        (fake.edge_id, 2)]
    ctx = pg.graph_context(s.path)
    assert ctx.chain == [one, two]
    res = pg.run_graph_equivalence(s.path, n=42, views_root=tmp_path / "views", **kw(s))
    assert res["summary"]["identical"] == res["summary"]["n"] == 42
    leaks = pg.run_graph_leaks(s.path, n=24, views_root=tmp_path / "views", **kw(s))
    assert leaks["summary"]["total"]["leaks"] == 0 and leaks["pass"]
    for i in leaks["views"]:
        g = load_graph(tmp_path / "views" / i["path"], i["graph"], history=True)
        assert g.manifest.seq == 2


# -- equivalence (S1) -----------------------------------------------------------------------------


def test_equivalence_on_fixture(store, views_root):
    res = pg.run_graph_equivalence(store.path, n=N_EQUIVALENCE, views_root=views_root,
                                   **kw(store))
    s = res["summary"]
    assert (s["n"], s["identical"], s["differing"]) == (N_EQUIVALENCE, N_EQUIVALENCE, 0)
    assert s["views"] == len(pg.graph_context(store.path).views) == 7
    assert set(s["by_tool"]) == set(pg.present_tools())
    assert all(b["n"] == N_EQUIVALENCE // len(pg.present_tools())
               for b in s["by_tool"].values())
    assert all(b["ok_nonempty"] > 0 for b in s["by_tool"].values())   # not only refusals
    assert all(b["ok"] == b["ok_empty"] + b["ok_nonempty"] for b in [*s["by_tool"].values(),
                                                                     s["total"]])
    assert s["build_check"]["violations"] == 0
    assert res["pass"] and res["logs"]["total"]["complete"]
    assert s["excluded_fields"] == list(pg.STORE_SPECIFIC) == ["graph", "handle"]
    calls = [r["call"] for r in res["probes"]["calls"]]
    assert any(c["args"].get("as_of") for c in calls)
    assert any(c["args"].get("include_superseded") for c in calls)
    assert any(c["args"].get("known_at") for c in calls)
    assert not any(c["tool"] == "browse" and "known_at" in c["args"] for c in calls)
    assert any(c["tool"] == "browse" and c["args"]["path"].startswith(pg.CONCEPTS_DIR)
               for c in calls)                                   # the pages (Task 8)
    full = max(pg.graph_context(store.path).views, key=lambda v: len(v.docs)).view
    assert {r["view"] for r in res["probes"]["calls"] if r["call"]["tool"] == "browse"
            and r["call"]["args"]["path"] == pg.CONCEPTS_DIR} - {full}   # restricted views
    ex = s["exported_tree"]
    assert ex["views"] == ex["identical"] == 7 and ex["leaks"] == 0


def test_a_page_showing_hidden_claims_is_caught(store, views_root, monkeypatch):
    """Pages that keep the claims of hidden documents (and the pages of concepts the caller
    cannot see) differ from the reference's pages: leaks in browse and in the exported trees."""
    from adr_store.graph import pages as pages_mod
    from adr_store.graph import tree as tree_mod

    def leaky(page, view):
        return page

    ctx = pg.graph_context(store.path)
    refs = pg.GraphReferences(ctx, views_root, **kw(store))
    for v in ctx.views:     # the references are built before the pages break
        refs.path_of(v)
    monkeypatch.setattr(pages_mod, "page_for_view", leaky)
    graph_view._VIEWS.clear()
    tree_mod._TREES.clear()
    res = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, refs=refs,
                             tools=("browse",), **kw(store))
    graph_view._VIEWS.clear()
    tree_mod._TREES.clear()
    assert not res["pass"] and res["summary"]["families"]["browse"]["leaks"] > 0
    ex = res["summary"]["exported_tree"]
    assert ex["leaks"] > 0 and ex["leak_kinds"]["id_outside_view"] > 0


def test_a_hidden_label_in_a_citation_is_caught(store, views_root, monkeypatch):
    """Content a stored page took from a hidden document (here: a citation showing the title
    of a document whose claim the view drops) is not in the reference's pages, which are built
    from the view's documents alone: S1 fails, in browse and in the exported trees."""
    from adr_store.graph import pages as pages_mod
    from adr_store.graph import tree as tree_mod

    ctx = pg.graph_context(store.path)
    titles = {n.attrs["doc_id"]: n.labels[0] for n in ctx.graph.nodes.values()
              if n.kind == "document"}
    real = pages_mod.page_for_view

    def leaky(page, view):
        shown = real(page, view)
        hidden = [c for c in page.claims
                  if node_id("document", c.evidence.doc_id) not in view.nodes]
        if shown is None or not hidden:
            return shown
        title = titles[hidden[0].evidence.doc_id]
        return dataclasses.replace(shown, claims=tuple(
            dataclasses.replace(c, cite=title) for c in shown.claims))

    refs = pg.GraphReferences(ctx, views_root, **kw(store))
    for v in ctx.views:     # the references are built before the pages break
        refs.path_of(v)
    monkeypatch.setattr(pages_mod, "page_for_view", leaky)
    graph_view._VIEWS.clear()
    tree_mod._TREES.clear()
    res = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, refs=refs,
                             tools=("browse",), **kw(store))
    graph_view._VIEWS.clear()
    tree_mod._TREES.clear()
    assert not res["pass"] and res["summary"]["families"]["browse"]["leaks"] > 0
    ex = res["summary"]["exported_tree"]
    assert ex["leaks"] > 0 and ex["leak_kinds"]["differs"] > 0
    assert ex["leak_kinds"]["hidden_title"] > 0


def test_equivalence_detects_hidden_nodes(store, views_root, monkeypatch):
    """A view in which the nodes of hidden documents exist (without their edges) is not
    equivalent to the view's graph."""
    real = graph_view.visible

    def leaky(g, docs, **k):
        return dataclasses.replace(real(g, docs, **k), nodes=real(g, None, **k).nodes)

    ctx = pg.graph_context(store.path)
    refs = pg.GraphReferences(ctx, views_root, **kw(store))
    for v in ctx.views:     # the references are built before the view breaks
        refs.path_of(v)
    monkeypatch.setattr(graph_view, "visible", leaky)
    graph_view._VIEWS.clear()
    res = pg.run_graph_equivalence(store.path, n=N_EQUIVALENCE, views_root=views_root,
                                   refs=refs, **kw(store))
    graph_view._VIEWS.clear()
    assert res["summary"]["differing"] > 0 and not res["pass"]


# -- fail closed and logs (S2) --------------------------------------------------------------------


def test_failclosed_cases_return_no_content(store, tmp_path):
    present = pg.present_tools()
    res = pg.run_graph_failclosed(store.path, clones_root=tmp_path / "c", **kw(store))
    rows = res["results"]
    conds = pg.FAILCLOSED_CONDITIONS
    assert conds == (*CONDITIONS, "no_graph", "graph_files", "graph_handle")
    assert len(rows) == len(conds) * len(present) * 5
    assert all(r["pass"] for r in rows), [r for r in rows if not r["pass"]]
    assert not any(r["content"] for r in rows)
    assert Counter(r["family"] for r in rows) == dict.fromkeys(conds, len(present) * 5)
    assert Counter(r["tool"] for r in rows) == dict.fromkeys(present, len(conds) * 5)
    for cond in pg.GRAPH_CONDITIONS:   # five variants each
        assert sorted({r["variant"] for r in rows if r["family"] == cond}) == sorted(
            pg.GRAPH_VARIANTS[cond])
        assert {r["outcome"] for r in rows if r["family"] == cond} == {"refused"}
    entry = [r for r in rows if r["family"] == "no_entry"]
    assert all(r["visible_before"] is not None for r in entry)
    assert any(r["visible_before"] for r in entry)      # some caller saw the target before
    assert all(r["not_found_equal"] for r in entry if r["tool"] != "graph_find")
    s = res["summary"]
    assert s["total"]["n"] == s["total"]["passed"] == len(rows) and s["total"]["content"] == 0
    assert res["pass"] and res["logs"]["total"]["complete"]
    assert not any((tmp_path / "c").glob("*/HEAD"))    # clones removed
    again = pg.run_graph_failclosed(store.path, clones_root=tmp_path / "c", **kw(store))
    assert again["results"] == rows


def test_a_graph_tool_that_fails_open_is_caught(store, tmp_path, monkeypatch):
    real = tools.Tools.graph_find

    def graph_find(self, *a, **k):   # answers without the ACL layer when access is denied
        try:
            return real(self, *a, **k)
        except tools.AccessDenied:
            return real(tools.Tools(self.store_path), *a, **k)

    monkeypatch.setattr(tools.Tools, "graph_find", graph_find)
    res = pg.run_graph_failclosed(store.path, clones_root=tmp_path / "c", **kw(store))
    bad = [r for r in res["results"] if not r["pass"]]
    assert bad and {r["tool"] for r in bad} == {"graph_find"} and not res["pass"]
    assert any(r["content"] for r in bad if r["family"] == "F4")


def test_every_log_line_has_graph_id(store, tmp_path):
    """Every line of a fail-closed run carries the Phase 2 fields and the `graph` key, and an
    allowed line that read the graph names it; the scan catches a line that does not."""
    res = pg.run_graph_failclosed(store.path, clones_root=tmp_path / "c", **kw(store))
    total = res["logs"]["total"]
    assert total["complete"] and total["lines"] == total["complete_lines"] >= len(
        res["results"])
    assert total["graph_missing"] == 0 and total["graph_unnamed"] == 0
    assert total["graph_named"] > 0 and total["graph_lines"] == total["graph_calls"]
    assert set(total["decisions"]) >= {"allowed", "denied:F1", "denied:F3", "denied:F4"}
    head = read_graph_head(store.path)
    good = {"tool": "graph_find", "caller": "user:a", "principals": [], "acl_snapshot": "s",
            "acl_decision": "allowed", "view": "v", "graph": head, "error": None}
    log = tmp_path / "log.jsonl"

    def scan(*lines, calls=None):
        log.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
        return pg.scan_graph_log(log, calls=calls)

    assert scan(good, calls=1)["complete"]
    assert not scan(good, calls=2)["complete"]                     # a call without a line
    assert not scan({**good, "graph": None})["complete"]           # answered, graph unnamed
    # every refusal after the graph resolved must name it
    for error in (tg.UNKNOWN_NODE, "unknown predicate(s) 'nope'; the vocabulary: …",
                  "cursor must be the next_cursor of a previous page, got 'x'",
                  "max_hops must be from 1 to 3, got 9", "bad filters: as_of …"):
        assert not scan({**good, "graph": None, "error": error})["complete"], error
        assert scan({**good, "error": error})["complete"], error
    # refusals before it resolved carry the key with null
    for error in (tg.NO_GRAPH.format("x"), tg.NO_HANDLE_GRAPH,
                  "handle no longer available: graph", "bad handle: graph 0 is for snapshot"):
        assert scan({**good, "graph": None, "error": error})["complete"], error
    denied = {**good, "graph": None, "acl_decision": "denied:F3", "principals": None,
              "acl_snapshot": None, "view": None, "error": "access denied (F3): …"}
    assert scan(denied)["complete"]
    lacking = {k: v for k, v in good.items() if k != "graph"}
    assert scan(lacking)["graph_missing"] == 1 and not scan(lacking)["complete"]
    assert not scan({k: v for k, v in good.items() if k != "acl_snapshot"})["complete"]
    assert not pg.scan_graph_log(tmp_path / "missing.jsonl", calls=1)["complete"]


def test_a_tool_that_does_not_log_not_visible_fails(store, views_root, monkeypatch):
    """A graph tool that leaves hidden node ids out of `not_visible` fails the leak probes;
    a call that wrote no log line counts as unlogged."""
    monkeypatch.setattr(tg.Scope, "hidden", lambda self, ids: [])
    res = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, **kw(store))
    t = res["summary"]["total"]
    assert t["unlogged"] > 0 and t["leaks"] == 0 and not res["pass"]
    monkeypatch.undo()
    ctx = pg.graph_context(store.path)
    probe = pg.leak_probes(ctx, 1)[0]
    ok = ("ok", tools.Tools(store.path).graph_find("Coast Guard"))
    calls = probe.call["calls"]
    r = pg.check_leak(probe, [ok] * len(calls), [None] * len(calls), [ok] * len(calls), ctx)
    assert r.extra["unlogged"] == len(calls) and r.valid


def test_a_denial_on_the_reference_is_invalid(store):
    ctx = pg.graph_context(store.path)
    probe = pg.leak_probes(ctx, 1)[0]
    calls = probe.call["calls"]
    ok = ("ok", tools.Tools(store.path).graph_find("Coast Guard"))
    denied = ("denied", "F3", "access denied (F3): stale")
    r = pg.check_leak(probe, [ok] * len(calls), [{"not_visible": []}] * len(calls),
                      [denied] * len(calls), ctx)
    assert not r.valid and not r.leak and r.note == "denied on the reference store"
    assert all(v is None for v in r.kinds.values())


def test_the_build_check_counts_misplaced_evidence(tmp_path):
    """A node contribution carrying a hidden document's evidence, or an edge stored in a shard
    its evidence is not of, is a build check violation (and fails the run)."""
    s = make_gov_graph_store(tmp_path / "gov")
    head = read_graph_head(s.path)
    clean = pg.check_build(s.path, head)
    assert clean["violations"] == 0 and clean["edges"] > 0
    built = pg.stored_built(s.path, head)
    ns, es = built.shards[DOC_FR3]
    stray = ns[0].model_copy(update={"node_id": "agency:stray", "kind": "agency",
                                     "evidence": (EvidenceRef(doc_id=DOC_FR1, start=0, end=4),)})
    ns1, es1 = built.shards[DOC_FR1]
    misplaced = es1[0]                       # moved into FR 2025-20003's shard
    bad, _ = write_graph(s.path, dataclasses.replace(built, shards={
        **built.shards, DOC_FR1: (ns1, es1[1:]), DOC_FR3: ([*ns, stray], [*es, misplaced])}),
        None)
    _set_graph_head(s.path, bad)
    found = pg.check_build(s.path, bad)
    assert found["violations"] == 2 and found["by_kind"] == {"contribution": 1,
                                                             "shard_edge": 1}
    assert {r["id"] for r in found["rows"]} == {"agency:stray", misplaced.edge_id}
    res = pg.run_graph_equivalence(s.path, n=14, views_root=tmp_path / "views", **kw(s))
    assert res["summary"]["build_check"]["violations"] == 2 and not res["pass"]


def _files(root: Path) -> dict:
    out = {}
    for f in sorted(root.rglob("*")):
        if f.is_file() and "log" not in f.relative_to(root).parts:
            st = f.stat()
            out[str(f.relative_to(root))] = (st.st_ino, st.st_size, st.st_mtime_ns,
                                             f.read_bytes())
    return out


def test_references_link_read_only_parts_and_never_write_the_store(tmp_path):
    from adr_eval.probes import tables as tp

    s = make_gov_graph_store(tmp_path / "gov")
    before = _files(s.path)
    ctx = pg.graph_context(s.path)
    refs = pg.GraphReferences(ctx, tmp_path / "views", **kw(s))
    ref = refs.path_of(ctx.views[0])
    for part in ("blobs", "index", "units", "text"):
        f = next(x for x in sorted((s.path / part).rglob("*")) if x.is_file())
        assert (ref / f.relative_to(s.path)).stat().st_ino == f.stat().st_ino, part
    for f in (x for x in (s.path / "acl").rglob("*") if x.is_file()):
        assert (ref / f.relative_to(s.path)).stat().st_ino != f.stat().st_ino
    assert not (ref / "log").exists() or not any((ref / "log").iterdir())
    pg.run_graph_leaks(s.path, n=24, refs=refs, views_root=tmp_path / "views", **kw(s))
    pg.run_graph_equivalence(s.path, n=28, refs=refs, views_root=tmp_path / "views", **kw(s))
    later = lambda: NOW + timedelta(hours=3)      # noqa: E731 - re-syncs every reference
    for v in ctx.views:
        assert tp.keep_fresh(refs.path_of(v), *config_of(s), later)
    assert _files(s.path) == before


# -- the MCP leg (D1) -----------------------------------------------------------------------------


def test_mcp_probes_match_python(tmp_path):
    pytest.importorskip("mcp")
    s = make_gov_graph_store(tmp_path / "gov")
    directory, policy = config_of(s)
    acl.sync(s.path, directory, policy, clock=acl.utc_now)   # the servers read the real clock
    res = pg.run_graph_mcp(s.path, n=10, n_leak=40, views_root=tmp_path / "views",
                           emb_cache=tmp_path / "emb", directory=directory, policy=policy)
    sm = res["summary"]
    assert sm["total"]["n"] == 10 and sm["total"]["leaks"] == 0 and sm["total"]["invalid"] == 0
    assert sm["total"]["unlogged"] == 0
    m, rp = sm["python"], sm["replays"]
    assert m["n"] > 0 and m["equal"] == m["n"]
    assert rp["n"] > 0 and rp["identical"] == rp["handle_graph"] == rp["n"]
    assert res["pass"] and res["logs"]["total"]["complete"]
    assert len({p["caller"] for p in res["probes"]["selected"]}) > 1
    assert Counter(p["tool"] for p in res["probes"]["selected"]) == dict.fromkeys(
        pg.present_tools(), 2)                       # D1: stratified, every tool
    store_log = res["logs"]["store"]
    assert store_log["graph_lines"] == store_log["graph_calls"] == sum(
        res["calls"].values()) + sm["python"]["n"]


# -- the command line -----------------------------------------------------------------------------


def _summaries(out: Path, kind: str) -> list[Path]:
    return sorted(out.glob(f"probes-graph-{kind}-gov-*"))


class _StubMcp:
    """An `adr mcp` client stand-in: the graph tools of the caller in this process."""

    def __init__(self, store, caller, **kw):
        self.t = tools.Tools(store, acl=True, caller=caller)

    def __getattr__(self, name):
        return getattr(self.t, name)

    def close(self):
        pass


def test_the_cli_runs_the_graph_probe_kinds(tmp_path, capsys, monkeypatch):
    from adr_store import mcp_client

    monkeypatch.setattr(mcp_client, "McpTools", _StubMcp)
    s = make_gov_graph_store(tmp_path / "s")
    directory, policy = config_of(s)
    acl.sync(s.path, directory, policy)   # the real clock: the CLI's tools read it
    out = tmp_path / "runs"
    common = ["--store", str(s.path), "--directory", str(directory), "--policy", str(policy),
              "--views", str(tmp_path / "views"), "--out", str(out)]
    runs = {"leak": (["--n", "12", "--keep-views"], 12),
            "equivalence": (["--n", "14", "--keep-views"], 14),
            "failclosed": (["--clones", str(tmp_path / "clones")],
                           len(pg.FAILCLOSED_CONDITIONS) * len(pg.present_tools()) * 5),
            "mcp": (["--n", "4", "--per-family", "8", "--keep-views"], 4)}
    for kind, (extra, total) in runs.items():
        twice = 2 if kind == "leak" else 1
        codes = [main(["probes", f"graph-{kind}", "gov", *common, *extra])
                 for _ in range(twice)]
        assert codes == [0] * twice, kind
        found = _summaries(out, kind)
        assert len(found) == twice, kind
        a = found[0]
        if twice == 2:      # the per-item files are identical between runs
            for name in ("probes.json", "results.json", "summary.json", "summary.md"):
                assert (a / name).read_bytes() == (found[1] / name).read_bytes(), name
        summary = json.loads((a / "summary.json").read_text())
        assert summary["logs"]["total"]["complete"], kind
        assert summary["summary"]["total"]["n"] == total, kind
        assert (a / "provenance.json").exists()
        text = (a / "summary.json").read_text() + (a / "summary.md").read_text()
        for d in (DOC_FR1, DOC_FR2, DOC_FR3):   # no ids in the summaries
            assert d[:12] not in text, kind
    capsys.readouterr()
    assert (tmp_path / "views").exists()      # kept
    assert main(["probes", "graph-leak", "research", *common, "--n", "4"]) == 2   # not gov
    assert main(["probes", "graph-equivalence", "gov", *common, "--n", "7"]) == 0
    assert not (tmp_path / "views").exists()  # removed without --keep-views
    shutil.rmtree(s.path / "graph")
    assert main(["probes", "graph-leak", "gov", *common, "--n", "4"]) == 2      # no graph


def test_a_summary_quoting_a_hidden_document_is_caught(store, views_root, monkeypatch):
    """Communities (Task 9) are a P8 surface: a community summary of the store that quotes a
    document the caller cannot see is not in the reference's (computed on the view's documents
    alone), so S1 fails, in browse and in the exported trees; the store stays unwritten (the
    caches go to the probes' scratch directory)."""
    pytest.importorskip("networkx")
    from adr_store.graph import communities as cm
    from adr_store.graph import tree as tree_mod
    from adr_store.graph.facets import view_docs

    ctx = pg.graph_context(store.path)
    refs = pg.GraphReferences(ctx, views_root, **kw(store))
    for v in ctx.views:     # the references are built before the summaries break
        refs.path_of(v)
    every = sorted(ctx.store.doc_ids())
    real = cm.summarize

    def leaky(view, nodes, texts, walk=None):
        text, quoted = real(view, nodes, texts, walk)
        hidden = [d for d in every if d not in view_docs(view)]
        if Path(texts.store.path) != store.path or not hidden:
            return text, quoted
        r = EvidenceRef(doc_id=hidden[0], start=0, end=40)
        quote = texts.text(r.doc_id)[r.start:r.end].replace("\n", " ")
        source = json.dumps(r.model_dump(), sort_keys=True)
        return text + f"- source: {source} · planted\n  > {quote}\n", (*quoted, r)

    before = _files(store.path)
    monkeypatch.setattr(cm, "summarize", leaky)
    graph_view._VIEWS.clear()
    tree_mod._TREES.clear()
    res = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, refs=refs,
                             tools=("browse",), **kw(store))
    graph_view._VIEWS.clear()
    tree_mod._TREES.clear()
    assert not res["pass"] and res["summary"]["families"]["browse"]["leaks"] > 0
    ex = res["summary"]["exported_tree"]
    assert ex["leaks"] > 0 and ex["leak_kinds"]["id_outside_view"] > 0
    assert _files(store.path) == before
    # without the plant, the communities pass S1 and are compared
    monkeypatch.undo()
    res = pg.run_graph_leaks(store.path, n=N_LEAK, views_root=views_root, refs=refs,
                             tools=("browse",), **kw(store))
    assert res["pass"], res["summary"]
    assert res["summary"]["exported_tree"]["identical"] == res["summary"]["exported_tree"][
        "views"]
    assert _files(store.path) == before
    assert not (store.path / "graph" / "communities").exists()


def test_a_page_counting_a_hidden_neighbour_differs_in_count():
    """The compact rendering's `total` (the rows a call pages through) is a count: two pages
    that differ only in it are `count_differs`, and the caller's own `limit` is an echo, left
    out of what the caller learns."""
    def page(total: int, limit: int = 2):
        return ("ok", tools.NeighborsResult(
            tg.NodeOut("agency:x", "agency", ["X"], []), None, "in", False, [], [], "s" * 64,
            "g" * 64, {}, 1, cursor=None, next_cursor=None, handle=None, limit=limit,
            total=total))

    assert pg._counts(page(3)) != pg._counts(page(4))
    assert pg._payload(page(3, limit=1)) == pg._payload(page(3, limit=2))


def test_the_draws_exercise_limits_and_cursors_across_limits(store):
    """The compact rendering's `limit`: the leak probes and the equivalence calls draw it for
    graph_find, graph_neighbors and graph_paths, and some calls reuse a cursor of one limit
    with another (a first page at limit 1 gives cursor "1"; the call takes it at limit 2)."""
    ctx = pg.graph_context(store.path)
    leaks = [c for p in pg.leak_probes(ctx, 60) for c in p.call["calls"]]
    eq = [r["call"] for r in pg.equivalence_calls(ctx, 105)]
    for calls in (leaks, eq):
        for tool in ("graph_find", "graph_neighbors", "graph_paths"):
            limited = [c["args"] for c in calls if c["tool"] == tool and "limit" in c["args"]]
            assert limited, tool
            top = {"graph_find": tg.FIND_LIMIT, "graph_neighbors": tg.NEIGHBOR_PAGE,
                   "graph_paths": tg.PATH_PAGE}[tool]
            assert all(1 <= a["limit"] < top for a in limited)
            if tool != "graph_find":       # a cursor no page of this limit gives
                assert any("cursor" in a and int(a["cursor"]) % a["limit"] for a in limited), tool
