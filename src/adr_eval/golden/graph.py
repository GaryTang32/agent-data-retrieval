"""The gov-graph and research-graph v0.1 golden generators (Phase 5 spec §13, rulings P18, P19):
relational questions whose answer is a set of identifiers, drawn and answered by code over the
raw sources, phrased by a model.

**Gold from the raw sources, never from the graph (P18).** No module of the graph package is
imported here (nor by `graph_plans`): the gold reads the eCFR XML structure and explicit
references (`units.ecfr.provisions`, `cross_refs`, the closure's structural rule file,
`tables.ecfr.ecfr_sections`), the Federal Register JSON (the stored text of each FR document),
the papers manifest (`papers/manifest.csv`, parsed as the Phase 3 loader parses it) and the
reference lists of the stored PDF text. The gold shares the parsers the graph is built on (the
eCFR provision and cross-reference parser and `normalise_rule_id`, the closure rule file, the
eCFR heading parser, the Phase 3 entity keys, overrides and docket scanner, the applicability
overlay); only the path from those parses to an answer differs (the graph goes through the rule
cards, the closure entries and the Phase 3 tables). So K0 (`graph_plans.k0`) shows the graph
exposes what those parsers find; a parser error would be in both, and K0 does not show the
relations are true in the world (§13.2).

**Templates** (`GOV_TEMPLATES`, `RESEARCH_TEMPLATES`: name → count; `ANSWER_TYPES`). Every gov
answer that is a provision is a section ("33 CFR 117.31"); "in force" is the eCFR version the
default applicability filters admit (not superseded), and a cited section is another section
than the citing one.

- `amends_between` (CFR part; the first and last day of a window of 1, 2, 3, 6 or 12 months):
  FR documents of type "Rule" that list the part in `cfr_references` and whose `effective_on`
  is in the window. A Rule without `effective_on` (a notice of enforcement, an auction notice)
  states no date it took effect, so it is in no window: the question says "took effect".
- `cites_out` (an in-force section): the sections its rule provisions (modal provisions whose
  text re-slices) reference; resolved in-part references only, no whole-part reference.
- `cites_in` (an in-force section): the sections whose rule provisions reference it.
- `exception_then_cites` (an in-force section with a rule provision in a (part, subpart) of
  the closure's structural rule): the sections of the provisions at or under the rule's
  targets, and the sections those of them that are rule provisions cite.
- `docket_predecessor` (an FR document with a docket): the FR documents sharing a docket with
  it (Phase 3 docket keys) published before it, of any type.
- `waterway_sections` (an FR document whose drawbridge title names waterways): the in-force
  33 CFR 117 sections in a state group whose heading names one of them (Phase 3 waterway keys).
- `asof_cites` (a section of a superseded eCFR version; `as_of` that version's `valid_from`):
  `cites_out` in the version in force on `as_of`.
- `agency_part` (agency, CFR part, year): FR documents listing the agency and the part,
  published that year.
- `coauthored` (two authors): the papers both wrote (a paper id's authors are those of every
  manifest row with that id).
- `author_venues` (an author): the venues of the author's papers.
- `topics_both` (two topics): authors with a paper in each (a paper's topics are its rows'
  `topic`, not `also_in`).
- `citing_in_topic` (a cited paper, a topic): corpus papers of the topic whose PDF reference
  list (after its last "References" or "Bibliography" heading) carries the paper's arXiv id or
  DOI (`config/graph/patterns.json`, P5), itself aside.
- `author_topic_papers` (an author, a topic): the author's papers in the topic.

Answers are keys (`answer_key`): section refs, FR document numbers, paper ids (arXiv id, DOI
lower-cased, or `url:` hash), and the Phase 3 entity keys of author and venue names. Each answer
has one evidence span (`gold_evidence`, in `gold_ids` order): where the source states it (the
reference, the FR document number, the heading, the manifest field, the identifier in the citing
PDF).

**The draw** (`draw_items`). Per template, every candidate parameter set is enumerated from the
sources and ranked by `units._rank` of seed, template and the parameters' canonical JSON
(`SEED5`). The walk takes candidates in rank order; one whose gold is empty or larger than
`MAX_GOLD` (or names a required entity) is redrawn. A template takes at most `DRAWS_PER_ITEM`
attempts per wanted item; one that cannot fill its count raises `GraphGoldenError` naming the
template and the attempts, never a smaller set. Item ids are `<corpus>-graph-NNN` by slot, the
templates in `templates(corpus)` order; splits `verify.assign_split(id)`, which puts `DEV_SHARE`
in dev. A redraw keeps its slot's id.

**Phrasing** (`phrase`, `generate`): one cached call per item (`client.complete(prompt,
phrasing_message(item), max_tokens=MAX_TOKENS, cache_failures=True)`), never with an answer in
the message. A phrasing is rejected when it is malformed, misses a required entity, states an
answer (an answer's number by `units.leak_reason`, or an answer's name or title) or holds a
6-gram of the gold evidence (`leak_reason`); a call the provider rejected for its input (stored,
Phase 3 P21) is a rejection too. A rejected item is redrawn from its template's pool, within the
same attempt bound. A budget stop and any other model failure propagate (nothing returned; the
completed calls stay cached), so generation from the cache is byte-identical with no call.

gov items are written under `golden/gov-graph/v0.1/` (US government works, committed by Task 15);
research items under `golden/research-graph/v0.1/` stay local (`.gitignore`).
"""

from __future__ import annotations

import calendar
import json
import re
import statistics
import string
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, PrivateAttr

from adr_eval.corpora import REPO_ROOT
from adr_eval.corpora.research import _csv_rows_with_spans, _row_id
from adr_eval.golden.generate import _reply
from adr_eval.golden.units import _rank, leak_reason
from adr_eval.golden.verify import assign_split
from adr_eval.llm import CachedFailure, ModelOutputError
from adr_eval.models import Evidence, jsonl_lines
from adr_store import applicability as ap
from adr_store.curation.state import in_force
from adr_store.store import Store
from adr_store.tables.ecfr import ecfr_sections, heading_waterway_text, title_parts
from adr_store.tables.entities import entity_key, load_overrides
from adr_store.tables.loaders import PAPERS_URI
from adr_store.tables.parse import (
    author_tokens,
    base_key,
    manifest_field,
    scan_dockets,
    split_authors,
)
from adr_store.units.closure import load_structural_rules
from adr_store.units.ecfr import CrossRef, Provision, cross_refs, normalise_rule_id, provisions

