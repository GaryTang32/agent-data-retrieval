"""The graph merge gate and `adr graph promote` (Phase 5 Task 11; spec §5.4, §13.3, criterion T6):
only the gate moves `graph/HEAD`; it runs each dev item's plan with the tools pinned to HEAD and
to the candidate and refuses a candidate that turns an exact item inexact. Fixture stores under
`tmp_path`; no model is called."""

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from adr_eval.golden import graph as graph_golden
from adr_eval.golden import graph_plans
from adr_eval.golden.graph import GOV_TEMPLATES, draw_items, write_items
from adr_store import cli
from adr_store.graph import overlay as graph_overlay
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.gate import NO_CASES, GraphCase, GraphGateResult, graph_gate
from adr_store.graph.incremental import edit_documents
from adr_store.graph.model import GraphError
from adr_store.graph.overlay import GRAPH_DIR, read_graph_head, write_graph
from adr_store.store import Store
from adr_store.units.overlay import read_units_head as units_head
from tests.store.graph_fixtures import GRAPH_FR_DOCS, make_bench_store, make_gov_store
from tests.store.units_fixtures import UNITS_GOV_CONFIG

ONE_EACH_GOV = dict.fromkeys(GOV_TEMPLATES, 1)
# the templates whose fixture answer needs `cites` edges: a graph without them answers these
# wrong (the fixture's exception_then_cites gold is its exceptions' sections alone)
CITES_TEMPLATES = {"cites_out", "cites_in", "asof_cites"}


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    """A gov store with units and tables promoted and no graph (copied per test)."""
    path = tmp_path_factory.mktemp("graph-gate") / "gov"
    make_gov_store(path)
    return path


@pytest.fixture
def store(base, tmp_path):
    path = tmp_path / "gov"
    shutil.copytree(base, path)
    return path


@pytest.fixture
def counts(monkeypatch):
    """Size the draw to the fixture store (the real counts need the real store)."""
    monkeypatch.setattr(graph_golden, "GOV_TEMPLATES", ONE_EACH_GOV)


def tree(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*"))
            if p.is_file()}


def changed(before: dict[str, bytes], after: dict[str, bytes]) -> set[str]:
    return {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}


def full(path: Path) -> str:
    """The store's graph, built by code, written as a candidate (HEAD does not move)."""
    return write_graph(path, build_graph(graph_inputs(path)), read_graph_head(path))[0]


def without_cites(path: Path, predicate: str = "cites", **change) -> str:
    """The store's graph with every `predicate` edge dropped (and `change` applied to the
    build), written as a candidate."""
    built = build_graph(graph_inputs(path))
    shards = {d: (ns, [e for e in es if e.predicate != predicate])
              for d, (ns, es) in built.shards.items()}
    cross = {k: [e for e in es if e.predicate != predicate] for k, es in built.cross.items()}
    built = dataclasses.replace(built, shards=shards, cross=cross, **change)
    return write_graph(path, built, read_graph_head(path))[0]


def cases(path: Path) -> list[GraphCase]:
    return [GraphCase(i.item_id, i) for i in draw_items("gov", Store.open(path))]


def test_flip_refused_and_head_unchanged(store, counts):                     # T6
    gold = cases(store)
    dev = {c.item_id for c in gold if c.item.split == "dev"}
    assert dev == {"gov-graph-002"}            # cites_out: the only dev item of the fixture draw
    assert gold[1].item.template == "cites_out"
    weak = without_cites(store)
    assert graph_gate(store, weak, gold).promoted              # first promotion: no comparison
    # the full graph answers the dev item the weak one cannot: a gain, promoted, and only
    # graph/HEAD changes (the plans' tool calls write no log line into the store)
    strong = full(store)
    before = tree(store)
    r = graph_gate(store, strong, gold)
    assert r == GraphGateResult(promoted=True, flips=(), gains=("gov-graph-002",),
                                head_before=weak, head_after=strong)
    assert changed(before, tree(store)) == {f"{GRAPH_DIR}/HEAD"}
    assert read_graph_head(store) == strong
    # the weak graph again as a candidate: a flip, refused, nothing written
    before = tree(store)
    r = graph_gate(store, weak, gold)
    assert r == GraphGateResult(promoted=False, flips=("gov-graph-002",), gains=(),
                                head_before=strong, head_after=strong)
    assert tree(store) == before and read_graph_head(store) == strong
    # test-split items are not gated: every cites item made dev flips too
    all_dev = [GraphCase(c.item_id, c.item.model_copy(update={"split": "dev"})) for c in gold]
    r = graph_gate(store, weak, all_dev)
    assert not r.promoted and r.head_after == strong
    assert r.flips == tuple(sorted(c.item_id for c in gold
                                   if c.item.template in CITES_TEMPLATES))
    # at most max_flips flips: promoted
    r = graph_gate(store, weak, gold, max_flips=1)
    assert r.promoted and r.flips == ("gov-graph-002",) and read_graph_head(store) == weak


