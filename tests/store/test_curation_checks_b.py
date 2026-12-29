"""The audit checks on conflicts, store parts and golden items, and their planted faults (Phase 6
spec §5; criteria A1 and A2)."""

import hashlib
import json
import re
import shlex
import shutil
from contextlib import contextmanager, suppress
from datetime import UTC, date, datetime
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest

from adr_eval import phase4
from adr_eval.cache import Cache
from adr_eval.golden import graph as golden_graph
from adr_eval.golden.units import PROCEDURE_CORPORA, ProcedureItem
from adr_eval.llm import CachedStubClient
from adr_eval.models import GoldenItem, Provenance, load_items
from adr_eval.probes import curation_faults as cf
from adr_eval.runner import RunError
from adr_store import acl, cli, tools
from adr_store import applicability as ap
from adr_store.curation import config as cc
from adr_store.curation import model as cm
from adr_store.curation import state as cs
from adr_store.curation.checks import CHECKS, STEWARD_ONLY, AuditCtx, load_audit_ctx, parts
from adr_store.curation.checks.parts import stale_parts
from adr_store.curation.state import serving
from adr_store.graph.overlay import load_graph_manifest
from adr_store.records import canonical_json
from adr_store.store import Store, StoreError, write_atomic
from adr_store.tables import extract
from adr_store.tables import overlay as to
from adr_store.tables.contracts import load_contracts, validate_row
from adr_store.tables.provenance import RowRecord, null_prov, reslice, value_prov
from adr_store.units import overlay as uo
from adr_store.units.build import span_problems
from adr_store.units.contracts import load_unit_contracts, validate_unit
from adr_store.units.envelope import text_sha256
from tests.store import curation_fixtures as cx
from tests.store import graph_fixtures as gf
from tests.store import units_fixtures as uf
from tests.store.tables_fixtures import fr_doc
from tests.store.test_curation_checks_a import audit, envelope, names, tree

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy

SEED = 20261228
CHECKS_B = ["definition_conflict", "duplicate_unit", "value_conflict", "stale_part",
            "stale_golden"]
CORPORA = ("gov", "research", "bench")
# (the store of `audited_stores`, the check): only `drawbridge` has the tables of value_conflict
HOLDS = [("gov", "definition_conflict"), ("drawbridge", "value_conflict"),
         *((c, k) for k in ("duplicate_unit", "stale_part", "stale_golden") for c in CORPORA)]


@pytest.fixture
def research_store(audited_stores) -> Store:
    return audited_stores("research")


def golden_audit(path, **kw) -> dict[str, cm.Finding]:
    """`audit` with the golden file of the scratch copy."""
    return audit(path, golden=path / cf.GOLDEN, **kw)


# -- planted faults (A1, A2) ---------------------------------------------------------------------

@pytest.mark.parametrize("store,check", HOLDS)
def test_planted_faults_are_all_found_and_near_misses_are_not(store, check, store_copy):
    path = store_copy(store)
    before = golden_audit(path)
    planted = cf.plant(path, check, 3, SEED)
    after_plant = golden_audit(path)
    near = cf.near_misses(path, check, 3, SEED)
    after = golden_audit(path)
    assert [p.near_miss for p in planted + near] == [False] * 3 + [True] * 3
    assert len({str(p.key) for p in planted + near}) == 6
    new = [f for i, f in after.items() if i not in before]
    for p in planted:
        assert [f.check for f in new if names(f, p)] == [check], p
    assert len(new) == 3                                    # no other check fires
    assert set(after) == set(after_plant)                   # and none for a near miss
    assert not [f for f in after.values() for p in near if names(f, p)]
    assert set(before) <= set(after)


@pytest.mark.parametrize("store,check", [h for h in HOLDS if h[1] in CHECKS_B[:3]])
def test_a_planted_store_is_consistent_and_holds_what_a_build_could_write(store, check,
                                                                         store_copy):
    path = store_copy(store)
    old = serving(path)
    cf.plant(path, check, 3, SEED)
    cf.near_misses(path, check, 3, SEED)
    assert serving(path).units != old.units
    assert stale_parts(path) == []
    ctx = load_audit_ctx(path, docs=None, as_of=cf.AS_OF)
    contracts, known = load_unit_contracts(), {u.unit_id for u in ctx.units}
    assert len(known) == len(ctx.units)
    for u in ctx.units:
        text = ctx.store.text(u.doc_id)
        assert validate_unit(contracts[u.type], u) == [] == span_problems(u, text)
        links = [u.applicability.supersedes, u.applicability.superseded_by]
        if u.type == "concept":
            first, d = u.source_refs[0], u.body["definition"]
            assert [first.start, first.end] == d["span"]
            assert text_sha256(d["text"]) == u.hashes["text"]
            assert u.unit_id.split("/")[-2] == u.version == u.hashes["text"][:12]
            links += u.body["broader"] + u.body["narrower"]
        if u.type == "rule_card":
            links += [e["unit_id"] for e in u.body["closure"]] + u.body["defined_terms"]
            links += [x["target_unit"] for x in u.body["cross_refs"]]
        assert {i for i in links if i is not None} <= known
    linked = {d: e.model_dump() | {"superseded_by": None, "supersedes": None}
              for d, e in ctx.envelopes.items()}
    ap._link_chains(linked, {d: [] for d in linked})
    assert linked == {d: e.model_dump() for d, e in ctx.envelopes.items()}
    for table, rows in ctx.tables.items():
        c = load_contracts()[table]
        for r in rows:
            assert validate_row(c, r) == []
            for column, prov in r.prov.items():
                if isinstance(prov, list) or prov.span is None or not prov.spec_id.startswith(
                        ("bridge.", "structure.")):
                    continue
                assert reslice(ctx.store.text(prov.doc_id), prov, r.row[column])


@pytest.mark.parametrize("store,check", HOLDS)
def test_planting_is_seeded(store, check, audited_stores, tmp_path):
    source = audited_stores(store).path
    before = tree(source)

    def run(name: str, seed: int):
        path = cf.scratch_copy(source, tmp_path / name)
        return (cf.plant(path, check, 2, seed), cf.near_misses(path, check, 2, seed),
                {k: v for k, v in tree(path).items() if k != cf.MARKER})

    assert run("a", SEED) == run("b", SEED) != run("c", SEED + 1)
    assert tree(source) == before


@pytest.mark.parametrize("store,check", [h for h in HOLDS if h[1] != "stale_golden"])
def test_asking_for_more_than_there_is_changes_nothing(store, check, store_copy):
    path = store_copy(store)
    before = tree(path)
    for make in (cf.plant, cf.near_misses):
        with pytest.raises(ValueError, match="not 9999"):
            make(path, check, 9999, SEED)
    assert tree(path) == before


def test_what_each_corpus_can_hold(gov_store_copy, store_copy):
    want = {("gov" if s == "drawbridge" else s, c) for s, c in HOLDS}
    assert {(c, k) for c in CORPORA for k in CHECKS_B if cf.can_hold(c, k)} == want
    for corpus in ("research", "bench"):
        for check in ("definition_conflict", "value_conflict"):
            with pytest.raises(ValueError, match="cannot hold"):
                cf.plant(store_copy(corpus), check, 1, SEED)
            shutil.rmtree(gov_store_copy.parent / corpus)
    with pytest.raises(ValueError, match="holds 0"):        # gov, but without the two tables
        cf.plant(gov_store_copy, "value_conflict", 1, SEED)


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("corpus", ["gov", "bench"])
def test_any_four_stale_parts_of_one_copy_are_found(corpus, seed, store_copy):
    path = store_copy(corpus)
    planted = cf.plant(path, "stale_part", 4, seed)
    found = stale_parts(path)
    assert len(found) == 4
    assert all(sum(names(f, p) for f in found) == 1 for p in planted)


def test_all_checks_are_registered_and_two_are_for_stewards():
    assert set(CHECKS) == set(cm.SEVERITY)
    assert STEWARD_ONLY == ("stale_part", "stale_golden")


# -- definition_conflict and duplicate_unit ------------------------------------------------------

A, B, C = "a" * 64, "b" * 64, "c" * 64
DAY = date(2026, 6, 1)


def context(units, *envelopes, docs=None, include_superseded=False, **kw) -> AuditCtx:
    """A context of units made by hand, with only those of `docs`, as `load_audit_ctx` gives it."""
    seen = [u for u in units if docs is None or u.doc_id in docs]
    return AuditCtx(store=SimpleNamespace(text=lambda doc_id: "x" * 2000), corpus="gov",
                    units=seen, envelopes={e.doc_id: e for e in envelopes}, docs=docs, as_of=DAY,
                    include_superseded=include_superseded, **{"tables": {}} | kw)


def concept(doc_id: str, text: str, *, label="Draw", kind="part", ref="33 CFR part 117"):
    u = uf.sample_unit("concept", ref=f"concept:{ref}:{label.lower()}", doc_id=doc_id, text=text)
    return u.model_copy(update={"body": u.body | {
        "pref_label": label, "scope": {"kind": kind, "ref": ref},
        "definition": {"text": text, "span": [0, len(text)]}}})


def run(check: str, ctx: AuditCtx) -> list[cm.Finding]:
    return CHECKS[check](ctx)


def test_two_definitions_in_one_scope_are_a_conflict():
    units = [concept(A, "Draw means this."), concept(B, "Draw means that.", label=" DRAW. ")]
    (f,) = run("definition_conflict", context(units))
    assert f.finding_id == cm.finding_id("definition_conflict",
                                         ["draw", "part", "33 CFR part 117"])
    assert (f.severity, f.repair) == ("error", ["retire", "waive"])
    assert sorted(f.subject["unit_ids"]) == sorted(u.unit_id for u in units)
    assert sorted(s.doc_id for s in f.evidence) == [A, B]
    assert all((s.start, s.end) == (0, 16) for s in f.evidence)


