"""Fixtures of the Phase 6 curation tests.

**A curated state made by hand**, for tests of what reads it (the code that makes one, `curation.
transform` and `curation.apply`, is not used): a decision set with one `set_end`, its curated
applicability overlay, and copies of the store's promoted units and graph manifests that name the
set. Unit and graph files are the base's: only the manifests, and so the ids, differ.

**Stores to audit** (`make_audited`; the fixtures `gov_store`, `gov_store_copy`), with their
units, their model-written procedure fields (from a stub model) and their graph promoted. The gov
one (`AUDIT_DOCS`) holds, for each of the five checks on references, validity and fields, at least
three things to plant a fault in and three more that only look like one:
- three versions of the 33 CFR 117 excerpt that differ in the seven provisions of `WORDINGS`, one
  of which cites the absent § 117.999 (one dead reference in force, two superseded), and 33 CFR
  165;
- `TEMPORARY`: six temporary rules with an end date and one (`DOC_OPEN`) without, beside the three
  Federal Register documents of the graph tests;
- the IRM chapter, whose procedures have two verified fields, one unverified and one absent.
For the checks on conflicts (`test_curation_checks_b.py`) it also holds two versions of a 47 CFR 73
excerpt with one wording (`DEFINITIONS`): eight terms defined for the part, four of them again for
a section. The research and bench ones hold two documents that define the same terms, each in its
own spelling, beside the same six other lines (`_glossary`). The `drawbridge` store is the unit
tests' store with the drawbridge tables, audited the same way."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from adr_eval.cache import Cache
from adr_eval.corpora.gov import ecfr_url, fr_document_url
from adr_eval.llm import CachedStubClient
from adr_eval.probes.curation_faults import scratch_copy
from adr_store import applicability as ap
from adr_store.applicability import family_of
from adr_store.curation import model as cm
from adr_store.curation.state import Base, Ids, curated_overlay_path, move, report_path, write_set
from adr_store.graph.overlay import _manifest_bytes, load_graph_manifest
from adr_store.records import canonical_json
from adr_store.store import Store, write_atomic
from adr_store.tables.build import build_tables
from adr_store.tables.gate import gate
from adr_store.units.build import build_units
from adr_store.units.ecfr import provisions
from adr_store.units.gate import units_gate
from adr_store.units.overlay import load_units_manifest, write_units_manifest
from tests.store import graph_fixtures as gf
from tests.store import units_fixtures as uf
from tests.store.tables_fixtures import DHS, ECFR_NEW, ECFR_OLD, FR_FIELDS, _doc


def end_set(doc_id: str, end: str = "2026-02-01") -> cm.DecisionSet:
    return cm.DecisionSet(format_version="0.1", proposals=[cm.Proposal(
        format_version="0.1", kind="set_end", target={"doc_id": doc_id},
        change={"valid_to": end}, evidence=[], answers=None, proposer="user:ann", via="cli",
        proposed_at="2026-12-28T10:00:00Z", reason=None)])


def curate_overlay(path: Path, snapshot: str, curation: str, doc_id: str, **changes) -> str:
    """Write the curated overlay of `curation`: the derived one with `changes` to the envelope
    of `doc_id`; its id."""
    o = ap.ApplicabilityOverlay.model_validate_json(ap.overlay_path(path, snapshot).read_bytes())
    data = o.model_dump(mode="json")
    data["records"][doc_id] |= changes
    raw = canonical_json(ap.ApplicabilityOverlay.model_validate(data))
    id_ = hashlib.sha256(raw).hexdigest()
    curated_overlay_path(path, snapshot, curation, id_).write_bytes(raw)
    return id_


def overlay_of(path: Path, units: str) -> Path:
    """The file of the curated overlay that the units build `units` names."""
    m = load_units_manifest(path, units)
    return curated_overlay_path(path, m.snapshot, m.curation.id, m.applicability)


def curate_units(path: Path, units: str, curation: str, applicability: str | None) -> str:
    """The units build `units` again, as a build of `curation` that applied it all; its id."""
    id_ = write_units_manifest(path, load_units_manifest(path, units).model_copy(update={
        "curation": cm.CurationRef(id=curation, base=units),
        "applicability": applicability}))[0]
    write_atomic(report_path(path, id_), b"[]\n")
    return id_


def curate_graph(path: Path, graph: str, units: str, curation: str | None) -> str:
    """The graph build `graph` again, on the units build `units`; its id."""
    m = load_graph_manifest(path, graph).model_copy(update={
        "units_id": units,
        "curation": None if curation is None else cm.CurationRef(id=curation, base=graph)})
    data = _manifest_bytes(m)
    graph_id = hashlib.sha256(data).hexdigest()
    builds = Path(path) / "graph" / "builds"
    shutil.copytree(builds / graph, builds / graph_id)
    (builds / graph_id / "manifest.json").write_bytes(data)
    return graph_id


def decided(path: Path, set_: cm.DecisionSet, *actions: str) -> None:
    """Write the proposals of `set_` and a line per action on each into the decision log, as if a
    steward had done so: without them the log has lost the decisions of the set. A proposal that was
    decided already stays as it is."""
    folder = path / "curation" / "proposals"
    folder.mkdir(parents=True, exist_ok=True)
    file = path / "curation" / "decisions.jsonl"
    known = file.read_text() if file.exists() else ""
    with open(file, "ab") as log:
        for p in [p for p in set_.proposals if cm.proposal_id(p) not in known]:
            (folder / f"{cm.proposal_id(p)}.json").write_bytes(cm.canonical(p))
            for action in actions:
                log.write(cm.canonical(cm.Decision(
                    proposal_id=cm.proposal_id(p), action=action, steward="user:ann", note="",
                    decided_at="2026-12-28T11:00:00Z", self_approved=False)))


def curate(store: Store, old: Ids, doc_id: str, end: str = "2026-02-01") -> Ids:
    """Write a set that ends `doc_id` on `end`, its decisions, its overlay and its builds; no HEAD
    moves."""
    c = write_set(store.path, end_set(doc_id, end))
    decided(store.path, end_set(doc_id, end), "approve")
    overlay = curate_overlay(store.path, store.snapshot_id, c, doc_id, valid_to=end)
    units = curate_units(store.path, old.units, c, overlay)
    return Ids(c, units, None if old.graph is None else
               curate_graph(store.path, old.graph, units, c))


def apply(store: Store, old: Ids, new: Ids) -> None:
    move(store.path, new, Base(store.snapshot_id, old.units, old.graph))


def _item(store: Store, corpus: str, doc_id: str, start: int, end: int, question: str, **own):
    return own | {
        "id": f"{corpus}-001", "corpus": corpus, "snapshot": store.snapshot_id,
        "question": question, "evidence": [{
            "doc_id": doc_id, "char_start": start, "char_end": end,
            "quote": store.text(doc_id)[start:end]}],
        "split": "dev", "status": "auto_verified",
        "provenance": {"model": "m", "prompt_hash": "p", "seed": 1,
                       "created": "2026-12-28T00:00:00Z"}}


def unit_gold(path: Path, corpus: str) -> dict[str, dict]:
    """By case set, a gold item that the units of the audited store of `corpus` answer; for one
    who sees every document, as the gate asks (`acl.sync`)."""
    store = Store.open(path)
    if corpus == "bench":
        doc_id = next(d for d in store.doc_ids()
                      if "failover runbook" in store.text(d)[:200].lower())
        return {"bench-procedures": _item(store, "bench-procedures", doc_id, 0, 40,
                                          "inference gateway failover runbook", gold=doc_id)}
    rule = next(p for p in provisions(store, DOC_NEW) if p.provision_id == "33 CFR 117.31(a)")
    irm = next(d for d in store.doc_ids() if family_of(store.source(d).uri) == "irm")
    return {
        "gov-rules": _item(store, "gov-rules", DOC_NEW, rule.start, rule.end, rule.text,
                           part="33 CFR 117", as_of=None, gold_rules=[rule.provision_id],
                           closure_rules=[], closure_evidence=[]),
        "gov-procedures": _item(store, "gov-procedures", irm, 0, 40, "missing refund research",
                                gold="IRM 21.4.1.3.1")}


# -- stores to audit -----------------------------------------------------------------------------

ECFR_OLDEST = "2024-06-27"
# (the newest text, that of ECFR_OLD, that of ECFR_OLDEST), each in one rule card of 33 CFR 117
WORDINGS = [
    ("open promptly and fully for", "open promptly for", "open fully for"),                 # .5
    ("make all reasonable efforts", "make every effort", "make an effort"),                 # .31(a)
    ("at the requested time", "within one hour", "within two hours"),                       # .40(a)
    ("at least four hours notice", "at least two hours notice", "at least one hour notice"),
    ("at least 24 hours notice", "at least 12 hours notice", "at least 6 hours notice"),
    ("from 6:30 a.m. to 8:30 a.m.", "from 6 a.m. to 8 a.m.", "from 5 a.m. to 8 a.m."),
    ("maintain the clearance", "keep the clearance", "show the clearance"),     # cites § 117.999
]
# more references, in every version. With those of the excerpt, § 117.5, § 117.31, § 117.40(a) and
# § 117.821(b) are each cited once by a card in force; § 117.901(b) twice by one card, § 117.901(a)
# by two, and § 117.821 while its paragraph (b) is cited too.
REFERENCES = [("emergency vehicle arrives", ", as § 117.40(a) requires"),
              ("visible to approaching vessels", ", as paragraph (b) of this section requires"),
              ("after receiving the advance notice", " that § 117.901(a) describes"),
              ("notice is given.</P>\n<P>(c) The Main", " under § 117.901(a)"),
              ("except Federal holidays", ", or as § 117.821(b) provides"),
              ("regardless of the operating schedule of the draw", " in § 117.821")]


def ecfr_117_version(date: str):
    """The 33 CFR 117 excerpt of the unit tests as of `date`, worded as `WORDINGS` says."""
    raw = uf.ECFR_117_UNITS
    k = (ECFR_NEW, ECFR_OLD, ECFR_OLDEST).index(date)
    for wording in WORDINGS:
        assert raw.count(wording[0].encode()) == 1
        raw = raw.replace(wording[0].encode(), wording[k].encode())
    for place, more in REFERENCES:
        assert raw.count(place.encode()) == 1
        first, *rest = place.split(".", 1)
        raw = raw.replace(place.encode(), ".".join([first + more, *rest]).encode())
    return _doc(raw, "xml", date, ecfr_url(33, "117", date))


def temporary_rule(number: str, dates: str):
    body = {"document_number": number, "type": "Rule", "action": "Temporary final rule.",
            "title": f"Safety Zone {number}", "dates": dates, "publication_date": "2026-02-02",
            "effective_on": "2026-03-01", "agencies": [DHS], "cfr_references": [],
            "docket_ids": []}
    return _doc(json.dumps(body).encode(), "json", number, fr_document_url(number, FR_FIELDS))


OPEN_DATES = "This rule is effective on March 1, 2026, until the works are \"complete\"."
TEMPORARY = [temporary_rule(f"2026-0300{k}", f"This rule is effective from March 1, 2026, "
                            f"through {end}.")
             for k, end in enumerate(["March 9, 2026", "June 30, 2026", "December 27, 2026",
                                      "December 28, 2026", "May 1, 2027", "May 2, 2027"])]
OPEN_ENDED = temporary_rule("2026-03009", OPEN_DATES)
DOC_OPEN = OPEN_ENDED[0].doc_id
_DEFINED = [("Antenna farm", "an area set aside for antenna structures"),
            ("Auxiliary facility", "a transmitter that is used when the main one is not"),
            ("Blanketing", "interference, caused by a strong signal, near a transmitter"),
            ("Community of license", "the community that a station is authorized to serve"),
            ("Daytime", "the time between local sunrise and local sunset"),
            ("Main studio", "the studio from which most programs of a station originate"),
            ("Nighttime", "the time between local sunset and local sunrise"),
            ("Service contour", "the line within which a station is protected")]


def definitions_doc(date: str):
    """A 47 CFR 73 excerpt as of `date`; only the head of the part, which no unit holds, differs."""
    whole = "".join(f"<P><I>{t}</I> means {d}.</P>\n" for t, d in _DEFINED)
    again = "".join(f"<P>({m}) As used in this section, <I>{t}</I> means {d}, as measured in the "
                    f"field.</P>\n" for m, (t, d) in zip("abcd", _DEFINED, strict=False))
    raw = f"""<?xml version="1.0" encoding="UTF-8"?>
