"""Criterion R1 and the readers' side of Phase 6A (spec §3 constraint 2, §8, §11): on a store
without a `curation/` directory every id, handle, unit line, manifest byte, tool result, MCP
schema and frozen prompt hash is the one recorded before the `curation` field existed (the
literals below, from main at d6e2f68); and with a decision set in force every reader takes its
ids from one reading of `curation.state.serving`, and a damaged curation state refuses the call.
The curated states are made by hand (`curation_fixtures`). Everything under `tmp_path`."""

import hashlib
import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from adr_eval import agent5
from adr_store import applicability as ap
from adr_store import handles, tools
from adr_store.curation import state as st
from adr_store.curation.model import CurationRef, DecisionSet
from adr_store.curation.state import CurationStateError, Ids, curated_overlay_path, serving
from adr_store.graph import facets
from adr_store.graph.build import graph_inputs, load_ctx
from adr_store.graph.model import node_id
from adr_store.graph.overlay import (
    GraphManifest,
    _manifest_bytes,
    load_graph_manifest,
    read_graph_head,
)
from adr_store.graph.view import load, visible
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.tools import NO_UNITS, ToolError
from adr_store.units.build import build_units
from adr_store.units.envelope import Governance, Lineage, Unit, meta_sha256
from adr_store.units.overlay import (
    UnitsError,
    UnitsManifest,
    load_units,
    load_units_manifest,
    read_units_head,
    units_manifest_path,
)
from tests.store import graph_fixtures as gf
from tests.store import units_fixtures as uf
from tests.store.curation_fixtures import (
    apply,
    curate,
    curate_graph,
    curate_overlay,
    curate_units,
)
from tests.store.tables_fixtures import T0
from tests.store.test_curation_state import stopped_move
from tests.test_agent5 import GRAPH_ARM, UNCHANGED_ARMS

NOW = T0 + timedelta(minutes=1)
units_built = uf.units_built
FR1 = node_id("fr_document", "2025-20001")