def test_same_label_in_two_scopes_is_not_a_conflict():
    first = concept(A, "Draw means this.")
    for other in ({"ref": "33 CFR part 118"}, {"kind": "section"}, {"label": "Drawtender"}):
        assert run("definition_conflict", context([first, concept(B, "Another.", **other)])) == []


def test_one_definition_written_twice_is_not_a_conflict():
    units = [concept(A, "Draw means this."), concept(B, "Draw  means\n this. ")]
    assert run("definition_conflict", context(units)) == []


def test_three_definitions_give_one_conflict_with_every_member():
    units = [concept(A, "One."), concept(B, "Two."), concept(C, "One.")]
    (f,) = run("definition_conflict", context(units))
    assert sorted(f.subject["unit_ids"]) == sorted(u.unit_id for u in units)


def test_three_copies_give_one_finding_with_three_members():
    units = [uf.sample_unit(doc_id=d, text="One text.") for d in (A, B, C)]
    (f,) = run("duplicate_unit", context(units))
    assert f.finding_id == cm.finding_id("duplicate_unit",
                                         ["rule_card", units[0].hashes["text"]])
    assert (f.severity, f.repair) == ("info", ["retire", "waive"])
    assert sorted(f.subject["unit_ids"]) == sorted(u.unit_id for u in units)
    assert sorted(s.doc_id for s in f.evidence) == [A, B, C]


def test_a_text_twice_in_one_document_or_in_two_types_is_no_duplicate():
    one = uf.sample_unit(doc_id=A, text="One text.")
    twice = uf.sample_unit(doc_id=A, text="One text.", ref="33 CFR 117.5")
    other_type = uf.sample_unit("concept", ref="concept:x", doc_id=B, text="One text.")
    assert run("duplicate_unit", context([one, twice, other_type])) == []


@pytest.mark.parametrize("check,texts", [("duplicate_unit", ("One.", "One.", "One.")),
                                         ("definition_conflict", ("One.", "Two.", "Three."))])
def test_duplicate_id_does_not_change_when_a_member_is_hidden(check, texts):
    units = [concept(d, t) for d, t in zip((A, B, C), texts, strict=True)]
    (whole,) = run(check, context(units))
    (part,) = run(check, context(units, docs=frozenset({A, C})))
    assert part.finding_id == whole.finding_id
    # what is said of the rest is what a store of only those documents says
    (only,) = run(check, context([units[0], units[2]]))
    assert part == only != whole
    assert B not in part.model_dump_json() and units[1].unit_id not in part.model_dump_json()
    assert run(check, context(units, docs=frozenset({A}))) == []


@pytest.mark.parametrize("check,texts", [("duplicate_unit", ("One.", "One.")),
                                         ("definition_conflict", ("One.", "Two."))])
def test_only_units_in_force_at_once_conflict(check, texts):
    units = [concept(A, texts[0]), concept(B, texts[1])]
    versions = [envelope(A, DAY), envelope(B, None, DAY, newer=A)]
    assert run(check, context(units, *versions)) == []
    # versions of one text that meet were never in force together
    assert run(check, context(units, *versions, include_superseded=True)) == []
    late = [envelope(A, DAY), envelope(B, None, date(2026, 6, 2), newer=A)]
    assert run(check, context(units, *late)) == []
    assert len(run(check, context(units, *late, include_superseded=True))) == 1
    for other in (envelope(B, date(2026, 6, 2)), envelope(B, None, DAY),
                  envelope(B, status="proposed_rule")):
        assert run(check, context(units, envelope(A), other)) == []


def test_a_long_unit_is_quoted_in_part():
    units = [uf.sample_unit(doc_id=d, text="y" * 1500) for d in (A, B)]
    (f,) = run("duplicate_unit", context(units))
    assert [len(s.quote) for s in f.evidence] == [400, 400]


@pytest.mark.parametrize("docs", [None, frozenset({cx.DEFINITIONS[1][0].doc_id, cx.DOC_NEW})])
def test_planted_conflicts_seen_by_a_caller(docs, gov_store_copy):
    """A caller who sees only one member of each conflict is told of none."""
    for check in ("definition_conflict", "duplicate_unit"):
        cf.plant(gov_store_copy, check, 3, SEED)
    found = [f for f in audit(gov_store_copy, docs=docs).values()
             if f.check in ("definition_conflict", "duplicate_unit")]
    assert len(found) == (6 if docs is None else 0)


# -- value_conflict --------------------------------------------------------------------------------

BRIDGES = "drawbridge_bridges"


def row(doc_id: str, version: str, *, draw=1, table=BRIDGES, null=None, **values) -> RowRecord:
    """A row of 33 CFR 117.821 whose values stand at the start of the text."""
    data = {"section": "117.821", "version": version} | (
        {"draw": draw} if table == BRIDGES else {}) | values
    return RowRecord(doc_id=doc_id, row=data, prov={
        c: null_prov(doc_id, "bridge.x@1", null or "absent") if v is None else
        [value_prov(doc_id, "bridge.x@1", (0, 5)) for _ in v] if isinstance(v, list) else
        value_prov(doc_id, "bridge.x@1", (0, 5)) for c, v in data.items()})


def rows_context(rows, *envelopes, table=BRIDGES, docs=None, repeated=(), **kw) -> AuditCtx:
    return context([], *envelopes, docs=docs, duplicate_keys={table: [
        r for r in repeated if docs is None or r["doc_id"] in docs]}, tables={table: [
            r for r in rows if docs is None or r.doc_id in docs]}, **kw)


def test_two_values_for_one_draw_are_a_conflict():
    rows = [row(A, "2025", notice_hours=2, mile=3.4), row(B, "2026", notice_hours=4, mile=3.4)]
    (f,) = run("value_conflict", rows_context(rows))
    assert f.finding_id == cm.finding_id("value_conflict", [BRIDGES, ["117.821", 1],
                                                            "notice_hours"])
    assert (f.severity, f.repair) == ("error", ["waive"])
    assert [(v["doc_id"], v["version"], v["value"]) for v in f.subject["values"]] == [
        (A, "2025", 2), (B, "2026", 4)]
    assert [s.doc_id for s in f.evidence] == [A, B]
    assert "2 (2025)" in f.detail and "4 (2026)" in f.detail


def test_each_differing_column_is_a_finding_and_a_null_is_a_value():
    rows = [row(A, "2025", notice_hours=None, closed_periods=["7 a.m."]),
            row(B, "2026", notice_hours=4, closed_periods=["8 a.m."])]
    found = run("value_conflict", rows_context(rows))
    assert {f.subject["column"] for f in found} == {"notice_hours", "closed_periods"}
    for f in found:                         # a null has no span: its row's section stands for it
        assert {s.doc_id for s in f.evidence} == {A, B}


def test_other_draws_columns_and_tables_are_no_conflict():
    old = row(A, "2025", notice_hours=2)
    for other in (row(B, "2026", draw=2, notice_hours=4),
                  row(B, "2026", notice_hours=2),
                  row(B, "2026", notice_hours=2, unlisted=1)):
        assert run("value_conflict", rows_context([old, other])) == []
    listed = [row(A, "2025", notice_hours=2), row(B, "2026", notice_hours=4)]
    assert run("value_conflict", rows_context(listed, table="waterways")) == []


def test_two_versions_of_one_row_with_only_one_in_force_are_not_a_conflict():
    rows = [row(A, "2025", notice_hours=2), row(B, "2026", notice_hours=4)]
    versions = [envelope(A, None, DAY, newer=B), envelope(B, DAY)]
    assert run("value_conflict", rows_context(rows, *versions)) == []
    assert run("value_conflict", rows_context(rows, *versions, include_superseded=True)) == []
    assert run("value_conflict", rows_context(rows, envelope(A, None, DAY), envelope(B))) == []
    assert len(run("value_conflict", rows_context(rows, envelope(A), envelope(B)))) == 1


def test_a_rejected_repeated_key_is_a_conflict():
    again = {"doc_id": A, "key": {"section": "117.821", "version": "2026", "draw": 1}}
    rows = [row(A, "2026", notice_hours=2)]
    (f,) = run("value_conflict", rows_context(rows, repeated=[again]))
    assert f.finding_id == cm.finding_id("value_conflict", [BRIDGES, ["117.821", 1], None])
    assert "rejected" in f.detail and f.evidence == []
    assert f.subject["rows"] == [{"doc_id": A, "version": "2026"}] * 2
    assert run("value_conflict", rows_context(rows, envelope(A, None, DAY), repeated=[again])) == []


def test_a_rejection_that_a_hidden_document_caused_is_not_told():
    again = {"doc_id": B, "key": {"section": "117.821", "version": "2026", "draw": 1}}
    rows = [row(A, "2026", notice_hours=2)]
    assert len(run("value_conflict", rows_context(rows, repeated=[again]))) == 1
    for docs in ({A}, {B}):
        assert run("value_conflict", rows_context(rows, repeated=[again], docs=docs)) == []
    # two rejected rows, of which a store without A would have kept one: the same finding
    both = [again, again | {"doc_id": C}]
    (f,) = run("value_conflict", rows_context(rows, repeated=both, docs={B, C}))
    assert [f] == run("value_conflict", rows_context([row(B, "2026", notice_hours=9)],
                                                     repeated=both[1:]))