__all__ = ["ANSWER_TYPES", "DEV_SHARE", "DRAWS_PER_ITEM", "GOV_GRAPH_DIR", "GOV_TEMPLATES",
           "MAX_GOLD", "MAX_TOKENS", "NODE_PREFIXES", "PROMPT_VERSION", "RESEARCH_GRAPH_DIR",
           "RESEARCH_TEMPLATES", "SEED5", "AnswerType", "GraphGoldenError", "GraphItem",
           "answer_key", "draw_items", "generate", "gold_of", "graph_dir", "load_items",
           "phrase", "phrasing_message", "question_reason", "section_key", "templates",
           "verify_items", "write_items"]

PROMPT_VERSION = "graph_question@1"
MAX_TOKENS = 400
GOV_GRAPH_DIR = REPO_ROOT / "golden" / "gov-graph" / "v0.1"
RESEARCH_GRAPH_DIR = REPO_ROOT / "golden" / "research-graph" / "v0.1"
# exception_then_cites takes only 4: the closure's one structural rule gives every 33 CFR 117
# subpart B section the same gold; the rest of its share went to cites_in and asof_cites
GOV_TEMPLATES = {"amends_between": 13, "cites_out": 13, "cites_in": 16, "exception_then_cites": 4,
                 "docket_predecessor": 12, "waterway_sections": 12, "asof_cites": 17,
                 "agency_part": 13}
RESEARCH_TEMPLATES = {"coauthored": 16, "author_venues": 16, "topics_both": 16,
                      "citing_in_topic": 16, "author_topic_papers": 16}
DEV_SHARE = 0.20            # the dev share `verify.assign_split` gives (20 of 100 hash buckets)
SEED5 = 20261211            # the Phase 5 seed (`probes.graph.SEED5`; not imported: P18)
MAX_GOLD = 25               # a larger (or empty) gold set is redrawn
DRAWS_PER_ITEM = 50         # draw attempts per wanted item before a template fails
WINDOW_MONTHS = (1, 2, 3, 6, 12)
PATTERNS_PATH = REPO_ROOT / "config" / "graph" / "patterns.json"   # the citation rules (P5)
_PROMPT = "prompts/graph_question.txt"

AnswerType = Literal["provision", "fr_document", "paper", "author", "venue"]
ANSWER_TYPES: dict[str, AnswerType] = {
    "amends_between": "fr_document", "cites_out": "provision", "cites_in": "provision",
    "exception_then_cites": "provision", "docket_predecessor": "fr_document",
    "waterway_sections": "provision", "asof_cites": "provision", "agency_part": "fr_document",
    "coauthored": "paper", "author_venues": "venue", "topics_both": "author",
    "citing_in_topic": "paper", "author_topic_papers": "paper"}


class GraphGoldenError(Exception):
    """A store the generator cannot draw from, or a template that cannot fill its count."""


class GraphItem(BaseModel):
    item_id: str
    corpus: str
    template: str
    params: dict
    question: str | None
    answer_type: AnswerType
    gold_ids: list[str]
    gold_evidence: list[Evidence]
    as_of: date | None
    split: Literal["dev", "test"]
    prompt_version: str | None
    # the answers' names and titles, for the "states an answer" check (not serialised)
    _answer_forms: list[str] = PrivateAttr(default_factory=list)


def templates(corpus: str) -> dict[str, int]:
    """The templates of `corpus` with their counts (read when called)."""
    if corpus == "gov":
        return GOV_TEMPLATES
    if corpus == "research":
        return RESEARCH_TEMPLATES
    raise ValueError(f"corpus must be gov or research, got {corpus!r}")


def graph_dir(corpus: str) -> Path:
    """Where the items of `corpus` live (read when called)."""
    templates(corpus)
    return GOV_GRAPH_DIR if corpus == "gov" else RESEARCH_GRAPH_DIR


# -- answer keys ---------------------------------------------------------------------------------

_FR_NUMBER = re.compile(r"\d{4}-\d{4,6}")
_SECTION_LABEL = re.compile(r"^\s*§+\s*(\d+\.[0-9A-Za-z]+(?:-[0-9A-Za-z]+)?)")
_PAPER_PREFIX = re.compile(r"^(?:https?://(?:www\.)?(?:arxiv\.org/(?:abs|pdf)/|(?:dx\.)?doi\.org/)"
                           r"|arxiv:\s*|doi:\s*)", re.IGNORECASE)
_ARXIV_VERSION = re.compile(r"^(\d{4}\.\d{4,5})v\d+$")
# the graph node kind whose ids an answer of each type may be copied as (FR2): "paper:2505.18458",
# "provision:33 CFR 117.5(a)@<version>"; a copy of the graph's kinds (P18: no graph import)
NODE_PREFIXES: dict[str, str] = {"provision": "provision", "fr_document": "fr_document",
                                 "paper": "paper", "author": "author", "venue": "venue"}
_PROVISION_VERSION = re.compile(r"@[0-9a-f]{12}$")


def _node_id_key(answer_type: str, text: str) -> str:
    """`text` less a leading `<kind>:` of its answer type's node kind (and, for a provision,
    a trailing `@<text version>`), so a node id copied from a graph tool keys as its name."""
    s = text.strip()
    prefix = f"{NODE_PREFIXES.get(answer_type, '')}:"
    if prefix != ":" and s.startswith(prefix):
        s = s[len(prefix):].strip()
        if answer_type == "provision":
            s = _PROVISION_VERSION.sub("", s)
    return s


@cache
def _overrides(etype: str):
    return load_overrides(etype)


