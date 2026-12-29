"""A decision set applied to the units and validity of a store (Phase 6 spec §8, `curation.
transform`): what each kind changes and leaves alone, what a proposal that no longer holds does
(nothing, and it is reported), that the result is the same however it is reached, and what every
reader then serves."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from adr_eval.cache import Cache
from adr_eval.llm import CachedStubClient
from adr_eval.probes import curation_faults as cf
from adr_store import applicability as ap
from adr_store import cli, handles, tools
from adr_store.curation import audit as ca
from adr_store.curation import gaps as cg
from adr_store.curation import state as st
from adr_store.curation import transform as tr
from adr_store.curation.model import CurationRef, DecisionSet, Proposal, Span, proposal_id
from adr_store.curation.rules import conflict
from adr_store.curation.state import Base, CurationStateError, Ids, move
from adr_store.graph.build import build_graph, graph_inputs, load_ctx
from adr_store.records import canonical_json
from adr_store.store import Store, StoreError
from adr_store.units import build as ub
from adr_store.units import index as ui
from adr_store.units import tools_units as tu
from adr_store.units.closure import closure_census
from adr_store.units.contracts import load_unit_contracts, validate_unit
from adr_store.units.ecfr import provisions
from adr_store.units.envelope import Unit, meta_sha256
from adr_store.units.overlay import (
    UnitsError,
    load_units,
    load_units_manifest,
    read_units_head,
    write_units_manifest,
)
from tests.store import curation_fixtures as cx
from tests.store import units_fixtures as uf
from tests.store.test_curation_checks_a import audit as found_in

audited_stores, store_copy = cx.audited_stores, cx.store_copy
gov_store_copy = cx.gov_store_copy
units_built_with_bindings = uf.units_built_with_bindings
units_built, units_store_with_tables = uf.units_built, uf.units_store_with_tables
NEW, OLD = uf.DOC_117_NEW, uf.DOC_117_OLD
CARD = "33 CFR 117.1081(c)"         # cites the absent § 117.999
DRAWBRIDGE = "concept:33 CFR part 117:drawbridge"
DRAWTENDER = "concept:33 CFR part 117:drawtender"
QUOTE_821B = "shall open on signal if at least four hours notice is given."
NOTICE = "an advance notice for opening"
TRACE = "Request the refund trace with Command Code REQ77 when no TC 846 has posted after 21 days."


# -- making proposals ------------------------------------------------------------------------------

def quoted(store: Store, doc_id: str, *quotes: str) -> list[Span]:
    out = []
    for q in quotes:
        start = store.text(doc_id).index(q)
        out.append(Span(doc_id=doc_id, start=start, end=start + len(q), quote=q))
    return out


def proposal(kind: str, target: dict, change: dict | None = None, evidence=(), **kw) -> Proposal:
    return Proposal(**{
        "format_version": "0.1", "kind": kind, "target": target, "change": change or {},
        "evidence": list(evidence), "answers": None, "proposer": "user:ann", "via": "cli",
        "proposed_at": "2026-12-28T10:00:00Z",
        "reason": "it is not wanted" if kind == "retire" else None, **kw})


def set_(*proposals: Proposal) -> DecisionSet:
    return DecisionSet(format_version="0.1", proposals=list(proposals))


def base_units(store: Store, units_id: str | None = None) -> list[Unit]:
    m = load_units_manifest(store.path, units_id or read_units_head(store.path))
    return load_units(store.path, m)


def named(units: list[Unit], ref: str, doc_id: str = NEW) -> Unit:
    found = [u for u in units if (u.canonical_ref, u.doc_id) == (ref, doc_id)]
    assert len(found) == 1, ref
    return found[0]


def resolves(store: Store, to="33 CFR 117.821(b)", quote=QUOTE_821B, k=0, doc=NEW) -> Proposal:
    return proposal("resolve_ref", {"doc_id": doc, "canonical_ref": CARD,
                                    "target_ref": "33 CFR 117.999", "k": k},
                    {"resolved_ref": to}, quoted(store, doc, quote))


def aliases(store: Store, unit: Unit, label="drawspan", doc=OLD, quote="have the drawspan closed"
            ) -> Proposal:
    return proposal("add_alias", {"unit_id": unit.unit_id}, {"label": label},
                    quoted(store, doc, quote))


def ends(store: Store, doc: str = NEW, on: str = "2027-02-01", quote=QUOTE_821B) -> Proposal:
    return proposal("set_end", {"doc_id": doc}, {"valid_to": on}, quoted(store, doc, quote))


def adds(store: Store, title=NOTICE, doc=NEW, body=None, type_="concept") -> Proposal:
    body = body or ("the District Commander may authorize a drawbridge to operate under an "
                    "advance notice for opening.")
    return proposal("add_unit", {"doc_id": doc}, {"type": type_, "title": title, "body": body},
                    quoted(store, doc, body))


def confirms(unit: Unit, field="when_to_use", verdict="verified") -> Proposal:
    return proposal("confirm_field", {"unit_id": unit.unit_id, "field": field},
                    {"verdict": verdict},
                    [Span(doc_id=unit.doc_id, start=q["span"][0], end=q["span"][1],
                          quote=q["text"]) for q in unit.body[field]["quotes"]])


def retires(unit: Unit, **kw) -> Proposal:
    return proposal("retire", {"unit_id": unit.unit_id}, **kw)


def reviews(unit: Unit, owner="Bridge Desk", at="2026-12-01", due="2027-12-01") -> Proposal:
    return proposal("review", {"unit_id": unit.unit_id},
                    {"owner": owner, "reviewed_at": at, "review_due": due})


def model_built(store: Store) -> str:
    """A build whose procedures have model-written fields (a stub's); its id."""
    llm = CachedStubClient("stub", Cache(store.path.with_name("replies")), cx.procedure_reply)
    return ub.build_units(store.path, "gov", passes=("procedure",), client=llm,
                          curation=None).units_id


def one_of_each(store: Store, units: list[Unit]) -> dict[str, Proposal]:
    """One proposal of each kind that changes units, none on what another one changes."""
    procedure = next(u for u in units if u.type == "procedure")
    return {
        "resolve_ref": resolves(store), "add_alias": aliases(store, named(units, DRAWBRIDGE)),
        "confirm_field": confirms(procedure), "add_unit": adds(store),
        "retire": retires(named(units, "33 CFR 117.901(b)")),
        "review": reviews(named(units, "33 CFR 117.5(p1)"))}


def overlay_of(store: Store) -> ap.Applicability:
    return ap.load_overlay(store.path, store.snapshot_id, curation=None)


def derived_of(store: Store) -> ap.ApplicabilityOverlay:
    return ap.ApplicabilityOverlay.model_validate_json(
        ap.overlay_path(store.path, store.snapshot_id).read_bytes())


def curated(store: Store, units: list[Unit], *proposals: Proposal
            ) -> tuple[dict[str, Unit], list[tr.Orphan]]:
    out, orphans = tr.curate_units(units, set_(*proposals), store, overlay_of(store), "gov")
    return {u.unit_id: u for u in out}, orphans


def put_in_force(store: Store, *proposals: Proposal, base: str | None = None) -> str:
    """The set applied, its units in force; the curated units id."""
    base = base or read_units_head(store.path)
    s = set_(*proposals)
    units, _ = tr.write_curated_units(store.path, base, s)
    c = st.write_set(store.path, s)
    move(store.path, Ids(c, units, None), Base(store.snapshot_id, base, None))
    return units


def tools_as(store: Store, who: str) -> tools.Tools:
    return tools.Tools(store.path, acl=True, caller=who, clock=lambda: uf.T0 + timedelta(minutes=1))


def tree(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*"))
            if p.is_file()}


def changed(a, b, at: str = "") -> set[str]:
    """The paths at which two unit dicts differ; a list that got longer or shorter is one."""
    if isinstance(a, dict) and isinstance(b, dict) and set(a) == set(b):
        return {p for k in a for p in changed(a[k], b[k], f"{at}.{k}".lstrip("."))}
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return {p for i, (x, y) in enumerate(zip(a, b, strict=True))
                for p in changed(x, y, f"{at}[{i}]")}
    if isinstance(a, dict) and isinstance(b, dict):
        return {p for k in set(a) | set(b) for p in (
            changed(a[k], b[k], f"{at}.{k}") if k in a and k in b else {f"{at}.{k}"})}
    return set() if a == b else {at}


def differences(before: list[Unit], after: dict[str, Unit]) -> dict[str, set[str]]:
    """Unit id -> what differs, for each unit that is new or changed; none may be gone."""
    old = {u.unit_id: u for u in before}
    assert set(old) <= set(after)
    diff = {i: {"new"} if i not in old else changed(old[i].model_dump(mode="json"),
                                                    u.model_dump(mode="json"))
            for i, u in after.items()}
    return {i: d for i, d in diff.items() if d}


MARK = {"lineage.curated_by", "hashes.meta"}


# -- the transform ---------------------------------------------------------------------------------

def test_empty_set_returns_the_same_units_and_ids(units_built):
    store, base = units_built, read_units_head(units_built.path)
    units = base_units(store)
    assert tr.curate_units(units, set_(), store, overlay_of(store), "gov") == (units, [])
    assert tr.curate_overlay(derived_of(store), set_(), store) == (None, [])
    new, orphans = tr.write_curated_units(store.path, base, set_())
    m, old = load_units_manifest(store.path, new), load_units_manifest(store.path, base)
    assert orphans == [] and m.units == old.units and m.applicability == old.applicability
    assert m == old.model_copy(update={"curation": CurationRef(
        id=st.write_set(store.path, set_()), base=base)})
    assert ub.build_units(store.path, "gov").units_id == base      # no set is in force


def test_transform_of_the_base_equals_a_fresh_curated_build(units_built, tmp_path):
    """L1: whichever way, the same files with the same bytes."""
    store = units_built
    base = model_built(store)
    s = set_(ends(store), *one_of_each(store, base_units(store, base)).values(), ends(
        store, uf.DOC_165, quote="§ 165.T01"))
    other = tmp_path / "other"
    shutil.copytree(store.path, other)
    units_id, orphans = tr.write_curated_units(store.path, base, s)
    assert orphans == []
    c = st.write_set(other, s)
    move(other, Ids(c, base, None), Base(store.snapshot_id, base, None))
    llm = CachedStubClient("stub", Cache(tmp_path / "again"), cx.procedure_reply)
    fresh = ub.build_units(other, "gov", passes=("procedure",), client=llm)
    assert fresh.units_id == units_id != base
    for part in ("units", "applicability", "curation/reports", "curation/sets"):
        got, want = tree(other / part), tree(store.path / part)
        got.pop("HEAD", None), want.pop("HEAD", None)
        assert got == want and got, part
    m = load_units_manifest(store.path, units_id)
    assert m.curation == CurationRef(id=c, base=base) and fresh.files == m.units
    assert ub.build_units(other, "gov", passes=("procedure",), client=llm,
                          curation=None).units_id == base
    assert ub.unit_reports(other, units_id) == fresh.reports


@pytest.mark.parametrize("kind", tr.UNIT_KINDS)
def test_each_kind_changes_only_what_it_names(kind, units_built):
    store = units_built
    units = base_units(store, model_built(store))
    p = one_of_each(store, units)[kind]
    before = [u.model_dump(mode="json") for u in units]
    after, orphans = curated(store, units, p)
    assert orphans == [] and [u.model_dump(mode="json") for u in units] == before     # pure
    procedure = next(u for u in units if u.type == "procedure").unit_id
    card, bridge = named(units, CARD).unit_id, named(units, DRAWBRIDGE).unit_id
    added = f"concept/concept:33 CFR 117.40:{NOTICE}/"
    want = {
        "resolve_ref": {card: {"body.cross_refs[0].resolution", "body.cross_refs[0].target_unit",
                               "body.closure"}},
        "add_alias": {bridge: {"body.alt_labels", "body.hidden_labels"},
                      named(units, "33 CFR 117.31(a)").unit_id: {
                          "body.closure", "body.defined_terms"}},
        "confirm_field": {procedure: set()},
        "add_unit": {next((i for i in after if i.startswith(added)), added): {"new"},
                     named(units, "33 CFR 117.40(a)").unit_id: {
                         "body.closure", "body.defined_terms"}},
        "retire": {named(units, "33 CFR 117.901(b)").unit_id: {
                       "applicability.status", "applicability.supersedes"},
                   named(units, "33 CFR 117.901(b)", OLD).unit_id: {
                       "applicability.superseded_by"},
                   named(units, "33 CFR 117.901(c)").unit_id: {
                       "body.closure", "body.cross_refs[0].target_unit"}},
        "review": {named(units, "33 CFR 117.5(p1)").unit_id: {
            "governance.owner", "governance.last_verified_at", "governance.review_due"}},
    }[kind]
    if kind == "confirm_field":     # what the model wrote was accepted by code before
        assert next(u for u in units if u.unit_id == procedure).body["when_to_use"][
            "status"] == "verified"
    want = {i: d if d == {"new"} else d | MARK for i, d in want.items()}
    assert differences(units, after) == want
    contracts = load_unit_contracts()
    check = ub._span_check(store)
    for i in want:
        u = after[i]
        assert u.lineage.curated_by == [proposal_id(p)] and u.hashes["meta"] == meta_sha256(u)
        assert validate_unit(contracts[u.type], u) == [] and check(u) == []


def test_a_confirmed_or_nulled_field(units_built):
    store = units_built
    units = base_units(store, model_built(store))
    unit = next(u for u in units if u.type == "procedure")
    accepted = next(n for n, f in unit.body.items() if isinstance(f, dict)
                    and f.get("status") == "auto-accepted")
    after, _ = curated(store, units, confirms(unit, accepted))
    assert differences(units, after) == {unit.unit_id: {f"body.{accepted}.status"} | MARK}
    assert after[unit.unit_id].body[accepted] == unit.body[accepted] | {"status": "verified"}
    after, _ = curated(store, units, confirms(unit, "when_to_use", "null"))
    assert after[unit.unit_id].body["when_to_use"] == {
        "value": None, "quotes": [], "status": None, "null_reason": "ungrounded"}
    assert differences(units, after).keys() == {unit.unit_id}


def test_the_units_keep_the_order_they_are_given_in(units_built):
    store = units_built
    units = sorted(base_units(store), key=lambda u: u.unit_id)
    out, _ = tr.curate_units(units, set_(adds(store)), store, overlay_of(store), "gov")
    assert len(out) == len(units) + 1
    assert [u.unit_id for u in out] == sorted(u.unit_id for u in out)


def test_alias_is_found_by_define_and_unit_search_and_links_cards(units_built):
    store = units_built
    units = base_units(store)
    bridge, card = named(units, DRAWBRIDGE), named(units, "33 CFR 117.31(a)")
    t = uf.as_auditor(store)
    assert t.define("drawspan").senses == [] and bridge.unit_id not in {
        h["unit_id"] for h in t.unit_search("drawspan", ["concept"]).hits}
    p = aliases(store, bridge)
    put_in_force(store, p)
    t = uf.as_auditor(store)
    for term in ("drawspan", "Drawspans"):      # the plural is a hidden label
        assert [(s.unit_id, s.curated) for s in t.define(term).senses] == [(bridge.unit_id, True)]
    assert t.unit_search("drawspan", ["concept"]).hits[0]["unit_id"] == bridge.unit_id
    found = t.rule_lookup(rule_id="33 CFR 117.31(a)").cards[0]
    defines = [e["ref"] for e in found.closure if e["relation"] == "defines"]
    assert defines == [DRAWTENDER, DRAWBRIDGE] and found.curated is True
    now = {u.unit_id: u for u in base_units(store)}
    assert now[card.unit_id].body["defined_terms"] == [
        named(units, DRAWTENDER).unit_id, bridge.unit_id]
    # the older version's concept was not given it, and its card names no concept of the newer
    assert differences(units, now).keys() == {bridge.unit_id, card.unit_id}


def test_resolved_reference_enters_the_closure(units_built):
    store = units_built
    units = base_units(store)
    after, orphans = curated(store, units, resolves(store))
    card, to = after[named(units, CARD).unit_id], named(units, "33 CFR 117.821(b)")
    x = named(units, CARD).body["cross_refs"][0]
    assert orphans == [] and card.body["cross_refs"] == [
        {**x, "resolution": "resolved", "target_unit": to.unit_id}]
    first, *rest = card.body["closure"]
    r = to.source_refs[0]
    assert first == {"relation": "cites", "ref": to.canonical_ref, "unit_id": to.unit_id,
                     "doc_id": NEW, "span": [r.start, r.end]}
    assert rest == named(units, CARD).body["closure"]
    # a section gives what is under it, as one that was resolved from the start does
    after, _ = curated(store, units, resolves(store, "33 CFR 117.31", "Commercial vessels engaged"))
    cites = [(e["ref"], e["unit_id"] is None) for e in after[card.unit_id].body["closure"]
             if e["relation"] == "cites"]
    by_law = [(e["ref"], e["unit_id"] is None) for e in named(
        units, "33 CFR 117.1081(a)(1)").body["closure"] if e["relation"] == "cites"]
    assert cites == [c for c in by_law if c[0].startswith("33 CFR 117.31")] and len(cites) == 5
    assert after[card.unit_id].body["cross_refs"][0]["target_unit"] is None


def test_the_report_of_curated_cards_counts_them_again(units_built):
    store = units_built
    base = read_units_head(store.path)
    units_id, _ = tr.write_curated_units(store.path, base, set_(resolves(store)))
    report = ub.unit_reports(store.path, units_id)["rule_card"]
    cards = [u for u in base_units(store, units_id) if u.type == "rule_card"]
    census = closure_census(cards, [p for d in sorted({c.doc_id for c in cards})
                                    for p in provisions(store, d)])
    assert {k: report[k] for k in census} == json.loads(json.dumps(census))
    assert report["resolution"]["dangling"] == ub.unit_reports(store.path, base)["rule_card"][
        "resolution"]["dangling"] - 1


# -- retired units ---------------------------------------------------------------------------------

def test_retired_unit_is_absent_from_every_unit_tool_but_its_own_id(units_built):
    store = units_built
    units = base_units(store)
    procedure = next(u for u in units if u.type == "procedure")
    table = next(u for u in units if u.type == "table_record")
    card, citing = named(units, "33 CFR 117.901(b)"), named(units, "33 CFR 117.901(c)")
    tender = named(units, DRAWTENDER)
    gone = {u.unit_id: u for u in (procedure, table, card, tender)}
    t = uf.as_auditor(store)
    before = {h["unit_id"] for q in (procedure.title, "Harbor Avenue Bridge", "drawtender", "table")
              for h in t.unit_search(q, limit=50).hits}
    assert set(gone) <= before
    units_id = put_in_force(store, *(retires(u) for u in gone.values()))
    t = uf.as_auditor(store)
    for q in (procedure.title, "Harbor Avenue Bridge", "drawtender", "table"):
        assert not set(gone) & {h["unit_id"] for h in t.unit_search(q, limit=50).hits}
    assert procedure.unit_id not in {
        e["unit_id"] for e in t.procedure_lookup(procedure.title).catalog}
    assert not set(gone) & {c.unit_id for c in t.rule_lookup("Harbor Avenue", limit=50).cards}
    assert t.define("drawtender").senses == []
    for rule in ("33 CFR 117.901(b)", card.unit_id):
        with pytest.raises(tools.ToolError, match=f"^{tools.UNKNOWN_RULE}$"):
            t.rule_lookup(rule_id=rule)
    with pytest.raises(tools.ToolError, match=f"^{tools.UNKNOWN_PROCEDURE}$"):
        t.procedure_lookup(id=procedure.canonical_ref)
    shown = t.rule_lookup(rule_id="33 CFR 117.901(c)").cards[0]
    assert "cites" not in {e["relation"] for e in shown.closure}
    for c in t.rule_lookup(rule_id="33 CFR 117.31(b)").cards:
        assert "drawtender" not in " ".join(e["ref"] for e in c.closure)
    # by its own id, which a citation of it can still hold
    entry = t.procedure_lookup(id=procedure.unit_id).catalog[0]
    assert entry["status"] == "retired" and entry["curated"] is True
    res = t.procedure_lookup(id=procedure.unit_id, view="skill")
    assert (res.status, res.curated) == ("retired", True)
    m = load_units_manifest(store.path, units_id)
    us = tu.UnitSet.of(store.path, units_id, m, ui.default_tuning("gov"))
    for i in gone:
        assert us.units[i].applicability.status == "retired" and tr.is_retired(us.units[i])
        assert i not in {u.unit_id for u in us.by_type[us.units[i].type]}
        assert i not in {d.unit_id for d in us.index.docs}
    for u in us.units.values():
        if u.type == "rule_card":
            assert not set(gone) & {e["unit_id"] for e in u.body["closure"]}
            assert not set(gone) & {x["target_unit"] for x in u.body["cross_refs"]}
            assert not set(gone) & set(u.body["defined_terms"])
    assert us.units[citing.unit_id].body["cross_refs"][0]["resolution"] == "resolved"


def test_a_retired_concept_is_no_longer_a_broader_or_narrower_one(units_built):
    store = units_built
    units = base_units(store)
    narrow = named(units, "concept:33 CFR 165.T01:designated representative", uf.DOC_165)
    wide = named(units, "concept:33 CFR part 165:designated representative", uf.DOC_165)
    assert narrow.body["broader"] == [wide.unit_id]
    after, _ = curated(store, units, retires(wide))
    assert after[narrow.unit_id].body["broader"] == []
    assert differences(units, after)[narrow.unit_id] >= {"body.broader"} | MARK


def test_retired_unit_text_is_still_found_by_search_and_read(units_built):
    store = units_built
    card = named(base_units(store), "33 CFR 117.901(b)")
    t = uf.as_auditor(store)
    before = [h.to_dict() for h in t.search("Harbor Avenue Bridge 24 hours notice").hits]
    put_in_force(store, retires(card))
    assert named(base_units(store), card.canonical_ref).applicability.status == "retired"
    t = uf.as_auditor(store)
    hits = [h.to_dict() for h in t.search("Harbor Avenue Bridge 24 hours notice").hits]
    assert hits == before and any(
        h["doc_id"] == NEW and h["char_start"] <= card.source_refs[0].start < h["char_end"]
        for h in hits)
    r = card.source_refs[0]
    assert t.read(NEW, r.start, r.end).text == card.body["text"]


# -- validity --------------------------------------------------------------------------------------

def test_set_end_writes_a_curated_overlay_and_leaves_the_derived_bytes(units_built):
    store = units_built
    snap, base = store.snapshot_id, read_units_head(store.path)
    path = ap.overlay_path(store.path, snap)
    before = tree(store.path)
    p = ends(store)
    units_id, orphans = tr.write_curated_units(store.path, base, set_(p))
    c = st.write_set(store.path, set_(p))
    assert orphans == [] and path.read_bytes() == before[str(path.relative_to(store.path))]
    assert {k: v for k, v in tree(store.path).items() if k in before} == before
    file = cx.overlay_of(store.path, units_id)
    m = load_units_manifest(store.path, units_id)
    own = ap.load_overlay(store.path, snap, m.applicability, curation=c)
    assert file.name == f"curated-{c[:16]}-{m.applicability[:16]}.json"
    assert m.applicability == own.overlay_id == hashlib.sha256(file.read_bytes()).hexdigest()
    derived = overlay_of(store)
    diff = {d: changed(derived.records[d].model_dump(mode="json"), e.model_dump(mode="json"))
            for d, e in own.records.items()}
    assert {d for d, x in diff.items() if x} == {NEW}
    assert diff[NEW] == {"valid_to", "provenance"}
    assert own.records[NEW].valid_to == date(2027, 2, 1)
    source, = (x for x in own.records[NEW].provenance if x.field == "valid_to")
    assert (source.source, source.char_start, source.char_end) == (
        f"curation:{proposal_id(p)}", p.evidence[0].start, p.evidence[0].end)
    after = {u.unit_id: u for u in base_units(store, units_id)}
    diff = differences(base_units(store, base), after)
    assert diff.keys() == {i for i, u in after.items() if u.doc_id == NEW}
    assert all(x == {"applicability.effective_to"} | MARK for x in diff.values())


def test_every_tool_reads_the_curated_dates(units_built):
    store = units_built
    later = {"as_of": "2027-06-01"}
    t = uf.as_auditor(store)
    assert t.rule_lookup(rule_id="33 CFR 117.901(b)", **later).cards
    old = t.rule_lookup(rule_id="33 CFR 117.901(b)").handle
    put_in_force(store, ends(store))
    t = uf.as_auditor(store)
    with pytest.raises(tools.ToolError, match=f"^{tools.UNKNOWN_RULE}$"):
        t.rule_lookup(rule_id="33 CFR 117.901(b)", **later)
    assert NEW not in {h.doc_id for h in t.search("Harbor Avenue", filters=later).hits}
    assert t.rule_lookup(rule_id="33 CFR 117.901(b)").cards[0].curated is True
    # a handle of the base still gives the base
    assert t.rule_lookup(rule_id="33 CFR 117.901(b)", handle=old, **later).cards


def test_an_added_unit_ends_with_its_document(units_built):
    store = units_built
    p, q = ends(store), adds(store)
    after, orphans = curated(store, base_units(store), p, q)
    new, = (u for u in after.values() if u.title == NOTICE)
    assert orphans == [] and new.applicability.effective_to == date(2027, 2, 1)
    assert new.lineage.curated_by == sorted([proposal_id(p), proposal_id(q)])


def test_a_set_whose_ends_are_all_orphans_still_has_its_overlay(units_built):
    """Ruling 6: every reader can then tell a missing overlay from none being needed."""
    store = units_built
    snap, base = store.snapshot_id, read_units_head(store.path)
    p = ends(store, OLD, quote="have the drawspan closed")         # it has a newer version
    overlay, orphans = tr.curate_overlay(derived_of(store), set_(p), store)
    assert overlay == derived_of(store)
    assert [o.pid for o in orphans] == [proposal_id(p)] and "newer version" in orphans[0].reason
    units_id, orphans = tr.write_curated_units(store.path, base, set_(p))
    st.write_set(store.path, set_(p))
    assert len(orphans) == 1 and cx.overlay_of(store.path, units_id).read_bytes() == (
        ap.overlay_path(store.path, snap).read_bytes())
    assert load_units_manifest(store.path, units_id).units == load_units_manifest(
        store.path, base).units
    # a set that ends no document has none
    s = set_(aliases(store, named(base_units(store), DRAWBRIDGE)))
    assert tr.curate_overlay(derived_of(store), s, store) == (None, [])
    units_id, _ = tr.write_curated_units(store.path, base, s)
    st.write_set(store.path, s)
    assert not cx.overlay_of(store.path, units_id).exists()


def test_a_missing_curated_overlay_is_refused_by_every_reader(units_built, layers_on):
    store = units_built
    snap = store.snapshot_id
    units_id = put_in_force(store, ends(store))
    c = st.serving(store.path).curation
    t = uf.as_auditor(store)
    res = t.search("drawbridge")
    file = cx.overlay_of(store.path, units_id)
    id_ = load_units_manifest(store.path, units_id).applicability
    data = file.read_bytes()
    file.unlink()
    with pytest.raises(CurationStateError, match="is missing"):
        ap.overlay_file(store.path, snap, c, id_)
    with pytest.raises(CurationStateError, match="is missing"):
        ap.load_overlay(store.path, snap, id_, curation=c)
    # without the id of its units it is not known which of the set's dates are meant
    with pytest.raises(CurationStateError, match="no units in use say which"):
        ap.overlay_file(store.path, snap, c)
    with pytest.raises(CurationStateError, match="is missing"):
        handles.served(store.path, snap)
    with pytest.raises(StoreError, match="is missing"):
        load_ctx(graph_inputs(store.path))
    for tool in (t, uf.as_auditor(store)):
        for call in (lambda x: x.search("drawbridge"), lambda x: x.define("drawbridge"),
                     lambda x: x.rule_lookup("drawbridge")):
            with pytest.raises(tools.ToolError, match="is missing"):
                call(tool)
        with pytest.raises(tools.ToolError, match="^handle no longer available: applicability$"):
            tool.search("drawbridge", handle=res.handle)
    # one that is another than the units were built with is refused too
    file.write_bytes(ap.overlay_path(store.path, snap).read_bytes())
    with pytest.raises(CurationStateError, match=f"units {units_id[:12]} were built with"):
        handles.served(store.path, snap)
    with pytest.raises(tools.ToolError, match="were built with"):
        uf.as_auditor(store).search("drawbridge")
    file.write_bytes(data)
    assert uf.as_auditor(store).search("drawbridge") == res


def test_the_gate_refuses_units_without_their_curated_overlay(tmp_path):
    from adr_store.bindings.manifest import load_bindings, read_bindings_head, write_bindings
    from adr_store.gate.server import load_enforcement

    store = uf.make_units_built_with_bindings(tmp_path / "s")
    m, bindings = load_bindings(store.path, read_bindings_head(store.path))
    s = set_(ends(store))
    units, _ = tr.write_curated_units(store.path, read_units_head(store.path), s)
    bid, _ = write_bindings(store.path, m.snapshot, units, m.tables_id, list(bindings),
                            known_draws=m.known_draws)
    assert load_enforcement(store.path, bid).envelopes[NEW].valid_to == date(2027, 2, 1)
    st.write_set(store.path, s)
    cx.overlay_of(store.path, units).unlink()
    with pytest.raises(StoreError, match="is missing"):
        load_enforcement(store.path, bid)


def test_a_base_without_a_decision_set_is_refused(units_built):
    """`curation/HEAD` was lost: what is served would silently be other data."""
    store = units_built
    put_in_force(store, aliases(store, named(base_units(store), DRAWBRIDGE)))
    ids = st.serving(store.path)
    (store.path / "curation" / "HEAD").unlink()
    for call in (lambda: st.serving(store.path), lambda: st.serving(store.path, store.snapshot_id),
                 lambda: st.in_force(store.path, store.snapshot_id)):
        with pytest.raises(CurationStateError, match="curation/HEAD is missing"):
            call()
    with pytest.raises(tools.ToolError, match="curation/HEAD is missing"):
        uf.as_auditor(store).search("drawbridge")
    with pytest.raises(CurationStateError, match="curation/HEAD is missing"):
        ub.build_units(store.path, "gov")
    with pytest.raises(CurationStateError, match="base"):       # nor is such a state made
        move(store.path, Ids(None, ids.units, None), Base(store.snapshot_id, ids.units, None))
    move(store.path, ids, Base(store.snapshot_id, ids.units, None))     # it can be repaired
    assert st.serving(store.path) == ids


# -- what no longer holds --------------------------------------------------------------------------

def moved(p: Proposal) -> Proposal:
    s = p.evidence[0]
    return p.model_copy(update={"evidence": [s.model_copy(update={
        "start": s.start + 1, "end": s.end + 1})]})


def orphan_cases(store: Store, units: list[Unit]) -> dict[str, tuple[Proposal, str]]:
    each = one_of_each(store, units)
    bridge = named(units, DRAWBRIDGE)
    body = each["add_unit"].change["body"]
    ghost = {"unit_id": "concept/x/000000000000/0000000000000000"}
    return {
        **{f"moved {k}": (moved(p), "does not hold the quote") for k, p in each.items()
           if p.evidence},
        "moved set_end": (moved(ends(store)), "does not hold the quote"),
        "unit gone": (each["add_alias"].model_copy(update={"target": ghost}), "there is no unit"),
        "retired unit gone": (each["retire"].model_copy(update={"target": ghost}),
                              "there is no unit"),
        "document gone": (ends(store).model_copy(update={"target": {"doc_id": "ab" * 32}}),
                          "there is no document"),
        "quoted document gone": (each["retire"].model_copy(update={"evidence": [
            Span(doc_id="ab" * 32, start=0, end=1, quote="x")]}), "there is no document"),
        "reference gone": (each["resolve_ref"].model_copy(update={
            "target": each["resolve_ref"].target | {"k": 1}}), "no such dead reference"),
        "provision gone": (resolves(store, "33 CFR 117.77"), "holds no provision"),
        "quote of another place": (resolves(store, "33 CFR 117.901(b)"), "must be quoted from"),
        "alias it has": (aliases(store, bridge, "Drawbridge", NEW, "Drawbridge means"),
                         "already has the label"),
        "title in no quote": (adds(store, "tide gate"), "no quote of the evidence holds"),
        "body is no quote": (each["add_unit"].model_copy(update={
            "change": each["add_unit"].change | {"body": body[:-1]}}), "must be one of the quotes"),
        "FAQ outside bench": (adds(store, QUOTE_821B, body=QUOTE_821B, type_="faq"),
                              "bench corpus only"),
        "a unit there is": (adds(store, "Drawbridge", body=bridge.body["definition"]["text"]),
                            "there is a unit"),
        "misshapen": (each["add_alias"].model_copy(update={"change": {}}), "exactly label"),
    }


def test_quote_that_moved_is_an_orphan_and_changes_nothing(units_built):
    store = units_built
    base = model_built(store)
    units = base_units(store, base)
    for name, (p, reason) in orphan_cases(store, units).items():
        after, orphans = curated(store, units, p)
        assert differences(units, after) == {}, name
        assert [o.pid for o in orphans] == [proposal_id(p)], name
        assert reason in orphans[0].reason, (name, orphans[0].reason)
    # beside others, whose changes are what they are without it
    good = one_of_each(store, units)
    bad = {n: p for n, (p, _) in orphan_cases(store, units).items()}
    after, orphans = curated(store, units, *good.values(), *bad.values())
    assert after == curated(store, units, *good.values())[0]
    assert [o.pid for o in orphans] == sorted(map(proposal_id, bad.values()))
    s = set_(*good.values(), *bad.values())
    units_id, orphans = tr.write_curated_units(store.path, base, s)
    file = store.path / "curation" / "reports" / f"{units_id[:16]}.json"
    assert json.loads(file.read_bytes()) == [{"pid": o.pid, "reason": o.reason} for o in orphans]
    assert {o.pid for o in orphans} == set(map(proposal_id, bad.values()))
    assert ca.orphans_of(store.path, units_id) == [o.pid for o in orphans]


def test_proposals_that_change_one_thing_twice(units_built):
    """`decide` approves no such pair; a set that has one applies the first by id."""
    store = units_built
    units = base_units(store)
    bridge = named(units, DRAWBRIDGE)
    for a, b in ((resolves(store), resolves(store, "33 CFR 117.901(b)", "at least 24 hours")),
                 (retires(bridge), aliases(store, bridge)),
                 (reviews(bridge), reviews(bridge, "Other Desk", None, None))):
        first, second = sorted((a, b), key=proposal_id)
        after, orphans = curated(store, units, a, b)
        assert [o.pid for o in orphans] == [proposal_id(second)]
        assert proposal_id(first)[:12] in orphans[0].reason
        assert after == curated(store, units, first)[0]


def test_a_waiver_is_neither_applied_nor_an_orphan(units_built):
    store = units_built
    base = read_units_head(store.path)
    p = proposal("waive", {"finding_id": "0" * 64, "check": "dead_reference"},
                 {"reason": "accepted"})
    units_id, orphans = tr.write_curated_units(store.path, base, set_(p))
    assert orphans == [] and base_units(store, units_id) == base_units(store, base)
    file = store.path / "curation" / "reports" / f"{units_id[:16]}.json"
    assert file.read_bytes() == b"[]\n"        # written also when there is none
    assert units_id != base


def test_applying_twice_gives_the_same_id(units_built):
    store = units_built
    base = model_built(store)
    good = one_of_each(store, base_units(store, base))
    s = set_(ends(store), *good.values(), moved(aliases(store, named(
        base_units(store), DRAWTENDER), "person", NEW, "the person who operates")))
    first = tr.write_curated_units(store.path, base, s)
    files = tree(store.path)
    assert tr.write_curated_units(store.path, base, s) == first and tree(store.path) == files
    # and a set is applied to an uncurated build only
    with pytest.raises(UnitsError, match="are themselves a curated build"):
        tr.write_curated_units(store.path, first[0], s)


# -- the base --------------------------------------------------------------------------------------

def test_the_base_stays_as_it_was_and_no_head_moves(units_built):
    store = units_built
    base = model_built(store)
    before = tree(store.path)
    s = set_(ends(store), *one_of_each(store, base_units(store, base)).values())
    units_id, _ = tr.write_curated_units(store.path, base, s)
    after = tree(store.path)
    assert {k: after[k] for k in before} == before
    new = sorted(k.split("/")[0] for k in set(after) - set(before))
    assert set(new) == {"applicability", "curation", "units"}
    assert not (store.path / "curation" / "HEAD").exists()
    m, old = load_units_manifest(store.path, units_id), load_units_manifest(store.path, base)
    kept = {f.type for f in m.units if f in old.units}
    assert kept == {"table_record"} and [f.type for f in m.units] == [f.type for f in old.units]
    assert (m.passes, m.tables_id, m.corpus) == (old.passes, old.tables_id, old.corpus)


def test_a_base_that_cannot_be_used_is_refused(units_built, tmp_path):
    store = units_built
    base = read_units_head(store.path)
    m = load_units_manifest(store.path, base)
    none, _ = write_units_manifest(store.path, m.model_copy(update={"applicability": None}))
    with pytest.raises(StoreError, match="adr applicability derive"):
        tr.write_curated_units(store.path, none, set_(ends(store)))
    contracts = tmp_path / "units"
    shutil.copytree(ub.UNIT_CONTRACT_DIR, contracts)
    file = contracts / "concept.json"
    file.write_text(file.read_text().replace("A defined term in one scope", "A term in one scope"))
    with pytest.raises(UnitsError, match="another contract"):
        tr.write_curated_units(store.path, base, set_(), contracts_dir=contracts)
    ap.overlay_path(store.path, store.snapshot_id).unlink()
    with pytest.raises(StoreError, match="applicability"):
        tr.write_curated_units(store.path, base, set_(resolves(store)))


def test_model_filled_fields_survive_without_a_reply_cache(units_store_with_tables, monkeypatch):
    store = units_store_with_tables
    base = model_built(store)
    shutil.rmtree(store.path.with_name("replies"))

    def no_model(*a, **k):
        raise AssertionError("a curated build asks no model")

    monkeypatch.setattr("adr_store.tables.extract.metered_client", no_model)
    units = base_units(store, base)
    unit = next(u for u in units if u.type == "procedure")
    p = confirms(unit, "problem_abstractions" if unit.body["problem_abstractions"]["value"]
                 else "when_to_use")
    q = retires(next(u for u in units if u.type == "table_record"))
    units_id, orphans = tr.write_curated_units(store.path, base, set_(p, q))
    after = {u.unit_id: u for u in base_units(store, units_id)}
    assert orphans == [] and after[unit.unit_id].lineage.curated_by == [proposal_id(p)]
    for u in units:
        if u.type == "procedure":
            got = after[u.unit_id].body
            for name in ("when_to_use", "trigger_examples", "problem_abstractions", "not_for"):
                assert got[name]["value"] == u.body[name]["value"], name
                assert got[name]["quotes"] == u.body[name]["quotes"], name
            assert after[u.unit_id].lineage.cache_key_sha256 == u.lineage.cache_key_sha256
    assert any(u.body["when_to_use"]["value"] for u in after.values() if u.type == "procedure")
    m = load_units_manifest(store.path, units_id)
    assert m.passes == load_units_manifest(store.path, base).passes != {}


# -- added units -----------------------------------------------------------------------------------

def test_an_added_concept_is_like_one_the_document_defines(units_built):
    store = units_built
    body = "a bridge with an operational span"
    p = proposal("add_unit", {"doc_id": NEW}, {
        "type": "concept", "title": "operational span", "body": body},
        quoted(store, NEW, "waterway traffic", body))
    after, _ = curated(store, base_units(store), p)
    new, = (u for u in after.values() if u.title == "operational span")
    start = store.text(NEW).index(body)
    # § 117.4 defines for the whole part: the scope of what is quoted from it
    assert new.canonical_ref == "concept:33 CFR part 117:operational span"
    assert new.body["scope"] == {"kind": "part", "ref": "33 CFR part 117"}
    assert new.heading_path == [*named(base_units(store), DRAWBRIDGE).heading_path[:-1],
                                "operational span"]
    assert new.body["definition"] == {"text": body, "span": [start, start + len(body)]}
    assert [store.text(NEW)[r.start:r.end] for r in new.source_refs] == [body, "waterway traffic"]
    assert new.body["alt_labels"] == [] and "operational-span" in new.body["hidden_labels"]
    assert new.applicability == named(base_units(store), DRAWBRIDGE).applicability.model_copy(
        update={"supersedes": None})
    # one of another section is that section's, and one of an IRM chapter the chapter's
    after, _ = curated(store, base_units(store), adds(store))
    new, = (u for u in after.values() if u.title == NOTICE)
    assert new.body["scope"] == {"kind": "section", "ref": "33 CFR 117.40"}
    after, _ = curated(store, base_units(store), adds(store, "refund trace", uf.DOC_IRM, TRACE))
    new, = (u for u in after.values() if u.title == "refund trace")
    assert new.body["scope"] == {"kind": "document", "ref": "IRM 21.4.1"}


def test_added_versions_of_a_concept_are_linked(units_built):
    store = units_built
    after, orphans = curated(store, base_units(store), adds(store), adds(store, doc=OLD))
    assert orphans == []
    new, old = (next(u for u in after.values() if u.title == NOTICE and u.doc_id == d)
                for d in (NEW, OLD))
    assert (old.applicability.superseded_by, new.applicability.supersedes) == (
        new.unit_id, old.unit_id)
    assert (old.applicability.status, new.applicability.status) == ("superseded", "validated")


def test_an_added_faq_is_found_and_keeps_to_its_quotes(tmp_path):
    store = uf.make_units_built(tmp_path / "bench", corpus="bench")
    text = store.text(uf.DOC_RUNBOOK)
    lines = [x for x in text.split("\n") if len(x.split()) > 3 and text.count(x) == 1]
    question, answer = lines[1], lines[2]
    p = proposal("add_unit", {"doc_id": uf.DOC_RUNBOOK},
                 {"type": "faq", "title": question, "body": answer},
                 quoted(store, uf.DOC_RUNBOOK, answer, question))
    before = base_units(store)
    units_id = put_in_force(store, p)
    after = {u.unit_id: u for u in base_units(store)}
    (new_id, diff), = differences(before, after).items()
    new = after[new_id]
    assert diff == {"new"} and new.canonical_ref == (
        f"bench:{uf.DOC_RUNBOOK} Q@{text.index(question)}")
    assert new.body["question"]["text"] == question and new.body["answer"]["text"] == answer
    assert all(new.body[k] is None for k in ("issue", "environment", "cause", "resolution"))
    hit = uf.as_auditor(store).unit_search(question, ["faq"]).hits[0]
    assert hit["unit_id"] == new_id and hit["curated"] is True
    assert load_units_manifest(store.path, units_id).corpus == "bench"


# -- what is served --------------------------------------------------------------------------------

def test_only_results_of_curated_units_say_so(units_built):
    store = units_built
    units = base_units(store, base := model_built(store))
    procedure = next(u for u in units if u.type == "procedure")
    put_in_force(store, confirms(procedure), aliases(store, named(units, DRAWBRIDGE)), base=base)
    t = uf.as_auditor(store)
    res = t.define("drawtender").to_dict()
    assert res["senses"] and all("curated" not in s for s in res["senses"])
    assert [s["curated"] for s in t.define("drawbridge").to_dict()["senses"]] == [True]
    cards = {c["rule_id"]: c for c in t.rule_lookup(rule_id="33 CFR 117.31").to_dict()["cards"]}
    assert cards["33 CFR 117.31(a)"]["curated"] is True
    assert "curated" not in cards["33 CFR 117.31(b)"]
    for view in ("skill", "mermaid", "ir"):
        d = t.procedure_lookup(id=procedure.unit_id, view=view).to_dict()
        assert d["curated"] is True and "status" not in d
    other = next(u for u in units if u.type == "procedure" and u != procedure)
    d = t.procedure_lookup(id=other.unit_id, view="skill").to_dict()
    assert "curated" not in d and "status" not in d
    for e in t.procedure_lookup("refund").to_dict()["catalog"]:
        assert ("curated" in e) is (e["unit_id"] == procedure.unit_id) and "status" not in e
    for h in t.unit_search("drawbridge", limit=50).to_dict()["hits"]:
        assert ("curated" in h) is bool(t._units({}).units[h["unit_id"]].lineage.curated_by)


def test_mcp_results_keep_to_their_schemas(units_built):
    """The output schemas of the served tools are frozen and allow no other key, so the mark is
    in the text of a result and not in its data."""
    from adr_store import mcp_server as ms

    store = units_built
    units = base_units(store, base := model_built(store))
    procedure = next(u for u in units if u.type == "procedure")
    put_in_force(store, retires(procedure), aliases(store, named(units, DRAWBRIDGE)), base=base)
    t = uf.as_auditor(store)
    for name, out, res in (
            ("define", ms.DefineOut, t.define("drawbridge")),
            ("rule_lookup", ms.RuleLookupOut, t.rule_lookup(rule_id="33 CFR 117.31(a)")),
            ("unit_search", ms.UnitSearchOut, t.unit_search("drawspan", ["concept"], limit=1)),
            ("procedure_lookup", ms.ProcedureLookupOut, t.procedure_lookup(id=procedure.unit_id)),
            ("procedure_lookup", ms.ProcedureLookupOut,
             t.procedure_lookup(id=procedure.unit_id, view="ir"))):
        out.model_validate(ms.as_json(res))
        text = ms.render(name, res)
        assert "curated" in text and ("retired" in text) is (name == "procedure_lookup"), name
    res = t.define("drawtender")
    assert "curated" not in ms.render("define", res)


def test_an_alias_from_another_version_shows_to_who_sees_the_chain_only(units_built):
    store = units_built
    bridge = named(base_units(store), DRAWBRIDGE)

    def asked(who: str) -> dict:
        t = tools_as(store, who)
        out = {}
        for name, call in {
                "define": lambda: t.define("drawspan"), "near": lambda: t.define("drawspam"),
                "search": lambda: t.unit_search("drawspan"),
                "card": lambda: t.rule_lookup("drawspan")}.items():
            d = call().to_dict()
            out[name] = {k: v for k, v in d.items() if k not in ("handle", "units")}
        return out

    before = {who: asked(who) for who in uf.UNITS_USERS}
    put_in_force(store, aliases(store, bridge, doc=OLD))
    for who in ("user:globex-0", "user:outsider"):      # they see neither version
        assert asked(who) == before[who] and "drawspan" not in json.dumps(
            asked(who)["near"]["nearest"])
    for who in ("user:acme-0", "user:acme-1", "user:auditor"):
        got = asked(who)
        assert [s["unit_id"] for s in got["define"]["senses"]] == [bridge.unit_id]
        assert "drawspan" in got["near"]["nearest"]


def test_an_added_or_changed_unit_keeps_the_access_of_its_document(units_built):
    store = units_built
    put_in_force(store, adds(store), adds(store, "refund trace", uf.DOC_IRM, TRACE))

    def senses(who: str, term: str) -> int:
        return len(tools_as(store, who).define(term).senses)

    want = {"user:acme-0": (1, 0), "user:acme-1": (1, 0), "user:globex-0": (0, 1),
            "user:outsider": (0, 0), "user:auditor": (1, 1)}
    assert {who: (senses(who, NOTICE), senses(who, "refund trace"))
            for who in want} == want


# -- builds and gaps -------------------------------------------------------------------------------

def test_build_units_applies_the_set_in_force_and_none_derives_only(units_built, capsys):
    store = units_built
    base = read_units_head(store.path)
    good, bad = resolves(store), moved(aliases(store, named(base_units(store), DRAWBRIDGE)))
    units_id = put_in_force(store, good, bad)
    built = ub.build_units(store.path, "gov")
    assert built.units_id == units_id and [o.pid for o in built.orphans] == [proposal_id(bad)]
    assert ub.build_units(store.path, "gov", curation=None).units_id == base
    c = st.serving(store.path).curation
    assert ub.build_units(store.path, "gov", curation=c).units_id == units_id
    assert cli.main(["units", "build", "--store", str(store.path), "--units-for", "gov"]) == 0
    out = capsys.readouterr().out
    assert units_id in out and c[:12] in out and base[:12] in out and proposal_id(bad)[:12] in out
    # a set that was applied to another snapshot is not in force
    move(store.path, Ids(c, base, None), Base("0" * 64, base, None))
    assert ub.build_units(store.path, "gov").units_id == base


def test_a_reported_gap_stays_open_when_its_answer_could_not_be_applied(units_built):
    store = units_built
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    gap = cg.add_reported(store.path, "user:auditor", "What is a drawspan?", ["define"], now)
    good = aliases(store, named(base_units(store), DRAWBRIDGE)).model_copy(update={"answers": gap})

    def state() -> str:
        r = cg.gap_report(store.path, ca.caller_of(store.path, None), since=None, until=None)
        return {g.gap_id: g.state for g in r.reported}[gap]

    assert state() == "open"
    base = Base(store.snapshot_id, read_units_head(store.path), None)
    put_in_force(store, moved(good), base=base.units)
    assert state() == "open"
    put_in_force(store, good, base=base.units)
    assert state() == "closed"
    # the units of the base in use, beside the set: nothing of it is served
    move(store.path, Ids(st.serving(store.path).curation, base.units, None), base)
    assert state() == "open"


def test_a_curated_record_is_canonical(units_built):
    store = units_built
    base = model_built(store)
    units_id, _ = tr.write_curated_units(store.path, base, set_(
        *one_of_each(store, base_units(store, base)).values()))
    m = load_units_manifest(store.path, units_id)
    for f in m.units:
        data = (store.path / "units" / m.snapshot / f.file).read_bytes()
        units = [Unit.model_validate_json(x) for x in data.splitlines()]
        assert b"".join(map(canonical_json, units)) == data
        assert [u.unit_id for u in units] == sorted(u.unit_id for u in units)


# -- retirement: what else reads the units ---------------------------------------------------------

def run_audit(store: Store) -> ca.AuditReport:
    """The operator's."""
    return ca.audit(store.path, docs=None, steward=True, snapshot=None, as_of=cf.AS_OF)


@pytest.mark.parametrize("check", ["duplicate_unit", "definition_conflict", "version_overlap",
                                   "unverified_field"])
def test_an_approved_retirement_clears_the_finding_it_answers(check, gov_store_copy):
    path = gov_store_copy
    before = set(found_in(path))
    planted, = cf.plant(path, check, 1, 20261228)
    f, = (f for i, f in found_in(path).items() if i not in before)
    assert f.check == check == planted.check
    store = Store.open(path)
    units = {u.unit_id: u for u in base_units(store)}
    hit = f.subject["unit_ids"]
    gone = hit if check == "unverified_field" else hit[1:]
    assert gone
    counted = run_audit(store).coverage.units
    put_in_force(store, *(retires(units[i], answers=f.finding_id) for i in gone))
    after = run_audit(store)
    assert f.finding_id not in {x.finding_id for x in after.findings}
    assert not {i for x in after.findings for i in x.subject.get("unit_ids", ())} & set(gone)
    assert after.coverage.units == counted - len(gone)


CLEARANCE = "33 CFR 117.1081(c)"        # three versions, each of another text


def _versions(store: Store) -> list[Unit]:
    """The card CLEARANCE of the oldest, the middle and the newest version, linked."""
    units = base_units(store)
    old, middle, new = (named(units, CLEARANCE, d) for d in (cx.DOC_OLDEST, cx.DOC_OLD, cx.DOC_NEW))
    assert [(u.applicability.supersedes, u.applicability.superseded_by)
            for u in (old, middle, new)] == [
        (None, middle.unit_id), (old.unit_id, new.unit_id), (middle.unit_id, None)]
    return [old, middle, new]


@pytest.mark.parametrize("gone", [(0,), (1,), (2,), (0, 1), (0, 2), (0, 1, 2)])
def test_versions_are_linked_again_without_a_retired_one(gone, gov_store_copy):
    store = Store.open(gov_store_copy)
    versions = _versions(store)
    before = base_units(store)
    retired = {k: retires(versions[k]) for k in gone}
    units_id = put_in_force(store, *retired.values())
    after = {u.unit_id: u for u in base_units(store)}
    left = [k for k in range(3) if k not in gone]
    for n, k in enumerate(left):
        u, was = after[versions[k].unit_id], versions[k]
        links = (None if n == 0 else versions[left[n - 1]].unit_id,
                 None if n == len(left) - 1 else versions[left[n + 1]].unit_id)
        assert (u.applicability.supersedes, u.applicability.superseded_by) == links
        assert u.applicability.status == was.applicability.status       # that of its document
        # who changed it: the versions retired between it and its neighbours
        near = {j for j in gone if (n == 0 or left[n - 1] < j) and (
            n == len(left) - 1 or j < left[n + 1])}
        assert u.lineage.curated_by == sorted(proposal_id(retired[j]) for j in near)
        assert u.hashes["meta"] == meta_sha256(u)
    dead = {versions[k].unit_id for k in gone}
    for u in after.values():
        assert not dead & {u.applicability.supersedes, u.applicability.superseded_by}
    changed_ = {i for i, d in differences(before, after).items() if any(
        "supersede" in x for x in d)}
    assert changed_ <= {v.unit_id for v in versions}
    g = build_graph(graph_inputs(store.path))
    assert g.units_id == units_id
    nodes = {n.node_id for ns, _ in g.shards.values() for n in ns}
    edges = [e for es in (*(es for _, es in g.shards.values()), *g.cross.values()) for e in es]
    of = [f"provision:{CLEARANCE}@{v.version}" for v in versions]
    assert [of[k] in nodes for k in range(3)] == [k in left for k in range(3)]
    assert {(e.src, e.dst) for e in edges if e.predicate == "supersedes" and e.src in of} == {
        (of[b], of[a]) for a, b in zip(left, left[1:], strict=False)}


def test_a_retired_duplicate_leaves_its_place_to_the_other(units_built):
    """Two cards of one ref in a document: the version before is linked to the first; when that
    one is retired, to the one that is left."""
    store = units_built
    units = base_units(store)
    old, new = named(units, CARD, OLD), named(units, CARD, NEW)
    r = new.source_refs[0]
    twin = new.model_copy(update={
        "unit_id": new.unit_id.replace(f"/{new.version}/", "/0123456789ab/"),
        "source_refs": [r.model_copy(update={"start": r.start + 1})],
        "applicability": new.applicability.model_copy(update={"supersedes": None})})
    after, _ = curated(store, [*units, twin], retires(new))
    assert after[old.unit_id].applicability.superseded_by == twin.unit_id
    assert after[twin.unit_id].applicability.supersedes == old.unit_id
    assert after[old.unit_id].lineage.curated_by == after[twin.unit_id].lineage.curated_by == [
        proposal_id(retires(new))]


# -- retirement: enforcement -----------------------------------------------------------------------

def _bound_to(store: Store, units_id: str) -> str:
    """The store's reviewed bindings again, against `units_id`, promoted; their id."""
    from adr_store.bindings.manifest import (
        load_bindings,
        promote_bindings,
        read_bindings_head,
        write_bindings,
    )

    m, bindings = load_bindings(store.path, read_bindings_head(store.path))
    id_, _ = write_bindings(store.path, m.snapshot, units_id, m.tables_id, bindings,
                            known_draws=m.known_draws)
    promote_bindings(store.path, id_)
    return id_


OPENING = {"tool": "schedule_opening", "args": {
    "section": "117.821", "draw": 1, "open_at": "2026-08-14T10:17:00"}}


def test_the_gate_and_check_rules_refuse_a_rule_of_a_retired_card(units_built_with_bindings,
                                                                   tmp_path):
    from adr_store.bindings.manifest import BindingsError, load_bindings, read_bindings_head
    from adr_store.gate.server import Gate, GateStartError, load_enforcement

    store = units_built_with_bindings
    base = read_units_head(store.path)
    _, bindings = load_bindings(store.path, read_bindings_head(store.path))
    bound = named(base_units(store), bindings[0].rule_id)
    free = named(base_units(store), "33 CFR 117.901(c)")
    assert free.canonical_ref not in {b.rule_id for b in bindings}
    # a retired card that no rule is bound to stops nothing
    units_id = put_in_force(store, retires(free))
    enf = load_enforcement(store.path, _bound_to(store, units_id))
    assert (free.canonical_ref, NEW) not in enf.texts
    t = tools_as(store, "user:auditor")
    assert t.check_rules(OPENING, {}).rule_ids

    units_id = put_in_force(store, retires(bound), base=base)
    id_ = _bound_to(store, units_id)
    with pytest.raises(BindingsError, match="retired") as e:
        load_enforcement(store.path, id_)
    assert bound.canonical_ref in str(e.value) and bound.body["text"] not in str(e.value)
    with pytest.raises(GateStartError, match="retired"):
        Gate(store.path, id_, None, tmp_path / "log", b"k" * 32)
    with pytest.raises(tools.ToolError, match="retired") as e:
        tools_as(store, "user:auditor").check_rules(OPENING, {})
    assert bound.body["text"] not in str(e.value)


def test_a_bindings_build_refuses_a_rule_of_a_retired_card(tmp_path):
    from unittest import mock

    from adr_store.bindings import build as bb
    from adr_store.bindings.manifest import BindingsError, load_bindings, read_bindings_head
    from adr_store.tables import extract as ex
    from tests.sim_fixtures import StampedAnalysis, make_sim_store, sim_enrich_reply

    store = make_sim_store(tmp_path / "sim")
    m, bindings = load_bindings(store.path, read_bindings_head(store.path))
    units = base_units(store)
    client = CachedStubClient("stub-claude_code_sonnet",
                              Cache(tmp_path / "sim-sim-llm" / "enrich"), sim_enrich_reply)

    def build(units_id: str):
        with mock.patch.object(bb, "analysis_module", lambda: StampedAnalysis):
            return bb.build_candidates(store, ex.metered_client(0, client=client),
                                       units_id=units_id, facts_id=m.facts_id)

    free = named(units, "33 CFR 117.901(c)")
    allowed, _ = tr.write_curated_units(store.path, m.units_id, set_(retires(free)))
    assert build(allowed).bindings == build(m.units_id).bindings
    b = bindings[0]
    bound = named(units, b.rule_id)
    refused, _ = tr.write_curated_units(store.path, m.units_id, set_(retires(bound)))
    with pytest.raises(BindingsError, match="retired") as e:
        build(refused)
    said = str(e.value)
    assert bound.unit_id in said and f"rule {b.rule_id} (" in said
    assert any(x.binding_id in said for x in bindings if x.rule_id == b.rule_id)
    assert "rulebook" in said and "withdraw" in said


# -- what is damaged, and what is not --------------------------------------------------------------

def test_a_curated_build_without_its_orphans_is_damaged(units_built):
    store = units_built
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    gap = cg.add_reported(store.path, "user:auditor", "What is a drawspan?", ["define"], now)
    base = read_units_head(store.path)
    units_id = put_in_force(store, aliases(store, named(base_units(store), DRAWBRIDGE)).model_copy(
        update={"answers": gap}))
    assert ca.orphans_of(store.path, units_id) == ca.orphans_of(store.path, base) == []
    st.report_path(store.path, units_id).unlink()
    with pytest.raises(StoreError, match="curation/reports/.*is missing"):
        ca.orphans_of(store.path, units_id)
    assert ca.orphans_of(store.path, base) == []        # an uncurated build has no such list
    caller = ca.caller_of(store.path, None)
    assert "is missing" in run_audit(store).not_run["orphaned"]
    r = cg.gap_report(store.path, caller, since=None, until=None)
    assert [g.state for g in r.reported] == ["open"] and r.failed == 1


def test_graph_and_gate_refuse_another_overlay_than_the_units_name(units_built_with_bindings):
    from adr_store.gate.server import load_enforcement

    store = units_built_with_bindings
    base = read_units_head(store.path)
    p = ends(store)
    units_id = put_in_force(store, p)
    id_ = _bound_to(store, units_id)
    load_enforcement(store.path, id_)
    load_ctx(graph_inputs(store.path))
    c = st.serving(store.path).curation
    other = cx.curate_overlay(store.path, store.snapshot_id, c, NEW, valid_to="2029-01-01")
    load_enforcement(store.path, id_)           # other dates of the set have a file of their own
    load_ctx(graph_inputs(store.path))
    cx.overlay_of(store.path, units_id).write_bytes(
        st.curated_overlay_path(store.path, store.snapshot_id, c, other).read_bytes())
    for read in (lambda: load_enforcement(store.path, id_),
                 lambda: load_ctx(graph_inputs(store.path))):
        with pytest.raises(CurationStateError, match="were built with"):
            read()
    assert load_units_manifest(store.path, base).curation is None


def _asked_again(store: Store, faq: Unit, **kw) -> Proposal:
    """An FAQ at the question of `faq`, with the first words of its answer."""
    text = store.text(faq.doc_id)
    start, end = faq.body["question"]["span"]
    a = faq.body["answer"]["span"]
    return proposal("add_unit", {"doc_id": faq.doc_id},
                    {"type": "faq", "title": text[start:end], "body": text[a[0]:a[0] + 20]},
                    [Span(doc_id=faq.doc_id, start=s, end=e, quote=text[s:e])
                     for s, e in ((start, end), (a[0], a[0] + 20))], **kw)


def test_an_added_faq_at_a_question_the_document_has_is_an_orphan(tmp_path):
    store = uf.make_units_built(tmp_path / "bench", corpus="bench")
    before = base_units(store)
    faq = next(u for u in before if u.type == "faq" and u.body["question"])
    p = _asked_again(store, faq)
    after, orphans = tr.curate_units(before, set_(p), store, overlay_of(store), "bench")
    assert after == before
    assert [o.pid for o in orphans] == [proposal_id(p)] and faq.unit_id in orphans[0].reason


@pytest.mark.parametrize("first", ["retire", "add_unit"])
def test_an_faq_is_retired_and_added_again_with_another_answer(first, tmp_path):
    store = uf.make_units_built(tmp_path / "bench", corpus="bench")
    before = base_units(store)
    faq = next(u for u in before if u.type == "faq" and u.body["question"])
    gone = retires(faq)
    # the same addition, proposed at the first time that puts its id on the wanted side
    again = next(p for p in (_asked_again(store, faq, proposed_at=f"2026-12-28T10:00:{k:02}Z")
                             for k in range(60))
                 if (proposal_id(gone) < proposal_id(p)) == (first == "retire"))
    assert not conflict(gone, again) and not conflict(again, gone)      # one set can hold both
    after, orphans = tr.curate_units(before, set_(gone, again), store, overlay_of(store), "bench")
    assert orphans == []
    was = {u.unit_id for u in before}
    new = [u for u in after if u.unit_id not in was]
    assert [u.body["answer"]["text"] for u in new] == [again.change["body"]]
    assert new[0].body["question"] == faq.body["question"]
    assert new[0].lineage.curated_by == [proposal_id(again)] and not tr.is_retired(new[0])
    old = next(u for u in after if u.unit_id == faq.unit_id)
    assert tr.is_retired(old) and old.lineage.curated_by == [proposal_id(gone)]


def test_a_curated_file_keeps_the_rejected_units_of_the_base(units_built, monkeypatch):
    store = units_built
    bad = named(base_units(store), "33 CFR 117.901(c)").unit_id
    real = ub._span_check
    with monkeypatch.context() as mp:
        mp.setattr(ub, "_span_check", lambda s: lambda u: ["planted"] if u.unit_id == bad else
                   real(s)(u))
        # a new file: the one of the fixture has a report of its own
        for f in (store.path / "units" / store.snapshot_id).glob("rule_card-*"):
            f.unlink()
        base = ub.build_units(store.path, "gov", curation=None).units_id
    card = named(base_units(store, base), "33 CFR 117.901(b)")
    units_id, _ = tr.write_curated_units(store.path, base, set_(retires(card)))
    for id_ in (base, units_id):
        f = next(f for f in load_units_manifest(store.path, id_).units if f.type == "rule_card")
        report = ub.unit_reports(store.path, id_)["rule_card"]
        assert f.rejected == 1
        assert [(r["unit_id"], r["problems"]) for r in report["rejected"]] == [(bad, ["planted"])]


def test_the_unit_commands_say_what_is_curated_and_retired(units_built, capsys):
    store = units_built
    units = base_units(store)
    one, two = [u for u in units if u.type == "procedure"][:2]
    card = named(units, "33 CFR 117.5(p1)")

    def adr(*args: str) -> str:
        assert cli.main(["units", *args, "--store", str(store.path)]) == 0
        return capsys.readouterr().out

    calls = {"define": ("define", "drawbridge"), "search": ("search", "drawbridge"),
             "rules": ("rules", "--rule-id", card.canonical_ref),
             "procedures": ("procedures", one.title), "by id": ("procedures", "--id", two.unit_id),
             "view": ("procedures", "--id", two.unit_id, "--view", "skill")}
    for args in calls.values():
        assert "curated" not in adr(*args)
    put_in_force(store, aliases(store, named(units, DRAWBRIDGE)), reviews(card), reviews(one),
                 retires(two))
    said = {k: adr(*args) for k, args in calls.items()}
    assert all("(curated)" in said[k] for k in ("define", "search", "rules", "procedures")), said
    assert all("(retired, curated)" in said[k] for k in ("by id", "view")), said
