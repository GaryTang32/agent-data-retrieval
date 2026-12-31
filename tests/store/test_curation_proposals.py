"""Proposals, stewards and decisions, and `adr curate` (Phase 6 spec §7, §9; criteria N1, S1 and
S2)."""

import hashlib
import json
import multiprocessing
import re
import shutil
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

import pytest

from adr_eval.corpora.gov import ecfr_url
from adr_eval.probes import curation_faults as cf
from adr_store import acl, cli
from adr_store import applicability as ap
from adr_store.curation import audit as ca
from adr_store.curation import decide as cd
from adr_store.curation import model as cm
from adr_store.curation import proposals as cp
from adr_store.curation import view as cv
from adr_store.curation.audit import Caller, caller_of
from adr_store.curation.checks import CHECKS, load_audit_ctx
from adr_store.curation.decide import approved_set, decide
from adr_store.curation.proposals import (
    CHANGE,
    TARGET,
    CurationError,
    before_after,
    effect_note,
    entries,
    escaped,
    propose,
    validate,
)
from adr_store.curation.state import serving
from adr_store.curation.view import Stuck, stuck
from adr_store.curation.waivers import documents
from adr_store.store import Store, StoreError
from adr_store.tables.contracts import load_contracts
from adr_store.units.ecfr import provisions
from tests.store import curation_fixtures as cx
from tests.store import tables_fixtures as tf
from tests.store import test_curation_audit as ta
from tests.store import units_fixtures as uf
from tests.store.test_curation_audit import ANN, DAY, FAULTS, STEWARD, set_stewards, sync
from tests.store.test_curation_checks_a import tree
from tests.store.test_curation_checks_b import BRIDGES, _bridges, _put_rows, _reject, row

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy
more_research, full_copy, references = ta.more_research, ta.full_copy, ta.references

BOB, LIMITED = "user:acme-1", "user:acme-2"     # they see what `ANN` sees
KINDS = get_args(cm.Kind)
NOW = datetime(2026, 12, 28, 12, 30, tzinfo=UTC)
AT = "2026-12-28T10:00:00Z"
CONTROL = "\x1b[31mred\x9b1m\u202egnp\nnext"
UNIT_KINDS = ("add_alias", "confirm_field", "retire", "review")


def span_of(store: Store, doc_id: str, quote: str) -> cm.Span:
    text = store.text(doc_id)
    assert text.count(quote) >= 1, quote
    at = text.index(quote)
    return cm.Span(doc_id=doc_id, start=at, end=at + len(quote), quote=quote)


def proposal(kind: str, target: dict, change: dict, evidence=(), **more) -> cm.Proposal:
    return cm.Proposal(**{
        "format_version": "0.1", "kind": kind, "target": target, "change": change,
        "evidence": list(evidence), "answers": None, "proposer": ANN, "via": "cli",
        "proposed_at": AT, "reason": None} | more)


def by(p: cm.Proposal, who: str, **changes) -> cm.Proposal:
    return p.model_copy(update={"proposer": who, **changes})


@pytest.fixture(scope="module")
def valid(audited_stores) -> dict[str, cm.Proposal]:
    """A proposal of each kind that holds on the gov store of the fixtures."""
    store = audited_stores("gov")
    ctx = load_audit_ctx(store.path, docs=None, as_of=DAY)
    dead, = CHECKS["dead_reference"](ctx)
    concept = next(u for u in ctx.units if u.type == "concept" and u.body["pref_label"]
                   == "Blanketing" and u.canonical_ref.startswith("concept:47 CFR part 73")
                   and u.applicability.superseded_by is None)
    definition = span_of(store, concept.doc_id, concept.body["definition"]["text"])
    procedure = next(u for u in ctx.units if u.type == "procedure")
    card = next(u for u in ctx.units if u.canonical_ref == "33 CFR 117.5(p1)"
                and u.doc_id == cx.DOC_NEW)
    return {
        "waive": proposal("waive", {"finding_id": dead.finding_id, "check": dead.check},
                          {"reason": "source_fault"}, dead.evidence, answers=dead.finding_id),
        "set_end": proposal("set_end", {"doc_id": cx.DOC_OPEN}, {"valid_to": "2026-06-01"},
                            [span_of(store, cx.DOC_OPEN, "until the works are")]),
        "resolve_ref": proposal(
            "resolve_ref", {k: dead.subject[k] for k in ("doc_id", "canonical_ref", "target_ref",
                                                         "k")},
            {"resolved_ref": card.canonical_ref},
            [span_of(store, cx.DOC_NEW, "open promptly and fully for")]),
        "add_alias": proposal("add_alias", {"unit_id": concept.unit_id},
                              {"label": "Strong Signal"}, [definition]),
        "retire": proposal("retire", {"unit_id": card.unit_id}, {}, reason="said twice"),
        "confirm_field": proposal(
            "confirm_field", {"unit_id": procedure.unit_id, "field": "problem_abstractions"},
            {"verdict": "verified"}, [span_of(store, procedure.doc_id, q["text"])
                                      for q in procedure.body["problem_abstractions"]["quotes"]]),
        "review": proposal("review", {"unit_id": concept.unit_id},
                           {"owner": "Radio desk", "reviewed_at": "2026-12-01",
                            "review_due": None}),
        "add_unit": proposal("add_unit", {"doc_id": concept.doc_id},
                             {"type": "concept", "title": "Strong signal",
                              "body": definition.quote}, [definition]),
    }


@pytest.fixture
def path(gov_store_copy) -> Path:
    """A gov store that everyone sees whole, with one steward."""
    sync(gov_store_copy)
    set_stewards(gov_store_copy, STEWARD)
    return gov_store_copy


def curate(capsys, path: Path, *args: str) -> tuple[int, str, str]:
    code = cli.main(["curate", args[0], "--store", str(path), *args[1:]])
    out = capsys.readouterr()
    return code, out.out, out.err


def refusal(fn, *args) -> str:
    """The message of the refusal, which is a CurationError and changes nothing in the store."""
    before = tree(args[0])
    with pytest.raises(CurationError) as e:
        fn(*args)
    assert tree(args[0]) == before
    return str(e.value)


def approve(path: Path, p: cm.Proposal, steward: str = STEWARD) -> str:
    pid = propose(path, caller_of(path, p.proposer), p)
    decide(path, caller_of(path, steward), pid, "approve", "yes", NOW)
    return pid


def log_of(path: Path) -> Path:
    return path / "curation" / "decisions.jsonl"


def statuses(path: Path, who: str | None = None) -> dict[str, str]:
    return {e.pid: e.status for e in entries(path, caller_of(path, who))}


# -- proposing -------------------------------------------------------------------------------------

def test_every_kind_has_its_keys(valid):
    assert set(TARGET) == set(CHANGE) == set(KINDS) == set(valid)
    for kind, p in valid.items():
        assert (set(TARGET[kind]), set(CHANGE[kind])) == (set(p.target), set(p.change))


@pytest.mark.parametrize("kind", KINDS)
def test_valid_proposal_of_each_kind_is_written_once(kind, valid, path):
    p, ann, before = valid[kind], caller_of(path, ANN), tree(path)
    validate(path, ann, p)
    assert tree(path) == before
    pid = propose(path, ann, p)
    file = path / "curation" / "proposals" / f"{pid}.json"
    assert pid == cm.proposal_id(p) and file.read_bytes() == cm.canonical(p)
    after = tree(path)
    assert {n for n in after if before.get(n) != after[n]} == {
        f"curation/proposals/{pid}.json", "curation/decisions.lock"}
    assert propose(path, ann, p) == pid and tree(path) == after
    assert entries(path, ann) == [cp.Entry(pid, p, "open", ())]


def test_an_faq_can_be_added_to_bench_only(valid, path, store_copy):
    bench = store_copy("bench")
    sync(bench)
    store = Store.open(bench)
    doc = next(d for d in store.doc_ids() if "How do I rotate the key?" in store.text(d))
    question, answer = (span_of(store, doc, q) for q in (
        "How do I rotate the key?", "then revoke the old key"))
    p = proposal("add_unit", {"doc_id": doc}, {
        "type": "faq", "title": question.quote, "body": answer.quote}, [question, answer])
    ann = caller_of(bench, ANN)
    # no word of it is anybody's but the document's (ruling 17)
    for change, what in (({"title": "how do I rotate the key?"}, "question"),
                         ({"title": "How do I rotate"}, "question"),
                         ({"body": "Then revoke the old key"}, "answer"),
                         ({"body": "revoke the old key"}, "answer")):
        said = refusal(propose, bench, ann, p.model_copy(update={"change": p.change | change}))
        assert f"the {what} must be one of the quotes" in said
    lines = span_of(store, doc, "rotate the key?\nA: Open")
    said = refusal(propose, bench, ann, p.model_copy(update={
        "change": p.change | {"title": lines.quote}, "evidence": [*p.evidence, lines]}))
    assert "the title must be one line" in said
    assert propose(bench, ann, p) == cm.proposal_id(p)
    gov = valid["add_unit"]
    faq = gov.model_copy(update={"change": gov.change | {"type": "faq"}})
    assert "bench" in refusal(propose, path, caller_of(path, ANN), faq)


def _t(**kw):
    return lambda p, s: p.model_copy(update={"target": p.target | kw})


def _c(**kw):
    return lambda p, s: p.model_copy(update={"change": p.change | kw})


def _p(**kw):
    return lambda p, s: p.model_copy(update=kw)


def _quote(doc: str, quote: str):
    return lambda p, s: p.model_copy(update={"evidence": [span_of(s, doc, quote)]})


def _span(**kw):
    return lambda p, s: p.model_copy(update={
        "evidence": [p.evidence[0].model_copy(update=kw), *p.evidence[1:]]})


def _without(part: str, key: str):
    return lambda p, s: p.model_copy(update={part: {
        k: v for k, v in getattr(p, part).items() if k != key}})


