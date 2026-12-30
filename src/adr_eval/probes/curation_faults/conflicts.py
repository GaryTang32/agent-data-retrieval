"""Planted faults and near misses of `definition_conflict`, `duplicate_unit` and
`value_conflict`."""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from adr_eval.probes.curation_faults.copies import _Copy, _draw, _in_force, repoint
from adr_eval.probes.curation_faults.validity import _in_force_again, _older, _rows_without
from adr_store.curation.config import curation_config
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.contracts import load_contracts
from adr_store.tables.parse import base_key
from adr_store.tables.provenance import RowRecord, sort_key
from adr_store.units.envelope import Unit, _rehashed, text_sha256, unit_id

# -- definition_conflict -----------------------------------------------------------------------

def _scope_key(u: Unit) -> tuple[str, str, str]:
    scope = u.body["scope"]
    return base_key(u.body["pref_label"]), scope["kind"], scope["ref"]


def _conflict_key(key: tuple[str, str, str]) -> dict:
    return dict(zip(("label", "scope_kind", "scope_ref"), key, strict=True))


def _reading(u: Unit, text: str, start: int, end: int) -> Unit:
    """The concept as the build writes it when it reads the definition at `text[start:end]`."""
    said = text[start:end]
    sha = text_sha256(said)
    return _rehashed(u.model_copy(update={
        "unit_id": unit_id(u.type, u.canonical_ref, sha[:12], u.doc_id), "version": sha[:12],
        "hashes": u.hashes | {"text": sha},
        "source_refs": [u.source_refs[0].model_copy(update={"start": start, "end": end}),
                        *u.source_refs[1:]],
        "body": u.body | {"definition": {"text": said, "span": [start, end]}}}))


