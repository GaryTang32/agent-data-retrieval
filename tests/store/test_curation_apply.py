"""The merge gates' evaluation without the move, and `adr curate apply`: a decision set put in
force and taken back (Phase 6 spec §8; criteria A4, A5, N1, R2 and R3). The stores are the audited
fixtures, copied per test; no model is called."""

import json
import re
import shutil
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from adr_eval import phase6
from adr_eval.golden import graph as graph_golden
from adr_eval.models import GoldenItem, write_items
from adr_store import acl, cli, handles, tools
from adr_store.curation import apply as ca
from adr_store.curation import decide as cd
from adr_store.curation import gaps as cg
from adr_store.curation import state as st
from adr_store.curation import transform as tr
from adr_store.curation.apply import ApplyResult, apply_set
from adr_store.curation.audit import caller_of
from adr_store.curation.checks.parts import stale_parts
from adr_store.curation.model import DecisionSet, Proposal, curation_id, proposal_id, set_of
from adr_store.curation.proposals import propose
from adr_store.curation.shape import CurationError
from adr_store.curation.state import Base, CurationStateError, Ids, read_base, serving
from adr_store.graph import gate as graph_gate_mod
from adr_store.graph.gate import GraphGateResult, evaluate_graph, graph_gate
from adr_store.graph.model import GraphError
from adr_store.graph.overlay import load_graph_manifest, read_graph_head
from adr_store.store import Store, StoreError
from adr_store.units import gate as units_gate_mod
from adr_store.units import index as ui
from adr_store.units.build import build_units
from adr_store.units.envelope import is_retired
from adr_store.units.gate import UnitsGateResult, evaluate_units, units_gate
from adr_store.units.overlay import (
    UnitsError,
    load_units,
    load_units_manifest,
    read_units_head,
)
from tests.store import curation_fixtures as cx
from tests.store import test_curation_checks_b as tb
from tests.store import test_curation_proposals as tp
from tests.store import test_curation_transform as tt
from tests.store import units_fixtures as uf
from tests.store.tables_fixtures import fr_doc
from tests.store.test_curation_audit import ANN, STEWARD, set_stewards, sync
from tests.store.test_curation_checks_a import tree
from tests.store.test_curation_state import Stop, stop_before
from tests.store.test_graph_gate import ONE_EACH_GOV, cases, full, without_cites
from tests.store.test_retrieval import fake_cache
from tests.store.test_units_build import CASES, derived, fixture_hit

audited_stores, gov_store, valid = cx.audited_stores, cx.gov_store, tp.valid
store_copy, gov_store_copy, procedures = cx.store_copy, cx.gov_store_copy, tb.procedures
TODAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 12, 30, tzinfo=UTC)
APPLY = "adr curate apply"
# the writes of a move of all four files, in order (`test_a_move_has_the_seven_steps...`)
STEPS = range(7)


@pytest.fixture(autouse=True)
def _no_fsync(monkeypatch):
    monkeypatch.setattr(st.os, "fsync", lambda fd: None)


@pytest.fixture
def path(gov_store_copy) -> Path:
    return gov_store_copy


@pytest.fixture
def gov_graph_store(path) -> Path:
    """A gov store with units and graph in use, that everyone sees whole, with one steward."""
    sync(path)
    set_stewards(path, STEWARD)
    return path


@pytest.fixture(scope="module")
def graph_cases(audited_stores):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(graph_golden, "GOV_TEMPLATES", ONE_EACH_GOV)
        drawn = cases(audited_stores("gov").path)
    assert any(c.item.split == "dev" for c in drawn)
    return drawn


def live_hit(store_path, units_id, case) -> bool:
    """A case is a hit when a unit that no decision retired has its canonical ref."""
    m = load_units_manifest(store_path, units_id)
    type_ = "rule_card" if case.kind == "rule" else "procedure"
    return case.payload["ref"] in {u.canonical_ref for u in load_units(store_path, m, type_)
                                   if not is_retired(u)}


@pytest.fixture
def applied(graph_cases):
    """`applied(path, **changes)`: `apply_set` with gold cases of the fixtures."""
    def run(path, **changes) -> ApplyResult:
        return apply_set(path, **{"unit_cases": CASES, "unit_hit": live_hit,
                                  "graph_cases": graph_cases,
                                  "retrieval": lambda base, cand, ended: []} | changes)
    return run


def approve(path: Path, *proposals: Proposal) -> list[str]:
    return [tp.approve(path, p) for p in proposals]


def withdraw(path: Path, *pids: str) -> None:
    for pid in pids:
        cd.decide(path, caller_of(path, STEWARD), pid, "withdraw", "no", NOW)


def heads(path: Path) -> dict[str, bytes | None]:
    """What a move changes, and a pin."""
    files = [path / d / "HEAD" for d in ("units", "graph", "curation", "tables", ".")] + [
        path / "curation" / n for n in ("base.json", "journal.json", "MOVE")] + list(
        (path / "units-index").glob("*/tuning-*"))
    return {str(f.relative_to(path)): f.read_bytes() if f.exists() else None for f in files}


def as_auditor(path: Path) -> tools.Tools:
    return tools.Tools(path, acl=True, caller="user:auditor")


def gold_card(path: Path, ref: str = "33 CFR 117.821(a)"):
    m = load_units_manifest(path, read_units_head(path))
    return [u for u in load_units(path, m, "rule_card") if u.canonical_ref == ref]


def _retires(unit) -> Proposal:
    return tp.proposal("retire", {"unit_id": unit.unit_id}, {}, reason="said twice")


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


# -- a move that says what it starts from ----------------------------------------------------------

@pytest.mark.parametrize("name", ["units/HEAD", "graph/HEAD", "curation/HEAD",
                                  "curation/base.json", "HEAD", "tables/HEAD", "curation/MOVE"])
def test_a_move_from_another_state_than_it_was_prepared_for_is_refused(name, path):
    old, new = tb.curated(path)
    start = st.start(path)
    assert start.ids == new and start.damaged == () and not start.unfinished
    file = path / name
    file.write_bytes(file.read_bytes().replace(b"\n", b" \n"))
    before = tree(path)
    with pytest.raises(CurationStateError, match=f"{re.escape(name)} changed.*run .* again"):
        st.move(path, old, None, start=start)
    assert tree(path) == before
    st.move(path, old, None, start=st.start(path))
    assert serving(path) == old


def test_the_manifests_are_checked_under_the_lock(path, monkeypatch):
    old, new = tb.curated(path)
    real = st.writing

    def gone_meanwhile(store_path, *a):
        (path / "units" / Store.open(path).snapshot_id / f"units-{old.units[:16]}.json").unlink()
        return real(store_path, *a)

    monkeypatch.setattr(st, "writing", gone_meanwhile)
    with pytest.raises(CurationStateError, match="missing or altered manifest: units"):
        st.move(path, old, None)
    assert serving(path) == new


# -- the gates of a store with curation/ -----------------------------------------------------------

def _worse(path: Path) -> str:
    return derived(path, read_units_head(path), "33 CFR 117.901(b)")


def test_gates_of_a_store_without_curation_make_nothing_of_it(path):
    units = _worse(path)
    assert units_gate(path, units, CASES, 0, fixture_hit).promoted
    (path / "graph" / "HEAD").unlink()
    assert graph_gate(path, full(path), []).promoted
    assert not (path / "curation").exists()