def answer_key(answer_type: AnswerType, text: str) -> str:
    """The key an answer is compared by (the normalisation the G scoring uses): a provision
    or section as the normalised rule id of its section, since the gold is section-level
    ("§ 117.5(a)" and "33 CFR 117.5" → "33 CFR 117.5"; a section heading "§ 117.821 Smith
    River." → "33 CFR 117.821"); an FR document by its number; a paper by its
    catalogue id (arXiv id without "arXiv:", URL or version, DOI without "doi:" or URL,
    lower-cased); an author or venue by its Phase 3 entity key. A graph node id of the answer's
    kind ("paper:2505.18458", "provision:33 CFR 117.5(a)") keys as the name it carries."""
    text = _node_id_key(answer_type, text)
    if answer_type == "provision":
        s = text.strip()
        rid = normalise_rule_id(s)
        if rid is None and (m := _SECTION_LABEL.match(s)):
            rid = normalise_rule_id(m.group(1))
        return section_key(rid) if rid is not None else base_key(s)
    if answer_type == "fr_document":
        m = _FR_NUMBER.search(text)
        return m.group(0) if m else base_key(text)
    if answer_type == "paper":
        s = _PAPER_PREFIX.sub("", text.strip()).strip()
        if m := _ARXIV_VERSION.match(s):
            s = m.group(1)
        return s.casefold()
    if answer_type in ("author", "venue"):
        etype = f"{answer_type}s"
        return entity_key(etype, text, _overrides(etype))
    raise ValueError(f"answer_type must be one of {', '.join(get_args(AnswerType))}, "
                     f"got {answer_type!r}")


def section_key(provision_key: str) -> str:
    """The section of a provision key ("33 CFR 117.31(b)(2)" → "33 CFR 117.31")."""
    return provision_key.split("(", 1)[0]


# -- gold ------------------------------------------------------------------------------------------


@dataclass
class _Gold:
    answers: dict[str, Evidence] = field(default_factory=dict)   # key -> its first evidence
    forms: list[str] = field(default_factory=list)                # answers' names and titles

    def add(self, key: str, evidence: Evidence, form: str | None = None) -> None:
        if key not in self.answers:
            self.answers[key] = evidence
            if form:
                self.forms.append(form)

    def ids(self) -> list[str]:
        return sorted(self.answers)

    def evidence(self) -> list[Evidence]:
        return [self.answers[k] for k in self.ids()]


def _ev(store: Store, doc_id: str, start: int, end: int) -> Evidence:
    return Evidence(doc_id=doc_id, char_start=start, char_end=end,
                    quote=store.text(doc_id)[start:end])


def _iso(value) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


# -- gov sources ---------------------------------------------------------------------------------

_NUMBER_FIELD = re.compile(r'"document_number":\s*"([^"]*)"')


@dataclass(frozen=True)
class _Fr:
    doc_id: str
    number: str
    type: str | None
    title: str | None
    published: date | None
    took_effect: date | None            # effective_on (None when the document has none)
    parts: dict[str, str]               # cfr part key -> label ("33 CFR 117")
    agencies: dict[str, str]            # agency key -> name
    dockets: frozenset[str]             # docket keys
    span: tuple[int, int]               # the document number in the stored text


@dataclass
class _Version:
    """One eCFR document (a version of a part): its provisions, the cites of its rule
    provisions, and its sections."""

    doc_id: str
    provs: list[Provision]
    cards: list[Provision]                                 # modal, text re-slices
    cites: list[tuple[Provision, CrossRef, str]]           # card, reference, target section
    sections: dict[str, list[Provision]]                   # section ref -> its provisions
    headings: dict[str, str]


def _section_ref(p: Provision) -> str:
    return f"{p.part.split(' CFR ')[0]} CFR {p.section}"


def _under(provision_id: str, target: str) -> bool:
    return provision_id == target or provision_id.startswith(target + "(")


class _Gov:
    def __init__(self, store: Store):
        self.store = store
        overlay = ap.load_overlay(store.path, store.snapshot_id,
                                  curation=in_force(store.path, store.snapshot_id))
        if overlay is None:
            raise GraphGoldenError(f"{store.path}: no applicability overlay for snapshot "
                                   f"{store.snapshot_id[:12]}: the version in force is unknown"
                                   f"\nfix: derive it (`adr applicability derive --store "
                                   f"{store.path}`)")
        self.env = overlay.records
        self.fr: dict[str, _Fr] = {}
        self.ecfr: list[str] = []
        for d in store.doc_ids():
            family = ap.family_of(store.source(d).uri)
            if family == "fr":
                f = self._fr(d)
                if f is not None and f.number not in self.fr:
                    self.fr[f.number] = f
            elif family == "ecfr":
                self.ecfr.append(d)
        self.in_force = [d for d in self.ecfr if self.env[d].superseded_by is None]
        self.older = [d for d in self.ecfr if self.env[d].superseded_by is not None]
        self._versions: dict[str, _Version] = {}

    def _fr(self, d: str) -> _Fr | None:
        text = self.store.text(d)
        try:
            j = json.loads(text)
        except ValueError:
            return None
        m = _NUMBER_FIELD.search(text)
        if not isinstance(j, dict) or m is None or not m.group(1):
            return None
        parts: dict[str, str] = {}
        for ref in j.get("cfr_references") or []:
            if isinstance(ref, dict) and ref.get("title") is not None \
                    and ref.get("part") is not None:
                label = f"{ref['title']} CFR {ref['part']}"
                key = entity_key("cfr_parts", label, _overrides("cfr_parts"))
                if key:
                    parts.setdefault(key, label)
        agencies: dict[str, str] = {}
        for a in j.get("agencies") or []:
            name = a.get("name") if isinstance(a, dict) else None
            if isinstance(name, str) and (key := entity_key("agencies", name,
                                                            _overrides("agencies"))):
                agencies.setdefault(key, name)
        dockets = set()
        for s in j.get("docket_ids") or []:
            if isinstance(s, str):
                for docket, _, _ in scan_dockets(s)[0]:
                    if key := entity_key("dockets", docket, _overrides("dockets")):
                        dockets.add(key)
        published = _iso(j.get("publication_date"))
        return _Fr(d, m.group(1), j.get("type"), j.get("title"), published,
                   _iso(j.get("effective_on")), parts, agencies,
                   frozenset(dockets), m.span(1))

    def version(self, d: str) -> _Version:
        if d not in self._versions:
            provs = provisions(self.store, d)
            full = self.store.text(d)
            ids = {p.provision_id for p in provs}
            numbers = {p.section for p in provs}
            cards = [p for p in provs if p.modality is not None and full[p.start:p.end] == p.text]
            cites = []
            for p in cards:
                for x in cross_refs(p, numbers, ids):
                    if x.resolution == "resolved" and " CFR part " not in x.target_ref:
                        cites.append((p, x, section_key(x.target_ref)))
            sections: dict[str, list[Provision]] = {}
            headings: dict[str, str] = {}
            for p in provs:
                sections.setdefault(_section_ref(p), []).append(p)
                headings.setdefault(_section_ref(p), p.heading)
            self._versions[d] = _Version(d, provs, cards, cites, sections, headings)
        return self._versions[d]

    def holding(self, section: str, docs: list[str]) -> _Version | None:
        """The version among `docs` that holds `section`."""
        for d in docs:
            v = self.version(d)
            if section in v.sections:
                return v
        return None

    def at(self, day: date) -> list[str]:
        """The eCFR documents in force on `day`."""
        return [d for d in self.ecfr if ap.admits(self.env[d], ap.Filters(as_of=day))]

    def fr_ev(self, f: _Fr) -> Evidence:
        return _ev(self.store, f.doc_id, *f.span)


