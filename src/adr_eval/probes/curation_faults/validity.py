"""Planted faults and near misses of `open_ended` and `version_overlap`."""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from adr_eval.probes.curation_faults.copies import (
    AS_OF,
    _changed,
    _Copy,
    _draw,
    _in_force,
    _relinked,
    repoint,
)
from adr_store.applicability import Envelope
from adr_store.curation.config import curation_config
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.provenance import RowRecord
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit

# -- open_ended --------------------------------------------------------------------------------

def _plant_open_ended(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Temporary rules whose end date was read, as if it had not been."""
    drawn = _draw(rng, n, "temporary rules with an end", [
        d for d, e in sorted(c.envelopes.items())
        if e.status == "temporary_rule" and e.valid_to is not None])
    envelopes = c.envelopes | {d: _changed(c.envelopes[d], valid_to=None) for d in drawn}
    repoint(c.path, units=_relinked(c.units, c, envelopes), envelopes=envelopes)
    return [{"doc_id": d} for d in drawn]


def _near_open_ended(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Temporary rules with an end; and Federal Register documents without one that are no
    temporary rule."""
    temporary, other = [], []
    for d, e in sorted(c.envelopes.items()):
        if e.status == "temporary_rule" and e.valid_to is not None:
            temporary.append(d)
        elif e.status in ("final_rule", "proposed_rule", "notice") and e.valid_to is None:
            other.append(d)
    return [{"doc_id": d} for d in _draw(rng, n, "documents that only look open-ended",
                                         temporary, other)]


# -- version_overlap ---------------------------------------------------------------------------

def _older(c: _Copy, rng: random.Random, n: int, what: str, key: Callable[[Unit], Any],
           fit: Callable[[Unit, Unit], bool]) -> list[tuple[Unit, Unit]]:
    """`n` pairs (a unit of a superseded document, the only in-force one of its `key`) that `fit`,
    one per key, from as few superseded documents as hold them. A unit whose key is None is left
    out, and so is one that would show a fault of its own if it came into force (a dangling
    reference, an unverified field)."""
    live: dict[Any, list[Unit]] = {}
    old: dict[str, dict[Any, list[Unit]]] = {}
    for u in c.units:
        if (k := key(u)) is None:
            continue
        if _in_force(c, u.doc_id):
            live.setdefault(k, []).append(u)
        elif c.envelopes[u.doc_id].superseded_by:
            old.setdefault(u.doc_id, {}).setdefault(k, []).append(u)

    def sound(u: Unit) -> bool:
        return (all(x["resolution"] != "dangling" for x in u.body.get("cross_refs", []))
                and all(f["status"] != "auto-accepted"
                        for f in units_overlay._model_fields(u).values()))

    pools = {d: [(k, us[0], live[k][0]) for k, us in sorted(by_key.items())
                 if len(us) == 1 and len(live.get(k, [])) == 1 and sound(us[0])
                 and fit(us[0], live[k][0])] for d, by_key in sorted(old.items())}
    docs = rng.sample(list(pools), len(pools))
    docs.sort(key=lambda d: len(pools[d]) < n)      # first those that hold all n
    out: dict[Any, tuple[Unit, Unit]] = {}
    for d in docs:
        pool = [p for p in pools[d] if p[0] not in out]
        for k, a, b in rng.sample(pool, min(n - len(out), len(pool))):
            out[k] = (a, b)
    if len(out) < n:
        raise ValueError(f"the copy holds {len(out)} {what}, not {n}")
    return list(out.values())


def _older_texts(c: _Copy, rng: random.Random, n: int, *, last: bool = False
                 ) -> list[tuple[Unit, Unit]]:
    """`_older` cards of provisions whose text has changed. Left out: a text that an in-force card
    also has; with `last`, one that is not of the version just before the one in force."""
    texts = {u.hashes["text"] for u in c.units
             if u.type == "rule_card" and _in_force(c, u.doc_id)}
    return _older(c, rng, n, "provisions with an older text",
                  lambda u: u.canonical_ref if u.type == "rule_card" else None,
                  lambda old, new: old.hashes["text"] not in texts and (
                      not last or c.envelopes[old.doc_id].superseded_by == new.doc_id))


def _overlap_key(old: Unit, new: Unit) -> dict:
    return {"canonical_ref": old.canonical_ref,
            "texts": sorted([old.hashes["text"], new.hashes["text"]])}


def _unlinked(envelopes: dict[str, Envelope], docs: set[str], end: date | None
              ) -> dict[str, Envelope]:
    """The envelopes when the documents `docs` had not been recognised as versions of their chain:
    each is a chain of its own and ends on `end`, and its neighbours follow one another."""
    out = dict(envelopes)
    for d in sorted(docs):
        e = out[d]
        older, newer = e.supersedes, e.superseded_by
        out[d] = _changed(e, chain_id=f"{e.chain_id}:{e.version_label}", supersedes=None,
                          superseded_by=None, valid_to=end)
        out[newer] = _changed(out[newer], supersedes=older)
        if older is not None:
            out[older] = _changed(out[older], superseded_by=newer,
                                  valid_to=out[newer].valid_from)
    return out


def _without(u: Unit, gone: set[str]) -> Unit:
    """A unit without what names the units `gone`: a closure entry, defined term or related sense
    is dropped, a reference keeps its target and names no unit."""
    b = u.body
    if u.type == "concept":
        return u.model_copy(update={"body": b | {
            k: [i for i in b[k] if i not in gone] for k in ("broader", "narrower")}})
    if u.type != "rule_card":
        return u
    return u.model_copy(update={"body": b | {
        "closure": [e for e in b["closure"] if e["unit_id"] not in gone],
        "defined_terms": [i for i in b["defined_terms"] if i not in gone],
        "cross_refs": [x | {"target_unit": None} if x["target_unit"] in gone else x
                       for x in b["cross_refs"]]}})


def _in_force_again(c: _Copy, keep: dict[str, Unit], docs: set[str],
                    rows: dict[str, list[RowRecord]],
                    rejected: dict[str, list[dict]] | None = None) -> None:
    """Superseded documents `docs` that never ended, as if they had not been recognised as
    versions. Of each only the units `keep` (by the id they had) stay, and in the drawbridge
    tables the `rows`: its others would repeat what is in force, which is another fault.
    `rejected` as in `repoint`."""
    gone = {u.unit_id for u in c.units if u.doc_id in docs} - {u.unit_id for u in keep.values()}
    units = [_without(keep[u.unit_id], gone) if u.unit_id in keep else u for u in c.units
             if u.unit_id in keep or u.doc_id not in docs]
    envelopes = _unlinked(c.envelopes, docs, None)
    repoint(c.path, units=_relinked(units, c, envelopes), envelopes=envelopes, rows=rows,
            rejected=rejected)


def _plant_version_overlap(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Older versions of cards, in force again."""
    pairs = _older_texts(c, rng, n)
    docs = {old.doc_id for old, _ in pairs}
    _in_force_again(c, {old.unit_id: old for old, _ in pairs}, docs, _rows_without(c.path, docs))
    return [_overlap_key(*p) for p in pairs]


def _rows_without(copy: Path, docs: set[str]) -> dict[str, list[RowRecord]]:
    """The rows, without those of `docs`, of the tables whose versions an audit compares."""
    tables_id = tables_overlay.read_head(copy)
    if tables_id is None:
        return {}
    tm = tables_overlay.load_manifest(copy, tables_id)
    return {t.table: [r for r in tables_overlay.load_rows(copy, tm, t.table)
                      if r.doc_id not in docs]
            for t in tm.tables if t.table in curation_config().value_columns}


def _near_version_overlap(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Two texts whose validity meets: the older document ends on the audit date, on which the
    newer one begins. It stays superseded: only so an audit reads both, one that includes what is
    superseded, and none reads a document that has ended and is not."""
    pairs = _older_texts(c, rng, n, last=True)
    envelopes = dict(c.envelopes)
    for old, new in pairs:
        envelopes[old.doc_id] = _changed(envelopes[old.doc_id], valid_to=AS_OF)
        envelopes[new.doc_id] = _changed(envelopes[new.doc_id], valid_from=AS_OF)
    repoint(c.path, units=_relinked(c.units, c, envelopes), envelopes=envelopes)
    return [_overlap_key(*p) for p in pairs]
