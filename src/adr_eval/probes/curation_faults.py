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

Two checks are planted otherwise. `stale_part` needs parts that disagree: one is made of another
snapshot, or as if built on other tables or units, and the rest follow it. A store has few parts,
so one copy holds four such faults at most (`make_stale`). `stale_golden` is a fault of a file
beside the store: items are made, from documents of the copy, and added to `GOLDEN` in the copy,
the file to give an audit of it.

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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import combinations, islice, zip_longest
from pathlib import Path
from typing import Any

from adr_eval.models import Answer, Checks, Evidence, GoldenItem, GoldQuery, Provenance
from adr_store import applicability as ap
from adr_store.applicability import Applicability, ApplicabilityOverlay, Envelope
from adr_store.curation.config import curation_config
from adr_store.curation.model import Check
from adr_store.curation.state import serving
from adr_store.graph.overlay import GraphManifest, _manifest_bytes, load_graph_manifest
from adr_store.records import canonical_json
from adr_store.store import Store, StoreError, snapshot_bytes, write_atomic
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.contracts import load_contracts
from adr_store.tables.overlay import TableFile
from adr_store.tables.parse import base_key
from adr_store.tables.provenance import RowRecord, sort_key
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit, _rehashed, link_versions, text_sha256, unit_id
from adr_store.units.overlay import UnitFile, UnitsManifest

AS_OF = date(2026, 12, 28)
GOLDEN = "golden-items.jsonl"       # in the root of a scratch copy: the golden items made for it
MARKER = "scratch-copy.json"        # in the root of a scratch copy: its path and its source's

_CORPORA: dict[Check, tuple[str, ...]] = {
    "dead_reference": ("gov",),
    "open_ended": ("gov",),
    "version_overlap": ("gov",),
    "unverified_field": ("gov", "bench"),
    "review_overdue": ("gov", "research", "bench"),
    "definition_conflict": ("gov",),
    "duplicate_unit": ("gov", "research", "bench"),
    "value_conflict": ("gov",),
    "stale_part": ("gov", "research", "bench"),
    "stale_golden": ("gov", "research", "bench"),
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
    - `unverified_field` on research: no model writes any field of its concepts and table records;
    - `definition_conflict` on research and bench: every scope there is one document, which gives
      one concept per term;
    - `value_conflict` on research and bench: the drawbridge tables are of gov. A gov store can
      be built without them; then there is nothing to draw.
    Every unit has a review date field, and every store has units, parts and may have golden
    items, so every corpus can hold the others."""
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


def _put_rejected(directory: Path, t: TableFile, more: list[dict]) -> TableFile:
    """Write the report of the table file `t` with `more` rejected rows, in the order of the
    build; the manifest's entry of the file."""
    if not more:
        return t
    path = (directory / t.file).with_suffix(".report.json")
    report = json.loads(path.read_bytes())
    report["rejected"] = sorted([*report["rejected"], *more], key=lambda r: (
        json.dumps(r["key"], sort_keys=True), r["doc_id"], r["problems"]))
    write_atomic(path, (json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False)
                        + "\n").encode("utf-8"))
    return t.model_copy(update={"rejected": len(report["rejected"])})


def _put_head(copy: Path, part: str, id_: str) -> None:
    write_atomic(copy / part / "HEAD", f"{id_}\n".encode())


def _put_manifest(copy: Path, part: str, name: str, old: Any, new: Any) -> str:
    """Write the tables or units manifest `new` that replaces `old`, with the files it lists when
    it is of another snapshot; its id. No HEAD moves."""
    directory = copy / part / new.snapshot
    if new.snapshot != old.snapshot:
        shutil.copytree(copy / part / old.snapshot, directory, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(f"{name}-*.json"))      # the manifests
    data = canonical_json(new)
    write_atomic(directory / f"{name}-{_sha256(data)[:16]}.json", data)
    return _sha256(data)