def _cites_out(g: _Gov, v: _Version | None, section: str) -> _Gold:
    out = _Gold()
    if v is not None:
        for p, x, target in v.cites:
            if _section_ref(p) == section and target != section:
                out.add(answer_key("provision", target), _ev(g.store, v.doc_id, x.start, x.end))
    return out


def _gov_gold(g: _Gov, template: str, params: dict) -> _Gold:
    out = _Gold()
    if template in ("cites_out", "cites_in", "exception_then_cites"):
        section = params["section"]
        v = g.holding(section, g.in_force)
        if v is None:
            return out
        if template == "cites_out":
            return _cites_out(g, v, section)
        if template == "cites_in":
            for p, x, target in v.cites:
                if target == section and _section_ref(p) != section:
                    out.add(answer_key("provision", _section_ref(p)),
                            _ev(g.store, v.doc_id, x.start, x.end))
            return out
        rules = load_structural_rules()
        cards = [p for p in v.cards if _section_ref(p) == section]
        reached: list[Provision] = []
        for c in cards:
            for r in rules:
                if (c.part, c.subpart) != (r["part"], r["subpart"]):
                    continue
                for t in r["targets"]:
                    reached += [q for q in v.provs if q is not c and _under(q.provision_id, t)]
        for q in reached:
            out.add(answer_key("provision", _section_ref(q)), _ev(g.store, v.doc_id, q.start,
                                                                   q.end))
        targets = {(q.start, q.end) for q in reached}
        for p, x, target in v.cites:
            if (p.start, p.end) in targets:
                out.add(answer_key("provision", target), _ev(g.store, v.doc_id, x.start, x.end))
        return out
    if template == "asof_cites":
        section, day = params["section"], date.fromisoformat(params["as_of"])
        return _cites_out(g, g.holding(section, g.at(day)), section)
    if template == "waterway_sections":
        f = g.fr.get(params["document"])
        found = title_parts(f.title) if f is not None else None
        keys = {entity_key("waterways", k, _overrides("waterways")) for k in (found or ([],))[0]}
        keys.discard("")
        for d in g.in_force:
            if ap.chain_of(g.store.source(d)) != "ecfr:33:117":
                continue
            for s in ecfr_sections(g.store, d):
                text = heading_waterway_text(s.heading)
                if s.state is None or not text or text.strip("[]. ").casefold() == "reserved":
                    continue
                if entity_key("waterways", text, _overrides("waterways")) in keys:
                    out.add(answer_key("provision", f"33 CFR {s.section}"),
                            _ev(g.store, d, *s.heading_span))
        return out
    if template == "amends_between":
        part = entity_key("cfr_parts", params["part"], _overrides("cfr_parts"))
        start, end = date.fromisoformat(params["start"]), date.fromisoformat(params["end"])
        for f in g.fr.values():
            if f.type == "Rule" and part in f.parts and f.took_effect is not None \
                    and start <= f.took_effect <= end:
                out.add(f.number, g.fr_ev(f))
        return out
    if template == "docket_predecessor":
        f = g.fr.get(params["document"])
        if f is None or f.published is None:
            return out
        for o in g.fr.values():
            if o.number != f.number and o.dockets & f.dockets and o.published is not None \
                    and o.published < f.published:
                out.add(o.number, g.fr_ev(o))
        return out
    if template == "agency_part":
        agency = entity_key("agencies", params["agency"], _overrides("agencies"))
        part = entity_key("cfr_parts", params["part"], _overrides("cfr_parts"))
        for f in g.fr.values():
            if agency in f.agencies and part in f.parts and f.published is not None \
                    and f.published.year == int(params["year"]):
                out.add(f.number, g.fr_ev(f))
        return out
    raise ValueError(f"unknown gov template {template!r}")


def _months(first: date, last: date) -> list[tuple[int, int]]:
    out, (y, m) = [], (first.year, first.month)
    while (y, m) <= (last.year, last.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _shift(y: int, m: int, k: int) -> tuple[int, int]:
    n = y * 12 + (m - 1) + k
    return n // 12, n % 12 + 1


def _gov_candidates(g: _Gov, template: str) -> list[dict]:
    """Every parameter set of `template` the sources give (before the gold-size rule)."""
    out: list[dict] = []
    if template in ("cites_out", "cites_in", "exception_then_cites"):
        rules = load_structural_rules()
        for d in g.in_force:
            v = g.version(d)
            for section, provs in v.sections.items():
                if template == "exception_then_cites" and not any(
                        (p.part, p.subpart) == (r["part"], r["subpart"]) for p in provs
                        if p in v.cards for r in rules):
                    continue
                params = {"section": section, "heading": v.headings[section]}
                if template == "cites_in":
                    params["refs"] = sorted({p.provision_id for p in provs})
                out.append(params)
    elif template == "asof_cites":
        for d in g.older:
            v = g.version(d)
            day = g.env[d].valid_from
            if day is None:
                continue
            for section in v.sections:
                out.append({"section": section, "heading": v.headings[section],
                            "as_of": day.isoformat()})
    elif template in ("docket_predecessor", "waterway_sections"):
        for f in g.fr.values():
            if template == "docket_predecessor" and f.dockets:
                out.append({"document": f.number})
            elif template == "waterway_sections" and (found := title_parts(f.title)) \
                    and found[0]:
                out.append({"document": f.number, "title": f.title})
    elif template == "amends_between":
        dates: dict[str, list[date]] = {}
        labels: dict[str, str] = {}
        for f in g.fr.values():
            if f.type != "Rule" or f.took_effect is None:
                continue
            for key, label in f.parts.items():
                dates.setdefault(key, []).append(f.took_effect)
                labels.setdefault(key, label)
        for key, days in dates.items():
            first = date(*_shift(min(days).year, min(days).month, -11), 1)
            for y, m in _months(first, max(days)):
                for n in WINDOW_MONTHS:
                    ly, lm = _shift(y, m, n - 1)
                    out.append({"part": labels[key], "start": date(y, m, 1).isoformat(),
                                "end": date(ly, lm, calendar.monthrange(ly, lm)[1]).isoformat()})
    elif template == "agency_part":
        for f in g.fr.values():
            if f.published is None:
                continue
            for name in f.agencies.values():
                for label in f.parts.values():
                    out.append({"agency": name, "part": label, "year": f.published.year})
    else:
        raise ValueError(f"unknown gov template {template!r}")
    return out


# -- research sources ------------------------------------------------------------------------------


@dataclass
class _Paper:
    id: str
    title: str
    title_ev: Evidence
    topics: set[str] = field(default_factory=set)
    authors: dict[str, Evidence] = field(default_factory=dict)    # author key -> evidence
    venues: dict[str, tuple[str, Evidence]] = field(default_factory=dict)


def _display(raw: str) -> str:
    return raw.strip(string.punctuation.replace('"', "") + " ") or raw


@cache
def _citation_rules(path: Path = PATTERNS_PATH) -> dict:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))["citations"]
    return {"scan": cfg["scan"], "trailing": cfg["doi_trailing"],
            **{k: re.compile(v) for k, v in cfg["patterns"].items()}}