def test_gates_of_a_store_with_curation_move_by_a_joint_move(gov_graph_store, monkeypatch, valid):
    path = gov_graph_store
    propose(path, caller_of(path, ANN), valid["add_alias"])
    monkeypatch.setattr(units_gate_mod, "_set_units_head", None)
    monkeypatch.setattr(graph_gate_mod, "_set_graph_head", None)
    units = _worse(path)
    assert units_gate(path, units, CASES, 0, fixture_hit).promoted
    token = (path / "curation" / "MOVE").read_bytes()
    (path / "graph" / "HEAD").unlink()
    graph = full(path)
    assert graph_gate(path, graph, []) == GraphGateResult(True, (), (), None, graph)
    assert (path / "curation" / "MOVE").read_bytes() != token
    assert serving(path) == Ids(None, units, graph) and read_base(path) is None


def test_a_gate_whose_store_changed_while_it_evaluated_moves_nothing(gov_graph_store, valid):
    path = gov_graph_store
    propose(path, caller_of(path, ANN), valid["add_alias"])
    units, head = _worse(path), read_units_head(path)

    def meanwhile(*a):
        (path / "graph" / "HEAD").unlink(missing_ok=True)
        return True

    with pytest.raises(CurationStateError, match="graph/HEAD changed"):
        units_gate(path, units, CASES, 0, meanwhile)
    assert read_units_head(path) == head


def test_a_units_gate_does_not_ask_for_a_graph_that_is_damaged(gov_graph_store, valid):
    """`adr audit` says to repair the units first."""
    path = gov_graph_store
    propose(path, caller_of(path, ANN), valid["add_alias"])
    head = path / "graph" / "HEAD"
    head.unlink()
    head.mkdir()
    units = _worse(path)
    assert units_gate(path, units, CASES, 0, fixture_hit).promoted
    assert read_units_head(path) == units and head.is_dir()


# -- applying --------------------------------------------------------------------------------------

def test_apply_moves_all_three_heads_and_tools_show_the_change(gov_graph_store, applied, valid):
    path, old = gov_graph_store, serving(gov_graph_store)
    p = valid["add_alias"]
    assert as_auditor(path).define("strong signal").senses == []
    approve(path, p)
    r = applied(path)
    assert r.moved and r.before == old and r.after == serving(path)
    assert (r.unit_flips, r.graph_flips, r.retrieval_lost, r.orphans) == ((), (), (), ())
    assert r.after.curation == curation_id(DecisionSet(format_version="0.1", proposals=[p]))
    assert None not in (r.after.units, r.after.graph)
    assert not {r.after.units, r.after.graph} & {old.units, old.graph}
    assert read_base(path) == Base(Store.open(path).snapshot_id, old.units, old.graph)
    units, graph = load_units_manifest(path, r.after.units), load_graph_manifest(
        path, r.after.graph)
    assert (units.curation.id, units.curation.base) == (r.after.curation, old.units)
    assert (graph.curation.id, graph.curation.base) == (r.after.curation, old.graph)
    assert (graph.units_id, graph.parent) == (r.after.units, old.graph)
    sense, = as_auditor(path).define("strong signal").senses
    assert sense.unit_id == p.target["unit_id"] and sense.curated
    assert stale_parts(path) == []
    # the same decisions again: nothing to do
    before = tree(path)
    again = applied(path)
    assert not again.moved and again.before == again.after == r.after
    assert any("already in force" in n for n in again.notes) and tree(path) == before


def test_apply_that_flips_a_case_moves_nothing(gov_graph_store, applied):
    path = gov_graph_store
    approve(path, *map(_retires, gold_card(path)))
    before = heads(path)
    r = applied(path)
    assert not r.moved and r.unit_flips == ("c2",) and heads(path) == before
    assert r.before == serving(path) != r.after and r.after.curation is not None


def test_apply_that_flips_a_graph_case_moves_nothing(gov_graph_store, applied, graph_cases,
                                                     monkeypatch):
    path = gov_graph_store
    approve(path, *map(_retires, gold_card(path, "33 CFR 117.901(b)")))
    before, dev = heads(path), next(c.item_id for c in graph_cases if c.item.split == "dev")
    real = graph_gate_mod._exact
    old = serving(path).graph
    monkeypatch.setattr(graph_gate_mod, "_exact", lambda t, item: (
        t._gate_handle["graph"] == old if item.item_id == dev else real(t, item)))
    r = applied(path)
    assert not r.moved and r.graph_flips == (dev,) and heads(path) == before


def test_apply_that_loses_an_items_evidence_moves_nothing(gov_graph_store, applied, valid):
    path = gov_graph_store
    approve(path, valid["add_alias"], valid["set_end"])
    before, asked = heads(path), []

    def retrieval(base, cand, ended):
        for h in (base, cand):
            handles.resolve(path, h)            # each names one whole store
        asked.append((base.curation, cand.curation, ended))
        return ["v02-7"] if not ended else ["v02-7", "v02-9"][:1]

    r = applied(path, retrieval=retrieval)
    assert not r.moved and r.retrieval_lost == ("v02-7",) and heads(path) == before
    assert (None, r.after.curation, frozenset({cx.DOC_OPEN})) in asked


def test_a_set_of_waivers_alone_is_applied(gov_graph_store, applied, valid):
    path = gov_graph_store
    approve(path, valid["waive"])
    r = applied(path)
    assert r.moved and r.orphans == () and serving(path).curation == r.after.curation


def test_withdrawing_everything_restores_the_exact_original_ids(gov_graph_store, applied, valid):
    """R2: the bytes of every HEAD, and no other file but the history of decisions and what is
    addressed by its content."""
    path, old = gov_graph_store, serving(gov_graph_store)
    before = tree(path)
    pids = approve(path, *(valid[k] for k in ("add_alias", "set_end", "retire", "add_unit")))
    r = applied(path)
    assert r.moved and serving(path) != old
    withdraw(path, *pids)
    kept = tree(path)
    r = applied(path, unit_cases=(), graph_cases=(), retrieval=None)
    assert r.moved and r.after == old == serving(path)
    after = tree(path)
    assert {k: after.get(k) for k in before} == before
    new = {k for k in after.keys() - before.keys()}
    assert "curation/HEAD" not in after and "curation/base.json" not in after
    assert "curation/journal.json" not in after
    assert {k.split("/")[1] for k in new if k.startswith("curation/")} == {
        "MOVE", "lock", "decisions.lock", "decisions.jsonl", "proposals", "sets", "reports"}
    # nothing was built for it
    assert after.keys() - {"curation/MOVE"} == kept.keys() - {
        "curation/MOVE", "curation/HEAD", "curation/base.json"}
    assert stale_parts(path) == []
    # and again: nothing to do
    r = applied(path)
    assert not r.moved and r.before == r.after == old and tree(path) == after


def test_nothing_approved_makes_nothing(path, applied):
    before = tree(path)
    r = applied(path)
    assert not r.moved and r.notes and tree(path) == before and not (path / "curation").exists()