# (units id, graph id, handle, SHA-256 of the results of `calls_of`) of each fixture store
EMPTY_HANDLE = {"dedup": None, "graph": None, "tables": None, "tool_index": None, "tools": None}
MAIN = {
    "gov": ("56eb6d2d87034202f40700ea760416b304a20d1f334984fb032edebb65f59b22",
            "bc99d5d512bc8326f640933fd209b0a434658eae88b24d5aa24d1330b87c5a4c", {
                "snapshot": "07b959e65e4caf501c7b273a3b24ecba1bbd7ab3e6888866273ffd4280d614a2",
                "index": "e614baa3a77bc0a869f8997c59e4920575f343eb241c6e3bdc19c09a014e278e:"
                         "p1-struct:null",
                "applicability":
                    "0b236ba1766e110650132a8322f4c638e3e1427fcbbd0f0bf4d9eac32aeaa572",
                "dedup": "5269a34016c588e8c4a4d2420d8005db899d1801a2e39906f142f35ae262a77c",
                "tables": "1861f312ffb37abed121f53785df0a036d41064f155475cc32b262b0da8d9c6a",
                "unit_index": "dd628921f2c593b27b74b9fedf6318132d856cff97af2a7e4dc9816f82f6b8a8"},
            "abadb36f5f84057572ff589a2963e4b3f9c60ac085a426e76a3a8835eecf7ea7"),
    "research": ("e020bd0daaa737d92e74334159fe7570a16b8fb4c8e29aa226bd3801e5305642",
                 "abbe39ddaf141451a94ef91f77fc1fd78321c3e9584cc932c7e32140af22ed93", {
                     "snapshot":
                         "eb96b31ab20d24628247d492977b385051ba2f572d1335b9aca5540f705a48d8",
                     "index": "9daa5d92a47165e037a5b20d8477738f9294dae7ca77e213072dd5c5996c6124:"
                              "p1-struct:null",
                     "applicability":
                         "48daa0efafb3060b8988cfd458ca0e42d4964b00da15e90e8911ffe57d57af30",
                     "dedup":
                         "71ab9441716afc59d41146d3645224ed910baefdc3a7a17fc35dcafe3a014244",
                     "tables":
                         "58fed001b00687ee61a7a930477564bcf82d21eda38bb840d50a3ece12c52860",
                     "unit_index":
                         "3b49051b29b1d91e9c0608a471dc45d4c290be7cd643bed6c5cea7e228cad277"},
                 "0315d69a689f5b10d18e62724744f33c6b5533afe39dd7cfff344c45d332a405"),
    "bench": ("5b886230363e770a60a8744defe1d3981bb5ccd0321b268b4729b12a5f3d01d7",
              "48ae756b5cd3347ce09579ed94a7a99c43bf4fed3f65f76212391081d202672c", {
                  "snapshot":
                      "57a3035ae73e2ccb2bbe6a01b86fa80f2f1d76c13550d801d6c6e6ca583d275a",
                  "index": "bc5895af888ecad7aa58baa49da2e9aa1c1ad65d7c477b3638bfa5952a229f20:"
                           "p1-struct:null",
                  "applicability":
                      "f990401feed525d0912ef5dcd120fd917e3284d9adff02ea0bcc6b8f18b8f081",
                  "dedup": "049d12e528a3945dd6526b3498a5b9557271f6d15e832775158dbf45a4fb384b",
                  "unit_index":
                      "0cfc3f8d2ff1a5beb7b464ed8a2920b736779223d475ac0f87abde371c6a1a3c"},
              "e37c4b3346dac1b9c7e5623d6d4540c6a299263367f6e0d13207043f5a662f62"),
    "units_built": ("77c1029525564ad2eed2549de80a60ad1bf546fbfe2b91f0a859d1e4eb8b4398", None, {
        "snapshot": "ee97cdec22e344e517a5e0e5113f560e88110bf2f0f3455cef51f4fed80154a6",
        "index": "7021255b6f8e9cbdd78fb31c68b09137936091d7db3eb93fbda667ef676fc71f:"
                 "p1-struct:null",
        "applicability": "a48eb9d4ecab87c0f187730f8172526f2a8fb6e99946d69cf1658dbae10a4749",
        "unit_index": "dd628921f2c593b27b74b9fedf6318132d856cff97af2a7e4dc9816f82f6b8a8"},
        "a8ac7b2a5c96eede60a76b3fc032d1a058bcae1222429e9a9fd1a351212645ce"),
}
# the SHA-256 of every MCP tool's name, description and schemas, but for the handle's `curation`
MCP_TOOLS = "5e7a38f595684ef7c2da219405645edad09e7a10bd04ea4fcd434b492a097798"


def main_handle(name: str) -> dict:
    """The handle of a fixture store as main gives it: every field but `curation`."""
    units, graph, parts, _ = MAIN[name]
    return EMPTY_HANDLE | parts | {"units": units, "graph": graph}


SHARED_CALLS = {
    "search": lambda t, **kw: t.search("drawbridge survey refund incident", **kw),
    "search as of": lambda t, **kw: t.search("rule", filters={"as_of": "2025-09-01"}, **kw),
    "grep": lambda t, **kw: t.grep("the", **kw),
    "describe_tables": lambda t, **kw: t.describe_tables(**kw),
    "define": lambda t, **kw: t.define("Drawtender", **kw),
    "unit_search": lambda t, **kw: t.unit_search("refund bridge survey incident", **kw),
    "procedure_lookup": lambda t, **kw: t.procedure_lookup("refund research incident", **kw),
    "graph_find": lambda t, **kw: t.graph_find("Smith River", **kw),
    "browse": lambda t, **kw: t.browse("/", **kw),
}
GOV_CALLS = SHARED_CALLS | {
    "read": lambda t, **kw: t.read(gf.DOC_117_NEW, **kw),
    "rule_lookup": lambda t, **kw: t.rule_lookup("drawbridge open", **kw),
    "rule_lookup by id": lambda t, **kw: t.rule_lookup(rule_id="33 CFR 117.1081", **kw),
    "sql": lambda t, **kw: t.sql("SELECT count(*) AS n FROM fr_documents", **kw),
    "graph_neighbors": lambda t, **kw: t.graph_neighbors(FR1, **kw),
    "related": lambda t, **kw: t.related(FR1, k=5, **kw),
}


def calls_of(name: str) -> dict:
    return GOV_CALLS if name == "gov" else SHARED_CALLS