def _put_graph(copy: Path, old_id: str, new: GraphManifest) -> str:
    """Write the graph build `old_id` again under the manifest `new`; its id. No HEAD moves."""
    data = _manifest_bytes(new)
    id_ = _sha256(data)
    if id_ != old_id:
        builds = copy / "graph" / "builds"
        shutil.copytree(builds / old_id, builds / id_,
                        ignore=shutil.ignore_patterns("manifest.json"), dirs_exist_ok=True)
        write_atomic(builds / id_ / "manifest.json", data)
    return id_


def repoint(copy: Path, *, units: list[Unit] | None = None,
            envelopes: Mapping[str, Envelope] | None = None,
            rows: Mapping[str, list[RowRecord]] | None = None,
            rejected: Mapping[str, list[dict]] | None = None) -> None:
    """Replace the copy's units (all of them), envelopes (all) or tables' rows (of the tables
    named), add `rejected` rows to the reports of tables, and move every id that follows: the
    tables manifest names the overlay; the units manifest and the table records name the tables,
    and the manifest the overlay; the graph manifest names the units and the tables. Each HEAD then
    names its new manifest. The graph is not built again: its build directory is copied under the
    new id. A part the store does not have, or whose content stays the same, is left alone.
    Bindings are not re-pointed: no audit check reads them. ValueError for a store that `_scratch`
    refuses."""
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
        files = [_put_rejected(directory, t, (rejected or {}).get(t.table, [])) for t in files]
        new = tm.model_copy(update={
            "applicability": moved.get(tm.applicability, tm.applicability), "tables": files})
        if new != tm:
            moved[tables_id] = _put_manifest(copy, tables_overlay.TABLES_DIR, "tables", tm, new)
            _put_head(copy, tables_overlay.TABLES_DIR, moved[tables_id])

    units = units_overlay.load_units(copy, m) if units is None else units
    units = [_on_tables(u, moved[u.tables_id]) if u.tables_id in moved else u for u in units]
    new = m.model_copy(update={
        "applicability": moved.get(m.applicability, m.applicability),
        "tables_id": moved.get(m.tables_id, m.tables_id),
        "units": _put_units(copy, m, units)})
    if new != m:
        moved[ids.units] = _put_manifest(copy, units_overlay.UNITS_DIR, "units", m, new)
        _put_head(copy, units_overlay.UNITS_DIR, moved[ids.units])

    if ids.graph is None:
        return
    gm = load_graph_manifest(copy, ids.graph)
    new = gm.model_copy(update={"units_id": moved.get(gm.units_id, gm.units_id),
                                "tables_id": moved.get(gm.tables_id, gm.tables_id)})
    if new != gm:
        _put_head(copy, "graph", _put_graph(copy, ids.graph, new))


def _put_units(copy: Path, m: UnitsManifest, units: list[Unit]) -> list[UnitFile]:
    """Write the unit files of `units` in the place of those of `m`; the entries of a manifest."""
    by_type: dict[str, list[Unit]] = {f.type: [] for f in m.units}
    for u in units:
        by_type[u.type].append(u)
    directory = copy / units_overlay.UNITS_DIR / m.snapshot
    return [_put_lines(directory, f, f.type,
                       [canonical_json(u) for u in sorted(by_type[f.type],
                                                          key=lambda u: u.unit_id)],
                       "units") for f in m.units]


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


def _older_texts(c: _Copy, rng: random.Random, n: int) -> list[tuple[Unit, Unit]]:
    """`_older` cards of provisions whose text has changed. Left out: a text that an in-force card
    also has."""
    texts = {u.hashes["text"] for u in c.units
             if u.type == "rule_card" and _in_force(c, u.doc_id)}
    return _older(c, rng, n, "provisions with an older text",
                  lambda u: u.canonical_ref if u.type == "rule_card" else None,
                  lambda old, new: old.hashes["text"] not in texts)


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