_OTHER = "This rule is effective from March 1, 2026"
# (kind, what is changed in the valid proposal, what the refusal says)
BAD_PROPOSALS = {
    "a target key is missing": ("retire", _without("target", "unit_id"), "target.*unit_id"),
    "a target key too many": ("set_end", _t(unit_id="x"), "target.*doc_id"),
    "a change key is missing": ("review", _without("change", "owner"), "change.*owner"),
    "a change key too many": ("retire", _c(why="x"), "change"),
    "a key of another type": ("set_end", _t(doc_id=5), "target.doc_id"),
    "k is no number": ("resolve_ref", _t(k=True), "target.k"),
    "k is negative": ("resolve_ref", _t(k=-1), "target.k"),
    "half a surrogate pair": ("add_unit", _c(body="\ud800"), "change.body"),
    "half a surrogate pair in the reason": ("retire", _p(reason="\ud800"), "reason"),
    "proposed for another": ("retire", _p(proposer=BOB), "proposer"),
    "proposed at no time": ("retire", _p(proposed_at="today"), "proposed_at"),
    "proposed at a local time": ("retire", _p(proposed_at="2026-12-28T10:00:00"), "proposed_at"),
    "answers no id": ("retire", _p(answers="F\x1b"), "answers"),
    "absent document": ("set_end", _t(doc_id="0" * 64), "no document 0{64}"),
    "absent unit": ("retire", _t(unit_id="concept/x/0/0"), "no unit concept/x/0/0"),
    "absent finding": ("waive", _t(finding_id="0" * 64), "no finding 0{64}"),
    "finding of another check": ("waive", _t(check="open_ended"), "no finding"),
    "unknown check": ("waive", _t(check="spelling"), "target.check"),
    "unknown reason": ("waive", _c(reason="tired"), "change.reason"),
    "waiver without the evidence": ("waive", _p(evidence=[]), "exactly the evidence"),
    "waiver with more evidence": ("waive", lambda p, s: p.model_copy(update={
        "evidence": [*p.evidence, span_of(s, cx.DOC_NEW, "open promptly")]}),
        "exactly the evidence"),
    "quote of an absent document": ("set_end", _span(doc_id="0" * 64), "no document 0{64}"),
    "a changed quote": ("set_end", _span(quote="until the works were"), "does not hold"),
    "a moved quote": ("set_end", _span(start=1, end=20), "does not hold"),
    "a quote past the end": ("set_end", _span(end=10**9), "does not hold"),
    "an empty quote": ("set_end", _span(start=5, end=5, quote=""), "empty"),
    "end without a quote": ("set_end", _p(evidence=[]), "quote"),
    "end quoted from another document": (
        "set_end", _quote(cx.TEMPORARY[0][0].doc_id, _OTHER), "the document itself"),
    "end is no date": ("set_end", _c(valid_to="2026-6-1"), "change.valid_to"),
    "end is a compact date": ("set_end", _c(valid_to="20260601"), "change.valid_to"),
    "end is a day that is not": ("set_end", _c(valid_to="2026-02-30"), "change.valid_to"),
    "end on the first day": ("set_end", _c(valid_to="2026-03-01"), "later than 2026-03-01"),
    "end of a replaced document": ("set_end", lambda p, s: p.model_copy(update={
        "target": {"doc_id": cx.DOC_OLD}, "change": {"valid_to": "2027-01-01"},
        "evidence": [span_of(s, cx.DOC_OLD, "open promptly for")]}), "newer version"),
    "reference that is not there": ("resolve_ref", _t(target_ref="33 CFR 117.998"),
                                    "no such dead reference"),
    "reference with a higher number": ("resolve_ref", _t(k=1), "no such dead reference"),
    "reference that is not dead": ("resolve_ref", _t(canonical_ref="33 CFR 117.1081(a)(1)",
                                                     target_ref="33 CFR 117.5"),
                                   "no such dead reference"),
    "resolved to nothing there": ("resolve_ref", _c(resolved_ref="33 CFR 117.999"),
                                  "no provision 33 CFR 117.999"),
    "resolved without a quote": ("resolve_ref", _p(evidence=[]), "quote"),
    "resolved with a quote of another": (
        "resolve_ref", _quote(cx.DOC_NEW, "make all reasonable efforts"), "33 CFR 117.5"),
    "resolved with another version": ("resolve_ref", _quote(cx.DOC_OLD, "open promptly for"),
                                      "the document itself"),
    "alias of a rule card": ("add_alias", lambda p, s: p, "not a concept"),
    "alias without a quote": ("add_alias", _p(evidence=[]), "quote"),
    "alias that no quote holds": ("add_alias", _c(label="weak signal"), "holds the label"),
    "alias quoted from elsewhere": ("add_alias", lambda p, s: p.model_copy(update={
        "change": {"label": "effective"}, "evidence": [
            span_of(s, cx.TEMPORARY[0][0].doc_id, _OTHER)]}), "another version of it"),
    "retired without a reason": ("retire", _p(reason=None), "reason"),
    "retired for a blank reason": ("retire", _p(reason=" \n"), "reason"),
    "retired with a quote from elsewhere": (
        "retire", _quote(cx.TEMPORARY[0][0].doc_id, _OTHER), "another version of it"),
    "confirms no field": ("confirm_field", _t(field="steps"), "no model-written value"),
    "confirms an absent value": ("confirm_field", _t(field="not_for"), "no model-written value"),
    "confirms without its quotes": ("confirm_field", _p(evidence=[]), "exactly the quotes"),
    "confirms with another quote": ("confirm_field", _quote(cx.DOC_IRM, "Research"),
                                    "exactly the quotes"),
    "another verdict": ("confirm_field", _c(verdict=None), "change.verdict"),
    "reviews nothing": ("review", _c(owner=None, reviewed_at=None), "at least one"),
    "owner is blank": ("review", _c(owner=" "), "change.owner"),
    "review date is none": ("review", _c(reviewed_at="yesterday"), "change.reviewed_at"),
    "added unit of another type": ("add_unit", _c(type="rule_card"), "change.type"),
    "added unit without a title": ("add_unit", _c(title=" "), "title"),
    "added concept titled with a dash": ("add_unit", _c(title="--"), "title"),
    "added unit without text": ("add_unit", _c(body="\n"), "change.body"),
    "added unit without a quote": ("add_unit", _p(evidence=[]), "quote"),
    "a span twice": ("add_unit", lambda p, s: p.model_copy(update={
        "evidence": p.evidence * 2}), "twice"),
    "added concept that no quote names": ("add_unit", _c(title="Weak signal"),
                                          "holds the title"),
    "added concept named in part of a word": ("add_unit", _c(title="trong signal"),
                                              "holds the title"),
    "added concept in other words": ("add_unit", _c(body="A strong signal."),
                                     "the definition must be one of the quotes"),
    "added concept with a part of the quote": (
        "add_unit", lambda p, s: p.model_copy(update={
            "change": p.change | {"body": p.change["body"][:-1]}}),
        "the definition must be one of the quotes"),
    "alias in part of a word": ("add_alias", _c(label="a stron"), "holds the label"),
    "alias that it has": ("add_alias", _c(label="blanketing"), "already has the label"),
    "owner with an escape": ("review", _c(owner="Radio \x1b[2Jdesk"), "change.owner"),
    "owner with an override": ("review", _c(owner="Radio \u202edesk"), "change.owner"),
    "owner with a zero-width space": ("review", _c(owner="Radio\u200bdesk"), "change.owner"),
    "added concept with a zero-width space": ("add_unit", _c(title="Strong\u200b signal"),
                                              "title must be one line"),
    "added unit of two documents": ("add_unit", lambda p, s: p.model_copy(update={
        "evidence": [*p.evidence, span_of(s, cx.DOC_NEW, "open promptly")]}),
        "the document itself"),
}


@pytest.mark.parametrize("bad", BAD_PROPOSALS)
def test_invalid_proposal_is_refused_and_writes_nothing(bad, valid, path):
    kind, change, message = BAD_PROPOSALS[bad]
    p = change(valid[kind], Store.open(path))
    if bad == "alias of a rule card":
        p = p.model_copy(update={"target": valid["retire"].target})
    ann = caller_of(path, ANN)
    said = refusal(validate, path, ann, p)
    assert re.search(message, said), said
    assert refusal(propose, path, ann, p) == said == escaped(said)


@pytest.mark.parametrize("label", ["", " ", "-", "«…»", "strong\nsignal", "strong signal\n",
                                   "strong\u2028signal", "strong\rsignal", "a" * 121,
                                   " strong signal", "strong signal ", "strong\u200bsignal",
                                   "\u202estrong signal", "strong\x1bsignal", "strong\tsignal"])
def test_labels_empty_punctuation_newline_and_too_long_are_refused(label, valid, path):
    p = valid["add_alias"].model_copy(update={"change": {"label": label}})
    said = refusal(propose, path, caller_of(path, ANN), p)
    assert "one line of 1 to 120 characters with a letter or digit" in said


def test_an_alias_of_120_characters_or_from_an_older_version_is_taken(valid, path):
    store, p = Store.open(path), valid["add_alias"]
    quote = store.text(cx.DEFINITIONS[0][0].doc_id)
    at = quote.index("Blanketing means")
    long = quote[at - 50:at + 70].replace("\n", " ")
    old = cm.Span(doc_id=cx.DEFINITIONS[0][0].doc_id, start=at, end=at + 77,
                  quote=quote[at:at + 77])
    ann = caller_of(path, ANN)
    propose(path, ann, p.model_copy(update={"evidence": [old]}))
    assert len(long) == 120
    said = refusal(validate, path, ann, p.model_copy(update={"change": {"label": long}}))
    assert "holds the label" in said            # not its length


def test_a_label_that_the_concept_has_is_refused_however_it_is_spaced(valid, path):
    store, p = Store.open(path), valid["add_alias"]
    ctx = load_audit_ctx(path, docs=None, as_of=DAY)
    unit = next(u for u in ctx.units if u.type == "concept" and " " in u.body["pref_label"])
    name = unit.body["pref_label"]
    for label in (name.upper(), name.replace(" ", "  ")):
        q = p.model_copy(update={"target": {"unit_id": unit.unit_id}, "change": {"label": label},
                                 "evidence": [span_of(store, unit.doc_id, name)]})
        assert "already has the label" in refusal(propose, path, caller_of(path, ANN), q)


def _repeated_provisions(path: Path) -> Store:
    """A store of one document with two paragraphs (a) of § 117.901, and (b) between them."""
    date = uf.ECFR_NEW
    raw = uf.ECFR_117_UNITS
    old = b"<P>(c) The owner of the Harbor Avenue Bridge"
    assert raw.count(old) == 1
    docs = [tf._doc(raw.replace(old, old.replace(b"(c)", b"(a)")), "xml", date,
                    ecfr_url(33, "117", date))]
    store = uf.make_units_store(path, docs)
    uf.promote_units(path)
    return store


@pytest.mark.parametrize("quote,fits", [
    ("shall open on signal.", True), ("shall post the notice requirement", True),
    ("if at least 24 hours notice is given", False), ("at Bristol, shall open", True),
    ("shall open on signal.\n(b) From November 1", False)])
def test_a_provision_that_stands_twice_is_quoted_from_one_of_its_places(quote, fits, tmp_path):
    path = tmp_path / "gov"
    store = _repeated_provisions(path)
    ids = [p.provision_id for p in provisions(store, store.doc_ids()[0])]
    at = ids.index("33 CFR 117.901(a)")
    assert ids[at:at + 3] == ["33 CFR 117.901(a)", "33 CFR 117.901(b)", "33 CFR 117.901(a)"]
    sync(path)
    ctx = load_audit_ctx(path, docs=None, as_of=DAY)
    dead, = CHECKS["dead_reference"](ctx)
    p = proposal("resolve_ref", {k: dead.subject[k] for k in TARGET["resolve_ref"]},
                 {"resolved_ref": "33 CFR 117.901(a)"},
                 [span_of(store, store.doc_ids()[0], quote)])
    if fits:
        validate(path, caller_of(path, ANN), p)
    else:
        said = refusal(propose, path, caller_of(path, ANN), p)
        assert "must be quoted from 33 CFR 117.901(a)" in said
    # the section holds all three
    validate(path, caller_of(path, ANN), p.model_copy(update={
        "change": {"resolved_ref": "33 CFR 117.901"}}))


@pytest.mark.parametrize("invisible", [
    "\u034f", "\u115f", "\u1160", "\u17b4", "\u17b5", "\u2800", "\u3164", "\uffa0", "\ue000"])
def test_letters_that_do_not_show_are_refused(invisible, valid, path):
    ann = caller_of(path, ANN)
    for kind, key, why in (("review", "owner", "change.owner"),
                           ("add_alias", "label", "label must be one line"),
                           ("add_unit", "title", "title must be one line")):
        p = valid[kind]
        for text in (f"Strong{invisible} signal", invisible):
            q = p.model_copy(update={"change": p.change | {key: text}})
            assert why in refusal(propose, path, ann, q)


def test_a_stored_proposal_reads_the_same_with_every_version_of_unicode(valid, path, capsys):
    """Python versions know other characters: one that is not assigned in the older is a letter in
    the newer (U+2EBF0), or of another category. That damages no file, and is not refused."""
    p = valid["review"]
    for ch in ("\U0002ebf0", "\u0378"):
        q = p.model_copy(update={"change": p.change | {"owner": f"Radio {ch}"}})
        assert propose(path, caller_of(path, ANN), q) == cm.proposal_id(q)
    old = stored(path, p.model_copy(update={"change": p.change | {"owner": "Radio\u200b\x1b"}}))
    assert len(statuses(path)) == 3 and old in statuses(path, ANN)
    assert "owner: Radio\\u200b\\x1b" in curate(capsys, path, "list")[1]


def test_a_label_is_found_where_the_text_breaks_the_line(valid, path):
    store, ann = Store.open(path), caller_of(path, ANN)
    doc = valid["add_unit"].target["doc_id"]
    quote = span_of(store, doc, "near a transmitter.\nCommunity of license")
    alias, unit = (valid[k].model_copy(update={"evidence": [quote], "change": change})
                   for k, change in (
        ("add_alias", {"label": "transmitter.  community"}),
        ("add_unit", {"type": "concept", "title": "transmitter. Community",
                      "body": quote.quote})))
    validate(path, ann, alias)
    validate(path, ann, unit)
    for label in ("transmitter.community", "trans mitter"):
        said = refusal(validate, path, ann, alias.model_copy(update={"change": {"label": label}}))
        assert "holds the label" in said