def outcome(call, t, **kw):
    """The result as a dict, or the refusal's text (without the store's path)."""
    try:
        return call(t, **kw).to_dict()
    except ToolError as e:
        return str(e).replace(str(t.store_path), "<store>")


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode(
        "utf-8")).hexdigest()


def as_auditor(store) -> tools.Tools:
    return tools.Tools(store.path, acl=True, caller="user:auditor", clock=lambda: NOW)


def tools_on(name: str, store) -> tools.Tools:
    return as_auditor(store) if name in ("gov", "units_built") else tools.Tools(store.path)


@pytest.fixture(autouse=True)
def _no_fsync(monkeypatch):
    monkeypatch.setattr(st.os, "fsync", lambda fd: None)


@pytest.fixture(scope="module")
def gov_store(tmp_path_factory):
    return gf.make_gov_graph_store(tmp_path_factory.mktemp("curation") / "gov")


@pytest.fixture(scope="module")
def research_store(tmp_path_factory):
    s = gf.make_research_store(tmp_path_factory.mktemp("curation") / "research")
    gf.promote_graph(s.path)
    return s


@pytest.fixture(scope="module")
def bench_store(tmp_path_factory):
    return gf.make_bench_graph_store(tmp_path_factory.mktemp("curation") / "bench")


# -- no decisions, no change (R1) --------------------------------------------------------------

def test_fixture_units_graph_and_handle_ids_equal_main(gov_store, research_store, bench_store,
                                                       units_built, layers_on):
    for name, store in (("gov", gov_store), ("research", research_store),
                        ("bench", bench_store), ("units_built", units_built)):
        units, graph, _, results = MAIN[name]
        assert (read_units_head(store.path), read_graph_head(store.path)) == (units, graph), name
        assert serving(store.path) == Ids(None, units, graph), name
        assert handles.current(store.path, store.snapshot_id).model_dump() == main_handle(name)
        t = tools_on(name, store)
        assert _sha([outcome(c, t) for c in calls_of(name).values()]) == results, name
        assert not (store.path / "curation").exists(), name


def test_unit_lines_and_manifests_have_no_new_key(units_built, gov_store):
    m = load_units_manifest(units_built.path, read_units_head(units_built.path))
    path = units_manifest_path(units_built.path, MAIN["units_built"][0])
    assert set(json.loads(path.read_bytes())) == {
        "format_version", "snapshot", "corpus", "tables_id", "applicability", "passes", "units"}
    assert canonical_json(m) == path.read_bytes()
    n = 0
    for f in m.units:
        for line in (path.parent / f.file).read_bytes().splitlines(keepends=True):
            row = json.loads(line)
            assert set(row["lineage"]) == {"compiler", "prompt_version", "served_model",
                                           "cache_key_sha256"}
            assert row["governance"]["review_due"] is None
            assert row["governance"]["last_verified_at"] is None
            assert canonical_json(Unit.model_validate_json(line)) == line
            n += 1
    assert n == sum(f.units for f in m.units) > 0
    gid = MAIN["gov"][1]
    raw = (gov_store.path / "graph" / "builds" / gid / "manifest.json").read_bytes()
    gm = load_graph_manifest(gov_store.path, gid)
    assert "curation" not in json.loads(raw) and "curation" not in gm.model_dump()
    assert _manifest_bytes(gm) == raw


def test_a_manifest_that_writes_the_empty_field_is_not_canonical(units_built):
    path = units_manifest_path(units_built.path, MAIN["units_built"][0])
    data = (json.dumps(json.loads(path.read_bytes()) | {"curation": None}, sort_keys=True,
                       separators=(",", ":"), ensure_ascii=False) + "\n").encode()
    uid = hashlib.sha256(data).hexdigest()
    path.with_name(f"units-{uid[:16]}.json").write_bytes(data)
    with pytest.raises(UnitsError, match="not canonical"):
        load_units_manifest(units_built.path, uid)


def test_frozen_prompt_hashes_are_unchanged(gov_store):
    arms = {**UNCHANGED_ARMS, ("G", "graph"): GRAPH_ARM}
    for (kind, arm), want in arms.items():
        names = (agent5.G_ARMS if kind == "G" else agent5.N_ARMS)[arm]
        got = agent5.tool_list(agent5.tool_specs(gov_store.path, names))
        assert hashlib.sha256(got.encode()).hexdigest() == want, (kind, arm)


