"""A second, independent filter for criterion A1 (Phase 6B spec §7, §9).

It reads the store's raw files with `json` and `hashlib` only and imports nothing from `adr_store`,
so that a mistake in the exporter cannot hide in the measurement. Given the full rows of an export
and a user, it says which of them that user may see, and builds the one `identity` row of the view
with its `exchange_id` worked out from scratch. The probe then compares this, row for row, with the
view that the exporter made.

**Visibility** comes from the access snapshot that the store keeps (`acl/HEAD` names the file under
`acl/snapshots/`). `directory` maps a user to the principals it holds; `docs` maps a document to the
principals that may read it. A document that no rule names is read by nobody. The table rules are
restated here as plain data (`_RULE`), not imported."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Who may see a row, per table. `doc`: its document is visible. `held`: its document is visible and
# the reader holds its principal. `docs`: both named documents are visible. `node`/`edge`: the row
# was picked by the graph rules below. `all`: everybody. Tables the owner alone reads are left out.
_RULE = {
    "export": "all", "documents": "doc", "elements": "doc", "validity": "doc", "access": "held",
    "table_rows": "doc", "value_sources": "doc", "units": "doc", "unit_sources": "doc",
    "unit_links": "docs", "nodes": "node", "node_parts": "doc", "node_sources": "doc",
    "edges": "edge", "edge_sources": "edge"}
VIEW = {*_RULE, "identity"}
# the columns that a view holds as raw bytes, hashed on their own in a digest
_BYTES = {("documents", "raw")}
# left out of a row's digest; a view's `identity` has neither `tables` nor the other whole-store ids
_UNHASHED = {"export": {"access_enforced", "complete"}, "identity": {"exchange_id", "tables"}}
_IDENTITY_COLUMNS = (
    "exchange_id", "tables", "snapshot", "acl_snapshot", "applicability", "duplicates",
    "tables_id", "units_id", "graph_id", "curation", "decision_sets", "base_applicability",
    "base_units_id", "base_graph_id", "search_settings")


def _snapshot(store_path: Path) -> dict[str, Any]:
    head = (Path(store_path) / "acl" / "HEAD").read_text(encoding="utf-8").strip()
    return json.loads((Path(store_path) / "acl" / "snapshots" / f"{head}.json").read_bytes())


def visibility(store_path: Path) -> dict[str, Any]:
    """Per user, the documents it may see and the principals it holds, read from the store's access
    snapshot alone; and `synced_at`, since the real lists are stale."""
    snap = _snapshot(store_path)
    directory, docs = snap["directory"], snap["docs"]
    out = {}
    for user, held in directory.items():
        mine = frozenset(held)
        visible = frozenset(d for d, readers in docs.items() if mine.intersection(readers))
        out[user] = {"docs": visible, "principals": mine}
    return {"users": out, "synced_at": snap["synced_at"], "docs": docs}


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


def _row_digest(table: str, row: dict) -> bytes:
    left = _UNHASHED.get(table, ())
    kept = {}
    for col, v in row.items():
        if v is None or col in left:
            continue
        kept[col] = hashlib.sha256(v).hexdigest() if (table, col) in _BYTES else v
    return hashlib.sha256(_canon(kept).encode("utf-8")).digest()


def _table_digests(by_table: dict[str, list[dict]]) -> dict[str, dict]:
    out = {}
    for name in sorted(by_table):
        digs = sorted(_row_digest(name, r) for r in by_table[name])
        if digs:
            out[name] = {"rows": len(digs),
                         "sha256": hashlib.sha256(b"".join(digs)).hexdigest()}
    return out


def _exchange_id(by_table: dict[str, list[dict]]) -> str:
    return hashlib.sha256(_canon(_table_digests(by_table)).encode("utf-8")).hexdigest()


def expected_view(full: dict[str, list[dict]], docs: frozenset[str],
                  principals: frozenset[str]) -> dict[str, list[dict]]:
    """The rows of `full` that a user with these documents and principals may see, in their order,
    with the view's own `export.scope` and `identity`. Nothing of the exporter is used."""
    nodes = {r["node_id"] for r in full["node_parts"] if r["doc_id"] in docs}
    of_edge: dict[tuple, set] = {}
    for r in full["edge_sources"]:
        of_edge.setdefault((r["edge_id"], r["recorded_from"]), set()).add(r["doc_id"])
    edges = {(r["edge_id"], r["recorded_from"]) for r in full["edges"]
             if of_edge.get((r["edge_id"], r["recorded_from"]), set()) <= docs
             and {r["src"], r["dst"]} <= nodes}
    keep: dict[str, Callable[[dict], bool]] = {
        "all": lambda r: True,
        "doc": lambda r: r["doc_id"] in docs,
        "docs": lambda r: {r["from_doc"], r["to_doc"]} <= docs,
        "held": lambda r: r["doc_id"] in docs and r["principal"] in principals,
        "node": lambda r: r["node_id"] in nodes,
        "edge": lambda r: (r["edge_id"], r["recorded_from"]) in edges}
    out = {t: [r for r in full[t] if keep[rule](r)] for t, rule in _RULE.items()}
    out["export"] = [r | {"scope": "view"} for r in out["export"]]
    one = dict.fromkeys(_IDENTITY_COLUMNS)
    one["exchange_id"] = _exchange_id(out | {"identity": [one]})
    return out | {"identity": [one]}
