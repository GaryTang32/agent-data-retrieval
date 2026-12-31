"""The search for hidden content in an export (criteria A1 and A2, Phase 6B spec §9).

Given the full rows of an export and one user, `forbidden` is the set of strings that name something
the user may not see: the ids of hidden documents, the principals the user does not hold, and the
titles, addresses, labels and references that a hidden document's rows hold and that no visible
document says. `search` looks for any of them in bytes. A1 searches the bytes written for a user; A2
searches what a reader role reads back. Nothing of the exporter is used.

A name a visible document says for itself is no leak, so what the visible documents say is read from
their own text, address and raw bytes, and a name built from parts (a section and its paragraph, a
term and where it is defined) is held against those parts (`DERIVED`), as the builders make it. This
mirrors the second filter's independence (spec P21)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable

# where a name of a document can stand, by table and column; `labels` holds a JSON list of them
_NAMES = (("documents", "uri"), ("elements", "title"), ("units", "title"),
          ("units", "canonical_ref"))

# a name the builders compose, each part of which a document must say for itself (from test_scope)
DERIVED = [re.compile(x) for x in (
    r"(\d+ CFR) (?:part )?(\d+(?:\.\w+)?)(?:\(\w+\))*",
    r"concept:\d+ CFR (?:part )?(\d+(?:\.\w+)?):(.+)",
    r"concept:IRM ([\d.]+):(.+)",
    r"IRM ([\d.]+)(?: table \d+)?(?: (.+))?",
    r"(.+) step s\d+",
    r"(?:drawbridge|fr)_[a-z_]+ ([\d.-]+)(?: ([\d-]+))?",
    r'tables:(?:drawbridge|fr)_[a-z_]+:\{"(?:section|id)":"([^"]+)"(?:,"version":"([^"]+)")?\}')]


def _plain(text: str) -> str:
    return " ".join(text.casefold().split())


def _says(said: str, name: str) -> bool:
    """Whether what the visible documents say (`said`, folded) holds the name or all its parts."""
    if _plain(name) in said:
        return True
    return any(all(_says(said, part) for part in m.groups() if part)
               for form in DERIVED if (m := form.fullmatch(name)))


def _labels(value) -> list[str]:
    try:
        got = json.loads(value)
    except (ValueError, TypeError):
        return []
    return [str(x) for x in got] if isinstance(got, list) else []


def _said_by_visible(full: dict[str, list[dict]], docs: frozenset[str]) -> str:
    """What the visible documents say for themselves: their text, address, raw bytes and the titles
    of their own elements. These are the document's own content, copied faithfully into the export
    (E1 proves it byte-identical), so a name that a hidden document's other rows carry is not among
    them; the row-for-row filter and the hidden-change test carry the rest (spec P21)."""
    parts = []
    for r in full["documents"]:
        if r["doc_id"] in docs:
            parts.append(r["text"] or "")
            parts.append(r["uri"] or "")
            raw = r["raw"]
            if isinstance(raw, (bytes, bytearray)):
                parts.append(raw.decode("utf-8", "replace"))
    for r in full["elements"]:
        if r["doc_id"] in docs and r["title"]:
            parts.append(r["title"])
    return _plain("\n".join(parts))


def _names(full: dict[str, list[dict]], docs: frozenset[str], seen: bool) -> set[str]:
    """The non-empty names in rows whose document is (seen) or is not (not seen) visible."""
    out: set[str] = set()
    for table, column in _NAMES:
        for r in full[table]:
            if (r["doc_id"] in docs) == seen and r[column]:
                out.add(r[column])
    for r in full["node_parts"]:
        if (r["doc_id"] in docs) == seen:
            out.update(x for x in _labels(r["labels"]) if x)
    return out


def forbidden(full: dict[str, list[dict]], docs: frozenset[str],
              principals: frozenset[str]) -> dict[str, set[str]]:
    """The strings that identify hidden content, by kind: `ids`, `principals`, `names`."""
    hidden_docs = {r["doc_id"] for r in full["documents"]} - docs
    ids = hidden_docs | {d[:16] for d in hidden_docs}
    others = {r["principal"] for t in ("access", "members") for r in full.get(t, [])
              if "principal" in r} - principals
    said = _said_by_visible(full, docs)
    names = {n for n in _names(full, docs, False) if not _says(said, n)}
    return {"ids": ids, "principals": others, "names": names}


def search(forbidden_strings: dict[str, set[str]], blobs: Iterable[bytes]) -> dict[str, list[str]]:
    """Which forbidden strings, by kind, appear in any of `blobs`, as an exact substring (the folded
    form is only for deciding what a visible document says, not for the search), in the joined text
    or the raw bytes. An id is matched by its first 16 characters too, as that is enough to name a
    document."""
    text, raw = [], bytearray()
    for b in blobs:
        raw += b
        text.append(b.decode("utf-8", "replace"))
    joined = "\n".join(text)
    rawtext = bytes(raw)
    hits: dict[str, list[str]] = {}
    for kind, strings in forbidden_strings.items():
        found = [s for s in strings if s and (s in joined or s.encode("utf-8") in rawtext)]
        if found:
            hits[kind] = sorted(found)[:20]
    return hits