def test_withdrawing_one_equals_applying_the_rest_from_the_base(gov_graph_store, applied, valid,
                                                                tmp_path):
    path, other = gov_graph_store, tmp_path / "other"
    shutil.copytree(path, other)
    rest = [valid[k] for k in ("add_alias", "set_end")]
    pids = approve(path, *rest, valid["retire"])
    assert applied(path).moved
    withdraw(path, pids[-1])
    r = applied(path)
    approve(other, *rest)
    fresh = applied(other)
    assert r.moved and r.after == fresh.after
    assert read_base(path) == read_base(other)


def test_two_fresh_builds_with_the_set_are_identical(tmp_path, applied, audited_stores, valid):
    """R2: from the same documents and decisions, each store made on its own."""
    trees = []
    for name in ("one", "two"):
        path = cx.make_audited(tmp_path / name / "gov").path
        sync(path)
        set_stewards(path, STEWARD)
        approve(path, *(valid[k] for k in ("set_end", "resolve_ref", "add_alias", "retire",
                                           "confirm_field", "review", "add_unit")))
        r = applied(path)
        assert r.moved and r.orphans == ()
        files = tree(path)
        trees.append((r.after, {k: v for k, v in files.items() if k.split("/")[0] in (
            "units", "graph", "applicability", "curation") and k not in (
            "curation/MOVE", "curation/decisions.jsonl")}))
    assert trees[0] == trees[1] and len(trees[0][1]) > 30


@pytest.mark.parametrize("direction", ["apply", "withdraw"])
@pytest.mark.parametrize("stop_after", STEPS)
def test_stop_at_each_step_of_apply(stop_after, direction, gov_graph_store, applied, valid):
    """R3: every read during the move and after the stop is of one whole set of ids."""
    path, old = gov_graph_store, serving(gov_graph_store)
    pids = approve(path, valid["add_alias"])
    if direction == "withdraw":
        assert applied(path).moved
        old = serving(path)
        withdraw(path, *pids)
    seen = []

    def read():
        res = as_auditor(path).define("strong signal")
        h = handles.resolve(path, res.handle).handle
        seen.append((Ids(h.curation, h.units, h.graph), len(res.senses)))

    with pytest.MonkeyPatch.context() as m:
        done = stop_before(m, stop_after)
        stopping = st.write_atomic
        m.setattr(st, "write_atomic", lambda *a: (read(), stopping(*a))[1])
        with pytest.raises(Stop):
            applied(path)
    assert len(done) == stop_after
    read()
    assert set(seen) == {(old, int(direction == "withdraw"))} and serving(path) == old
    r = applied(path)
    assert serving(path) == r.after != old
    assert r.moved == (stop_after == 0)         # else the stopped move was finished first
    assert any("finished" in n for n in r.notes) == (stop_after > 0)
    seen.clear()
    read()
    assert seen == [(r.after, int(direction == "apply"))] and stale_parts(path) == []


def test_a_decision_withdrawn_during_the_apply_stops_it(gov_graph_store, applied, valid):
    path = gov_graph_store
    pid, _ = approve(path, valid["add_alias"], valid["set_end"])
    before = heads(path)

    def meanwhile(*a):
        if tp.statuses(path)[pid] == "approved":
            withdraw(path, pid)
        return []

    with pytest.raises(CurationError, match="decisions changed.*again"):
        applied(path, retrieval=meanwhile)
    assert heads(path) == before
    assert applied(path).moved


@pytest.mark.parametrize("name", ["units/HEAD", "graph/HEAD", "tables/HEAD", "HEAD"])
def test_a_store_that_changed_during_the_apply_stops_it(name, gov_graph_store, applied, valid):
    path = gov_graph_store
    approve(path, valid["add_alias"])
    file = path / name

    def meanwhile(*a):
        file.write_bytes(file.read_bytes().strip())
        return []

    with pytest.raises(CurationStateError, match=f"{name} changed"):
        applied(path, retrieval=meanwhile)
    assert not (path / "curation" / "HEAD").exists()


def test_dry_run_moves_nothing(gov_graph_store, applied, valid, monkeypatch):
    path = gov_graph_store
    tuned = {**ui.default_tuning("gov")}
    tuned["weights"] = {t: {**w, "title": 2} for t, w in tuned["weights"].items()}
    ui.write_tuning("gov", tuned)
    units_gate_mod.pin_promoted(path, read_units_head(path))
    approve(path, valid["add_alias"])
    before, pins = tree(path), []

    def pinned(store_path, units_id, case):
        pins.append(handles.current_unit_index(path, units_id))
        return live_hit(store_path, units_id, case)

    r = applied(path, dry_run=True, unit_hit=pinned)
    after = tree(path)
    assert not r.moved and r.after.curation is not None and r.before == serving(path)
    assert set(pins) == {ui.tuning_id(tuned)}           # each build is asked with its values
    assert {k: after.get(k) for k in before} == before
    assert {k.split("/")[0] for k in after.keys() - before.keys()} == {
        "units", "graph", "curation"}
    assert {k.split("/")[1] for k in after.keys() - before.keys()
            if k.startswith("curation")} == {"sets", "reports"}
    assert any("dry run" in n and "files" in n and "written" in n for n in r.notes)
    # neither does a refusal leave a pin
    assert applied(path, retrieval=lambda *a: ["x"]).retrieval_lost == ("x",)
    assert set(tree(path)) == set(after)
    assert applied(path).after == r.after == serving(path)
    pin = ui.pin_path(path, r.after.units, ui.tuning_id(tuned))
    assert pin.read_bytes() == ui.pin_path(path, r.before.units, ui.tuning_id(tuned)).read_bytes()


def test_a_dry_run_does_not_settle_a_stopped_move(gov_graph_store, applied, valid):
    path = gov_graph_store
    approve(path, valid["add_alias"])
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, 3)
        with pytest.raises(Stop):
            applied(path)
    before = tree(path)
    with pytest.raises(CurationError, match="stopped"):
        applied(path, dry_run=True)
    assert tree(path) == before


def test_dense_vectors_need_the_encoder_and_the_values_are_not_tuned_again(
        gov_graph_store, applied, valid, tmp_path, monkeypatch):
    path = gov_graph_store
    tuned = {**ui.default_tuning("gov"), "w": 0.5}
    ui.write_tuning("gov", tuned)
    emb = fake_cache(tmp_path / "emb")
    monkeypatch.setattr(tools, "make_embedding_cache", lambda *a, **kw: emb)
    base, tid = read_units_head(path), ui.tuning_id(tuned)
    units_gate_mod.pin_promoted(path, base, emb)
    approve(path, valid["add_unit"])
    before = tree(path)
    with pytest.raises(CurationError, match="embedding"):
        applied(path)
    assert tree(path) == before                 # refused before anything was built
    embedded = len(emb.model().passage.calls)
    r = applied(path, emb=emb)
    assert r.moved and ui.pin_path(path, r.after.units, tid).read_bytes() == ui.pin_path(
        path, base, tid).read_bytes()
    new = [t for c in emb.model().passage.calls[embedded:] for t in c]
    assert len(new) == 1                        # the added unit; the others are not embedded again
    assert as_auditor(path).define("strong signal").senses


