"""Planted faults and near misses of `stale_part`: stores whose parts disagree."""

from __future__ import annotations

import json
import random
import shutil
from collections.abc import Sequence
from itertools import combinations
from pathlib import Path

from adr_eval.probes.curation_faults.copies import (
    _Copy,
    _on_tables,
    _put_graph,
    _put_head,
    _put_manifest,
    _put_units,
    _scratch,
    _sha256,
)
from adr_store import applicability as ap
from adr_store.applicability import ApplicabilityOverlay
from adr_store.curation.state import serving
from adr_store.graph.overlay import load_graph_manifest
from adr_store.records import canonical_json
from adr_store.store import Store, snapshot_bytes, write_atomic
from adr_store.tables import overlay as tables_overlay
from adr_store.units import overlay as units_overlay

# "<part>-<what it is of>": the part in use is of another snapshot, or was built on other tables
# or units, than what the store has
STALE = ("tables-snapshot", "units-snapshot", "units-tables", "graph-snapshot", "graph-units",
         "graph-tables", "index-snapshot")
# What a part of another snapshot was built from is of that snapshot too, and a part cannot have
# been built on one of another snapshot: beside the first of a pair the second says nothing.
_HIDES = {("tables-snapshot", "units-tables"), ("tables-snapshot", "graph-tables"),
          ("units-snapshot", "units-tables"), ("units-snapshot", "graph-units"),
          ("graph-snapshot", "graph-units"), ("graph-snapshot", "graph-tables")}


def stale_kinds(copy: Path) -> list[str]:
    """The kinds that the copy's parts can have, one at a time."""
    return [k for k, in _stale_choices(copy, 1, together=False)]


def stale_sets(copy: Path) -> list[tuple[str, ...]]:
    """The sets of kinds that the copy's parts can have at once, each saying something."""
    return [ks for n in range(1, len(STALE) + 1) for ks in _stale_choices(copy, n, together=True)]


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
    on the others as they then are; the key of each: part, what other part it was built from, the id
    of what the store has, and the id of what the part is of. Not `use`: the builds are written and
    no HEAD names them; a key is then without what the store has."""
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
            out.append({"part": part, "of": of, "found": found} | (
                {"expected": has} if use else {}))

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
