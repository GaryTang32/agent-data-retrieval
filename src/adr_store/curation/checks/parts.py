"""`stale_part`: a part of the store built from another part than the store's own, or one that is
damaged (Phase 6 spec §5). The audit's context refuses some of these stores, so `stale_parts`
reads the HEADs and manifests itself and needs only the store's path; the check of `CHECKS` calls
it with the path of the context's store.

A part is judged only against parts that are sound. A part of another snapshot is reported for
that alone, since whatever else it was built from is of that snapshot too, and nothing is compared
with a damaged part or with one of another snapshot: once that one is right, the next audit says
what follows from it. A part that was never built (no HEAD) is not stale, but a part built from it
is."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from adr_store import handles
from adr_store.curation.checks.common import (
    CHECKS,
    AuditCtx,
    by_id,
    finding,
    overlay_of,
    overlay_place,
)
from adr_store.curation.model import Finding, set_of
from adr_store.curation.state import CURATION_DIR, CurationStateError, load_set, read_state
from adr_store.graph.overlay import GRAPH_DIR, load_graph_manifest
from adr_store.store import Store, StoreError
from adr_store.tables.overlay import TABLES_DIR, load_manifest
from adr_store.units.overlay import UNITS_DIR, load_units_manifest

_BUILD = {"tables": "`adr tables build`, then `adr tables gate`",
          "units": "`adr units build`, then `adr units gate`",
          "graph": "`adr graph build`, then `adr graph promote`"}
_APPLY = "`adr curate apply`"


def stale_parts(store_path: Path) -> list[Finding]:
    """One finding per part (tables, units, graph, index, curation, applicability) that was built
    from something else than what the store has, or is damaged (then nothing was expected and what
    the damaged file names is given). During a move the ids are the old ones, as for every reader.
    StoreError for a path that holds no store."""
    store_path = Path(store_path)
    snapshot = Store.open(store_path).snapshot_id
    out: list[Finding] = []

    # `of` is what the ids are of: a snapshot, the tables, units or decision set built from, the
    # overlay the units name, or the HEAD (or record) itself when it is damaged
    def stale(part: str, of: str, expected: str | None, found: str | None, why: str,
              command: str) -> None:
        out.append(finding("stale_part", {"part": part, "expected": expected, "found": found},
                           also={"of": of}, evidence=[], detail=f"{part}: {why}; run {command}",
                           repair=[]))

    def damaged(part: str, found: str | None, why: str, command: str) -> None:
        stale(part, "HEAD", None, found, f"what is in use is damaged ({why})", command)

    # -- the ids in use
    tables_id, units_id, graph_id, curation_id = (
        _head(store_path / d / "HEAD") for d in (TABLES_DIR, UNITS_DIR, GRAPH_DIR, CURATION_DIR))
    known_set, in_force = True, None        # the decision set in force for the snapshot
    try:
        ids, base = read_state(store_path)
        # it gives None for a HEAD that is absent and for one that names nothing
        units_id = ids.units or ("" if units_id == "" else None)
        graph_id = ids.graph or ("" if graph_id == "" else None)
        curation_id = ids.curation
        if curation_id is not None:
            load_set(store_path, curation_id)
            if base is None:
                raise CurationStateError("curation/base.json is missing")
            if base.snapshot == snapshot:
                in_force = curation_id
            else:
                stale("curation", "snapshot", snapshot, base.snapshot,
                      f"the decisions were applied to snapshot {_short(base.snapshot)} and are not "
                      f"in force, the store is at {_short(snapshot)}", _APPLY)
    except CurationStateError as e:
        known_set = False
        damaged("curation", (curation_id or "")[:64] or None, _reason(e, store_path), _APPLY)

    # -- the builds
    def build(part: str, id_: str | None, load: Callable[[Path, str], Any]) -> tuple[Any, bool]:
        """(The manifest of the build in use, None unless it is sound and of the store's snapshot;
        whether other parts can be compared with this one: it is sound, or absent.)"""
        if id_ is None:
            return None, True
        try:
            m = load(store_path, id_)
        except (StoreError, ValueError, OSError) as e:
            damaged(part, id_[:64] or None, _reason(e, store_path), _BUILD[part])
            return None, False
        if m.snapshot != snapshot:
            stale(part, "snapshot", snapshot, m.snapshot,
                  f"the build in use is of snapshot {_short(m.snapshot)}, the store is at "
                  f"{_short(snapshot)}", _BUILD[part])
            return None, False
        return m, True

    tables, tables_known = build("tables", tables_id, load_manifest)
    units, units_known = build("units", units_id, load_units_manifest)
    graph, _ = build("graph", graph_id, load_graph_manifest)

    def built_on(part: str, of: str, expected: str | None, found: str | None,
                 command: str) -> None:
        if expected != found:
            stale(part, of, expected, found, f"the build in use is of {of} {_short(found)}, in "
                  f"use now: {_short(expected)}", command)

    if units is not None:
        # units are built without tables when those there are describe another corpus
        if tables_known and not (units.tables_id is None and tables is not None
                                 and tables.corpus != units.corpus):
            built_on("units", "tables", tables_id, units.tables_id, _BUILD["units"])
        if known_set:
            built_on("units", "decision set", in_force, set_of(units), _APPLY)
            _overlay(store_path, units, stale)
    if graph is not None:
        if units_known:
            built_on("graph", "units", units_id, graph.units_id, _BUILD["graph"])
        if tables_known:
            built_on("graph", "tables", tables_id, graph.tables_id, _BUILD["graph"])
        if known_set:
            built_on("graph", "decision set", in_force, set_of(graph), _APPLY)
    _index(store_path, snapshot, stale, damaged)
    return by_id(out)


def _head(path: Path) -> str | None:
    """What a HEAD file names: None when there is no file, "" when it is empty or unreadable."""
    try:
        return path.read_bytes().decode("utf-8", "replace").strip()
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def _short(id_: str | None) -> str:
    return "none" if id_ is None else id_[:12]


def _reason(e: Exception, store_path: Path) -> str:
    """The message of an error, with paths as the store sees them: a report must not depend on
    how the store's path was written."""
    return str(e).replace(f"{store_path}/", "").replace(str(store_path), "the store")