def test_a_base_that_the_unit_tools_cannot_serve_is_refused(gov_graph_store, applied, valid):
    path = gov_graph_store
    tuned = {**ui.default_tuning("gov")}
    tuned["weights"] = {t: {**w, "title": 2} for t, w in tuned["weights"].items()}
    ui.write_tuning("gov", tuned)
    approve(path, valid["add_alias"])
    before = tree(path)
    with pytest.raises(CurationError, match="adr units pin"):
        applied(path)
    assert tree(path) == before


def test_a_tuning_is_pinned_for_the_base_of_curated_units_too(gov_graph_store, applied, valid,
                                                              capsys):
    """Else neither an apply nor a withdrawal could go back to it."""
    path = gov_graph_store
    approve(path, valid["add_alias"])
    new = applied(path).after
    tuned = {**ui.default_tuning("gov")}
    tuned["weights"] = {t: {**w, "title": 2} for t, w in tuned["weights"].items()}
    ui.write_tuning("gov", tuned)
    assert adr(capsys, "units", "pin", "--store", path)[0] == 0
    for units in (new.units, read_base(path).units):
        assert handles.current_unit_index(path, units) == ui.tuning_id(tuned)
    assert not applied(path).moved          # in force, and nothing refused


# -- gold ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("missing", ["unit_cases", "graph_cases", "retrieval"])
def test_apply_without_gold_is_refused_for_gov(missing, gov_graph_store, applied, valid):
    path = gov_graph_store
    approve(path, valid["add_alias"])
    before = tree(path)
    said = {"unit_cases": "--units-gold", "graph_cases": "--graph-gold", "retrieval": "--golden"}
    with pytest.raises(CurationError, match=said[missing]):
        applied(path, **{missing: None if missing == "retrieval" else ()})
    assert tree(path) == before


def _alias_of(path: Path) -> Proposal:
    m = load_units_manifest(path, read_units_head(path))
    concept, words = next((u, w) for u in load_units(path, m, "concept") if u.body["definition"]
                          and (w := re.findall(r"\b[a-z]{5,}\b", u.body["definition"]["text"])))
    span = tp.span_of(Store.open(path), concept.doc_id, concept.body["definition"]["text"])
    word = max(words, key=len)
    return tp.proposal("add_alias", {"unit_id": concept.unit_id}, {"label": word}, [span])


@pytest.mark.parametrize("corpus", ["research", "bench"])
def test_what_has_no_gold_is_applied_on_build_checks_and_noted(corpus, store_copy, applied):
    path = store_copy(corpus)
    sync(path)
    set_stewards(path, STEWARD)
    approve(path, _alias_of(path))
    gold = {"unit_cases": (), "graph_cases": (), "retrieval": None}
    other = {"research": "--graph-gold", "bench": "--units-gold"}[corpus]
    with pytest.raises(CurationError, match=other):
        applied(path, **gold)
    if corpus == "research":
        tb.gold_of(path, corpus, "graph")
        items = graph_golden.load_items(graph_golden.graph_dir(corpus) / "items.jsonl")
        gold["graph_cases"] = [graph_gate_mod.GraphCase(i.item_id, i) for i in items]
    else:
        gold["unit_cases"] = [units_gate_mod.UnitCase("p", "procedure", {"ref": "none"})]
    r = applied(path, **gold)
    part = {"research": "units", "bench": "graph"}[corpus]
    assert r.moved and [n for n in r.notes if "build checks" in n and part in n]


# -- A4: the retrieval check -----------------------------------------------------------------------

def _dev_item(path: Path, id_: str, doc_id: str, quote: str, question: str, **kw) -> GoldenItem:
    span = tp.span_of(Store.open(path), doc_id, quote)
    return GoldenItem.model_validate({
        "id": id_, "corpus": "gov", "snapshot": "0" * 64, "qtype": "factoid",
        "question": question, "as_of": None, "answer": {"kind": "text", "value": "x"},
        "evidence": [{"doc_id": doc_id, "char_start": span.start, "char_end": span.end,
                      "quote": quote}],
        "gold_query": {"store": "raw", "op": "lookup"}, "rarity": None, "split": "dev",
        "provenance": {"model": "m", "prompt_hash": "h", "seed": 1,
                       "created": "2026-01-01T00:00:00Z"},
        "checks": {}, "status": "auto_verified", **kw})


@pytest.fixture
def golden(gov_graph_store, tmp_path) -> Path:
    """Two dev items: the text of the document that `set_end` ends, and one of another; one of the
    test split and one rejected, which are not asked."""
    open_ = (cx.DOC_OPEN, "until the works are", "safety zone rule effective until the works are "
             "complete")
    file = tmp_path / "v02.jsonl"
    write_items(file, [
        _dev_item(gov_graph_store, "v02-1", *open_),
        _dev_item(gov_graph_store, "v02-2", cx.DOC_NEW, "open promptly and fully for",
                  "drawbridges open promptly and fully for the passage of vessels"),
        _dev_item(gov_graph_store, "v02-3", *open_, split="test"),
        _dev_item(gov_graph_store, "v02-4", *open_, status="rejected")])
    return file


def test_set_end_on_the_evidence_document_is_exempt_and_counted(gov_graph_store, applied, valid,
                                                                golden):
    """A4 and L5: only the search as of a day after the end can miss it."""
    path = gov_graph_store
    approve(path, valid["set_end"])             # ends on 2026-06-01
    lost = phase6.retrieval_lost(path, golden, TODAY)
    log = (path / "log" / "retrieval.jsonl").read_bytes()
    r = applied(path, retrieval=lost)
    assert r.moved and r.retrieval_lost == ()
    assert any(re.search(r"\b1 dev item\b.*set_end", n) for n in r.notes)
    base = handles.current(path, Store.open(path).snapshot_id, ids=Ids(None, r.before.units,
                                                                       r.before.graph))
    cand = handles.current(path, Store.open(path).snapshot_id, ids=r.after)
    assert lost(base, cand, frozenset()) == ["v02-1"]
    assert lost(base, cand, frozenset({cx.DOC_NEW})) == ["v02-1"]
    assert lost(cand, base, frozenset()) == []
    before_end = phase6.retrieval_lost(path, golden, date(2026, 5, 31))
    assert before_end(base, cand, frozenset()) == []
    assert (path / "log" / "retrieval.jsonl").read_bytes() == log       # the check logs nothing


def test_an_item_that_loses_evidence_of_another_document_is_not_exempt(gov_graph_store, applied,
                                                                      valid, golden, monkeypatch):
    path = gov_graph_store
    approve(path, valid["set_end"])
    real = phase6._found

    def worse(t, item, handle, as_of, *a):
        return set() if item.id == "v02-2" and handle.curation else real(t, item, handle, as_of, *a)

    monkeypatch.setattr(phase6, "_found", worse)
    before = heads(path)
    r = applied(path, retrieval=phase6.retrieval_lost(path, golden, TODAY))
    assert not r.moved and r.retrieval_lost == ("v02-2",) and heads(path) == before


def test_a_golden_file_without_dev_items_is_refused(gov_graph_store, tmp_path):
    (tmp_path / "none.jsonl").write_text("")
    with pytest.raises(StoreError, match="dev"):
        phase6.retrieval_lost(gov_graph_store, tmp_path / "none.jsonl", TODAY)
    with pytest.raises(StoreError, match="cannot read"):
        phase6.retrieval_lost(gov_graph_store, tmp_path / "gone.jsonl", TODAY)