def rejected_rows(path) -> list[dict]:
    """The rows the reports of the tables in force list as rejected: each is counted by the
    manifest and has the key of a stored row."""
    m, out = to.load_manifest(path, to.read_head(path)), []
    for t in m.tables:
        report = json.loads((path / "tables" / m.snapshot / t.file).with_suffix(
            ".report.json").read_bytes())
        assert len(report["rejected"]) == t.rejected
        rows = [r.row for r in to.load_rows(path, m, t.table)]
        for r in report["rejected"]:
            assert any(all(row[k] == v for k, v in r["key"].items()) for row in rows)
        out += report["rejected"]
    return out


def test_both_kinds_of_value_conflict_are_planted(store_copy):
    """Two values of one draw, and a draw of which the tables build rejected a second row; the
    near misses made after them add no finding."""
    path = store_copy("drawbridge")
    planted = cf.plant(path, "value_conflict", 20, SEED)
    found = run("value_conflict", load_audit_ctx(path, docs=None, as_of=cf.AS_OF))
    assert len(found) == 20 and all(sum(names(f, p) for f in found) == 1 for p in planted)
    again = sum(p.key["column"] is None for p in planted)
    assert 5 < again < 15
    assert [r["problems"] for r in rejected_rows(path)] == [["duplicate key"]] * again
    near = cf.near_misses(path, "value_conflict", 8, SEED)
    assert {p.key["column"] is None for p in near} == {True, False}
    assert run("value_conflict", load_audit_ctx(path, docs=None, as_of=cf.AS_OF)) == found


def test_a_rejected_row_that_is_no_conflict_is_a_near_miss(store_copy):
    """One rejected for another reason, and a second row of a draw in an older version. (The one
    older version here is in force again in a copy with planted conflicts.)"""
    path = store_copy("drawbridge")
    near = cf.near_misses(path, "value_conflict", 16, SEED)
    ctx = load_audit_ctx(path, docs=None, as_of=cf.AS_OF)
    assert run("value_conflict", ctx) == []
    rejected = rejected_rows(path)
    assert len(rejected) == sum(p.key["column"] is None for p in near)
    twice = [r for r in rejected if r["problems"] == ["duplicate key"]]
    assert 0 < len(twice) < len(rejected)
    assert all(ctx.envelopes[r["doc_id"]].superseded_by for r in twice)


def test_value_conflict_is_silent_without_the_drawbridge_tables(gov_store):
    ctx = load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF)
    assert ctx.tables and BRIDGES not in ctx.tables and ctx.duplicate_keys == {}
    assert run("value_conflict", ctx) == []


def _reject(path, table: str, entry: dict) -> None:
    """Rewrite the tables build in force as one that rejected `entry` too."""
    tables_id = to.read_head(path)
    m = to.load_manifest(path, tables_id)
    files = [t.model_copy(update={"rejected": t.rejected + 1}) if t.table == table else t
             for t in m.tables]
    file = path / "tables" / m.snapshot / next(t.file for t in m.tables if t.table == table)
    report = file.with_suffix(".report.json")
    data = json.loads(report.read_bytes())
    data["rejected"].append(entry)
    report.write_text(json.dumps(data))
    new, _ = to.write_manifest(path, m.model_copy(update={"tables": files}))
    to._set_head(path, new)


def test_the_repeated_keys_of_the_tables_report_are_read(store_copy):
    path = store_copy("drawbridge")
    key = {"section": "117.901", "version": uf.ECFR_NEW, "draw": 1}
    _reject(path, BRIDGES, {"doc_id": uf.DOC_117_NEW, "key": key, "problems": ["duplicate key"]})
    _reject(path, "waterways", {"doc_id": uf.DOC_117_NEW, "key": {"key": "x"},
                                "problems": ["duplicate key"]})
    ctx = load_audit_ctx(path, docs=None, as_of=cf.AS_OF)
    assert ctx.duplicate_keys == {BRIDGES: [{"doc_id": uf.DOC_117_NEW, "key": key}]}
    (f,) = run("value_conflict", ctx)
    assert f.subject["key"] == ["117.901", 1]
    assert load_audit_ctx(path, docs=frozenset({uf.DOC_117_OLD}), as_of=cf.AS_OF
                          ).duplicate_keys == {}
    # a row that was rejected for another reason is not a second row of the draw
    _reject(path, "drawbridge_sections", {"doc_id": uf.DOC_117_NEW, "key": {
        "section": "117.901", "version": uf.ECFR_NEW}, "problems": ["heading: expected text"]})
    assert len(run("value_conflict", load_audit_ctx(path, docs=None, as_of=cf.AS_OF))) == 1


def _put_rows(path, table: str, rows: list[RowRecord]) -> None:
    """Put a tables build of the store's snapshot in force whose `table` holds `rows`, whatever
    they are."""
    m = to.load_manifest(path, to.read_head(path))
    snapshot = Store.open(path).snapshot_id
    if snapshot != m.snapshot:
        shutil.copytree(path / "tables" / m.snapshot, path / "tables" / snapshot)
        m = m.model_copy(update={"snapshot": snapshot})
    old = next(t for t in m.tables if t.table == table)
    data = b"".join(canonical_json(r) for r in rows)
    sha = hashlib.sha256(data).hexdigest()
    new = old.model_copy(update={"sha256": sha, "rows": len(rows), "rejected": 0,
                                 "file": f"{table}-v{old.contract_version}-{sha[:16]}.jsonl"})
    file = path / "tables" / m.snapshot / new.file
    file.write_bytes(data)
    file.with_suffix(".report.json").write_text('{"rejected": []}')
    tables_id, _ = to.write_manifest(path, m.model_copy(update={
        "tables": [new if t is old else t for t in m.tables]}))
    to._set_head(path, tables_id)


def _bridges(path) -> list[RowRecord]:
    return to.load_rows(path, to.load_manifest(path, to.read_head(path)), BRIDGES)


def _with_row_of(path, doc_id: str) -> list[RowRecord]:
    """Put tables in force that hold and reject a row of `doc_id` too; the rows they had."""
    rows = _bridges(path)
    row = next(r for r in rows if r.doc_id == uf.DOC_117_NEW)
    _put_rows(path, BRIDGES, [*rows, RowRecord(
        doc_id=doc_id, row=row.row | {"version": "2099-01-01", "bridge": "another"},
        prov={c: p.model_copy(update={"doc_id": doc_id}) for c, p in row.prov.items()
              if not isinstance(p, list)})])
    _reject(path, BRIDGES, {"doc_id": doc_id, "problems": ["duplicate key"], "key": {
        k: row.row[k] for k in load_contracts()[BRIDGES].key}})
    return rows


def test_rows_of_documents_that_the_units_snapshot_lacks_are_left_out(store_copy):
    """After an ingest the tables can be built before the units: their rows of a new document have
    no text and no dates in the snapshot that is audited. `stale_part` then reports the units."""
    path = store_copy("drawbridge")
    store = Store.open(path)
    before = store.snapshot_id
    (document, raw) = fr_doc("2026-09999")
    store.add(document, raw)
    after = store.commit()
    rows = _with_row_of(path, document.doc_id)
    ctx = load_audit_ctx(path, docs=None, as_of=cf.AS_OF)
    assert run("value_conflict", ctx) == []
    assert ctx.tables[BRIDGES] == rows and ctx.duplicate_keys == {}
    parts_ = {f.subject["part"]: (f.subject["expected"], f.subject["found"])
              for f in run("stale_part", ctx)}
    assert parts_["units"] == (after, before) and "tables" not in parts_


@pytest.mark.parametrize("docs", [None, frozenset({uf.DOC_117_NEW})])
@pytest.mark.parametrize("rejected", [False, True])
def test_a_row_of_an_absent_document_is_damage_when_the_snapshots_agree(rejected, docs,
                                                                        store_copy):
    path = store_copy("drawbridge")
    rows = _with_row_of(path, "f" * 64)
    if rejected:
        _put_rows(path, BRIDGES, rows)
        _reject(path, BRIDGES, {"doc_id": "f" * 64, "problems": ["duplicate key"], "key": {
            k: rows[0].row[k] for k in load_contracts()[BRIDGES].key}})
    with pytest.raises(StoreError, match=f"{BRIDGES}.*not in.*snapshot.*adr tables build"):
        load_audit_ctx(path, docs=docs, as_of=cf.AS_OF)


@pytest.mark.parametrize("change", [{}, {"draw": None}, {"draw": "1"}])
def test_rows_without_the_key_of_the_contract_are_refused(change, store_copy):
    """A build made before the contract got its key: no hash tells of it."""
    path = store_copy("drawbridge")
    rows = _bridges(path)
    first = {c: v for c, v in rows[0].row.items() if c != "draw"} | change
    _put_rows(path, BRIDGES, [rows[0].model_copy(update={"row": first}), *rows[1:]])
    with pytest.raises(StoreError, match=f"{BRIDGES}.*draw.*adr tables build"):
        load_audit_ctx(path, docs=None, as_of=cf.AS_OF)


@pytest.mark.parametrize("fault", ["missing", "damaged", "short"])
def test_a_tables_report_that_cannot_be_read_is_refused(fault, store_copy):
    path = store_copy("drawbridge")
    _reject(path, BRIDGES, {"doc_id": uf.DOC_117_NEW, "key": {}, "problems": ["duplicate key"]})
    m = to.load_manifest(path, to.read_head(path))
    file = path / "tables" / m.snapshot / next(t.file for t in m.tables if t.table == BRIDGES)
    report = file.with_suffix(".report.json")
    if fault == "missing":
        report.unlink()
    else:
        report.write_text({"damaged": "{", "short": '{"rejected": []}'}[fault])
    with pytest.raises(StoreError, match="report.*adr tables build"):
        load_audit_ctx(path, docs=None, as_of=cf.AS_OF)


