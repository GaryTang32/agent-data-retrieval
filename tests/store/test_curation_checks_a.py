"""The audit checks on references, validity and model-written fields, and the generator of planted
faults that proves them (Phase 6 spec §5; criteria A1, A2 and A3)."""

import ast
import hashlib
import json
import os
import shutil
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from adr_eval.probes import curation_faults as cf
from adr_store import applicability as ap
from adr_store.curation import model as cm
from adr_store.curation.checks import CHECKS, AuditCtx, in_force, load_audit_ctx
from adr_store.curation.state import Ids, serving
from adr_store.graph.overlay import load_graph_manifest, read_graph_head
from adr_store.records import canonical_json
from adr_store.store import Store, StoreError
from adr_store.tables import overlay as to
from adr_store.units.build import span_problems, unit_reports
from adr_store.units.contracts import load_unit_contracts, validate_unit
from adr_store.units.overlay import load_units, load_units_manifest, read_units_head
from tests.store import curation_fixtures as cx
from tests.store import units_fixtures as uf
from tests.store.tables_fixtures import ECFR_NEW, ECFR_OLD, make_tables_store

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy

SEED = 20261228
CHECKS_A = ["dead_reference", "open_ended", "version_overlap", "unverified_field",
            "review_overdue"]
HOLDS = [("gov", c) for c in CHECKS_A] + [("bench", "unverified_field"),
                                          ("bench", "review_overdue"),
                                          ("research", "review_overdue")]


def audit(path, **kw) -> dict[str, cm.Finding]:
    """Every check's findings, by id."""
    ctx = load_audit_ctx(path, **{"docs": None, "as_of": cf.AS_OF} | kw)
    found = [f for check in CHECKS.values() for f in check(ctx)]
    assert len({f.finding_id for f in found}) == len(found)
    return {f.finding_id: f for f in found}


def names(f: cm.Finding, p: cf.Planted) -> bool:
    return f.check == p.check and all(f.subject.get(k) == v for k, v in p.key.items())


def tree(path) -> dict[str, str]:
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(path).rglob("*")) if p.is_file()}


# -- planted faults (A1, A2) ---------------------------------------------------------------------

@pytest.mark.parametrize("corpus,check", HOLDS)
def test_planted_faults_are_all_found_and_near_misses_are_not(corpus, check, store_copy):
    path = store_copy(corpus)
    before = audit(path)
    planted = cf.plant(path, check, 3, SEED)
    near = cf.near_misses(path, check, 3, SEED)
    after = audit(path)
    assert [p.near_miss for p in planted + near] == [False] * 3 + [True] * 3
    keys = [str(p.key) for p in planted + near]
    assert len(set(keys)) == 6
    new = [f for i, f in after.items() if i not in before]
    for p in planted:
        assert [f.check for f in new if names(f, p)] == [check], p
    assert len(new) == 3                                    # no other check fires
    assert not [f for f in after.values() for p in near if names(f, p)]
    assert set(before) <= set(after)