def test_mcp_schemas_gain_only_the_handles_field(gov_store):
    listed = []
    for t in agent5._mcp_tools(str(gov_store.path)):
        d = {"name": t.name, "description": agent5._compiled_doc(t.description),
             "input": t.input_schema, "output": t.output_schema}
        d = json.loads(json.dumps(d))
        for k in ("input", "output"):
            handle = d[k]["$defs"]["Handle"]
            assert handle["properties"].pop("curation")["default"] is None, t.name
            assert "curation" not in handle["required"], t.name
        listed.append(d)
    assert _sha(sorted(listed, key=lambda d: d["name"])) == MCP_TOOLS


def test_handle_without_curation_dumps_without_the_key(units_built):
    h = handles.current(units_built.path, units_built.snapshot_id)
    assert h.curation is None
    assert set(h.model_dump()) == set(json.loads(h.model_dump_json())) == set(handles.COMPONENTS)
    assert handles.Handle(**h.model_dump(), curation=None) == h
    res = as_auditor(units_built).unit_search("refund")
    assert res.handle == h.model_dump() == main_handle("units_built")
    c = "c" * 64
    assert handles.Handle(**h.model_dump(), curation=c).model_dump() == {
        **h.model_dump(), "curation": c}


def test_handle_saved_before_phase6_resolves(units_built):
    old = main_handle("units_built")
    assert handles.resolve(units_built.path, old).handle.curation is None
    t = as_auditor(units_built)
    for call in (SHARED_CALLS["search"], SHARED_CALLS["unit_search"], SHARED_CALLS["define"]):
        assert call(t, handle=old) == call(t)
        assert call(t, handle=old).handle == old


# -- the fields --------------------------------------------------------------------------------

def test_a_field_with_a_value_is_written_and_read_back(units_built, gov_store):
    ref = CurationRef(id="c" * 64, base="b" * 64)
    m = load_units_manifest(units_built.path, MAIN["units_built"][0]).model_copy(
        update={"curation": ref})
    assert json.loads(canonical_json(m))["curation"] == {"id": "c" * 64, "base": "b" * 64}
    assert UnitsManifest.model_validate_json(canonical_json(m)) == m
    g = load_graph_manifest(gov_store.path, MAIN["gov"][1]).model_copy(update={"curation": ref})
    assert GraphManifest.model_validate_json(_manifest_bytes(g)) == g
    assert g.curation == ref
    with pytest.raises(ValueError):
        CurationRef(id="c" * 12, base=None)


def test_a_curated_unit_names_its_proposals_sorted(units_built):
    m = load_units_manifest(units_built.path, MAIN["units_built"][0])
    u = load_units(units_built.path, m)[0]
    line = u.lineage.model_dump()
    p, q = "1" * 64, "2" * 64
    v = u.model_copy(update={"lineage": Lineage(**line, curated_by=[p, q])})
    assert json.loads(canonical_json(v))["lineage"]["curated_by"] == [p, q]
    assert Unit.model_validate_json(canonical_json(v)) == v
    assert meta_sha256(v) != meta_sha256(u) == u.hashes["meta"]
    for bad in ([q, p], [p, p], ["p1"]):
        with pytest.raises(ValueError):
            Lineage(**line, curated_by=bad)


def test_review_dates_are_dates_and_null_when_empty():
    g = {"owner": None, "verifier": None, "authority_tier": None}
    assert Governance(**g).model_dump(mode="json") == {
        **g, "review_due": None, "last_verified_at": None}
    h = Governance(**g, review_due="2027-06-01", last_verified_at="2026-12-28")
    assert h.model_dump(mode="json") == {
        **g, "review_due": "2027-06-01", "last_verified_at": "2026-12-28"}


# -- a decision set in force -------------------------------------------------------------------

LATER = {"as_of": "2026-03-01"}      # after the curated end of FR 2025-20001, before no other


