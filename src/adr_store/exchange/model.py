"""The tables of the exchange format, version 1.0 (Phase 6B spec §6.1, §6.2): their columns and
keys, who may see a row, and the id of an export.

A row is a dict with a value for every column of its table. `date` values are ISO texts, `json`
values are canonical JSON as text, `bytes` values are bytes.

**The rules** (`Table.rule`) say who sees a row of a full export, and what a view keeps: `all`;
`doc` and `docs` (every document in the columns `Table.docs` is visible); `held` (`doc`, and the
reader holds the row's `principal`: who may see a document may not see who else may); `node` (at
least one of its parts is); `edge` (all its source documents and both end nodes are); `owner` (never
in a view).

**The id of an export** (`exchange_id`) is made of one digest per row, sorted within its table, so
it does not depend on the order in which a system gives its rows back. A null column is left out of
the digest and a table without rows out of the id: a later 1.x, which may only add tables and
nullable columns, then gives an older export the same id. What the target decides, and the id
itself, are not part of it (`UNHASHED`).

**`identity.tables`** holds the number of rows and the digest of each table, from which the id is
made. It says which table is damaged; a reader works both out again and trusts neither."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Literal

from adr_store.store import StoreError

EXCHANGE_VERSION = "1.0"
SCHEMA_NAME = f"exchange-{EXCHANGE_VERSION}.schema.json"
ColumnType = Literal["text", "int", "float", "bool", "date", "json", "bytes"]
Rule = Literal["all", "doc", "docs", "held", "node", "edge", "owner"]
# for the schema, which is what a reader of an export has
RULES: dict[Rule, str] = {
    "all": "everybody", "doc": "who may see the document `doc_id`",
    "docs": "who may see both documents, `from_doc` and `to_doc`",
    "held": "who may see the document `doc_id` and holds `principal`; to others the row would tell "
            "who else may see the document",
    "node": "who sees a row of the node in node_parts",
    "edge": "who may see all documents of the edge in edge_sources and sees both of its nodes",
    "owner": "only the owner of the store"}
Row = dict[str, Any]


class ExchangeError(StoreError):
    """A store that cannot be exported, or an export that is damaged or cannot be read."""


@dataclass(frozen=True)
class Column:
    name: str
    type: ColumnType
    null: bool = False


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]
    key: tuple[str, ...]
    rule: Rule
    docs: tuple[str, ...] = ()


def _columns(text: str) -> tuple[Column, ...]:
    """Columns from `name:type` words; `?` after the type allows null."""
    out = []
    for word in text.split():
        name, _, type_ = word.partition(":")
        out.append(Column(name, type_.removesuffix("?"), type_.endswith("?")))
    return tuple(out)


def _table(name: str, key: str, rule: Rule, columns: str) -> Table:
    docs = {"doc": ("doc_id",), "held": ("doc_id",), "docs": ("from_doc", "to_doc")}.get(rule, ())
    return Table(name, _columns(columns), tuple(key.split()), rule, docs)


# The order is that in which a store is read: a build is in memory while its tables are written, and
# `identity` counts the rows of all the others.
_MAIN = (
    _table("export", "format_version", "all", """
        format_version:text scope:text corpus:text? acl_synced_at:text access_enforced:bool
        complete:bool"""),
    _table("documents", "doc_id", "doc", """
        doc_id:text uri:text format:text source_version:text license:text? text:text raw:bytes
        text_length:int byte_length:int text_sha256:text extractor:text parser:text"""),
    _table("elements", "element_id", "doc", """
        element_id:text doc_id:text parent_id:text? order:int type:text level:int? title:text?
        start:int end:int page:int? confidence:float text_sha256:text rest:json"""),
    _table("validity", "doc_id", "doc", """
        doc_id:text chain_id:text? version_label:text status:text valid_from:date? valid_to:date?
        validity_basis:text supersedes:text? superseded_by:text? jurisdiction:text? issuer:text?
        authority_tier:int? provenance:json"""),
    _table("validity_private", "doc_id", "owner", "doc_id:text curated_by:text"),
    _table("access", "doc_id principal", "held", "doc_id:text principal:text"),
    _table("members", "user principal", "owner", "user:text principal:text"),
    _table("table_rows", "table row_id", "doc", "table:text row_id:text doc_id:text data:json"),
    _table("value_sources", "table row_id column item", "doc", """
        table:text row_id:text column:text item:int doc_id:text start:int? end:int? spec_id:text
        status:text? null_reason:text? quote:text? regex_agrees:bool? checks_failed:json"""),
    _table("units", "unit_id", "doc", """
        unit_id:text type:text doc_id:text title:text canonical_ref:text text:text? status:text
        effective_from:date? effective_to:date? chain:text? jurisdiction:text? owner:text?
        verifier:text? authority_tier:int? review_due:date? last_verified_at:date? curated:bool
        version:text contract:text text_sha256:text compiler:text prompt_version:text?
        served_model:text? pointer_in_doc:bool? heading_path:json rest:json"""),
    _table("unit_sources", "unit_id item", "doc", """
        unit_id:text item:int doc_id:text start:int end:int spec_id:text"""),
    _table("unit_links", "link_id", "docs", """
        link_id:text from_unit:text from_doc:text relation:text ref:text? to_unit:text? to_doc:text
        start:int? end:int?"""),
    _table("unit_private", "unit_id", "owner", """
        unit_id:text tables_id:text? pointer_tables_id:text? meta_sha256:text
        cache_key_sha256:text? curated_by:json aids:json resolutions:json?"""),
    _table("nodes", "node_id", "node", "node_id:text kind:text"),
    _table("node_parts", "node_id doc_id", "doc", """
        node_id:text doc_id:text labels:json unit_id:text? names_doc:bool rest:json"""),
    _table("node_sources", "node_id doc_id item", "doc", """
        node_id:text doc_id:text item:int start:int end:int"""),
    _table("edges", "edge_id recorded_from", "edge", """
        edge_id:text recorded_from:int recorded_to:int? predicate:text src:text dst:text
        valid_from:date? valid_to:date? valid_reason:text"""),
    _table("edge_sources", "edge_id recorded_from item", "edge", """
        edge_id:text recorded_from:int item:int doc_id:text start:int end:int"""),
    _table("pages", "page_id item", "owner", """
        page_id:text item:int concept_id:text title:text kind:text text:text doc_id:text start:int
        end:int via:text? cite:text other:text? keys:json"""),
    _table("names", "name", "owner", "name:text node_ids:json"),
    _table("duplicates", "overlay chunk_id", "owner", """
        overlay:text chunk_id:text cluster_id:text kind:text min_jaccard:float edges:json"""),
    _table("proposals", "proposal_id", "owner", """
        proposal_id:text kind:text target:json change:json evidence:json answers:text? proposer:text
        via:text proposed_at:text reason:text? in_force:bool decision_sets:json"""),
    _table("decision_log", "line", "owner", """
        line:int proposal_id:text action:text steward:text note:text decided_at:text
        self_approved:bool"""),
    _table("gaps", "line", "owner", "line:int kind:text at:text rest:json"),
    _table("positions", "list id", "owner", "list:text id:text position:int"),
    _table("store_files", "path", "owner", "path:text bytes:bytes"),
)
BASE = "base_"
BASED = ("validity", "units", "unit_sources", "unit_links", "unit_private", "nodes", "node_parts",
         "node_sources", "edges", "edge_sources", "pages", "names", "positions")
_IDENTITY = _table("identity", "exchange_id", "owner", """
        exchange_id:text tables:json? snapshot:text? acl_snapshot:text? applicability:text?
        duplicates:json? tables_id:text? units_id:text? graph_id:text? curation:text?
        decision_sets:json? base_applicability:text? base_units_id:text? base_graph_id:text?
        search_settings:json?""")
TABLES: dict[str, Table] = {t.name: t for t in _MAIN}
TABLES |= {BASE + n: replace(TABLES[n], name=BASE + n, rule="owner", docs=()) for n in BASED}
TABLES["identity"] = _IDENTITY
UNHASHED = {"export": frozenset({"access_enforced", "complete"}),
            "identity": frozenset({"exchange_id", "tables"})}


_encode = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                           allow_nan=False).encode


def canon(value: Any) -> str:
    """Canonical JSON as text: sorted keys, no padding. ValueError for what JSON has no form of."""
    return _encode(value)


# -- one row -------------------------------------------------------------------------------------

def key_of(t: Table, row: Row) -> str:
    """The row's key for a message."""
    return ", ".join(f"{k} {str(row.get(k))[:80]!r}" for k in t.key)


