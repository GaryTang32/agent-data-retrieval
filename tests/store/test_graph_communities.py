"""Lazy Louvain communities, their extractive summaries, `/communities/` in the navigation tree
and the `p5-communities` retrieval system (Phase 5 spec §8, §9.1, §14.1, §16.2 L3; rulings P14,
P15, P17 and P24; Task 9).

Communities are computed only when asked for (a browse under `/communities/`, or
`p5-communities`), on the caller's visible subgraph without `contains` and `next_step` edges,
and cached write-once under `<store>/graph/communities/<graph id>/<view key>/corpus.json`, the
view key a hash of the view's documents and time filter. A summary is extractive and bounded;
in `p5-communities` it takes one place and touches only the spans it quotes.

The store is `graph_fixtures.make_gov_graph_store` (per-document access: acme-0 lacks FR
2025-20002), copied under `tmp_path` wherever a test writes a cache. No model is called and
nothing reads or writes `.cache/`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("networkx")

from adr_eval import phase5  # noqa: E402
from adr_eval.models import Evidence  # noqa: E402
from adr_eval.phase4 import Piece, n_tokens  # noqa: E402
from adr_store import tools  # noqa: E402
from adr_store.graph import communities as cm  # noqa: E402
from adr_store.graph import tree  # noqa: E402
from adr_store.graph.facets import view_docs  # noqa: E402
from adr_store.graph.model import Edge, EvidenceRef, GraphError, Node, edge_id  # noqa: E402
from adr_store.graph.overlay import read_graph_head  # noqa: E402
from adr_store.graph.pages import QUOTE  # noqa: E402
from adr_store.graph.view import view_of  # noqa: E402
from adr_store.store import Store  # noqa: E402
from tests.store.graph_fixtures import DOC_FR2, make_gov_graph_store  # noqa: E402
from tests.store.tables_fixtures import T0  # noqa: E402
from tests.test_phase5 import graph_store, p5  # noqa: E402, F401  (fixtures)

pytestmark = pytest.mark.usefixtures("layers_on")     # layer code, shipped off or not (P21)

NOW = T0 + timedelta(minutes=1)
AUDITOR = "user:auditor"
REPO = Path(__file__).parents[2]


@pytest.fixture(scope="module")
def gov_store(tmp_path_factory):
    return make_gov_graph_store(tmp_path_factory.mktemp("communities") / "gov")


@pytest.fixture
def fresh(gov_store, tmp_path):
    """A copy of the gov graph store with no community cache, and the tree cache cleared."""
    copy = tmp_path / "gov"
    shutil.copytree(gov_store.path, copy)
    tree._TREES.clear()
    cm._CACHE.clear()
    yield Store.open(copy)
    tree._TREES.clear()
    cm._CACHE.clear()


def tools_as(store, caller: str | None = AUDITOR) -> tools.Tools:
    if caller is None:
        return tools.Tools(store.path)
    return tools.Tools(store.path, acl=True, caller=caller, clock=lambda: NOW)


def cache_files(path: Path) -> list[Path]:
    root = Path(path) / "graph" / "communities"
    return sorted(root.rglob("*.json")) if root.exists() else []


def quoted_blocks(summary: str) -> list[tuple[EvidenceRef, str]]:
    """(the source of each quoted excerpt, the excerpt as the summary shows it)."""
    out: list[tuple[EvidenceRef, list[str]]] = []
    for line in summary.split("\n"):
        if line.startswith("- source: "):
            src = json.loads(line[len("- source: "):].split(" · ", 1)[0])
            out.append((EvidenceRef(doc_id=src["doc_id"], start=src["start"], end=src["end"]),
                        []))
        elif line.startswith(QUOTE):
            out[-1][1].append(line[len(QUOTE):])
    return [(r, "\n".join(lines)) for r, lines in out]


# -- laziness and the cache --------------------------------------------------------------------

def test_not_computed_until_asked(fresh):
    """No build or browse outside `/communities/` computes them; the first browse there writes
    one write-once file keyed by the graph id and the view key (the view's documents and time
    filter, not the caller's name): equal visibility shares it, other visibility does not."""
    store = fresh
    assert cache_files(store.path) == []               # the graph build computed nothing
    t = tools_as(store)
    root = t.browse("/")
    assert "communities/" in [c["name"] for c in root.children]
    t.browse("/concepts/")
    tv = t.tree_view()
    report = tree.lint(tv.view, tv.facets, tv.hidden_titles)    # without the store: no cache
    assert report["ok"]
    assert cache_files(store.path) == []
    listing = t.browse("/communities/")
    assert listing.kind == "communities" and [c["name"] for c in listing.children] == ["corpus/"]
    gid = read_graph_head(store.path)
    key = cm.view_key(tv.view)
    assert cache_files(store.path) == [store.path / "graph" / "communities" / gid / key
                                       / cm.settings_key(cm.settings()) / "corpus.json"]
    # the operator without ACL sees every document too: the same view key, the same file
    tools_as(store, None).browse("/communities/corpus/")
    assert len(cache_files(store.path)) == 1
    # acme-0 does not see FR 2025-20002: another view key, another file
    acme = tools_as(store, "user:acme-0")
    acme.browse("/communities/corpus/")
    assert len(cache_files(store.path)) == 2
    assert cm.view_key(acme.tree_view().view) != key
    with pytest.raises(ValueError, match="corpus"):
        cm.communities(store.path, tv.view, key, scope="section")


SCRIPT = """
import sys
from pathlib import Path
from adr_store.graph import communities as cm
from adr_store.graph.overlay import load_graph, read_graph_head
from adr_store.graph.view import visible
p = Path(sys.argv[1])
g = load_graph(p, read_graph_head(p), history=True)
v = visible(g, None, as_of=None, include_superseded=False, known_at=None)
cm.communities(p, v, cm.view_key(v))
"""


def test_identical_across_processes_and_cached_write_once(gov_store, tmp_path, monkeypatch):
    """Two processes with different hash seeds write byte-identical files; the communities
    partition the view's nodes, ordered by (-size, smallest node id); an existing file is read,
    never recomputed or rewritten; a damaged one is refused, not replaced."""
    from adr_store.graph.overlay import load_graph
    from adr_store.graph.view import visible

    written = []
    for seed in ("1", "2"):
        copy = tmp_path / f"seed-{seed}"
        shutil.copytree(gov_store.path, copy)
        subprocess.run([sys.executable, "-c", SCRIPT, str(copy)], check=True, cwd=REPO,
                       env={**os.environ, "PYTHONHASHSEED": seed})
        (f,) = cache_files(copy)
        written.append(f)
    assert written[0].read_bytes() == written[1].read_bytes()
    assert written[0].relative_to(tmp_path / "seed-1") == \
        written[1].relative_to(tmp_path / "seed-2")
    # in this process: the same bytes, and the communities as the file holds them
    copy = tmp_path / "here"
    shutil.copytree(gov_store.path, copy)
    cm._CACHE.clear()
    g = load_graph(copy, read_graph_head(copy), history=True)
    view = visible(g, None, as_of=None, include_superseded=False, known_at=None)
    comms = cm.communities(copy, view, cm.view_key(view))
    (f,) = cache_files(copy)
    assert f.read_bytes() == written[0].read_bytes()
    nodes = [n for c in comms for n in c.nodes]
    assert sorted(nodes) == sorted(view.nodes) and len(nodes) == len(set(nodes))
    assert all(list(c.nodes) == sorted(c.nodes) for c in comms)
    assert [(-len(c.nodes), c.nodes[0]) for c in comms] == sorted(
        (-len(c.nodes), c.nodes[0]) for c in comms)
    assert len({c.cid for c in comms}) == len(comms)
    assert any(len(c.nodes) > 1 for c in comms)
    # write-once: read back, never recomputed, never rewritten
    before = (f.read_bytes(), f.stat().st_mtime_ns)
    cm._CACHE.clear()

    def no_louvain(*a, **kw):
        raise AssertionError("recomputed")

    monkeypatch.setattr(cm, "groups", no_louvain)
    assert cm.communities(copy, view, cm.view_key(view)) == comms
    assert (f.read_bytes(), f.stat().st_mtime_ns) == before
    cm._CACHE.clear()
    f.write_bytes(b"{}\n")
    with pytest.raises(GraphError, match="corpus.json"):
        cm.communities(copy, view, cm.view_key(view))
    assert f.read_bytes() == b"{}\n"
    cm._CACHE.clear()


def _node(nid: str, kind: str = "provision") -> Node:
    return Node(node_id=nid, kind=kind, labels=(nid,),
                evidence=(EvidenceRef(doc_id="d", start=0, end=1),))


def _edge(predicate: str, src: str, dst: str) -> Edge:
    ev = (EvidenceRef(doc_id="d", start=0, end=1),)
    return Edge(edge_id=edge_id(predicate, src, dst, ev), predicate=predicate, src=src,
                dst=dst, evidence=ev, valid_from=None, valid_to=None,
                valid_reason="no_valid_time", recorded_from=1)


def test_excluded_edges_do_not_join_communities():
    """Louvain runs without `contains` and `next_step` edges (`EXCLUDED`)."""
    assert cm.EXCLUDED == ("contains", "next_step")
    nodes = [_node("a", "section"), _node("b", "section"), _node("s1", "step"),
             _node("s2", "step"), _node("p", "provision"), _node("q", "provision")]
    edges = [_edge("contains", "a", "b"), _edge("next_step", "s1", "s2"),
             _edge("cites", "p", "q")]
    assert cm.groups(view_of("g", nodes, edges)) == [("p", "q"), ("a",), ("b",), ("s1",),
                                                     ("s2",)]


def test_changed_settings_give_a_new_file_and_both_stay_readable(gov_store, tmp_path,
                                                                monkeypatch):
    """The settings key (the PPR parameters and everything else that shapes a summary) is a
    path component: other settings write a new write-once file beside the old one, each read
    back under its own settings; a file whose record does not match its place is refused."""
    from adr_store.graph import ppr as ppr_mod
    from adr_store.graph.overlay import load_graph
    from adr_store.graph.view import visible

    copy = tmp_path / "gov"
    shutil.copytree(gov_store.path, copy)
    cm._CACHE.clear()
    g = load_graph(copy, read_graph_head(copy), history=True)
    view = visible(g, None, as_of=None, include_superseded=False, known_at=None)
    key = cm.view_key(view)
    first = cm.communities(copy, view, key)
    (old,) = cache_files(copy)
    tuned = tmp_path / "ppr.json"
    raw = json.loads(ppr_mod.PPR_PATH.read_text(encoding="utf-8"))
    tuned.write_text(json.dumps({**raw, "damping": 0.9}), encoding="utf-8")
    monkeypatch.setattr(ppr_mod, "PPR_PATH", tuned)
    assert cm.settings()["ppr"]["damping"] == 0.9
    second = cm.communities(copy, view, key)
    files = cache_files(copy)
    assert len(files) == 2 and old in files
    (new,) = set(files) - {old}
    assert new.parent.parent == old.parent.parent and new.parent.name != old.parent.name
    assert [c.nodes for c in second] == [c.nodes for c in first]    # Louvain is unchanged
    before = {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in files}

    def no_louvain(*a, **kw):
        raise AssertionError("recomputed")

    monkeypatch.setattr(cm, "groups", no_louvain)
    cm._CACHE.clear()
    assert cm.communities(copy, view, key) == second               # read, tuned settings
    monkeypatch.undo()                                             # the committed ppr.json
    monkeypatch.setattr(cm, "groups", no_louvain)
    cm._CACHE.clear()
    assert cm.communities(copy, view, key) == first                # read, committed settings
    assert {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in files} == before
    # a file moved under another settings key does not match its place: refused, kept
    moved = old.parent.parent / ("0" * 64) / "corpus.json"
    moved.parent.mkdir()
    moved.write_bytes(old.read_bytes())
    monkeypatch.setattr(cm, "settings_key", lambda values: "0" * 64)
    cm._CACHE.clear()
    with pytest.raises(GraphError, match="do not match"):
        cm.communities(copy, view, key)
    cm._CACHE.clear()


# -- summaries ---------------------------------------------------------------------------------

def test_summary_bounded_and_quotes_reslice(fresh):
    """Each summary is at most `SUMMARY_TOKENS` tokens: its top nodes by degree, the predicates
    that connect it and excerpts of its top units by PPR, each a verbatim span of a visible
    document (`quoted` holds exactly those spans, and each lies in the unit's own evidence);
    the listing is at most `LISTING_TOKENS` tokens on one page; each leaf is the summary; the
    tree passes lint with communities; a hidden document is never quoted."""
    store = fresh
    for caller in (AUDITOR, "user:acme-0"):
        t = tools_as(store, caller)
        tv = t.tree_view()
        view = tv.view
        comms = cm.communities(store.path, view, cm.view_key(view))
        docs = view_docs(view)
        assert any(c.quoted for c in comms)
        for c in comms:
            assert n_tokens(c.summary) <= cm.SUMMARY_TOKENS
            blocks = quoted_blocks(c.summary)
            assert tuple(r for r, _ in blocks) == c.quoted
            for r, shown in blocks:
                assert r.doc_id in docs and shown == store.text(r.doc_id)[r.start:r.end]
                assert any(e.doc_id == r.doc_id and e.start <= r.start and r.end <= e.end
                           for n in c.nodes for e in view.nodes[n].evidence)
            assert cm.summarize(view, c.nodes, store) == (c.summary, c.quoted)
            top = sorted(c.nodes, key=lambda n: (-cm.degree(view, n), n))[:cm.TOP_NODES]
            assert all(" ".join(view.nodes[n].labels[0].split())[:20] in c.summary
                       for n in top if view.nodes[n].labels)
        if caller != AUDITOR:
            assert not any(r.doc_id == DOC_FR2 for c in comms for r in c.quoted)
        listing = t.browse("/communities/corpus/")
        assert listing.kind == "scope" and listing.pages == 1
        assert n_tokens(listing.index_text) <= cm.LISTING_TOKENS
        assert len(listing.index_text.encode("utf-8")) <= tree.INDEX_LIMIT
        by_cid = {c.cid: c for c in comms}
        assert listing.children and [c["count"] for c in listing.children] == [
            len(by_cid[x["name"][:-3]].nodes) for x in listing.children]
        leaf = t.browse("/communities/corpus/" + listing.children[0]["name"])
        assert leaf.kind == "leaf" and leaf.index_text == comms[0].summary
        report = tree.lint(view, tv.facets, tv.hidden_titles, store_path=store.path)
        assert report["ok"], report
        assert report["links"] > 0 and "/communities/corpus/index.md" in tree.tree_of(
            view, tv.facets, store.path).files()


# -- seeding and p5-communities ----------------------------------------------------------------

def test_seeded_picks_by_seed_mass():
    """The communities with the most seed mass (seeds outside the view ignored), by (-mass,
    cid); none without mass; at most `n`."""
    view = view_of("g", [_node(f"n{i}") for i in range(1, 7)], [])
    comms = [cm.Community("c0001", ("n1", "n2"), "", ()),
             cm.Community("c0002", ("n3",), "", ()),
             cm.Community("c0003", ("n4", "n5"), "", ()),
             cm.Community("c0004", ("n6", "zz-hidden"), "", ())]
    seeds = {"n1": 0.5, "n3": 1.0, "n4": 0.25, "n5": 0.25, "zz-hidden": 5.0}
    assert [c.cid for c in cm.seeded(view, seeds, comms)] == ["c0002", "c0001"]
    assert [c.cid for c in cm.seeded(view, seeds, comms, n=5)] == ["c0002", "c0001", "c0003"]
    assert cm.seeded(view, {}, comms) == []


def test_summary_piece_touches_only_quoted_evidence(p5):  # noqa: F811
    """`p5-communities` on an overview item: the two communities with the most `p5-ppr` seed
    mass take the first two places, each one piece (its summary), ahead of `p2-default`'s
    chunks, unchanged; any other item is `p2-default` unchanged. A summary piece counts its
    tokens against the budget, takes one of the 10 places, and touches only the gold evidence
    its quoted spans overlap."""
    store, cfg, out = p5
    cm._CACHE.clear()
    system = phase5.build_system5("p5-communities", "gov", cfg)
    base = phase5.build_system5("p2-default", "gov", cfg)
    q = "Which Smith River drawbridge need not open on weekday mornings?"
    over = phase5.P5Item("o", q, None, "test", qtype="overview")
    other = phase5.P5Item("f", q, None, "test", qtype="factoid")
    assert system.ranked(other) == base.ranked(other)
    ranked = system.ranked(over)
    view = system.ppr.view(over)
    comms = cm.communities(store.path, view, cm.view_key(view))
    chosen = cm.seeded(view, system.ppr.seeds(over), comms, 2)
    assert len(chosen) == 2
    assert [[(p.source, p.text, p.quoted) for p in it] for it in ranked[:2]] == [
        [(f"community:{c.cid}", c.summary, c.quoted)] for c in chosen]
    assert ranked[2:] == base.ranked(over)
    summary = next(it[0] for it in ranked[:2] if it[0].quoted)
    r = summary.quoted[0]
    text = store.text(r.doc_id)

    def gold(a: int, b: int) -> Evidence:
        return Evidence(doc_id=r.doc_id, char_start=a, char_end=b, quote=text[a:b])

    inside, outside = gold(r.start, r.end), gold(r.end, min(len(text), r.end + 40))
    for g, want in ((inside, 1.0), (outside, 0.0)):
        probe = phase5.P5Item("p", q, None, "test", gold=(g,), groups=((g,),),
                              qtype="overview")
        m = phase5.score_item("gov-v0.2", probe, [[summary]])
        assert (m["recall"], m["recall@10"], m["ndcg@10"]) == (want, want, want)
        assert m["tokens"] == n_tokens(summary.text)
    cut = phase5.score_item("gov-v0.2", phase5.P5Item("p", q, None, "test", gold=(inside,)),
                            [[summary]], budget=5)        # a summary cut short touches nothing
    assert cut["recall"] == 0.0 and cut["tokens"] == 5
    # one of the 10 places: nine more pieces push a tenth out of Recall@10
    probe = phase5.P5Item("p", q, None, "test", gold=(outside,), groups=((outside,),))
    filler = [[Piece(r.doc_id, 0, 0, "w", f"f{i}")] for i in range(9)]
    hit = [[Piece(r.doc_id, outside.char_start, outside.char_end, outside.quote, "x")]]
    assert phase5.score_item("gov-v0.2", probe, filler + hit)["recall@10"] == 1.0
    m = phase5.score_item("gov-v0.2", probe, [[summary]] + filler + hit)
    assert m["recall@10"] == 0.0 and m["recall"] == 1.0
    assert m["tokens"] == n_tokens(summary.text) + 9 + n_tokens(outside.quote)
    # gov v0.2 items carry their question type; a run records the system
    assert {i.qtype for i in phase5.load_items("gov-v0.2")} == {"factoid", "insufficient"}
    data = json.loads((phase5.run_p5("gov-v0.2", "p5-communities", "test",
                                     {**cfg, "v02_groups": "per-span"}, out)
                       / "p5.json").read_text(encoding="utf-8"))
    sc = data["config"]["system_config"]
    assert sc["n"] == 2 and sc["seed"] == cm.SEED and sc["applies_to"] == ["overview"]
    assert system.ranked(over) == phase5.build_system5("p5-communities", "gov", cfg).ranked(over)
    cm._CACHE.clear()


def test_a_damaged_cache_file_is_refused_by_browse_without_an_absolute_path(gov_store,
                                                                            tmp_path):
    """A damaged community file reaches the caller of `browse` as a ToolError that names the
    file relative to the store (graph/communities/…), never the store's absolute path."""
    copy = tmp_path / "copy"
    shutil.copytree(gov_store.path, copy)
    cm._CACHE.clear()
    t = tools.Tools(copy, acl=True, caller=AUDITOR, clock=lambda: NOW)
    t.browse("/communities/corpus/")
    (f,) = cache_files(copy)
    f.write_bytes(b"{}\n")
    cm._CACHE.clear()
    tree._TREES.clear()
    with pytest.raises(tools.ToolError) as e:
        tools.Tools(copy, acl=True, caller=AUDITOR, clock=lambda: NOW).browse(
            "/communities/corpus/")
    msg = str(e.value)
    assert str(copy) not in msg and str(tmp_path) not in msg
    assert "graph/communities/" in msg and "corpus.json" in msg
    cm._CACHE.clear()
    tree._TREES.clear()


def test_atomic_writes_use_a_random_temp_name(tmp_path, monkeypatch):
    """Two writers in one process (threads share a pid) never share a temp file."""
    from adr_store import store as st

    seen = []
    real = Path.write_bytes

    def spy(self, data):
        seen.append(self.name)
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", spy)
    st.write_atomic(tmp_path / "a.json", b"1")
    st.write_atomic(tmp_path / "a.json", b"2")
    assert len(seen) == 2 and seen[0] != seen[1]
    assert all(n.startswith(".a.json.") and n.endswith(".tmp") for n in seen)
    assert (tmp_path / "a.json").read_bytes() == b"2"


def test_one_computation_reads_the_ppr_settings_once(fresh, monkeypatch):
    """The summaries' walk parameters are read once per computation, not per community."""
    from adr_store.graph.overlay import load_graph
    from adr_store.graph.view import visible

    reads = []
    real = cm._ppr_config

    def counted():
        reads.append(1)
        return real()

    monkeypatch.setattr(cm, "_ppr_config", counted)
    g = load_graph(fresh.path, read_graph_head(fresh.path), history=True)
    view = visible(g, None, as_of=None, include_superseded=False, known_at=None)
    comms = cm._compute(fresh.path, view)
    assert len(comms) > 1 and len(reads) == 1
