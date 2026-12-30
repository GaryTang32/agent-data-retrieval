"""The units of the real corpora's scratch stores (`.cache/store-p2/<corpus>`): two builds give
the same units id and files, every unit carries one document and its envelope, and every stored
span re-slices (T1 for the metadata build, T3, T4). Writes unit overlays into the scratch stores
(never `.cache/store` or `.cache/index`), never moves `units/HEAD` or `tables/HEAD`; skipped
where the scratch stores are absent."""

import json
from pathlib import Path

import pytest

from adr_store import handles
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.tables.overlay import read_head
from adr_store.units.build import CORPUS_TYPES, build_units
from adr_store.units.overlay import (
    load_units,
    load_units_manifest,
    read_units_head,
    units_manifest_path,
)
from tests.store.test_units_build import check_units

SCRATCH = Path(__file__).parents[1] / ".cache" / "store-p2"

pytestmark = pytest.mark.realdata


def store_of(corpus: str) -> Store:
    path = SCRATCH / corpus
    if not (path / "HEAD").is_file():
        pytest.skip(f"no scratch store at {path}")
    return Store.open(path)


@pytest.mark.parametrize("corpus", ["gov", "research", "bench"])
def test_the_head_manifest_is_its_own_bytes_and_the_handle_is_the_logged_one(corpus):
    """Phase 6A changes no id (R1): the manifest `units/HEAD` names re-serialises to the bytes
    of its id, and `handles.current` is the handle of the last log line with the same units,
    graph and unit-index tuning. Reads only."""
    store = store_of(corpus)
    head = read_units_head(store.path)
    if head is None:
        pytest.skip(f"no units/HEAD at {store.path}")
    data = units_manifest_path(store.path, head).read_bytes()
    assert canonical_json(load_units_manifest(store.path, head)) == data
    now = handles.current(store.path, store.snapshot_id).model_dump()
    log = store.path / "log" / "retrieval.jsonl"
    if not log.is_file():
        pytest.skip(f"no log at {log}")
    logged = None
    with log.open(encoding="utf-8") as lines:
        for line in lines:
            h = json.loads(line).get("handle")
            if isinstance(h, dict) and all(h.get(k) == now[k]
                                           for k in ("units", "graph", "unit_index")):
                logged = h
    if logged is None:
        pytest.skip(f"no log line of units {head[:12]} with this graph and tuning")
    assert logged == now


@pytest.mark.parametrize("corpus", ["gov", "research", "bench"])
def test_real_units_build_twice_identical(corpus):
    store = store_of(corpus)
    tables, head = read_head(store.path), read_units_head(store.path)
    a = build_units(store.path, corpus)
    b = build_units(store.path, corpus)
    assert a.units_id == b.units_id and [f.sha256 for f in a.files] == [f.sha256 for f in b.files]
    m = load_units_manifest(store.path, a.units_id)
    assert tuple(f.type for f in m.units) == CORPUS_TYPES[corpus]
    assert m.tables_id == tables and m.passes == {}
    units = load_units(store.path, m)
    assert check_units(store, units) > len(units)
    assert all(f.rejected == 0 for f in m.units)
    assert read_head(store.path) == tables and read_units_head(store.path) == head
