"""Planted faults and near misses for the curation audit (Phase 6 spec §11, A1 and A2):
deterministic, no model calls.

`scratch_copy` copies a store. `plant` puts `n` faults of one check into the copy; `near_misses`
names `n` things of the copy that look like the fault and are not, making them where the store has
none. Each is a `Planted`: every item of its `key` is in the subject of the finding that must name
it (or, for a near miss, that must not exist). This module imports no check, so that a check is
never tested against its own reading of the rules; `_in_force` is written out again here for the
same reason.

**What is planted** is a state the build writes when it misreads one thing: a real unit or document
of the copy with one fact changed, its unit still valid under its contract and every span still
re-slicing. Both functions edit files under the copy, with plain file writes and not through a gate,
and leave it consistent (`repoint`), so that nothing but the planted fault is new to an audit. The
reports written beside the files (the derive report, the unit reports' own counts) and the edges in
the graph's shards keep describing the store the copy was made from. Existing files are replaced,
never written into.

**Only a scratch copy is written to.** `scratch_copy` marks what it makes with a file `MARKER` that
names the source and the copy itself; every function that writes refuses a store without it, one
whose marker names another path (a marker that was copied along with a store, or a copy that was
moved), and one with a link that leads out of it.

**Draws** are seeded, and no target is drawn twice in one call. A target at fault is never drawn
again, neither by a second `plant` nor by `near_misses`; so on one copy call `plant` first.

**The date.** Faults and near misses are made for an audit as of `AS_OF`.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import zip_longest
from pathlib import Path
from typing import Any

from adr_store import applicability as ap
from adr_store.applicability import Applicability, ApplicabilityOverlay, Envelope
from adr_store.curation.config import curation_config
from adr_store.curation.model import Check
from adr_store.curation.state import serving
from adr_store.graph.overlay import _manifest_bytes, load_graph_manifest
from adr_store.records import canonical_json
from adr_store.store import StoreError, write_atomic
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.provenance import RowRecord
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit, _rehashed, link_versions

AS_OF = date(2026, 12, 28)
MARKER = "scratch-copy.json"        # in the root of a scratch copy: its path and its source's

_CORPORA: dict[Check, tuple[str, ...]] = {
    "dead_reference": ("gov",),
    "open_ended": ("gov",),
    "version_overlap": ("gov",),
    "unverified_field": ("gov", "bench"),
    "review_overdue": ("gov", "research", "bench"),
}


@dataclass(frozen=True)
class Planted:
    check: Check
    key: dict[str, Any]     # what the finding must name (a near miss: must not name)
    near_miss: bool


def can_hold(corpus: str, check: Check) -> bool:
    """Whether a store of `corpus` can hold the fault. False for:
    - `dead_reference` on research and bench: only rule cards hold references, and only gov has
      rule cards;
    - `open_ended` on research and bench: their documents have no validity dates and none is a
      temporary rule;
    - `version_overlap` on research and bench: their documents have no dates and no versions, so
      no provision has a second text;
    - `unverified_field` on research: no model writes any field of its concepts and table records.
    Every unit has a review date field, so every corpus can hold `review_overdue`."""
    return corpus in _CORPORA[check]


# -- a scratch copy ----------------------------------------------------------------------------

def scratch_copy(src: Path, dst: Path) -> Path:
    """Copy the store `src` to `dst`, which must not exist, and mark it as a scratch copy. Links
    are followed, so the copy shares nothing with its source. The marker is written last, and a
    marker of the source is left out: a copy that was cut short has none and is refused like any
    other store."""
    src, dst = Path(src), Path(dst)
    if dst.resolve().is_relative_to(src.resolve()):
        raise ValueError(f"{dst} is inside the store it would be a copy of")
    shutil.copytree(src, dst, ignore=lambda directory, names: [
        MARKER] if Path(directory) == src and MARKER in names else [])
    write_atomic(dst / MARKER, (json.dumps({
        "path": str(dst.resolve()), "scratch_copy_of": str(src.resolve())}) + "\n").encode("utf-8"))
    return dst


def _marked_path(store_path: Path) -> str | None:
    """The path that the store's marker gives as its own; None without a (readable) marker."""
    try:
        marker = json.loads((store_path / MARKER).read_bytes())
    except (OSError, ValueError):
        return None
    return marker.get("path") if isinstance(marker, dict) else None


