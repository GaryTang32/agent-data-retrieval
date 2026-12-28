"""A curated state made by hand, for tests of what reads it (the code that makes one, `curation.
transform` and `curation.apply`, is not used): a decision set with one `set_end`, its curated
applicability overlay, and copies of the store's promoted units and graph manifests that name the
set. Unit and graph files are the base's: only the manifests, and so the ids, differ."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from adr_store import applicability as ap
from adr_store.curation import model as cm
from adr_store.curation.state import Base, Ids, curated_overlay_path, move, write_set
from adr_store.graph.overlay import _manifest_bytes, load_graph_manifest
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.units.overlay import load_units_manifest, write_units_manifest


def end_set(doc_id: str, end: str = "2026-02-01") -> cm.DecisionSet:
    return cm.DecisionSet(format_version="0.1", proposals=[cm.Proposal(
        format_version="0.1", kind="set_end", target={"doc_id": doc_id},
        change={"valid_to": end}, evidence=[], answers=None, proposer="user:ann", via="cli",
        proposed_at="2026-12-28T10:00:00Z", reason=None)])


def curate_overlay(path: Path, snapshot: str, curation: str, doc_id: str, **changes) -> str:
    """Write the curated overlay of `curation`: the derived one with `changes` to the envelope
    of `doc_id`; its id."""
    o = ap.ApplicabilityOverlay.model_validate_json(ap.overlay_path(path, snapshot).read_bytes())
    data = o.model_dump(mode="json")
    data["records"][doc_id] |= changes
    raw = canonical_json(ap.ApplicabilityOverlay.model_validate(data))
    curated_overlay_path(path, snapshot, curation).write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def curate_units(path: Path, units: str, curation: str, applicability: str | None) -> str:
    """The units build `units` again, as a build of `curation`; its id."""
    return write_units_manifest(path, load_units_manifest(path, units).model_copy(update={
        "curation": cm.CurationRef(id=curation, base=units),
        "applicability": applicability}))[0]


def curate_graph(path: Path, graph: str, units: str, curation: str | None) -> str:
    """The graph build `graph` again, on the units build `units`; its id."""
    m = load_graph_manifest(path, graph).model_copy(update={
        "units_id": units,
        "curation": None if curation is None else cm.CurationRef(id=curation, base=graph)})
    data = _manifest_bytes(m)
    graph_id = hashlib.sha256(data).hexdigest()
    builds = Path(path) / "graph" / "builds"
    shutil.copytree(builds / graph, builds / graph_id)
    (builds / graph_id / "manifest.json").write_bytes(data)
    return graph_id


def curate(store: Store, old: Ids, doc_id: str, end: str = "2026-02-01") -> Ids:
    """Write a set that ends `doc_id` on `end`, its overlay and its builds; no HEAD moves."""
    c = write_set(store.path, end_set(doc_id, end))
    overlay = curate_overlay(store.path, store.snapshot_id, c, doc_id, valid_to=end)
    units = curate_units(store.path, old.units, c, overlay)
    return Ids(c, units, None if old.graph is None else
               curate_graph(store.path, old.graph, units, c))


def apply(store: Store, old: Ids, new: Ids) -> None:
    move(store.path, new, Base(store.snapshot_id, old.units, old.graph))