<DIV5 N="73" TYPE="PART">
<HEAD>PART 73&#8212;RADIO BROADCAST SERVICES ({date})</HEAD>
<DIV6 N="A" TYPE="SUBPART">
<HEAD>Subpart A&#8212;AM Broadcast Stations</HEAD>
<DIV8 N="73.14" TYPE="SECTION">
<HEAD>&#xA7; 73.14 Definitions.</HEAD>
<P>For the purposes of this part:</P>
{whole}</DIV8>
<DIV8 N="73.15" TYPE="SECTION">
<HEAD>&#xA7; 73.15 Field measurements.</HEAD>
{again}</DIV8>
</DIV6>
</DIV5>
"""
    return _doc(raw.encode(), "xml", date, ecfr_url(47, "73", date))


DEFINITIONS = [definitions_doc(ECFR_OLD), definitions_doc(ECFR_NEW)]
AUDIT_DOCS = [ecfr_117_version(ECFR_OLDEST), ecfr_117_version(ECFR_OLD),
              ecfr_117_version(ECFR_NEW), uf.ecfr_165_doc(), uf.irm_doc(), *TEMPORARY, OPEN_ENDED,
              *gf.GRAPH_FR_DOCS, *DEFINITIONS]


def _bench_again(name: str, row: int):
    """The bench fixture document `name` as another document about another system."""
    raw = (uf.FIXTURES / f"bench_{name}.md").read_bytes()
    return _doc(raw + b"\nThis copy is for the router.\n", "md", uf.BENCH_CONFIG["revision"],
                f"{uf.BENCH_CONFIG['documents']['url']}#row={row}&doc_id=dsid_fixture_{name}_2")


_LONG = ["mean time to recovery (MTTR)", "service level objective (SLO)",
         "root cause analysis (RCA)", "point in time recovery (PITR)",
         "content delivery network (CDN)", "change advisory board (CAB)",
         "virtual private network (VPN)", "single sign on (SSO)"]
_SHARED = ["This page is reviewed by the platform team.", "Ask in the channel before you edit it.",
           "The numbers below are from the last quarter.", "Older values are kept in the archive.",
           "Every team has one contact person.", "Do not copy this page into a ticket."]


def _glossary(head: str, word: str) -> bytes:
    """A document that defines `_LONG`, spelled with `word` (a `str` method), and holds
    `_SHARED`."""
    terms = [f"We track the {getattr(t.split(' (')[0], word)()} ({t.split(' (')[1]} here."
             for t in _LONG]
    return (head + "\n\n".join([*terms, *_SHARED]) + "\n").encode()


def _bench_glossary(word: str, row: int):
    return _doc(_glossary(f"# Glossary {row}\n\nSource: confluence\n\n", word), "md",
                uf.BENCH_CONFIG["revision"], f"{uf.BENCH_CONFIG['documents']['url']}#row={row}"
                f"&doc_id=dsid_fixture_glossary_{row}")


BENCH_AUDIT_DOCS = [*gf.BENCH_DOCS, _bench_again("runbook", 5), _bench_again("faq", 6),
                    _bench_glossary("lower", 7), _bench_glossary("title", 8)]
_TERMS = ["Retrieval Augmented Generation (RAG)", "Mean Reciprocal Rank (MRR)",
          "Knowledge Graph Embedding (KGE)", "Dense Passage Retrieval (DPR)"]
RESEARCH_AUDIT_DOCS = [*gf.RESEARCH_DOCS, gf.md_doc(
    ("# Terms\n\n" + "\n\n".join(f"We study {t} in this note." for t in _TERMS) + "\n").encode(),
    "file://research_notes/terms.md"), *(gf.md_doc(
        _glossary(f"# Glossary {word}\n\n", word), f"file://research_notes/glossary_{word}.md")
        for word in ("lower", "title"))]
DOC_OLDEST, DOC_OLD, DOC_NEW, _, DOC_IRM = (d.doc_id for d, _ in AUDIT_DOCS[:5])


def procedure_reply(system: str, user: str, repeat: int) -> str:
    """A reply to the procedure pass whose fields quote the procedure's first line: two values it
    confirms, one naming a number it does not have, and an absent one."""
    quote = next(x for x in user.splitlines() if x.strip()).strip().lstrip("#").strip()

    def field(value):
        return {"value": value, "quotes": [quote], "null_reason": None}

    return json.dumps({
        "when_to_use": field("Use when the account needs it."),
        "trigger_examples": field(["Where is my money?", "It never came"]),
        "problem_abstractions": field(["a case older than 987 days"]),
        "not_for": {"value": None, "quotes": [], "null_reason": "absent"}})


def make_audited(path: Path, corpus: str = "gov", docs=None) -> Store:
    """A store of `docs` (default: the corpus's fixture documents) with its tables (but bench has
    none), its units with the procedure pass run on `procedure_reply`, and its graph promoted."""
    store = uf.make_units_store(path, docs or {
        "gov": AUDIT_DOCS, "research": RESEARCH_AUDIT_DOCS, "bench": BENCH_AUDIT_DOCS}[corpus])
    if corpus != "bench":
        assert gate(path, build_tables(path, corpus).tables_id, [], 0).promoted
    gf._index_and_dedup(path)
    llm = CachedStubClient("stub", Cache(path.with_name(f"{path.name}-llm")), procedure_reply)
    built = build_units(path, corpus, client=llm,
                        passes=() if corpus == "research" else ("procedure",))
    assert units_gate(path, built.units_id, [], 0, hit=None).promoted
    gf.promote_graph(path)
    return store


def make_drawbridge(path: Path) -> Store:
    """The unit tests' store whose tables hold the drawbridge tables, units and graph promoted."""
    store = uf.make_units_store_with_tables(path)
    uf.promote_units(path)
    gf.promote_graph(path)
    return store


@pytest.fixture(scope="module")
def audited_stores(tmp_path_factory):
    """`stores(name)`: the store of `make_audited` of a corpus, or of `make_drawbridge` for
    "drawbridge", made once; not to be written to."""
    made: dict[str, Store] = {}

    def stores(name: str) -> Store:
        if name not in made:
            path = tmp_path_factory.mktemp("audited") / name
            made[name] = make_drawbridge(path) if name == "drawbridge" else make_audited(path, name)
        return made[name]

    return stores


@pytest.fixture
def gov_store(audited_stores) -> Store:
    return audited_stores("gov")


@pytest.fixture
def store_copy(audited_stores, tmp_path):
    """`store_copy(corpus)`: the path of a fresh scratch copy of that store."""
    return lambda corpus: scratch_copy(audited_stores(corpus).path, tmp_path / corpus)


@pytest.fixture
def gov_store_copy(store_copy) -> Path:
    return store_copy("gov")
