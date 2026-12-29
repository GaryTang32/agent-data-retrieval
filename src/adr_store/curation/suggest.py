"""`adr curate suggest`: proposals that code can work out from an audit's findings (Phase 6 spec
§7). They are made by `system:suggest`, which is no steward and can never be one; a person decides.

- A dead reference: when one typing error in it explains it, its target (`corrected_target`); else,
  when its section is there and the paragraph is not, a waiver, since the source is at fault. That
  holds for the section as this store reads it: a paragraph that is a heading in the source is not
  read as one, so a person looks at the source first.
- A temporary rule without an end: the end that its dates state (`end_date`); a waiver when it only
  lists rules that have expired (`lists_expired`).
Every other finding is left to a person. What a person has decided is not proposed again.

The rules are fixed and narrow, since a wrong date or target is worse than none: in doubt there is
no suggestion, and a person reads the source. The patterns were written, and tested on made-up
sentences, before they were run on a real store; what was added since only refuses.

**The end of a temporary rule** (`end_date`) is read from the stored text of its `dates` alone, one
sentence at a time. The sentence must begin with "This [temporary, final, ...] rule" (or deviation,
regulation, section, zone, area) as the subject of what ends, with nothing but the start of the
period in between (`_SUBJECT`, `_PERIOD`), and say
- "is effective (or: in effect, in force) ... until|through <date>", or "... <start> to <date>";
- "expires|will expire on <date>";
- "applies <date> through <date>", or "applies from <time> on <date> to|until <time> on <date>".
A date is a month's full name, day and year, or an ISO date. **The day it names is the last day in
force, so the end is the day after it**, for "until", "to" and "expires" as for "through", and
whatever the time of day: `applicability.temporary_end` reads a rule so, and a rule that ends at
12:01 a.m. on a day counts for all of that day in both.

A sentence on comments, meetings, publication, actual notice or another rule is passed over
(`_ELSEWHERE`). In the others every last date counts, and there is no end when
- two of them differ, a date is impossible, or a later day is named beside the last one;
- the sentence makes it doubtful: a negation, a delay, a condition, an exception (`_DOUBT`), a new
  clause (`_NEW_CLAUSE`), hours of enforcement only, or a date of publication;
- it is the end of one section, and the text says of something else that it is effective.
Whatever the sentence, there is none either when any part of the text, also one that is passed over,
- names a later day, month or year, in any usual form (`_later`);
- holds a word that tells of more than one plain period (`_REFUSED`: an extension, compliance,
  comments, "each", "Mondays"), or gives an end and speaks of enforcement;
- or when the sentence has a second scope ("for ..., and for ...")."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from adr_store.applicability import _FIRST_SENTENCE_END
from adr_store.curation.audit import Caller, audit
from adr_store.curation.model import Check, Finding, Proposal, Span
from adr_store.curation.proposals import (
    Status,
    all_entries,
    content_of,
    propose,
    timestamp,
    validate,
)
from adr_store.curation.shape import CurationError
from adr_store.curation.view import View, reading
from adr_store.store import Store
from adr_store.units.ecfr import Provision, provisions

PROPOSER = "system:suggest"
CHECKED: tuple[Check, ...] = ("dead_reference", "open_ended")    # those with suggestions
OPERATOR = Caller(None, None, True, None)
AROUND = 1500           # characters
_WEIGHT: tuple[Status, ...] = ("rejected", "withdrawn", "approved", "open")

# -- the end of a temporary rule -------------------------------------------------------------------

_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December")
_MONTH_DAY = rf"\b(?:{'|'.join(_MONTHS)})\s+\d{{1,2}}\b"
_DATE = rf"(?:{_MONTH_DAY}\s*,?\s*\d{{4}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}(?![\d-]))"
_ZONE = (r"\(?\b(?:local(?:\s+time)?|[ECMPAH][SD]?T|\w+\s+(?:standard|daylight)\s+time)\b\)?")
_TIME = (r"(?:\b\d{1,2}(?:[:.]\d{2})?\s*[ap]\.?\s?m\b\.?|\b\d{4}(?:\s+hours)?\b"
         rf"|\b(?:12\s+)?(?:noon|midnight)\b)(?:,?\s*{_ZONE})?")
_WEEKDAY = r"(?:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\s*,?\s+)?"
_ON = rf"(?:(?:on|of)\s+)?{_WEEKDAY}"
_LAST = rf"(?:(?:at\s+)?(?P<time>{_TIME})\s*,?\s+)?{_ON}(?P<date>{_DATE})"

_END = re.compile(rf"\b(?:(?P<by>until|through|to)\s+(?:and\s+including\s+)?"
                  rf"|(?P<expires>(?:will\s+)?expires?)\s+){_LAST}", re.IGNORECASE)
# what stands directly before "to" or "through" in a stated period: a time, a day or both
_START = re.compile(
    rf"(?P<from>\bfrom\s+)?(?:(?P<time>{_TIME})\s*,?\s+)?{_ON}(?P<day>{_DATE}|{_MONTH_DAY})"
    rf"(?:\s*,?\s+(?:at\s+)?(?P<time2>{_TIME}))?\s*,?\s*$"
    rf"|(?:\bfrom\s+)?(?P<only>{_TIME})\s*,?\s*$", re.IGNORECASE)
_EFFECTIVE = re.compile(r"\b(?:effective|in\s+effect|in\s+force)\b", re.IGNORECASE)
# "effective on D, and permits are good until E": E is the end of something else
_NEW_CLAUSE = re.compile(r"\b(?:and|but|while|although|whereas)\s+(?!\s|$|(?:is|will|shall|"
                         r"remains?|continues?|applies|from)\b)", re.IGNORECASE)
_RULE = re.compile(r"§|\b(?:rules?|regulations?|zones?|areas?|deviations?|amendments?|sections?|"
                   r"restrictions?|it)\b", re.IGNORECASE)
_NO_WORDS = re.compile(r"\W*(?:dates?\b\W*)?", re.IGNORECASE)      # a heading at most

_NOUN = (r"(?:rules?|regulations?|zones?|areas?|deviations?|amendments?|documents?|notices?)\b")
_ELSEWHERE = re.compile(
    r"\b(?:comments?|commenters?|hearings?|meetings?|requests?|petitions?|applications?|"
    r"objections?|submissions?)\b"
    r"|(?<!\bwithout )\bactual\s+notice\b"
    r"|\b(?:replac|supersed|cancel|withdr[ae]w|rescind|revok)\w*"
    r"|\b\d+\s+FR\s+\d+"
    r"|\b(?:was|were|had\s+been)\s+(?:effective|in\s+effect|in\s+force)\b"
    r"|\b(?:previous|prior|earlier|former|preceding|existing|original|another|other)\s+"
    rf"(?:(?!this\b)\w+\s+){{0,3}}?{_NOUN}"
    rf"|\bthat\s+(?:temporary\s+|interim\s+|final\s+)*{_NOUN}"
    rf"|\b{_NOUN}\s*,?\s+(?:(?:that|which)\s+was\s+|previously\s+|we\s+)?(?:published|issued)\b",
    re.IGNORECASE)
_PUBLISHED = re.compile(r"\bpubli(?:sh|ca)\w*", re.IGNORECASE)
_DOUBT = re.compile(
    r"\b(?:not|never|no\s+(?:longer|earlier|sooner|later)|at\s+least|except|if|whichever\s+(?:\w+\s+)"
    r"later|or\s+later|expected|anticipated|approximately|tentative\w*|delay\w*|postpon\w*|"
    r"defer\w*|stay(?:s|ed)?|suspend\w*|suspension)\b"
    r"|\beffective\s+dates?\b[^;]*\b(?:extended|changed|moved)\b", re.IGNORECASE)
_ENFORCED = re.compile(r"\benforce\w*", re.IGNORECASE)
_PART = re.compile(r"§|\b(?:sections?|paragraphs?|amendments?|instructions?)\b", re.IGNORECASE)

_LISTS = re.compile(r"\b(?:lists?|listed|listing)\b", re.IGNORECASE)
_RULES = re.compile(r"\b(?:rules|regulations|zones|areas|deviations)\b", re.IGNORECASE)
_EXPIRED = re.compile(
    r"\b(?:(?<!\bwill )(?:have|has|had|having)\s+(?:(?:already|since|all|now)\s+)*"
    r"(?:expired|ended|terminated)"
    r"|(?:was|were)\s+(?:(?:already|since|all)\s+)*(?:expired|terminated)"
    r"|expired\s+(?:temporary|safety|security|special|rules|regulations|before|between)"
    r"|(?:are|is|were|was)\s+no\s+longer\s+(?:effective|in\s+effect|in\s+force))\b",
    re.IGNORECASE)
# since ruling 34: what only refuses
_REFUSED = re.compile(
    r"\b(?:exten[ds]\w*|amend\w*|compl(?:ian|y|ie)\w*|comment\w*|docket\w*|record\w*|clearance\w*|"
    r"approv\w*|whichever|every|each|daily|nightly|weekly|monthly|annually|yearly|"
    r"(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)days|weekdays|weekends|indefinite\w*|permanent\w*|"
    r"delay\w*|stay\w*|withdr[ae]w\w*)\b", re.IGNORECASE)
_SCOPES = re.compile(r"\bfor\b.*\b(?:and|but|while)\b.*\bfor\b", re.IGNORECASE | re.DOTALL)
_SUBJECT = re.compile(
    r"\W*(?:dates?\b\W*)?this\s+(?:(?:temporary|final|interim|emergency|direct|safety|security|"
    r"special|local|regulated|navigation)\s+)*(?:rule|deviation|regulation|section|zone|area)\s+",
    re.IGNORECASE)
_SAYS = (r"(?:(?:is|will\s+be|shall\s+be|remains?|will\s+remain)\s+(?:effective|in\s+effect|"
         r"in\s+force)|applies|will\s+apply)\b")
# atomic and possessive: a text that does not fit is given up at once
_PERIOD = re.compile(
    rf"(?>{_SAYS}(?>[\s,]|{_ON}(?:{_DATE}|{_MONTH_DAY})|{_TIME}|without\s+actual\s+notice\b"
    rf"|(?:from|on|at|to|beginning|starting|immediately)\b|and\b(?:\s+{_SAYS})?)*+)?+",
    re.IGNORECASE)
_ABBREVIATED = re.compile(
    r"\b(?:St|Nos?|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec|[A-Z])\.\s*$", re.IGNORECASE)
_ANY_MONTH = rf"\b(?P<month>{'|'.join(_MONTHS)}|Sept|{'|'.join(m[:3] for m in _MONTHS)})\b\.?"
_ANY_DAY = r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\b"
_ANY_DATE = [re.compile(p, re.IGNORECASE) for p in (
    rf"{_ANY_MONTH}\s*{_ANY_DAY}(?!\s*,?\s*\d{{4}})",                   # no year: that of the end
    rf"{_ANY_MONTH}\s*{_ANY_DAY}\s*,?\s*(?P<year>\d{{4}})\b",
    rf"\b{_ANY_DAY}\s*(?:of\s+)?{_ANY_MONTH}\s*,?\s*(?P<year>\d{{4}})\b",
    rf"{_ANY_MONTH}\s*,?\s*(?P<year>\d{{4}})\b",
    r"\b(?P<year>\d{4})[-/](?P<number>\d{1,2})[-/](?P<day>\d{1,2})(?![\d-])",
    r"\b(?P<number>\d{1,2})[-/.](?P<day>\d{1,2})[-/.](?P<year>\d{4}|\d{2})\b",
    r"\b(?P<year>(?:19|20)\d{2})\b")]
_ON_NOW = re.compile(
    r"\b(?:still|currently|remains?|continues?|will|tak(?:es?|ing)\s+effect|"
    r"(?:is|are|being)\s+(?:\w+\s+)?enforced|"
    r"add(?:s|ed|ing|itions?)?|remov\w*|delet\w*|insert\w*|revis\w*|correct\w*|updat\w*|amend\w*|"
    r"withdr[ae]w\w*|not|none|never|some|most|many)\b", re.IGNORECASE)
_WAS_ON = re.compile(r"\b(?:became|were|was|had\s+been|no\s+longer)\s+$", re.IGNORECASE)
_THEY = re.compile(r"\s*(?:all|each|these|they)\b", re.IGNORECASE)
_OTHERS = re.compile(r"\b(?:not|none|never|some|most|many|comments?|previous|replac\w*|"
                     r"supersed\w*)\b", re.IGNORECASE)


def _plain(text: str, start: int, end: int) -> str:
    """The range of a JSON string as the text it stands for, of the same length: an escape is as
    many characters, a space for each that it is not."""
    return re.sub(r"\\(?:u[0-9A-Fa-f]{4}|.)",
                  lambda m: m[0][-1].rjust(len(m[0])) if m[0][1] in '"\\/' else " " * len(m[0]),
                  text[start:end], flags=re.DOTALL)


def _sentences(text: str) -> Iterator[tuple[int, str]]:
    """Each sentence with its place, split as `temporary_end` splits off the first."""
    at = 0
    for m in _FIRST_SENTENCE_END.finditer(text):
        yield at, text[at:m.end()]
        at = m.end()
    yield at, text[at:]


def _day(text: str, year: int | None = None) -> date | None:
    """The day that a match of `_DATE` names, or in `year` that of `_MONTH_DAY`; None for one that
    is not in the calendar."""
    try:
        if text[0].isdigit():
            return date.fromisoformat(text)
        month, *numbers = re.findall(r"\w+", text)
        return date(int(numbers[1]) if year is None else year,
                    [m.lower() for m in _MONTHS].index(month.lower()) + 1, int(numbers[0]))
    except ValueError:
        return None


def _whole_sentences(text: str) -> list[tuple[int, str]]:
    """Each sentence with its place, where an abbreviation ends none. The pieces of `_sentences` can
    begin after one, inside a sentence, whose subject they then lack."""
    out, at = [], 0
    for m in _FIRST_SENTENCE_END.finditer(text):
        if _ABBREVIATED.search(text[max(at, m.start() - 8):m.end()]) is None:
            out.append((at, text[at:m.end()]))
            at = m.end()
    return [*out, (at, text[at:])]


def _later(text: str, day: date) -> bool:
    """Whether `text` names a day, a month or a year after `day`, or a day that is not in the
    calendar, in any usual form. Of 1/7/2026 both readings count, and a day without a year is one in
    the year of `day`, also when it is the first day of a period that began the year before."""
    for pattern in _ANY_DATE:
        for m in pattern.finditer(text):
            got = m.groupdict()
            year = int(got["year"]) if got.get("year") else day.year
            year += 2000 * (year < 100)
            month = [m[:3].lower() for m in _MONTHS].index(got["month"][:3].lower()) + 1 if (
                got.get("month")) else int(got["number"]) if got.get("number") else None
            if month is None or got.get("day") is None:
                if (year, month or 0) > (day.year, day.month if month else 0):
                    return True
                continue
            days = set()
            for a, b in {(month, int(got["day"]))} | (
                    {(int(got["day"]), month)} if got.get("number") else set()):
                with suppress(ValueError):
                    days.add(date(year, a, b))
            if not days or max(days) > day:
                return True
    return False


def _refused(text: str, day: date, last: int) -> bool:
    """Whether the whole `text` leaves a doubt that `day` is the last day of the rule, as the
    statement of it at `last`, a match of `_END`, says (module docstring). It only refuses."""
    sentences = _whole_sentences(text)
    if _REFUSED.search(text) or _later(text, day) or any(
            _ENFORCED.search(s) and _END.search(s) for _, s in sentences):
        return True
    at, s = [(at, s) for at, s in sentences if at <= last][-1]
    subject = _SUBJECT.match(s)
    return subject is None or _SCOPES.search(s) is not None or (
        _PERIOD.fullmatch(text[at + subject.end():last]) is None)


def _said_from(s: str, m: re.Match) -> int | None:
    """Where in sentence `s` the statement begins that ends with `m`, a match of `_END`, when that
    is the last day of the rule in one of the accepted forms (module docstring); else None."""
    before = s[:m.start()]
    if _DOUBT.search(s) or _PUBLISHED.search(s, m.end()):
        return None
    if m["expires"]:
        about = _RULE.search(before) and not re.search(r"(?i)\bapproval|\bauthori[tz]", before)
        return m.start() if about else None
    period = _START.search(before)
    effective = [x.start() for x in _EFFECTIVE.finditer(before)]
    if effective:
        if _NEW_CLAUSE.search(before, effective[-1]) or (m["by"].lower() == "to" and not period):
            return None
        return effective[-1]
    if period is None or period["day"] is None or _ENFORCED.search(s):
        return None
    words = before[:period.start()]
    if not (_NO_WORDS.fullmatch(words) or _RULE.search(words)):
        return None
    timed = period["from"] and (period["time"] or period["time2"]) and m["time"]
    return period.start() if timed or m["by"].lower() == "through" else None


def end_date(text: str, start: int, end: int) -> tuple[date, int, int] | None:
    """The end of validity (exclusive) that the `dates` of a temporary rule state, at `start` to
    `end` of its stored text, and the span of `text` that states it; None when they state none, or
    leave a doubt (module docstring)."""
    plain = _plain(text, start, end)
    if _expired_list(plain):
        return None
    considered = [(at, s) for at, s in _sentences(plain)
                  if not _ELSEWHERE.search(s)
                  and (_EFFECTIVE.search(s) or not _PUBLISHED.search(s))]
    days = [_day(d) for _, s in considered for d in re.findall(_DATE, s, re.IGNORECASE)]
    ends = [(at, s, m) for at, s in considered for m in _END.finditer(s)]
    last = {_day(m["date"]) for _, _, m in ends}
    if None in days or len(last) != 1:
        return None
    day, = last
    if day is None or day == date.max or any(d is not None and d > day for d in days):
        return None
    said = [(at, s, m, begin) for at, s, m in ends if (begin := _said_from(s, m)) is not None]
    if not said:
        return None
    at, s, m, begin = said[0]
    # a day without its year, after the last one: "with a rain date of June 4"
    later = [_day(x[0], day.year) for a, t in considered if a >= at
             for x in re.finditer(rf"{_MONTH_DAY}(?!\s*,?\s*\d{{4}}\b)", t, re.IGNORECASE)
             if a > at or x.start() >= m.end()]
    if any(d is None or d > day for d in later):
        return None
    if _PART.search(s) and sum(len(_EFFECTIVE.findall(t)) for _, t in considered) > len(ends):
        return None
    if _refused(plain, day, at + m.start()):
        return None
    return day + timedelta(days=1), start + at + begin, start + at + m.end()


def _expired_list(text: str) -> bool:
    """Whether a sentence of `text` that names a list of rules, or one on all of them, says that
    they have expired."""
    said = [s for _, s in _sentences(text) if not _OTHERS.search(s)]
    lists = [s for s in said if _LISTS.search(s) and _RULES.search(s)]
    return any(_EXPIRED.search(s) for s in lists + [s for s in said if _THEY.match(s)] if lists)


def lists_expired(text: str, start: int, end: int) -> bool:
    """Whether the `dates` at `start` to `end` of `text` say that the document only lists rules, and
    that these have expired: in the sentence that names the list, or in one on all of them. Not when
    any sentence says that something is effective now or will be, or that an entry is added, removed
    or changed."""
    plain = _plain(text, start, end)
    if _ON_NOW.search(plain) or any(_WAS_ON.search(plain[:m.start()][-40:]) is None
                                    for m in _EFFECTIVE.finditer(plain)):
        return False
    return _expired_list(plain)


# -- the target of a mistyped reference ------------------------------------------------------------

_TWINS = {"1": "l", "l": "1", "0": "O", "O": "0"}
_MARKER = re.compile(r"\([^()]*\)")


def _places(provisions: Collection[str]) -> set[str]:
    """What a reference can name: each provision and each place it is under, but not a paragraph
    without a marker (`(p1)`), which has a name in this store only."""
    out = set()
    for p in provisions:
        section, *_ = p.split("(", 1)
        markers = [m for m in _MARKER.findall(p[len(section):])
                   if re.fullmatch(r"\(p\d+\)", m) is None]
        out |= {section + "".join(markers[:n]) for n in range(len(markers) + 1)}
    return out


def _one_change(ref: str) -> Iterator[str]:
    """Every text that one typing error could have turned into `ref`."""
    for i, ch in enumerate(ref):
        head, tail = ref[:i], ref[i + 1:]
        if ch.isalpha():
            yield head + ch.swapcase() + tail
        if ch in _TWINS:
            yield head + _TWINS[ch] + tail
        if ch in "()" and tail[:1] == ch:       # a doubled bracket
            yield head + tail
    for i in range(len(ref) + 1):               # a missing one
        yield from (ref[:i] + bracket + ref[i:] for bracket in "()")
    yield from (swapped for _, swapped in _swaps(ref))


def _swaps(ref: str) -> Iterator[tuple[str, str]]:
    """`ref` with two markers that follow each other swapped, after `ref` up to the first of them as
    it stands."""
    markers = list(_MARKER.finditer(ref))
    for a, b in zip(markers, markers[1:], strict=False):
        if a.end() == b.start():
            yield ref[:a.end()], ref[:a.start()] + b[0] + a[0] + ref[b.end():]


def corrected_target(ref: str, provisions: Collection[str]) -> str | None:
    """The one place among `provisions` that a single typing error away from `ref` is: the case of
    a letter, a doubled or missing bracket, 1 for l or 0 for O (either way), or two markers that
    follow each other swapped. None when there is none, there are several, `ref` itself is there, or
    the place that `ref` is under is there and only a swap would explain it: then the paragraph is
    missing, and its markers are in the order meant."""
    places = _places(provisions)
    if ref in places:
        return None
    found = {c for c in _one_change(ref) if c in places}
    if len(found) != 1 or found & {
            swapped for above, swapped in _swaps(ref) if above in places}:
        return None
    return found.pop()


# -- the suggestions -------------------------------------------------------------------------------

def _dead_reference(f: Finding, held: list[Provision], text: str) -> dict | None:
    ref = f.subject["target_ref"]
    ids = [p.provision_id for p in held]
    if (to := corrected_target(ref, ids)) is not None:
        first = next(p for p in held if p.provision_id == to or p.provision_id.startswith(f"{to}("))
        return {"kind": "resolve_ref",
                "target": {k: f.subject[k] for k in ("doc_id", "canonical_ref", "target_ref", "k")},
                "change": {"resolved_ref": to},
                "evidence": [Span(doc_id=first.doc_id, start=first.start, end=first.end,
                                  quote=text[first.start:first.end])],
                "reason": f"{to} is the only provision that is one typing error away from {ref}"}
    section = ref.split("(", 1)[0]
    if section in _places(ids):
        return _waive(f, "source_fault", f"{section}, as this store reads it, has no "
                      f"paragraph {ref[len(section):]}; look at the source first, since a heading "
                      "may hold it")
    return None


def _open_ended(f: Finding, text: str) -> dict | None:
    for s in f.evidence:        # the dates of the document, when they were found in its text
        if lists_expired(text, s.start, s.end):
            return _waive(f, "not_a_fault", "the document lists rules that have already expired")
        if (found := end_date(text, s.start, s.end)) is not None:
            end, a, b = found
            return {"kind": "set_end", "target": {"doc_id": s.doc_id},
                    "change": {"valid_to": end.isoformat()},
                    "evidence": [Span(doc_id=s.doc_id, start=a, end=b, quote=text[a:b])],
                    "reason": f"its dates state {end - timedelta(days=1)} as the last day"}
    return None


def _waive(f: Finding, why: str, reason: str) -> dict:
    return {"kind": "waive", "target": {"finding_id": f.finding_id, "check": f.check},
            "change": {"reason": why}, "evidence": f.evidence, "reason": reason}


def suggestions(store_path: Path, findings: Iterable[Finding], now: datetime) -> list[Proposal]:
    """The proposals for `findings`, at most one each, by the check and the id of the finding. `now`
    is the time they are made at and nothing else. They are not validated or written."""
    store = Store.open(store_path)
    held: dict[str, list[Provision]] = {}
    out = []
    for f in sorted(findings, key=lambda f: (f.check, f.finding_id)):
        if f.check not in CHECKED:
            continue
        doc_id = f.subject["doc_id"]
        text = store.text(doc_id)
        if f.check == "open_ended":
            made = _open_ended(f, text)
        else:
            if doc_id not in held:
                held[doc_id] = provisions(store, doc_id)
            made = _dead_reference(f, held[doc_id], text)
        if made is not None:
            out.append(Proposal(format_version="0.1", answers=f.finding_id, proposer=PROPOSER,
                                via="suggest", proposed_at=timestamp(now), **made))
    return out


@dataclass(frozen=True)
class Suggested:
    """A suggestion and what became of it: `new` (written, or in a dry run would be), `invalid` (not
    written, for `problem`), or the status of the proposal `pid` of the same content that is there
    already, whoever made it."""

    proposal: Proposal
    status: Literal["new", "invalid"] | Status
    pid: str | None         # None for one that was not written
    problem: str | None = None


@dataclass(frozen=True)
class Around:
    """The text that a finding stands in, for a person to see what the quote leaves out: the whole
    dates of a rule, or the paragraph with the citation. At most `AROUND` characters of it, with how
    many are left out `before` and `after`."""

    what: Literal["dates", "citing paragraph"]
    span: Span
    before: int
    after: int


@dataclass(frozen=True)
class Suggestions:
    suggested: list[Suggested]
    without: list[Finding]      # findings of `CHECKED` that have no suggestion
    around: dict[str, Around] = field(default_factory=dict)     # by the id of the finding
    left_out: int = 0           # dead references of documents with a known end in the future


def _around(store_path: Path, findings: Iterable[Finding]) -> dict[str, Around]:
    """What each finding stands in, by its id; none for one without evidence."""
    store = Store.open(store_path)
    held: dict[str, list[Provision]] = {}
    out = {}
    for f in findings:
        for s in f.evidence[:1]:
            start, end = s.start, s.end         # the dates, whole
            if f.check == "dead_reference":
                if s.doc_id not in held:
                    held[s.doc_id] = provisions(store, s.doc_id)
                start, end = next(((p.start, p.end) for p in held[s.doc_id]
                                   if p.start <= s.start and s.end <= p.end), (start, end))
            a, b = start, end
            if end - start > AROUND:            # with the citation in the middle of what is kept
                if f.check == "dead_reference":
                    a = min(max(start, (s.start + s.end - AROUND) // 2), end - AROUND)
                b = a + AROUND
            out[f.finding_id] = Around(
                "citing paragraph" if f.check == "dead_reference" else "dates",
                Span(doc_id=s.doc_id, start=a, end=b, quote=store.text(s.doc_id)[a:b]),
                a - start, end - b)
    return out


def _known(store_path: Path) -> dict:
    """What is proposed or was decided, by its content: (status, id). Of several of one content the
    last counts: an open one, else one that is approved."""
    with reading(OPERATOR):
        return {content_of(e.proposal): (e.status, e.pid) for e in sorted(
            all_entries(store_path), key=lambda e: _WEIGHT.index(e.status))}


@contextmanager
def _told() -> Iterator[None]:
    """Give the operator the reason of a refusal that `reading` keeps from a proposer: that the
    store is damaged or cannot be written, which is no verdict on a proposal."""
    try:
        yield
    except CurationError as e:
        if e.__cause__ is None:
            raise
        with reading(OPERATOR):
            raise e.__cause__ from None


def suggest(store_path: Path, now: datetime, *, dry_run: bool = False) -> Suggestions:
    """Propose what `suggestions` gives for the audit of the store, but for what is proposed or was
    decided already; with `dry_run` only say what would be proposed. CurationError when the store
    cannot be read. The audit is of what stays in force, so that today's date changes no suggestion;
    what is in force today and has an end only gives a count of its dead references. What was
    proposed or decided is read again before each write, since a person may decide meanwhile."""
    path = Path(store_path)
    known = _known(path)

    def audited(as_of: date, checks: tuple[Check, ...]) -> list[Finding]:
        r = audit(path, docs=None, steward=True, snapshot=None, as_of=as_of, checks=checks)
        if why := [r.not_run[c] for c in checks if c in r.not_run]:
            raise CurationError(why[0])
        return [f for f in r.findings if f.check in checks]

    found = audited(date.max, CHECKED)
    left_out = len({f.finding_id for f in audited(now.date(), ("dead_reference",))}
                   - {f.finding_id for f in found})
    if not found:
        return Suggestions([], [], left_out=left_out)
    me = Caller(PROPOSER, None, False, None)
    with reading(OPERATOR):
        view = View(path, me)
        view.base       # noqa: B018  (read it here, where the operator is told what is damaged)
        made = suggestions(path, found, now)
        around = _around(path, found)
    out = []
    for p in made:
        if (there := known.get(content_of(p))) is not None:
            out.append(Suggested(p, *there))
            continue
        with _told():
            try:
                validate(path, me, p, view)
            except CurationError as e:
                if e.__cause__ is not None:
                    raise
                out.append(Suggested(p, "invalid", None, str(e)))
                continue
            if not dry_run and (there := _known(path).get(content_of(p))) is not None:
                out.append(Suggested(p, *there))
                continue
            out.append(Suggested(p, "new", None if dry_run else propose(path, me, p, view)))
    answered = {p.answers for p in made}
    return Suggestions(out, [f for f in found if f.finding_id not in answered], around, left_out)