# -- the gates and builds with a set in force ------------------------------------------------------

def test_gates_refuse_a_build_without_the_set_in_force(gov_graph_store, applied, valid,
                                                       graph_cases):
    """N1: neither a derived build nor one of another set takes over."""
    path, old = gov_graph_store, serving(gov_graph_store)
    approve(path, valid["add_alias"])
    new = applied(path).after
    other = DecisionSet(format_version="0.1", proposals=[valid["retire"]])
    units, _ = tr.write_curated_units(path, old.units, other)
    before = heads(path)
    for candidate in (old.units, units):
        with pytest.raises(StoreError, match=APPLY):
            units_gate(path, candidate, CASES, 9, lambda *a: True)
    with pytest.raises(StoreError, match=APPLY):
        graph_gate(path, old.graph, graph_cases, 9)
    assert heads(path) == before and serving(path) == new
    # no set is in force: only a build of none
    withdraw(path, *(p for p, s in tp.statuses(path).items() if s == "approved"))
    assert applied(path).after == old
    before = heads(path)
    for candidate in (new.units, units):
        with pytest.raises(StoreError, match=APPLY):
            units_gate(path, candidate, CASES, 9, lambda *a: True)
    with pytest.raises(StoreError, match=APPLY):
        graph_gate(path, new.graph, graph_cases, 9)
    assert heads(path) == before


def adr(capsys, *args) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main([str(a) for a in args])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_ordinary_builds_use_the_set_in_force(gov_graph_store, applied, valid, graph_cases,
                                              capsys, procedures):
    path, old = gov_graph_store, serving(gov_graph_store)
    pids = approve(path, valid["add_alias"])
    new = applied(path).after
    code, out, err = adr(capsys, "units", "build", "--store", path, "--with-passes", "procedure")
    assert code == 0 and out.split()[0] == new.units, err
    code, out, err = adr(capsys, "graph", "build", "--store", path)
    assert code == 0 and out.split()[0] == new.graph, err
    code, out, err = adr(capsys, "graph", "build", "--store", path, "--since", new.graph)
    assert code == 2 and "--since" in err and "decision set" in err
    # a new base: without the procedure pass
    code, out, err = adr(capsys, "units", "build", "--store", path)
    units = out.split()[0]
    base_units = load_units_manifest(path, units).curation.base
    assert code == 0 and base_units not in (old.units, units)
    assert units_gate(path, units, CASES, 0, live_hit).promoted
    snapshot = Store.open(path).snapshot_id
    assert serving(path) == Ids(new.curation, units, new.graph)
    assert read_base(path) == Base(snapshot, base_units, old.graph)
    code, out, err = adr(capsys, "graph", "build", "--store", path)
    graph = out.split()[0]
    m = load_graph_manifest(path, graph)
    base = load_graph_manifest(path, m.curation.base)
    assert code == 0 and m.units_id == units and m.parent == m.curation.base != old.graph
    assert (base.units_id, base.curation, base.parent) == (base_units, None, old.graph)
    assert graph_gate(path, graph, graph_cases).promoted
    assert serving(path) == Ids(new.curation, units, graph)
    assert read_base(path) == Base(snapshot, base_units, m.curation.base)
    assert stale_parts(path) == []
    # an apply gives the same, and a withdrawal the new base
    assert applied(path).after == Ids(new.curation, units, graph)
    withdraw(path, *pids)
    assert applied(path).after == Ids(None, base_units, m.curation.base) == serving(path)
    assert stale_parts(path) == []


def test_apply_builds_the_graph_of_a_base_whose_units_are_newer(gov_graph_store, applied, valid):
    """After `adr units gate` and before `adr graph promote`."""
    path, old = gov_graph_store, serving(gov_graph_store)
    approve(path, valid["add_alias"])
    assert applied(path).moved
    units = build_units(path, "gov").units_id
    assert units_gate(path, units, CASES, 0, live_hit).promoted
    r = applied(path)
    base = read_base(path)
    assert r.moved and base.units == load_units_manifest(path, units).curation.base
    m = load_graph_manifest(path, base.graph)
    assert (m.units_id, m.parent, m.curation) == (base.units, old.graph, None)
    assert load_graph_manifest(path, r.after.graph).parent == base.graph
    assert stale_parts(path) == []


def test_a_graph_of_other_units_than_the_uncurated_store_has_is_refused(gov_graph_store, applied,
                                                                       valid):
    """To build one would change what a withdrawal restores."""
    path = gov_graph_store
    approve(path, valid["add_alias"])
    units = build_units(path, "gov").units_id
    assert units_gate(path, units, CASES, 0, live_hit).promoted
    before = tree(path)
    with pytest.raises(CurationError, match="adr graph build.*adr graph promote"):
        applied(path)
    assert tree(path) == before


# -- after an ingest -------------------------------------------------------------------------------

def _steps(f) -> list[str]:
    return re.findall(r"`([^`]+)`", f.detail)


def mend(path: Path, corpus: str, capsys, away: Path) -> list[str]:
    """Do what the findings of `adr audit` say, those first that others wait for, until there are
    none; the parts repaired, in order."""
    done = []
    while found := stale_parts(path):
        waits = {f.finding_id: re.search(r"after the repair of ([a-z, ]+), (?:move|run)", f.detail)
                 for f in found}
        f = next(f for f in found if waits[f.finding_id] is None)
        done.append(f.subject["part"])
        assert len(done) < 12, f.detail
        repair_named(path, f, corpus, capsys, away)
    return done


def follow(path: Path, corpus: str, capsys, away: Path) -> None:
    """Do everything one report says, as someone who does not run the audit in between."""
    left = stale_parts(path)
    while left:
        waits = {f.finding_id: re.search(r"after the repair of ([a-z, ]+), (?:move|run)", f.detail)
                 for f in left}
        f = next(f for f in left if waits[f.finding_id] is None or not {
            g.subject["part"] for g in left} & set(re.findall(r"[a-z]+", waits[f.finding_id][1])))
        if _steps(f):
            repair_named(path, f, corpus, capsys, away)
        else:
            assert "the repair of curation builds it again" in f.detail
        left.remove(f)


def repair_named(path: Path, f, corpus: str, capsys, away: Path) -> None:
    tb.gold_of(path, corpus, "graph")
    if any(APPLY in s or "units gate" in s for s in _steps(f)):
        assert "current ACL snapshot (adr acl sync)" in f.detail or "gold DIR" not in f.detail
        acl.sync(path)
        tb.gold_of(path, corpus, "units")
    write_items(path.parent / "v02.jsonl", [_dev_item(
        path, "v02-1", Store.open(path).doc_ids()[0], Store.open(path).text(
            Store.open(path).doc_ids()[0])[:40], "what is this")] if corpus == "gov" else [])
    for what, by in (("STEWARD", STEWARD), ("FILE", str(path.parent / "v02.jsonl"))):
        if what in f.detail:
            f = tb.filled_in(f, what, by)
    if "with --with-passes and the model passes" in f.detail:
        f = tb.with_passes(f)
    tb.repair(path, f, capsys, away)


