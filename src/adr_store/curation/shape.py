"""The shape of a proposal: the keys and the values of each kind (Phase 6 spec §7), whatever a store
holds. The code that reads proposals relies on it. Here too is the error of every refusal, since a
proposal's text is untrusted and a message may hold it."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, get_args
from unicodedata import category

from adr_store.curation.checks.common import is_text
from adr_store.curation.model import Check, Kind, Proposal
from adr_store.records import _HEX64
from adr_store.store import StoreError

TARGET: dict[Kind, tuple[str, ...]] = {
    "waive": ("finding_id", "check"),
    "set_end": ("doc_id",),
    "resolve_ref": ("doc_id", "canonical_ref", "target_ref", "k"),
    "add_alias": ("unit_id",),
    "retire": ("unit_id",),
    "confirm_field": ("unit_id", "field"),
    "review": ("unit_id",),
    "add_unit": ("doc_id",),
}
CHANGE: dict[Kind, tuple[str, ...]] = {
    "waive": ("reason",),
    "set_end": ("valid_to",),
    "resolve_ref": ("resolved_ref",),
    "add_alias": ("label",),
    "retire": (),
    "confirm_field": ("verdict",),
    "review": ("owner", "reviewed_at", "review_due"),
    "add_unit": ("type", "title", "body"),
}


def escaped(text: str) -> str:
    """`text` as one line that a terminal shows as it is: control, format and separator characters
    (escape sequences, line breaks, bidirectional overrides) are written as `\\x1b` or `\\u202e`."""
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii")
                   for ch in text)


def one_line(value: Any) -> str:
    """A value of a proposal as one line of a block: a text of more lines is written as JSON, so
    that no line of it reads as another value."""
    return value if isinstance(value, str) and "\n" not in value else json.dumps(value)


class CurationError(StoreError):
    """A proposal or decision is refused, for the one reason of the message."""

    def __init__(self, message: str):
        super().__init__(escaped(message))


def utc_time(value: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.utcoffset() == timedelta(0) else None


def _is_date(v: Any) -> bool:
    if not isinstance(v, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", v, re.ASCII) is None:
        return False
    try:
        return date.fromisoformat(v) is not None
    except ValueError:
        return False


def is_id(v: Any) -> bool:
    return isinstance(v, str) and re.fullmatch(_HEX64, v) is not None


def is_line(v: Any) -> bool:
    """One line of text that is not blank and shows as it is: no control or format characters, so
    none that a terminal obeys, that turn the direction of writing or that have no width."""
    return is_text(v) and v.splitlines() == [v] and bool(v.strip()) and not any(
        category(ch).startswith("C") for ch in v)


def _one_of(*values: str) -> tuple[Callable[[Any], bool], str]:
    return lambda v: v in values, f"one of {', '.join(values)}"


_TEXT = (is_text, "a text")
_DATE_OR_NULL = (lambda v: v is None or _is_date(v), "a date (YYYY-MM-DD) or null")
_VALUES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "finding_id": (is_id, "the id of a finding (64 hex digits)"),
    "check": _one_of(*get_args(Check)),
    "doc_id": _TEXT, "unit_id": _TEXT, "canonical_ref": _TEXT, "target_ref": _TEXT,
    "k": (lambda v: type(v) is int and v >= 0, "a number from 0"),
    "field": _TEXT,
    "reason": _one_of("source_fault", "not_a_fault", "accepted"),
    "valid_to": (_is_date, "a date (YYYY-MM-DD)"),
    "resolved_ref": _TEXT, "label": _TEXT,
    "verdict": _one_of("verified", "null"),
    "owner": (lambda v: v is None or is_line(v), "one line of plain text or null"),
    "reviewed_at": _DATE_OR_NULL, "review_due": _DATE_OR_NULL,
    "type": _one_of("concept", "faq"),
    "title": _TEXT,
    "body": (lambda v: is_text(v) and bool(v.strip()), "a text that is not blank"),
}


def misshapen(p: Proposal) -> str | None:
    """Why `p` is no proposal of its kind, whatever the store holds, if so. The code that reads
    proposals relies on it."""
    for name, keys, got in (("target", TARGET[p.kind], p.target),
                            ("change", CHANGE[p.kind], p.change)):
        if set(got) != set(keys):
            return (f"the {name} of {p.kind} must be an object of exactly {', '.join(keys)}"
                    if keys else f"the {name} of {p.kind} must be an empty object")
        for key in keys:
            fits, what = _VALUES[key]
            if not fits(got[key]):
                return f"{name}.{key} is not {what}"
    if p.kind == "review" and all(v is None for v in p.change.values()):
        return f"review changes at least one of {', '.join(CHANGE['review'])}"
    if p.reason is not None and not is_text(p.reason):
        return "the reason is not a text"
    if not is_text(p.proposer):
        return "the proposer is not a text"
    if p.answers is not None and not is_id(p.answers):
        return "what it answers is not an id (64 hex digits): answers"
    if utc_time(p.proposed_at) is None:
        return "proposed_at is not a time in UTC"
    if not all(is_text(s.doc_id) and is_text(s.quote) for s in p.evidence):
        return "a quote of the evidence is not a text"
    spans = [(s.doc_id, s.start, s.end) for s in p.evidence]
    if again := next((s for s in spans if spans.count(s) > 1), None):
        return f"the evidence lists {again[1]}-{again[2]} of document {again[0]} twice"
    return None


def day(p: Proposal) -> date:
    at = utc_time(p.proposed_at)
    assert at is not None       # `misshapen`
    return at.date()