class Curated:
    """A copy of the gov store whose curated state (FR 2025-20001 ends 2026-02-01) is written
    and not yet in force."""

    def __init__(self, src: Store, dest: Path):
        shutil.copytree(src.path, dest)
        self.store = Store.open(dest)
        self.path, self.snapshot = self.store.path, self.store.snapshot_id
        self.old = serving(self.path)
        self.new = curate(self.store, self.old, gf.DOC_FR1)

    def apply(self) -> None:
        apply(self.store, self.old, self.new)

    def tools(self) -> tools.Tools:
        return as_auditor(self.store)

    def fr1_found(self, t=None, **kw) -> bool:
        res = (t or self.tools()).search("Smith River", filters=LATER, **kw)
        return gf.DOC_FR1 in {h.doc_id for h in res.hits}


@pytest.fixture
def curated(gov_store, tmp_path):
    return Curated(gov_store, tmp_path / "curated")


def test_every_tool_runs_on_the_set_in_force_and_its_handle_replays(curated, layers_on):
    t = curated.tools()
    assert curated.fr1_found(t)
    before = {k: outcome(c, t) for k, c in GOV_CALLS.items()}
    curated.apply()
    assert not curated.fr1_found(t) and not curated.fr1_found()
    want = {**main_handle("gov"), "curation": curated.new.curation, "units": curated.new.units,
            "graph": curated.new.graph,
            "applicability": load_units_manifest(curated.path, curated.new.units).applicability}
    assert want["applicability"] != main_handle("gov")["applicability"]
    assert handles.current(curated.path, curated.snapshot).model_dump() == want
    for name, call in GOV_CALLS.items():
        res = outcome(call, t)
        assert res["handle"] == want, name
        assert outcome(call, t, handle=want) == res, name
        # a handle saved before the apply gives what it gave (Review Focus 3)
        assert outcome(call, t, handle=main_handle("gov")) == before[name], name
    st.move(curated.path, curated.old, None)            # withdrawn: today's ids again
    assert {k: outcome(c, t) for k, c in GOV_CALLS.items()} == before
    assert not curated.fr1_found(t, handle=want)        # and the curated handle still replays


def test_tools_during_a_move_serve_the_old_ids(curated, layers_on):
    t = curated.tools()
    before = {k: outcome(c, t) for k, c in GOV_CALLS.items()}
    base = st.Base(curated.snapshot, curated.old.units, curated.old.graph)
    stopped_move(6, curated.path, curated.new, base)    # every HEAD moved, the journal left
    assert (curated.path / "curation" / "journal.json").exists()
    assert read_units_head(curated.path) == curated.new.units
    assert {k: outcome(c, t) for k, c in GOV_CALLS.items()} == before
    assert curated.fr1_found(t)
    assert st.recover(curated.path) == "finished"
    assert t.unit_search("bridge").units == curated.new.units and not curated.fr1_found(t)


def test_a_call_takes_every_id_from_one_reading(curated, layers_on, monkeypatch):
    """A move that runs right after a call read the ids changes nothing in that call."""
    t = curated.tools()
    before = {k: outcome(c, t) for k, c in GOV_CALLS.items()}
    real, reads = st.read_state, []

    def then_move(*args, **kw):
        out = real(*args, **kw)
        reads.append(out[0])
        if len(reads) == 1:
            with pytest.MonkeyPatch.context() as m:
                m.setattr(st, "read_state", real)
                curated.apply()
        return out

    for name, call in GOV_CALLS.items():
        reads.clear()
        with monkeypatch.context() as m:
            m.setattr(st, "read_state", then_move)
            assert outcome(call, t) == before[name], name
        assert reads == [curated.old], name
        assert serving(curated.path) == curated.new
        st.move(curated.path, curated.old, None)


def test_a_call_with_a_handle_reads_no_curation_state(curated, monkeypatch):
    def fail(*args, **kw):
        raise AssertionError("the handle names every id")

    monkeypatch.setattr(st, "read_state", fail)
    t = curated.tools()
    for name in ("search", "unit_search", "graph_find", "sql"):
        assert outcome(GOV_CALLS[name], t, handle=main_handle("gov"))["handle"] == \
            main_handle("gov"), name