def test_same_content_from_another_proposer_returns_the_open_id(valid, path):
    ann, bob = caller_of(path, ANN), caller_of(path, BOB)
    p = valid["confirm_field"]
    pid = propose(path, ann, p)
    again = by(p, BOB, proposed_at="2026-12-28T11:00:00Z", reason="me too")
    assert propose(path, bob, again) == pid
    two = valid["add_unit"]
    store = Store.open(path)
    two = two.model_copy(update={"evidence": [
        *two.evidence, span_of(store, two.evidence[0].doc_id, "strong signal")]})
    first = propose(path, ann, two)
    turned = by(two, BOB, evidence=two.evidence[::-1])
    assert propose(path, bob, turned) == first          # the order of the quotes says nothing
    assert set(statuses(path)) == {pid, first}
    decide(path, caller_of(path, STEWARD), pid, "reject", "no", NOW)
    new = propose(path, bob, again)                     # it is open no more
    assert new == cm.proposal_id(again) != pid
    assert "already" in refusal(propose, path, ann, p)  # the very same record was rejected


def test_an_identical_proposal_that_the_proposer_cannot_see_is_not_told(valid, path, monkeypatch):
    first = propose(path, caller_of(path, ANN), valid["retire"])
    monkeypatch.setattr(cv.View, "shows", lambda self, p: p.proposer != ANN)
    again = by(valid["retire"], BOB)
    assert propose(path, caller_of(path, BOB), again) == cm.proposal_id(again) != first


def test_an_ingest_before_the_proposal_is_written_is_refused(valid, path, monkeypatch):
    caller, real = caller_of(path, ANN), cp.all_entries

    def read(store_path):
        got = real(store_path)
        ta._ingest(path)
        return got

    monkeypatch.setattr(cp, "all_entries", read)
    with pytest.raises(acl.AclDenied) as e:
        propose(path, caller, valid["retire"])
    assert e.value.code == "F2" and not list((path / "curation").glob("proposals/*"))


def test_what_a_proposal_answers(valid, path, full_copy):
    """An id of the proposer's own audit is held to it: the kind must settle the finding. Any
    other is recorded as it is; a gap has an id of its own."""
    ann, waive = caller_of(path, ANN), valid["waive"]
    ref = valid["resolve_ref"].model_copy(update={"answers": waive.answers})
    assert propose(path, ann, ref) == cm.proposal_id(ref)
    end = valid["set_end"].model_copy(update={"answers": waive.answers})
    assert "set_end does not settle" in refusal(propose, path, ann, end)
    gap = end.model_copy(update={"answers": "0" * 64})
    assert propose(path, ann, gap) == cm.proposal_id(gap)
    # the finding is about documents that a reader of the proposal need not see
    research = full_copy("research")
    sync(research)
    f = next(f for f in findings(research, None) if f.check == "duplicate_unit")
    unit = f.subject["unit_ids"][0]
    p = proposal("retire", {"unit_id": unit}, {}, reason="twice", answers=f.finding_id)
    said = refusal(propose, research, caller_of(research, ANN), p)
    assert "leave out what it answers" in said
    propose(research, caller_of(research, ANN), p.model_copy(update={"answers": None}))


def test_a_retirement_answers_an_overlap_of_two_versions(valid, path):
    """The other version has the same readers (P14)."""
    cf.plant(path, "version_overlap", 1, ta.SEED)
    f = next(f for f in findings(path, None) if f.check == "version_overlap")
    assert len({s.doc_id for s in f.evidence}) == 2
    p = proposal("retire", {"unit_id": f.subject["unit_ids"][0]}, {}, reason="the old one",
                 answers=f.finding_id)
    assert propose(path, caller_of(path, ANN), p) == cm.proposal_id(p)


def test_a_set_in_force_without_its_base_is_refused(valid, path):
    """As every reader refuses it: which units the set was applied to is not known."""
    store, old = Store.open(path), serving(path)
    cx.apply(store, old, cx.curate(store, old, cx.DOC_OPEN, "2026-06-01"))
    (path / "curation" / "base.json").unlink()
    with pytest.raises(StoreError) as e:
        serving(path, store.snapshot_id)
    p = valid["retire"]
    assert refusal(propose, path, caller_of(path, STEWARD), by(p, STEWARD)) == str(e.value)
    assert refusal(propose, path, caller_of(path, ANN), p) == cp.REFUSED


def test_a_proposal_is_checked_against_the_base_of_the_decisions_in_force(valid, path):
    """A set is always applied to the base: what an applied decision changed does not stop another
    proposal on it."""
    pid = cm.proposal_id(valid["set_end"])
    ta.put_in_force(path, [valid["set_end"]])
    p = by(valid["set_end"], BOB, change={"valid_to": "2026-05-01"})
    again = propose(path, caller_of(path, BOB), p)
    before, after = before_after(path, p)
    assert "no known end" in before and "2026-05-01" in after
    assert statuses(path) == {pid: "approved", again: "open"}


# -- who proposes and decides (N1) -----------------------------------------------------------------

def test_the_operator_lists_and_shows_but_does_not_propose_or_decide(valid, path, capsys):
    p = valid["retire"]
    operator = caller_of(path, None)
    assert "--as" in refusal(propose, path, operator, p)
    pid = propose(path, caller_of(path, ANN), p)
    assert "--as" in refusal(decide, path, operator, pid, "approve", "", NOW)
    assert statuses(path) == {pid: "open"}
    assert curate(capsys, path, "show", pid)[0] == 0
    args = ["--target", json.dumps(p.target), "--reason", "x"]
    code, out, err = curate(capsys, path, "propose", "retire", *args)
    assert (code, out) == (2, "") and "--as" in err
    code, out, err = curate(capsys, path, "approve", pid, "--note", "x")
    assert (code, out) == (2, "") and "--as" in err


def not_a_steward(who: str) -> str:
    """The one refusal of who is no steward: how one is named, and nothing that is in the store."""
    return (f"{who} is not a steward of this store. The operator names the stewards by hand in "
            f"<store>/curation/stewards.json, in this form: "
            f'{{"stewards": ["user:<id>"], "allow_self_approval": true}}')


def test_who_gives_no_name_is_asked_for_it(path):
    said = refusal(cd.require_steward, path, caller_of(path, None))
    assert "give your name with --as" in said and "None" not in said


@pytest.mark.parametrize("words", [(), ("approve",), ("apply",)])
def test_the_help_says_how_one_becomes_a_steward(words, capsys):
    with pytest.raises(SystemExit):
        cli.main(["curate", *words, "--help"])
    text = " ".join(capsys.readouterr().out.split())
    if words:
        assert "`adr curate --help` says how one becomes a steward" in text
        return
    for said in ("<store>/curation/stewards.json", '{"stewards": ["user:<id>"], '
                 '"allow_self_approval": true}', "config/acl/directory.json", "`adr acl sync`",
                 "questions of every caller"):
        assert said in text


@pytest.mark.parametrize("action", ["approve", "reject", "withdraw"])
def test_agent_and_unlisted_callers_cannot_decide(action, valid, path):
    pid = propose(path, caller_of(path, ANN), valid["retire"])
    if action == "withdraw":
        decide(path, caller_of(path, STEWARD), pid, "approve", "", NOW)
    all_, at = caller_of(path, STEWARD).docs, Store.open(path).snapshot_id
    for who in (ANN, BOB, "agent:bot", "system:suggest"):
        for steward in (False, True):       # whatever the caller claims
            said = refusal(decide, path, Caller(who, all_, steward, at), pid, action, "", NOW)
            assert said == not_a_steward(who)
            # and is told so whether or not there is such a proposal
            assert refusal(decide, path, Caller(who, all_, steward, at), "0" * 64, action, "",
                           NOW) == said
    (path / "curation" / "stewards.json").write_text('{"stewards": ["agent:bot"]}')
    before = tree(path)
    with pytest.raises(StoreError):
        decide(path, Caller("agent:bot", all_, True, at), pid, action, "", NOW)
    assert tree(path) == before


def test_self_approval_is_refused_then_marked_when_allowed(valid, path, capsys):
    set_stewards(path, STEWARD, ANN)
    ann, p = caller_of(path, ANN), valid["retire"]
    pid = propose(path, ann, p)
    said = refusal(decide, path, ann, pid, "approve", "", NOW)
    assert "own proposal" in said and "another steward" in said
    assert '"allow_self_approval": true' in said and "<store>/curation/stewards.json" in said
    other = propose(path, ann, valid["review"])
    assert not decide(path, ann, other, "reject", "mine", NOW).self_approved
    (path / "curation" / "stewards.json").write_text(json.dumps(
        {"stewards": [STEWARD, ANN], "allow_self_approval": True}))
    d = decide(path, ann, pid, "approve", "alone here", NOW)
    assert d == cm.Decision(proposal_id=pid, action="approve", steward=ANN, note="alone here",
                            decided_at="2026-12-28T12:30:00Z", self_approved=True)
    assert log_of(path).read_bytes().endswith(cm.canonical(d))
    assert "self-approved" in curate(capsys, path, "show", pid)[1]
    third = propose(path, ann, valid["confirm_field"])
    assert not decide(path, caller_of(path, STEWARD), third, "approve", "", NOW).self_approved


@pytest.mark.parametrize("now,why", [
    ({"stewards": [ANN], "allow_self_approval": True}, "not a steward"),
    ({"stewards": [STEWARD, ANN], "allow_self_approval": False}, "own proposal")])
def test_the_stewards_are_read_again_under_the_lock(now, why, valid, path, monkeypatch):
    """The list may change while a decision waits for another."""
    file = path / "curation" / "stewards.json"
    file.write_text(json.dumps({"stewards": [STEWARD, ANN], "allow_self_approval": True}))
    pid = propose(path, caller_of(path, STEWARD), by(valid["retire"], STEWARD))
    real = cd.writing

    @contextmanager
    def waits(*args):
        with real(*args):
            file.write_text(json.dumps(now))
            yield

    monkeypatch.setattr(cd, "writing", waits)
    with pytest.raises(CurationError, match=why):
        decide(path, caller_of(path, STEWARD), pid, "approve", "", NOW)
    assert not log_of(path).exists()


# -- decisions -------------------------------------------------------------------------------------

def test_only_the_transitions_of_the_spec_are_made(valid, path):
    steward = caller_of(path, STEWARD)

    def after(done: list[str], kind: str) -> str:
        pid = propose(path, caller_of(path, ANN), valid[kind])
        for action in done:
            decide(path, steward, pid, action, "", NOW)
        return pid

    for kind, done, status, next_ in (
            ("retire", [], "open", {"approve", "reject"}),
            ("review", ["reject"], "rejected", set()),
            ("set_end", ["approve"], "approved", {"withdraw"}),
            ("add_unit", ["approve", "withdraw"], "withdrawn", set())):
        pid = after(done, kind)
        assert statuses(path)[pid] == status
        for action in {"approve", "reject", "withdraw"} - next_:
            said = refusal(decide, path, steward, pid, action, "", NOW)
            assert status in said
    entry = next(e for e in entries(path, steward) if e.status == "withdrawn")
    assert [d.action for d in entry.decisions] == ["approve", "withdraw"]


CONFLICTS = [("retire", k) for k in UNIT_KINDS] + [(k, "retire") for k in UNIT_KINDS[:2]] + [
    (k, k) for k in ("waive", "set_end", "resolve_ref", "add_alias", "confirm_field", "review",
                     "add_unit")]


@pytest.mark.parametrize("first,second", CONFLICTS)
def test_conflicting_approval_is_refused_until_the_first_is_withdrawn(first, second, valid, path):
    a, b = valid[first], by(valid[second], BOB, reason="another")
    if {"retire"} & {first, second}:
        unit = (b if first == "retire" else a).target
        a = a.model_copy(update={"target": unit if first == "retire" else a.target})
        b = b.model_copy(update={"target": unit if second == "retire" else b.target})
        a, b = (p.model_copy(update={"target": {"unit_id": p.target["unit_id"]}})
                if p.kind == "retire" else p for p in (a, b))
    else:
        change = {"waive": {"reason": "accepted"}, "set_end": {"valid_to": "2026-07-01"},
                  "resolve_ref": {}, "add_alias": {"label": "strong SIGNAL"},
                  "confirm_field": {"verdict": "null"}, "review": {"owner": "Another desk"},
                  "add_unit": {"title": "strong signal", "body": "a strong signal"}}[second]
        b = b.model_copy(update={"change": b.change | change})
        if second == "add_unit":
            b = b.model_copy(update={"evidence": [
                span_of(Store.open(path), b.target["doc_id"], "a strong signal")]})
        if second == "resolve_ref":
            b = b.model_copy(update={"evidence": [span_of(Store.open(path), cx.DOC_NEW,
                                                          "open promptly and fully")]})
    steward = caller_of(path, STEWARD)
    one = approve(path, a)
    two = propose(path, caller_of(path, BOB), b)
    said = refusal(decide, path, steward, two, "approve", "", NOW)
    assert one[:12] in said and "withdraw" in said
    decide(path, steward, one, "withdraw", "", NOW)
    decide(path, steward, two, "approve", "", NOW)
    assert statuses(path) == {one: "withdrawn", two: "approved"}