class _Research:
    def __init__(self, store: Store):
        self.store = store
        self.papers: dict[str, _Paper] = {}
        self.names: dict[str, str] = {}            # author key -> display name
        self.cites: dict[str, dict[str, Evidence]] = {}   # cited id -> {citing id: evidence}
        arxiv: dict[str, set[str]] = {}
        doi: dict[str, set[str]] = {}
        files: dict[str, set[str]] = {}
        for d in store.doc_ids():
            if store.source(d).uri != PAPERS_URI:
                continue
            text = store.text(d)
            for row, (start, end) in _csv_rows_with_spans(text):
                self._row(d, text, row, start, end)
                pid = _row_id(row)
                for index, value in ((arxiv, (row.get("arxiv_id") or "").strip()),
                                     (doi, (row.get("doi") or "").strip().lower()),
                                     (files, f"file://{row['local_file']}"
                                      if row.get("local_file") else "")):
                    if value:
                        index.setdefault(value, set()).add(pid)
        self._citations(arxiv, doi, files)

    def _field(self, d: str, text: str, start: int, end: int, column: str) -> Evidence:
        f = manifest_field(text, start, end, column)
        if f is None or not f.value:
            return _ev(self.store, d, start, end)
        return _ev(self.store, d, *f.span(0, len(f.value)))

    def _row(self, d: str, text: str, row: dict, start: int, end: int) -> None:
        pid = _row_id(row)
        p = self.papers.get(pid)
        if p is None:
            p = self.papers[pid] = _Paper(pid, row.get("title") or pid,
                                          self._field(d, text, start, end, "title"))
        if row.get("topic"):
            p.topics.add(row["topic"])
        venue = row.get("venue") or ""
        if key := entity_key("venues", venue, _overrides("venues")):
            p.venues.setdefault(key, (venue, self._field(d, text, start, end, "venue")))
        found = author_tokens(text, start, end)
        if found is not None:
            located = [(name, _ev(self.store, d, a, b)) for name, a, b in found[0]]
        else:
            located = [(name, _ev(self.store, d, start, end))
                       for name in split_authors(row.get("authors", ""))[0]]
        for name, evidence in located:
            if key := entity_key("authors", name, _overrides("authors")):
                p.authors.setdefault(key, evidence)
                shown = _display(name)
                if key not in self.names or shown.encode() < self.names[key].encode():
                    self.names[key] = shown

    def _citations(self, arxiv: dict, doi: dict, files: dict) -> None:
        rules = _citation_rules()
        for d in self.store.doc_ids():
            src = self.store.source(d)
            citing = sorted(files.get(src.uri, ()))
            if not citing or rules["scan"].get(src.format) != "references":
                continue
            text = self.store.text(d)
            heads = list(rules["references_heading"].finditer(text))
            if not heads:
                continue
            start = heads[-1].end()
            hits = [(m.start(), m.end(), arxiv.get(m.group(1), set()))
                    for m in rules["arxiv"].finditer(text, start)]
            for m in rules["doi"].finditer(text, start):
                value = m.group(0).rstrip(rules["trailing"])
                hits.append((m.start(), m.start() + len(value), doi.get(value.lower(), set())))
            for a, b, cited in sorted(hits, key=lambda h: (h[0], h[1])):
                for p in sorted(cited):
                    for s in citing:
                        if s != p:
                            self.cites.setdefault(p, {}).setdefault(s, _ev(self.store, d, a, b))

    def key(self, name: str) -> str:
        return entity_key("authors", name, _overrides("authors"))


def _research_gold(r: _Research, template: str, params: dict) -> _Gold:
    out = _Gold()
    papers = sorted(r.papers.values(), key=lambda p: p.id)

    def add_paper(p: _Paper, evidence: Evidence | None = None) -> None:
        out.add(answer_key("paper", p.id), evidence or p.title_ev, p.title)

    if template == "coauthored":
        keys = {r.key(a) for a in params["authors"]}
        for p in papers:
            if keys <= set(p.authors):
                add_paper(p)
    elif template == "author_venues":
        k = r.key(params["author"])
        for p in papers:
            if k in p.authors:
                for vkey, (raw, evidence) in sorted(p.venues.items()):
                    out.add(vkey, evidence, raw)
    elif template == "topics_both":
        t1, t2 = params["topics"]
        first = {k for p in papers if t1 in p.topics for k in p.authors}
        second = {k for p in papers if t2 in p.topics for k in p.authors}
        for p in papers:
            if p.topics & {t1, t2}:
                for k, evidence in sorted(p.authors.items()):
                    if k in first and k in second:
                        out.add(k, evidence, r.names.get(k))
    elif template == "citing_in_topic":
        citing = r.cites.get(params["paper"], {})
        for p in papers:
            if p.id in citing and params["topic"] in p.topics:
                out.add(answer_key("paper", p.id), citing[p.id], p.title)
    elif template == "author_topic_papers":
        k = r.key(params["author"])
        for p in papers:
            if k in p.authors and params["topic"] in p.topics:
                add_paper(p)
    else:
        raise ValueError(f"unknown research template {template!r}")
    return out


