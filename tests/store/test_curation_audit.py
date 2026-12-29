"""`adr audit`: the report, its coverage, who may see what (Phase 6 spec §5, §9; criteria S1, S2
and T1). A caller's report is compared, whole, with that of a store holding only their documents."""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from adr_eval.probes import curation_faults as cf
from adr_store import acl, cli, cli_curation, tools
from adr_store.cli_curation import escaped
from adr_store.curation import audit as ca
from adr_store.curation import config as cc
from adr_store.curation import model as cm
from adr_store.curation.checks import CHECKS, STEWARD_ONLY, in_force, load_audit_ctx
from adr_store.curation.state import Base, Ids, move, serving, write_set
from adr_store.store import Store, StoreError
from adr_store.tables.contracts import load_contracts
from adr_store.tables.provenance import RowRecord
from adr_store.units.overlay import load_units_manifest, write_units_manifest
from tests.store import curation_fixtures as cx
from tests.store import graph_fixtures as gf
from tests.store import units_fixtures as uf
from tests.store.test_curation_checks_a import tree
from tests.store.test_curation_checks_b import (
    BRIDGES,
    _bridges,
    _put_rows,
    _reject,
    fr_doc,
    row,
)

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy

SEED = 20261228
DAY = cf.AS_OF
ANN, STEWARD = "user:acme-0", "user:auditor"
OPEN_CHECKS = [c for c in CHECKS if c not in STEWARD_ONLY]
# with these, research has definitions in three documents, of which one can be hidden, and in two
_AGAIN = [(f"again_{k}", cx._glossary(f"# Again {k}\n\n", "lower")) for k in (1, 2)] + [
    ("terms_again", "\n\n".join(["# Terms again", *(f"We study {t} in this note."
                                                    for t in cx._TERMS)]).encode() + b"\n")]
DOCS = {"gov": cx.AUDIT_DOCS, "bench": cx.BENCH_AUDIT_DOCS,
        "research": cx.RESEARCH_AUDIT_DOCS + [
            gf.md_doc(raw, f"file://research_notes/{name}.md") for name, raw in _AGAIN]}


def sync(path: Path, hidden=(), clock=acl.utc_now, users=None) -> None:
    """The ACL of the store: `hidden` for the tenant globex, everything else public. `user:acme-0`
    does not see the hidden documents, `user:auditor` sees all. `users` gives some users other
    groups than the directory of the config, or takes them out of it (None)."""
    store = Store.open(path)
    policy = acl.default_policy().model_copy(update={
        "buckets": [acl.Bucket(below=100, access="public")],
        "rules": [acl.AttributeRule(match=acl.RuleMatch(uri_prefix=store.source(d).uri),
                                    access=["tenant:globex"])
                  for d in sorted(hidden) if d in store.doc_ids()]})
    file = path.with_name(f"{path.name}-policy.json")
    file.write_text(acl.render_config(policy), encoding="utf-8")
    directory = file.with_name("directory.json")
    data = json.loads(acl.DIRECTORY_PATH.read_bytes())
    data["users"] = {u: g for u, g in (data["users"] | (users or {})).items() if g is not None}
    directory.write_text(json.dumps(data))
    acl.sync(path, directory, file, clock=clock)


def set_stewards(path: Path, *names: str) -> None:
    file = path / "curation" / "stewards.json"
    file.parent.mkdir(exist_ok=True)
    file.write_text(json.dumps({"stewards": names}))