def test_first_promotion(store, counts):
    cand = full(store)
    before = tree(store)
    r = graph_gate(store, cand, cases(store))
    assert r == GraphGateResult(promoted=True, flips=(), gains=(), head_before=None,
                                head_after=cand)
    assert changed(before, tree(store)) == {f"{GRAPH_DIR}/HEAD"}
    assert (store / GRAPH_DIR / "HEAD").read_text() == f"{cand}\n"
    assert not list((store / GRAPH_DIR).glob("*.tmp*"))
    # a first promotion runs no plan: an empty case list is enough
    other = tmp = store.parent / "again"
    shutil.copytree(store, tmp)
    (other / GRAPH_DIR / "HEAD").unlink()
    assert graph_gate(other, cand, []).promoted and read_graph_head(other) == cand
    # the candidate that is HEAD: a no-op success, nothing written
    before = tree(store)
    r = graph_gate(store, cand, cases(store))
    assert r == GraphGateResult(promoted=True, flips=(), gains=(), head_before=cand,
                                head_after=cand)
    assert tree(store) == before


def test_candidate_of_other_units_refused(store, counts):
    head = full(store)
    assert graph_gate(store, head, []).promoted
    other = without_cites(store, units_id="ab" * 32)
    before = tree(store)
    with pytest.raises(GraphError, match="units"):
        graph_gate(store, other, cases(store))
    assert tree(store) == before and read_graph_head(store) == head


def _boom(tools, item):
    raise AssertionError("a plan ran")


@pytest.mark.parametrize("what", ["snapshot", "code_version", "missing", "damaged",
                                  "broken_head", "empty"])
def test_refusals_before_any_plan_runs(store, counts, monkeypatch, what):
    gold = cases(store)
    head = full(store)
    assert graph_gate(store, head, []).promoted
    if what == "snapshot":
        cand = without_cites(store, snapshot="cd" * 32)
    elif what == "code_version":
        cand = without_cites(store, code_version="graph-0.0")
    elif what == "missing":
        cand = "ef" * 32
    else:
        cand = without_cites(store)
    if what == "damaged":
        m = graph_overlay.load_graph_manifest(store, cand)
        shard = next(iter(m.shards.values())).path
        (store / GRAPH_DIR / "builds" / cand / shard).write_bytes(b"{}\n")
    if what == "broken_head":
        (store / GRAPH_DIR / "HEAD").write_text("01" * 32 + "\n")
    if what == "empty":
        gold = [c for c in gold if c.item.split == "test"]
    monkeypatch.setattr(graph_plans, "execute_plan", _boom)
    before = tree(store)
    with pytest.raises(GraphError):
        graph_gate(store, cand, gold)
    assert tree(store) == before


def promote(capsys, store: Path, cand: str, *args: str) -> tuple[int, str, str]:
    code = cli.main(["graph", "promote", "--store", str(store), "--candidate", cand, *args])
    out, err = capsys.readouterr()
    return code, out, err


def test_promote_with_draws_before_phrasing(store, counts, capsys, tmp_path):
    drawn = draw_items("gov", Store.open(store))
    assert all(i.question is None for i in drawn)              # unphrased: before Task 15
    strong = full(store)
    code, out, err = promote(capsys, store, strong, "--draws")
    assert code == 0, err
    assert f"promoted: {strong[:12]} is graph/HEAD (was none)" in out
    assert "first promotion" in out
    weak = without_cites(store)
    code, out, err = promote(capsys, store, weak, "--draws")
    assert code == cli.EXIT_CONFORMANCE, err
    assert f"refused: graph/HEAD stays {strong[:12]}" in out
    assert "1 flip(s) of 1 dev case(s) (at most 0), 0 gain(s)" in out
    assert "  flips: gov-graph-002" in out
    assert read_graph_head(store) == strong
    # the same drawn items from a file (`--gold`), a flip allowed: promoted; JSON result
    write_items(tmp_path / "set", drawn, [])
    code, out, err = promote(capsys, store, weak, "--gold", str(tmp_path / "set"),
                             "--max-flips", "1", "--json")
    assert code == 0, err
    assert json.loads(out) == {"promoted": True, "flips": ["gov-graph-002"], "gains": [],
                               "head_before": strong, "head_after": weak, "note": None}
    code, out, err = promote(capsys, store, weak, "--draws")
    assert code == 0 and f"already HEAD: {weak[:12]}" in out
    # refusals are errors (exit 2) and leave HEAD alone
    code, out, err = promote(capsys, store, "ef" * 32, "--draws")
    assert code == cli.EXIT_LOAD_OR_STORE and "error:" in err and read_graph_head(store) == weak
    research = [i.model_copy(update={"corpus": "research"}) for i in drawn]
    write_items(tmp_path / "research", research, [])
    code, out, err = promote(capsys, store, strong, "--gold", str(tmp_path / "research"))
    assert code == cli.EXIT_LOAD_OR_STORE and "research" in err and read_graph_head(store) == weak