# -- stale_part --------------------------------------------------------------------------------

# "<part>-<what it is of>": the part in use is of another snapshot, or was built on other tables
# or units, than what the store has
STALE = ("tables-snapshot", "units-snapshot", "units-tables", "graph-snapshot", "graph-units",
         "graph-tables", "index-snapshot")
# What a part of another snapshot was built from is of that snapshot too, and a part cannot have
# been built on one of another snapshot: beside the first of a pair the second says nothing.
_HIDES = {("tables-snapshot", "units-tables"), ("tables-snapshot", "graph-tables"),
          ("units-snapshot", "units-tables"), ("units-snapshot", "graph-units"),
          ("graph-snapshot", "graph-units"), ("graph-snapshot", "graph-tables")}


def _stale_choices(copy: Path, n: int, *, together: bool) -> list[tuple[str, ...]]:
    """The sets of `n` kinds that the copy's parts can have; with `together`, at once."""
    has = {"tables": tables_overlay.read_head(copy) is not None, "units": True,
           "graph": serving(copy).graph is not None,
           "index": (copy / "index" / "active.json").is_file()}
    kinds = [k for k in STALE if has[k.split("-")[0]]]
    return [ks for ks in combinations(kinds, n)
            if not together or not any(pair in _HIDES for pair in combinations(ks, 2))]


def _other_snapshot(copy: Path, folder: str) -> str:
    """Write a second snapshot of the store's documents, as an ingest of them as loose files in
    `folder` writes it, with its applicability overlay; its id."""
    store = Store.open(copy)
    data = snapshot_bytes(store._records, {f"{folder}/{d}": d for d in store.doc_ids()})
    id_ = _sha256(data)
    write_atomic(copy / "snapshots" / f"{id_}.json", data)
    path = ap.overlay_path(copy, store.snapshot_id)
    if path.is_file():
        overlay = ApplicabilityOverlay.model_validate_json(path.read_bytes())
        write_atomic(ap.overlay_path(copy, id_),
                     canonical_json(overlay.model_copy(update={"snapshot": id_})))
    return id_


