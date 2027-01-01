"""What reads the validity dates and the units while a decision set is in force: every reader
uses the dates of that set, and the unit probes run on it.

The set ends the newest 33 CFR 117 version on `END` and retires a rule card, a concept and a
procedure. Its overlay is the one file of `applicability/` that has the end."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from adr_eval import phase2, phase4, phase5, systems
from adr_eval.golden import graph as golden_graph
from adr_eval.golden import tables as golden_tables
from adr_eval.golden import units as golden_units
from adr_eval.probes import equivalence as eq
from adr_eval.probes import tables as tp
from adr_eval.probes import temporal
from adr_eval.probes import units as pu
from adr_eval.sim import tasks as sim_tasks
from adr_store import applicability as ap
from adr_store import cli as store_cli
from adr_store import tools
from adr_store.curation import state as st
from adr_store.curation import transform as tr
from adr_store.curation.state import Base, Ids, move
from adr_store.store import Store
from adr_store.units.envelope import is_retired
from adr_store.units.gate import pin_promoted
from adr_store.units.overlay import read_units_head
from tests.store import curation_fixtures as cx
from tests.store import units_fixtures as uf
from tests.store.test_curation_transform import (
    NEW,
    aliases,
    base_units,
    ends,
    named,
    retires,
    set_,
)

SRC = Path(__file__).parents[1] / "src"
NOW = uf.T0 + timedelta(minutes=1)
END = "2026-07-31"
TERM = "concept:33 CFR part 117:drawtender"


def in_force(store: Store) -> Store:
    """`store` with the set of the module docstring in force, its unit index pinned."""
    base = read_units_head(store.path)
    units = base_units(store)
    procedure = next(u for u in units if u.type == "procedure")
    s = set_(ends(store, on=END), retires(named(units, "33 CFR 117.901(b)")),
             retires(named(units, TERM)), retires(procedure),
             aliases(store, named(units, "concept:33 CFR part 117:drawbridge")))
    curated, orphans = tr.write_curated_units(store.path, base, s)
    assert orphans == []
    move(store.path, Ids(st.write_set(store.path, s), curated, None),
         Base(store.snapshot_id, base, None))
    pin_promoted(store.path, curated)
    return store


@pytest.fixture(scope="module")
def store(tmp_path_factory) -> Store:
    made = uf.make_units_store_with_tables(tmp_path_factory.mktemp("readers") / "store")
    uf.promote_units(made.path, "gov")
    return in_force(made)


def ids_of(store: Store) -> tuple[str, str]:
    """(the id of the derived overlay, that of the set's)."""
    return tuple(ap._sha256(p.read_bytes()) for p in (
        ap.overlay_path(store.path, store.snapshot_id),
        cx.overlay_of(store.path, st.serving(store.path).units)))


# -- every reader names a decision set -------------------------------------------------------------

def test_a_caller_cannot_leave_out_the_decision_set(store):
    with pytest.raises(TypeError, match="curation"):
        ap.load_overlay(store.path, store.snapshot_id)


# what derives the data that a decision set is applied to reads the derived dates; so does a full
# export, which carries them as the owner's tables of the base beside the dates in force
DERIVES = {"adr_store/units/build.py", "adr_store/units/procedure_pass.py",
           "adr_store/tables/build.py", "adr_store/tables/gate.py",
           "adr_store/bindings/enrich.py", "adr_store/graph/incremental.py",
           "adr_store/curation/transform.py", "adr_store/curation/checks/parts.py",
           "adr_store/exchange/layout.py"}


def test_only_what_derives_the_base_reads_the_derived_dates():
    without = set()
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            named_ = getattr(node.func, "attr", getattr(node.func, "id", None))
            given = {k.arg: k.value for k in node.keywords}
            if named_ == "load_overlay" and isinstance(given.get("curation"), ast.Constant):
                without.add(str(path.relative_to(SRC)))
    assert without == DERIVES


# -- each reader of adr_eval, and `adr dedup build` ------------------------------------------------

def _phase2(s: Store, mp, tmp: Path) -> None:
    chunker = tools.Tools(s.path).active_index().chunker
    phase2._store_view(s.path, {"chunker": chunker})


def _phase4(s: Store, mp, tmp: Path) -> None:
    mp.setattr(phase4, "_unit_tools", lambda *a: SimpleNamespace(_access=lambda: None))
    item = phase4.P4Item("x", "when", date(2026, 8, 1), "dev", "rule")
    ts = phase4._tune_set(s.path, "gov", [item])
    assert NEW not in ts.admitted["x"]


def _phase5(s: Store, mp, tmp: Path) -> None:
    from adr_store.graph import view

    seen = {}
    mp.setattr(view, "visible", lambda graph, allowed, **kw: seen.update(allowed=allowed))
    phase5.caller_view(s, None, None, ap.Filters(as_of=date(2026, 8, 1)), {})
    assert NEW not in seen["allowed"]


def _systems(s: Store, mp, tmp: Path) -> None:
    app, _ = systems._ensure_overlays(s, tools.Tools(s.path).active_index())
    assert app == ids_of(s)[1]


def _temporal(s: Store, mp, tmp: Path) -> None:
    assert temporal.run([], tools.Tools(s.path))["applicability"] == ids_of(s)[1]


def _equivalence(s: Store, mp, tmp: Path) -> None:
    view = s.path / eq.VIEW_FILE
    view.write_text(json.dumps({"view": "v", "documents": 1, "index": "i"}), encoding="utf-8")
    try:
        assert eq.describe(s.path)["applicability"] == ids_of(s)[1]
    finally:
        view.unlink()


def _tables(s: Store, mp, tmp: Path) -> None:
    rows = tp.applicability_probes(s.path, n=4, clock=lambda: NOW)
    assert rows and all(r["pass"] for r in rows)


def _golden_units(s: Store, mp, tmp: Path) -> None:
    assert golden_units._overlay(s).records[NEW].valid_to == date.fromisoformat(END)


def _golden_tables(s: Store, mp, tmp: Path) -> None:
    mp.setattr(golden_tables, "drawbridge_rows",
               lambda facts, units: {"t": [SimpleNamespace(doc_id=NEW)]})
    assert golden_tables.fact_rows(s.path, [], [])["t"]


def _golden_graph(s: Store, mp, tmp: Path) -> None:
    assert golden_graph._Gov(s).env[NEW].valid_to == date.fromisoformat(END)


def _sim(s: Store, mp, tmp: Path) -> None:
    days = sim_tasks._scenario_days(s.path, s.snapshot_id, NEW)
    assert days[-1] == date.fromisoformat(END) - timedelta(days=1)


def _dedup(s: Store, mp, tmp: Path) -> None:
    assert store_cli.main(["dedup", "build", "--store", str(s.path)]) == 0


READERS = {f.__name__[1:]: f for f in (
    _phase2, _phase4, _phase5, _systems, _temporal, _equivalence, _tables, _golden_units,
    _golden_tables, _golden_graph, _sim, _dedup)}


@pytest.mark.parametrize("reader", READERS)
def test_a_reader_uses_the_dates_of_the_set_in_force(reader, store, tmp_path, monkeypatch):
    load, read = ap.load_overlay, set()

    def spy(*args, **kw):
        out = load(*args, **kw)
        read.add(None if out is None else out.overlay_id)
        return out

    monkeypatch.setattr(ap, "load_overlay", spy)
    for module in (temporal, tools):        # these hold the function by name
        monkeypatch.setattr(module, "load_overlay", spy, raising=False)
    READERS[reader](store, monkeypatch, tmp_path)
    assert read == {ids_of(store)[1]}


# -- the unit probes -------------------------------------------------------------------------------

def config(store: Store) -> dict:
    d = store.path.parent / f"{store.path.name}-acl"
    return {"directory": d / "directory.json", "policy": d / "policy.json", "clock": lambda: NOW}


@pytest.fixture(scope="module")
def probed(tmp_path_factory) -> Store:
    return in_force(uf.make_units_built(tmp_path_factory.mktemp("probed") / "store"))


@pytest.fixture(scope="module")
def refs(probed, tmp_path_factory) -> pu.UnitReferences:
    return pu.UnitReferences(pu.unit_context(probed.path),
                             tmp_path_factory.mktemp("probed-views") / "views",
                             gov_config=uf.UNITS_GOV_CONFIG, **config(probed))


def test_the_probes_know_the_dates_and_leave_out_retired_units(probed):
    ctx = pu.unit_context(probed.path)
    assert ctx.overlay.overlay_id == ids_of(probed)[1]
    assert ctx.overlay.records[NEW].valid_to == date.fromisoformat(END)
    gone = {i for i, u in ctx.units.items() if is_retired(u)}
    assert len(gone) == 3       # found by id, as the tools find them
    assert not gone & {u.unit_id for us in ctx.by_type.values() for u in us}


def test_a_reference_holds_the_set_of_the_store(probed, refs):
    ctx = refs.ctx
    path = refs.path_for("user:auditor")
    ref = pu.unit_context(path)
    assert ref.manifest.curation.id == ctx.manifest.curation.id
    assert ref.overlay.records == {d: ctx.overlay.records[d] for d in ref.store.doc_ids()}
    seen = {i: pu.comparable(u) for i, u in ctx.units.items() if u.doc_id in ref.overlay.records}
    assert {i: pu.comparable(u) for i, u in ref.units.items()} == seen
    assert ref.units[named(base_units(ctx.store), TERM).unit_id].applicability.status == "retired"


def test_a_reference_of_another_set_is_not_reused(probed, refs):
    path = refs.path_for("user:auditor")
    ctx = refs.ctx
    other = ctx.manifest.model_copy(update={"curation": None})
    with pytest.raises(ValueError, match="another view or units build"):
        pu.unit_reference(replace(ctx, manifest=other), refs.views[0].docs, path, **config(probed))
    assert "curation" not in pu.units_config(probed.path, other)


@pytest.mark.parametrize("kind", ["leak", "equivalence", "failclosed", "applicability", "define",
                                  "closure", "procedures"])
def test_the_unit_probes_run_on_a_store_with_a_set_in_force(kind, probed, refs, tmp_path):
    path, kw = probed.path, config(probed)
    if kind == "leak":
        sizes = dict.fromkeys(pu.LEAK_SIZES["gov"], 3)
        rows = pu.run_leaks(pu.leak_probes(path, "gov", sizes=sizes), path, refs.root, refs=refs,
                            gov_config=uf.UNITS_GOV_CONFIG, **kw)
        total = pu.summarize_leaks(rows)["total"]
        assert total["n"] and total["compared"] and not total["leaks"] + total["invalid"]
    elif kind == "equivalence":
        rows = pu.equivalence(path, "gov", refs.root, 25, refs=refs,
                              gov_config=uf.UNITS_GOV_CONFIG, **kw)
        assert rows and [r for r in rows if not r["identical"]] == []
    elif kind == "failclosed":
        rows = pu.failclosed(path, tmp_path / "clones", "gov", **kw)
        assert rows and [r for r in rows if not r["pass"]] == []
    elif kind == "applicability":
        rows = pu.applicability_probes(path, 8, clock=lambda: NOW)
        assert rows and [r for r in rows if not r["pass"]] == []
    elif kind == "define":
        rows = pu.define_probes(path, 8, clock=lambda: NOW)
        assert rows and [r for r in rows if not r["correct"]] == []
    elif kind == "closure":
        census = pu.closure_census(path)
        assert census["matches_build_report"] is True
        cards = pu.unit_context(path).by_type["rule_card"]
        assert census["all"]["cards"] == len(cards)
    else:
        census = pu.procedure_census(path)
        assert census["n"] == census["passed"] == 1     # of two, one is retired
