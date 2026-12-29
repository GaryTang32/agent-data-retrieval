"""A decision set applied to the units and the validity dates of a store (Phase 6 spec §8, L6).

    <store>/applicability/<snapshot>/curated-<curation_id[:16]>-<overlay_id[:16]>.json
                                                                       the curated validity dates
    <store>/units/<snapshot>/...                                       curated unit files and
                                                                       their manifest
    <store>/curation/reports/<units_id[:16]>.json                      what could not be applied

A curated build is always made from the **base**, an uncurated build, and is written beside it:
the base's files and every HEAD stay as they are. It is content-addressed like any build, and what
it holds depends on the base, the set and the stored documents only, so a set applied twice, or by
a fresh `build_units`, gives the same bytes. No model is asked: what a model wrote is in the base.

**Every proposal is checked again** on the base, by the rules it was approved by (`rules.check`,
`rules.conflict`). One that no longer holds (its target or its document is gone, a quote does not
stand where it stood) changes nothing and is listed as an `Orphan`. A waiver changes no unit: the
audit reads it, and it is no orphan here.

**The order** is fixed (spec §8): the end of a document into its units; references; aliases, added
concepts and the retirement of concepts, after which the cards of the documents whose concepts
changed are linked again; confirmed or emptied fields; added FAQs; the other retirements;
reviews. Unit ids never change. A changed unit names the proposals that changed it in
`lineage.curated_by`: those that name it, and for one that changed with another (a card that a
concept now defines a word of, a card that cited a retired one, the version before or after a
retired one) those that caused it.

**Access.** A unit is of one document and is served to who may read that document. What a set adds
to a unit is quoted from its own document or, for an alias, from another version of it, and the
versions of a source share their access (P14). A card is linked to concepts of its own document
only."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

from adr_store import applicability as ap
from adr_store.applicability import Applicability, ApplicabilityOverlay, Envelope
from adr_store.curation.audit import Caller
from adr_store.curation.checks.references import references
from adr_store.curation.model import (
    CurationRef,
    DecisionSet,
    Proposal,
    curation_id,
    json_bytes,
    proposal_id,
    sha256_hex,
)
from adr_store.curation.rules import check, conflict
from adr_store.curation.shape import CurationError
from adr_store.curation.state import (
    CurationStateError,
    curated_overlay_path,
    report_path,
    sync_path,
    write_set,
)
from adr_store.curation.view import View
from adr_store.records import canonical_json
from adr_store.store import Store, StoreError, _write_once, write_atomic
from adr_store.tables.parse import base_key
from adr_store.units.build import _span_check, unit_reports
from adr_store.units.closure import ClosureEntry, cites_entries, closure_census
from adr_store.units.concepts import _Labels, hidden_labels, link_concepts, place_of
from adr_store.units.contracts import (
    UNIT_CONTRACT_DIR,
    load_unit_contracts,
    unit_contract_sha256,
    validate_unit,
)
from adr_store.units.ecfr import provisions
from adr_store.units.envelope import (
    RETIRED,
    Unit,
    _doc_order,
    _rehashed,
    is_retired,
    link_versions,
    make_unit,
)
from adr_store.units.faq import KCS_FIELDS, _title
from adr_store.units.overlay import (
    UnitFile,
    UnitsError,
    UnitsManifest,
    load_units,
    load_units_manifest,
    write_units,
    write_units_manifest,
)

__all__ = ["RETIRED", "UNIT_KINDS", "Orphan", "curate_overlay", "curate_units", "is_retired",
           "write_curated_units"]

UNIT_KINDS = ("resolve_ref", "add_alias", "confirm_field", "add_unit", "retire", "review")


@dataclass(frozen=True)
class Orphan:
    """A proposal of the set that could not be applied, and why."""

    pid: str
    reason: str


class _Base(View):
    """What the proposals are checked on: the uncurated units, and every document of the store."""

    def __init__(self, store: Store, units: Iterable[Unit], envelopes: dict[str, Envelope],
                 corpus: str | None):
        self.path, self.store = Path(store.path), store
        self.caller = Caller(None, None, steward=False, snapshot=None)
        self.docs = frozenset(store.doc_ids())
        self._by_id = {u.unit_id: u for u in units}
        self.base = SimpleNamespace(units=list(self._by_id.values()), envelopes=envelopes,
                                    corpus=corpus)

    def unit(self, unit_id: str) -> Unit:
        if unit_id not in self._by_id:
            raise CurationError(f"there is no unit {unit_id}")
        return self._by_id[unit_id]


Applied = list[tuple[str, Proposal]]     # (proposal id, proposal), by id


def _holding(view: _Base, s: DecisionSet, kinds: tuple[str, ...]) -> tuple[Applied, list[Orphan]]:
    """The proposals of `kinds` that hold on the base, and the others. Of two that change one
    thing, which no approval lets into a set, the one with the lower id holds."""
    good: Applied = []
    orphans = []
    by_place: dict[str, Applied] = {}       # by the document or unit they change
    for p in s.proposals:
        if p.kind not in kinds:
            continue
        pid = proposal_id(p)
        try:
            check(view, p, date.min)        # only a waiver asks for the day
            place = by_place.setdefault(p.target.get("unit_id") or p.target["doc_id"], [])
            if first := next((i for i, q in place if conflict(p, q)), None):
                raise CurationError(f"it changes what the proposal {first[:12]} of the set changes")
        except CurationError as e:
            orphans.append(Orphan(pid, str(e)))
            continue
        place.append((pid, p))
        good.append((pid, p))
    return good, orphans


# -- validity --------------------------------------------------------------------------------------

def curate_overlay(derived: ApplicabilityOverlay, s: DecisionSet, store: Store
                   ) -> tuple[ApplicabilityOverlay | None, list[Orphan]]:
    """The derived dates with the ends that the set decides. None only for a set without any
    `set_end`: one whose every `set_end` is an orphan still has an overlay, equal to the derived
    one, so that a missing file always means a missing file (`applicability.overlay_file`)."""
    if not any(p.kind == "set_end" for p in s.proposals):
        return None, []
    good, orphans = _holding(_Base(store, (), derived.records, None), s, ("set_end",))
    records = dict(derived.records)
    for pid, p in good:
        env, quote = records[p.target["doc_id"]], p.evidence[0]
        source = ap.Provenance(field="valid_to", source=f"curation:{pid}", char_start=quote.start,
                               char_end=quote.end)
        records[env.doc_id] = env.model_copy(update={
            "valid_to": date.fromisoformat(p.change["valid_to"]),
            "provenance": sorted([*(x for x in env.provenance if x.field != "valid_to"), source],
                                 key=lambda x: (x.field, x.source))})
    return derived.model_copy(update={"records": records}), orphans


# -- units -----------------------------------------------------------------------------------------

class _Work:
    """The units while a set is applied, and the proposals that changed each."""

    def __init__(self, units: Iterable[Unit]):
        self.units = {u.unit_id: u for u in units}
        self.base = frozenset(self.units)
        self.by: dict[str, set[str]] = {}

    def put(self, unit: Unit, pids: Iterable[str]) -> None:
        self.units[unit.unit_id] = unit
        self.by.setdefault(unit.unit_id, set()).update(pids)

    def body(self, unit_id: str, pids: Iterable[str], **changes) -> None:
        u = self.units[unit_id]
        self.put(u.model_copy(update={"body": {**u.body, **changes}}), pids)

    def added(self) -> list[Unit]:
        return [u for i, u in self.units.items() if i not in self.base]

    def applicability(self, unit_id: str, pids: Iterable[str], **changes) -> None:
        u = self.units[unit_id]
        self.put(u.model_copy(update={
            "applicability": u.applicability.model_copy(update=changes)}), pids)

    def named(self, unit_id: str) -> Unit:
        u = self.units[unit_id]
        if not self.by.get(unit_id):
            return u
        return _rehashed(u.model_copy(update={"lineage": u.lineage.model_copy(update={
            "curated_by": sorted(self.by[unit_id])})}))


def _of(good: Applied, *kinds: str) -> Applied:
    return [(pid, p) for pid, p in good if p.kind in kinds]


def _end(work: _Work, good: Applied, units: Iterable[Unit]) -> None:
    ends = {p.target["doc_id"]: (pid, date.fromisoformat(p.change["valid_to"]))
            for pid, p in _of(good, "set_end")}
    for u in [u for u in units if u.doc_id in ends]:
        pid, end = ends[u.doc_id]
        work.applicability(u.unit_id, [pid], effective_to=end)


def _resolve_refs(work: _Work, good: Applied, store: Store) -> None:
    """Each reference as if the source had named what it was resolved to: it is resolved, names
    the card there, and the card's closure cites what is there. It keeps the target it was written
    with, by which findings and proposals name it."""
    for doc_id, group in groupby(sorted(good, key=lambda x: (x[1].target["doc_id"], x[0])),
                                 key=lambda x: x[1].target["doc_id"]):
        cards = [u for u in work.units.values() if u.type == "rule_card" and u.doc_id == doc_id]
        decided = {(p.target["canonical_ref"], p.target["target_ref"], p.target["k"]): (
            pid, p.change["resolved_ref"]) for pid, p in group}
        here = [(u, x, decided.get((u.canonical_ref, x["target_ref"], k)))
                for u, x, k in references(cards)]
        first: dict[str, str] = {}      # of a provision that the document holds twice
        for u in sorted(cards, key=_doc_order):
            first.setdefault(u.canonical_ref, u.unit_id)
        provs = sorted(provisions(store, doc_id), key=lambda x: x.start)
        card_of = {(u.doc_id, u.source_refs[0].start, u.source_refs[0].end): u for u in cards}
        for unit_id, refs in groupby(here, key=lambda x: x[0].unit_id):
            refs = list(refs)
            pids = [d[0] for _, _, d in refs if d is not None]
            if not pids:
                continue
            u = refs[0][0]
            span = (u.source_refs[0].start, u.source_refs[0].end)
            cites = cites_entries(
                ((x["target_ref"], x["resolution"]) if d is None else (d[1], "resolved")
                 for _, x, d in refs), [x for x in provs if (x.start, x.end) != span], card_of)
            work.body(unit_id, pids, cross_refs=[x if d is None else {
                **x, "resolution": "resolved", "target_unit": first.get(d[1])}
                for _, x, d in refs], closure=[
                    *(e.model_dump(mode="json") for e in cites),
                    *(e for e in u.body["closure"] if e["relation"] != "cites")])


def _span_of(p: Proposal, text: str) -> tuple[int, int]:
    return next((s.start, s.end) for s in p.evidence if s.quote == text)


def _added(work: _Work, good: Applied, make) -> list[Orphan]:
    """Put the unit `make` gives for each proposal; one whose unit is already there, or that it
    refuses (CurationError), changes nothing."""
    orphans = []
    for pid, p in good:
        try:
            unit = make(p)
        except CurationError as e:
            orphans.append(Orphan(pid, str(e)))
            continue
        if unit.unit_id in work.units:
            orphans.append(Orphan(pid, f"there is a unit {unit.unit_id} already"))
        else:
            work.put(unit, [pid])
    return orphans


def _concept(p: Proposal, store: Store, overlay: Applicability | None, corpus: str) -> Unit:
    """A concept as if the document defined it: the scope is that of the place its definition
    stands at. Its source spans are its quotes, the definition first."""
    doc_id, title, body = p.target["doc_id"], p.change["title"], p.change["body"]
    span = _span_of(p, body)
    kind, scope, path = place_of(store, corpus, doc_id, span[0], title)
    spans = dict.fromkeys([span, *((s.start, s.end) for s in p.evidence)])
    return make_unit(
        type_="concept", title=title, heading_path=list(path),
        canonical_ref=f"concept:{scope}:{base_key(title)}", text=body, doc_id=doc_id,
        spans=[(*x, "concept.definition@1") for x in spans], body={
            "pref_label": title, "alt_labels": [], "hidden_labels": hidden_labels(title),
            "definition": {"text": body, "span": list(span)},
            "scope": {"kind": kind, "ref": scope}, "scope_note": None, "broader": [],
            "narrower": [], "related": [], "exact_match": []},
        store=store, overlay=overlay, corpus=corpus)


def _faq(work: _Work, p: Proposal, retired: set[str], store: Store,
         overlay: Applicability | None, corpus: str) -> Unit:
    """An FAQ pair. It is named by where its question stands and not by its number, which other
    decisions would change. Refused where the document has a question already, other than in an
    FAQ that the same set retires (`retired`): that is how an answer is replaced."""
    doc_id, title, body = p.target["doc_id"], p.change["title"], p.change["body"]
    q, a = _span_of(p, title), _span_of(p, body)
    for u in work.units.values():
        if u.type != "faq" or u.doc_id != doc_id or u.unit_id in retired:
            continue
        if (asked := u.body["question"]) and (
                asked["span"][0] < q[1] and q[0] < asked["span"][1]):
            raise CurationError(f"the document has this question already, in {u.unit_id}")
    return make_unit(
        type_="faq", title=title, heading_path=[_title(store.text(doc_id))],
        canonical_ref=f"{corpus}:{doc_id} Q@{q[0]}", text=f"{title}\n{body}", doc_id=doc_id,
        spans=[(*q, "faq.question@1"), (*a, "faq.answer@1")], body={
            "question": {"text": title, "span": list(q)}, "answer": {"text": body, "span": list(a)},
            **dict.fromkeys(KCS_FIELDS)}, store=store, overlay=overlay, corpus=corpus)


def _concepts(work: _Work, good: Applied, store: Store, overlay: Applicability | None, corpus: str
              ) -> list[Orphan]:
    """Aliases and added concepts, and then the links of the cards of their documents, and of those
    of a retired concept, to the concepts that are left."""
    aliases = _of(good, "add_alias")
    before = {i: u for i, u in work.units.items() if u.type == "concept"}
    for pid, p in aliases:
        b = work.units[p.target["unit_id"]].body
        label = p.change["label"]
        work.body(p.target["unit_id"], [pid], alt_labels=sorted({*b["alt_labels"], label}),
                  hidden_labels=sorted({*b["hidden_labels"], *hidden_labels(label)}))
    orphans = _added(work, [(i, p) for i, p in _of(good, "add_unit")
                            if p.change["type"] == "concept"],
                     lambda p: _concept(p, store, overlay, corpus))
    retired = {p.target["unit_id"]: pid for pid, p in _of(good, "retire")
               if p.target["unit_id"] in before}
    live = [u for i, u in work.units.items() if u.type == "concept" and i not in retired]
    added = {u.unit_id: work.by[u.unit_id] for u in live if u.unit_id not in before}
    docs = {before[p.target["unit_id"]].doc_id for _, p in aliases} | {
        before[i].doc_id for i in retired} | {work.units[i].doc_id for i in added}
    cards = [u for u in work.units.values() if u.type == "rule_card" and u.doc_id in docs]
    if not cards:
        return orphans
    linked, closures = link_concepts(cards, live, {
        u.unit_id: [ClosureEntry.model_validate(e) for e in u.body["closure"]] for u in cards})
    # where each concept stood in a card before, and each alias as if it were a concept of its own
    old = _Labels(list(before.values()))
    alias = _Labels([before[p.target["unit_id"]].model_copy(update={
        "unit_id": pid, "body": {"hidden_labels": hidden_labels(p.change["label"])}})
        for pid, p in aliases])
    names = {pid: p.target["unit_id"] for pid, p in aliases}
    for was, now in zip(cards, linked, strict=True):
        closure = [e.model_dump(mode="json") for e in closures[was.unit_id]]
        terms = now.body["defined_terms"]
        if closure == was.body["closure"] and terms == was.body["defined_terms"]:
            continue
        at = old.mentions(was.doc_id, was.body["text"])
        # a card that none of them changed stays as it was built
        pids = {retired[i] for i in was.body["defined_terms"] if i in retired}
        pids.update(*(added[i] for i in terms if i in added))
        pids.update(pid for pid, k in alias.mentions(was.doc_id, was.body["text"]).items()
                    if names[pid] in terms and k < at.get(names[pid], k + 1))
        if pids:
            work.body(was.unit_id, pids, closure=closure, defined_terms=terms)
    return orphans


def _relink(work: _Work, good: Applied, overlay: Applicability | None) -> None:
    """The versions of each unit that the set adds or retires, linked again over the units that
    are left (`envelope.link_versions`), as if a retired one had never been there. A unit whose
    link changes for none of these stays as it was built."""
    if overlay is None:
        return
    by = {p.target["unit_id"]: {pid} for pid, p in _of(good, "retire")}
    gone = frozenset(by)
    by |= {u.unit_id: set(work.by[u.unit_id]) for u in work.added()}
    refs = {(u.type, u.canonical_ref) for u in map(work.units.get, by)}
    pool = [u for u in work.units.values() if (u.type, u.canonical_ref) in refs]
    # (type, ref, document) -> the units there that the set adds or retires
    here: dict[tuple[str, str, str], list[str]] = {}
    for i in by:
        u = work.units[i]
        here.setdefault((u.type, u.canonical_ref, u.doc_id), []).append(i)
    linked = link_versions([u.model_copy(update={"applicability": u.applicability.model_copy(
        update={"supersedes": None, "superseded_by": None})}) for u in pool], overlay)
    for was, now in zip(pool, linked, strict=True):
        for side in ("supersedes", "superseded_by"):
            old, new = getattr(was.applicability, side), getattr(now.applicability, side)
            if old == new:
                continue
            # who changed it: what the set adds or retires in the documents from this one to that
            # of the new link, or as far as a link was looked for
            pids, doc = set(by.get(was.unit_id, ())), was.doc_id
            end = None if new is None else work.units[new].doc_id
            while doc is not None:
                ids = here.get((was.type, was.canonical_ref, doc), ())
                pids.update(*(by[i] for i in ids))
                if doc == end or doc != was.doc_id and not gone.intersection(ids):
                    break
                env = overlay.records.get(doc)
                doc = None if env is None else getattr(env, side)
            if pids:
                work.applicability(was.unit_id, pids, **{side: new})


def _retire(work: _Work, good: Applied) -> None:
    """The status of each retired unit, and every unit that named one without that name: a closure
    entry, defined term or broader or narrower sense is dropped, a reference names no card."""
    gone = {p.target["unit_id"]: pid for pid, p in good}
    for i, pid in gone.items():
        work.applicability(i, [pid], status=RETIRED)
    for i, u in list(work.units.items()):
        b = u.body
        if u.type == "concept":
            lists = {k: b[k] for k in ("broader", "narrower")}
            named = {x for v in lists.values() for x in v} & gone.keys()
            new = {k: [x for x in v if x not in gone] for k, v in lists.items()}
        elif u.type == "rule_card":
            named = gone.keys() & {*(e["unit_id"] for e in b["closure"]), *b["defined_terms"],
                                   *(x["target_unit"] for x in b["cross_refs"])}
            new = {"closure": [e for e in b["closure"] if e["unit_id"] not in gone],
                   "defined_terms": [x for x in b["defined_terms"] if x not in gone],
                   "cross_refs": [{**x, "target_unit": None} if x["target_unit"] in gone else x
                                  for x in b["cross_refs"]]}
        else:
            continue
        if named:
            work.body(i, [gone[x] for x in named], **new)


def _confirm(work: _Work, good: Applied) -> None:
    for pid, p in good:
        name = p.target["field"]
        value = {**work.units[p.target["unit_id"]].body[name], "status": "verified"} if (
            p.change["verdict"] == "verified") else {
            "value": None, "quotes": [], "status": None, "null_reason": "ungrounded"}
        work.body(p.target["unit_id"], [pid], **{name: value})


def _review(work: _Work, good: Applied) -> None:
    for pid, p in good:
        c, u = p.change, work.units[p.target["unit_id"]]
        given = {"owner": c["owner"],
                 "last_verified_at": c["reviewed_at"] and date.fromisoformat(c["reviewed_at"]),
                 "review_due": c["review_due"] and date.fromisoformat(c["review_due"])}
        work.put(u.model_copy(update={"governance": u.governance.model_copy(update={
            k: v for k, v in given.items() if v is not None})}), [pid])


def _in_order(units: list[Unit], work: _Work) -> list[Unit]:
    """The units in the order they were given in, each added one before the first of its type with
    a greater id, or else after the last of its type."""
    out = [work.named(u.unit_id) for u in units]
    for u in sorted(work.added(), key=lambda u: u.unit_id):
        same = [k for k, x in enumerate(out) if x.type == u.type]
        at = next((k for k in same if out[k].unit_id > u.unit_id),
                  same[-1] + 1 if same else len(out))
        out.insert(at, work.named(u.unit_id))
    return out


def curate_units(units: list[Unit], s: DecisionSet, store: Store, overlay: Applicability | None,
                 corpus: str) -> tuple[list[Unit], list[Orphan]]:
    """The uncurated `units` of `store` with `s` applied, in the order they are given in, and the
    proposals that could not be (module docstring). `overlay` holds the validity dates of the set
    (`curate_overlay`), or the derived ones. Nothing is written, and no unit given is changed."""
    good, orphans = _holding(
        _Base(store, units, {} if overlay is None else overlay.records, corpus), s,
        ("set_end", *UNIT_KINDS))
    if not good:
        return list(units), orphans
    work = _Work(units)
    _end(work, good, units)
    _resolve_refs(work, _of(good, "resolve_ref"), store)
    orphans += _concepts(work, good, store, overlay, corpus)
    _confirm(work, _of(good, "confirm_field"))
    retired = {p.target["unit_id"] for _, p in _of(good, "retire")}
    orphans += _added(work, [(i, p) for i, p in _of(good, "add_unit") if p.change["type"] == "faq"],
                      lambda p: _faq(work, p, retired, store, overlay, corpus))
    _end(work, good, work.added())      # an added unit ends with its document, as any other
    _retire(work, _of(good, "retire"))
    _relink(work, good, overlay)
    _review(work, _of(good, "review"))
    return _in_order(units, work), sorted(orphans, key=lambda o: o.pid)


# -- a curated build -------------------------------------------------------------------------------

def _derived(store_path: Path, m: UnitsManifest) -> ApplicabilityOverlay | None:
    """The overlay the base was built with, which is a derived one."""
    if m.applicability is None:
        return None
    if ap.load_overlay(store_path, m.snapshot, m.applicability, curation=None) is None:
        raise StoreError(f"{ap.overlay_path(store_path, m.snapshot)} is missing: the applicability "
                         f"overlay that the units were built with; run `adr applicability derive`")
    return ApplicabilityOverlay.model_validate_json(
        ap.overlay_path(store_path, m.snapshot).read_bytes())


def curated_dates(store_path: Path, base_units_id: str, s: DecisionSet
                  ) -> tuple[Path, bytes] | None:
    """The file of the applicability overlay of `s` on the base, and what it must hold; None when
    the set has none of its own."""
    m = load_units_manifest(store_path, base_units_id)
    derived = _derived(store_path, m)
    dates = None if derived is None else curate_overlay(
        derived, s, Store.open(store_path, m.snapshot))[0]
    return None if dates is None else _overlay_place(store_path, curation_id(s), dates)


def _overlay_place(store_path: Path, curation: str, overlay: ApplicabilityOverlay
                   ) -> tuple[Path, bytes]:
    data = canonical_json(overlay)
    return curated_overlay_path(store_path, overlay.snapshot, curation, sha256_hex(data)), data


def _write_overlay(store_path: Path, curation: str, overlay: ApplicabilityOverlay) -> str:
    """Write the curated overlay once; its id."""
    path, data = _overlay_place(store_path, curation, overlay)
    try:
        _write_once(path, data)
    except StoreError as e:
        raise CurationStateError(f"{path} is damaged: it does not hold the dates that its name is "
                                 f"the id of; it is not replaced") from e
    return sha256_hex(data)


def _report_of(base: dict, units: list[Unit], store: Store) -> dict:
    """The report of a curated unit file: the base's, with what it counts of the references
    counted again, without the retired cards: nobody reads what those cite. It names no decision
    set, since two sets can give one file."""
    if base["type"] != "rule_card":
        return base
    docs = sorted({u.doc_id for u in units})
    live = [u for u in units if not is_retired(u)]
    return base | closure_census(live, [p for d in docs for p in provisions(store, d)])


def _write_type(store_path: Path, m: UnitsManifest, f: UnitFile, contract, units: list[Unit],
                report: dict, store: Store) -> UnitFile:
    of_store = _span_check(store)
    for u in units:
        if u.lineage.curated_by and (problems := validate_unit(contract, u) + of_store(u)):
            raise UnitsError(f"the decisions make a unit that is not valid, {u.unit_id}: "
                             f"{'; '.join(problems)}")
    return write_units(store_path, m.snapshot, contract,
                       sorted(units, key=lambda u: (u.doc_id, u.unit_id)),
                       _report_of(report, units, store), _span_check(store),
                       rejected=report["rejected"])


def write_curated_units(store_path: Path, base_units_id: str, s: DecisionSet, *,
                        contracts_dir: Path = UNIT_CONTRACT_DIR) -> tuple[str, list[Orphan]]:
    """Write the units build `base_units_id` with `s` applied: the decision set, its applicability
    overlay when it ends a document, the unit files it changes and the manifest, which names the
    set and the base. Returns its id and the proposals that could not be applied, which are
    written to `curation/reports/` too, also when there are none. No HEAD moves. Refused
    (StoreError): a base that is itself a curated build, one without validity dates when the set
    ends a document, and one built with other unit contracts than those of `contracts_dir`."""
    store_path = Path(store_path)
    m = load_units_manifest(store_path, base_units_id)
    if m.curation is not None:
        raise UnitsError(f"units {base_units_id[:12]} are themselves a curated build, of decision "
                         f"set {m.curation.id[:12]}; a set is applied to an uncurated one")
    contracts = load_unit_contracts(contracts_dir)
    for f in m.units:
        if f.type not in contracts or unit_contract_sha256(
                contracts[f.type]) != f.contract_sha256:
            raise UnitsError(f"units {base_units_id[:12]} were built with another contract of "
                             f"{f.type}; build them again with `adr units build`")
    store = Store.open(store_path, m.snapshot)
    derived = _derived(store_path, m)
    if derived is None and any(p.kind == "set_end" for p in s.proposals):
        raise StoreError(f"units {base_units_id[:12]} were built without validity dates, so no "
                         f"document can be ended; run `adr applicability derive` and build them "
                         f"again")
    dates, orphans = (None, []) if derived is None else curate_overlay(derived, s, store)
    curation = write_set(store_path, s)
    if dates is not None:
        applicability = _write_overlay(store_path, curation, dates)
    else:
        dates, applicability = derived, m.applicability
    base = load_units(store_path, m)
    units, more = curate_units(base, s, store, None if dates is None else Applicability(
        applicability, dates.snapshot, dict(dates.records)), m.corpus)
    orphans = sorted({o.pid: o for o in [*orphans, *more]}.values(), key=lambda o: o.pid)
    reports = unit_reports(store_path, base_units_id)
    files = []
    for f in m.units:
        mine = [u for u in units if u.type == f.type]
        files.append(_write_type(store_path, m, f, contracts[f.type], mine, reports[f.type], store)
                     if any(u.lineage.curated_by for u in mine) else f)
    curated = m.model_copy(update={"applicability": applicability, "units": files,
                                   "curation": CurationRef(id=curation, base=base_units_id)})
    report = report_path(store_path, sha256_hex(canonical_json(curated)))
    write_atomic(report, json_bytes([asdict(o) for o in orphans]))
    for path in (report, report.parent):
        sync_path(path)
    return write_units_manifest(store_path, curated)[0], orphans