@pytest.mark.parametrize("corpus,check", HOLDS)
def test_a_planted_store_is_consistent_and_holds_what_a_build_could_write(corpus, check,
                                                                         store_copy):
    path = store_copy(corpus)
    old = serving(path)
    old_tables = to.read_head(path)
    cf.plant(path, check, 3, SEED)
    cf.near_misses(path, check, 3, SEED)
    ids = serving(path)
    assert ids.units != old.units and ids.graph != old.graph
    assert (read_units_head(path), read_graph_head(path)) == (ids.units, ids.graph)
    m, gm = load_units_manifest(path, ids.units), load_graph_manifest(path, ids.graph)
    store = Store.open(path)
    overlay = ap.load_overlay(path, store.snapshot_id, curation=None)
    assert m.applicability == overlay.overlay_id
    assert (gm.units_id, gm.tables_id) == (ids.units, m.tables_id) == (ids.units,
                                                                       to.read_head(path))
    if corpus == "gov":
        dated = check in ("open_ended", "version_overlap")
        assert (to.read_head(path) != old_tables) is dated
        assert to.load_manifest(path, to.read_head(path)).applicability == overlay.overlay_id
    contracts = load_unit_contracts()
    units = load_units(path, m)
    for u in units:
        assert validate_unit(contracts[u.type], u) == []
        assert span_problems(u, store.text(u.doc_id)) == []
        assert u.tables_id in (None, m.tables_id)
        assert u.type != "table_record" or u.body["pointer"]["tables_id"] in (None, m.tables_id)
        e = overlay.records[u.doc_id]
        assert (u.applicability.effective_from, u.applicability.effective_to) == (e.valid_from,
                                                                                  e.valid_to)
        assert (u.applicability.status == "superseded") is (e.superseded_by is not None)
    # no unit names one that is gone
    known = {u.unit_id for u in units}
    for u in units:
        links = [u.applicability.supersedes, u.applicability.superseded_by]
        if u.type == "rule_card":
            links += [e["unit_id"] for e in u.body["closure"]] + u.body["defined_terms"]
            links += [x["target_unit"] for x in u.body["cross_refs"]]
            cited = [x["target_ref"] for x in u.body["cross_refs"]
                     if x["resolution"] == "resolved"]
            assert all(any(cf.references._under(e["ref"], t) for t in cited)
                       for e in u.body["closure"] if e["relation"] == "cites")
        assert {i for i in links if i is not None} <= known
    # a document resolves a target for all its cards or for none, and with it all that is under it
    said: dict[str, dict[str, set[str]]] = {}
    for u in units:
        for x in u.body["cross_refs"] if u.type == "rule_card" else []:
            said.setdefault(u.doc_id, {}).setdefault(x["target_ref"], set()).add(x["resolution"])
    for by_target in said.values():
        assert all(len(r) == 1 for r in by_target.values())
        dead = [t for t, r in by_target.items() if r == {"dangling"}]
        assert not [t for t, r in by_target.items() if r == {"resolved"}
                    and any(cf.references._under(t, d) for d in dead)]
    # every chain is linked as the deriver links one
    fields = {d: e.model_dump() for d, e in overlay.records.items()}
    linked = {d: f | {"superseded_by": None, "supersedes": None} for d, f in fields.items()}
    ap._link_chains(linked, {d: [] for d in fields})
    assert linked == fields
    for u in units:
        assert u.applicability.chain == overlay.records[u.doc_id].chain_id
    reports = unit_reports(path, ids.units)
    assert {f.type: (f.sha256, f.units) for f in m.units} == {
        t: (r["sha256"], r["units"]) for t, r in reports.items()}


@pytest.mark.parametrize("gone", [{cx.DOC_OLD}, {cx.DOC_OLDEST}, {cx.DOC_OLD, cx.DOC_OLDEST}])
def test_an_unlinked_version_leaves_a_linked_chain(gone, gov_store):
    """Whichever version goes, the others are linked and dated as the deriver does it."""
    old = ap.load_overlay(gov_store.path, gov_store.snapshot_id, curation=None).records
    new = cf.validity._unlinked(old, gone, None)
    fields = {d: e.model_dump() for d, e in new.items()}
    linked = {d: f | {"superseded_by": None, "supersedes": None} for d, f in fields.items()}
    ap._link_chains(linked, {d: [] for d in fields})
    assert linked == fields
    for d in gone:
        assert new[d].chain_id not in {e.chain_id for k, e in new.items() if k != d}
        assert (new[d].valid_to, new[d].supersedes, new[d].superseded_by) == (None, None, None)


def test_planting_is_seeded(audited_stores, tmp_path):
    source = audited_stores("gov").path
    before = tree(source)

    def run(name: str, seed: int):
        path = tmp_path / name
        cf.scratch_copy(source, path)
        return ([cf.plant(path, c, 2, seed) for c in CHECKS_A], serving(path))

    assert run("a", SEED) == run("b", SEED) != run("c", SEED + 1)
    assert tree(source) == before


def test_planting_in_a_scratch_copy_leaves_its_source_as_it_was(audited_stores, tmp_path):
    source = audited_stores("gov").path
    before = tree(source)
    path = cf.scratch_copy(source, tmp_path / "copy")
    assert path == tmp_path / "copy"
    copied = tree(path)
    assert {k: v for k, v in copied.items() if k != cf.MARKER} == before
    assert json.loads((path / cf.MARKER).read_bytes()) == {
        "path": str(path.resolve()), "scratch_copy_of": str(source.resolve())}
    # existing files are replaced, never written into: not even hard links carry a change over
    linked = shutil.copytree(path, tmp_path / "linked", copy_function=os.link)
    (linked / cf.MARKER).unlink()
    (linked / cf.MARKER).write_text(json.dumps({"path": str(linked.resolve())}))
    for c in CHECKS_A:
        cf.plant(linked, c, 1, SEED)
        cf.near_misses(linked, c, 1, SEED)
    assert tree(linked) != copied == tree(path)
    assert tree(source) == before