# -- stale_part ------------------------------------------------------------------------------------

NOT_COMPARED = "the new build is then promoted without a comparison with the old one"
BUILT = {"tables": "adr tables build", "units": "adr units build", "graph": "adr graph build",
         "index": "adr index STORE --system p1-struct", "curation": "adr curate apply",
         "applicability": "adr applicability derive"}


def only(found: list[cm.Finding], part: str, expected, got) -> cm.Finding:
    (f,) = found
    assert (f.check, f.severity, f.evidence, f.repair) == ("stale_part", "error", [], [])
    assert (f.subject["part"], f.subject["expected"], f.subject["found"]) == (part, expected, got)
    assert f.finding_id == cm.finding_id("stale_part", [part, expected, got])
    assert BUILT[part] in f.detail
    return f


def test_a_whole_store_has_no_stale_part(audited_stores):
    for name in (*CORPORA, "drawbridge"):
        store = audited_stores(name)
        assert stale_parts(store.path) == []
        assert run("stale_part", load_audit_ctx(store.path, docs=None, as_of=cf.AS_OF)) == []


@pytest.mark.parametrize("kind", cf.STALE)
def test_every_stale_part_is_named_with_the_command_that_fixes_it(kind, gov_store_copy):
    p = cf.make_stale(gov_store_copy, [kind], SEED)[0]
    f = only(stale_parts(gov_store_copy), p["part"], p["expected"], p["found"])
    assert f.subject["of"] == kind.split("-")[1]
    # the check of the audit is the same function on the context's store
    assert run("stale_part", load_audit_ctx(gov_store_copy, docs=None, as_of=cf.AS_OF)) == [f]