def _scratch(path: Path) -> Path:
    """`path`, refused (ValueError) unless it is a scratch copy with nothing outside it and no
    decision set in force."""
    path = Path(path)
    root = path.resolve()
    if _marked_path(path) != str(root):
        raise ValueError(f"{path} is not a scratch copy (it has no {MARKER} that names it); faults "
                         f"are planted only in one made by `scratch_copy`")
    for directory, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            p = Path(directory, name)
            if p.is_symlink() and not p.resolve().is_relative_to(root):
                raise ValueError(f"{p} leads to {p.resolve()}, outside the copy; nothing is "
                                 f"planted")
    if serving(path).curation is not None:
        raise ValueError(f"{path}: faults are planted in a copy without decisions in force")
    return path


# -- a consistent copy -------------------------------------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _put_lines(directory: Path, old: Any, name: str, lines: list[bytes], count: str) -> Any:
    """Write the data file that replaces the one `old` lists (a `UnitFile` or `TableFile`, whose
    rows are counted by its field `count`), and its report with the new hash and count; the
    manifest's entry of it."""
    data = b"".join(lines)
    sha = _sha256(data)
    new = old.model_copy(update={"file": f"{name}-v{old.contract_version}-{sha[:16]}.jsonl",
                                 "sha256": sha, count: len(lines)})
    if new != old:
        write_atomic(directory / new.file, data)
        report = json.loads((directory / old.file).with_suffix(".report.json").read_bytes())
        report |= {"sha256": sha, count: len(lines)}
        write_atomic((directory / new.file).with_suffix(".report.json"),
                     (json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False)
                      + "\n").encode("utf-8"))
    return new


def _put_head(copy: Path, part: str, id_: str) -> None:
    write_atomic(copy / part / "HEAD", f"{id_}\n".encode())


def repoint(copy: Path, *, units: list[Unit] | None = None,
            envelopes: Mapping[str, Envelope] | None = None,
            rows: Mapping[str, list[RowRecord]] | None = None) -> None:
    """Replace the copy's units (all of them), envelopes (all) or tables' rows (of the tables
    named) and move every id that follows: the tables manifest names the overlay; the units
    manifest and the table records name the tables, and the manifest the overlay; the graph
    manifest names the units and the tables. Each HEAD then names its new manifest. The graph is
    not built again: its build directory is copied under the new id. A part the store does not
    have, or whose content stays the same, is left alone. Bindings are not re-pointed: no audit
    check reads them. ValueError for a store that `_scratch` refuses."""
    copy = _scratch(copy)
    ids = serving(copy)
    m = units_overlay.load_units_manifest(copy, ids.units)
    moved: dict[str | None, str] = {}       # old id -> new id

    if envelopes is not None:
        path = ap.overlay_path(copy, m.snapshot)
        old = path.read_bytes()
        data = canonical_json(ApplicabilityOverlay.model_validate_json(old).model_copy(
            update={"records": dict(envelopes)}))
        write_atomic(path, data)
        moved[_sha256(old)] = _sha256(data)

    tables_id = tables_overlay.read_head(copy)
    if tables_id is not None:
        tm = tables_overlay.load_manifest(copy, tables_id)
        directory = copy / tables_overlay.TABLES_DIR / tm.snapshot
        files = [t if rows is None or t.table not in rows else
                 _put_lines(directory, t, t.table, [canonical_json(r) for r in rows[t.table]],
                            "rows") for t in tm.tables]
        data = canonical_json(tm.model_copy(update={
            "applicability": moved.get(tm.applicability, tm.applicability), "tables": files}))
        if (new := _sha256(data)) != tables_id:
            write_atomic(directory / f"tables-{new[:16]}.json", data)
            _put_head(copy, tables_overlay.TABLES_DIR, new)
            moved[tables_id] = new

    units = units_overlay.load_units(copy, m) if units is None else units
    units = [_on_tables(u, moved[u.tables_id]) if u.tables_id in moved else u for u in units]
    by_type: dict[str, list[Unit]] = {f.type: [] for f in m.units}
    for u in units:
        by_type[u.type].append(u)
    directory = copy / units_overlay.UNITS_DIR / m.snapshot
    files = [_put_lines(directory, f, f.type,
                        [canonical_json(u) for u in sorted(by_type[f.type],
                                                           key=lambda u: u.unit_id)],
                        "units") for f in m.units]
    data = canonical_json(m.model_copy(update={
        "applicability": moved.get(m.applicability, m.applicability),
        "tables_id": moved.get(m.tables_id, m.tables_id), "units": files}))
    if (new := _sha256(data)) != ids.units:
        write_atomic(directory / f"units-{new[:16]}.json", data)
        _put_head(copy, units_overlay.UNITS_DIR, new)
        moved[ids.units] = new

    if ids.graph is None:
        return
    gm = load_graph_manifest(copy, ids.graph)
    data = _manifest_bytes(gm.model_copy(update={
        "units_id": moved.get(gm.units_id, gm.units_id),
        "tables_id": moved.get(gm.tables_id, gm.tables_id)}))
    if (new := _sha256(data)) != ids.graph:
        builds = copy / "graph" / "builds"
        shutil.copytree(builds / ids.graph, builds / new,
                        ignore=shutil.ignore_patterns("manifest.json"), dirs_exist_ok=True)
        write_atomic(builds / new / "manifest.json", data)
        _put_head(copy, "graph", new)