def test_a_scratch_copy_follows_links_and_replaces_nothing(audited_stores, tmp_path):
    source = audited_stores("gov").path
    linked = tmp_path / "linked"
    linked.mkdir()
    for part in source.iterdir():
        (linked / part.name).symlink_to(part)
    path = cf.scratch_copy(linked, tmp_path / "copy")
    assert not [p for p in path.rglob("*") if p.is_symlink()]
    assert len(cf.plant(path, "review_overdue", 1, SEED)) == 1
    before = tree(path)
    with pytest.raises(FileExistsError):
        cf.scratch_copy(source, path)
    for inside in (source / "copy", source):
        with pytest.raises((ValueError, FileExistsError)):
            cf.scratch_copy(source, inside)
    assert tree(path) == before and not (source / "copy").exists()


WRITERS = {"plant": lambda p: cf.plant(p, "review_overdue", 1, SEED),
           "near_misses": lambda p: cf.near_misses(p, "review_overdue", 1, SEED),
           "repoint": lambda p: cf.repoint(p, units=[])}


@pytest.mark.parametrize("writer", WRITERS)
def test_a_store_that_is_not_a_scratch_copy_is_refused(writer, gov_store_copy):
    (gov_store_copy / cf.MARKER).unlink()
    before = tree(gov_store_copy)
    with pytest.raises(ValueError, match="not a scratch copy"):
        WRITERS[writer](gov_store_copy)
    assert tree(gov_store_copy) == before


@pytest.mark.parametrize("marker", ["another copy's", "no path", "not JSON", "a list"])
@pytest.mark.parametrize("writer", WRITERS)
def test_a_marker_that_does_not_name_the_store_it_is_in_is_refused(writer, marker, store_copy,
                                                                  audited_stores, tmp_path):
    path = tmp_path / "live"
    shutil.copytree(audited_stores("gov").path, path)
    if marker == "another copy's":
        shutil.copy(store_copy("gov") / cf.MARKER, path / cf.MARKER)
    else:
        (path / cf.MARKER).write_text(
            {"no path": '{"scratch_copy_of": "/x"}', "not JSON": "{", "a list": "[]"}[marker])
    before = tree(path)
    with pytest.raises(ValueError, match="not a scratch copy"):
        WRITERS[writer](path)
    assert tree(path) == before


