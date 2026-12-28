"""Planted faults and near misses of `dead_reference`."""

from __future__ import annotations

import random
from collections import Counter

from adr_eval.probes.curation_faults.copies import _Copy, _draw, _in_force, _replaced, repoint
from adr_store.units.envelope import Unit


def _references(c: _Copy) -> list[tuple[Unit, int, dict]]:
    """(card, k, reference) of every reference, `k` counting the provision's references to one
    target in text order."""
    seen: Counter[tuple] = Counter()
    out = []
    for u in sorted((u for u in c.units if u.type == "rule_card"),
                    key=lambda u: (u.doc_id, u.source_refs[0].start, u.unit_id)):
        for x in u.body["cross_refs"]:
            place = (u.doc_id, u.canonical_ref, x["target_ref"])
            out.append((u, seen[place], x))
            seen[place] += 1
    return out


def _reference_key(u: Unit, k: int, x: dict) -> dict:
    return {"doc_id": u.doc_id, "canonical_ref": u.canonical_ref,
            "target_ref": x["target_ref"], "k": k}


def _under(ref: str, target: str) -> bool:
    """Whether `ref` is `target` or a paragraph of it."""
    return ref == target or ref.startswith(f"{target}(")


def _dangling(u: Unit, target: str) -> Unit:
    """The card as the build writes it when `target` is not in its document: the reference
    dangles, and the closure loses the `cites` entries that no other resolved reference gives."""
    refs = [x | {"resolution": "dangling", "target_unit": None} if x["target_ref"] == target
            else x for x in u.body["cross_refs"]]
    live = [x["target_ref"] for x in refs
            if x["resolution"] == "resolved" and " CFR part " not in x["target_ref"]]
    closure = [e for e in u.body["closure"] if e["relation"] != "cites" or any(
        _under(e["ref"], t) for t in live)]
    return u.model_copy(update={"body": u.body | {"cross_refs": refs, "closure": closure}})


def _plant_dead_reference(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Resolved references of in-force cards to a provision, made dangling. The build looks a
    target up once for a whole document, so only a target is drawn that its document cites once,
    counting citations of the paragraphs under it.

    The cited provision itself stays in the store: taking it out would be a change of the text. So
    this fault tests that the check reads the resolution the build recorded, not that the build
    recorded the right one."""
    refs = [r for r in _references(c) if _in_force(c, r[0].doc_id)
            and r[2]["resolution"] == "resolved" and " CFR part " not in r[2]["target_ref"]]
    # how often a document cites each target, or something under it
    times: Counter[tuple[str, str]] = Counter()
    for u, _, x in refs:
        marks = x["target_ref"].split("(")
        times.update((u.doc_id, "(".join(marks[:i + 1])) for i in range(len(marks)))
    pool = [r for r in refs if times[r[0].doc_id, r[2]["target_ref"]] == 1]
    drawn = _draw(rng, n, "resolved references", pool)
    new: dict[str, Unit] = {}
    for u, _, x in drawn:
        new[u.unit_id] = _dangling(new.get(u.unit_id, u), x["target_ref"])
    repoint(c.path, units=_replaced(c.units, list(new.values())))
    return [_reference_key(*r) for r in drawn]


def _near_dead_reference(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """References that are not in the document and need not be: to another part; to the
    document's part as a whole; and dangling ones of cards that are not in force."""
    refs = _references(c)
    live = [r for r in refs if _in_force(c, r[0].doc_id)]
    drawn = _draw(
        rng, n, "references that only look dead",
        [r for r in live if r[2]["resolution"] == "external"],
        [r for r in refs if r[2]["resolution"] == "dangling" and not _in_force(c, r[0].doc_id)],
        [r for r in live if r[2]["resolution"] == "resolved"
         and " CFR part " in r[2]["target_ref"]])
    return [_reference_key(*r) for r in drawn]