def test_new_ingest_serves_derived_data_then_apply_orphans_the_replaced_quote(
        gov_graph_store, applied, valid, procedures, capsys, tmp_path):
    path = gov_graph_store
    alias, end = valid["add_alias"], valid["set_end"]
    approve(path, alias, end)
    assert applied(path).moved
    old = serving(path)
    # the document whose end was decided is replaced by a version with another text
    store = Store.open(path)
    replaced = Store(path, None, {d: h for d, h in store._records.items() if d != cx.DOC_OPEN},
                     None)
    replaced.add(*cx.temporary_rule("2026-03009", "This rule is effective on March 1, 2026."))
    snapshot = replaced.commit()
    acl.sync(path)
    assert st.in_force(path, snapshot) is None and serving(path) == old
    assert handles.current(path, snapshot).curation is None
    found = {f.subject["part"]: f.detail for f in stale_parts(path)}
    assert APPLY in found["curation"]
    # until it is applied again: its own derived data
    with pytest.raises(CurationError, match="adr units build"):
        applied(path)
    done = mend(path, "gov", capsys, tmp_path / "away")
    assert done.index("curation") > max(done.index(p) for p in ("units", "graph", "tables"))
    ids = serving(path, snapshot)
    assert ids.curation == old.curation and ids.units != old.units
    assert as_auditor(path).define("strong signal").senses
    report = json.loads(st.report_path(path, ids.units).read_bytes())
    assert [o["pid"] for o in report] == [proposal_id(end)]
    # the graphs of the new snapshot were built as if nothing had been decided before it
    parent = load_graph_manifest(path, read_base(path).graph)
    while parent is not None:
        assert parent.curation is None
        parent = parent.parent and load_graph_manifest(path, parent.parent)


def test_derived_data_is_served_between_an_ingest_and_the_apply(gov_graph_store, applied, valid,
                                                                procedures, capsys, tmp_path):
    path = gov_graph_store
    approve(path, valid["add_alias"])
    assert applied(path).moved
    store = Store.open(path)
    store.add(*fr_doc("2026-09999"))
    store.commit()
    acl.sync(path)
    away = tmp_path / "away"
    while waiting := [f for f in stale_parts(path) if f.subject["part"] != "curation"]:
        order = ["applicability", "tables", "units", "index", "graph"]
        repair_named(path, min(waiting, key=lambda f: order.index(f.subject["part"])), "gov",
                     capsys, away)
    ids = serving(path, Store.open(path).snapshot_id)
    assert ids.curation is None and set_of(load_units_manifest(path, ids.units)) is None
    t = as_auditor(path)
    assert t.define("strong signal").senses == [] and t.define("blanketing").senses
    assert "curation" not in t.define("blanketing").handle
    r = applied(path)
    assert r.moved and r.orphans == () and as_auditor(path).define("strong signal").senses
    assert read_base(path) == Base(Store.open(path).snapshot_id, ids.units, ids.graph)


def test_handles_from_before_apply_and_before_withdrawal_still_give_their_results(
        gov_graph_store, applied, valid):
    path = gov_graph_store

    def asked(handle=None):
        t = as_auditor(path)
        kw = {} if handle is None else {"handle": handle}
        return [t.define("strong signal", **kw).to_dict(),
                t.search("safety zone", filters={"as_of": "2026-12-28"}, **kw).to_dict(),
                t.graph_find("Blanketing", **kw).to_dict()]

    first = asked()
    pids = approve(path, valid["add_alias"], valid["set_end"])
    assert applied(path).moved
    second = asked()
    assert first != second
    assert asked(first[0]["handle"]) == first
    withdraw(path, *pids)
    assert applied(path).moved
    assert asked() == first
    assert asked(second[0]["handle"]) == second and asked(first[0]["handle"]) == first


# -- the damage that `adr audit` gives to this command ---------------------------------------------

DAMAGE = [(f, d) for f in ("curation HEAD", "base", "journal", "token", "set", "curated overlay")
          for d in tb.FAULTS if (f, d) not in tb.WHOLE and (f, d) != ("journal", "missing")]


@pytest.fixture
def in_force(gov_graph_store, applied, valid):
    """(path, the ids before, the ids of the set in force): it ends a document and adds an alias."""
    old = serving(gov_graph_store)
    approve(gov_graph_store, valid["add_alias"], valid["set_end"])
    assert applied(gov_graph_store).moved
    return gov_graph_store, old, serving(gov_graph_store)


@pytest.mark.parametrize("file,fault", DAMAGE)
def test_the_named_repair_of_damaged_curation_state_repairs_it(file, fault, in_force, capsys,
                                                               tmp_path):
    path, old, new = in_force
    base, f = read_base(path), tb.files_read(path)[file]
    whole = f.read_bytes() if f.exists() else None
    with tb.damaged(f, fault):
        harmed = None if fault in ("missing", "a directory") else f.read_bytes()
        found = stale_parts(path)
        assert found and all(APPLY in x.detail for x in found)
        assert mend(path, "gov", capsys, tmp_path / "away")
        assert (serving(path), read_base(path)) == (new, base) and stale_parts(path) == []
        assert as_auditor(path).define("strong signal").senses
        if file in ("set", "curated overlay"):
            assert f.read_bytes() == whole
        # what was damaged is kept
        kept = [p for p in (*f.parent.glob(f"{f.name}.damaged-*"), *(
            (tmp_path / "away").glob("*") if (tmp_path / "away").exists() else ()))]
        assert len(kept) == (fault != "missing")
        assert harmed is None or kept[0].read_bytes() == harmed
        f.unlink(missing_ok=True)
        if fault == "a directory":
            f.mkdir()


# a journal that is missing is no damage
@pytest.mark.parametrize("first,fault,second", [
    (first, fault, second) for first in ("curation HEAD", "base", "journal", "set")
    for fault in ("truncated", "missing", "a directory")
    for second in ("units", "unit file", "units HEAD", "graph", "graph HEAD", "units and graph")
    if (first, fault) != ("journal", "missing")])
def test_one_report_repairs_damaged_curation_state_beside_damaged_builds(
        first, fault, second, in_force, procedures, capsys, tmp_path):
    """The builds cannot be made while the state is damaged, nor the state found without them."""
    path, _, new = in_force
    files = tb.files_read(path)
    damaged = [first] + (["units", "graph"] if second == "units and graph" else [second])
    for name in damaged:
        f, data = files[name], files[name].read_bytes() if files[name].exists() else b"{"
        f.unlink(missing_ok=True)
        if fault == "a directory":
            f.mkdir()
        elif fault == "truncated":
            f.write_bytes(data[:-9])
    follow(path, "gov", capsys, tmp_path / "away")
    ids = serving(path)
    assert stale_parts(path) == [] and (ids.curation, ids.units) == (new.curation, new.units)
    m = load_graph_manifest(path, ids.graph)
    assert load_graph_manifest(path, m.parent).curation is None
    if "base" not in damaged:       # else the first graph of the store is not known any more
        assert ids == new