def _is_canonical(v: str) -> bool:
    try:
        return canon(json.loads(v)) == v
    except (ValueError, RecursionError):
        return False


def _is_date(v: str) -> bool:
    try:
        return date.fromisoformat(v).isoformat() == v
    except ValueError:
        return False


def _problem(c: Column, v: Any) -> str | None:
    if v is None:
        return None if c.null else "is null"
    if c.type == "int":     # what the four systems hold as a number has 64 bits
        return None if type(v) is int and -2**63 <= v < 2**63 else "is no 64-bit integer"
    if c.type == "float":
        return None if type(v) is float and math.isfinite(v) else "is no finite number"
    if c.type == "bool":
        return None if type(v) is bool else "is neither true nor false"
    if c.type == "bytes":
        return None if type(v) is bytes else "is not bytes"
    if type(v) is not str:
        return "is not a text"
    if not v.isascii():
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            return "is not a text (it holds half a character)"
    if c.type == "date" and not _is_date(v):
        return "is not an ISO date"
    if c.type == "json" and not _is_canonical(v):
        return "is not canonical JSON"
    return None


def check_row(t: Table, row: Row) -> None:
    """ExchangeError, which names the table and the row, unless `row` has a value of the right type
    for each column of `t` and nothing else."""
    if row.keys() != {c.name for c in t.columns}:
        names = {c.name for c in t.columns}
        what = (f"has no column {min(names - row.keys())}" if names - row.keys() else
                f"has an unknown column {min(map(str, row.keys() - names))}")
        raise ExchangeError(f"{t.name}: the row {key_of(t, row)} {what}")
    for c in t.columns:
        if (problem := _problem(c, row[c.name])) is not None:
            raise ExchangeError(f"{t.name}: in the row {key_of(t, row)}, {c.name} {problem}")