def _overlay(store_path: Path, units: Any, stale: Callable[..., None]) -> None:
    """The applicability overlay, when it is not the one the units name: what the audit's context
    refuses."""
    try:
        overlay_of(store_path, units)
        return
    except StoreError:
        path, command = overlay_place(store_path, units)
    found = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    where = path.relative_to(store_path)
    stale("applicability", "overlay", units.applicability, found,
          f"the units in use were built with the applicability overlay "
          f"{_short(units.applicability)}, and {where} is "
          f"{'missing' if found is None else _short(found)}",
          f"`{command}`" if found is None else f"`{command}` after moving that file away")


def _index(store_path: Path, snapshot: str, stale: Callable[..., None],
           damaged: Callable[..., None]) -> None:
    path = store_path / "index" / "active.json"
    if not path.exists():
        return
    rec = handles.read_meta(path) or {}
    named = rec.get("fingerprint")
    system = rec.get("system")
    command = "`adr index`" if not isinstance(system, str) else f"`adr index --system {system}`"
    if not isinstance(rec.get("snapshot"), str) or handles.active_index(
            store_path, rec["snapshot"]) is None:
        damaged("index", named[:64] if isinstance(named, str) else None,
                "index/active.json is not the record of a saved index", command)
        return
    for of in (rec["snapshot"], handles.index_meta(store_path, named)["snapshot"]):
        if of != snapshot:
            stale("index", "snapshot", snapshot, of, f"the index in use is of snapshot "
                  f"{_short(of)}, the store is at {_short(snapshot)}", command)
            return


def stale_part(ctx: AuditCtx) -> list[Finding]:
    """`stale_parts` of the context's store, whatever build or documents the context reads."""
    return stale_parts(ctx.store.path)


CHECKS["stale_part"] = stale_part