@pytest.mark.parametrize("stop_after", range(8))
def test_a_stopped_repair_can_be_run_again(stop_after, in_force, applied):
    path, _, new = in_force
    for name in ("HEAD", "base.json", "journal.json"):
        (path / "curation" / name).write_text("{")
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, stop_after)
        try:
            applied(path)
        except Stop:
            assert stop_after < 7
    assert applied(path).after == serving(path) == new and stale_parts(path) == []
    kept = sorted(p.name for p in (path / "curation").glob("*.damaged-*"))
    assert kept == ["HEAD.damaged-1", "base.json.damaged-1", "journal.json.damaged-1"]


def test_a_second_damaged_file_is_kept_beside_the_first(in_force, applied):
    path, _, new = in_force
    for k in (1, 2):
        (path / "curation" / "HEAD").write_text(f"{k}")
        r = applied(path)
        assert r.after == new and any("HEAD" in n and "aside" in n for n in r.notes)
    assert [(path / "curation" / f"HEAD.damaged-{k}").read_text() for k in (1, 2)] == ["1", "2"]


def test_a_dry_run_and_a_refusal_leave_the_damaged_state(in_force, applied):
    path, _, _ = in_force
    (path / "curation" / "base.json").write_text("{")
    before = heads(path)
    assert not applied(path, dry_run=True).moved and heads(path) == before
    assert applied(path, retrieval=lambda *a: ["x"]).retrieval_lost and heads(path) == before


@pytest.mark.parametrize("part", ["units", "graph", "both"])
def test_the_named_repair_of_builds_of_another_set_repairs_it(part, in_force, capsys, tmp_path):
    path, old, new = in_force
    for p in ("units", "graph"):
        if part in (p, "both"):
            (path / p / "HEAD").write_text(getattr(old, p) + "\n")
    assert mend(path, "gov", capsys, tmp_path / "away")
    assert serving(path) == new and stale_parts(path) == []


def test_the_set_of_the_units_in_use_is_gone(in_force, applied, valid, capsys, tmp_path):
    """Another set is in force, and the units are of one that cannot be read."""
    path, old, new = in_force
    other = cx.curate(Store.open(path), old, cx.DOC_OPEN, "2026-07-01")
    st.move(path, Ids(other.curation, new.units, new.graph), read_base(path))
    st.set_path(path, new.curation).unlink()
    assert mend(path, "gov", capsys, tmp_path / "away")
    assert serving(path) == new and stale_parts(path) == []


def test_curation_that_is_gone_leaves_the_base(in_force, applied):
    """With it the decisions: none is approved, and the builds in use say what they were made
    from."""
    path, old, _ = in_force
    shutil.rmtree(path / "curation")
    r = applied(path)
    assert r.moved and serving(path) == old and stale_parts(path) == []


@pytest.mark.parametrize("part,file", [("units", "units"), ("units", "units HEAD"),
                                       ("graph", "graph"), ("graph", "graph HEAD")])
def test_damaged_builds_of_a_set_in_force_are_built_again_with_it(part, file, in_force, capsys,
                                                                  procedures, tmp_path):
    path, _, new = in_force
    tb.files_read(path)[file].write_text("{")
    assert mend(path, "gov", capsys, tmp_path / "away")[0] == part
    assert serving(path) == new and stale_parts(path) == []


def test_a_base_that_cannot_be_worked_out_is_refused_with_what_to_do(in_force, applied):
    path, _, _ = in_force
    (path / "curation" / "base.json").unlink()
    (path / "units" / "HEAD").unlink()
    before = tree(path)
    with pytest.raises(CurationError, match="adr units build"):
        applied(path)
    assert tree(path) == before


def test_a_torn_last_decision_is_passed_over_and_other_damage_is_refused(in_force, applied):
    path, _, new = in_force
    log = path / "curation" / "decisions.jsonl"
    whole = log.read_bytes()
    log.write_bytes(whole + b'{"proposal_id": "')
    assert applied(path).after == new
    log.write_bytes(b"{}\n" + whole)
    before = tree(path)
    with pytest.raises(StoreError, match=":1: not a decision"):
        applied(path)
    assert tree(path) == before


# -- the command -----------------------------------------------------------------------------------

@pytest.fixture
def gold_args(gov_graph_store, graph_cases, golden, tmp_path) -> list:
    """The options of `adr curate apply` for a gov store, with one case of each kind."""
    (tmp_path / "units-gold").mkdir()
    (tmp_path / "units-gold" / "items.jsonl").write_text(tb.procedure_item("gov-procedures"))
    graph_golden.write_items(tmp_path / "graph-gold", [c.item.model_copy(
        update={"question": "q"}) for c in graph_cases], [])
    return ["--units-gold", tmp_path / "units-gold", "--graph-gold", tmp_path / "graph-gold",
            "--golden", golden, "--as-of", "2026-12-28"]


def curate_apply(capsys, path, *args, who=STEWARD):
    return adr(capsys, "curate", "apply", "--store", path, *(("--as", who) if who else ()), *args)


def test_the_command_applies_and_withdraws(gov_graph_store, valid, gold_args, capsys):
    path, old = gov_graph_store, serving(gov_graph_store)
    pids = approve(path, valid["add_alias"], valid["set_end"])
    code, out, err = curate_apply(capsys, path, *gold_args, "--dry-run")
    assert (code, serving(path)) == (0, old), err
    assert "dry run" in out and "written" in out and "would" in out
    code, out, err = curate_apply(capsys, path, *gold_args)
    new = serving(path)
    assert code == 0 and new != old, err
    for i in (new.curation, new.units, new.graph, old.units, old.graph):
        assert i[:12] in out
    assert "0 flip(s)" in out and "0 orphan" in out and "check_rules" not in out
    assert "1 dev item" in out
    code, out, err = curate_apply(capsys, path, *gold_args, "--json")
    r = json.loads(out)
    assert code == 0 and r["moved"] is False and r["after"] == {
        "curation": new.curation, "units": new.units, "graph": new.graph}, err
    withdraw(path, *pids)
    code, out, err = curate_apply(capsys, path)
    assert code == 0 and serving(path) == old, err


def test_the_command_exits_for_a_refusal(gov_graph_store, graph_cases, golden, valid, gold_args,
                                         capsys, monkeypatch):
    path = gov_graph_store
    approve(path, valid["add_alias"])
    before = heads(path)
    monkeypatch.setattr(phase6, "retrieval_lost", lambda *a: lambda b, c, e: ["v02-2"])
    code, out, err = curate_apply(capsys, path, *gold_args)
    assert code == cli.EXIT_CONFORMANCE and "refused" in out and "v02-2" in out
    assert heads(path) == before
    code, out, err = curate_apply(capsys, path)         # no gold given
    assert code == cli.EXIT_LOAD_OR_STORE and "--units-gold" in err and heads(path) == before


@pytest.mark.parametrize("who", [ANN, "user:nobody", None])
def test_non_steward_cannot_apply(who, gov_graph_store, valid, gold_args, capsys, applied):
    """N1. Not even to finish a move that was stopped, or to see what would happen."""
    path = gov_graph_store
    approve(path, valid["add_alias"])
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, 3)
        with pytest.raises(Stop):
            applied(path)
    before = tree(path)
    for more in ((), ("--dry-run",)):
        code, out, err = curate_apply(capsys, path, *gold_args, *more, who=who)
        assert (code, out) == (cli.EXIT_LOAD_OR_STORE, "") and err.startswith("error: ")
        assert "steward" in err or who == "user:nobody"
        assert tree(path) == before