# -- a corpus with no graph golden set (bench) -------------------------------------------------


@pytest.fixture(scope="module")
def bench_base(tmp_path_factory):
    path = tmp_path_factory.mktemp("graph-gate") / "bench"
    make_bench_store(path)
    return path


def test_bench_promotes_on_build_checks_only(bench_base, tmp_path, capsys):
    store = tmp_path / "bench"
    shutil.copytree(bench_base, store)
    first = full(store)
    assert graph_gate(store, first, []) == GraphGateResult(True, (), (), None, first)
    # a changed candidate: no golden set to run, promoted on the build checks alone
    built = build_graph(graph_inputs(store))
    predicate = min(e.predicate for _, es in built.shards.values() for e in es)
    changed_id = without_cites(store, predicate)
    assert changed_id != first
    before = tree(store)
    r = graph_gate(store, changed_id, [])
    assert r == GraphGateResult(True, (), (), first, changed_id, NO_CASES)
    assert NO_CASES == "no gate cases: promoted on build checks only"
    assert changed(before, tree(store)) == {f"{GRAPH_DIR}/HEAD"}
    # the build checks still apply
    other = without_cites(store, predicate, units_id="ab" * 32)
    with pytest.raises(GraphError, match="units"):
        graph_gate(store, other, [])
    assert read_graph_head(store) == changed_id
    # the CLI, with neither --gold nor --draws (bench has no draw)
    code, out, err = promote(capsys, store, first)
    assert code == 0, err
    assert f"promoted: {first[:12]} is graph/HEAD (was {changed_id[:12]}); {NO_CASES}" in out
    code, out, err = promote(capsys, store, changed_id, "--draws")
    assert code == cli.EXIT_LOAD_OR_STORE and "cannot draw graph items of bench" in err
    assert read_graph_head(store) == first


def test_gov_with_no_case_refused(store):
    head = full(store)
    assert graph_gate(store, head, []).promoted                 # a first promotion needs none
    weak = without_cites(store)
    before = tree(store)
    with pytest.raises(GraphError, match="no dev case"):
        graph_gate(store, weak, [])
    assert tree(store) == before and read_graph_head(store) == head


# -- a stale graph/HEAD (built on an older snapshot and units) ---------------------------------


@pytest.fixture(scope="module")
def stale_base(base, tmp_path_factory):
    """The gov store with its graph promoted (G1), then one FR document edited: a new snapshot
    with its tables, units and index rebuilt and promoted, so graph/HEAD names a graph of the
    older snapshot and units, which still exist. (path, G1)."""
    path = tmp_path_factory.mktemp("graph-gate") / "stale"
    shutil.copytree(base, path)
    old = full(path)
    assert graph_gate(path, old, []).promoted
    edit_documents(path, [GRAPH_FR_DOCS[0][0].doc_id], gov_config=UNITS_GOV_CONFIG)
    return path, old


@pytest.fixture
def stale(stale_base, tmp_path):
    base_path, old = stale_base
    path = tmp_path / "stale"
    shutil.copytree(base_path, path)
    return path, old


def test_stale_readable_head_compares_and_promotes(stale, counts):
    store, old = stale
    m = graph_overlay.load_graph_manifest(store, old)
    assert m.snapshot != Store.open(store).snapshot_id
    assert m.units_id != units_head(store) and read_graph_head(store) == old
    gold = cases(store)
    # HEAD is read at its own snapshot and units: its exact dev item flips on the weak graph
    weak = without_cites(store)
    before = tree(store)
    r = graph_gate(store, weak, gold)
    assert r == GraphGateResult(False, ("gov-graph-002",), (), old, old)
    assert tree(store) == before
    strong = full(store)
    before = tree(store)
    r = graph_gate(store, strong, gold)
    assert r == GraphGateResult(True, (), (), old, strong)
    assert changed(before, tree(store)) == {f"{GRAPH_DIR}/HEAD"}


@pytest.mark.parametrize("gone", ["snapshot", "units"])
def test_unreadable_head_refused(stale, counts, monkeypatch, gone):
    store, old = stale
    gold = cases(store)
    strong = full(store)
    m = graph_overlay.load_graph_manifest(store, old)
    if gone == "snapshot":
        (store / "snapshots" / f"{m.snapshot}.json").unlink()
    else:
        (store / "units" / m.snapshot / f"units-{m.units_id[:16]}.json").unlink()
    monkeypatch.setattr(graph_plans, "execute_plan", _boom)
    before = tree(store)
    with pytest.raises(GraphError, match="cannot be pinned"):
        graph_gate(store, strong, gold)
    assert tree(store) == before
    assert (store / GRAPH_DIR / "HEAD").read_text() == f"{old}\n"