def _plant_definition_conflict(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Older versions of definitions, in force again. One whose words have not changed is read
    one word short, as when the build misses its end."""
    pairs = _older(c, rng, n, "definitions with an older version",
                   lambda u: _scope_key(u) if u.type == "concept" else None,
                   lambda old, new: len(old.body["definition"]["text"].split()) > 2)
    store = Store.open(c.path, c.snapshot)
    keep = {}
    for old, new in pairs:
        text = old.body["definition"]["text"]
        if text_sha256(text) == text_sha256(new.body["definition"]["text"]):
            start = old.body["definition"]["span"][0]
            keep[old.unit_id] = _reading(old, store.text(old.doc_id), start,
                                         start + len(text.rsplit(None, 1)[0]))
        else:
            keep[old.unit_id] = old
    docs = {old.doc_id for old, _ in pairs}
    _in_force_again(c, keep, docs, _rows_without(c.path, docs))
    return [_conflict_key(_scope_key(old)) for old, _ in pairs]


def _near_definition_conflict(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Scopes of a term that has another definition, in force, in another scope; and scopes in
    which an older version, not in force, defines it otherwise."""
    live: dict[str, dict[tuple, set[str]]] = {}
    old: dict[tuple, set[str]] = {}
    for u in c.units:
        if u.type == "concept":
            k, text = _scope_key(u), u.hashes["text"]
            if _in_force(c, u.doc_id):
                live.setdefault(k[0], {}).setdefault(k, set()).add(text)
            else:
                old.setdefault(k, set()).add(text)
    whole = {k: texts for scopes in live.values() for k, texts in scopes.items()
             if len(texts) == 1}
    scopes = [k for k in sorted(whole) if any(
        texts != whole[k] for k2, texts in live[k[0]].items() if k2 != k)]
    versions = [k for k in sorted(whole) if old.get(k, set()) - whole[k] and k not in scopes]
    return [_conflict_key(k) for k in _draw(rng, n, "definitions that only look in conflict",
                                            scopes, versions)]


# -- duplicate_unit ----------------------------------------------------------------------------

def _text_key(type_: str, text: str) -> dict:
    return {"type": type_, "text_sha256": text}


def _concepts_by_doc(c: _Copy, texts: Counter[str]) -> dict[str, list[Unit]]:
    """The concepts in force whose text is no other's, by document."""
    out: dict[str, list[Unit]] = {}
    for u in c.units:
        if u.type == "concept" and _in_force(c, u.doc_id) and texts[u.hashes["text"]] == 1:
            out.setdefault(u.doc_id, []).append(u)
    return out


def _passages(texts: dict[str, str], known: Counter[str]) -> dict[str, dict[str, tuple[int, int]]]:
    """The lines of 12 to 400 characters that are no concept's text: text hash -> document ->
    where the line first stands in it."""
    out: dict[str, dict[str, tuple[int, int]]] = {}
    for doc_id, text in sorted(texts.items()):
        at = 0
        for line in text.split("\n"):
            said = line.strip()
            if 12 <= len(said) <= 400 and any(ch.isalpha() for ch in said) and not known[
                    sha := text_sha256(said)]:
                start = at + line.index(said)
                out.setdefault(sha, {}).setdefault(doc_id, (start, start + len(said)))
            at += len(line) + 1
    return out


def _misread(c: _Copy, new: dict[str, Unit]) -> None:
    """Replace units by the id they had."""
    repoint(c.path, units=[new.get(u.unit_id, u) for u in c.units])


def _plant_duplicate_unit(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """On gov, units of older versions whose text has not changed, in force again. The other
    corpora have no versions, and there a text that two documents hold already is a duplicate; so
    two concepts of two documents read their definition from a line that both hold, as when the
    build misses the place."""
    if c.corpus == "gov":
        pairs = _older(c, rng, n, "units with an older version of one text",
                       lambda u: (u.type, u.hashes["text"]) if u.type in ("rule_card", "concept")
                       else None, lambda old, new: True)
        docs = {old.doc_id for old, _ in pairs}
        _in_force_again(c, {old.unit_id: old for old, _ in pairs}, docs,
                        _rows_without(c.path, docs))
        return [_text_key(old.type, old.hashes["text"]) for old, _ in pairs]
    known = Counter(u.hashes["text"] for u in c.units if u.type == "concept")
    free = _concepts_by_doc(c, known)
    store = Store.open(c.path, c.snapshot)
    texts = {d: store.text(d) for d in free}
    shared = {sha: at for sha, at in _passages(texts, known).items() if len(at) > 1}
    new: dict[str, Unit] = {}
    keys = []
    for sha in rng.sample(sorted(shared), len(shared)):
        docs = [d for d in shared[sha] if free[d]]
        if len(keys) == n or len(docs) < 2:
            continue
        for d in rng.sample(docs, 2):
            u = free[d].pop(rng.randrange(len(free[d])))
            new[u.unit_id] = _reading(u, texts[d], *shared[sha][d])
        keys.append(_text_key("concept", sha))
    if len(keys) < n:
        raise ValueError(f"the copy holds {len(keys)} lines that two concepts can share, not {n}")
    _misread(c, new)
    return keys


def _near_duplicate_unit(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Texts that an in-force unit and one of an older version have; definitions of one term that
    two documents word differently; and, on research and bench, a line that two concepts of one
    document read their definition from, or that two documents hold and a concept of one reads."""
    count: Counter[tuple[str, str]] = Counter()
    old, terms = set(), {}
    for u in c.units:
        k = (u.type, u.hashes["text"])
        if not _in_force(c, u.doc_id):
            old.add(k)
            continue
        count[k] += 1
        if u.type == "concept":
            terms.setdefault(base_key(u.body["pref_label"]), {})[k] = u.doc_id
    versions = [k for k in sorted(count) if count[k] == 1 and k in old]
    words = [k for _, by_text in sorted(terms.items()) for k in sorted(by_text)[:1]
             if len(set(by_text.values())) > 1 and count[k] == 1 and k not in old]
    # (the line's hash, the document, the concepts of it that read the line, where it stands)
    twice: list[tuple[str, str, list[Unit], tuple[int, int]]] = []
    once: list[tuple[str, str, list[Unit], tuple[int, int]]] = []
    texts: dict[str, str] = {}
    if c.corpus != "gov":       # there no other unit names a concept
        known = Counter(u.hashes["text"] for u in c.units if u.type == "concept")
        # without the concepts of `words`, whose text must stay
        free = {d: [u for u in us if ("concept", u.hashes["text"]) not in words]
                for d, us in _concepts_by_doc(c, known).items()}
        store = Store.open(c.path, c.snapshot)
        texts = {d: store.text(d) for d in free}
        for sha, at in sorted(_passages(texts, known).items(), key=lambda p: (-len(p[1]), p[0])):
            for pool, readers in ((once, 1), (twice, 2)):
                # the document with the fewest that will do: few have two
                d = min((d for d in at if len(free[d]) >= readers),
                        key=lambda d: (len(free[d]), d), default=None)
                if d is not None and (readers == 2 or len(at) > 1):
                    pool.append((sha, d, [free[d].pop() for _ in range(readers)], at[d]))
                    break
    drawn = _draw(rng, n, "texts that only look repeated", versions, words, twice, once)
    new = {u.unit_id: _reading(u, texts[x[1]], *x[3]) for x in drawn if len(x) == 4 for u in x[2]}
    if new:
        _misread(c, new)
    return [_text_key("concept", x[0]) if len(x) == 4 else _text_key(*x) for x in drawn]


# -- value_conflict ----------------------------------------------------------------------------

@dataclass(frozen=True)
class _Draw:
    """One row of a drawbridge table of an older version and the in-force one of its key."""

    table: str
    key: list
    old: RowRecord
    new: RowRecord
    differ: list[str]       # the compared columns in which they differ

    def named(self, column: str | None) -> dict:
        return {"table": self.table, "key": self.key, "column": column}


def _draws(c: _Copy, superseded: bool) -> list[_Draw]:
    """The pairs of the copy's drawbridge tables whose older row is of a superseded document, or
    of one in force again: one pair per key, of the newest such document that has it."""
    tables_id = tables_overlay.read_head(c.path)
    if tables_id is None:
        return []
    tm = tables_overlay.load_manifest(c.path, tables_id)
    contracts, out = load_contracts(), []
    for t in tm.tables:
        columns = curation_config().value_columns.get(t.table)
        if columns is None:
            continue
        keys = [k for k in contracts[t.table].key if k != "version"]
        by_key: dict[str, list[RowRecord]] = {}
        for r in tables_overlay.load_rows(c.path, tm, t.table):
            by_key.setdefault(json.dumps([r.row[k] for k in keys]), []).append(r)
        for key, rows in sorted(by_key.items()):
            rows.sort(key=lambda r: r.row["version"], reverse=True)
            live = [r for r in rows if _in_force(c, r.doc_id)]
            old = [r for r in rows if not _in_force(c, r.doc_id)] if superseded else live[1:]
            if live and old and (superseded is (len(live) == 1)):
                out.append(_Draw(t.table, json.loads(key), old[0], live[0], [
                    x for x in columns if old[0].row[x] != live[0].row[x]]))
    return out


@dataclass(frozen=True)
class _Again:
    """A second row of the key of a stored one, as the report of its table names it when the build
    rejects it: for that, or for another reason (`problem`)."""

    table: str
    key: list
    row: dict
    problem: str = "duplicate key"

    def named(self) -> dict:
        return {"table": self.table, "key": self.key, "column": None}


def _repeatable(c: _Copy, in_force: bool, problem: str = "duplicate key") -> list[_Again]:
    """One stored row per draw of the drawbridge tables, of a document that is (or is not) in
    force, to be rejected a second time; of no draw that has a rejected row."""
    tables_id = tables_overlay.read_head(c.path)
    if tables_id is None:
        return []
    tm = tables_overlay.load_manifest(c.path, tables_id)
    contracts, out = load_contracts(), []
    for t in tm.tables:
        if t.table not in curation_config().value_columns:
            continue
        columns = contracts[t.table].key
        keys = [k for k in columns if k != "version"]
        report = (c.path / tables_overlay.TABLES_DIR / tm.snapshot / t.file).with_suffix(
            ".report.json")
        used = {json.dumps([r["key"][k] for k in keys])
                for r in json.loads(report.read_bytes())["rejected"]}
        for r in tables_overlay.load_rows(c.path, tm, t.table):
            key = json.dumps([r.row[k] for k in keys])
            if key not in used and _in_force(c, r.doc_id) is in_force:
                used.add(key)
                out.append(_Again(t.table, json.loads(key), {
                    "doc_id": r.doc_id, "key": {k: r.row[k] for k in columns},
                    "problems": [problem]}, problem))
    return out


def _by_table(again: list[_Again]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for a in again:
        out.setdefault(a.table, []).append(a.row)
    return out


def _misreadable(d: _Draw) -> list[str]:
    """The compared columns of the older row that a model read a value for."""
    def quoted(prov: Any) -> bool:
        entries = prov if isinstance(prov, list) else [prov]
        return bool(entries) and all(p.span is not None and p.spec_id.startswith("bridge.")
                                     for p in entries)

    return [x for x in curation_config().value_columns[d.table] if quoted(d.old.prov[x])]


def _other_value(v: Any) -> Any:
    """Another value of the type of `v`, as a model misreads the quote it stands on."""
    if isinstance(v, bool):
        return not v
    if isinstance(v, (int, float)):
        return v + 1
    return [_other_value(x) for x in v] if isinstance(v, list) else f"{v} (part)"


def _with_values(c: _Copy, change: dict[tuple[str, str], RowRecord], gone: Callable[
        [str, RowRecord], bool] = lambda table, r: False) -> dict[str, list[RowRecord]]:
    """The rows of the drawbridge tables, `change` in the place of those with their table and
    stored line, without those that are `gone`; in the order of the contract."""
    tm = tables_overlay.load_manifest(c.path, tables_overlay.read_head(c.path))
    contracts = load_contracts()
    return {t.table: sorted(
        (change.get((t.table, canonical_json(r).decode()), r)
         for r in tables_overlay.load_rows(c.path, tm, t.table) if not gone(t.table, r)),
        key=lambda r, x=contracts[t.table]: (sort_key(x, r.row), canonical_json(r)))
        for t in tm.tables if t.table in curation_config().value_columns}


def _misread_values(drawn: list[tuple[_Draw, str]]) -> dict[tuple[str, str], RowRecord]:
    """The older rows with another value in each drawn column in which they did not differ."""
    out: dict[tuple[str, str], RowRecord] = {}
    for d, column in drawn:
        place = (d.table, canonical_json(d.old).decode())
        r = out.get(place, d.old)
        out[place] = r if column in d.differ else r.model_copy(update={
            "row": r.row | {column: _other_value(r.row[column])}})
    return out


def _plant_value_conflict(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Rows of older versions, in force again, with one value or more that differs from the row in
    force: the one that has changed, or one the model misread. The other rows of those documents
    stay when they say what the row in force says, and are left out when they do not. (A row that
    has changed in several columns is never drawn.) And draws in force that the model read twice,
    of which the build rejected the second row."""
    pool: list[Any] = [(d, x) for d in _draws(c, superseded=True) if len(d.differ) < 2
            for x in d.differ or _misreadable(d)]
    both = _draw(rng, n, "values with an older version, or rows to repeat", pool,
                 _repeatable(c, in_force=True))
    again = [a for a in both if isinstance(a, _Again)]
    drawn = [a for a in both if not isinstance(a, _Again)]
    docs = {d.old.doc_id for d, _ in drawn}
    changed = _misread_values(drawn)
    same = {(d.table, canonical_json(d.old).decode()) for d in _draws(c, superseded=True)
            if not d.differ}
    rows = _with_values(c, changed, lambda table, r: r.doc_id in docs and (
        table, canonical_json(r).decode()) not in same | set(changed))
    _in_force_again(c, {}, docs, rows, _by_table(again))
    return [a.named() if isinstance(a, _Again) else a[0].named(a[1]) for a in both]


def _near_value_conflict(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Columns in which two rows of one draw, both in force, have one value; values of an older
    version, not in force, that differ from the one in force; a draw of which an older version was
    read twice; and one in force of which another row was rejected for another reason."""
    both = [(d, x) for d in _draws(c, superseded=False)
            for x in curation_config().value_columns[d.table] if x not in d.differ]
    versions = [(d, x) for d in _draws(c, superseded=True)
                for x in dict.fromkeys([*d.differ, *_misreadable(d)])]
    old_again = _repeatable(c, in_force=False)
    old_again = rng.sample(old_again, (len(old_again) + 1) // 2)    # a draw is drawn once
    wrong = [a for a in _repeatable(c, True, "section: expected text, found null")
             if a.named() not in [o.named() for o in old_again]]
    drawn = _draw(rng, n, "values that only look in conflict", both, versions, old_again, wrong)
    again = [a for a in drawn if isinstance(a, _Again)]
    old = [a for a in drawn if not isinstance(a, _Again) and not _in_force(c, a[0].old.doc_id)]
    if old or again:
        repoint(c.path, rows=_with_values(c, _misread_values(old)) if old else None,
                rejected=_by_table(again))
    return [a.named() if isinstance(a, _Again) else a[0].named(a[1]) for a in drawn]