def _on_tables(u: Unit, tables_id: str) -> Unit:
    """A table record as a build on the tables `tables_id` writes it."""
    return _rehashed(u.model_copy(update={"tables_id": tables_id, "body": u.body | {
        "pointer": u.body["pointer"] | {"tables_id": tables_id}}}))


# -- reading and drawing -----------------------------------------------------------------------

@dataclass(frozen=True)
class _Copy:
    path: Path
    corpus: str
    snapshot: str
    units: list[Unit]
    envelopes: dict[str, Envelope]


def _read(path: Path) -> _Copy:
    path = _scratch(path)
    m = units_overlay.load_units_manifest(path, serving(path).units)
    overlay = ap.load_overlay(path, m.snapshot, m.applicability)
    if overlay is None and m.applicability is not None:
        raise StoreError(f"{ap.overlay_path(path, m.snapshot)} is missing")
    return _Copy(path, m.corpus, m.snapshot, units_overlay.load_units(path, m),
                 {} if overlay is None else overlay.records)


def _in_force(c: _Copy, doc_id: str) -> bool:
    e = c.envelopes.get(doc_id)
    if e is None:
        return True
    ended = e.valid_to is not None and e.valid_to <= AS_OF
    begun = e.valid_from is None or e.valid_from <= AS_OF
    return begun and not ended and e.superseded_by is None and e.status != "proposed_rule"


def _draw(rng: random.Random, n: int, what: str, *pools: list) -> list:
    """`n` members of the pools, taken from each pool in turn so that every kind is drawn;
    ValueError when they hold fewer."""
    if sum(map(len, pools)) < n:
        raise ValueError(f"the copy holds {sum(map(len, pools))} {what}, not {n}")
    mixed = zip_longest(*(rng.sample(p, len(p)) for p in pools))
    return [x for row in mixed for x in row if x is not None][:n]


def _replaced(units: list[Unit], new: list[Unit]) -> list[Unit]:
    by_id = {u.unit_id: u for u in new}
    return [by_id.get(u.unit_id, u) for u in units]


def _relinked(units: list[Unit], c: _Copy, envelopes: dict[str, Envelope]) -> list[Unit]:
    """`units` with the applicability a build gives them under `envelopes`."""
    out = []
    for u in units:
        e = envelopes[u.doc_id]
        out.append(_rehashed(u.model_copy(update={"applicability": u.applicability.model_copy(
            update={"status": "superseded" if e.superseded_by else "validated",
                    "effective_from": e.valid_from, "effective_to": e.valid_to,
                    "supersedes": None, "superseded_by": None, "chain": e.chain_id})})))
    return link_versions(out, Applicability("", c.snapshot, envelopes))


def _changed(e: Envelope, **fields) -> Envelope:
    """The envelope with `fields` set; a field set to null loses its provenance, as when it was
    never read."""
    return e.model_copy(update=fields | {"provenance": [
        p for p in e.provenance if fields.get(p.field, "") is not None]})


# -- dead_reference ----------------------------------------------------------------------------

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

