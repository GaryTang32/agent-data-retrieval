"""Phase 5 on the real corpora's scratch stores (`.cache/store-p2/<corpus>`) with no model call
(spec §4.1, §16.1 T1, N1, F1 and the S1 build check; Task 14): the promoted `graph/HEAD` is the
graph of the store's current units and tables (of a store with decisions in force: of the base they
were applied to, in a copy), its counts are the survey's, every node
contribution's evidence lies in its home document, every document of a view has a document node,
and a rebuild in a fresh process (in a hard-linked scratch copy under `tmp_path`, without the
store's graph and log) gives the same graph id, the same files, the same lint report and the same
community caches. Reads the stores, except that it refreshes each store's ACL snapshot once
(`adr acl sync`: the ACL layer refuses a snapshot older than `max_sync_age_s`) and the lint and
facets calls append to the store's log, as every Tools call does. Skipped where a store or its
`graph/HEAD` is absent."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from adr_eval.probes import graph as pg
from adr_store import acl
from adr_store.graph.facets import view_docs
from adr_store.graph.overlay import (
    CODE_VERSION,
    _manifest_bytes,
    load_graph_manifest,
    read_graph_head,
)
from adr_store.graph.tree import INDEX_LIMIT, MAX_DEPTH
from adr_store.graph.view import load, visible
from adr_store.store import Store
from adr_store.tables.overlay import read_head
from adr_store.units.overlay import read_units_head
from tests.realdata_stores import before_decisions

pytestmark = pytest.mark.realdata

REPO = Path(__file__).parents[1]
SCRATCH = REPO / ".cache" / "store-p2"
CORPORA = ("gov", "research", "bench")

# the stores' tables/HEAD and units/HEAD, which Phase 5 never moves (constraint 1, X1)
HEADS = {
    "gov": ("d8fdd761ecc940ea22324fe0de15e0d29732c1432735a49413ca21fb87bc365c",
            "6dee13be195923e1d038cbd860fad58716a76d967e79120d519eaf6e0449123a"),
    "research": ("62604e913378c76bbb41921faba17478584fe519870c7b54e53f48910dafd41a",
                 "a2e70511c9c567e4b7e9c89da1af10d16d0211b0508add5a0ae6e43942eb3acd"),
    "bench": (None, "a567debd4af7ba90bf6cea23de24925b446be4e6fe58b31a11661d4871671985"),
}

# edges per predicate and nodes per kind of the graph-0.4 builds (as of the graph-0.3 ones).
# Against spec §4.1: equal where the survey counts the same relation; gov `supersedes` is 6
# document links plus the 1,283 of the 8,038 unit links whose two versions are different nodes
# (an unchanged provision is one node); gov `near_duplicate_of` is the 2,951 distinct section
# pairs of the 5,352 chunk edges; gov `names_waterway` is one edge per section (1,210 + 110
# entity rows); research `cites_paper` counts one edge per matched identifier (596 + 2,563 in
# the survey); bench `mentions` are document-to-entity edges, and their documents give the
# survey's 1,461 ticket and 6,509 email pairs when counted per key as the survey does.
EDGES = {
    "gov": {"amends_part": 221, "calls_procedure": 4, "calls_system": 306, "cites": 3334,
            "contains": 4271, "context_of": 19595, "defines": 865, "exception_of": 22692,
            "has_unit": 13829, "in_docket": 171, "issued_by": 278, "mentions": 1381,
            "names_waterway": 1416, "near_duplicate_of": 2951, "next_step": 2602,
            "part_of_agency": 111, "supersedes": 1289, "uses_term": 2517},
    "research": {"also_listed_in": 411, "authored_by": 9681, "cites_paper": 3383,
                 "contains": 4791, "has_unit": 1425, "in_topic": 2570, "published_in": 2570},
    "bench": {"contains": 5270, "has_unit": 394, "mentions": 12406, "near_duplicate_of": 3,
              "next_step": 886},
}
NODES = {
    "gov": {"agency": 3, "cfr_part": 39, "concept": 1666, "docket": 157, "document": 180,
            "form": 134, "fr_document": 167, "irm_ref": 399, "procedure": 101,
            "provision": 7383, "section": 4271, "step": 2098, "system_code": 75,
            "table_record": 1343, "waterway": 467},
    "research": {"author": 7413, "concept": 1299, "document": 245, "paper": 2569,
                 "section": 4791, "table_record": 126, "topic": 31, "venue": 905},
    "bench": {"channel": 196, "concept": 171, "document": 2000, "email": 1609, "faq": 63,
              "procedure": 70, "section": 5270, "step": 921, "table_record": 90,
              "ticket": 1230, "user": 432},
}


_SYNCED: set[str] = set()
_COPIES = Path()


@pytest.fixture(scope="module", autouse=True)
def _copies(tmp_path_factory):
    """Where the copies of stores with decisions go."""
    global _COPIES
    _COPIES = tmp_path_factory.mktemp("before-decisions")


def store_path(corpus: str) -> Path:
    """The corpus's store (before its decisions, if it has any), its ACL snapshot refreshed once
    per session."""
    path = SCRATCH / corpus
    if not (path / "HEAD").is_file() or read_graph_head(path) is None:
        pytest.skip(f"no scratch store with a graph/HEAD at {path}")
    path = before_decisions(path, _COPIES)
    if corpus not in _SYNCED:
        acl.sync(path)
        _SYNCED.add(corpus)
    return path


def adr(*args: str) -> subprocess.CompletedProcess:
    """`adr` in a fresh process with `PYTHONHASHSEED=random`: every call gets a new hash seed,
    so an output that matched depends on none."""
    return subprocess.run([sys.executable, "-m", "adr_store.cli", *args], capture_output=True,
                          text=True, check=True, cwd=REPO,
                          env={**os.environ, "PYTHONHASHSEED": "random", "HF_HUB_OFFLINE": "1"})


def adr_layers_on(layers: Path, *args: str) -> subprocess.CompletedProcess:
    """`adr` with every Phase 5 layer on, whatever the shipped switches say (ruling P21)."""
    from adr_store.tools_graph import LAYER_NAMES

    layers.write_text(json.dumps(dict.fromkeys(LAYER_NAMES, "on")), encoding="utf-8")
    code = ("import sys; from pathlib import Path; from adr_store import cli, tools_graph; "
            "tools_graph.LAYERS_PATH = Path(sys.argv[1]); sys.exit(cli.main(sys.argv[2:]))")
    return subprocess.run([sys.executable, "-c", code, str(layers), *args], capture_output=True,
                          text=True, check=True, cwd=REPO,
                          env={**os.environ, "PYTHONHASHSEED": "random", "HF_HUB_OFFLINE": "1"})


def files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("corpus", CORPORA)
def test_head_is_the_graph_of_the_current_units_and_tables(corpus):
    path = store_path(corpus)
    head = read_graph_head(path)
    m = load_graph_manifest(path, head)
    assert m.corpus == corpus and m.code_version == CODE_VERSION
    assert m.snapshot == Store.open(path).snapshot_id
    assert (read_head(path), read_units_head(path)) == HEADS[corpus]
    assert (m.tables_id, m.units_id) == HEADS[corpus]


@pytest.mark.parametrize("corpus", CORPORA)
def test_the_head_manifest_is_its_own_bytes(corpus):
    """Phase 6A changes no id (R1). Reads only, so not through `store_path`."""
    path = SCRATCH / corpus
    head = read_graph_head(path)
    if head is None:
        pytest.skip(f"no graph/HEAD at {path}")
    data = (path / "graph" / "builds" / head / "manifest.json").read_bytes()
    assert _manifest_bytes(load_graph_manifest(path, head)) == data


@pytest.mark.parametrize("corpus", CORPORA)
def test_counts_are_the_surveys(corpus):
    path = store_path(corpus)
    g = load(path, read_graph_head(path))
    assert dict(sorted(Counter(e.predicate for e in g.edges).items())) == EDGES[corpus]
    assert dict(sorted(Counter(n.kind for n in g.nodes.values()).items())) == NODES[corpus]


@pytest.mark.parametrize("corpus", CORPORA)
def test_every_contribution_keeps_its_evidence_home(corpus):
    """Task 4 carry: no node contribution has evidence outside its home document, and every
    edge's evidence documents are its shard's (the S1 build check)."""
    path = store_path(corpus)
    check = pg.check_build(path, read_graph_head(path))
    assert check["violations"] == 0 and check["by_kind"] == {}
    assert check["contributions"] >= len(load(path, read_graph_head(path)).nodes)


@pytest.mark.parametrize("corpus", CORPORA)
def test_every_document_of_a_view_has_a_document_node(corpus):
    """Task 9 carry: `view_key` keys on a view's document nodes, so every document a view admits
    has one: the full view and the view of one caller of each principal kind, with and without
    superseded documents."""
    path = store_path(corpus)
    head = read_graph_head(path)
    g = load(path, head)
    every = frozenset(Store.open(path).doc_ids())
    for superseded in (True, False):
        full = visible(g, None, as_of=None, include_superseded=superseded, known_at=None)
        assert view_docs(full) == every
    ctx = pg.graph_context(path)
    restricted = 0
    for caller in ("user:acme-0", "user:globex-3", "user:initech-5", "user:outsider"):
        docs = ctx.visible(caller)
        assert docs <= every
        restricted += docs != every
        for superseded in (True, False):
            v = visible(g, docs, as_of=None, include_superseded=superseded, known_at=None)
            assert view_docs(v) == docs
    assert restricted == 4


@pytest.mark.parametrize("corpus", CORPORA)
def test_a_fresh_process_rebuilds_the_same_graph_lint_and_communities(corpus, tmp_path):
    """T1: in a scratch copy without the store's graph (only the earlier builds of graph/HEAD's
    chain, its parent as graph/HEAD: a build's id names its parent and sequence number),
    `adr graph build` in a fresh process gives graph/HEAD's id and files byte for byte; `adr
    graph lint` there with every layer on (which computes the community caches) gives the store's
    lint report and community caches byte for byte; N1 holds in every view, and with the shipped
    switches too."""
    import shutil

    path = store_path(corpus)
    head = read_graph_head(path)
    chain = pg.graph_chain(path, head)
    copy = tmp_path / "copy"
    pg._copy_store(path, copy)
    for gid in chain[:-1]:
        shutil.copytree(path / "graph" / "builds" / gid, copy / "graph" / "builds" / gid)
    parent = chain[-2] if len(chain) > 1 else None
    if parent is not None:
        (copy / "graph" / "HEAD").write_text(parent + "\n", encoding="ascii")
    built = json.loads(adr("graph", "build", "--store", str(copy), "--json").stdout)
    assert built["graph_id"] == head and built["head"] == parent
    rel = Path("graph") / "builds" / head
    assert files(copy / rel) == files(path / rel)
    (copy / "graph" / "HEAD").write_text(head + "\n", encoding="ascii")
    # with every layer on (the tree as measured, its community caches computed), then with the
    # shipped switches (the tree as served)
    layers = tmp_path / "layers.json"
    report = adr_layers_on(layers, "graph", "lint", "--store", str(copy), "--json").stdout
    assert report == adr_layers_on(layers, "graph", "lint", "--store", str(path),
                                   "--json").stdout
    for text in (report, adr("graph", "lint", "--store", str(copy), "--json").stdout):
        lint = json.loads(text)
        assert lint["ok"] and len(lint["views"]) == 20
        for v in lint["views"]:
            assert v["graph"] == head and v["max_page_bytes"] <= INDEX_LIMIT
            assert v["max_level"] <= MAX_DEPTH and v["reachable"] == v["documents"]
            assert v["broken_links"] == v["hidden_titles"] == v["oversized"] == 0
    mine = files(copy / "graph" / "communities")
    assert mine and all(files(path / "graph" / "communities").get(k) == b
                        for k, b in mine.items())


@pytest.mark.parametrize("corpus", CORPORA)
def test_the_committed_facet_report_is_the_stores(corpus):
    """F1: `adr graph facets` on the store gives the committed report's entry; the facets the
    live tree's root groups by (read from the auditor's root page) are the committed `used`,
    and pass."""
    from adr_store.tools import Tools

    path = store_path(corpus)
    committed = json.loads((REPO / "results" / "phase5" / "facets.json")
                           .read_text(encoding="utf-8"))["corpora"][corpus]
    assert committed["graph"] == read_graph_head(path)
    got = json.loads(adr("graph", "facets", "--store", str(path), "--as", "user:auditor",
                         "--json").stdout)
    assert got == committed["report"]
    passing = {f["facet"] for f in got["facets"] if f["ok"]}
    root = Tools(path, acl=True, caller="user:auditor").browse("/")
    used = {c["name"].split("/", 1)[0] for c in root.children if c["kind"] == "group"}
    assert used and used == set(committed["used"]) and used <= passing


@pytest.mark.parametrize("corpus", ("gov", "research"))
def test_k0_on_the_draws(corpus):
    """K0 (§16.1, at least 98%) on the unphrased draws (`draw_items`, the `--draws` path the
    promotion gate reads): every item's fixed plan run on graph/HEAD, no model call. The
    committed total is the store's."""
    from adr_eval.golden import graph as gg
    from adr_eval.golden import graph_plans as gp
    from adr_store.tools import Tools

    path = store_path(corpus)
    got = gp.k0(Tools(path), gg.draw_items(corpus, Store.open(path)))
    committed = json.loads((REPO / "results" / "phase5" / "realdata.json")
                           .read_text(encoding="utf-8"))["corpora"][corpus]["K0_draws"]
    assert got["share"] >= 0.98
    assert {k: got[k] for k in ("n", "exact")} == {k: committed[k] for k in ("n", "exact")}


@pytest.mark.parametrize("corpus", ("gov", "research"))
def test_g_answerable_on_the_draws(corpus):
    """The committed G answerability (`adr-eval golden graph --answerable`, no model call) is
    the store's: the test draws run as the G graph arm's agent reads them (the compact
    rendering cut at the agent's window, pages through the cursor, a smaller limit when a page
    is cut), as the agent's caller with the ACL layer. Totals and per-template counts only."""
    from adr_eval import agent5
    from adr_eval.golden import graph as gg
    from adr_eval.golden import graph_plans as gp
    from adr_store.tools import Tools

    path = store_path(corpus)
    items = [i for i in gg.draw_items(corpus, Store.open(path)) if i.split == "test"]
    got = gp.answerable_totals(gp.answerable(Tools(path, acl=True, caller=agent5.CALLER), items))
    committed = json.loads((REPO / "results" / "phase5" / "realdata.json")
                           .read_text(encoding="utf-8"))["corpora"][corpus]["G_answerable"]
    assert {k: committed[k] for k in got} == got
    assert "answerable" not in committed and "uncapped" in committed["note"]
    assert committed["result_chars"] == agent5.RESULT_CHARS
