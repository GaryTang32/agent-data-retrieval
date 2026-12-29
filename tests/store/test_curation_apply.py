"""The merge gates' evaluation without the move, and `adr curate apply`: a decision set put in
force and taken back (Phase 6 spec §8; criteria A4, N1, R2 and R3)."""

from pathlib import Path

import pytest

from adr_eval.golden import graph as graph_golden
from adr_store.graph.gate import GraphGateResult, evaluate_graph, graph_gate
from adr_store.graph.model import GraphError
from adr_store.graph.overlay import read_graph_head
from adr_store.units.gate import UnitsGateResult, evaluate_units, units_gate
from adr_store.units.overlay import UnitsError, read_units_head
from tests.store import curation_fixtures as cx
from tests.store.test_curation_checks_a import tree
from tests.store.test_graph_gate import ONE_EACH_GOV, cases, full, without_cites
from tests.store.test_units_build import CASES, derived, fixture_hit

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy


@pytest.fixture
def path(gov_store_copy) -> Path:
    return gov_store_copy


# -- the gates' evaluation -------------------------------------------------------------------------

def test_units_evaluation_moves_nothing_and_decides_as_the_gate(path):
    head = read_units_head(path)
    worse = derived(path, head, "33 CFR 117.821(a)")
    before = tree(path)
    flips = evaluate_units(path, worse, head, CASES, 0, fixture_hit)
    assert flips == UnitsGateResult(False, worse, head, ["c2"], [], 3)
    assert evaluate_units(path, worse, head, CASES, 1, fixture_hit).promoted
    # against any build, or none, whatever HEAD is
    assert evaluate_units(path, head, worse, CASES, 0, fixture_hit).gains == ["c2"]
    assert evaluate_units(path, head, None, CASES, 0, fixture_hit) == UnitsGateResult(
        True, head, None, [], ["c1", "c2", "c3"], 3)
    assert tree(path) == before
    assert units_gate(path, worse, CASES, 0, fixture_hit) == flips


def test_units_evaluation_without_gold_must_be_asked_for(path):
    head = read_units_head(path)
    other = derived(path, head, "33 CFR 117.821(a)")
    with pytest.raises(UnitsError, match="empty case list"):
        evaluate_units(path, other, head, [], 0, fixture_hit)
    r = evaluate_units(path, other, head, [], 0, fixture_hit, no_gold=True)
    assert r.promoted and r.n == 0 and read_units_head(path) == head


def test_graph_evaluation_moves_nothing_and_decides_as_the_gate(path, monkeypatch):
    monkeypatch.setattr(graph_golden, "GOV_TEMPLATES", ONE_EACH_GOV)
    units, head = read_units_head(path), read_graph_head(path)
    gold, weak = cases(path), without_cites(path)
    before = tree(path)
    r = evaluate_graph(path, weak, head, gold, units_id=units)
    assert r.flips and r == GraphGateResult(False, r.flips, (), head, head)
    assert evaluate_graph(path, weak, head, gold, len(r.flips), units_id=units).promoted
    assert evaluate_graph(path, head, weak, gold, units_id=units).gains == r.flips
    assert evaluate_graph(path, weak, None, gold, units_id=units) == GraphGateResult(
        True, (), (), None, None)
    assert tree(path) == before
    assert graph_gate(path, weak, gold) == r


def test_graph_evaluation_asks_for_the_units_it_is_told(path):
    units, head = read_units_head(path), read_graph_head(path)
    other = derived(path, units, "33 CFR 117.821(a)")
    with pytest.raises(GraphError, match="is built on units"):
        evaluate_graph(path, full(path), head, [], units_id=other)