def _older_texts(c: _Copy, rng: random.Random, n: int) -> list[tuple[Unit, Unit]]:
    """`n` pairs (a superseded card, the in-force card of its provision with another text), one
    per provision, from as few superseded documents as hold them. Left out: a card that would
    show a fault of its own if it came into force (a dangling reference, an unverified field, a
    text that an in-force card also has)."""
    live: dict[str, list[Unit]] = {}
    old: dict[str, dict[str, list[Unit]]] = {}
    for u in c.units:
        if u.type != "rule_card":
            continue
        if _in_force(c, u.doc_id):
            live.setdefault(u.canonical_ref, []).append(u)
        elif c.envelopes[u.doc_id].superseded_by:
            old.setdefault(u.doc_id, {}).setdefault(u.canonical_ref, []).append(u)
    texts = {u.hashes["text"] for us in live.values() for u in us}

    def fit(u: Unit) -> bool:
        fields = units_overlay._model_fields(u).values()
        return (u.hashes["text"] not in texts
                and all(x["resolution"] != "dangling" for x in u.body["cross_refs"])
                and all(f["status"] != "auto-accepted" for f in fields))

    pools = {d: [(us[0], live[ref][0]) for ref, us in sorted(by_ref.items())
                 if len(us) == 1 and len(live.get(ref, [])) == 1 and fit(us[0])]
             for d, by_ref in sorted(old.items())}
    docs = rng.sample(list(pools), len(pools))
    docs.sort(key=lambda d: len(pools[d]) < n)      # first those that hold all n
    out: dict[str, tuple[Unit, Unit]] = {}          # by provision
    for d in docs:
        pool = [p for p in pools[d] if p[0].canonical_ref not in out]
        for pair in rng.sample(pool, min(n - len(out), len(pool))):
            out[pair[0].canonical_ref] = pair
    if len(out) < n:
        raise ValueError(f"the copy holds {len(out)} provisions with an older text, not {n}")
    return list(out.values())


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
    """A card without what names the units `gone`: a closure entry or defined term is dropped, a
    reference keeps its target and names no unit."""
    b = u.body
    return u.model_copy(update={"body": b | {
        "closure": [e for e in b["closure"] if e["unit_id"] not in gone],
        "defined_terms": [i for i in b["defined_terms"] if i not in gone],
        "cross_refs": [x | {"target_unit": None} if x["target_unit"] in gone else x
                       for x in b["cross_refs"]]}})


def _plant_version_overlap(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Older versions that never ended, as if they had not been recognised as versions. Of such a
    document only the drawn cards stay, in the units and in the drawbridge tables: its other units
    would repeat the in-force texts, which is another fault."""
    pairs = _older_texts(c, rng, n)
    docs = {old.doc_id for old, _ in pairs}
    keep = {old.unit_id for old, _ in pairs}
    gone = {u.unit_id for u in c.units if u.doc_id in docs} - keep
    units = [_without(u, gone) if u.unit_id in keep else u for u in c.units
             if u.unit_id not in gone]
    envelopes = _unlinked(c.envelopes, docs, None)
    repoint(c.path, units=_relinked(units, c, envelopes), envelopes=envelopes,
            rows=_rows_without(c.path, docs))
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
    """Two texts whose validity meets: the older document, no longer marked superseded, ends on
    the audit date, on which the newer one begins."""
    pairs = _older_texts(c, rng, n)
    envelopes = _unlinked(c.envelopes, {old.doc_id for old, _ in pairs}, AS_OF)
    for d in sorted({new.doc_id for _, new in pairs}):
        envelopes[d] = _changed(envelopes[d], valid_from=AS_OF)
        if (older := envelopes[d].supersedes) is not None:
            envelopes[older] = _changed(envelopes[older], valid_to=AS_OF)
    repoint(c.path, units=_relinked(c.units, c, envelopes), envelopes=envelopes)
    return [_overlap_key(*p) for p in pairs]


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


# -- the two calls -----------------------------------------------------------------------------

_Maker = Callable[[_Copy, random.Random, int], list[dict]]
_PLANT: dict[Check, _Maker] = {
    "dead_reference": _plant_dead_reference,
    "open_ended": _plant_open_ended,
    "version_overlap": _plant_version_overlap,
    "unverified_field": _plant_unverified_field,
    "review_overdue": _plant_review_overdue,
}
_NEAR: dict[Check, _Maker] = {
    "dead_reference": _near_dead_reference,
    "open_ended": _near_open_ended,
    "version_overlap": _near_version_overlap,
    "unverified_field": _near_unverified_field,
    "review_overdue": _near_review_overdue,
}


def _make(makers: dict[Check, _Maker], kind: str, store_copy: Path, check: Check, n: int,
          seed: int) -> list[Planted]:
    c = _read(store_copy)
    if not can_hold(c.corpus, check):
        raise ValueError(f"a {c.corpus} store cannot hold {check}")
    keys = makers[check](c, random.Random(f"{seed}:{kind}:{check}"), n)
    return [Planted(check, key, kind == "near miss") for key in keys]


def plant(store_copy: Path, check: Check, n: int, seed: int) -> list[Planted]:
    """Plant `n` faults of `check` in the scratch copy (module docstring). ValueError, with
    nothing changed, when it is no scratch copy, when its corpus cannot hold the fault, and when
    it has fewer than `n` targets."""
    return _make(_PLANT, "fault", store_copy, check, n, seed)


def near_misses(store_copy: Path, check: Check, n: int, seed: int) -> list[Planted]:
    """`n` near misses of `check` in the scratch copy (module docstring); ValueError as
    `plant`."""
    return _make(_NEAR, "near miss", store_copy, check, n, seed)