def row_digest(t: Table, row: Row) -> bytes:
    """The SHA-256 of the row as canonical JSON, a bytes value as its own SHA-256. Null columns and
    those of `UNHASHED` are left out."""
    left_out = UNHASHED.get(t.name, ())
    return hashlib.sha256(canon({
        c.name: hashlib.sha256(v).hexdigest() if c.type == "bytes" else v
        for c in t.columns
        if (v := row[c.name]) is not None and c.name not in left_out}).encode("utf-8")).digest()


# -- all rows ------------------------------------------------------------------------------------

def table_digests(digests: Mapping[str, Iterable[bytes]]) -> dict[str, dict[str, Any]]:
    """The number of rows and the digest of each table that has rows (`identity.tables`)."""
    out = {}
    for name in sorted(digests):
        if rows := sorted(digests[name]):
            out[name] = {"rows": len(rows), "sha256": hashlib.sha256(b"".join(rows)).hexdigest()}
    return out


def exchange_id(digests: Mapping[str, Iterable[bytes]]) -> str:
    """The id of an export from the digests of its rows, by table."""
    return id_of(table_digests(digests))


def id_of(tables: dict[str, dict[str, Any]]) -> str:
    return hashlib.sha256(canon(tables).encode("utf-8")).hexdigest()


class Digests:
    """The row digests of the tables that were read to their end. The export and the import both
    read a table through `watch`, so neither lets a row through that the other refuses."""

    def __init__(self) -> None:
        self.done: dict[str, list[bytes]] = {}

    def watch(self, t: Table, rows: Iterable[Row]) -> Iterator[Row]:
        """`rows` as they are, each checked (`check_row`) and with a key of its own; their digests
        are kept once all were given."""
        found, keys = [], set()
        for row in rows:
            check_row(t, row)
            key = tuple(row[k] for k in t.key)
            if key in keys:
                raise ExchangeError(f"{t.name}: the row {key_of(t, row)} is given twice")
            keys.add(key)
            found.append(row_digest(t, row))
            yield row
        self.done[t.name] = found


# -- the schema ----------------------------------------------------------------------------------

_JSON_TYPES: dict[str, dict[str, Any]] = {
    "text": {"type": "string"},
    "int": {"type": "integer", "minimum": -2**63, "maximum": 2**63 - 1},
    "float": {"type": "number"},
    "bool": {"type": "boolean"},
    "date": {"type": "string", "format": "date"},
    "json": {"type": "string", "contentMediaType": "application/json"},
    "bytes": {"type": "string", "contentEncoding": "base64"},
}


def schema() -> dict[str, Any]:
    """The JSON Schema of the format: an object with a list of rows per table. `x-key`, `x-rule`,
    `x-docs` and `x-type` say what JSON Schema has no word for."""
    def column(c: Column) -> dict[str, Any]:
        one = _JSON_TYPES[c.type]
        return {**one, "type": [one["type"], "null"] if c.null else one["type"], "x-type": c.type}

    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": f"Exchange format {EXCHANGE_VERSION}", "x-version": EXCHANGE_VERSION,
        "type": "object", "additionalProperties": False,
        "properties": {t.name: {
            "type": "array", "description": f"Who sees a row: {RULES[t.rule]}.",
            "x-key": list(t.key), "x-rule": t.rule, "x-docs": list(t.docs),
            "x-unhashed": sorted(UNHASHED.get(t.name, ())),
            "items": {"type": "object", "additionalProperties": False,
                      "required": [c.name for c in t.columns],
                      "properties": {c.name: column(c) for c in t.columns}}}
            for t in TABLES.values()}}