def test_changes_of_different_fields_are_no_conflict(valid, path):
    alias, review = valid["add_alias"], valid["review"]
    for p in (alias, alias.model_copy(update={"change": {"label": "signal"}}), review,
              review.model_copy(update={"change": {"owner": None, "reviewed_at": None,
                                                   "review_due": "2027-12-01"}}),
              valid["confirm_field"], valid["set_end"], valid["add_unit"]):
        approve(path, p)
    assert set(statuses(path).values()) == {"approved"}


def test_deciding_moves_no_head(valid, path, capsys):
    before = tree(path)
    for kind, p in valid.items():
        if kind not in ("retire", "resolve_ref"):
            approve(path, p)
    pid = next(iter(statuses(path)))
    code, out, _ = curate(capsys, path, "withdraw", pid[:8], "--as", STEWARD, "--note", "no")
    assert code == 0 and "adr curate apply" in out
    after = tree(path)
    changed = {n for n in after if before.get(n) != after[n]}
    assert set(before) <= set(after) and not (path / "curation" / "HEAD").exists()
    assert changed == {"curation/decisions.jsonl", "curation/decisions.lock",
                       *(f"curation/proposals/{i}.json" for i in statuses(path))}


def test_the_approved_set_is_the_same_whatever_the_order_of_the_log(valid, path):
    assert approved_set(path) == cm.DecisionSet(format_version="0.1", proposals=[])
    kept = [approve(path, valid[k]) for k in ("retire", "set_end", "confirm_field")]
    gone = approve(path, valid["add_unit"])
    decide(path, caller_of(path, STEWARD), gone, "withdraw", "", NOW)
    rejected = propose(path, caller_of(path, ANN), valid["resolve_ref"])
    decide(path, caller_of(path, STEWARD), rejected, "reject", "", NOW)
    s = approved_set(path)
    assert [cm.proposal_id(p) for p in s.proposals] == sorted(kept)
    lines = log_of(path).read_bytes().splitlines(keepends=True)
    assert len(lines) == 6
    log_of(path).write_bytes(b"".join([*lines[3:], *lines[2::-1]]))
    assert cm.canonical(approved_set(path)) == cm.canonical(s)
    # but a withdrawal before its approval is no log that a steward wrote
    log_of(path).write_bytes(b"".join([lines[4], *lines[:4], lines[5]]))
    with pytest.raises(StoreError, match=r"decisions\.jsonl:1: .*open"):
        approved_set(path)


@pytest.mark.parametrize("torn", [b'{"action":"appr', b"\0" * 40, "whole", b"{"])
def test_a_torn_last_line_is_ignored_and_repaired_by_the_next_decision(torn, valid, path):
    pid = approve(path, valid["retire"])
    other = propose(path, caller_of(path, ANN), valid["set_end"])
    whole = log_of(path).read_bytes()
    line = cm.canonical(cm.Decision(proposal_id=other, action="reject", steward=STEWARD, note="",
                                    decided_at=AT, self_approved=False))
    log_of(path).write_bytes(whole + (line[:-1] if torn == "whole" else torn))
    before = tree(path)
    assert statuses(path) == {pid: "approved", other: "open"}
    assert len(approved_set(path).proposals) == 1 and tree(path) == before
    d = decide(path, caller_of(path, STEWARD), other, "approve", "", NOW)
    assert log_of(path).read_bytes() == whole + cm.canonical(d)


@pytest.mark.parametrize("damage", [
    b"{\n", b"\n", b"\xff\n", b'{"action": "approve"}\n', b"[" * 100_000 + b"\n", "padded",
    "unknown proposal", "twice", "extra"])
def test_any_other_damage_of_the_log_is_refused_with_its_line(damage, valid, path, capsys):
    pid = approve(path, valid["retire"])
    first = log_of(path).read_bytes()
    other = propose(path, caller_of(path, ANN), valid["set_end"])
    line = first.replace(pid.encode(), other.encode())      # but for its form, a good decision
    data = {"padded": line.replace(b":", b": ", 1),
            "unknown proposal": first.replace(pid.encode(), b"0" * 64), "twice": first,
            "extra": line.replace(b'{"', b'{"a":1,"', 1)}.get(damage, damage)
    log_of(path).write_bytes(first + data + first)
    said = refusal(decide, path, caller_of(path, STEWARD), other, "approve", "", NOW)
    assert "decisions.jsonl:2: " in said
    with pytest.raises(StoreError, match=r"decisions\.jsonl:2: "):
        approved_set(path)
    code, out, err = curate(capsys, path, "list")
    assert (code, out) == (2, "") and "decisions.jsonl:2: " in err
    # who is no steward gets one refusal for every damage
    code, out, err = curate(capsys, path, "list", "--as", ANN)
    assert (code, out, err) == (2, "", f"error: {cp.REFUSED}\n")


def _decide_in_process(args) -> str:
    path, who, pid, action = args
    try:
        decide(path, caller_of(path, who), pid, action, "", NOW)
        return "done"
    except CurationError as e:
        return str(e)


def test_two_stewards_at_once_make_one_transition(valid, path):
    """Each reads the log only after the other has written it: one approval of a proposal, and one
    of two that conflict."""
    others = [f"user:acme-{k}" for k in range(1, 6)]
    set_stewards(path, STEWARD, *others)
    one = propose(path, caller_of(path, ANN), valid["set_end"])
    two = propose(path, caller_of(path, ANN), valid["set_end"].model_copy(update={
        "change": {"valid_to": "2026-07-01"}}))
    with multiprocessing.get_context("spawn").Pool(4) as pool:
        said = pool.map(_decide_in_process, [(path, who, pid, "approve")
                                             for who in others for pid in (one, two)], 1)
    assert said.count("done") == 1
    assert sorted(statuses(path).values()) == ["approved", "open"]
    assert len(log_of(path).read_bytes().splitlines()) == 1


def test_a_decision_that_cannot_be_written_leaves_the_log_as_it_was(valid, path, monkeypatch):
    approve(path, valid["retire"])
    pid = propose(path, caller_of(path, ANN), valid["set_end"])
    before = log_of(path).read_bytes()
    real = cd.os.write
    monkeypatch.setattr(cd.os, "write", lambda fd, data: real(fd, data[:20]))
    said = refusal(decide, path, caller_of(path, STEWARD), pid, "approve", "", NOW)
    assert "could not be written" in said and log_of(path).read_bytes() == before


def test_approval_checks_the_proposal_again(valid, path, monkeypatch):
    """A reference that is dead no more when the steward decides needs no waiver."""
    p = valid["waive"]
    pid = propose(path, caller_of(path, ANN), p)
    end = propose(path, caller_of(path, ANN), valid["set_end"])
    real, steward = cv.load_audit_ctx, caller_of(path, STEWARD)

    def load(*args, **kw):
        ctx = real(*args, **kw)
        ctx.units = [u.model_copy(update={"body": u.body | {"cross_refs": [
            x | {"resolution": "resolved"} for x in u.body["cross_refs"]]}})
            if u.type == "rule_card" else u for u in ctx.units]
        return ctx

    monkeypatch.setattr(cv, "load_audit_ctx", load)
    assert "no finding" in refusal(decide, path, steward, pid, "approve", "", NOW)
    decide(path, steward, pid, "reject", "gone", NOW)
    decide(path, steward, end, "approve", "", NOW)


# -- files -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("damage", ["changed", "not JSON", "another shape", "not canonical",
                                    "a directory", "target of another kind"])
@pytest.mark.parametrize("who", [ANN, STEWARD])
def test_a_proposal_file_is_read_by_its_hash(who, damage, valid, path, capsys):
    """The operator is told which file it is. Its name is the id of a proposal, which anyone else,
    a steward too, may not see."""
    pid = approve(path, valid["retire"])
    file = path / "curation" / "proposals" / f"{pid}.json"
    data = file.read_bytes()

    def put(new: bytes) -> Path:
        out = file.with_name(f"{hashlib.sha256(new).hexdigest()}.json")
        out.write_bytes(new)
        return out

    if damage == "changed":
        file.write_bytes(data.replace(b"said twice", b"said again"))
    elif damage == "a directory":
        file.unlink()
        file.mkdir()
    else:
        file = put({"not JSON": b"{", "another shape": b"{}\n",
                    "not canonical": data.replace(b'":', b'": '),
                    "target of another kind": data.replace(b'"unit_id"', b'"doc_id"')}[damage])
    for fn in (lambda: approved_set(path), lambda: entries(path, caller_of(path, None))):
        with pytest.raises(StoreError, match=file.name[:12]):
            fn()
    assert file.name in curate(capsys, path, "list")[2]
    code, out, err = curate(capsys, path, "list", "--as", who)
    assert (code, out, err) == (2, "", f"error: {cp.REFUSED}\n")


def test_other_files_beside_the_proposals_are_left_alone(valid, path):
    pid = propose(path, caller_of(path, ANN), valid["retire"])
    for name in (f".{pid}.json.1.2.tmp", "notes.txt"):
        (path / "curation" / "proposals" / name).write_text("{")
    assert statuses(path) == {pid: "open"}


# -- what a caller cannot see (S1) -----------------------------------------------------------------

def swapped(p: cm.Proposal, hidden: str) -> tuple[cm.Proposal, str]:
    """`p` about a document that no store holds in place of `hidden`, and that document."""
    absent = hashlib.sha256(hidden.encode()).hexdigest()
    text = p.model_dump_json().replace(hidden, absent).replace(hidden[:16], absent[:16])
    return cm.Proposal.model_validate_json(text), absent


def docs_of(p: cm.Proposal, store: Store) -> set[str]:
    named = p.model_dump_json()
    return {d for d in store.doc_ids() if d in named or d[:16] in named}


@pytest.mark.parametrize("kind", KINDS)
def test_proposal_on_a_hidden_target_reads_as_unknown_id(kind, valid, gov_store_copy, capsys):
    path, p, store = gov_store_copy, valid[kind], Store.open(gov_store_copy)
    hidden, = docs_of(p, store)
    chain = next((c for c in acl.chains(store).values() if hidden in c), (hidden,))
    sync(path, chain)
    set_stewards(path, STEWARD)
    ann = caller_of(path, ANN)
    other, absent = swapped(p, hidden)
    if kind == "waive":         # its finding is hidden, and so is the document of its evidence
        other = other.model_copy(update={"target": p.target | {"finding_id": "0" * 64},
                                         "answers": "0" * 64})
        for q, r in ((p, other), (p.model_copy(update={"evidence": []}),
                                  other.model_copy(update={"evidence": []}))):
            said = refusal(propose, path, ann, q)
            assert said.replace(hidden, absent).replace(
                p.target["finding_id"], "0" * 64) == refusal(propose, path, ann, r)
        assert "no finding" in said
    else:
        said = refusal(propose, path, ann, p)
        assert re.search("there is no (unit|document) ", said)
        assert said.replace(hidden, absent).replace(hidden[:16], absent[:16]) == refusal(
            propose, path, ann, other)
    # and the proposal of one who sees it is not there for the others
    pid = propose(path, caller_of(path, STEWARD), by(p, STEWARD))
    assert entries(path, ann) == [] and list(statuses(path, STEWARD)) == [pid]
    assert refusal(propose, path, ann, p) == refusal(propose, path, ann, p)
    absent_ = curate(capsys, path, "show", "0" * 64, "--as", ANN)
    for id_ in (pid, pid[:8]):
        code, out, err = curate(capsys, path, "show", id_, "--as", ANN)
        assert (code, out, err.replace(id_, "0" * 64)) == absent_ and code == 2
    assert curate(capsys, path, "list", "--as", ANN) == (0, "", "")
    assert curate(capsys, path, "list", "--json", "--as", ANN) == (0, "[]\n", "")