def _research_candidates(r: _Research, template: str) -> list[dict]:
    papers = sorted(r.papers.values(), key=lambda p: p.id)
    topics = sorted({t for p in papers for t in p.topics})
    out: list[dict] = []
    if template == "coauthored":
        pairs = {(a, b) for p in papers for a in p.authors for b in p.authors if a < b}
        out = [{"authors": [r.names[a], r.names[b]]} for a, b in sorted(pairs)]
    elif template == "author_venues":
        out = [{"author": r.names[k]}
               for k in sorted({k for p in papers if p.venues for k in p.authors})]
    elif template == "topics_both":
        out = [{"topics": [a, b]} for a in topics for b in topics if a < b]
    elif template == "citing_in_topic":
        out = [{"paper": pid, "title": r.papers[pid].title, "topic": t}
               for pid in sorted(r.cites) if pid in r.papers for t in topics]
    elif template == "author_topic_papers":
        pairs = {(k, t) for p in papers for k in p.authors for t in p.topics}
        out = [{"author": r.names[k], "topic": t} for k, t in sorted(pairs)]
    else:
        raise ValueError(f"unknown research template {template!r}")
    return out


# -- the sources of a store, the gold of a parameter set ------------------------------------------


def _sources(corpus: str, store: Store):
    templates(corpus)
    return _Gov(store) if corpus == "gov" else _Research(store)


def _gold(src, template: str, params: dict) -> _Gold:
    if isinstance(src, _Gov):
        return _gov_gold(src, template, params)
    return _research_gold(src, template, params)


def gold_of(corpus: str, store: Store, template: str, params: dict
            ) -> tuple[list[str], list[Evidence]]:
    """(the gold ids, their evidence) of `template` with `params` over the raw sources of
    `store` (module docstring)."""
    g = _gold(_sources(corpus, store), template, params)
    return g.ids(), g.evidence()


def _names_its_answer(template: str, params: dict, ids: list[str]) -> bool:
    """Whether the gold holds an entity the question must name (a section citing itself)."""
    return "section" in params and answer_key("provision", params["section"]) in ids


# -- the draw --------------------------------------------------------------------------------------


def _key(params: dict) -> str:
    return json.dumps(params, sort_keys=True, ensure_ascii=False)


class _Pool:
    """The ranked candidates of one template, walked under the gold-size rule and the attempt
    bound (`DRAWS_PER_ITEM` per wanted item)."""

    def __init__(self, corpus: str, template: str, count: int, src, seed: int):
        cands = (_gov_candidates(src, template) if isinstance(src, _Gov)
                 else _research_candidates(src, template))
        unique = {_key(c): c for c in cands}
        self.cands = [unique[k] for k in sorted(
            unique, key=lambda k: (_rank(seed, f"{template}:{k}", 0, 0), k))]
        self.corpus, self.template, self.count, self.src = corpus, template, count, src
        self.cap = DRAWS_PER_ITEM * count
        self.i = self.attempts = self.redraws = self.rejected = 0
        self.sizes: list[int] = []

    def next(self) -> tuple[dict, _Gold] | None:
        while self.i < len(self.cands) and self.attempts < self.cap:
            params = self.cands[self.i]
            self.i += 1
            self.attempts += 1
            g = _gold(self.src, self.template, params)
            ids = g.ids()
            if not ids or len(ids) > MAX_GOLD or _names_its_answer(self.template, params, ids):
                self.redraws += 1
                continue
            return params, g
        return None

    def fail(self, got: int) -> GraphGoldenError:
        return GraphGoldenError(
            f"{self.corpus}-graph template {self.template}: {got} of {self.count} items after "
            f"{self.attempts} draw attempts ({self.redraws} redrawn for their gold size, "
            f"{self.rejected} phrasing(s) rejected; {len(self.cands)} candidates, at most "
            f"{self.cap} attempts): the template cannot fill its count")

    def report(self, drawn: int) -> dict:
        s = self.sizes or [0]
        return {"pool": len(self.cands), "drawn": drawn, "attempts": self.attempts,
                "redraws": self.redraws, "phrasing_rejected": self.rejected,
                "gold_sizes": {"min": min(s), "median": statistics.median(s), "max": max(s)}}


def _item(corpus: str, template: str, slot: int, params: dict, g: _Gold) -> GraphItem:
    item_id = f"{corpus}-graph-{slot:03d}"
    item = GraphItem(item_id=item_id, corpus=corpus, template=template, params=params,
                     question=None, answer_type=ANSWER_TYPES[template], gold_ids=g.ids(),
                     gold_evidence=g.evidence(),
                     as_of=_iso(params.get("as_of")) if template == "asof_cites" else None,
                     split=assign_split(item_id), prompt_version=None)
    item._answer_forms = list(g.forms)
    return item


def _pools(corpus: str, store: Store, seed: int) -> list[_Pool]:
    src = _sources(corpus, store)
    return [_Pool(corpus, t, n, src, seed) for t, n in templates(corpus).items() if n > 0]


def draw_items(corpus: str, store: Store, seed: int = SEED5, *, report: dict | None = None
               ) -> list[GraphItem]:
    """The unphrased items of `corpus` (`templates(corpus)` counts, in template order).
    GraphGoldenError when a template cannot fill its count. `report`, when given, receives per
    template: pool, drawn, attempts, redraws, gold_sizes (min, median, max)."""
    items: list[GraphItem] = []
    for pool in _pools(corpus, store, seed):
        got = 0
        while got < pool.count:
            drawn = pool.next()
            if drawn is None:
                raise pool.fail(got)
            items.append(_item(corpus, pool.template, len(items) + 1, *drawn))
            pool.sizes.append(len(items[-1].gold_ids))
            got += 1
        if report is not None:
            report[pool.template] = pool.report(got)
    return items


# -- phrasing --------------------------------------------------------------------------------------

_MONTHS = [calendar.month_name[i] for i in range(13)]


def _date_forms(d: date) -> list[str]:
    month, abbr = _MONTHS[d.month], calendar.month_abbr[d.month]
    return [d.isoformat(), f"{month} {d.day}, {d.year}", f"{abbr}. {d.day}, {d.year}",
            f"{abbr} {d.day}, {d.year}", f"{d.day} {month} {d.year}",
            f"{d.month}/{d.day}/{d.year}", f"{d.month:02d}/{d.day:02d}/{d.year}"]