def test_no_tool_of_an_agent_applies(gov_graph_store):
    from adr_store import mcp_server

    source = Path(mcp_server.__file__).read_text(encoding="utf-8")
    assert "curation.apply" not in source and "recover" not in source


def test_orphans_are_shown_as_far_as_the_steward_sees_them(gov_graph_store, valid, gold_args,
                                                           capsys, monkeypatch):
    path = gov_graph_store
    approve(path, valid["add_alias"], valid["review"], valid["retire"])
    monkeypatch.setattr(ca, "write_curated_units", _with_orphans(
        ca.write_curated_units, valid["add_alias"], valid["review"]))
    hidden = proposal_id(valid["review"])
    real = cd.entries
    from adr_store import cli_curation

    monkeypatch.setattr(cli_curation.proposals, "entries", lambda *a: [
        e for e in real(*a) if e.pid != hidden])
    code, out, err = curate_apply(capsys, path, *gold_args)
    assert code == 0, out + err
    seen = proposal_id(valid["add_alias"])
    assert seen[:12] in out and "why add_alias \\x1b" in out and "\x1b" not in out
    assert hidden[:12] not in out + err and "why review" not in out + err
    assert "2 orphan" in out and "1 more" in out
    code, out, err = curate_apply(capsys, path, *gold_args, "--dry-run", "--json")
    r = json.loads(out)
    assert [o["pid"] for o in r["orphans"]] == [seen] and r["orphans_not_shown"] == 1
    assert hidden not in out + err


def _with_orphans(real, *proposals):
    def run(*args, **kw):
        units, _ = real(*args, **kw)
        return units, [tr.Orphan(proposal_id(p), f"why {p.kind} \x1b") for p in proposals]
    return run


@pytest.mark.parametrize("command", ["units build", "units gate", "graph build", "graph promote",
                                     "approve", "withdraw"])
def test_a_command_that_writes_settles_a_stopped_move_first(command, gov_graph_store, applied,
                                                            valid, capsys):
    path, old = gov_graph_store, serving(gov_graph_store)
    pid, = approve(path, valid["add_alias"])
    other = propose(path, caller_of(path, ANN), valid["review"])
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, 3)
        with pytest.raises(Stop):
            applied(path)
    assert serving(path) == old
    args = {"units build": (), "graph build": (),
            "units gate": ("--candidate", old.units, "--max-flips", "0"),
            "graph promote": ("--candidate", old.graph),
            "approve": (other, "--note", "yes", "--as", STEWARD),
            "withdraw": (pid, "--note", "no", "--as", STEWARD)}[command]
    words = command.split() if " " in command else ["curate", command]
    code, out, err = adr(capsys, *words, "--store", path, *args)
    assert "an earlier move" in err and "finished" in err
    assert serving(path).curation is not None and code == (2 if words[-1] in ("gate", "promote")
                                                           else 0)
    code, out, err = adr(capsys, *words, "--store", path, *args)
    assert "an earlier move" not in err


def test_a_proposer_who_is_no_steward_settles_no_move(gov_graph_store, applied, valid, capsys):
    """N1: it would change what is served."""
    path, old = gov_graph_store, serving(gov_graph_store)
    approve(path, valid["add_alias"])
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, 3)
        with pytest.raises(Stop):
            applied(path)
    before = heads(path)
    p = valid["review"]
    code, out, err = adr(capsys, "curate", "propose", "review", "--store", path, "--as", ANN,
                         "--target", json.dumps(p.target), "--change", json.dumps(p.change))
    assert code == 0 and "an earlier move" not in err, err
    assert heads(path) == before and serving(path) == old


# -- bindings and gaps -----------------------------------------------------------------------------

def test_the_result_says_that_bindings_must_be_built_again(gov_graph_store, applied, valid,
                                                           monkeypatch):
    path = gov_graph_store
    pids = approve(path, valid["add_alias"])
    monkeypatch.setattr(ca, "read_bindings_head", lambda p: "b" * 64)
    monkeypatch.setattr(ca, "_bindings_of", lambda p, i: serving(path).units)
    r = applied(path)
    note, = [n for n in r.notes if "check_rules" in n]
    assert "refuses" in note and "adr bindings build" in note and "adr bindings promote" in note
    assert "adr units review" in note and "retired" not in note
    withdraw(path, *pids)
    approve(path, valid["retire"])
    r = applied(path)
    note, = [n for n in r.notes if "check_rules" in n]
    assert "retire" in note and "remove the rule from the rulebook" in note


def test_a_set_that_adds_a_term_closes_its_gap(gov_graph_store, valid, applied, capsys):
    """A5, end to end: the lookup fails, is a gap, is answered, and closes when it is applied."""
    path = gov_graph_store
    t = tools.Tools(path, acl=True, caller=ANN)
    assert t.define("strong signal").senses == []

    def gap():
        r = cg.gap_report(path, caller_of(path, STEWARD), since=None, until=None)
        return next(g for g in r.lookups if g.key == "strong signal"), r

    found, r = gap()
    assert (found.state, r.open) == ("open", 1)
    p = valid["add_unit"].model_copy(update={"answers": found.gap_id})
    pid = propose(path, caller_of(path, ANN), p)
    cd.decide(path, caller_of(path, STEWARD), pid, "approve", "yes", NOW)
    assert gap()[0].state == "open"
    assert applied(path).moved
    found, r = gap()
    assert (found.state, r.open) == ("closed", 0)
    withdraw(path, pid)
    assert applied(path).moved and gap()[0].state == "open"


# -- two cases of an FAQ that is replaced (left from the transform) --------------------------------

@pytest.fixture
def bench(tmp_path):
    store = uf.make_units_built(tmp_path / "bench", corpus="bench")
    units = tt.base_units(store)
    return store, units, next(u for u in units if u.type == "faq" and u.body["question"])


def _curated(store, units, *proposals):
    return tr.curate_units(units, tt.set_(*proposals), store, tt.overlay_of(store), "bench")


def test_an_faq_retirement_that_is_an_orphan_makes_its_replacement_one(bench):
    store, units, faq = bench
    gone = tt.retires(faq).model_copy(update={"target": {"unit_id": faq.unit_id + "x"}})
    again = tt._asked_again(store, faq)
    after, orphans = _curated(store, units, gone, again)
    assert after == units
    assert {o.pid for o in orphans} == {proposal_id(gone), proposal_id(again)}
    why = next(o.reason for o in orphans if o.pid == proposal_id(again))
    assert "this question already" in why and faq.unit_id in why


def test_an_faq_retirement_with_two_additions_of_its_question_leaves_one(bench):
    store, units, faq = bench
    twice = [tt._asked_again(store, faq, proposed_at=f"2026-12-28T10:00:0{k}Z") for k in (1, 2)]
    gone = tt.retires(faq)
    after, orphans = _curated(store, units, gone, *twice)
    was = {u.unit_id for u in units}
    new, = [u for u in after if u.unit_id not in was]
    first, second = sorted(map(proposal_id, twice))
    assert new.lineage.curated_by == [first] and [o.pid for o in orphans] == [second]
    assert next(u for u in after if u.unit_id == faq.unit_id).applicability.status == tr.RETIRED
