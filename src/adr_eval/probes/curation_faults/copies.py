"""Scratch copies of a store: made, kept consistent when a part of one is replaced, read, and
drawn from."""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from itertools import zip_longest
from pathlib import Path
from typing import Any

from adr_store import applicability as ap
from adr_store.applicability import Applicability, ApplicabilityOverlay, Envelope
from adr_store.curation.model import set_of
from adr_store.curation.state import serving
from adr_store.graph.overlay import GraphManifest, _manifest_bytes, load_graph_manifest
from adr_store.records import canonical_json
from adr_store.store import StoreError, write_atomic
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.overlay import TableFile
from adr_store.tables.provenance import RowRecord
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit, _rehashed, link_versions
from adr_store.units.overlay import UnitFile, UnitsManifest

AS_OF = date(2026, 12, 28)
GOLDEN = "golden-items.jsonl"       # in the root of a scratch copy: the golden items made for it
MARKER = "scratch-copy.json"        # in the root of a scratch copy: its path and its source's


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
    overlay = ap.load_overlay(path, m.snapshot, m.applicability, curation=set_of(m))
    if overlay is None and m.applicability is not None:
        file = ap.overlay_file(path, m.snapshot, set_of(m), m.applicability)
        raise StoreError(f"{file} is missing")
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
