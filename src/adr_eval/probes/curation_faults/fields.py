"""Planted faults and near misses of `unverified_field` and `review_overdue`."""

from __future__ import annotations

import random
from datetime import date, timedelta

from adr_eval.probes.curation_faults.copies import (
    AS_OF,
    _Copy,
    _draw,
    _in_force,
    _replaced,
    repoint,
)
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit, _rehashed

# -- unverified_field --------------------------------------------------------------------------

def _fields(c: _Copy, status: str | None) -> list[tuple[Unit, str]]:
    return [(u, name) for u in c.units if _in_force(c, u.doc_id)
            for name, f in sorted(units_overlay._model_fields(u).items())
            if f["status"] == status and f["null_reason"] != "not_extracted"]


def _field_key(u: Unit, name: str) -> dict:
    return {"doc_id": u.doc_id, "canonical_ref": u.canonical_ref, "field": name}


def _plant_unverified_field(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Verified model-written values, marked as the build marks one its quotes do not confirm."""
    drawn = _draw(rng, n, "verified fields", _fields(c, "verified"))
    new: dict[str, Unit] = {}
    for u, name in drawn:
        u = new.get(u.unit_id, u)
        new[u.unit_id] = u.model_copy(update={"body": u.body | {
            name: u.body[name] | {"status": "auto-accepted"}}})
    repoint(c.path, units=_replaced(c.units, list(new.values())))
    return [_field_key(*d) for d in drawn]


def _near_unverified_field(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Verified values; and fields a model was asked for and left, or lost, empty."""
    return [_field_key(*d) for d in _draw(rng, n, "fields that only look unverified",
                                          _fields(c, "verified"), _fields(c, None))]


# -- review_overdue ----------------------------------------------------------------------------

def _review(c: _Copy, dues: list[tuple[Unit, date]]) -> list[dict]:
    """Give each unit the review date, a year after a review."""
    repoint(c.path, units=_replaced(c.units, [_rehashed(u.model_copy(update={
        "governance": u.governance.model_copy(update={
            "review_due": due, "last_verified_at": due - timedelta(days=365)})}))
        for u, due in dues]))
    return [{"doc_id": u.doc_id, "canonical_ref": u.canonical_ref,
             "review_due": due.isoformat()} for u, due in dues]


def _unreviewed(c: _Copy, in_force: bool) -> list[Unit]:
    return [u for u in c.units if u.governance.review_due is None
            and _in_force(c, u.doc_id) is in_force]


def _plant_review_overdue(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """In-force units whose review was due 1 to 365 days before the audit."""
    drawn = _draw(rng, n, "units without a review date", _unreviewed(c, True))
    return _review(c, [(u, AS_OF - timedelta(days=rng.randint(1, 365))) for u in drawn])


def _near_review_overdue(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """In-force units whose review is due on the audit date; and units not in force whose review
    date has passed."""
    due = [(u, AS_OF) for u in _unreviewed(c, True)]
    past = [(u, AS_OF - timedelta(days=30)) for u in _unreviewed(c, False)]
    return _review(c, _draw(rng, n, "units without a review date", due, past))