def test_a_hidden_document_in_the_evidence_reads_as_absent(valid, gov_store_copy, capsys):
    path = gov_store_copy
    hidden = cx.TEMPORARY[0][0].doc_id
    sync(path, {hidden})
    ann, store = caller_of(path, ANN), Store.open(path)
    p = valid["set_end"].model_copy(update={"evidence": [span_of(store, hidden, _OTHER)]})
    other, absent = swapped(p, hidden)
    assert refusal(propose, path, ann, p).replace(hidden, absent) == refusal(
        propose, path, ann, other)
    args = ["propose", "set_end", "--as", ANN, "--target", json.dumps(p.target), "--change",
            json.dumps(p.change), "--evidence"]
    for id_, no in ((hidden, absent), (hidden[:12], absent[:12])):
        code, out, err = curate(capsys, path, *args, f"{id_}:0:20")
        assert (code, out) == (2, "") and f"there is no document {id_}" in err
        assert curate(capsys, path, *args, f"{no}:0:20") == (2, "", err.replace(id_, no))


def test_a_steward_decides_only_on_what_they_see(valid, gov_store_copy):
    path = gov_store_copy
    sync(path, {cx.DOC_OPEN})
    set_stewards(path, STEWARD, LIMITED)
    pid = propose(path, caller_of(path, STEWARD), by(valid["set_end"], STEWARD))
    limited = caller_of(path, LIMITED)
    assert limited.steward
    absent = refusal(decide, path, limited, "0" * 64, "reject", "", NOW)
    assert refusal(decide, path, limited, pid, "reject", "", NOW) == absent.replace("0" * 64, pid)
    assert entries(path, limited) == []


def test_an_ambiguity_with_a_hidden_proposal_does_not_show(valid, gov_store_copy, capsys):
    path = gov_store_copy
    sync(path, {cx.DOC_OPEN})
    steward, ann = caller_of(path, STEWARD), caller_of(path, ANN)

    # two proposals whose ids begin alike, one of them on the hidden document
    def ids(p: cm.Proposal):
        for n in range(3000):
            q = p.model_copy(update={"reason": f"r{n}"})
            yield cm.proposal_id(q), q

    mine = {i[:4]: q for i, q in ids(valid["retire"])}
    start, q = next((i[:4], q) for i, q in ids(by(valid["set_end"], STEWARD)) if i[:4] in mine)
    pid, other = propose(path, ann, mine[start]), propose(path, steward, q)
    assert pid[:4] == other[:4] == start
    with pytest.MonkeyPatch.context() as m:
        m.setattr(cp, "MIN_PREFIX", 4)
        code, out, _ = curate(capsys, path, "show", start, "--as", ANN)
        assert code == 0 and pid in out
        code, out, err = curate(capsys, path, "show", start)
        assert (code, out) == (2, "") and "2 proposals" in err


@pytest.mark.parametrize("prefix,why", [("", "at least 8"), ("abcdefg", "at least 8"),
                                        ("0" * 8, "no proposal"), ("*" * 8, "no proposal"),
                                        ("\x1b[31mxxxxx", "no proposal")])
def test_ids_are_given_by_a_prefix_of_8_or_more(prefix, why, valid, path, capsys):
    pid = propose(path, caller_of(path, ANN), valid["retire"])
    code, out, err = curate(capsys, path, "show", prefix, "--as", ANN)
    assert (code, out) == (2, "") and why in err and "\x1b" not in err
    for id_ in (pid, pid[:8], pid[:20]):
        assert pid in curate(capsys, path, "show", id_, "--as", ANN)[1]


def test_the_caller_of_a_smaller_store_sees_the_same(valid, full_copy, references, tmp_path,
                                                     capsys):
    """As `adr audit`: every command says what it says on a store of the caller's documents that
    holds only the proposals about them."""
    path, hidden = full_copy("gov"), ta.hidden_docs("gov", "irm")
    ref = cf.scratch_copy(references("gov", "irm"), tmp_path / "ref")
    seen = [p for p in valid.values() if not docs_of(p, Store.open(path)) & hidden]
    rest = [by(p, STEWARD) for p in valid.values() if p not in seen]
    assert len(seen) == len(rest) == 4
    for store_, more in ((path, rest), (ref, [])):
        sync(store_, hidden)
        set_stewards(store_, STEWARD, LIMITED)
        for p in (*seen, *more):
            propose(store_, caller_of(store_, p.proposer), p)
    for p in rest[:2]:
        pid = cm.proposal_id(p)
        decide(path, Caller(STEWARD, caller_of(path, STEWARD).docs, True,
                            Store.open(path).snapshot_id), pid, "reject", "", NOW)
    waive, retire = (cm.proposal_id(valid[k]) for k in ("waive", "retire"))
    for args in (["list"], ["list", "--json"], ["list", "--status", "rejected"],
                 *(["show", cm.proposal_id(p)] for p in valid.values()),
                 ["approve", waive, "--note", "x"], ["reject", retire[:9], "--note", "x"],
                 *(["withdraw", cm.proposal_id(p), "--note", "x"] for p in rest),
                 ["show", waive], ["list"]):
        a, b = ([re.sub(r"T[0-9:.]+Z", "", str(out)) for out in curate(
            capsys, s, *args, "--as", LIMITED)] for s in (path, ref))
        assert a == b, args
    assert set(statuses(path, LIMITED)) == {cm.proposal_id(p) for p in seen}


# -- waivers ---------------------------------------------------------------------------------------

def findings(path: Path, who: str | None) -> list[cm.Finding]:
    c = caller_of(path, who)
    return ca.audit(path, docs=c.docs, steward=c.steward, snapshot=c.snapshot, as_of=DAY).findings


def waiver(f: cm.Finding, who: str = ANN, **more) -> cm.Proposal:
    return proposal("waive", {"finding_id": f.finding_id, "check": f.check},
                    {"reason": "accepted"}, f.evidence, proposer=who, **more)


def test_a_waiver_holds_the_evidence_of_each_view(full_copy, capsys):
    """The proposer sees two of the three documents of a finding and is told of no more; a steward
    who sees three is, and refuses it; one who sees two approves what they see."""
    path, hidden = full_copy("research"), ta.hidden_docs("research", "again")
    sync(path, hidden)
    set_stewards(path, STEWARD, LIMITED)
    mine = {f.finding_id: f for f in findings(path, ANN)}
    f = next(f for f in findings(path, STEWARD) if f.finding_id in mine
             and {s.doc_id for s in f.evidence} & hidden)
    less = mine[f.finding_id]
    assert 0 < len(less.evidence) < len(f.evidence)
    ann = caller_of(path, ANN)
    said = refusal(propose, path, ann, waiver(less).model_copy(update={
        "evidence": less.evidence[1:]}))
    assert "exactly the evidence" in said and not re.search("more|hidden|other|see", said)
    pid = propose(path, ann, waiver(less))
    steward = caller_of(path, STEWARD)
    said = refusal(decide, path, steward, pid, "approve", "", NOW)
    assert "does not hold all the evidence" in said
    assert next(iter(hidden))[:12] in said
    whole = propose(path, steward, waiver(f, STEWARD))
    assert set(statuses(path, ANN)) == {pid} and set(statuses(path)) == {pid, whole}
    # what others approved about documents they do not see is no conflict for them
    (path / "curation" / "stewards.json").write_text(json.dumps(
        {"stewards": [STEWARD, LIMITED], "allow_self_approval": True}))
    decide(path, steward, whole, "approve", "", NOW)
    code, out, err = curate(capsys, path, "approve", pid, "--note", "x", "--as", LIMITED)
    assert (code, err) == (0, "") and whole[:8] not in out
    assert len(approved_set(path).proposals) == 2


def stored(path: Path, p: cm.Proposal) -> str:
    """Put the file of `p` in the store, as another program or an older version might have."""
    pid = cm.proposal_id(p)
    file = path / "curation" / "proposals" / f"{pid}.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(cm.canonical(p))
    return pid


def conflict(path: Path, who: str | None) -> cm.Finding:
    f, = (f for f in findings(path, who) if f.check == "value_conflict")
    return f


def test_a_waiver_does_not_tell_of_a_document_that_it_does_not_quote(store_copy, capsys):
    """The finding names a document that none of its quotes is from. Who does not see that one
    must not learn from the waiver that it conflicts with theirs."""
    path = store_copy("drawbridge")
    a, b, c, _ = ta.unlocated_row(path)
    sync(path, {b, c})
    set_stewards(path, STEWARD)
    # as if only the first and the last had the draw
    _put_rows(path, BRIDGES, [r for r in _bridges(path) if r.doc_id != b])
    f = conflict(path, None)
    assert {s.doc_id for s in f.evidence} == {a} and a in caller_of(path, ANN).docs
    pid = stored(path, waiver(f, STEWARD))
    assert statuses(path, STEWARD) == statuses(path) == {pid: "open"}
    assert statuses(path, ANN) == {}
    code, out, err = curate(capsys, path, "show", pid, "--as", ANN)
    assert (code, out) == (2, "") and f"there is no proposal {pid}" in err


@pytest.mark.parametrize("who", [ANN, STEWARD, "system:suggest"])
def test_a_waiver_shows_to_who_has_the_finding_whoever_proposed_it(who, store_copy):
    """Its quotes are those of the reader's own finding: that the proposer's named a third document
    is not told, by the waiver or by its absence (ruling 19)."""
    path = store_copy("drawbridge")
    *_, c, _ = ta.unlocated_row(path)
    sync(path, {c})
    mine = conflict(path, ANN)
    pid = stored(path, waiver(mine, who))
    for reader in (ANN, BOB, STEWARD):
        assert statuses(path, reader) == {pid: "open"}
    assert propose(path, caller_of(path, BOB), waiver(mine, BOB)) == pid


def test_what_becomes_of_the_proposer_tells_a_reader_nothing(store_copy, tmp_path, capsys):
    """Two stores that differ in one row only, of a document that the reader does not see. What
    the reader gets is the same in both, whatever access the proposer has gained or lost."""
    full, less = store_copy("drawbridge"), tmp_path / "less"
    a, b, c, _ = ta.unlocated_row(full)
    less = cf.scratch_copy(full, less)
    _put_rows(less, BRIDGES, [r for r in _bridges(full) if r.doc_id != c])
    both = {ANN: ["group:acme/0", "group:globex/0"]}
    pid = None

    def reads(path: Path) -> list:
        reader = caller_of(path, BOB)
        assert c not in reader.docs and {a, b} <= reader.docs
        audit_ = ca.audit(path, docs=reader.docs, steward=False, snapshot=reader.snapshot,
                          as_of=DAY)
        said = [curate(capsys, path, *args, "--as", BOB) for args in (
            ["list"], ["list", "--json"], ["show", pid])]
        return [entries(path, reader), said, audit_]

    def step(name: str, *, waived: bool = False, **access) -> None:
        for path in (full, less):
            sync(path, {c}, **access)
        one, other = reads(full), reads(less)
        assert one == other, name
        assert [e.pid for e in one[0]] == [pid] and one[1][2][0] == 0, name
        assert (len(one[2].waived) == 1) == waived, name

    for path in (full, less):
        sync(path, {c})
        set_stewards(path, LIMITED)
        p = waiver(conflict(path, ANN))
        pid = propose(path, caller_of(path, ANN), p)
    step("P proposes")
    step("P gains access to C", users=both)
    assert len(conflict(full, ANN).subject["values"]) == 3
    step("P loses it")
    step("P leaves", users={ANN: None})
    for path in (full, less):
        decide(path, caller_of(path, LIMITED), pid, "approve", "", NOW)
        ta.put_in_force(path, approved_set(path).proposals)
    step("the waiver is in force", waived=True)
    step("P, back, gains access to C", waived=True, users=both)
    step("P leaves for good", waived=True, users={ANN: None})