def _long(d: date) -> str:
    return f"{_MONTHS[d.month]} {d.day}, {d.year}"


def _number_re(n: str) -> re.Pattern:
    return re.compile(rf"(?<![\w.]){re.escape(n.casefold())}(?!\w|\.\w)")


def _named(question: str, kind: str, forms: list[str]) -> bool:
    q = question.casefold()
    if kind == "number":
        return any(_number_re(f).search(q) for f in forms)
    if kind == "date":
        return any(f.casefold() in q for f in forms)
    bq = base_key(question)
    return any(re.search(rf"(?<!\w){re.escape(base_key(f))}(?!\w)", bq) for f in forms
               if base_key(f))


Entity = tuple[str, str, str, list[str]]       # (role, as shown, kind, accepted forms)


def _part_number(label: str) -> str:
    return label.split(" CFR ", 1)[1] if " CFR " in label else label


def _entities(item: GraphItem) -> list[Entity]:
    """The entities the question must name, in the order the message lists them."""
    p, t = item.params, item.template
    if t in ("cites_out", "cites_in", "exception_then_cites", "asof_cites"):
        out = [("section", p["section"], "number", [p["section"].split(" CFR ", 1)[1]])]
        if t == "asof_cites":
            day = date.fromisoformat(p["as_of"])
            out.append(("date", _long(day), "date", _date_forms(day)))
        return out
    if t in ("docket_predecessor", "waterway_sections"):
        return [("Federal Register document", p["document"], "number", [p["document"]])]
    if t == "amends_between":
        a, b = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
        part = p["part"].replace(" CFR ", " CFR part ", 1)
        return [("CFR part", part, "number", [_part_number(p["part"])]),
                ("first day", _long(a), "date", _date_forms(a)),
                ("last day", _long(b), "date", _date_forms(b))]
    if t == "agency_part":
        part = p["part"].replace(" CFR ", " CFR part ", 1)
        return [("agency", p["agency"], "name", [p["agency"]]),
                ("CFR part", part, "number", [_part_number(p["part"])]),
                ("year", str(p["year"]), "number", [str(p["year"])])]
    if t == "coauthored":
        return [("author", a, "name", [a]) for a in p["authors"]]
    if t == "author_venues":
        return [("author", p["author"], "name", [p["author"]])]
    if t == "topics_both":
        return [("topic", x, "name", [x]) for x in p["topics"]]
    if t == "citing_in_topic":
        return [("paper", p["title"], "name", [p["title"], p["paper"]]),
                ("topic", p["topic"], "name", [p["topic"]])]
    if t == "author_topic_papers":
        return [("author", p["author"], "name", [p["author"]]),
                ("topic", p["topic"], "name", [p["topic"]])]
    raise ValueError(f"unknown template {t!r}")


_ASK = {
    "amends_between": "the final rules (Federal Register documents of type Rule) that amend the "
                      "CFR part and took effect from the first day through the last day",
    "cites_out": "the other sections of the Code of Federal Regulations that the section, as in "
                 "force now, cross-references",
    "cites_in": "the other sections of the Code of Federal Regulations, as in force now, that "
                "cross-reference the section",
    "exception_then_cites": "the sections whose general rules the section is an exception to, "
                            "together with the sections those general rules cross-reference "
                            "(the regulations in force now)",
    "docket_predecessor": "the Federal Register documents of the same rulemaking docket as the "
                          "document that were published before it",
    "waterway_sections": "the sections of 33 CFR part 117 in force now that govern the waterway "
                         "(or waterways) named in the title of the Federal Register document",
    "asof_cites": "the other sections of the Code of Federal Regulations that the section "
                  "cross-referenced in the version in force on the date",
    "agency_part": "the Federal Register documents issued by the agency that concern the CFR "
                   "part and were published in the year",
    "coauthored": "the research papers the two authors wrote together",
    "author_venues": "the venues (journals, conferences or preprint servers) where the author's "
                     "research papers appeared",
    "topics_both": "the authors who have a research paper in each of the two topics",
    "citing_in_topic": "the research papers of the topic whose reference lists cite the paper",
    "author_topic_papers": "the research papers of the author in the topic",
}
_ANSWER = {"provision": "sections of the Code of Federal Regulations",
           "fr_document": "Federal Register document numbers", "paper": "research papers",
           "author": "author names", "venue": "venue names"}


def phrasing_message(item: GraphItem) -> str:
    """The phrasing call's user message: the template, what the set is, the answer type and
    the entities to name, never an answer."""
    lines = [f"Template: {item.template}", f"The set: {_ASK[item.template]}.",
             f"The answer is a list of {_ANSWER[item.answer_type]}.",
             "Entities the question must name:"]
    lines += [f"- {role}: {shown}" for role, shown, _, _ in _entities(item)]
    if "heading" in item.params:
        lines.append(f"Context (the section's heading): {item.params['heading']}")
    if item.template == "waterway_sections" and item.params.get("title"):
        lines.append(f"Context (the document's title): {item.params['title']}")
    return "\n".join(lines)


def _answer_numbers(item: GraphItem) -> list[str]:
    if item.answer_type == "provision":
        return [k.split(" CFR ", 1)[1] for k in item.gold_ids if " CFR " in k]
    if item.answer_type in ("fr_document", "paper"):
        return [k for k in item.gold_ids if not k.startswith("url:")]
    return []


def question_reason(item: GraphItem, question: str) -> str | None:
    """Why a phrasing of `item` is rejected, or None: a missing required entity, an answer
    stated (its number, or its name or title), or a 6-gram of the gold evidence."""
    for role, shown, kind, forms in _entities(item):
        if not _named(question, kind, forms):
            return f"missing entity: {role} {shown}"
    if any(_named(question, "name", [f]) for f in item._answer_forms):
        return "states an answer"
    source = "\n".join(e.quote for e in item.gold_evidence)
    reason = leak_reason(question, source, "", _answer_numbers(item))
    if reason == "number":
        return "states an answer"
    return reason


def load_prompt() -> str:
    return resources.files("adr_eval.golden").joinpath(_PROMPT).read_text(encoding="utf-8")