def make_stale(store_copy: Path, kinds: Sequence[str], seed: int, *, use: bool = True
               ) -> list[dict]:
    """Make the parts of the scratch copy stale in the ways `kinds` (of `STALE`), each part built
    on the others as they then are; the key of each: part, the id of what the store has, and the
    id of what the part is of. Not `use`: the builds are written and no HEAD names them; a key is
    then the part and what it is of."""
    copy = _scratch(store_copy)
    snapshot, ids = Store.open(copy).snapshot_id, serving(copy)
    other = None
    if any(k.endswith("-snapshot") for k in kinds):
        other = _other_snapshot(copy, f"ingest-{seed}")

    def gone(kind: str) -> str:         # the id of a build that is no longer there
        return _sha256(f"{seed}:{kind}".encode())

    out = []

    def named(part: str, of: str, has: str | None) -> None:
        if f"{part}-{of}" in kinds:
            found = other if of == "snapshot" else gone(f"{part}-{of}")
            out.append({"part": part, "found": found} | ({"expected": has} if use else {}))

    tables_id = tables_overlay.read_head(copy)
    named("tables", "snapshot", snapshot)
    if "tables-snapshot" in kinds:
        tm = tables_overlay.load_manifest(copy, tables_id)
        new_id = _put_manifest(copy, tables_overlay.TABLES_DIR, "tables", tm, tm.model_copy(
            update={"snapshot": other}))
        if use:
            _put_head(copy, tables_overlay.TABLES_DIR, new_id)

    units_id = ids.units
    named("units", "snapshot", snapshot)
    named("units", "tables", tables_id)
    if {"units-snapshot", "units-tables"} & set(kinds):
        m = new = units_overlay.load_units_manifest(copy, units_id)
        if "units-snapshot" in kinds:
            path = ap.overlay_path(copy, other)
            new = new.model_copy(update={"snapshot": other, "applicability": _sha256(
                path.read_bytes()) if path.is_file() else None})
        if "units-tables" in kinds:
            x = gone("units-tables")
            new = new.model_copy(update={"tables_id": x, "units": _put_units(copy, m, [
                u if u.tables_id is None else _on_tables(u, x)
                for u in units_overlay.load_units(copy, m)])})
        new_id = _put_manifest(copy, units_overlay.UNITS_DIR, "units", m, new)
        if use:
            units_id = new_id
            _put_head(copy, units_overlay.UNITS_DIR, units_id)

    named("graph", "snapshot", snapshot)
    named("graph", "units", units_id)
    named("graph", "tables", tables_id)
    if ids.graph is not None:
        gm = load_graph_manifest(copy, ids.graph)
        new_id = _put_graph(copy, ids.graph, gm.model_copy(update={
            "snapshot": other if "graph-snapshot" in kinds else gm.snapshot,
            "units_id": gone("graph-units") if "graph-units" in kinds else units_id,
            "tables_id": gone("graph-tables") if "graph-tables" in kinds else gm.tables_id}))
        if use:
            _put_head(copy, "graph", new_id)

    named("index", "snapshot", snapshot)
    if "index-snapshot" in kinds:
        active = json.loads((copy / "index" / "active.json").read_bytes())
        root, fingerprint = copy / "index", gone("index-snapshot")
        shutil.copytree(root / active["fingerprint"], root / fingerprint)
        meta = json.loads((root / fingerprint / "meta.json").read_bytes())
        write_atomic(root / fingerprint / "meta.json",
                     json.dumps(meta | {"snapshot": other}).encode())
        if use:
            write_atomic(root / "active.json", json.dumps(active | {
                "snapshot": other, "fingerprint": fingerprint}).encode())
    return out


def _stale(c: _Copy, rng: random.Random, n: int, *, use: bool) -> list[dict]:
    choices = _stale_choices(c.path, n, together=use)
    if not choices:
        most = next(k for k in range(len(STALE), -1, -1)
                    if _stale_choices(c.path, k, together=use))
        raise ValueError(f"the copy holds {most} parts to make stale at once, not {n}")
    return make_stale(c.path, rng.choice(choices), rng.getrandbits(32), use=use)


def _plant_stale_part(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Parts in use that are of another snapshot, or were built on other tables or units."""
    return _stale(c, rng, n, use=True)


def _near_stale_part(c: _Copy, rng: random.Random, n: int) -> list[dict]:
    """Builds of another snapshot, or on other tables or units, that are not in use."""
    return _stale(c, rng, n, use=False)


# -- stale_golden ------------------------------------------------------------------------------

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


# -- the two calls -----------------------------------------------------------------------------

_Maker = Callable[[_Copy, random.Random, int], list[dict]]
_PLANT: dict[Check, _Maker] = {
    "dead_reference": _plant_dead_reference,
    "open_ended": _plant_open_ended,
    "version_overlap": _plant_version_overlap,
    "unverified_field": _plant_unverified_field,
    "review_overdue": _plant_review_overdue,
    "definition_conflict": _plant_definition_conflict,
    "duplicate_unit": _plant_duplicate_unit,
    "value_conflict": _plant_value_conflict,
    "stale_part": _plant_stale_part,
    "stale_golden": _plant_stale_golden,
}
_NEAR: dict[Check, _Maker] = {
    "dead_reference": _near_dead_reference,
    "open_ended": _near_open_ended,
    "version_overlap": _near_version_overlap,
    "unverified_field": _near_unverified_field,
    "review_overdue": _near_review_overdue,
    "definition_conflict": _near_definition_conflict,
    "duplicate_unit": _near_duplicate_unit,
    "value_conflict": _near_value_conflict,
    "stale_part": _near_stale_part,
    "stale_golden": _near_stale_golden,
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