def test_after_a_new_ingest_the_set_does_not_apply(curated):
    """The set was applied to another snapshot: the derived data is served, with no curation id
    (Review Focus 2); a handle from before the ingest still gives the curated results."""
    curated.apply()
    find = {"pattern": "Smith River", "filters": LATER}
    before = tools.Tools(curated.path).grep(**find)
    assert gf.DOC_FR1 not in {m.doc_id for m in before.matches}
    s = Store.create(curated.path)
    for document, raw in gf.GOV_DOCS[:-1]:
        s.add(document, raw)
    s.commit()
    new = Store.open(curated.path)
    assert new.snapshot_id != curated.snapshot
    ap.write_overlay(new.path, ap.derive(new, uf.UNITS_GOV_CONFIG)[0])
    derived = ap.load_overlay(new.path, new.snapshot_id, curation=None).overlay_id
    t = tools.Tools(new.path)

    def check(units: str | None) -> None:
        res = t.grep(**find)
        assert gf.DOC_FR1 in {m.doc_id for m in res.matches}
        assert "curation" not in res.handle and res.handle["applicability"] == derived
        assert res.handle["units"] == units and res.handle["graph"] is None
        assert t.grep(**find, handle=res.handle) == res

    check(None)                             # the units of the older snapshot are not the store's
    with pytest.raises(ToolError) as e:
        t.unit_search("bridge")
    assert str(e.value) == NO_UNITS.format(new.snapshot_id[:12])
    (new.path / "tables" / "HEAD").unlink()                 # the older snapshot's tables
    units = build_units(new.path, "gov").units_id           # the new snapshot's, uncurated
    (new.path / "units" / "HEAD").write_text(f"{units}\n")
    check(units)
    assert t.grep(**find, handle=before.handle) == before


# -- damaged state: the call is refused, never served from the derived data ----------------------

def _set_file(c: Curated) -> Path:
    return c.path / "curation" / "sets" / f"{c.new.curation}.json"