def test_a_finding_that_names_a_document_without_a_quote_cannot_be_waived(store_copy):
    """For who sees that document; the others are told of no such thing (ruling 18)."""
    path = store_copy("drawbridge")
    *_, c, f = ta.unlocated_row(path)
    sync(path, {c})
    set_stewards(path, STEWARD, LIMITED)
    steward = caller_of(path, STEWARD)
    said = refusal(propose, path, steward, waiver(f, STEWARD))
    assert "cannot be waived" in said and f"no quote from {c}" in said
    # whatever evidence is given: another one would not help
    assert refusal(propose, path, steward, waiver(f, STEWARD).model_copy(update={
        "evidence": []})) == said
    pid = propose(path, caller_of(path, ANN), waiver(conflict(path, ANN)))
    assert refusal(decide, path, steward, pid, "approve", "", NOW) == said
    decide(path, caller_of(path, LIMITED), pid, "approve", "", NOW)
    assert statuses(path, STEWARD) == {pid: "approved"}


def test_only_a_value_conflict_names_documents_that_it_does_not_quote(audited_stores, full_copy):
    """What `waivers.PARTLY_QUOTED` says of the checks: who sees a waiver of one of the others is
    worked out from its quotes alone."""
    seen, gov = set(), full_copy("gov")
    for check in ("version_overlap", "definition_conflict", "stale_golden", "review_overdue"):
        cf.plant(gov, check, 1, ta.SEED)
    for path in (gov, full_copy("research"), audited_stores("bench").path):
        ctx = load_audit_ctx(path, docs=None, as_of=DAY,
                             golden=gov / cf.GOLDEN if path == gov else None)
        for wide in (False, True):
            for run in (f for c, f in CHECKS.items() if c not in ("value_conflict", "stale_part")):
                for f in run(replace(ctx, include_superseded=wide)):
                    assert not f.evidence or documents(f.subject, []) <= documents({}, f.evidence)
                    seen.add(f.check)
    # `value_conflict` is the one that quotes only in part, and `stale_part` names no document
    unseen = set(CHECKS) - {"value_conflict", "stale_part"} - seen
    assert not unseen, (
        f"no finding of {sorted(unseen)} was looked at: plant one here. When a finding of it can "
        f"name a document that it does not quote, put the check into `waivers.PARTLY_QUOTED` and "
        f"leave it out here, or its waivers tell readers of documents that they do not see")


def test_a_finding_without_evidence_gives_a_waiver_without(store_copy):
    path = store_copy("drawbridge")
    ctx = load_audit_ctx(path, docs=None, as_of=DAY)
    row = next(r for r in ctx.tables[BRIDGES] if ca.in_force(ctx.envelopes[r.doc_id], DAY))
    other = next(d for d in ctx.store.doc_ids() if d != row.doc_id
                 and ca.in_force(ctx.envelopes[d], DAY))
    _reject(path, BRIDGES, {"doc_id": other, "problems": ["duplicate key"], "key": {
        k: row.row[k] for k in load_contracts()[BRIDGES].key}})
    sync(path)
    set_stewards(path, STEWARD)
    f, = (f for f in findings(path, None) if f.check == "value_conflict")
    assert f.evidence == []
    ann, p = caller_of(path, ANN), waiver(f)
    quoted = p.model_copy(update={"evidence": [
        cm.Span(doc_id=row.doc_id, start=0, end=5, quote=ctx.store.text(row.doc_id)[:5])]})
    assert "exactly the evidence" in refusal(propose, path, ann, quoted)
    pid = propose(path, ann, p)
    decide(path, caller_of(path, STEWARD), pid, "approve", "", NOW)
    assert statuses(path, ANN) == {pid: "approved"}
    # it names no document: it is there for those who have the finding
    sync(path, {other})
    assert statuses(path, ANN) == {} and statuses(path, STEWARD) == {pid: "approved"}
    # also when it was decided on more documents than they see: it does not say so
    third = next(d for d in ctx.store.doc_ids() if d not in (row.doc_id, other)
                 and ca.in_force(ctx.envelopes[d], DAY))
    _reject(path, BRIDGES, {"doc_id": third, "problems": ["duplicate key"], "key": {
        k: row.row[k] for k in load_contracts()[BRIDGES].key}})
    sync(path, {third})
    wide = propose(path, caller_of(path, STEWARD), waiver(f, STEWARD))
    assert "value_conflict" in {f.check for f in findings(path, ANN)}
    assert statuses(path, ANN) == statuses(path, STEWARD) == {pid: "approved", wide: "open"}
    # for nobody else while no finding can be worked out: a refusal would tell of it
    ta._ingest(path)
    sync(path, {other})
    assert statuses(path, ANN) == {} == statuses(path, STEWARD)
    assert statuses(path) == {pid: "approved", wide: "open"}


@pytest.mark.parametrize("check,who,why", [
    ("stale_golden", ANN, "no finding"), ("stale_golden", STEWARD, None),
    ("stale_part", ANN, "no finding"), ("stale_part", STEWARD, "waive does not settle")])
def test_findings_for_stewards_are_absent_for_others(check, who, why, valid, path, monkeypatch):
    if check == "stale_golden":
        cf.plant(path, check, 3, ta.SEED)
        monkeypatch.setattr(ca.load_audit_ctx.__globals__["config"], "GOLDEN_ROOT", path)
        config = ca.load_audit_ctx.__globals__["config"].curation_config()
        monkeypatch.setattr(ca.load_audit_ctx.__globals__["config"], "curation_config",
                            lambda: config.model_copy(update={"golden": {"gov": cf.GOLDEN}}))
    else:
        cf.make_stale(path, ["graph-units"], ta.SEED)
    f = next(f for f in findings(path, STEWARD) if f.check == check)
    p = waiver(f, who)
    if why is None:
        pid = propose(path, caller_of(path, who), p)
        assert statuses(path, STEWARD) == {pid: "open"} and statuses(path, ANN) == {}
        return
    said = refusal(propose, path, caller_of(path, who), p)
    assert why in said
    if who == ANN:
        none = p.model_copy(update={"target": p.target | {"finding_id": "0" * 64}})
        assert refusal(propose, path, caller_of(path, who), none) == said.replace(
            f.finding_id, "0" * 64)


def test_a_finding_of_a_superseded_document_can_be_waived(path):
    r = ca.audit(path, docs=None, steward=True, snapshot=None, as_of=DAY, include_superseded=True)
    f = next(f for f in r.findings if f.check == "dead_reference"
             and f.subject["doc_id"] == cx.DOC_OLD)
    assert f.finding_id not in {g.finding_id for g in findings(path, None)}
    assert propose(path, caller_of(path, ANN), waiver(f)) == cm.proposal_id(waiver(f))


# -- stuck repairs ---------------------------------------------------------------------------------

def of_waiver(path: Path, quoted: bool) -> tuple[cm.Finding, list]:
    """Tables in use in which two documents have different values for one draw, or, unless `quoted`,
    in which a second row of one key was rejected: (their one finding, rows without it). The second
    document of the finding is hidden from all but `STEWARD`."""
    ctx = load_audit_ctx(path, docs=None, as_of=DAY)
    versions = {d for docs in acl.chains(ctx.store).values() for d in docs}
    a, b = [d for d in ctx.store.doc_ids() if d not in versions
            and ca.in_force(ctx.envelopes[d], DAY)][:2]
    one = row(a, "2026-01-01", notice_hours=2)
    _put_rows(path, BRIDGES, [one, *([row(b, "2026-02-01", notice_hours=4)] if quoted else [])])
    if not quoted:
        _reject(path, BRIDGES, {"doc_id": b, "problems": ["duplicate key"], "key": {
            k: one.row[k] for k in load_contracts()[BRIDGES].key}})
    sync(path, {b})
    set_stewards(path, STEWARD, LIMITED)
    f = conflict(path, None)
    assert bool(f.evidence) == quoted
    return f, [one]


def withdraw(path: Path, pid: str, who: str = STEWARD) -> cm.Decision:
    return decide(path, caller_of(path, who), pid, "withdraw", "gone", NOW)


def refused_as_unknown(path: Path, who: str, pid: str, action: str = "withdraw") -> None:
    """In the words for an id that does not exist, with nothing written, not even the lock."""
    args = caller_of(path, who), action, "gone", NOW
    said, absent = (refusal(lambda p, c, *rest, i=i: decide(p, c, i, *rest), path, *args)
                    for i in (pid, "0" * 64))
    assert said == absent.replace("0" * 64, pid) == f"there is no proposal {pid}"


@pytest.mark.parametrize("quoted", [False, True])
def test_a_waiver_shown_only_with_its_finding_is_stuck_once_that_is_gone(quoted, store_copy):
    path = store_copy("drawbridge")
    f, rows = of_waiver(path, quoted)
    (path / "curation" / "stewards.json").write_text(json.dumps(
        {"stewards": [STEWARD, LIMITED], "allow_self_approval": True}))
    pid = approve(path, waiver(f, STEWARD))
    assert statuses(path, STEWARD) == {pid: "approved"} and stuck(path) == []
    _put_rows(path, BRIDGES, rows)              # the tables are built again, without the fault
    assert statuses(path, STEWARD) == {} and statuses(path) == {pid: "approved"}
    assert stuck(path) == [Stuck(pid, "waive", "finding gone")]
    # by any steward, also one who never saw all its documents
    assert withdraw(path, pid, LIMITED).action == "withdraw"
    assert stuck(path) == [] and statuses(path) == {pid: "withdrawn"}
    refused_as_unknown(path, STEWARD, pid)      # once


def test_a_quoted_waiver_whose_finding_is_gone_is_not_stuck(valid, path):
    """It is shown by its quotes, and withdrawn as ever."""
    p = valid["waive"]
    p = p.model_copy(update={"target": p.target | {"finding_id": "0" * 64}})
    cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
    pid = cm.proposal_id(p)
    assert stuck(path) == [] and statuses(path, STEWARD) == {pid: "approved"}
    withdraw(path, pid[:8])


def test_only_what_is_approved_is_stuck(store_copy):
    path = store_copy("drawbridge")
    f, rows = of_waiver(path, False)
    pid = stored(path, waiver(f, STEWARD))
    _put_rows(path, BRIDGES, rows)
    assert statuses(path) == {pid: "open"} and stuck(path) == []
    for action in ("approve", "reject", "withdraw"):
        refused_as_unknown(path, STEWARD, pid, action)


def test_a_finding_that_a_decision_in_force_settled_is_not_gone(valid, path):
    """The base still has it, and the waiver is shown for that."""
    ctx = load_audit_ctx(path, docs=None, as_of=DAY)
    f = next(f for f in CHECKS["open_ended"](ctx) if f.subject["doc_id"] == cx.DOC_OPEN)
    p = waiver(f).model_copy(update={"evidence": []})
    ta.put_in_force(path, [valid["set_end"], p])
    assert f.finding_id not in {g.finding_id for g in findings(path, None)}
    assert stuck(path) == [] and len(statuses(path, STEWARD)) == 2


def test_a_repair_hidden_from_this_steward_only_is_refused_like_an_unknown_id(
        valid, gov_store_copy, store_copy, capsys):
    gov, bridges = gov_store_copy, store_copy("drawbridge")
    sync(gov, {cx.DOC_OPEN})
    set_stewards(gov, STEWARD, LIMITED)
    f, _ = of_waiver(bridges, True)
    for path, p in ((gov, by(valid["set_end"], STEWARD)), (bridges, waiver(f, STEWARD))):
        pid = cm.proposal_id(p)
        cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
        assert statuses(path, LIMITED) == {} and stuck(path) == []
        refused_as_unknown(path, LIMITED, pid)
        said = [curate(capsys, path, "withdraw", i, "--note", "x", "--as", LIMITED)
                for i in (pid, "0" * 64)]
        assert said[0] == (2, "", said[1][2].replace("0" * 64, pid)) and said[1][:2] == (2, "")
        assert curate(capsys, path, "list", "--stuck", "--as", LIMITED) == (0, "", "")
        withdraw(path, pid)        # who sees its documents can


@pytest.fixture
def stuck_waiver(store_copy) -> tuple[Path, str]:
    path = store_copy("drawbridge")
    f, rows = of_waiver(path, False)
    p = waiver(f, STEWARD)
    cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
    _put_rows(path, BRIDGES, rows)
    return path, cm.proposal_id(p)