def test_after_an_ingest_every_part_is_stale(gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    before = store.snapshot_id
    cx.apply(store, old, cx.curate(store, old, cx.DOC_OPEN, "2026-06-01"))
    assert stale_parts(gov_store_copy) == []
    store = Store.open(gov_store_copy)
    store.add(*fr_doc("2026-09999"))
    after = store.commit()
    found = stale_parts(gov_store_copy)
    assert {(f.subject["part"], f.subject["expected"], f.subject["found"]) for f in found} == {
        (p, after, before) for p in ("tables", "units", "graph", "index", "curation")}
    assert [f.finding_id for f in found] == sorted(f.finding_id for f in found)
    assert all(BUILT[f.subject["part"]] in f.detail for f in found)


HEADS = {"tables": "tables/HEAD", "units": "units/HEAD", "graph": "graph/HEAD",
         "curation": "curation/HEAD"}


@pytest.mark.parametrize("text,found", [
    (b"", None), (b"\xff\xfe\n", "\ufffd\ufffd"), (b"no id\n", "no id"),
    (b"0" * 64 + b"\n", "0" * 64), (b"x" * 5000, "x" * 64)])
@pytest.mark.parametrize("part", HEADS)
def test_a_damaged_head_is_reported(part, text, found, gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    cx.apply(store, old, cx.curate(store, old, cx.DOC_OPEN, "2026-06-01"))
    (gov_store_copy / HEADS[part]).write_bytes(text)
    f = only(stale_parts(gov_store_copy), part, None, found)
    assert f.subject["of"] == "HEAD" and "damaged" in f.detail
    assert found == "0" * 64 or f"{part}/HEAD" in f.detail.split(";")[0]


@pytest.mark.parametrize("part", ["tables", "units", "graph"])
def test_a_head_that_is_a_directory_or_names_an_altered_build_is_reported(part, gov_store_copy):
    head = gov_store_copy / HEADS[part]
    id_ = head.read_text().strip()
    build = (gov_store_copy / "graph" / "builds" / id_ if part == "graph" else
             gov_store_copy / part / Store.open(gov_store_copy).snapshot_id)
    data = next(p for p in sorted(build.rglob("*.jsonl")) if p.stat().st_size)
    kept = data.read_bytes()
    data.write_bytes(kept + b"\n")
    only(stale_parts(gov_store_copy), part, None, id_)
    data.write_bytes(kept)
    assert stale_parts(gov_store_copy) == []
    head.unlink()
    head.mkdir()
    only(stale_parts(gov_store_copy), part, None, None)


def test_a_part_that_was_never_built_is_not_stale(gov_store_copy):
    (gov_store_copy / "graph" / "HEAD").unlink()
    (gov_store_copy / "index" / "active.json").unlink()
    assert stale_parts(gov_store_copy) == []
    # but what the units and the graph were built on is missed
    tables = to.read_head(gov_store_copy)
    (gov_store_copy / "tables" / "HEAD").unlink()
    f, = stale_parts(gov_store_copy)
    assert (f.subject["part"], f.subject["expected"], f.subject["found"]) == (
        "units", None, tables)
    assert "adr tables build" in f.detail


@pytest.mark.parametrize("corpus,part", [
    ("gov", "tables"), ("gov", "units"), ("research", "tables"), ("research", "units"),
    ("bench", "units")])
def test_the_named_repair_of_a_head_that_is_gone_builds_that_part(corpus, part, store_copy,
                                                                  procedures, capsys, tmp_path):
    """Not the parts built from it: the graph has no build without units."""
    path = store_copy(corpus)
    (path / part / "HEAD").unlink()
    found = stale_parts(path)
    assert {f.subject["part"] for f in found} == {"tables": {"units", "graph"},
                                                  "units": {"graph"}}[part]
    assert all(f"adr {part} build" in f.detail and "after the repair" not in f.detail
               and NOT_COMPARED in f.detail for f in found)
    repair(path, found[0], capsys, tmp_path / "away")
    assert stale_parts(path) == []


def test_units_built_beside_the_tables_of_another_corpus_are_not_stale(gov_store_copy):
    path = gov_store_copy                   # the units build leaves such tables out
    tables = to.load_manifest(path, to.read_head(path))
    tables_id = cf.copies._put_manifest(path, "tables", "tables", tables,
                                 tables.model_copy(update={"corpus": "research"}))
    cf.copies._put_head(path, "tables", tables_id)
    m = uo.load_units_manifest(path, serving(path).units)
    units = [u.model_copy(update={"tables_id": None}) for u in uo.load_units(path, m)]
    units_id = cf.copies._put_manifest(path, "units", "units", m, m.model_copy(update={
        "tables_id": None, "units": cf.copies._put_units(path, m, units)}))
    cf.copies._put_head(path, "units", units_id)
    graph_id = serving(path).graph
    graph = load_graph_manifest(path, graph_id)
    graph_id = cf.copies._put_graph(path, graph_id, graph.model_copy(update={
        "tables_id": tables_id, "units_id": units_id}))
    cf.copies._put_head(path, "graph", graph_id)
    assert stale_parts(path) == []


def test_an_active_index_whose_own_record_names_another_snapshot_is_stale(gov_store_copy):
    index = gov_store_copy / "index"
    meta = index / json.loads((index / "active.json").read_bytes())["fingerprint"] / "meta.json"
    write_atomic(meta, json.dumps(
        json.loads(meta.read_bytes()) | {"snapshot": "0" * 64}).encode())
    only(stale_parts(gov_store_copy), "index", Store.open(gov_store_copy).snapshot_id, "0" * 64)


@pytest.mark.parametrize("fault", ["empty", "list", "field", "no such index"])
def test_a_damaged_active_index_is_reported(fault, gov_store_copy):
    path = gov_store_copy / "index" / "active.json"
    active = json.loads(path.read_bytes())
    path.write_text({"empty": "", "list": "[]",
                     "field": json.dumps(active | {"snapshot": 5}),
                     "no such index": json.dumps(active | {"fingerprint": "0" * 64})}[fault])
    f, = stale_parts(gov_store_copy)
    named = {"field": active["fingerprint"], "no such index": "0" * 64}.get(fault)
    assert (f.subject["part"], f.subject["expected"], f.subject["found"]) == ("index", None, named)
    assert "damaged" in f.detail and "adr index" in f.detail


@pytest.mark.parametrize("fault", ["missing", "other"])
def test_an_overlay_other_than_the_one_the_units_name_is_reported(fault, gov_store_copy):
    """The audit's context refuses such a store; this check still reads it."""
    path = ap.overlay_path(gov_store_copy, Store.open(gov_store_copy).snapshot_id)
    named = hashlib.sha256(path.read_bytes()).hexdigest()
    path.unlink()
    if fault == "other":
        path.write_bytes(b"{}\n")
    with pytest.raises(StoreError):
        load_audit_ctx(gov_store_copy, docs=None, as_of=cf.AS_OF)
    f = only(stale_parts(gov_store_copy), "applicability", named, None if fault == "missing" else
             hashlib.sha256(b"{}\n").hexdigest())
    assert str(path.relative_to(gov_store_copy)) in f.detail


def test_a_missing_curated_overlay_is_reported(gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")
    cx.apply(store, old, new)
    path = cx.overlay_of(gov_store_copy, new.units)
    named = hashlib.sha256(path.read_bytes()).hexdigest()
    path.unlink()
    f, = stale_parts(gov_store_copy)
    assert (f.subject["part"], f.subject["expected"], f.subject["found"]) == (
        "applicability", named, None)
    assert "adr curate apply" in f.detail


def test_builds_without_the_set_in_force_are_reported(gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")
    cx.apply(store, old, new)
    # an ordinary build of units and graph takes over
    (gov_store_copy / "units" / "HEAD").write_text(old.units + "\n")
    (gov_store_copy / "graph" / "HEAD").write_text(old.graph + "\n")
    found = stale_parts(gov_store_copy)
    assert {(f.subject["part"], f.subject["expected"], f.subject["found"]) for f in found} == {
        ("units", new.curation, None), ("graph", new.curation, None)}
    assert all("; run `adr curate apply" in f.detail for f in found)
    # and builds of a set that is no longer in force
    cs.move(gov_store_copy, cs.Ids(None, new.units, new.graph), None)
    found = stale_parts(gov_store_copy)
    assert {(f.subject["part"], f.subject["expected"], f.subject["found"]) for f in found} == {
        ("units", None, new.curation), ("graph", None, new.curation)}


@pytest.mark.parametrize("fault", ["base", "damaged base", "journal"])
def test_a_damaged_curation_state_is_reported(fault, gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")
    cx.apply(store, old, new)
    if fault == "base":
        (gov_store_copy / "curation" / "base.json").unlink()
    else:
        (gov_store_copy / "curation" / {"damaged base": "base.json",
                                        "journal": "journal.json"}[fault]).write_text("{")
    f = only(stale_parts(gov_store_copy), "curation", None, new.curation)
    assert "damaged" in f.detail and {"base": "base.json is missing"}.get(fault, "json") in f.detail


def test_decisions_applied_to_a_snapshot_without_a_name_are_reported(gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    cx.apply(store, old, cx.curate(store, old, cx.DOC_OPEN, "2026-06-01"))
    base = gov_store_copy / "curation" / "base.json"
    base.write_text(json.dumps(json.loads(base.read_bytes()) | {"snapshot": ""}))
    found = {f.subject["part"]: f for f in stale_parts(gov_store_copy)}
    f = found["curation"]
    assert (f.subject["expected"], f.subject["found"]) == (store.snapshot_id, None)
    assert "applied to snapshot none and" in f.detail


def test_a_move_under_way_is_not_stale_and_one_that_was_stopped_is_told(gov_store_copy,
                                                                        monkeypatch):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")
    real, calls, running = cs._put, [], []

    def stop(path, data):
        calls.append(path)
        running.extend(stale_parts(gov_store_copy))
        if len(calls) == 4:             # after the token, curation/HEAD and units/HEAD
            raise KeyboardInterrupt
        real(path, data)

    with monkeypatch.context() as m:
        m.setattr(cs, "_put", stop)
        with pytest.raises(KeyboardInterrupt):
            cx.apply(store, old, new)
    assert (gov_store_copy / "units" / "HEAD").read_text().strip() == new.units
    assert serving(gov_store_copy) == old and running == []
    f, = stale_parts(gov_store_copy)
    assert f.subject["part"] == "curation" and "stopped half way" in f.detail
    (gov_store_copy / "curation" / "lock").unlink()     # as in a copy that left it out
    assert stale_parts(gov_store_copy) == [f]


# -- damage: every file the check reads

def curated(path) -> tuple[cs.Ids, cs.Ids]:
    """Apply a set that ends a document to the copy; the ids before and after."""
    store, old = Store.open(path), serving(path)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")
    cx.apply(store, old, new)
    return old, new


def files_read(path) -> dict[str, Path]:
    """Every file of a copy that `stale_parts` reads, one of each kind; those of the curation only
    when a set was applied to it."""
    snapshot, ids, tables = Store.open(path).snapshot_id, serving(path), to.read_head(path)
    index = json.loads((path / "index" / "active.json").read_bytes())["fingerprint"]
    build = path / "graph" / "builds" / ids.graph
    files = {
        "store HEAD": path / "HEAD", "snapshot": path / "snapshots" / f"{snapshot}.json",
        "units HEAD": path / "units" / "HEAD",
        "units": path / "units" / snapshot / f"units-{ids.units[:16]}.json",
        "unit file": path / "units" / snapshot / uo.load_units_manifest(
            path, ids.units).units[0].file,
        "graph HEAD": path / "graph" / "HEAD", "graph": build / "manifest.json",
        "shard": next(iter(sorted((build / "shards").iterdir()))),
        "active index": path / "index" / "active.json", "index": path / "index" / index
        / "meta.json",
        "overlay": ap.overlay_path(path, snapshot)}
    if tables is not None:                      # bench has none
        files |= {
            "tables HEAD": path / "tables" / "HEAD",
            "tables": path / "tables" / snapshot / f"tables-{tables[:16]}.json",
            "table": path / "tables" / snapshot / to.load_manifest(path, tables).tables[0].file}
    return files if ids.curation is None else files | {
        "curated overlay": cx.overlay_of(path, ids.units),
        "curation HEAD": path / "curation" / "HEAD", "set": cs.set_path(path, ids.curation),
        "base": path / "curation" / "base.json", "journal": path / "curation" / "journal.json",
        "token": path / "curation" / "MOVE", "decisions": path / "curation" / "decisions.jsonl",
        "proposal": next(iter(sorted((path / "curation" / "proposals").iterdir())))}


FILES = ["store HEAD", "snapshot", "tables HEAD", "tables", "table", "units HEAD", "units",
         "unit file", "graph HEAD", "graph", "shard", "active index", "index", "overlay",
         "curated overlay", "curation HEAD", "set", "base", "journal", "token",
         "decisions", "proposal"]
FAULTS = ["missing", "empty", "truncated", "wrong shape", "other fields", "a directory"]
# what a reader cannot tell from a store that is whole: a part that was never built, a file that is
# only there during a move, and a token of any bytes
WHOLE = {("graph HEAD", "missing"), ("active index", "missing"), ("journal", "missing"),
         *(("token", f) for f in FAULTS if f != "a directory")}

# files that are read only when another file is there
READ_BY = {"graph": "graph HEAD", "shard": "graph HEAD", "index": "active index"}


@contextmanager
def damaged(file: Path, fault: str):
    kept = file.read_bytes() if file.is_file() else None
    file.unlink(missing_ok=True)
    if fault == "a directory":
        file.mkdir()
    elif fault != "missing":
        file.write_bytes({"empty": b"", "truncated": (kept or b'{"token": "x"')[:-9],
                          "wrong shape": b"[]\n", "other fields": b'{"a": 1}\n'}[fault])
    yield
    file.rmdir() if fault == "a directory" else file.unlink(missing_ok=True)
    if kept is not None:
        file.write_bytes(kept)


def test_the_files_of_a_store_are_all_listed(gov_store_copy, monkeypatch):
    curated(gov_store_copy)
    files = files_read(gov_store_copy)
    assert sorted(files) == sorted(FILES)
    real, read = Path.open, set()

    def spy(self, *args, **kw):
        read.add(self)
        return real(self, *args, **kw)

    monkeypatch.setattr(Path, "open", spy)
    assert stale_parts(gov_store_copy) == []
    # of the unit, table and graph files one stands for all; a gov store reads one index
    kinds = {p.relative_to(gov_store_copy).parts[0] for p in read}
    assert kinds == {p.relative_to(gov_store_copy).parts[0] for p in files.values()}
    listed = set(files.values()) - {files["journal"]}
    assert listed <= read and {p.parent for p in read} <= {
        p.parent for p in files.values()} | {files["graph"].parent / "cross"}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("file", FILES)
def test_no_damaged_file_stops_the_check(file, fault, gov_store_copy):
    curated(gov_store_copy)
    with damaged(files_read(gov_store_copy)[file], fault):
        found = stale_parts(gov_store_copy)
        assert bool(found) != ((file, fault) in WHOLE)
        for f in found:
            assert str(gov_store_copy) not in f.model_dump_json()
        with suppress(StoreError):              # the audit itself may refuse the store
            load_audit_ctx(gov_store_copy, docs=None, as_of=cf.AS_OF)
    assert stale_parts(gov_store_copy) == []


@pytest.mark.parametrize("second", FAULTS)
@pytest.mark.parametrize("first", FAULTS)
def test_no_two_damaged_files_stop_the_check(first, second, gov_store_copy):
    curated(gov_store_copy)
    for a, b in combinations(files_read(gov_store_copy).items(), 2):
        with damaged(a[1], first), damaged(b[1], second):
            ids = [f.finding_id for f in stale_parts(gov_store_copy)]
        assert len(set(ids)) == len(ids), (a[0], b[0])
        whole = {(a[0], first), (b[0], second)} & WHOLE
        never_built = first == second == "missing" and (a[0], b[0]) == ("units HEAD", "graph HEAD")
        assert ids or len(whole) == 2 or never_built or any(
            (READ_BY.get(n), "missing") in whole for n in (a[0], b[0])), (a[0], b[0])


@pytest.mark.parametrize("data", [b"[]", b"{}", b"null", b'{"snapshot": "x"}', b"\xff"])
@pytest.mark.parametrize("part", ["snapshot", "tables", "units", "graph", "curation"])
def test_a_file_of_the_wrong_shape_under_its_own_id_is_reported(part, data, gov_store_copy):
    path = gov_store_copy
    curated(path)
    id_, snapshot = hashlib.sha256(data).hexdigest(), Store.open(path).snapshot_id
    head, file = {
        "snapshot": ("HEAD", path / "snapshots" / f"{id_}.json"),
        "tables": ("tables/HEAD", path / "tables" / snapshot / f"tables-{id_[:16]}.json"),
        "units": ("units/HEAD", path / "units" / snapshot / f"units-{id_[:16]}.json"),
        "graph": ("graph/HEAD", path / "graph" / "builds" / id_ / "manifest.json"),
        "curation": ("curation/HEAD", cs.set_path(path, id_))}[part]
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(data)
    (path / head).write_text(id_ + "\n")
    f = next(f for f in stale_parts(path) if f.subject["part"] == part)
    assert (f.subject["expected"], f.subject["found"], f.subject["of"]) == (None, id_, "HEAD")


@pytest.mark.parametrize("change", [
    {"snapshot": 5}, {"fingerprint": "\ud800"}, {"fingerprint": "../../units"}, {"system": None},
    {"system": "`rm`"}, {"w": 2}, {"w": float("nan")}, {"w_bc": -1}, {"w_bc": True},
    {"snapshot": "\ud800"}, {"lexical_only": None}, {"rerank": 1}])
def test_a_field_of_the_active_index_can_hold_anything(change, gov_store_copy):
    file = gov_store_copy / "index" / "active.json"
    file.write_text(json.dumps(json.loads(file.read_bytes()) | change))
    for f in stale_parts(gov_store_copy):
        assert f.subject["part"] == "index" and f.model_dump_json()


def test_the_set_of_the_units_in_use_is_missing(gov_store_copy):
    """The curation directory is gone, or another set is in force and the units' own is gone."""
    path = gov_store_copy
    old, new = curated(path)
    store = Store.open(path)
    other = cx.curate(store, old, cx.DOC_OPEN, "2026-07-01")
    # HEAD names `other`, the units and graph in use are of `new`
    cs.move(path, cs.Ids(other.curation, new.units, new.graph),
            cs.Base(store.snapshot_id, old.units, old.graph))
    assert {f.subject["part"] for f in stale_parts(path)} == {"units", "graph"}
    cs.set_path(path, new.curation).unlink()
    gone = ("curation", new.curation, None)
    found = {(f.subject["part"], f.subject["expected"], f.subject["found"]): f
             for f in stale_parts(path)}
    assert set(found) == {gone, ("units", other.curation, new.curation),
                          ("graph", other.curation, new.curation)}
    assert "missing" in found[gone].detail and "adr curate apply" in found[gone].detail
    assert found[gone].subject["of"] == "set"
    shutil.rmtree(path / "curation")
    assert {(f.subject["part"], f.subject["expected"], f.subject["found"])
            for f in stale_parts(path)} == {gone, ("decisions", new.curation, None),
                                            ("units", None, new.curation),
                                            ("graph", None, new.curation)}
    with pytest.raises(StoreError, match="is missing"):
        load_audit_ctx(path, docs=None, as_of=cf.AS_OF)


def without_overlay(path) -> None:
    """The units and graph of the copy again, as built before there was an overlay."""
    ids = serving(path)
    m = uo.load_units_manifest(path, ids.units)
    units = cf.copies._put_manifest(path, "units", "units", m, m.model_copy(update={
        "applicability": None}))
    cf.copies._put_head(path, "units", units)
    cf.copies._put_head(path, "graph", cf.copies._put_graph(path, ids.graph, load_graph_manifest(
        path, ids.graph).model_copy(update={"units_id": units})))


def test_a_damaged_overlay_beside_units_that_name_none_is_reported(gov_store_copy):
    path = gov_store_copy
    without_overlay(path)
    assert stale_parts(path) == []
    overlay = ap.overlay_path(path, Store.open(path).snapshot_id)
    overlay.write_bytes(b"{}\n")
    f = only(stale_parts(path), "applicability", None, hashlib.sha256(b"{}\n").hexdigest())
    assert f.subject["of"] == "HEAD" and "damaged" in f.detail
    with pytest.raises(StoreError, match="name no overlay"):
        load_audit_ctx(path, docs=None, as_of=cf.AS_OF)


# -- the repair a finding names

def repair(path, f: cm.Finding, capsys, away: Path) -> None:
    """Do what the detail says: move the files it names away, then run its commands, of which
    STORE, ID (what the last build printed) and DIR (a golden set without items) are filled in."""
    named = re.findall(r"`([^`]+)`", f.detail)
    assert named, f.detail
    for name in [n for n in named if not n.startswith("adr ")]:
        away.mkdir(exist_ok=True)
        (path / name).rename(away / f"{len(list(away.iterdir()))}")
    built = None
    gold = path.parent / "gold"
    gold.mkdir(exist_ok=True)
    (gold / "items.jsonl").touch()
    config = path.parent / "gov-config.json"
    config.write_text(json.dumps(uf.UNITS_GOV_CONFIG))
    for command in [n for n in named if n.startswith("adr ")]:
        argv = [{"STORE": str(path), "ID": built, "DIR": str(gold)}.get(a, a)
                for a in shlex.split(command)[1:]]
        if argv[0] == "applicability":          # the fixtures' overlay is not of the shipped config
            argv += ["--gov-config", str(config)]
        capsys.readouterr()
        code = cli.main(argv)
        out = capsys.readouterr()
        assert code == 0, (command, out.err)
        built = out.out.split("\n")[0].split()[0].rstrip(":,")


def filled_in(f: cm.Finding, what: str, by: str) -> cm.Finding:
    assert f.detail.count(what) == 1
    return f.model_copy(update={"detail": f.detail.replace(what, by)})


def with_passes(f: cm.Finding) -> cm.Finding:
    """The finding with the option its note asks for."""
    assert "with --with-passes and the model passes of the build in use" in f.detail
    return filled_in(f, "adr units build", "adr units build --with-passes procedure")


@pytest.fixture
def procedures(audited_stores, monkeypatch):
    """The model client of `adr units build --with-passes`: the replies the fixtures were built
    with."""
    cache = Cache(audited_stores("gov").path.with_name("gov-llm"))
    monkeypatch.setattr(extract, "metered_client", lambda *a, **kw: CachedStubClient(
        "stub", cache, cx.procedure_reply))


@pytest.mark.parametrize("fault", ["truncated", "missing", "a directory"])
@pytest.mark.parametrize("corpus,file,part", [
    ("gov", "tables", "tables"), ("gov", "table", "tables"), ("gov", "index", "index"),
    ("gov", "overlay", "applicability"), *(
        (c, *fp) for c in CORPORA for fp in [("units", "units"), ("unit file", "units"),
                                             ("graph", "graph"), ("shard", "graph")])])
def test_the_named_repair_of_a_damaged_file_repairs_it(corpus, file, part, fault, store_copy,
                                                       procedures, capsys, tmp_path):
    """The rebuild has the id of the build it replaces, so nothing else is to do."""
    path = store_copy(corpus)
    f = files_read(path)[file]
    kept = f.read_bytes()
    f.unlink()
    if fault == "a directory":
        f.mkdir()
    elif fault == "truncated":
        f.write_bytes(kept[:-9])
    found, = stale_parts(path)
    assert found.subject["part"] == part
    away = [path / n for n in re.findall(r"`([^`]+)`", found.detail) if not n.startswith("adr ")]
    assert fault == "missing" or any(f.is_relative_to(a) for a in away)
    assert (NOT_COMPARED in found.detail) == (part in ("tables", "units", "graph"))
    # which passes the units had is not known any more (those of research had none)
    if file == "units" and corpus != "research":
        found = with_passes(found)
    repair(path, found, capsys, tmp_path / "away")
    assert stale_parts(path) == []


@pytest.mark.parametrize("fault", ["empty", "wrong shape", "a directory", "gone build"])
@pytest.mark.parametrize("corpus,part", [
    ("gov", "tables"), *((c, p) for c in CORPORA for p in ("units", "graph"))])
def test_the_named_repair_of_a_damaged_head_repairs_it(corpus, part, fault, store_copy,
                                                       procedures, capsys, tmp_path):
    path = store_copy(corpus)
    head = path / part / "HEAD"
    head.unlink()
    if fault == "a directory":
        head.mkdir()
    else:
        head.write_text({"empty": "", "wrong shape": "[]\n", "gone build": "0" * 64}[fault])
    found, = stale_parts(path)
    assert NOT_COMPARED in found.detail
    if part == "units" and corpus != "research":
        found = with_passes(found)
    repair(path, found, capsys, tmp_path / "away")
    assert stale_parts(path) == []


def procedure_item(corpus: str) -> str:
    return ProcedureItem(
            id=f"{corpus}-001", corpus=corpus, snapshot="s", question="a notice",
            gold="IRM 1.1", evidence=[], split="dev", status="auto_verified",
            provenance=Provenance(model="m", prompt_hash="p", seed=1,
                                  created=datetime(2026, 12, 28, tzinfo=UTC))
            ).model_dump_json() + "\n"


GRAPH_TEMPLATE = {
    "gov": ("amends_between", {"part": "117", "start": "2020-01-01", "end": "2026-12-01"},
            "fr_document"),
    "research": ("author_venues", {"author": "A"}, "venue")}


def gold_of(path, corpus: str, part: str) -> None:
    """One gold case for the gate of the part, where the corpus has a golden set: a gate compares
    a build with a HEAD on no less."""
    (path.parent / "gold").mkdir(exist_ok=True)
    text = ""
    if part == "units" and corpus in parts.UNIT_GOLD:
        text = procedure_item(f"{corpus}-procedures")
    elif part == "graph" and corpus in GRAPH_TEMPLATE:
        template, params, answer = GRAPH_TEMPLATE[corpus]
        directory = golden_graph.graph_dir(corpus)      # `--gold gov-graph`, redirected in tests
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "items.jsonl").write_text(golden_graph.GraphItem(
            item_id=f"{corpus}-graph-001", corpus=corpus, template=template, params=params,
            question="q", answer_type=answer, gold_ids=[], gold_evidence=[], as_of=None,
            split="dev", prompt_version="p").model_dump_json() + "\n")
    (path.parent / "gold" / "items.jsonl").write_text(text)


def test_the_corpora_with_unit_gold_are_those_the_gate_takes(tmp_path):
    """`parts.UNIT_GOLD` is written out again, since adr_store does not read adr_eval."""
    (tmp_path / "items.jsonl").write_text(
        "".join(procedure_item(c) for c in PROCEDURE_CORPORA))
    assert {c.payload["corpus"].split("-")[0] for c in phase4.gold_cases(tmp_path)} == set(
        parts.UNIT_GOLD)
    for corpus in ("research-rules", "research-procedures", "research"):
        (tmp_path / "items.jsonl").write_text(json.dumps({"corpus": corpus}) + "\n")
        with pytest.raises(RunError, match="not a unit gold case"):
            phase4.gold_cases(tmp_path)


def repair_all(path, corpus: str, capsys, away: Path) -> dict[str, bool]:
    """Do what the findings say, one part at a time, in the order they give; for each part, whether
    the detail says that the new build is not compared with the old one."""
    order, done = ["applicability", "tables", "units", "index", "graph"], {}
    while found := stale_parts(path):
        f = min(found, key=lambda f: order.index(f.subject["part"]))
        part = f.subject["part"]
        assert part not in done, f.detail
        done[part] = NOT_COMPARED in f.detail
        gold_of(path, corpus, part)
        if "adr units gate" in f.detail and "--gold" in f.detail:
            assert "the gate needs a current ACL snapshot (adr acl sync)" in f.detail
            acl.sync(path)
        repair(path, f, capsys, away)
    return done


INGESTED = {"gov": lambda: fr_doc("2026-09999"),
            "research": lambda: gf.md_doc(b"# New notes\n\nA text.\n",
                                          "file://research_notes/new.md"),
            "bench": lambda: cx._bench_glossary("upper", 9)}


@pytest.mark.parametrize("corpus", CORPORA)
def test_the_named_repairs_after_an_ingest_make_the_store_whole(corpus, store_copy, procedures,
                                                                capsys, tmp_path):
    """Its validity too: the new snapshot has no applicability overlay until one is derived, and
    tables and units are built without one when there is none."""
    path = store_copy(corpus)
    store = Store.open(path)
    before = uo.load_units_manifest(path, serving(path).units)
    assert before.applicability is not None
    store.add(*INGESTED[corpus]())
    after = store.commit()
    # units of another snapshot cannot be asked, and there is no graph gold of bench
    not_compared = {"tables": False, "units": True, "index": False, "graph": corpus == "bench"}
    if corpus == "bench":
        del not_compared["tables"]
    assert repair_all(path, corpus, capsys, tmp_path / "away") == not_compared
    units = uo.load_units_manifest(path, serving(path).units)
    assert units.snapshot == after and units.applicability is not None
    assert load_audit_ctx(path, docs=None, as_of=cf.AS_OF).envelopes


# not the tables of gov, whose gate reads an overlay that `make_stale` makes up; bench has none
@pytest.mark.parametrize("kind,corpus", [(k, c) for k in cf.STALE for c in CORPORA
                                         if k != "tables-snapshot" or c == "research"])
def test_the_named_repair_of_a_stale_part_repairs_it(kind, corpus, store_copy, procedures, capsys,
                                                     tmp_path):
    path = store_copy(corpus)
    cf.make_stale(path, [kind], SEED)
    not_compared = {
        "tables-snapshot": False, "index-snapshot": False,
        "units-snapshot": True,             # not at the snapshot of the store
        "units-tables": corpus == "research",               # no golden set
        "graph-snapshot": True, "graph-units": True,        # its units are not its own, or gone
        "graph-tables": corpus == "bench"}[kind]            # no golden set
    done = repair_all(path, corpus, capsys, tmp_path / "away")
    assert next(iter(done.items())) == (kind.split("-")[0], not_compared)


@pytest.mark.parametrize("fault", ["snapshot", "own record", "fingerprint"])
def test_the_named_repair_of_the_index_repairs_it(fault, gov_store_copy, capsys, tmp_path):
    path, active = gov_store_copy, gov_store_copy / "index" / "active.json"
    record = json.loads(active.read_bytes())
    if fault == "snapshot":
        cf.make_stale(path, ["index-snapshot"], SEED)
    elif fault == "own record":
        meta = path / "index" / record["fingerprint"] / "meta.json"
        write_atomic(meta, json.dumps(json.loads(meta.read_bytes()) | {
            "snapshot": "0" * 64}).encode())
    else:
        active.write_text(json.dumps(record | {"fingerprint": "0" * 64}))
    found, = stale_parts(path)
    repair(path, found, capsys, tmp_path / "away")
    assert stale_parts(path) == [] and json.loads(active.read_bytes())["fingerprint"] == record[
        "fingerprint"]


@pytest.mark.parametrize("change,command", [
    ({}, "adr index STORE --system p1-struct --w-bc 0 --lexical-only"),
    ({"system": "p1-struct-bc", "w_bc": 3, "w": 0.9, "lexical_only": False},
     "adr index STORE --system p1-struct-bc --w-bc 3 --weight 0.9"),
    ({"system": "p1-struct-bc", "w_bc": 2, "w": 1.0, "lexical_only": False},
     "adr index STORE --system p1-struct-bc --w-bc 2 --weight 1.0")])
def test_the_index_command_has_the_settings_of_the_active_index(change, command, gov_store_copy):
    file = gov_store_copy / "index" / "active.json"
    file.write_text(json.dumps(json.loads(file.read_bytes()) | change | {"fingerprint": "0" * 64}))
    found, = stale_parts(gov_store_copy)
    assert f"run `{command}`" in found.detail
    parsed = cli._parser().parse_args(shlex.split(command)[1:])
    settings, _, w, _, _ = tools.Tools(gov_store_copy)._settings(
        parsed.system, parsed.lexical_only, parsed.w_bc, parsed.weight, None)
    assert (settings.w_bc, w) == (change.get("w_bc", 0), change.get("w"))


@pytest.mark.parametrize("change", [
    None, {"system": "p9"}, {"w_bc": None}, {"w_bc": "2"}, {"system": "p1-struct", "w_bc": 2},
    {"w": None, "lexical_only": False}, {"w": 7, "lexical_only": False}, {"lexical_only": "no"}])
def test_the_operator_is_told_what_the_active_index_does_not_say(change, gov_store_copy, capsys,
                                                                 tmp_path):
    """`--system` is required, so there is no bare `adr index`."""
    file = gov_store_copy / "index" / "active.json"
    file.write_text("{" if change is None else json.dumps(
        json.loads(file.read_bytes()) | {"fingerprint": "0" * 64} | change))
    found, = stale_parts(gov_store_copy)
    assert "SYSTEM" in found.detail and "you must supply" in found.detail
    assert "--w-bc" in found.detail and "--weight" in found.detail
    repair(gov_store_copy, filled_in(found, "SYSTEM SETTINGS", "p1-struct --lexical-only"),
           capsys, tmp_path / "away")
    assert stale_parts(gov_store_copy) == []


@pytest.mark.parametrize("fault", ["HEAD", "HEAD missing", "snapshot", "snapshot missing",
                                   "both missing"])
def test_a_store_without_its_snapshot_is_reported(fault, gov_store_copy, capsys, tmp_path):
    """Nothing can be compared then: it is the one finding."""
    path = gov_store_copy
    id_ = Store.open(path).snapshot_id
    file = path / "HEAD" if "HEAD" in fault else path / "snapshots" / f"{id_}.json"
    file.unlink() if "missing" in fault else file.write_bytes(b"{")
    if fault == "both missing":
        (path / "HEAD").unlink()
    found, = stale_parts(path)
    s = found.subject
    assert (s["part"], s["expected"], s["found"]) == (
        "snapshot", None, {"HEAD": "{", "HEAD missing": None, "both missing": None}.get(fault, id_))
    named = re.findall(r"`([^`]+)`", found.detail)
    if "HEAD" in fault:
        assert "snapshots" in found.detail and named == ["HEAD"]
        (path / "HEAD").write_text(id_ + "\n")
    else:
        assert named == {"snapshot": ["HEAD", f"snapshots/{id_}.json"],
                         "snapshot missing": ["HEAD"], "both missing": []}[fault] + ["adr ingest"]
        for name in named[:-1]:
            (path / name).unlink()
        store = Store.create(path)              # what `adr ingest` does
        for document, raw in cx.AUDIT_DOCS:
            store.add(document, raw)
        store.commit()
    assert stale_parts(path) == []


def test_the_repair_of_a_part_waits_for_what_it_is_built_from(gov_store_copy, procedures, capsys,
                                                              tmp_path):
    path = gov_store_copy
    for part in ("tables", "units", "graph"):
        (path / part / "HEAD").write_text("no id\n")
    (path / "index" / "active.json").write_text("{")
    ap.overlay_path(path, Store.open(path).snapshot_id).write_bytes(b"{}")
    found = {f.subject["part"]: f for f in stale_parts(path)}
    assert set(found) == {"applicability", "tables", "units", "index", "graph"}
    assert "after the repair" not in found["applicability"].detail + found["index"].detail
    assert "; after the repair of applicability, move" in found["tables"].detail
    assert "; after the repair of applicability and tables, move" in found["units"].detail
    assert "; after the repair of applicability, tables, units and index, move" in found[
        "graph"].detail
    found["units"] = with_passes(found["units"])
    found["index"] = filled_in(found["index"], "SYSTEM SETTINGS", "p1-struct --lexical-only")
    for part in ("applicability", "tables", "units", "index", "graph"):
        repair(path, found[part], capsys, tmp_path / "away")
    assert stale_parts(path) == []


def test_a_path_without_a_store_is_refused(tmp_path):
    with pytest.raises(StoreError, match="no store"):
        stale_parts(tmp_path)


# -- stale_golden ----------------------------------------------------------------------------------

OLD, NEW = "The rate is\n 40 percent. " * 30, "The rate is 55 percent. The term is one year."


def golden_context(items, *envelopes, texts=None, docs=None) -> AuditCtx:
    """A context of golden items on the documents of `texts` (default: A and B hold `OLD`, C
    `NEW`)."""
    texts = {A: OLD, B: OLD, C: NEW} if texts is None else texts
    ctx = context([], *envelopes, docs=docs, golden=items)
    ctx.store.doc_ids, ctx.store.text = lambda: list(texts), texts.__getitem__
    return ctx


def said(doc_id: str, quote: str = "The rate is 40 percent.", end: int = 23) -> dict:
    return {"doc_id": doc_id, "char_start": 0, "char_end": end, "quote": quote}


def item(id_: str, *evidence: str | dict, as_of: str | None = None) -> dict:
    return {"id": id_, "as_of": as_of,
            "evidence": [said(e) if isinstance(e, str) else e for e in evidence]}


def stale_items(items, *envelopes, **kw) -> dict[str, cm.Finding]:
    return {f.subject["item_id"]: f
            for f in run("stale_golden", golden_context(items, *envelopes, **kw))}


# A and B are older versions of C
CHAIN = [envelope(A, None, DAY, newer=C), envelope(B, None, DAY, newer=C), envelope(C, DAY)]


def test_an_item_whose_text_is_gone_from_the_newest_version_is_stale():
    items = [item("gone", said(A, end=700), B), item("one current", A, C), item("current", C),
             item("no evidence")]
    found = stale_items(items, *CHAIN)
    assert set(found) == {"gone"}
    f = found["gone"]
    assert f.finding_id == cm.finding_id("stale_golden", ["gone"])
    assert (f.severity, f.repair) == ("warning", ["waive"])
    assert (f.subject["superseded"], f.subject["absent"], f.subject["newest"]) == ([A, B], [], [C])
    assert [(s.doc_id, s.start, s.end) for s in f.evidence] == [(A, 0, 400), (B, 0, 23)]
    assert "newest version" in f.detail and C in f.detail and "not in the store" not in f.detail


def test_an_item_with_an_absent_document_is_stale():
    absent = said("d" * 64)
    items = [item("absent", C, absent), item("absent, as of", A, absent, as_of="2020-01-01"),
             item("absent, unchanged", said(A, "The term is one year."), absent)]
    found = stale_items(items, *CHAIN)
    assert set(found) == {i["id"] for i in items}
    for f in found.values():
        assert (f.subject["absent"], f.subject["newest"]) == (["d" * 64], [])
        assert "not in the store" in f.detail and "d" * 64 in f.detail
        assert "newest version" not in f.detail


def test_an_item_that_the_text_can_still_answer_is_not_stale():
    kept = "The rate  is\n55 percent."            # stands in C, but for its whitespace
    items = [item("asks about the old version", A, as_of="2020-01-01"),
             item("unchanged", said(A, kept)), item("one of two unchanged", A, said(B, kept))]
    assert stale_items(items, *CHAIN) == {}
    # a quote of nothing stands nowhere
    assert set(stale_items([item("blank", said(A, " "))], *CHAIN)) == {"blank"}


def test_the_newest_version_is_the_end_of_the_chain():
    chain = [envelope(A, newer=B), envelope(B, newer=C), envelope(C)]
    middle = {A: "One.", B: "Two.", C: "Three."}
    found = stale_items([item("in the middle one", said(A, "Two.")),
                         item("in the last", said(A, "Three."))], *chain, texts=middle)
    assert set(found) == {"in the middle one"}
    assert found["in the middle one"].subject["newest"] == [C]


@pytest.mark.parametrize("missing", [B, C])
def test_a_chain_that_leaves_the_store_has_no_newest_text(missing):
    """Missing or hidden: the same finding, which does not name the document."""
    chain = [envelope(A, newer=B), envelope(B, newer=C), envelope(C)]
    texts = {d: "Two." for d in (A, B, C)}
    items = [item("x", said(A, "Two."))]
    gone = stale_items(items, *(e for e in chain if e.doc_id != missing),
                       texts={d: t for d, t in texts.items() if d != missing})
    hidden = stale_items(items, *chain, texts=texts, docs=frozenset(texts) - {missing})
    assert gone == hidden and set(gone) == {"x"}
    f = gone["x"]
    assert f.subject["newest"] == [] and f.subject["absent"] == []
    assert "newest version" in f.detail and missing not in f.model_dump_json()


def test_a_hidden_document_is_absent():
    """As in a store that does not hold it: the finding must not say which it is."""
    items = [item("x", A, B)]
    hidden = stale_items(items, envelope(A), docs=frozenset({A}))
    assert hidden == stale_items(items, envelope(A), texts={A: OLD}) and set(hidden) == {"x"}


def test_missing_golden_file_is_reported_not_raised(research_store):
    ctx = load_audit_ctx(research_store.path, docs=None, as_of=cf.AS_OF)
    assert ctx.golden_missing and ctx.golden == []
    assert run("stale_golden", ctx) == []


def test_the_golden_file_of_the_corpus_is_read(gov_store, monkeypatch, tmp_path):
    path = tmp_path / cc.curation_config().golden["gov"]
    path.parent.mkdir(parents=True)
    # a line separator inside a string does not end the line; a blank line is none
    lines = [item("x\u2028y", cx.DOC_NEW), item("z", "d" * 64)]
    path.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n\n" for i in lines), "utf-8")
    monkeypatch.setattr(cc, "GOLDEN_ROOT", tmp_path)
    ctx = load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF)
    assert ctx.golden == lines and not ctx.golden_missing and ctx.golden_error is None
    assert [f.subject["item_id"] for f in run("stale_golden", ctx)] == ["z"]
    assert load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF,
                          golden=tmp_path / "none.jsonl").golden_missing


@pytest.mark.parametrize("line", ["{", "[]", '{"evidence": []}', '{"id": "a", "evidence": [1]}',
                                  '{"id": "a"}', json.dumps({"id": "a", "evidence": [
                                      {"doc_id": A, "char_start": 5, "char_end": 1,
                                       "quote": "x"}]}),
                                  json.dumps({"id": "a", "evidence": [
                                      {"doc_id": A, "char_start": 0, "char_end": 1}]}),
                                  json.dumps(item("a", said(A, None))),
                                  json.dumps(item("ok")),
                                  *(json.dumps(item("a", said(A) | c)) for c in (
                                      {"char_start": 0.5}, {"char_start": "0"},
                                      {"char_start": -1}, {"char_start": True},
                                      {"char_end": 23.0}, {"char_end": None},
                                      {"doc_id": "\ud800"}, {"quote": "\ud800"})),
                                  json.dumps(item("\ud800")),
                                  *(json.dumps(item("a", as_of=d)) for d in ("\ud800", 5))])
def test_a_damaged_golden_file_is_named_by_line_and_stops_nothing_else(line, gov_store, tmp_path):
    path = tmp_path / "items.jsonl"
    path.write_text(json.dumps(item("ok")) + "\n" + line + "\n")        # the last repeats the id
    ctx = load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF, golden=path)
    assert re.search(r"items\.jsonl:2: ", ctx.golden_error)
    assert ctx.golden == [] and not ctx.golden_missing and ctx.units
    path.unlink()
    path.mkdir()
    ctx = load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF, golden=path)
    assert "cannot be read" in ctx.golden_error and not ctx.golden_missing


def test_planted_golden_items_are_items(store_copy):
    path = store_copy("gov")
    n = 6
    planted = cf.plant(path, "stale_golden", n, SEED) + cf.near_misses(path, "stale_golden", n,
                                                                      SEED)
    items = load_items(path / cf.GOLDEN)
    assert all(isinstance(i, GoldenItem) and i.corpus == "gov" for i in items)
    assert sorted(i.id for i in items) == sorted(p.key["item_id"] for p in planted)
    store = Store.open(path)
    for i in items:
        for e in i.evidence:
            if e.doc_id in store.doc_ids():
                assert store.text(e.doc_id)[e.char_start:e.char_end] == e.quote


def test_golden_items_of_every_kind_are_planted(store_copy):
    """Both faults; and, as near misses, the two older quotes that are no fault."""
    path = store_copy("gov")
    planted = {p.key["item_id"] for p in cf.plant(path, "stale_golden", 4, SEED)}
    near = {p.key["item_id"] for p in cf.near_misses(path, "stale_golden", 5, SEED)}
    ctx = load_audit_ctx(path, docs=None, as_of=cf.AS_OF, golden=path / cf.GOLDEN)
    found = {f.subject["item_id"]: f for f in run("stale_golden", ctx)}
    assert set(found) == planted
    assert {bool(f.subject["absent"]) for f in found.values()} == {True, False}
    assert all(f.subject["absent"] or f.subject["newest"] for f in found.values())

    def words(text: str) -> str:
        return " ".join(text.split())

    kinds = set()
    for i in load_items(path / cf.GOLDEN):
        newer = [ctx.envelopes[e.doc_id].superseded_by for e in i.evidence
                 if e.doc_id in ctx.envelopes]
        if i.id in near and i.evidence and all(newer):
            stands = [words(e.quote) in words(ctx.store.text(
                          cf.golden._newest(ctx.envelopes, e.doc_id)))
                      for e in i.evidence]
            kinds.add((i.as_of is not None, any(stands)))
    # asked of the old version, whose text is gone; asked of today, of text that still stands
    assert kinds == {(True, False), (False, True)}
