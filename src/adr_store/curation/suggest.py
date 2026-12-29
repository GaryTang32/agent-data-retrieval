"""Proposals that code can work out from an audit's findings (Phase 6 spec §7).

The rules are fixed and narrow, since a wrong date or target is worse than none: in doubt there is
no suggestion, and a person reads the source. The patterns were written, and tested on made-up
sentences, before they were run on a real store.

**The end of a temporary rule** (`end_date`) is read from the stored text of its `dates` alone, one
sentence at a time. A sentence gives it as
- "effective (or: in effect, in force) ... until|through <date>", or "... <start> to <date>";
- "expires|will expire on <date>";
- "<date> through <date>", or "from <time> on <date> to|until <time> on <date>", when the sentence
  has no words of its own before that or names the rule, the zone or the like.
A date is a month's full name, day and year, or an ISO date. **The day it names is the last day in
force, so the end is the day after it**, for "until", "to" and "expires" as for "through", and
whatever the time of day: `applicability.temporary_end` reads a rule so, and a rule that ends at
12:01 a.m. on a day counts for all of that day in both.

A sentence on comments, meetings, publication, actual notice or another rule is passed over
(`_ELSEWHERE`). In the others every last date counts, and there is no end when
- two of them differ, a date is impossible, or a later day is named beside the last one;
- the sentence makes it doubtful: a negation, a delay, a condition, an exception (`_DOUBT`), a new
  clause (`_NEW_CLAUSE`), hours of enforcement only, or a date of publication;
- it is the end of one section, and the text says of something else that it is effective."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator
from datetime import date, timedelta

from adr_store.applicability import _FIRST_SENTENCE_END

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
    if lists_expired(text, start, end):
        return None
    considered = [(at, s) for at, s in _sentences(_plain(text, start, end))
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
    return day + timedelta(days=1), start + at + begin, start + at + m.end()


def lists_expired(text: str, start: int, end: int) -> bool:
    """Whether the `dates` at `start` to `end` of `text` say that the document only lists rules, and
    that these have expired: in the sentence that names the list, or in one on all of them."""
    said = [s for _, s in _sentences(_plain(text, start, end)) if not _OTHERS.search(s)]
    lists = [s for s in said if _LISTS.search(s) and _RULES.search(s)]
    return any(_EXPIRED.search(s) for s in lists + [s for s in said if _THEY.match(s)] if lists)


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
    markers = list(_MARKER.finditer(ref))
    for a, b in zip(markers, markers[1:], strict=False):
        if a.end() == b.start():
            yield ref[:a.start()] + b[0] + a[0] + ref[b.end():]


def corrected_target(ref: str, provisions: Collection[str]) -> str | None:
    """The one place among `provisions` that a single typing error away from `ref` is: the case of
    a letter, a doubled or missing bracket, 1 for l or 0 for O (either way), or two markers that
    follow each other swapped. None when there is none, there are several, or `ref` itself is
    there."""
    places = _places(provisions)
    if ref in places:
        return None
    found = {c for c in _one_change(ref) if c in places}
    return found.pop() if len(found) == 1 else None
