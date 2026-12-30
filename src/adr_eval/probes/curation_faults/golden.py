"""Planted faults and near misses of `stale_golden`: golden items made from a copy."""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from itertools import islice

from adr_eval.models import Answer, Checks, Evidence, GoldenItem, GoldQuery, Provenance
from adr_eval.probes.curation_faults.copies import AS_OF, GOLDEN, _Copy
from adr_store.applicability import Envelope
from adr_store.records import canonical_json
from adr_store.store import Store, write_atomic


def _golden_item(c: _Copy, id_: str, evidence: list[Evidence], as_of: date | None) -> GoldenItem:
    return GoldenItem(
        id=id_, corpus=c.corpus, snapshot=c.snapshot,
        qtype="insufficient" if not evidence else "factoid" if as_of is None else "policy_asof",
        question="What does this document say here?", as_of=as_of,
        answer=Answer(kind="text", value=evidence[0].quote) if evidence else Answer(
            kind="abstain", value=None), evidence=evidence,
        gold_query=GoldQuery(store="raw", op="lookup" if evidence else "abstain"), rarity=None,
        split=None, provenance=Provenance(model="none", prompt_hash="0" * 64, seed=0,
                                          created=datetime(2026, 12, 28, tzinfo=UTC)),
        checks=Checks(), status="auto_verified")


def _add_items(c: _Copy, rng: random.Random,
               made: list[tuple[list[Evidence], date | None]]) -> list[dict]:
    """Add an item for each (evidence, `as_of`) to the copy's golden file."""
    path = c.path / GOLDEN
    items = [_golden_item(c, f"made-{rng.getrandbits(64):016x}", *m) for m in made]
    old = path.read_bytes() if path.is_file() else b""
    write_atomic(path, old + b"".join(canonical_json(i) for i in items))
    return [{"item_id": i.id} for i in items]


def _newest(envelopes: Mapping[str, Envelope], doc_id: str) -> str:
    """The last version of the document's chain."""
    while doc_id in envelopes and (newer := envelopes[doc_id].superseded_by) is not None:
        doc_id = newer
    return doc_id


def _quote(rng: random.Random, doc_id: str, text: str,
           fit: Callable[[str], bool] = lambda said: True) -> Evidence | None:
    """A line of the text that `fit`s (it is given with single spaces), as evidence; None when
    there is none. Lines of 12 to 400 characters are read, as a quote is."""
    lines, at = [], 0
    for line in text.split("\n"):
        said = line.strip()
        if 12 <= len(said) <= 400:
            start = at + line.index(said)
            lines.append((start, start + len(said)))
        at += len(line) + 1
    for start, end in rng.sample(lines, len(lines)):
        if fit(" ".join(text[start:end].split())):
            return Evidence(doc_id=doc_id, char_start=start, char_end=end, quote=text[start:end])
    return None


def _older_quotes(c: _Copy, rng: random.Random, n: int, *, stands: bool) -> list[Evidence]:
    """A line of each of up to `n` superseded documents, which the newest version still has or
    (not `stands`) no longer has."""
    store, out = Store.open(c.path, c.snapshot), []
    held = set(store.doc_ids())
    old = sorted(d for d in held if d in c.envelopes and c.envelopes[d].superseded_by is not None
                 and _newest(c.envelopes, d) in held)
    for d in rng.sample(old, len(old)):
        newest = store.text(_newest(c.envelopes, d))
        lines = {" ".join(line.split()) for line in newest.split("\n")}     # most are found here
        whole = " ".join(newest.split())
        q = _quote(rng, d, store.text(d), lambda said, lines=lines, whole=whole: (
            said in lines or said in whole) is stands)
        if q is not None:
            out.append(q)
        if len(out) == n:
            break
    return out


def _current_quotes(c: _Copy, rng: random.Random, n: int) -> list[Evidence]:
    """A line of each of up to `n` documents that no newer version replaces."""
    store = Store.open(c.path, c.snapshot)
    docs = sorted(d for d in store.doc_ids()
                  if d not in c.envelopes or c.envelopes[d].superseded_by is None)
    found = (_quote(rng, d, store.text(d)) for d in rng.sample(docs, len(docs)))
    return list(islice((q for q in found if q is not None), n))


def _plant_stale_golden(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Items one of whose documents is not in the store, every other one with an `as_of` date,
    which is no excuse; and, where there are versions, items on one or two older ones whose text
    is gone from the newest."""
    gone = _older_quotes(c, rng, n, stands=False)
    current = _current_quotes(c, rng, n)
    made: list[tuple[list[Evidence], date | None]] = []
    for i in range(n):
        if gone and i % 2 == 0:
            made.append((rng.sample(gone, rng.randint(1, min(2, len(gone)))), None))
        else:
            absent = Evidence(doc_id=f"{rng.getrandbits(256):064x}", char_start=0, char_end=17,
                              quote="It was withdrawn.")
            made.append(([rng.choice(current), absent], AS_OF if i % 4 == 1 else None))
    return _add_items(c, rng, made)


def _near_stale_golden(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Items that ask about the day of an older version, whose text is gone from the newest; on
    an older version, of text that the newest still has; on an older and a current one; on a
    current one; and without evidence."""
    gone = _older_quotes(c, rng, n, stands=False)
    same = _older_quotes(c, rng, n, stands=True)
    current = _current_quotes(c, rng, n)
    kinds: list[Callable[[], tuple[list[Evidence], date | None]]] = []
    if gone:
        def asked() -> tuple[list[Evidence], date | None]:
            q = rng.choice(gone)
            return [q], c.envelopes[q.doc_id].valid_from or AS_OF

        kinds.append(asked)
    if same:
        kinds.append(lambda: ([rng.choice(same)], None))
    if gone:
        kinds.append(lambda: ([rng.choice(gone), rng.choice(current)], None))
    kinds += [lambda: ([rng.choice(current)], None), lambda: ([], None)]
    return _add_items(c, rng, [kinds[i % len(kinds)]() for i in range(n)])