DAMAGE = {
    "journal": lambda c: (c.path / "curation" / "journal.json").write_bytes(b'{"token"'),
    "HEAD damaged": lambda c: (c.path / "curation" / "HEAD").write_bytes(b"\xff\n"),
    "HEAD empty": lambda c: (c.path / "curation" / "HEAD").write_bytes(b""),
    "HEAD gone": lambda c: (c.path / "curation" / "HEAD").unlink(),
    "HEAD names no set": lambda c: (c.path / "curation" / "HEAD").write_text("a" * 64),
    "HEAD is a directory": lambda c: ((c.path / "curation" / "HEAD").unlink(),
                                      (c.path / "curation" / "HEAD").mkdir()),
    "base damaged": lambda c: (c.path / "curation" / "base.json").write_bytes(b"{}"),
    "base gone": lambda c: (c.path / "curation" / "base.json").unlink(),
    "set gone": lambda c: _set_file(c).unlink(),
    "set altered": lambda c: _set_file(c).write_bytes(_set_file(c).read_bytes() + b" "),
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_curation_state_refuses_every_call_without_a_handle(damage, curated,
                                                                      layers_on):
    curated.apply()
    t = curated.tools()
    want = {k: outcome(c, t) for k, c in GOV_CALLS.items()}
    handle = want["search"]["handle"]
    DAMAGE[damage](curated)
    for name, call in GOV_CALLS.items():        # on a Tools that holds everything in its caches
        with pytest.raises(ToolError, match="curation|decision set"):
            call(t)
        line = json.loads(t.log_path.read_text().splitlines()[-1])
        assert line["error"] and line["results"] == [], name
    with pytest.raises(ToolError):
        handles.resolve(curated.path, None)
    if damage.startswith("set"):                        # the handle's own part is gone
        with pytest.raises(ToolError, match="^handle no longer available: curation$"):
            GOV_CALLS["search"](t, handle=handle)
    else:                                               # a handle names its parts itself
        assert {k: outcome(c, t, handle=handle) for k, c in GOV_CALLS.items()} == want


def test_a_caller_without_access_is_denied_before_the_curation_state_is_read(curated):
    curated.apply()
    DAMAGE["HEAD damaged"](curated)
    t = tools.Tools(curated.path, acl=True, caller="user:ghost", clock=lambda: NOW)
    with pytest.raises(tools.AccessDenied, match="F4"):
        t.search("bridge")


def test_damaged_units_of_the_set_in_force_do_not_give_the_derived_dates(curated):
    """The units name the dates of the set (ruling 30), so a call without a handle is refused; a
    handle names them itself."""
    curated.apply()
    h = {**curated.tools().search("Smith River", filters=LATER).handle,
         "units": None, "unit_index": None, "graph": None}
    units_manifest_path(curated.path, curated.new.units).unlink()
    t = curated.tools()
    with pytest.raises(ToolError, match="no units in use say which are the validity dates"):
        t.search("Smith River", filters=LATER)
    res = t.search("Smith River", filters=LATER, handle=h)
    assert gf.DOC_FR1 not in {h.doc_id for h in res.hits} and res.handle == h


def test_units_of_no_set_are_served_as_derived(curated):
    """units/HEAD moved to an uncurated build beside a set in force: one consistent derived
    state, and the results carry no curation id."""
    curated.apply()
    for part, i in (("units", curated.old.units), ("graph", curated.old.graph)):
        (curated.path / part / "HEAD").write_text(f"{i}\n")
    t = curated.tools()
    assert t.search("Smith River").handle == main_handle("gov") and curated.fr1_found(t)


@pytest.mark.parametrize("content", [None, b"", b"\xff\xfe\n", b"nothing\n", b"a" * 64, "dir"])
def test_a_missing_damaged_or_foreign_units_or_graph_head_is_none(content, gov_store, tmp_path):
    path = tmp_path / "s"
    shutil.copytree(gov_store.path, path)
    snap, h = gov_store.snapshot_id, main_handle("gov")

    def spoil(part):
        head = path / part / "HEAD"
        head.unlink()
        if content == "dir":
            head.mkdir()
        elif content is not None:
            head.write_bytes(content)

    spoil("graph")
    assert handles.graph_head(path, snap) is None and handles.units_head(path, snap) == h["units"]
    assert handles.current(path, snap).model_dump() == {**h, "graph": None}
    spoil("units")
    assert handles.units_head(path, snap) is None and handles.graph_head(path, snap) is None
    assert handles.current(path, snap).model_dump() == {
        **h, "graph": None, "units": None, "unit_index": None}
    assert tools.Tools(path).search("bridge").hits


# -- the other readers -------------------------------------------------------------------------

def test_overlay_file_is_the_curated_one_only_when_there_is_one(curated):
    p, s, c = curated.path, curated.snapshot, curated.new.curation
    assert ap.overlay_file(p, s, None) == ap.overlay_path(p, s)
    id_ = load_units_manifest(p, curated.new.units).applicability
    assert ap.overlay_file(p, s, c, id_) == curated_overlay_path(p, s, c, id_)
    none = st.write_set(p, DecisionSet(format_version="0.1", proposals=[]))     # ends no document
    assert ap.overlay_file(p, s, none) == ap.overlay_path(p, s)
    derived, own = ap.load_overlay(p, s, curation=None), ap.load_overlay(p, s, id_, curation=c)
    assert derived.records[gf.DOC_FR1].valid_to is None
    assert own.records[gf.DOC_FR1].valid_to.isoformat() == "2026-02-01"
    assert ap.load_overlay(p, s, own.overlay_id, curation=c).records == own.records
    with pytest.raises(CurationStateError):
        ap.overlay_file(p, s, "../../x")


def test_a_graph_build_reads_the_overlay_of_its_units(curated):
    assert load_ctx(graph_inputs(curated.path)).applicability.records[
        gf.DOC_FR1].valid_to is None
    curated.apply()
    assert load_ctx(graph_inputs(curated.path)).applicability.records[
        gf.DOC_FR1].valid_to.isoformat() == "2026-02-01"


def test_facets_read_the_overlay_of_the_graph(curated):
    """An issuer changed in the curated overlay tells which overlay the facets read."""
    p, s = curated.path, curated.snapshot
    c = "e" * 64
    dates = curate_overlay(p, s, c, gf.DOC_FR1, issuer="Curated Agency")
    tid = main_handle("gov")["tables"]
    derived = facets.facet_rows(p, "gov", s, tid, curation=None)["agency"][gf.DOC_FR1]
    own = facets.facet_rows(p, "gov", s, tid, curation=c, dates=dates)["agency"][gf.DOC_FR1]
    with pytest.raises(TypeError, match="curation"):
        facets.facet_rows(p, "gov", s, tid)
    assert [v for v, _ in own] == ["Curated Agency"] != [v for v, _ in derived]
    assert facets.facet_rows(p, "gov", s, tid, curation=None)["agency"][gf.DOC_FR1] == derived
    # other dates of the same set are other facets
    other = curate_overlay(p, s, c, gf.DOC_FR1, issuer="Other Agency")
    assert facets.facet_rows(p, "gov", s, tid, curation=c, dates=other)["agency"][gf.DOC_FR1][0][
        0] == "Other Agency"
    for graph_id, want in ((curated.old.graph, derived[0][0]), *(
            (curate_graph(p, curated.old.graph, curate_units(p, curated.old.units, c, d), c), a)
            for d, a in ((dates, "Curated Agency"), (other, "Other Agency")))):
        g = load(p, graph_id)
        view = visible(g, None, as_of=None, include_superseded=True, known_at=None)
        agency = next(f for f in facets.view_facets(p, g, view) if f.facet == "agency")
        assert agency.values[gf.DOC_FR1] == (want,)
    # what the operator reads comes from the graph in force, the old one during a move
    c = curated.new.curation
    units = curate_units(p, curated.old.units, c, curate_overlay(
        p, s, c, gf.DOC_FR1, issuer="In Force"))
    new = Ids(c, units, curate_graph(p, curated.old.graph, units, c))
    values = ("In Force",)
    assert facets.facet_values(p, "gov", "agency")[gf.DOC_FR1] != values
    base = st.Base(s, curated.old.units, curated.old.graph)
    stopped_move(6, p, new, base)
    assert facets.facet_values(p, "gov", "agency")[gf.DOC_FR1] != values
    st.recover(p)
    assert facets.facet_values(p, "gov", "agency")[gf.DOC_FR1] == values


def test_the_gate_reads_the_overlay_of_its_units(tmp_path):
    from adr_store.bindings.manifest import load_bindings, read_bindings_head, write_bindings
    from adr_store.gate.server import load_enforcement

    store = uf.make_units_built_with_bindings(tmp_path / "s")
    bid, units = read_bindings_head(store.path), read_units_head(store.path)
    assert load_enforcement(store.path, bid).envelopes[uf.DOC_117_NEW].valid_to is None
    new = curate(store, Ids(None, units, None), uf.DOC_117_NEW, "2026-12-01")
    m, bindings = load_bindings(store.path, bid)
    cid, _ = write_bindings(store.path, m.snapshot, new.units, m.tables_id, list(bindings),
                            known_draws=m.known_draws)
    enf = load_enforcement(store.path, cid)
    assert enf.envelopes[uf.DOC_117_NEW].valid_to.isoformat() == "2026-12-01"
    assert load_enforcement(store.path, bid).envelopes[uf.DOC_117_NEW].valid_to is None


def test_units_of_another_set_are_refused(curated):
    curated.apply()
    other = curate_units(curated.path, curated.old.units, "d" * 64, None)
    (curated.path / "units" / "HEAD").write_text(f"{other}\n")
    with pytest.raises(ToolError, match=f"units {other[:12]} are of decision set dddddddddddd"):
        curated.tools().search("bridge")


def test_a_graph_of_another_set_than_its_units_is_not_the_stores(curated):
    curated.apply()
    g = curate_graph(curated.path, curated.old.graph, curated.new.units, None)
    (curated.path / "graph" / "HEAD").write_text(f"{g}\n")
    assert handles.graph_head(curated.path, curated.snapshot) is None
    res = curated.tools().search("bridge")
    assert res.handle["graph"] is None and res.handle["units"] == curated.new.units


def test_a_move_refuses_a_head_it_cannot_read(curated):
    """A reader takes such a HEAD as none; a move would lose what it replaces."""
    head = curated.path / "graph" / "HEAD"
    head.unlink()
    head.mkdir()
    assert serving(curated.path) == Ids(None, curated.old.units, None)
    with pytest.raises(CurationStateError, match="graph/HEAD is unreadable"):
        curated.apply()
    assert serving(curated.path) == Ids(None, curated.old.units, None)