def test_a_stuck_repair_needs_its_full_id(stuck_waiver):
    path, pid = stuck_waiver
    for part in (pid[:12], pid[:63], pid.upper(), f"{pid} "):
        said = refusal(withdraw, path, part)
        assert said == f"there is no proposal {part}"
    withdraw(path, pid)


def test_a_stuck_repair_cannot_be_approved_or_rejected(stuck_waiver, capsys):
    path, pid = stuck_waiver
    for action in ("approve", "reject"):
        refused_as_unknown(path, STEWARD, pid, action)
    code, out, err = curate(capsys, path, "show", pid, "--as", STEWARD)
    assert (code, out, err) == (2, "", f"error: there is no proposal {pid}\n")
    # and who is no steward is told so, as for any id
    assert refusal(lambda p: withdraw(p, pid, ANN), path) == not_a_steward(ANN)


def test_what_is_stuck_is_asked_again_under_the_lock(store_copy, monkeypatch):
    """The finding may be back when a withdrawal has waited for another."""
    path = store_copy("drawbridge")
    f, rows = of_waiver(path, True)
    both, p = _bridges(path), waiver(f, STEWARD)
    cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
    _put_rows(path, BRIDGES, rows)
    log, real, pid = log_of(path).read_bytes(), cd.writing, cm.proposal_id(p)

    @contextmanager
    def waits(*args):
        with real(*args):
            _put_rows(path, BRIDGES, both)
            yield

    monkeypatch.setattr(cd, "writing", waits)
    with pytest.raises(CurationError, match=f"^there is no proposal {pid}$"):
        withdraw(path, pid, LIMITED)
    assert log_of(path).read_bytes() == log


def _units_file(path: Path) -> Path:
    return next((path / "units").glob("*/rule_card-*.jsonl"))


def _spoil(file: Path) -> None:
    file.write_bytes(file.read_bytes()[:-9])


def _forget_the_base(path: Path) -> None:
    store, old = Store.open(path), serving(path)
    new = cx.curate(store, old, store.doc_ids()[0])
    cx.apply(store, old, new)
    (path / "curation" / "base.json").unlink()


