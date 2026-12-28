"""The audit checks on conflicts, store parts and golden items, and their planted faults (Phase 6
spec §5; criteria A1 and A2)."""

import hashlib
import json
import shutil
from datetime import date
from types import SimpleNamespace

import pytest

from adr_eval.models import GoldenItem, load_items
from adr_eval.probes import curation_faults as cf
from adr_store import applicability as ap
from adr_store.curation import config as cc
from adr_store.curation import model as cm
from adr_store.curation import state as cs
from adr_store.curation.checks import CHECKS, STEWARD_ONLY, AuditCtx, load_audit_ctx
from adr_store.curation.checks.parts import stale_parts
from adr_store.curation.state import serving
from adr_store.graph.overlay import load_graph_manifest
from adr_store.store import Store, StoreError, write_atomic
from adr_store.tables import overlay as to
from adr_store.tables.contracts import load_contracts, validate_row
from adr_store.tables.provenance import RowRecord, null_prov, reslice, value_prov
from adr_store.units import overlay as uo
from adr_store.units.build import span_problems
from adr_store.units.contracts import load_unit_contracts, validate_unit
from adr_store.units.envelope import text_sha256
from tests.store import curation_fixtures as cx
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

BUILT = {"tables": "adr tables build", "units": "adr units build", "graph": "adr graph build",
         "index": "adr index --system p1-struct", "curation": "adr curate apply",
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
    only(stale_parts(gov_store_copy), "units", None, tables)


def test_units_built_beside_the_tables_of_another_corpus_are_not_stale(gov_store_copy):
    path = gov_store_copy                   # the units build leaves such tables out
    tables = to.load_manifest(path, to.read_head(path))
    tables_id = cf._put_manifest(path, "tables", "tables", tables,
                                 tables.model_copy(update={"corpus": "research"}))
    cf._put_head(path, "tables", tables_id)
    m = uo.load_units_manifest(path, serving(path).units)
    units = [u.model_copy(update={"tables_id": None}) for u in uo.load_units(path, m)]
    units_id = cf._put_manifest(path, "units", "units", m, m.model_copy(update={
        "tables_id": None, "units": cf._put_units(path, m, units)}))
    cf._put_head(path, "units", units_id)
    graph_id = serving(path).graph
    graph = load_graph_manifest(path, graph_id)
    cf._put_head(path, "graph", cf._put_graph(path, graph_id, graph.model_copy(update={
        "tables_id": tables_id, "units_id": units_id})))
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
    path = cs.curated_overlay_path(gov_store_copy, store.snapshot_id, new.curation)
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
    assert all("adr curate apply" in f.detail for f in found)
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


def test_a_move_under_way_is_not_stale(gov_store_copy, monkeypatch):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")
    real, calls = cs._put, []

    def stop(path, data):
        calls.append(path)
        if len(calls) == 4:             # after the token, curation/HEAD and units/HEAD
            raise KeyboardInterrupt
        real(path, data)

    with monkeypatch.context() as m:
        m.setattr(cs, "_put", stop)
        with pytest.raises(KeyboardInterrupt):
            cx.apply(store, old, new)
    assert (gov_store_copy / "units" / "HEAD").read_text().strip() == new.units
    assert serving(gov_store_copy) == old and stale_parts(gov_store_copy) == []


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
    assert ctx.golden == lines and not ctx.golden_missing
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
                                  json.dumps(item("ok"))])
def test_a_damaged_golden_file_is_refused_by_line(line, gov_store, tmp_path):
    path = tmp_path / "items.jsonl"
    path.write_text(json.dumps(item("ok")) + "\n" + line + "\n")        # the last repeats the id
    with pytest.raises(StoreError, match=r"items\.jsonl:2: "):
        load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF, golden=path)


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
            stands = [words(e.quote) in words(ctx.store.text(cf._newest(ctx.envelopes, e.doc_id)))
                      for e in i.evidence]
            kinds.add((i.as_of is not None, any(stands)))
    # asked of the old version, whose text is gone; asked of today, of text that still stands
    assert kinds == {(True, False), (False, True)}