def test_a_copy_of_a_copy_that_was_cut_short_has_no_marker(gov_store_copy, tmp_path,
                                                           monkeypatch):
    def stop(*a, **k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(cf.copies, "write_atomic", stop)  # stopped after the last file was copied
        with pytest.raises(KeyboardInterrupt):
            cf.scratch_copy(gov_store_copy, tmp_path / "cut")
    assert (tmp_path / "cut" / "HEAD").is_file()
    assert not (tmp_path / "cut" / cf.MARKER).exists()
    whole = cf.scratch_copy(gov_store_copy, tmp_path / "whole")
    assert len(cf.plant(whole, "review_overdue", 1, SEED)) == 1


@pytest.mark.parametrize("part", ["units", "graph/HEAD", "docs"])
@pytest.mark.parametrize("writer", WRITERS)
def test_a_copy_with_a_part_outside_it_is_refused(writer, part, store_copy, tmp_path):
    path = store_copy("gov")
    other = cf.scratch_copy(path, tmp_path / "other")
    if (path / part).is_dir():
        shutil.rmtree(path / part)
    else:
        (path / part).unlink()
    (path / part).symlink_to(other / part)
    before = tree(other)
    with pytest.raises(ValueError, match="outside the copy"):
        WRITERS[writer](path)
    assert tree(other) == before


def test_all_faults_planted_in_one_copy_are_found(gov_store_copy):
    before = audit(gov_store_copy)
    planted = [p for c in CHECKS_A for p in cf.plant(gov_store_copy, c, 2, SEED)]
    planted += [p for c in CHECKS_A for p in cf.plant(gov_store_copy, c, 1, SEED)]
    new = [f for i, f in audit(gov_store_copy).items() if i not in before]
    assert len(planted) == len(new) == 15
    assert all(sum(names(f, p) for f in new) == 1 for p in planted)


def test_units_relinked_under_the_same_envelopes_keep_their_bytes(gov_store_copy):
    c = cf.copies._read(gov_store_copy)
    assert [canonical_json(u) for u in cf.copies._relinked(c.units, c, c.envelopes)] == [
        canonical_json(u) for u in c.units]


def test_overlapping_versions_leave_no_drawbridge_row_of_the_older_one(tmp_path):
    from adr_eval.cache import Cache
    from adr_eval.llm import CachedStubClient
    from adr_store.tables import extract as ex
    from adr_store.tables.build import build_tables
    from adr_store.tables.gate import gate
    from tests.store.tables_fixtures import ecfr_doc, fixture_reply

    source = tmp_path / "s"
    docs = [ecfr_doc(ECFR_OLD), ecfr_doc(ECFR_NEW)]
    store = make_tables_store(source, docs)
    stub = CachedStubClient("stub", Cache(tmp_path / "llm"), fixture_reply)
    built = build_tables(source, "gov", with_extraction=True, client=stub,
                         max_calls=len(ex.units(store)))
    assert gate(source, built.tables_id, [], 0).promoted
    uf.promote_units(source)
    path = cf.scratch_copy(source, tmp_path / "copy")
    old, new = (d.doc_id for d, _ in docs)

    def rows(table: str) -> set[str]:
        ctx = load_audit_ctx(path, docs=None, as_of=cf.AS_OF)
        return {r.doc_id for r in ctx.tables[table]}

    assert rows("drawbridge_bridges") == rows("drawbridge_sections") == {old, new}
    (p,) = cf.plant(path, "version_overlap", 1, SEED)
    assert p.key["canonical_ref"].startswith("33 CFR 117.821")
    assert rows("drawbridge_bridges") == rows("drawbridge_sections") == {new}
    assert len(audit(path)) == 1


@pytest.mark.parametrize("check", CHECKS_A)
def test_asking_for_more_than_there_is_changes_nothing(check, gov_store_copy):
    before = tree(gov_store_copy)
    for make in (cf.plant, cf.near_misses):
        with pytest.raises(ValueError, match="not 9999"):
            make(gov_store_copy, check, 9999, SEED)
    assert tree(gov_store_copy) == before


def test_targets_that_would_be_another_fault_are_not_drawn(gov_store_copy):
    # the build resolves a target alike for a whole document, and what is under it too: a target
    # cited again, by its provision or by another, is left out (`curation_fixtures.REFERENCES`)
    with pytest.raises(ValueError, match="holds 4 resolved references"):
        cf.plant(gov_store_copy, "dead_reference", 5, SEED)
    # the older texts that cite the absent § 117.999
    with pytest.raises(ValueError, match="holds 6 provisions"):
        cf.plant(gov_store_copy, "version_overlap", 7, SEED)
    # a provision that already has two texts in force
    cf.plant(gov_store_copy, "version_overlap", 2, SEED)
    with pytest.raises(ValueError, match="holds 4 provisions"):
        cf.plant(gov_store_copy, "version_overlap", 5, SEED)


def test_what_each_corpus_can_hold(audited_stores, store_copy):
    assert {(c, k) for c in ("gov", "research", "bench") for k in CHECKS_A
            if cf.can_hold(c, k)} == set(HOLDS)
    with pytest.raises(ValueError, match="cannot hold"):
        cf.plant(store_copy("research"), "unverified_field", 1, SEED)


def test_faults_are_not_planted_beside_decisions_in_force(gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    cx.apply(store, old, cx.curate(store, old, cx.DOC_OPEN, "2026-06-01"))
    with pytest.raises(ValueError, match="without decisions"):
        cf.plant(gov_store_copy, "review_overdue", 1, SEED)


def test_fault_generator_does_not_import_the_checks():
    imported = set()
    modules = sorted(Path(cf.__file__).parent.glob("*.py"))
    assert len(modules) == 8
    for node in (n for m in modules for n in ast.walk(ast.parse(m.read_text(encoding="utf-8")))):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {node.module} | {f"{node.module}.{a.name}" for a in node.names}
    assert "adr_store.curation.model" in imported
    assert not [i for i in imported if i.startswith("adr_store.curation.checks")]


# -- the fixture store's own faults ----------------------------------------------------------------

def test_the_faults_of_the_store_are_listed(gov_store):
    found = audit(gov_store.path)
    by = {c: [f for f in found.values() if f.check == c] for c in CHECKS_A}
    (dead,), (open_,) = by["dead_reference"], by["open_ended"]
    assert (dead.subject["doc_id"], dead.subject["canonical_ref"], dead.subject["target_ref"],
            dead.subject["k"]) == (cx.DOC_NEW, "33 CFR 117.1081(c)", "33 CFR 117.999", 0)
    assert dead.finding_id == cm.finding_id("dead_reference", [
        cx.DOC_NEW, "33 CFR 117.1081(c)", "33 CFR 117.999", 0])
    assert dead.evidence[0].quote == "§ 117.999"
    assert (dead.severity, dead.repair) == ("error", ["resolve_ref", "waive"])
    assert open_.finding_id == cm.finding_id("open_ended", [cx.DOC_OPEN])
    assert open_.evidence[0].quote == json.dumps(cx.OPEN_DATES)[1:-1]
    assert (open_.severity, open_.repair) == ("error", ["set_end", "waive"])
    assert by["version_overlap"] == by["review_overdue"] == []
    fields = by["unverified_field"]
    assert fields and {f.subject["field"] for f in fields} == {"problem_abstractions"}
    assert all(f.subject["doc_id"] == cx.DOC_IRM and f.evidence and f.severity == "warning"
               and f.repair == ["confirm_field", "waive"] for f in fields)
    for check in CHECKS:
        ids = [f.finding_id for f in CHECKS[check](
            load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF))]
        assert ids == sorted(ids)


def test_superseded_units_are_added_on_request(gov_store):
    found = audit(gov_store.path, include_superseded=True).values()
    assert {f.subject["doc_id"] for f in found if f.check == "dead_reference"} == {
        cx.DOC_OLDEST, cx.DOC_OLD, cx.DOC_NEW}
    assert not [f for f in found if f.check == "version_overlap"]   # the versions meet


def test_evidence_reslices(gov_store, gov_store_copy):
    for c in CHECKS_A:
        cf.plant(gov_store_copy, c, 3, SEED)
    found = audit(gov_store_copy).values()
    assert {f.check for f in found} == set(CHECKS_A)
    for f in found:
        assert f.evidence
        for s in f.evidence:
            assert s.quote and gov_store.text(s.doc_id)[s.start:s.end] == s.quote


def test_finding_id_is_stable_across_a_rebuild(gov_store, tmp_path):
    more = [*cx.AUDIT_DOCS, uf.ecfr_117_doc("2023-06-27")]
    rebuilt = cx.make_audited(tmp_path / "rebuilt", docs=more)
    a, b = serving(gov_store.path), serving(rebuilt.path)
    assert gov_store.snapshot_id != rebuilt.snapshot_id and a.units != b.units
    assert audit(gov_store.path) == audit(rebuilt.path) != {}


def test_a_context_of_some_documents_equals_a_store_of_them(gov_store, tmp_path):
    some = [d for d in cx.AUDIT_DOCS if d[0].doc_id not in (cx.DOC_IRM, cx.TEMPORARY[0][0].doc_id)]
    docs = frozenset(d.doc_id for d, _ in some)
    only = cx.make_audited(tmp_path / "only", docs=some)
    part = load_audit_ctx(gov_store.path, docs=docs, as_of=cf.AS_OF)
    whole = load_audit_ctx(only.path, docs=None, as_of=cf.AS_OF)
    assert {u.doc_id for u in part.units} | set(part.envelopes) <= docs
    assert part.envelopes == whole.envelopes
    assert sorted(u.unit_id for u in part.units) == sorted(u.unit_id for u in whole.units)
    assert {t: [r.row for r in rows] for t, rows in part.tables.items()} == {
        t: [r.row for r in rows] for t, rows in whole.tables.items()}
    assert audit(gov_store.path, docs=docs) == audit(only.path)
    assert audit(gov_store.path, docs=frozenset()) == {}


def test_given_ids_are_read_and_not_those_in_force(gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")          # no HEAD moves
    opened = cm.finding_id("open_ended", [cx.DOC_OPEN])
    assert opened in audit(gov_store_copy)
    assert opened not in audit(gov_store_copy, ids=new)
    cx.apply(store, old, new)
    assert opened not in audit(gov_store_copy)
    assert opened in audit(gov_store_copy, ids=old)


@pytest.mark.parametrize("fault", ["missing", "other"])
def test_an_overlay_other_than_the_one_the_units_name_is_refused(fault, gov_store_copy):
    path = ap.overlay_path(gov_store_copy, Store.open(gov_store_copy).snapshot_id)
    data = path.read_bytes()
    path.unlink()
    if fault == "other":        # a valid overlay of the snapshot, in which no rule has an end
        o = ap.ApplicabilityOverlay.model_validate_json(data)
        path.write_bytes(canonical_json(o.model_copy(update={"records": {
            d: e.model_copy(update={"valid_to": None}) for d, e in o.records.items()}})))
    with pytest.raises(StoreError) as e:
        load_audit_ctx(gov_store_copy, docs=None, as_of=cf.AS_OF)
    assert str(path) in str(e.value)
    assert f"adr applicability derive --store {gov_store_copy}" in str(e.value)
    with pytest.raises(StoreError):
        cf.plant(gov_store_copy, "review_overdue", 1, SEED)
    path.unlink(missing_ok=True)
    path.write_bytes(data)
    assert load_audit_ctx(gov_store_copy, docs=None, as_of=cf.AS_OF).envelopes


def test_a_missing_curated_overlay_is_refused_by_name(gov_store_copy):
    store, old = Store.open(gov_store_copy), serving(gov_store_copy)
    new = cx.curate(store, old, cx.DOC_OPEN, "2026-06-01")
    path = cx.curated_overlay_path(gov_store_copy, store.snapshot_id, new.curation)
    path.unlink()
    with pytest.raises(StoreError) as e:
        load_audit_ctx(gov_store_copy, docs=None, as_of=cf.AS_OF, ids=new)
    assert str(path) in str(e.value) and "adr curate apply" in str(e.value)


def test_a_store_without_units_is_refused(gov_store):
    with pytest.raises(StoreError, match="no units/HEAD"):
        load_audit_ctx(gov_store.path, docs=None, as_of=cf.AS_OF, ids=Ids(None, None, None))


# -- the rules, on units made by hand ------------------------------------------------------------

DAY = date(2026, 6, 1)
A, B = "a" * 64, "b" * 64
TEXT = "See § 117.5, and § 117.5 again. The draw need not open."


def envelope(doc_id: str, start=None, end=None, *, status="codified", newer=None) -> ap.Envelope:
    return ap.Envelope(
        doc_id=doc_id, chain_id=None, version_label="v", supersedes=None, superseded_by=newer,
        valid_from=start, valid_to=end, validity_basis="unknown", status=status,
        jurisdiction=None, issuer=None, authority_tier=None, provenance=[])


def context(units, *envelopes, as_of=DAY, include_superseded=False, text=TEXT) -> AuditCtx:
    return AuditCtx(store=SimpleNamespace(text=lambda doc_id: text), corpus="gov", units=units,
                    envelopes={e.doc_id: e for e in envelopes}, docs=None, as_of=as_of,
                    include_superseded=include_superseded, tables={})


def card(doc_id: str = A, *, text: str = TEXT, targets=(("33 CFR 117.5", "dangling"),) * 2):
    spans = [[4, 11], [17, 24]]
    return uf.sample_unit(doc_id=doc_id, text=text, body=uf.rule_body(doc_id, cross_refs=[
        {"raw": TEXT[s[0]:s[1]], "target_ref": t, "target_unit": None, "resolution": r, "span": s}
        for s, (t, r) in zip(spans, targets, strict=True)]))


def test_same_dead_target_twice_in_one_provision_gives_two_findings():
    found = CHECKS["dead_reference"](context([card()]))
    assert {(f.subject["k"], f.evidence[0].start) for f in found} == {(0, 4), (1, 17)}
    assert len({f.finding_id for f in found}) == 2
    # with the first repaired, the second keeps its number, and so its id
    one = card(targets=(("33 CFR 117.5", "resolved"), ("33 CFR 117.5", "dangling")))
    (left,) = CHECKS["dead_reference"](context([one]))
    assert left.subject["k"] == 1 and left.finding_id in {f.finding_id for f in found}


def test_a_provision_id_held_twice_by_one_document_counts_through():
    second = card(text="Another text of it.")
    found = CHECKS["dead_reference"](context([card(), second]))
    assert sorted(f.subject["k"] for f in found) == [0, 1, 2, 3]
    assert len({f.finding_id for f in found}) == 4


def test_unknown_dates_count_as_in_force_and_future_or_ended_do_not():
    next_day = date(2026, 6, 2)
    cases = [(None, True), (envelope(A), True), (envelope(A, DAY), True),
             (envelope(A, next_day), False), (envelope(A, None, DAY), False),
             (envelope(A, None, next_day), True), (envelope(A, newer=B), False),
             (envelope(A, status="proposed_rule"), False)]
    for env, want in cases:
        assert in_force(env, DAY) is want, env
        found = CHECKS["dead_reference"](context([card()], *([env] if env else [])))
        assert bool(found) is want, env


def test_versions_that_meet_do_not_overlap():
    units = [card(A), card(B, text="The older text.")]
    meet = [envelope(A, DAY), envelope(B, None, DAY, newer=A)]
    check = CHECKS["version_overlap"]
    assert check(context(units, *meet)) == []
    assert check(context(units, *meet, include_superseded=True)) == []
    late = [envelope(A, DAY), envelope(B, None, date(2026, 6, 2), newer=A)]
    assert check(context(units, *late)) == []                           # superseded
    assert len(check(context(units, *late, include_superseded=True))) == 1
    (f,) = check(context(units, envelope(A, DAY), envelope(B)))
    texts = sorted(u.hashes["text"] for u in units)
    assert f.finding_id == cm.finding_id("version_overlap", ["33 CFR 117.821(a)", texts])
    assert sorted(f.subject["unit_ids"]) == sorted(u.unit_id for u in units)
    assert f.repair == ["set_end", "retire", "waive"]


def test_one_text_in_two_documents_is_no_version_overlap():
    assert CHECKS["version_overlap"](context([card(A), card(B)])) == []


def test_only_rule_cards_have_versions():
    """Two definitions under one ref are `definition_conflict`'s, not two texts of a provision."""
    units = [uf.sample_unit("concept", ref="concept:draw", doc_id=d, text=t)
             for d, t in ((A, "One text."), (B, "Another."))]
    assert CHECKS["version_overlap"](context(units)) == []


def test_two_texts_in_one_document_are_no_versions():
    one = [card(A), card(A, text="The other (a) of this section.")]
    assert CHECKS["version_overlap"](context(one)) == []
    (f,) = CHECKS["version_overlap"](context([*one, card(B, text="A third.")]))
    assert len(f.subject["texts"]) == 3


def test_a_text_that_overlaps_no_other_is_left_out():
    units = [card(A), card(B, text="Second."), card("c" * 64, text="First.")]
    envs = [envelope(A, DAY), envelope(B, date(2026, 1, 1), date(2026, 7, 1), newer=A),
            envelope("c" * 64, None, date(2026, 1, 1), newer=B)]
    (f,) = CHECKS["version_overlap"](context(units, *envs, include_superseded=True))
    assert f.subject["texts"] == sorted(u.hashes["text"] for u in units[:2])


def test_a_temporary_rule_without_dates_is_reported_without_evidence():
    env = envelope(A, date(2027, 1, 1), status="temporary_rule")        # it has not begun
    for text in ('{\n  "dates": null\n}', '{\n  "dates": ""\n}', '{\n  "title": "x"\n}'):
        (f,) = CHECKS["open_ended"](context([], env, text=text))
        assert f.evidence == [] and "states no dates" in f.detail
    # dates it does state, but not where the stored form of the document has them
    for text in ('{"dates": "Effective May 1."}', "not JSON"):
        (f,) = CHECKS["open_ended"](context([], env, text=text))
        assert f.evidence == [] and "could not be located" in f.detail
        assert "states no dates" not in f.detail
    gone = envelope(A, status="temporary_rule", newer=B)
    assert CHECKS["open_ended"](context([], gone)) == []
    assert len(CHECKS["open_ended"](context([], gone, include_superseded=True))) == 1
    for other in (envelope(A), envelope(A, None, DAY, status="temporary_rule")):
        assert CHECKS["open_ended"](context([], other)) == []


def test_a_review_is_overdue_from_the_day_after_it_was_due():
    u = card()
    due = u.model_copy(update={"governance": u.governance.model_copy(
        update={"review_due": DAY})})
    assert CHECKS["review_overdue"](context([due])) == []
    (f,) = CHECKS["review_overdue"](context([due], as_of=date(2026, 6, 2)))
    assert f.finding_id == cm.finding_id("review_overdue", [A, u.canonical_ref, "2026-06-01"])
    assert f.evidence[0].quote == TEXT and f.repair == ["review"]