DAMAGE = {
    "units": lambda p: _spoil(_units_file(p)),
    "units/HEAD": lambda p: (p / "units" / "HEAD").unlink(),
    "tables": lambda p: _spoil(max((p / "tables").glob(f"*/{BRIDGES}-*.jsonl"),
                                   key=lambda f: f.stat().st_mtime_ns)),
    "tables/HEAD": lambda p: (p / "tables" / "HEAD").unlink(),
    "tables/HEAD names nothing": lambda p: (p / "tables" / "HEAD").write_text(""),
    "tables/HEAD names no build": lambda p: (p / "tables" / "HEAD").write_text("a/../b\n"),
    "tables/HEAD is a directory": lambda p: ((p / "tables" / "HEAD").unlink(),
                                            (p / "tables" / "HEAD").mkdir()),
    "report of the tables": lambda p: [f.write_text("{") for f in (p / "tables").glob(
        f"*/{BRIDGES}-*.report.json")],
    "applicability": lambda p: [f.unlink() for f in (p / "applicability").rglob("*.json")],
    "curation/base.json": _forget_the_base,
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_damage_makes_no_waiver_stuck(damage, store_copy, capsys):
    """Its finding is there, and cannot be read. No steward sees the waiver then, and that must not
    open a way to withdraw it (ruling M7). Nor does a refusal tell that there is one."""
    path = store_copy("drawbridge")
    f, _ = of_waiver(path, False)
    p = waiver(f, STEWARD)
    pid = cm.proposal_id(p)

    def asks(who: str) -> tuple:
        return curate(capsys, path, "list", "--stuck", "--as", who)

    empty = cf.scratch_copy(path, path.with_name("empty"))      # where there is no such waiver
    cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
    assert stuck(path) == [] and list(statuses(path, STEWARD)) == [pid]
    for store_ in (path, empty):
        DAMAGE[damage](store_)
        with pytest.raises(StoreError) as e:
            stuck(store_)
        assert str(e.value) == cv.UNTOLD and e.value.__cause__ is not None
    for who in (STEWARD, LIMITED):
        refused_as_unknown(path, who, pid)
        assert asks(who) == (2, "", f"error: {cv.UNTOLD}\n")


@pytest.fixture
def damaged_text(store_copy) -> tuple[Path, Path, cm.Proposal]:
    """(A store with an approved waiver, the same without it, the waiver.) In both the text is
    damaged that only the check of the waiver reads, of a document that `LIMITED` does not see."""
    path = store_copy("drawbridge")
    f, _ = of_waiver(path, True)
    empty, p = cf.scratch_copy(path, path.with_name("empty")), waiver(f, STEWARD)
    cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
    hidden = next(s.doc_id for s in f.evidence if s.doc_id not in caller_of(path, LIMITED).docs)
    for store_ in (path, empty):
        _spoil(next((store_ / "text").rglob(f"{hidden}*")))
    return path, empty, p


def lists_of_stuck(capsys, path: Path) -> list[tuple[int, str, str]]:
    return [curate(capsys, path, "list", "--stuck", *more, "--as", who)
            for who in (STEWARD, LIMITED) for more in ((), ("--json",))]


def test_a_damaged_text_makes_no_waiver_stuck_and_tells_of_none(damaged_text, capsys):
    path, empty, p = damaged_text
    assert lists_of_stuck(capsys, path) == lists_of_stuck(capsys, empty) == [
        (0, "", ""), (0, "[]\n", "")] * 2
    for who in (STEWARD, LIMITED):
        refused_as_unknown(path, who, cm.proposal_id(p))


def test_a_repair_that_is_stuck_for_certain_does_not_wait_for_another(damaged_text, capsys):
    """The one that cannot be judged is not listed, always the same way, and not withdrawn."""
    path, empty, p = damaged_text
    gone = cx.end_set("0" * 64)
    pid = cm.proposal_id(gone.proposals[0])
    for store_ in (path, empty):
        cx.decided(store_, gone, "approve")
    assert stuck(path) == [Stuck(pid, "set_end", "document gone")]
    said = lists_of_stuck(capsys, path)
    assert said == lists_of_stuck(capsys, empty) and said[0] == (
        0, f"{pid}  set_end  document gone\n", "")
    refused_as_unknown(path, LIMITED, cm.proposal_id(p))
    withdraw(path, pid, LIMITED)
    assert stuck(path) == [] and statuses(path) == {pid: "withdrawn", cm.proposal_id(p): "approved"}


def test_the_help_says_always_that_some_waivers_are_not_listed(capsys):
    with pytest.raises(SystemExit):
        cli.main(["curate", "list", "--help"])
    assert "a waiver whose finding cannot be looked up now is not listed" in " ".join(
        capsys.readouterr().out.split())


def test_a_waiver_of_tables_that_are_gone_is_not_listed(gov_store_copy, capsys):
    """The units were built without tables too, so nothing else misses them."""
    path = gov_store_copy
    shutil.rmtree(path / "tables")
    (path / "units" / "HEAD").unlink()
    uf.promote_units(path)
    sync(path)
    set_stewards(path, STEWARD, LIMITED)
    without = lists_of_stuck(capsys, path)
    p = proposal("waive", {"finding_id": "0" * 64, "check": "value_conflict"},
                 {"reason": "accepted"})
    cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
    assert lists_of_stuck(capsys, path) == without and without[0] == (0, "", "")
    refused_as_unknown(path, STEWARD, cm.proposal_id(p))


def test_nothing_is_stuck_until_tables_and_units_are_of_the_snapshot(stuck_waiver):
    """After an ingest the old tables lack the new documents, whose rows can bring a finding
    back."""
    path, pid = stuck_waiver
    head = (path / "units" / "HEAD").read_bytes()
    ta._ingest(path)
    sync(path)
    with pytest.raises(StoreError, match="cannot be told now"):
        stuck(path)
    store = Store.open(path)
    ap.write_overlay(path, ap.derive(store, uf.UNITS_GOV_CONFIG)[0])
    (path / "units" / "HEAD").unlink()
    uf.promote_units(path)
    assert (path / "units" / "HEAD").read_bytes() != head
    with pytest.raises(StoreError, match="cannot be told now") as e:
        stuck(path)
    assert "tables in use are of another snapshot" in str(e.value.__cause__)
    refused_as_unknown(path, STEWARD, pid)
    _put_rows(path, BRIDGES, [])
    assert [s.pid for s in stuck(path)] == [pid]


def test_units_that_stand_in_for_damaged_ones_tell_nothing_stuck(valid, path):
    """Beside a log that lost decisions a steward decides again on what is left of the units. What
    is stuck waits for the repair."""
    ta.put_in_force(path, [valid["set_end"]])
    units = path / "units" / Store.open(path).snapshot_id
    (units / f"units-{serving(path).units[:16]}.json").unlink()
    log_of(path).unlink()
    assert list(statuses(path, STEWARD).values()) == ["open"]
    assert cv.View(path, caller_of(path, STEWARD)).base.units
    with pytest.raises(StoreError, match="cannot be told now"):
        stuck(path)


@pytest.mark.parametrize("check,lacks", [
    ("open_ended", {"envelopes": {}}), ("stale_golden", {"golden_missing": True}),
    ("stale_golden", {"golden_error": "gov.jsonl:1: not a golden item"}), ("open_ended", None),
    ("stale_golden", None)])
def test_a_check_without_what_it_reads_does_not_say_that_a_finding_is_gone(
        check, lacks, path, monkeypatch, capsys):
    p = proposal("waive", {"finding_id": "0" * 64, "check": check}, {"reason": "accepted"})
    real = cv.load_audit_ctx
    sound = {"golden_missing": False, "golden_error": None}
    monkeypatch.setattr(cv, "load_audit_ctx", lambda *a, **kw: replace(
        real(*a, **kw), **sound | (lacks or {})))
    set_stewards(path, STEWARD, LIMITED)
    without = lists_of_stuck(capsys, path)
    cx.decided(path, cm.DecisionSet(format_version="0.1", proposals=[p]), "approve")
    if lacks is None:
        assert stuck(path) == [Stuck(cm.proposal_id(p), "waive", "finding gone")]
        return
    assert lists_of_stuck(capsys, path) == without and without[0] == (0, "", "")
    refused_as_unknown(path, STEWARD, cm.proposal_id(p))


def test_the_list_of_stuck_repairs_shows_no_document_quote_or_target(stuck_waiver, capsys):
    path, pid = stuck_waiver
    before = tree(path)
    for who in (STEWARD, LIMITED):
        assert curate(capsys, path, "list", "--stuck", "--as", who) == (
            0, f"{pid}  waive  finding gone\n", "")
        code, out, err = curate(capsys, path, "list", "--stuck", "--json", "--as", who)
        assert (code, err) == (0, "") and json.loads(out) == [
            {"id": pid, "kind": "waive", "reason": "finding gone"}]
    code, out, err = curate(capsys, path, "list", "--stuck", "--as", ANN)
    assert (code, out, err) == (2, "", f"error: {not_a_steward(ANN)}\n")
    code, out, err = curate(capsys, path, "list", "--stuck")
    assert (code, out) == (2, "") and "give your name with --as" in err
    assert tree(path) == before
    code, out, _ = curate(capsys, path, "withdraw", pid, "--note", "gone", "--as", LIMITED)
    assert code == 0 and f"withdrew the approval of {pid}" in out
    assert curate(capsys, path, "list", "--stuck", "--json", "--as", STEWARD) == (0, "[]\n", "")


# -- access faults (S2) ----------------------------------------------------------------------------

@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("command", ["propose", "approve", "reject", "withdraw", "list", "show"])
def test_acl_faults_refuse_every_command(command, fault, valid, path, capsys):
    p, (code_, make) = valid["retire"], FAULTS[fault]
    pid = propose(path, caller_of(path, ANN), p)
    who = {"unknown caller": "user:nobody", "not a user": "agent:bot"}.get(fault, STEWARD)
    if make is not None:
        make(path)
    args = {"propose": ["retire", "--target", json.dumps(p.target), "--reason", "x"], "list": [],
            "show": [pid]}.get(command, [pid, "--note", "x"])
    before = tree(path)
    code, out, err = curate(capsys, path, command, *args, "--as", who)
    assert (code, out) == (2, "") and err.startswith(f"error: access denied ({code_})")
    assert err.count("\n") == 1 and tree(path) == before


def _calls(path: Path, pid: str, p: cm.Proposal) -> dict:
    return {"propose": lambda c: propose(path, c, by(p, STEWARD)),
            "validate": lambda c: validate(path, c, by(p, STEWARD)),
            "decide": lambda c: decide(path, c, pid, "approve", "", NOW),
            "entries": lambda c: entries(path, c)}


@pytest.mark.parametrize("call", ["propose", "validate", "decide", "entries"])
def test_access_to_another_snapshot_is_refused(call, valid, path):
    pid = propose(path, caller_of(path, ANN), valid["retire"])
    caller = caller_of(path, STEWARD)
    ta._ingest(path)
    before = tree(path)
    with pytest.raises(acl.AclDenied) as e:
        _calls(path, pid, valid["set_end"])[call](caller)
    assert e.value.code == "F2" and tree(path) == before


@pytest.mark.parametrize("call", ["propose", "decide"])
def test_an_ingest_during_the_checks_is_refused(call, valid, path, monkeypatch):
    pid = propose(path, caller_of(path, ANN), valid["retire"])
    caller, real = caller_of(path, STEWARD), cv.load_audit_ctx
    after = []

    def load(*a, **kw):
        got = real(*a, **kw)
        if not after:
            ta._ingest(path)
            after.append(tree(path))
        return got

    monkeypatch.setattr(cv, "load_audit_ctx", load)
    with pytest.raises(acl.AclDenied) as e:
        _calls(path, pid, valid["set_end"])[call](caller)
    assert e.value.code == "F2"
    changed = {n for n, h in tree(path).items() if after[0].get(n) != h}
    assert changed <= {"curation/decisions.lock"}


def test_units_of_another_snapshot_are_not_proposed_on(valid, path):
    ta._ingest(path)
    sync(path)
    said = refusal(propose, path, caller_of(path, ANN), valid["retire"])
    assert said == cp.REFUSED
    said = refusal(propose, path, caller_of(path, STEWARD), by(valid["retire"], STEWARD))
    assert "another snapshot" in said and "adr units build" in said


# -- the commands ----------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_a_proposal_goes_from_the_command_line_to_an_approval(kind, valid, path, capsys):
    p = valid[kind]
    args = ["propose", kind, "--as", ANN, "--target", json.dumps(p.target)]
    if p.change:
        args += ["--change", json.dumps(p.change)]
    if p.evidence:
        args += ["--evidence", *(f"{s.doc_id[:12]}:{s.start}:{s.end}" for s in p.evidence)]
    for name in ("answers", "reason"):
        if getattr(p, name):
            args += [f"--{name}", getattr(p, name)]
    code, out, err = curate(capsys, path, *args)
    assert (code, err) == (0, "")
    e, = entries(path, caller_of(path, ANN))
    assert e.proposal == p.model_copy(update={"proposed_at": e.proposal.proposed_at})
    assert e.pid in out and e.proposal.via == "cli"
    at = datetime.fromisoformat(e.proposal.proposed_at)
    assert abs(at - datetime.now(UTC)) < timedelta(minutes=5)
    code, out, _ = curate(capsys, path, *args)
    assert code == 0 and "already" in out and e.pid in out
    for who in ([], ["--as", ANN]):
        code, out, err = curate(capsys, path, "show", e.pid[:8], *who)
        assert (code, err) == (0, "")
        for text in (*before_after(path, p), *(s.quote for s in p.evidence)):
            assert text and all(f"  | {escaped(line)}" in out for line in text.split("\n"))
    code, out, err = curate(capsys, path, "approve", e.pid[:8], "--as", STEWARD, "--note", "fine")
    assert (code, err) == (0, "") and "adr curate apply" in out and e.pid in out
    assert "| fine\n" in curate(capsys, path, "show", e.pid)[1]


def test_before_and_after_say_what_changes(valid, path):
    says = {"waive": ("dead_reference", "source_fault"),
            "set_end": ("no known end", "2026-06-01"),
            "resolve_ref": ("33 CFR 117.999", "33 CFR 117.5(p1)"),
            "add_alias": ('"Blanketing"', '"Blanketing"; "Strong Signal"'),
            "retire": ("open promptly and fully for", "searchable"),
            "confirm_field": ("auto-accepted", "verified"),
            "review": ("no owner|Federal Communications", "Radio desk"),
            "add_unit": ("no such unit", "caused by a strong signal")}
    for kind, (old, new) in says.items():
        before, after = before_after(path, valid[kind])
        assert re.search(old, before) and re.search(re.escape(new), after), (kind, before, after)
        assert before != after
    null = valid["confirm_field"].model_copy(update={"change": {"verdict": "null"}})
    assert "ungrounded" in before_after(path, null)[1]
    two = valid["add_alias"].model_copy(update={"change": {"label": 'a "b"; c'}})
    assert before_after(path, two)[1].endswith('"Blanketing"; "a \\"b\\"; c"')     # one label
    gone = valid["retire"].model_copy(update={"target": {"unit_id": "concept/x/0/0"}})
    assert "not in the store" in before_after(path, gone)[0]


def test_show_of_set_end_says_search_still_returns_the_document(valid, path, capsys):
    pid = propose(path, caller_of(path, ANN), valid["set_end"])
    out = curate(capsys, path, "show", pid, "--as", ANN)[1]
    note = effect_note(path, valid["set_end"])
    assert note in out
    assert "search still returns" in note and "2026-06-01" in note and "graph" in note
    assert all(effect_note(path, p) is None for k, p in valid.items() if k != "set_end")
    (path / "graph" / "HEAD").unlink()
    assert "graph" not in effect_note(path, valid["set_end"])


@pytest.mark.parametrize("kind", ["retire", "set_end"])
def test_show_after_an_ingest_prints_all_but_the_before_and_after(kind, valid, path, capsys):
    """The units are of the older snapshot until the next build; what was proposed and decided is
    in the store all the same."""
    p = valid[kind]
    pid = approve(path, p)
    ta._ingest(path)
    sync(path)
    for who, why in (([], "adr units build"), (["--as", STEWARD], "adr units build"),
                     (["--as", ANN], cp.REFUSED)):
        code, out, err = curate(capsys, path, "show", pid, *who)
        assert (code, err) == (0, "")
        target, = p.target.values()
        assert target in out and "  | yes\n" in out and all(s.quote in out for s in p.evidence)
        assert "before and after are not available: " in out and why in out
        assert "before:" not in out and "after:" not in out
        assert ("search still returns" in out) == (kind == "set_end")


def test_a_text_of_many_lines_adds_no_line_to_its_block(valid, path, capsys):
    store, p = Store.open(path), valid["add_unit"]
    text = store.text(p.target["doc_id"])
    at = text.index("Blanketing means")
    body = text[at:text.index("\n", text.index("\n", at) + 1)]
    assert body.count("\n") == 1
    p = p.model_copy(update={"change": p.change | {"body": body}, "evidence": [
        cm.Span(doc_id=p.target["doc_id"], start=at, end=at + len(body), quote=body)]})
    pid = propose(path, caller_of(path, ANN), p)
    whole = f"  | body: {json.dumps(body)}"
    second = f"  | {body.splitlines()[1]}"
    listed, shown = (curate(capsys, path, *args)[1].splitlines() for args in (
        ["list"], ["show", pid]))
    assert whole in listed and second not in listed
    said = shown[:next(n for n, line in enumerate(shown) if line.startswith("quote of"))]
    assert whole in said and f"  | {json.dumps(body)}" in said and second not in said


def test_list_filters_and_gives_json(valid, path, capsys):
    one = approve(path, valid["retire"])
    two = propose(path, caller_of(path, BOB), by(valid["review"], BOB,
                                                 proposed_at="2026-12-27T10:00:00Z"))
    code, out, _ = curate(capsys, path, "list")
    assert code == 0 and [i[:12] in out for i in (one, two)] == [True, True]
    assert out.index(two[:12]) < out.index(one[:12])        # the oldest first
    assert two[:12] not in curate(capsys, path, "list", "--status", "approved")[1]
    listed = json.loads(curate(capsys, path, "list", "--json", "--status", "approved")[1])
    assert listed == [{"id": one, "status": "approved",
                       "proposal": valid["retire"].model_dump(mode="json"),
                       "decisions": [d.model_dump(mode="json") for d in entries(
                           path, caller_of(path, None))[1].decisions]}]


def test_a_name_in_the_log_is_escaped_in_show(valid, path, capsys):
    """The log may be written by another program."""
    pid = approve(path, valid["retire"])
    d = entries(path, caller_of(path, None))[0].decisions[0]
    log_of(path).write_bytes(cm.canonical(d.model_copy(update={"steward": "user:\x1b[2J\u202e"})))
    code, out, _ = curate(capsys, path, "show", pid)
    assert code == 0 and "approve by user:\\x1b[2J\\u202e on" in out


def test_a_decision_on_an_unknown_proposal_writes_no_file(path):
    said = refusal(decide, path, caller_of(path, STEWARD), "0" * 64, "reject", "no", NOW)
    assert "there is no proposal" in said
    assert not (path / "curation" / "decisions.lock").exists()


def test_terminal_control_characters_are_escaped_in_show(valid, path, capsys):
    p = valid["add_unit"].model_copy(update={"reason": CONTROL})
    pid = propose(path, caller_of(path, ANN), p)
    decide(path, caller_of(path, STEWARD), pid, "approve", CONTROL, NOW)
    outs = [curate(capsys, path, *args)[1] for args in (
        ["show", pid], ["list"], ["list", "--json"])]
    for out in outs:
        assert pid[:12] in out
        assert all(ch == "\n" or ch.isprintable() for ch in out)
    # each line of a text is in a block of its own, so none reads as the command's own words
    lines = outs[0].splitlines()
    assert lines.count("  | next") == 2 and "next" not in lines
    assert json.loads(outs[2])[0]["proposal"]["reason"] == CONTROL


@pytest.mark.parametrize("args,why", [
    (["--target", "{", "--reason", "x"], "--target"),
    (["--target", "[1]", "--reason", "x"], "--target"),
    (["--target", "[" * 100_000, "--reason", "x"], "--target"),
    (["--target", '{"unit_id": "\\u001b[31m\\u202e"}', "--reason", "x"], "no unit"),
    (["--target", '{"\\u001b[31m\\u202e": 1}', "--reason", "x"], "target"),
    (["--target", '{"unit_id": "\\ud800"}', "--reason", "x"], "target.unit_id"),
    (["--target", "{}", "--change", "5"], "--change"),
    (["--target", "{}", "--evidence", "\x1b[31m"], "DOC:START:END"),
    (["--target", "{}", "--evidence", "aaaaaaaa:5:2"], "DOC:START:END"),
    (["--target", "{}", "--evidence", "aaaaaaaa:-1:2"], "DOC:START:END"),
    (["--target", "{}", "--evidence", "\x1b[31maaaa:1:2"], "no document"),
    (["--target", "{}", "--evidence", "aaa:1:2"], "at least 8"),
])
def test_unusable_arguments_are_refused_in_one_plain_line(args, why, path, capsys):
    before = tree(path)
    code, out, err = curate(capsys, path, "propose", "retire", "--as", ANN, *args)
    assert (code, out) == (2, "") and why in err and tree(path) == before
    assert err.count("\n") == 1 and err[:-1].isprintable()


def test_a_note_that_is_no_text_is_refused(valid, path):
    pid = propose(path, caller_of(path, ANN), valid["retire"])
    assert "note" in refusal(decide, path, caller_of(path, STEWARD), pid, "approve", "\udc9b", NOW)


def test_a_path_without_a_store_is_refused(tmp_path, capsys):
    for args in (["list"], ["show", "0" * 64]):
        code, out, err = curate(capsys, tmp_path / "none", *args)
        assert (code, out) == (2, "") and "no store here" in err
    assert not (tmp_path / "none").exists()


def test_reading_writes_nothing(path, capsys):
    before = tree(path)
    assert curate(capsys, path, "list") == (0, "", "")
    assert curate(capsys, path, "list", "--as", ANN) == (0, "", "")
    assert curate(capsys, path, "show", "0" * 64)[0] == 2
    assert approved_set(path).proposals == [] and tree(path) == before