def _phrase_one(item: GraphItem, client, system: str, calls: Counter
                ) -> tuple[GraphItem | None, dict | None]:
    row = {"item_id": item.item_id, "corpus": item.corpus, "template": item.template,
           "params": item.params}
    try:
        c = client.complete(system, phrasing_message(item), max_tokens=MAX_TOKENS, repeat=0,
                            cache_failures=True)
    except CachedFailure:
        calls["failed"] += 1
        return None, {**row, "reason": "input rejected", "question": None}
    calls["cached" if c.cached else "made"] += 1
    try:
        question = _reply(c.text, ("question",), ("question",))["question"].strip()
    except ModelOutputError:
        return None, {**row, "reason": "malformed phrasing", "question": None}
    reason = question_reason(item, question)
    if reason is not None:
        return None, {**row, "reason": reason, "question": question}
    kept = item.model_copy(update={"question": question, "prompt_version": PROMPT_VERSION})
    kept._answer_forms = list(item._answer_forms)
    return kept, None


def phrase(items: list[GraphItem], client) -> tuple[list[GraphItem], list[dict]]:
    """(the items whose phrasing passed, the rejected phrasings): one cached call per item.
    `client` is a cached client (or a `MeteredClient` over one); a budget stop and a model
    failure other than a stored input rejection propagate."""
    system = load_prompt()
    calls: Counter = Counter()
    kept: list[GraphItem] = []
    rejected: list[dict] = []
    for item in items:
        ok, bad = _phrase_one(item, client, system, calls)
        if ok is not None:
            kept.append(ok)
        else:
            rejected.append(bad)
    return kept, rejected


def generate(corpus: str, store: Store, client, seed: int = SEED5, *, limit: int | None = None,
             report: dict | None = None, on_plan: Callable[[dict], None] | None = None
             ) -> tuple[list[GraphItem], list[dict]]:
    """(the phrased items of `corpus`, the rejected phrasings in draw order). Each template's
    slots are filled in rank order; a rejected phrasing redraws the slot from the template's
    pool (same id). GraphGoldenError when a template cannot fill its count. `report`, when
    given, receives per template the draw report (`draw_items`) with `phrasing_rejected`, and
    `calls` (made, cached, failed); `on_plan`, when given, gets {template: pool size, count}
    before the first call. With `limit` (a canary), generation stops after that many items, so
    a limited run gives the first items of the full one."""
    pools = _pools(corpus, store, seed)
    if on_plan is not None:
        on_plan({p.template: {"pool": len(p.cands), "count": p.count} for p in pools})
    system = load_prompt()
    calls = Counter(made=0, cached=0, failed=0)
    items: list[GraphItem] = []
    rejected: list[dict] = []
    for pool in pools:
        if limit is not None and len(items) >= limit:
            break
        got = 0
        while got < pool.count and (limit is None or len(items) < limit):
            slot = len(items) + 1
            while True:
                drawn = pool.next()
                if drawn is None:
                    raise pool.fail(got)
                ok, bad = _phrase_one(_item(corpus, pool.template, slot, *drawn), client,
                                      system, calls)
                if ok is not None:
                    break
                pool.rejected += 1
                rejected.append(bad)
            items.append(ok)
            pool.sizes.append(len(ok.gold_ids))
            got += 1
        if report is not None:
            report[pool.template] = pool.report(got)
    if report is not None:
        report["calls"] = dict(calls)
    return items, rejected


# -- verification ----------------------------------------------------------------------------------


def verify_items(corpus: str, store: Store, items: list[GraphItem]) -> list[tuple[str, str]]:
    """(item id, reason) for every item that fails: an unknown template or answer type, gold or
    evidence that is not what the raw sources give now, evidence that does not re-slice, a
    split other than `assign_split`'s, a wrong `as_of`, no phrasing or another prompt version,
    a phrasing the checks reject, a repeated id; and (template, reason) for a template whose
    item count is not its count."""
    src = _sources(corpus, store)
    wanted = templates(corpus)
    out: list[tuple[str, str]] = []
    seen: Counter = Counter(i.item_id for i in items)
    for item in items:
        if item.template not in wanted:
            out.append((item.item_id, f"unknown template {item.template!r}"))
            continue
        if seen[item.item_id] > 1:
            out.append((item.item_id, "repeated item id"))
        if item.answer_type != ANSWER_TYPES[item.template]:
            out.append((item.item_id, f"answer type {item.answer_type}"))
        g = _gold(src, item.template, item.params)
        if g.ids() != item.gold_ids or g.evidence() != item.gold_evidence:
            out.append((item.item_id, "gold ids or evidence differ from the raw sources"))
        if any(store.text(e.doc_id)[e.char_start:e.char_end] != e.quote
               for e in item.gold_evidence):
            out.append((item.item_id, "gold evidence does not re-slice"))
        if item.split != assign_split(item.item_id):
            out.append((item.item_id, f"split {item.split} is not assign_split's"))
        want_as_of = _iso(item.params.get("as_of")) if item.template == "asof_cites" else None
        if item.as_of != want_as_of:
            out.append((item.item_id, f"as_of {item.as_of} is not {want_as_of}"))
        if item.question is None or item.prompt_version != PROMPT_VERSION:
            out.append((item.item_id, "not phrased with " + PROMPT_VERSION))
        else:
            checked = item.model_copy()
            checked._answer_forms = list(g.forms)
            if (reason := question_reason(checked, item.question)) is not None:
                out.append((item.item_id, f"phrasing: {reason}"))
    have = Counter(i.template for i in items)
    for t, n in wanted.items():
        if have[t] != n:
            out.append((t, f"{have[t]} items, not {n}"))
    return out


# -- files -----------------------------------------------------------------------------------------


def _line(obj: dict) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n"


def write_items(directory: Path, items: list[GraphItem], rejected: list[dict]) -> None:
    """`items.jsonl` (sorted by id) and `rejected.jsonl` (in draw order) under `directory`."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "items.jsonl").write_text(
        "".join(_line(i.model_dump(mode="json"))
                for i in sorted(items, key=lambda i: i.item_id)), encoding="utf-8")
    (directory / "rejected.jsonl").write_text("".join(_line(r) for r in rejected),
                                              encoding="utf-8")


def load_items(path: Path) -> list[GraphItem]:
    """The items of an `items.jsonl`."""
    return [GraphItem.model_validate_json(line)
            for line in jsonl_lines(Path(path).read_text(encoding="utf-8"))]