def adr(capsys, path: Path, *args: str) -> tuple[int, str, str]:
    code = cli.main(["audit", "--store", str(path), "--as-of", DAY.isoformat(), *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def report(capsys, path: Path, *args: str) -> ca.AuditReport:
    code, out, err = adr(capsys, path, "--json", *args)
    assert (code, err) == (0, "")
    return ca.AuditReport.model_validate_json(out)


def comparable(r: ca.AuditReport) -> dict:
    """The report without the snapshot, which names every document of a store and which each tool
    result shows (`adr_eval.probes.units.STORE_SPECIFIC`)."""
    return r.model_dump(mode="json", exclude={"snapshot"})


def waive(f: cm.Finding, evidence: list[cm.Span] | None = None) -> cm.Proposal:
    return cm.Proposal(format_version="0.1", kind="waive",
                       target={"finding_id": f.finding_id, "check": f.check},
                       change={"reason": "accepted"},
                       evidence=f.evidence if evidence is None else evidence, answers=f.finding_id,
                       proposer="user:ann", via="cli", proposed_at="2026-12-28T10:00:00Z",
                       reason=None)


def put_in_force(path: Path, proposals: list[cm.Proposal]) -> None:
    """A decision set in force, with the builds of the store as builds of it."""
    old = serving(path)
    set_ = cm.DecisionSet(format_version="0.1", proposals=proposals)
    c = write_set(path, set_)
    cx.decided(path, set_, "approve")
    snapshot, overlay = Store.open(path).snapshot_id, load_units_manifest(
        path, old.units).applicability
    for p in proposals:
        if p.kind == "set_end":         # such a set has an overlay of its own
            overlay = cx.curate_overlay(path, snapshot, c, p.target["doc_id"], **p.change)
    units = cx.curate_units(path, old.units, c, overlay)
    move(path, Ids(c, units, cx.curate_graph(path, old.graph, units, c)),
         Base(snapshot, old.units, old.graph))


# -- the report ------------------------------------------------------------------------------------

@pytest.mark.parametrize("args", [(), ("--json",), ("--include-superseded",)])
def test_audit_writes_nothing_without_save(args, gov_store, capsys):
    before = tree(gov_store.path)
    assert adr(capsys, gov_store.path, *args)[0] == 0
    assert tree(gov_store.path) == before


def test_the_operators_report_holds_every_check_and_the_builds_it_read(gov_store, capsys):
    r = report(capsys, gov_store.path)
    ctx = load_audit_ctx(gov_store.path, docs=None, as_of=DAY)
    assert r.checks == [c for c in cm.SEVERITY if c != "stale_golden"]
    assert r.findings == sorted((f for c in CHECKS.values() for f in c(ctx)),
                                key=lambda f: (f.check, f.finding_id))
    assert {"dead_reference", "open_ended", "unverified_field"} <= {f.check for f in r.findings}
    ids = serving(gov_store.path)
    assert r.ids["units"] == ids.units and r.ids["graph"] == ids.graph
    assert r.ids["curation"] is None and re.fullmatch("[0-9a-f]{64}", r.ids["tables"])
    assert (r.corpus, r.as_of, r.snapshot) == ("gov", DAY, gov_store.snapshot_id)
    assert r.view == acl.view_id(gov_store.doc_ids())
    assert (r.waived, r.orphaned) == ([], [])
    assert list(r.not_run) == ["stale_golden"] and "golden" in r.not_run["stale_golden"]


def test_check_runs_the_named_checks_only(gov_store, capsys):
    whole = report(capsys, gov_store.path)
    some = report(capsys, gov_store.path, "--check", "open_ended", "dead_reference", "--check",
                  "open_ended")
    assert some.checks == ["dead_reference", "open_ended"] and some.not_run == {}
    assert some.findings == [f for f in whole.findings if f.check in some.checks]
    assert some.coverage == whole.coverage


def test_include_superseded_adds_findings_and_no_coverage(gov_store, capsys):
    default = report(capsys, gov_store.path)
    wide = report(capsys, gov_store.path, "--include-superseded")
    assert {f.finding_id for f in default.findings} < {f.finding_id for f in wide.findings}
    assert wide.coverage == default.coverage


def test_the_report_says_whether_superseded_documents_are_in_it(gov_store, capsys):
    for args, wide, said in (((), False, "without superseded"),
                             (("--include-superseded",), True, "with superseded")):
        assert report(capsys, gov_store.path, *args).include_superseded is wide
        assert said in adr(capsys, gov_store.path, *args)[1].splitlines()[0]


def test_the_default_date_is_today(gov_store, capsys):
    assert cli.main(["audit", "--store", str(gov_store.path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["as_of"] in {
        d.isoformat() for d in (date.today(), date.today() - timedelta(days=1))}


@pytest.mark.parametrize("args", [("--check", "no_such_check"), ("--as-of", "2026-13-01"),
                                  ("--as-of", "20261228"), ("--check",)])
def test_usage_errors_exit_2(args, gov_store, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["audit", "--store", str(gov_store.path), *args])
    assert e.value.code == 2 and capsys.readouterr().out == ""


def test_a_path_without_a_store_is_refused(tmp_path, capsys):
    for args in ((), ("--as", ANN)):
        code, out, err = adr(capsys, tmp_path / "none", *args)
        assert (code, out) == (2, "") and err.startswith("error: ")
    assert not (tmp_path / "none").exists()


@pytest.mark.parametrize("damage", [None, "units", "overlay"])
def test_two_processes_give_identical_bytes(damage, gov_store_copy, capsys):
    """However the store's path is written, also when the report tells of its files."""
    path = gov_store_copy
    if damage is not None:
        {"units": _no_units, "overlay": _no_overlay}[damage](path)

    def run(store: str, cwd: Path) -> bytes:
        return subprocess.run(
            [sys.executable, "-m", "adr_store.cli", "audit", "--store", store, "--as-of",
             DAY.isoformat(), "--json"], capture_output=True, check=True, cwd=cwd,
            env={**os.environ, "PYTHONHASHSEED": "random"}).stdout

    first = run(str(path), path.parent)
    assert json.loads(first)["findings"] and str(path).encode() not in first
    for store, cwd in ((".", path), (path.name, path.parent), (f"{path}/", path.parent)):
        assert run(store, cwd) == first, store


# -- coverage --------------------------------------------------------------------------------------

def test_coverage_counts_the_units_in_force(gov_store_copy, monkeypatch, capsys):
    ctx = load_audit_ctx(gov_store_copy, docs=None, as_of=DAY)
    live = [k for k, u in enumerate(ctx.units)
            if ctx.envelopes[u.doc_id].superseded_by is None
            and ctx.envelopes[u.doc_id].status != "proposed_rule"
            and (u.applicability.effective_from is None or u.applicability.effective_from <= DAY)
            and (u.applicability.effective_to is None or DAY < u.applicability.effective_to)]
    dead = next(k for k in range(len(ctx.units)) if k not in live)
    fields = [{"owner": "Ann"}, {"authority_tier": 2}, {"review_due": DAY},
              {"last_verified_at": DAY}, {"owner": "Ann", "review_due": DAY}]
    empty = dict.fromkeys(("owner", "authority_tier", "review_due", "last_verified_at"))
    for k, u in enumerate(ctx.units):
        set_ = fields[live.index(k)] if k in live[:5] else fields[0] if k == dead else {}
        ctx.units[k] = u.model_copy(update={"governance": u.governance.model_copy(
            update=empty | set_)})
    monkeypatch.setattr(ca, "load_audit_ctx", lambda *a, **kw: ctx)
    c = report(capsys, gov_store_copy, "--check", "dead_reference").coverage
    assert 5 < c.units == len(live) < len(ctx.units)
    assert (c.with_owner, c.with_tier, c.with_review_due, c.reviewed) == (2, 1, 2, 1)


def test_expired_served_counts_ended_documents_default_search_returns(gov_store_copy, capsys):
    t = tools.Tools(gov_store_copy)
    store = Store.open(gov_store_copy)
    envelopes = load_audit_ctx(gov_store_copy, docs=None, as_of=DAY).envelopes

    def returned(doc_id: str) -> bool:
        query = " ".join(re.findall(r"[A-Za-z0-9-]+", store.text(doc_id))[:40])
        return doc_id in {h.doc_id for h in t.search(query, top=100).hits}

    ended = {d: e.valid_to for d, e in envelopes.items() if e.valid_to is not None}
    served = {d for d in ended if returned(d)}
    for day in (DAY, DAY - timedelta(days=1), DAY + timedelta(days=1)):
        r = report(capsys, gov_store_copy, "--as-of", day.isoformat())
        assert r.coverage.expired_served == sum(ended[d] <= day for d in served)
    assert 0 < sum(ended[d] <= DAY for d in served) < sum(e <= DAY for e in ended.values())
    assert DAY in {ended[d] for d in served}        # an end is exclusive: ended on that very day


# -- a caller's view (S1) --------------------------------------------------------------------------

HIDDEN = [("gov", "117"), ("gov", "open"), ("gov", "irm"), ("research", "again"),
          ("bench", "copies")]


def hidden_docs(corpus: str, name: str) -> frozenset[str]:
    ids = [d.doc_id for d, _ in DOCS[corpus]]
    return frozenset({
        "117": ids[:3], "open": [cx.DOC_OPEN, cx.TEMPORARY[0][0].doc_id],
        "irm": [cx.DOC_IRM, *(d.doc_id for d, _ in cx.DEFINITIONS)],
        "again": ids[-2:-1], "copies": [ids[-1], ids[-4]]}[name])


@pytest.fixture(scope="module")
def more_research(tmp_path_factory) -> Path:
    return cx.make_audited(tmp_path_factory.mktemp("more") / "research", "research",
                           DOCS["research"]).path


@pytest.fixture
def full_copy(store_copy, more_research, tmp_path):
    """`full_copy(corpus)`: a fresh copy of a store of all of `DOCS[corpus]`."""
    return lambda corpus: cf.scratch_copy(more_research, tmp_path / corpus) \
        if corpus == "research" else store_copy(corpus)


@pytest.fixture(scope="module")
def references(tmp_path_factory):
    """`references(corpus, name)`: a store built from the visible documents only."""
    made = {}

    def reference(corpus: str, name: str) -> Path:
        if (corpus, name) not in made:
            hidden = hidden_docs(corpus, name)
            made[corpus, name] = cx.make_audited(
                tmp_path_factory.mktemp("reference") / corpus, corpus,
                [d for d in DOCS[corpus] if d[0].doc_id not in hidden]).path
        return made[corpus, name]

    return reference


@pytest.mark.parametrize("corpus,name", HIDDEN)
def test_view_report_equals_a_store_of_only_those_documents(corpus, name, full_copy, references,
                                                            tmp_path, capsys):
    path, hidden = full_copy(corpus), hidden_docs(corpus, name)
    ref = cf.scratch_copy(references(corpus, name), tmp_path / "ref")
    assert set(Store.open(ref).doc_ids()) == set(Store.open(path).doc_ids()) - hidden
    for p in (path, ref):
        sync(p, hidden)
    for args in ((), ("--include-superseded",), ("--check", "duplicate_unit", "open_ended")):
        mine = report(capsys, path, "--as", ANN, *args)
        assert comparable(mine) == comparable(report(capsys, ref, "--as", ANN, *args))
        texts = [adr(capsys, p, "--as", ANN, *args)[1].replace(
            Store.open(p).snapshot_id[:12], "<snapshot>") for p in (path, ref)]
        assert texts[0] == texts[1]
    # and the hidden documents do change what someone who sees them gets
    mine, all_ = report(capsys, path, "--as", ANN), report(capsys, path, "--as", STEWARD)
    assert mine.findings and mine.findings != all_.findings and mine.view != all_.view
    assert mine.coverage.units < all_.coverage.units


@pytest.mark.parametrize("corpus,name", [("gov", "open"), ("research", "again")])
def test_waivers_a_caller_cannot_see_do_not_count_for_them(corpus, name, full_copy, references,
                                                           tmp_path, capsys):
    """As a store of only their documents: it holds the decisions whose evidence they see."""
    path, hidden = full_copy(corpus), hidden_docs(corpus, name)
    ref = cf.scratch_copy(references(corpus, name), tmp_path / "ref")
    for p in (path, ref):
        sync(p, hidden)
    before = {f.finding_id: f for f in report(capsys, path).findings}
    mine = report(capsys, path, "--as", ANN)
    seen = [f for f in before.values() if not {s.doc_id for s in f.evidence} & hidden]
    other = [f for f in before.values() if {s.doc_id for s in f.evidence} & hidden]
    assert seen and other
    put_in_force(path, [waive(f) for f in (seen[0], *other)])
    put_in_force(ref, [waive(seen[0])])
    after = report(capsys, path, "--as", ANN)
    assert comparable(after) == comparable(report(capsys, ref, "--as", ANN))
    assert after.waived == [seen[0].finding_id]
    assert after.findings == [f for f in mine.findings if f.finding_id != seen[0].finding_id]
    # the operator sees them all
    assert report(capsys, path).waived == sorted(f.finding_id for f in (seen[0], *other))


def unlocated_row(path: Path) -> tuple[str, str, str, cm.Finding]:
    """Put three rows of one draw with different values in force, in documents of their own; the
    last has no place in its text. (The three documents, the finding.)"""
    ctx = load_audit_ctx(path, docs=None, as_of=DAY)
    versions = {d for docs in acl.chains(ctx.store).values() for d in docs}     # share access
    a, b, c = [d for d in ctx.store.doc_ids() if d not in versions
               and in_force(ctx.envelopes[d], DAY)][:3]
    _put_rows(path, BRIDGES, [
        row(a, "2026-01-01", notice_hours=2), row(b, "2026-02-01", notice_hours=4),
        RowRecord(doc_id=c, row={"section": "117.821", "version": "2026-03-01", "draw": 1,
                                 "notice_hours": 8}, prov={})])
    f, = CHECKS["value_conflict"](load_audit_ctx(path, docs=None, as_of=DAY))
    assert [v["doc_id"] for v in f.subject["values"]] == [a, b, c]
    assert [s.doc_id for s in f.evidence] == [a, b]
    return a, b, c, f


def test_a_waiver_of_a_part_of_a_finding_does_not_hide_the_whole(full_copy, capsys):
    """A steward with limited access may approve a waiver that is complete in their view. It hides
    the finding from those who see no more of it, and from nobody else (ruling 16)."""
    path, hidden = full_copy("research"), hidden_docs("research", "again")
    sync(path, hidden)
    set_stewards(path, STEWARD)
    whole = {f.finding_id: f for f in report(capsys, path).findings}
    part = next(f for f in report(capsys, path, "--as", ANN).findings if
                len(f.evidence) < len(whole[f.finding_id].evidence))
    put_in_force(path, [waive(part)])
    assert report(capsys, path, "--as", ANN).waived == [part.finding_id]
    for who in ([], ["--as", STEWARD]):
        r = report(capsys, path, *who)
        assert r.waived == [] and whole[part.finding_id] in r.findings
    # one that holds it all counts, but not for who sees a part, unless they are a steward
    put_in_force(path, [waive(whole[part.finding_id])])
    assert report(capsys, path, "--as", STEWARD).waived == [part.finding_id]
    assert report(capsys, path, "--as", ANN).waived == []
    set_stewards(path, STEWARD, ANN)
    assert report(capsys, path, "--as", ANN).waived == [part.finding_id]


def test_a_waiver_without_one_of_the_quotes_does_not_count(store_copy, capsys):
    """Though it quotes every document: one of them holds two of the values in conflict."""
    path = store_copy("drawbridge")
    a, b, *_ = unlocated_row(path)
    second = row(a, "2026-04-01", notice_hours=6)
    second = second.model_copy(update={"prov": {c: p.model_copy(update={"start": 10, "end": 15})
                                                for c, p in second.prov.items()}})
    _put_rows(path, BRIDGES, [*(r for r in _bridges(path) if r.doc_id in (a, b)), second])
    sync(path)
    f, = report(capsys, path, "--check", "value_conflict").findings
    assert len(f.evidence) == 3 and len({s.doc_id for s in f.evidence}) == 2
    for evidence, waived in ((f.evidence, [f.finding_id]), (f.evidence[:2], [])):
        put_in_force(path, [waive(f, evidence)])
        for who in ([], ["--as", ANN]):
            assert report(capsys, path, *who).waived == waived


def test_a_waiver_counts_only_when_it_covers_every_document_of_the_finding(store_copy, tmp_path,
                                                                           capsys):
    """The third document of the finding has no quote in it, so that the evidence of those who see
    two and of those who see three is the same. It counts for the two, whoever proposed it, and for
    nobody who sees the third."""
    path = store_copy("drawbridge")
    a, b, c, f = unlocated_row(path)
    ref = cf.scratch_copy(path, tmp_path / "ref")
    _put_rows(ref, BRIDGES, [r for r in _bridges(path) if r.doc_id != c])
    for p in (path, ref):
        sync(p, {c})
        set_stewards(p, STEWARD)
    mine, = report(capsys, path, "--as", ANN, "--check", "value_conflict").findings
    assert mine.evidence == f.evidence and mine.subject != f.subject
    for who in (ANN, STEWARD, "user:gone"):
        for p in (path, ref):
            put_in_force(p, [waive(mine).model_copy(update={"proposer": who})])
        assert report(capsys, path).waived == report(capsys, path, "--as", STEWARD).waived == []
        theirs = report(capsys, path, "--as", ANN)
        assert theirs.waived == [f.finding_id]
        assert comparable(theirs) == comparable(report(capsys, ref, "--as", ANN))
    # one without evidence keeps its rule: it counts for who sees everything
    put_in_force(path, [waive(f, [])])
    assert report(capsys, path, "--as", STEWARD).waived == [f.finding_id]
    assert report(capsys, path, "--as", ANN).waived == []


@pytest.mark.parametrize("hide", [True, False])
def test_a_waiver_without_evidence_does_not_hide_a_group_from_a_caller(hide, store_copy, tmp_path,
                                                                       capsys):
    """Three documents have a row of one key, and a finding of a rejected row has no quote: the
    waiver cannot say which documents it was decided on, so it counts for stewards only, whether or
    not the caller sees all three."""
    path = store_copy("drawbridge")
    ctx = load_audit_ctx(path, docs=None, as_of=DAY)
    kept = next(r for r in ctx.tables[BRIDGES] if in_force(ctx.envelopes[r.doc_id], DAY))
    others = [d for d in ctx.store.doc_ids() if d != kept.doc_id
              and in_force(ctx.envelopes[d], DAY)][:2]
    key = {k: kept.row[k] for k in load_contracts()[BRIDGES].key}
    entry = {"key": key, "problems": ["duplicate key"]}
    _reject(path, BRIDGES, {"doc_id": others[0]} | entry)
    two = cf.scratch_copy(path, tmp_path / "two")       # as if the third did not have the row
    _reject(path, BRIDGES, {"doc_id": others[1]} | entry)
    for p in (path, two):
        sync(p, others[1:] if hide else ())
        set_stewards(p, STEWARD)
        found, = report(capsys, p, "--check", "value_conflict").findings
        assert found.evidence == [] and len(found.subject["rows"]) == (3 if p == path else 2)
        put_in_force(p, [waive(found)])
        assert report(capsys, p, "--as", STEWARD).waived == [found.finding_id]
        mine = report(capsys, p, "--as", ANN)
        assert found.finding_id in {f.finding_id for f in mine.findings} and mine.waived == []
    if hide:
        assert comparable(report(capsys, path, "--as", ANN)) == comparable(
            report(capsys, two, "--as", ANN))


def test_a_waiver_without_evidence_counts_when_the_finding_names_its_document(gov_store_copy,
                                                                              capsys):
    sync(gov_store_copy)
    open_ = next(f for f in report(capsys, gov_store_copy).findings if f.check == "open_ended")
    put_in_force(gov_store_copy, [waive(open_, [])])
    assert report(capsys, gov_store_copy, "--as", ANN).waived == [open_.finding_id]


def test_waived_findings_are_left_out_and_named(gov_store_copy, capsys):
    before = report(capsys, gov_store_copy)
    dead = next(f for f in before.findings if f.check == "dead_reference")
    gone = dead.model_copy(update={"finding_id": "0" * 64})
    put_in_force(gov_store_copy, [waive(dead), waive(gone)])
    after = report(capsys, gov_store_copy)
    assert after.waived == [dead.finding_id]
    assert after.findings == [f for f in before.findings if f != dead]
    assert after.ids["curation"] == serving(gov_store_copy).curation
    assert report(capsys, gov_store_copy, "--check", "open_ended").waived == []


def test_a_waiver_of_another_shape_hides_nothing(gov_store_copy, capsys):
    before = report(capsys, gov_store_copy)
    p = waive(before.findings[0])
    put_in_force(gov_store_copy, [p.model_copy(update={"target": t}) for t in (
        {}, {"finding_id": [before.findings[0].finding_id]}, {"finding_id": None})])
    after = report(capsys, gov_store_copy)
    # such a proposal cannot be read as a proposal either, which is a finding of its own
    assert after.waived == [] and before.findings == [
        f for f in after.findings if f.subject.get("part") != "decisions"]


def test_waivers_of_another_snapshot_are_not_in_force(gov_store_copy, capsys):
    dead = next(f for f in report(capsys, gov_store_copy).findings if f.check == "dead_reference")
    put_in_force(gov_store_copy, [waive(dead)])
    store = Store.open(gov_store_copy)
    store.add(*fr_doc("2026-09999"))
    store.commit()
    after = report(capsys, gov_store_copy)
    assert after.waived == [] and dead in after.findings
    assert "stale_part" in {f.check for f in after.findings}


def test_non_steward_sees_no_stale_part_golden_or_ids(gov_store_copy, capsys):
    path = gov_store_copy
    cf.make_stale(path, ["graph-units"], SEED)
    golden = cc.GOLDEN_ROOT / cc.curation_config().golden["gov"]
    golden.parent.mkdir(parents=True)
    golden.write_text(json.dumps({"id": "q-1", "evidence": [
        {"doc_id": "f" * 64, "char_start": 0, "char_end": 1, "quote": "x"}]}) + "\n")
    sync(path)
    set_stewards(path, STEWARD)
    mine, theirs, whole = (report(capsys, path, *who)
                           for who in (("--as", ANN), ("--as", STEWARD), ()))
    assert mine.view == theirs.view == whole.view
    assert (mine.ids, mine.not_run, mine.orphaned) == ({}, {}, [])
    assert set(mine.checks) == set(OPEN_CHECKS)
    assert theirs == whole and set(whole.checks) == set(CHECKS)
    extra = [f for f in whole.findings if f not in mine.findings]
    assert {f.check for f in extra} == set(STEWARD_ONLY)
    for text in (adr(capsys, path, "--as", ANN)[1], mine.model_dump_json()):
        assert not any(name in text for name in STEWARD_ONLY)
    for check in STEWARD_ONLY:
        code, out, err = adr(capsys, path, "--as", ANN, "--check", "dead_reference", check)
        assert (code, out) == (2, "") and "steward" in err
    # a golden file that cannot be read says nothing to them, and stops nothing of anyone
    golden.write_text("{")
    assert report(capsys, path, "--as", ANN) == mine
    for who in (("--as", STEWARD), ()):
        r = report(capsys, path, *who)
        assert list(r.not_run) == ["stale_golden"]
        assert f"{cc.curation_config().golden['gov']}:1: " in r.not_run["stale_golden"]
        assert str(cc.GOLDEN_ROOT) not in r.not_run["stale_golden"]
        assert r.findings == [f for f in whole.findings if f.check != "stale_golden"]


NESTED = "[" * 200_000


def test_a_golden_line_nested_too_deep_is_named(gov_store_copy, capsys):
    sync(gov_store_copy)
    before, mine = report(capsys, gov_store_copy), report(capsys, gov_store_copy, "--as", ANN)
    golden = cc.GOLDEN_ROOT / cc.curation_config().golden["gov"]
    golden.parent.mkdir(parents=True)
    golden.write_text(NESTED)
    r = report(capsys, gov_store_copy)
    assert ":1: not a golden item (RecursionError" in r.not_run["stale_golden"]
    assert r.findings == before.findings
    assert report(capsys, gov_store_copy, "--as", ANN) == mine


def test_the_golden_file_is_read_for_its_check_only(gov_store_copy, monkeypatch, capsys):
    path, golden = gov_store_copy, cc.GOLDEN_ROOT / cc.curation_config().golden["gov"]
    sync(path)
    set_stewards(path, STEWARD)
    opened, real = [], io.open

    def recording(file, *args, **kwargs):
        opened.append(str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", recording)
    monkeypatch.setattr("builtins.open", recording)
    runs = [("--as", ANN), ("--as", ANN, "--json"), ("--check", "dead_reference", "--json"),
            ("--as", STEWARD, "--check", "open_ended", "stale_part", "--json")]
    missing = [adr(capsys, path, *args) for args in runs]
    assert [code for code, _, _ in missing] == [0] * len(runs) and str(golden) not in opened
    golden.parent.mkdir(parents=True)
    golden.write_text("{")
    opened.clear()
    assert [adr(capsys, path, *args) for args in runs] == missing and str(golden) not in opened
    adr(capsys, path)
    assert str(golden) in opened        # for its own check it is
    golden.unlink()
    golden.mkdir()
    opened.clear()
    assert [adr(capsys, path, *args) for args in runs] == missing and str(golden) not in opened


def test_orphans_of_the_units_in_use_are_for_stewards(gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    set_stewards(path, STEWARD)
    reports = path / "curation" / "reports"
    reports.mkdir()
    data = json.dumps([{"pid": p * 64, "reason": "the quote moved"} for p in "ba"])
    (reports / ("0" * 16 + ".json")).write_text(data)       # of other units
    assert report(capsys, path).orphaned == []
    (reports / f"{serving(path).units[:16]}.json").write_text(data)
    assert report(capsys, path).orphaned == ["a" * 64, "b" * 64]
    assert report(capsys, path, "--as", STEWARD).orphaned == ["a" * 64, "b" * 64]
    assert report(capsys, path, "--as", ANN).orphaned == []
    assert "a" * 12 in adr(capsys, path)[1] and "a" * 12 not in adr(capsys, path, "--as", ANN)[1]


@pytest.mark.parametrize("data", ["{", "{}", "5", "[1]", '[{"pid": 5}]', '[{"pid": null}]',
                                  '[{"pid": "a\\u001b[2J"}]', '[{"pid": "%s\\n"}]' % ("a" * 64),
                                  '[{"reason": "x"}]', pytest.param(NESTED, id="nested")])
def test_a_damaged_list_of_orphans_is_named_and_stops_no_check(data, gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    before, mine = report(capsys, path), report(capsys, path, "--as", ANN)
    file = path / "curation" / "reports" / f"{serving(path).units[:16]}.json"
    file.parent.mkdir(parents=True)
    file.write_text(data)
    r = report(capsys, path)
    assert "curation/reports/" in r.not_run["orphaned"] and str(path) not in r.not_run["orphaned"]
    assert r.orphaned == [] and r.findings == before.findings and r.checks == before.checks
    assert "\x1b" not in adr(capsys, path)[1]
    assert report(capsys, path, "--as", ANN) == mine


def test_a_move_while_the_store_is_read_is_read_again(gov_store_copy, monkeypatch, capsys):
    """The stale parts and the checks are of one state: here a set comes into force between them."""
    path = gov_store_copy
    dead = next(f for f in report(capsys, path).findings if f.check == "dead_reference")
    real, calls = ca.parts.stale_parts, []

    def stale_parts(p):
        found = real(p)
        calls.append(1)
        if len(calls) == 1:
            put_in_force(path, [waive(dead)])
            (path / "index" / "active.json").write_text("{}")
        return found

    monkeypatch.setattr(ca.parts, "stale_parts", stale_parts)
    r = report(capsys, path)
    assert len(calls) == 2 and r.waived == [dead.finding_id]
    assert [f.subject["part"] for f in r.findings if f.check == "stale_part"] == ["index"]


def test_a_head_that_a_gate_moves_while_the_store_is_read_is_read_again(gov_store_copy, monkeypatch,
                                                                        capsys):
    """The units gate moves its HEAD without a token."""
    real, calls = ca.parts.stale_parts, []

    def stale_parts(p):
        found = real(p)
        calls.append(1)
        (gov_store_copy / "units" / "HEAD").unlink(missing_ok=True)
        return found

    monkeypatch.setattr(ca.parts, "stale_parts", stale_parts)
    r = report(capsys, gov_store_copy)
    assert len(calls) == 2 and "dead_reference" in r.not_run
    assert [f.subject["part"] for f in r.findings] == ["graph"]     # its units are gone


def test_a_store_that_never_stands_still_is_refused(gov_store_copy, monkeypatch, capsys):
    real = ca.parts.stale_parts

    def stale_parts(p):
        found = real(p)
        ids = serving(gov_store_copy)
        move(gov_store_copy, ids, None)
        return found

    monkeypatch.setattr(ca.parts, "stale_parts", stale_parts)
    code, out, err = adr(capsys, gov_store_copy)
    assert (code, out) == (2, "") and "changed" in err


# -- a store that cannot be audited ----------------------------------------------------------------

def _no_units(path):
    (path / "units" / "HEAD").unlink()


def _no_overlay(path):
    for p in (path / "applicability").glob("*/envelope-1.json"):
        p.unlink()


def _bad_curation(path):
    (path / "curation").mkdir(exist_ok=True)
    (path / "curation" / "HEAD").write_text("nothing\n")


@pytest.mark.parametrize("damage", [_no_units, _no_overlay, _bad_curation])
def test_a_store_that_does_not_load_gives_a_steward_the_reason_and_others_a_refusal(
        damage, gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    set_stewards(path, STEWARD)
    damage(path)
    for who in ((), ("--as", STEWARD)):
        r = report(capsys, path, *who)
        assert r.checks == ["stale_part"] == sorted({f.check for f in r.findings})
        assert set(r.not_run) == set(CHECKS) - {"stale_part"}
        assert all(r.not_run.values()) and str(path) not in str(r.not_run)
        assert r.coverage == ca.Coverage(units=0, with_owner=0, with_tier=0, with_review_due=0,
                                         reviewed=0, expired_served=0)
        assert report(capsys, path, *who, "--include-superseded").include_superseded is True
        one = report(capsys, path, *who, "--check", "dead_reference")
        assert list(one.not_run) == ["dead_reference"] and one.findings == r.findings
        text = adr(capsys, path, *who)[1]
        assert "stale_part" in text and "dead_reference" in text
    code, out, err = adr(capsys, path, "--as", ANN)
    assert (code, out) == (2, "") and err.startswith("error: ")
    assert str(path) not in err and not re.search("[0-9a-f]{12}", err)
    assert "HEAD" not in err and "overlay" not in err


def test_a_store_whose_snapshot_is_gone_is_reported_to_the_operator_only(gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    set_stewards(path, STEWARD)
    (path / "HEAD").write_text("0" * 64)
    r = report(capsys, path)
    assert [f.subject["part"] for f in r.findings] == ["snapshot"]
    assert (r.snapshot, r.view, r.corpus) == ("", "", "")
    for who in (ANN, STEWARD):          # no access can be worked out
        code, out, err = adr(capsys, path, "--as", who)
        assert (code, out) == (2, "") and str(path) not in err
        assert not re.search("[0-9a-f]{12}", err)


@pytest.mark.parametrize("data", ["[]", "null", '{"documents":5}', '{"documents":[3]}'])
def test_a_snapshot_of_another_shape_is_reported_like_a_damaged_one(data, gov_store_copy, capsys):
    path, sid = gov_store_copy, hashlib.sha256(data.encode()).hexdigest()
    sync(path)
    set_stewards(path, STEWARD)
    (path / "snapshots" / f"{sid}.json").write_text(data)
    (path / "HEAD").write_text(sid)
    r = report(capsys, path)
    assert [f.subject["part"] for f in r.findings] == ["snapshot"]
    assert set(r.not_run) == set(CHECKS) - {"stale_part"}
    for who in (STEWARD, ANN):
        assert adr(capsys, path, "--as", who) == (2, "", f"error: {ca.REFUSED}\n")
    # and as the snapshot of the units in use, when the store's own is sound
    (path / "HEAD").write_text(gov_snapshot := next(
        p.stem for p in (path / "snapshots").glob("*.json") if p.stem != sid))
    units = load_units_manifest(path, serving(path).units).model_copy(update={"snapshot": sid})
    (path / "units" / sid).mkdir()
    for f in units.units:
        (path / "units" / sid / f.file).write_bytes(
            (path / "units" / gov_snapshot / f.file).read_bytes())
    (path / "units" / "HEAD").write_text(write_units_manifest(path, units)[0])
    for who in ((), ("--as", STEWARD)):
        r = report(capsys, path, *who)
        assert r.checks == ["stale_part"] and "dead_reference" in r.not_run
    assert adr(capsys, path, "--as", ANN) == (2, "", f"error: {ca.REFUSED}\n")


@pytest.mark.parametrize("doc_id", [5, None])
def test_a_snapshot_whose_document_ids_are_no_strings_is_reported(doc_id, gov_store_copy, capsys):
    path = gov_store_copy
    data = json.dumps({"documents": [{"doc_id": doc_id, "record_sha256": "x"}]})
    sid = hashlib.sha256(data.encode()).hexdigest()
    sync(path)
    set_stewards(path, STEWARD)
    (path / "snapshots" / f"{sid}.json").write_text(data)
    (path / "HEAD").write_text(sid)
    r = report(capsys, path)
    assert r.checks == ["stale_part"] and r.findings and r.view == ""
    assert set(r.not_run) == set(CHECKS) - {"stale_part"}
    for who in (STEWARD, ANN):
        code, out, err = adr(capsys, path, "--as", who)
        assert (code, out) == (2, "") and str(path) not in err


def test_a_check_that_cannot_read_a_text_does_not_stop_the_others(gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    open_ = next((path / "text").glob(f"*/{cx.DOC_OPEN}.txt"))
    open_.write_text("another text")
    r = report(capsys, path)
    assert list(r.not_run) == ["open_ended", "stale_golden"] and "open_ended" not in r.checks
    assert "dead_reference" in {f.check for f in r.findings}
    code, out, err = adr(capsys, path, "--as", ANN)
    assert (code, out) == (2, "") and cx.DOC_OPEN[:12] not in err and str(path) not in err


KEY = {"section": "117.901", "version": uf.ECFR_NEW, "draw": 1}


@pytest.mark.parametrize("change", [
    *({"key": k} for k in ({}, 5, None, "x", [], {k: v for k, v in KEY.items() if k != "draw"},
                           KEY | {"draw": {"a": [1]}}, KEY | {"draw": None}, KEY | {"draw": True},
                           KEY | {"draw": "1"}, KEY | {"section": 117}, KEY | {"other": 1},
                           KEY | {"section": "\ud800"})),
    *({"doc_id": d} for d in (5, None, ["x"], "\ud800"))], ids=lambda c: json.dumps(c)[:50])
def test_a_rejected_row_of_another_shape_is_damage_and_not_a_bug(change, store_copy, capsys):
    path = store_copy("drawbridge")
    sync(path)
    set_stewards(path, STEWARD)
    _reject(path, BRIDGES, {"doc_id": uf.DOC_117_NEW, "key": KEY,
                            "problems": ["duplicate key"]} | change)
    for who in ((), ("--as", STEWARD)):
        r = report(capsys, path, *who)
        assert r.checks == ["stale_part"]
        assert f"the report of table {BRIDGES} cannot be read" in r.not_run["value_conflict"]
        assert adr(capsys, path, *who)[0] == 0
    assert adr(capsys, path, "--as", ANN) == (2, "", f"error: {ca.REFUSED}\n")


@pytest.mark.parametrize("change", [{"id": "\ud800"}, {"doc_id": "\ud800"}, {"char_start": "0"}])
def test_a_golden_item_of_another_shape_is_damage_and_not_a_bug(change, gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    set_stewards(path, STEWARD)
    mine = report(capsys, path, "--as", ANN)
    span = {"doc_id": cx.DOC_OLD, "char_start": 0, "char_end": 9, "quote": "not there"}
    golden = cc.GOLDEN_ROOT / cc.curation_config().golden["gov"]
    golden.parent.mkdir(parents=True)
    golden.write_text(json.dumps({"id": "q", "evidence": [
        span | {k: v for k, v in change.items() if k in span}]} | {
            k: v for k, v in change.items() if k not in span}))
    for who in ((), ("--as", STEWARD)):
        assert ":1: not a golden item" in report(capsys, path, *who).not_run["stale_golden"]
        assert adr(capsys, path, *who)[0] == 0
    assert report(capsys, path, "--as", ANN) == mine


def test_a_text_that_is_not_utf_8_is_damage_and_not_a_bug(gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    next((path / "text").glob(f"*/{cx.DOC_OPEN}.txt")).write_bytes(b"\xff")
    assert list(report(capsys, path).not_run) == ["open_ended", "stale_golden"]
    assert adr(capsys, path, "--as", ANN) == (2, "", f"error: {ca.REFUSED}\n")


@pytest.mark.parametrize("error", [KeyError, TypeError, AttributeError, ValueError,
                                   RecursionError])
def test_a_bug_in_a_check_is_not_taken_for_a_damaged_store(error, gov_store_copy, monkeypatch,
                                                           capsys):
    def check(ctx):
        raise error("a bug")

    sync(gov_store_copy)
    monkeypatch.setitem(CHECKS, "dead_reference", check)
    for who in ((), ("--as", ANN)):
        code, out, err = adr(capsys, gov_store_copy, *who)
        assert (code, out) == (3, "") and "a bug" in err


def test_units_of_an_older_snapshot_are_for_stewards(gov_store_copy, capsys):
    """The tools refuse such units too; the access that is known is that of the new snapshot."""
    path = gov_store_copy
    store = Store.open(path)
    store.add(*fr_doc("2026-09999"))
    store.commit()
    sync(path)
    set_stewards(path, STEWARD)
    r = report(capsys, path, "--as", STEWARD)
    assert {"stale_part", "dead_reference"} <= {f.check for f in r.findings}
    code, out, err = adr(capsys, path, "--as", ANN)
    assert (code, out) == (2, "") and not re.search("[0-9a-f]{12}", err)


# -- access faults (S2) ----------------------------------------------------------------------------

def _forge_split(path: Path) -> None:
    """An ACL snapshot, sound in itself, that hides one version of 33 CFR 117 from everyone."""
    _, snap = acl.read_head(path)
    data = snap.model_dump(mode="json")
    data["docs"][cx.DOC_OLD] = []
    data["entries_sha256"] = acl.entries_sha256(data["directory"], data["docs"], data["tools"])
    raw = acl.canonical_json(acl.AclSnapshot.model_validate(data))
    sid = hashlib.sha256(raw).hexdigest()
    acl.snapshot_path(path, sid).write_bytes(raw)
    (path / "acl" / "HEAD").write_text(f"{sid}\n")


def _ingest(path: Path) -> None:
    store = Store.open(path)
    store.add(*fr_doc("2026-09999"))
    store.commit()


FAULTS = {
    "missing": ("F1", lambda p: (p / "acl" / "HEAD").unlink()),
    "damaged": ("F1", lambda p: acl.snapshot_path(p, acl.read_head(p)[0]).write_text("{}")),
    "split chain": ("F1", _forge_split),
    "other snapshot": ("F2", _ingest),
    "stale": ("F3", lambda p: sync(p, clock=lambda: datetime.now(UTC) - timedelta(hours=2))),
    "unknown caller": ("F4", None),
    "not a user": ("F5", None),
}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("args", [(), ("--json",), ("--save",)])
def test_acl_faults_refuse(fault, args, gov_store_copy, capsys):
    path, (code_, make) = gov_store_copy, FAULTS[fault]
    sync(path)
    who = {"unknown caller": "user:nobody", "not a user": "agent:bot"}.get(fault, STEWARD)
    set_stewards(path, STEWARD)             # not even a steward
    if make is not None:
        assert adr(capsys, path, "--as", who)[0] == 0
        make(path)
    before = tree(path)
    with pytest.raises(acl.AclDenied) as e:
        ca.caller_of(path, who)
    assert e.value.code == code_
    code, out, err = adr(capsys, path, "--as", who, *args)
    assert (code, out) == (2, "") and err.startswith(f"error: access denied ({code_})")
    assert err.count("\n") == 1 and tree(path) == before


def _unknown_head(path: Path) -> None:
    (path / "HEAD").write_text("0" * 64)


@pytest.mark.parametrize("move_", [_ingest, _unknown_head])
@pytest.mark.parametrize("when", ["before the audit", "while the store is read"])
def test_access_is_not_applied_to_another_snapshot(move_, when, gov_store_copy, monkeypatch,
                                                   capsys):
    """An ingest lands after the caller's documents were worked out: F2, as for a tool call."""
    path = gov_store_copy
    sync(path)
    set_stewards(path, STEWARD)
    before = Store.open(path).snapshot_id
    owner, name = {"before the audit": (ca, "caller_of"),
                   "while the store is read": (ca.parts, "stale_parts")}[when]
    real, calls = getattr(owner, name), []

    def then_move(*args):
        out = real(*args)
        calls.append(1)
        if len(calls) == 1:
            move_(path)
        return out

    monkeypatch.setattr(owner, name, then_move)
    code, out, err = adr(capsys, path, "--as", STEWARD)
    assert (code, out) == (2, "") and err.startswith("error: access denied (F2)")
    assert before[:12] in err and err.count("\n") == 1


def test_a_callers_access_to_another_snapshot_is_not_used(gov_store_copy, monkeypatch, capsys):
    """As above for one who is no steward: the units in use are of the snapshot that comes back."""
    path = gov_store_copy
    old = (path / "HEAD").read_text()
    _ingest(path)
    sync(path)
    real = ca.caller_of

    def caller_of(*args):
        caller = real(*args)
        (path / "HEAD").write_text(old)
        return caller

    monkeypatch.setattr(ca, "caller_of", caller_of)
    code, out, err = adr(capsys, path, "--as", ANN)
    assert (code, out) == (2, "") and err.startswith("error: access denied (F2)")


def test_an_empty_caller_is_not_the_operator(gov_store_copy, capsys):
    sync(gov_store_copy)
    assert adr(capsys, gov_store_copy, "--as", "")[:2] == (2, "")


def test_documents_that_split_a_chain_are_refused(gov_store_copy):
    store = Store.open(gov_store_copy)
    docs, at = frozenset(store.doc_ids()) - {cx.DOC_OLD}, store.snapshot_id
    with pytest.raises(StoreError) as e:
        ca.audit(gov_store_copy, docs=docs, steward=False, snapshot=at, as_of=DAY)
    assert not re.search("[0-9a-f]{12}", str(e.value))
    r = ca.audit(gov_store_copy, docs=docs, steward=True, snapshot=at, as_of=DAY)
    assert set(r.not_run) == set(CHECKS) - {"stale_part"}


def test_caller_of(gov_store_copy):
    path, hidden = gov_store_copy, {cx.DOC_OPEN}
    assert ca.caller_of(path, None) == ca.Caller(None, None, True, None)      # the operator
    sync(path, hidden)
    store = Store.open(path)
    all_, at = frozenset(store.doc_ids()), store.snapshot_id
    assert ca.caller_of(path, ANN) == ca.Caller(ANN, all_ - hidden, False, at)
    set_stewards(path, ANN)
    assert ca.caller_of(path, ANN) == ca.Caller(ANN, all_ - hidden, True, at)
    assert ca.caller_of(path, STEWARD) == ca.Caller(STEWARD, all_, False, at)


# -- stewards --------------------------------------------------------------------------------------

def test_stewards_are_read(gov_store_copy):
    assert cm.read_stewards(gov_store_copy) == cm.Stewards(stewards=[])
    set_stewards(gov_store_copy, "user:ann", "user:bob-2")
    assert cm.read_stewards(gov_store_copy) == cm.Stewards(
        stewards=["user:ann", "user:bob-2"], allow_self_approval=False)


@pytest.mark.parametrize("name", ["agent:bot", "system:build", "ann", "user:Ann", "user:ann\n",
                                  "", "group:acme/0", "public"])
def test_stewards_file_with_an_agent_principal_is_refused(name, gov_store_copy, capsys):
    path = gov_store_copy
    sync(path)
    set_stewards(path, STEWARD, name)
    with pytest.raises(StoreError, match="stewards.json"):
        cm.read_stewards(path)
    for who in (ANN, STEWARD):
        code, out, err = adr(capsys, path, "--as", who)
        assert (code, out) == (2, "") and "a name in it is not of the form user:<id>" in err
        assert '<store>/curation/stewards.json' in err and '{"stewards": ["user:<id>"]' in err
        assert str(path) not in err and (len(name) < 5 or name.strip() not in err)
    assert adr(capsys, path)[0] == 0        # the operator needs no steward's name


@pytest.mark.parametrize("data,fault", [
    ("{", "it is not JSON"), ("[]", "it has another form"),
    ('{"stewards": "user:zoe"}', "it has another form"), ("{}", "it has another form"),
    ('{"stewards": [], "user:zoe": []}', "it has another form"), ("\udcff", "it is not JSON")])
def test_a_damaged_stewards_file_is_refused(data, fault, gov_store_copy, capsys):
    sync(gov_store_copy)
    file = gov_store_copy / "curation" / "stewards.json"
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(data.encode("utf-8", "surrogateescape"))
    with pytest.raises(StoreError, match="stewards.json"):
        cm.read_stewards(gov_store_copy)
    # a caller is told the fault, not what the file holds
    code, out, err = adr(capsys, gov_store_copy, "--as", ANN)
    assert (code, out) == (2, "") and fault in err and "zoe" not in err
    file.unlink()
    file.mkdir()
    with pytest.raises(StoreError, match="stewards.json"):
        cm.read_stewards(gov_store_copy)
    code, out, err = adr(capsys, gov_store_copy, "--as", ANN)
    assert (code, out) == (2, "") and "it cannot be read" in err


# -- saving and printing ---------------------------------------------------------------------------

def test_save_writes_the_report_once_under_its_hash(gov_store_copy, capsys):
    before = tree(gov_store_copy)
    shown = report(capsys, gov_store_copy)
    code, out, err = adr(capsys, gov_store_copy, "--json", "--save")
    assert code == 0 and ca.AuditReport.model_validate_json(out) == shown
    new = {k: v for k, v in tree(gov_store_copy).items() if k not in before}
    (name, sha), = new.items()
    assert name == f"curation/audits/{sha[:16]}.json" and name in err
    file = gov_store_copy / name
    assert file.read_bytes() == cm.canonical(shown)
    assert adr(capsys, gov_store_copy, "--save")[0] == 0        # the same bytes: a no-op
    assert tree(gov_store_copy) == before | new
    file.write_text("{}")
    code, out, err = adr(capsys, gov_store_copy, "--save")
    assert (code, out) == (2, "") and file.read_text() == "{}"


def test_a_report_that_cannot_be_written_is_a_refusal(gov_store_copy, capsys):
    (gov_store_copy / "curation").write_text("a file")
    code, out, err = adr(capsys, gov_store_copy, "--save")
    assert (code, out) == (2, "") and "curation/audits/" in err


def test_orphans_are_printed_escaped(gov_store, capsys):
    r = report(capsys, gov_store.path).model_copy(update={"orphaned": ["a\x1b[2Jb"]})
    cli_curation._print_report(r)
    out = capsys.readouterr().out
    assert "\x1b" not in out and "a\\x1b[2Jb" in out


def test_the_text_output(gov_store, capsys):
    r = report(capsys, gov_store.path)
    lines = adr(capsys, gov_store.path)[1].splitlines()
    c = r.coverage
    assert lines[0].startswith("coverage ") and DAY.isoformat() in lines[0]
    assert f"{c.units} units" in lines[0] and f"{c.expired_served} expired" in lines[0]
    heads = [x for x in lines if x and not x.startswith(" ")][1:]
    count = {k: sum(f.check == k for f in r.findings) for k in r.checks}
    assert heads == [*(f"{k}: {n}" for k, n in count.items()),
                     f"stale_golden: not run: {r.not_run['stale_golden']}"]
    for f in r.findings:
        at = next(k for k, x in enumerate(lines) if f.finding_id[:12] in x)
        assert f.severity in lines[at] and escaped(f.detail) in lines[at]
        for s, x in zip(f.evidence, lines[at + 1:], strict=False):
            assert escaped(s.quote) in x


def test_control_characters_in_a_quote_are_escaped(tmp_path, capsys):
    """An escape character, a bidirectional override and a line separator in a definition."""
    nasty = "We track the service \x1b level \u202e objective\u2028 (SLO) here."
    docs = [gf.md_doc(f"# Page {k}\n\n{nasty}\n".encode(), f"file://research_notes/p{k}.md")
            for k in (1, 2)]
    path = cx.make_audited(tmp_path / "nasty", "research", docs).path
    found, = report(capsys, path, "--check", "duplicate_unit").findings
    assert {s.quote for s in found.evidence} == {nasty[13:-6]}
    out = adr(capsys, path)[1]
    assert out.count('"service \\x1b level \\u202e objective\\u2028 (SLO)"') == 2
    assert all(ch == "\n" or ch.isprintable() for ch in out)
    assert escaped("a\tb\x9b\ud800 é — 1") == "a\\tb\\x9b\\ud800 é — 1"
