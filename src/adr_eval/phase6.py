"""The retrieval check of `adr curate apply` (Phase 6 spec, criterion A4; preflight L5): no gov v0.2
dev item may lose its evidence when a decision set is put in force.

Each dev item is searched twice on each of two handles, with the default filters and as of the day
of the apply, since a date that a decision set ends a document on shows only in the second. An
evidence span is found when a chunk among the first `TOP` hits, or one that a hit stands for,
overlaps it. An item is lost when a span that is found on the base is not found on the candidate in
the same search. Spans of a document that the set itself ends are left out: ending it says that its
text no longer holds; an item that loses only such spans is exempt. Nothing is logged, and only item
ids and counts are returned."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from adr_eval.models import GoldenItem, load_items
from adr_store.curation.apply import Evaluate, Retrieval
from adr_store.curation.checks.parts import corpus_of
from adr_store.handles import Handle
from adr_store.store import StoreError
from adr_store.tools import Tools

TOP = 10
_READ = ("snapshot", "index", "applicability", "dedup")     # what a search reads of a handle


class _QuietTools(Tools):
    def _append_log(self, entry: dict) -> None:
        pass


def _found(tools: Tools, item: GoldenItem, handle: Handle, as_of: date | None) -> set[int]:
    """The numbers of the evidence spans of the item that its search returns."""
    filters = None if as_of is None else {"as_of": as_of.isoformat()}
    hits = tools.search(item.question, TOP, filters=filters, handle=handle.model_dump()).hits
    chunks = tools.active_index().chunks if any(h.alternates for h in hits) else {}
    places = [(h.doc_id, h.char_start, h.char_end) for h in hits] + [
        (a.doc_id, chunks[a.chunk_id].char_start, chunks[a.chunk_id].char_end)
        for h in hits for a in h.alternates]
    return {n for n, e in enumerate(item.evidence) if any(
        d == e.doc_id and start < e.char_end and e.char_start < end for d, start, end in places)}


def retrieval_lost(store_path: Path, golden: Path, as_of: date) -> Evaluate:
    """The check (module docstring) of the store on the dev items of the file `golden`, as the
    argument `retrieval` of `curation.apply.apply_set`. StoreError when it holds none, or an item of
    another corpus than the store's."""
    try:
        items = [i for i in load_items(golden) if i.split == "dev" and i.status != "rejected"]
    except (OSError, ValueError) as e:
        raise StoreError(f"cannot read the golden file {golden}: {str(e).splitlines()[0]}") from e
    if not items:
        raise StoreError(f"{golden} holds no dev item")
    corpus = corpus_of(store_path)      # None: nothing tells it, and `apply_set` refuses the store
    if corpus is not None and (other := sorted({i.corpus for i in items} - {corpus})):
        raise StoreError(f"{golden} holds {', '.join(other)} items, and the store is of {corpus}")
    tools = _QuietTools(store_path)
    memo: dict[tuple, set[int]] = {}

    def found(item: GoldenItem, handle: Handle, day: date | None) -> set[int]:
        key = (item.id, day, *(getattr(handle, f) for f in _READ))
        if key not in memo:
            memo[key] = _found(tools, item, handle, day)
        return memo[key]

    def evaluate(base: Handle, candidate: Handle, ended: frozenset[str]) -> Retrieval:
        lost, exempt, hits = [], 0, [0, 0]
        for i in items:
            for k, h in enumerate((base, candidate)):
                hits[k] += any(found(i, h, day) for day in (None, as_of))
            gone = {i.evidence[n].doc_id for day in (None, as_of)
                    for n in found(i, base, day) - found(i, candidate, day)}
            if gone - ended:
                lost.append(i.id)
            exempt += bool(gone) and gone <= ended
        return Retrieval(tuple(lost), len(items), *hits, exempt, as_of)

    return evaluate
