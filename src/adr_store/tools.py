r"""The retrieval tools over one store (spec §9): `index`, `search`, `read`, `grep`, and the
retrieval log. A plain Python API (`Tools`) returning dataclasses, so the command line
(`adr_store.cli`) and a later MCP wrapper call the same code.

    <store>/index/<fingerprint>/      a saved `StoreIndex` (chunks, vectors, meta), never rewritten
    <store>/index/active.json         the index `search` uses: system, settings, weight, snapshot
    <store>/log/retrieval.jsonl       one JSON line per tool call

Index. `Tools.index(system)` builds the `StoreIndex` of a Phase 1 system for the store's HEAD
snapshot (or loads it when an index with the same fingerprint is saved) and makes it the
active index. The systems' settings are those of the harness registry (`adr_eval.systems`;
a test keeps the two tables equal). Tuned values are not tuned here: `w_bc` and the fusion
weight come from the harness run that tuned them (`tuning`: an `adr-eval retrieval` run
directory or its `retrieval.json`, which must be for the same system and the same store
snapshot) or are given (`w_bc`, `weight`), which take precedence. `p1-struct` has `w_bc` 0.
A lexical-only index has the BM25 channel only (no embedding, no fusion, no reranker), as the
harness's `--lexical-only`; with the same snapshot and values its fingerprint is the harness
run's.

Search returns the active index's ranking exactly (`StoreIndex.retrieve`: best score first,
ties by chunk id); a reranked index scores its top `RERANK_TOP` (50) fused chunks only, so it
refuses a larger `top`. `search` and `read --chunk` load the active index the same way and
refuse a missing or damaged one (its directory, `active.json` or a field of it of the wrong
type, `chunks.jsonl`, or a fingerprint that does not recompute) with "run `adr index`".
Read returns `store.text(doc_id)[start:end]` (the store checks the text's hash; an element's
or chunk's range is checked against its own hash or text).

Grep runs a Python regular expression over every document of the snapshot in doc-id order,
matches in offset order, at most `max`. A pattern that is empty, or whose shortest match is
empty (`a*`, `^`, `\b`, `x|(?=y)`: the parser's minimum width is 0), is refused before
anything is scanned. Multi-line mode is Python's: `^` matches at the start of the text and
after each `\n`, `$` at the end and before each `\n`, and nothing else is a line break. On a
`\r\n` line, `$` is between the `\r` and the `\n` (`abc$` does not match "abc\r\n", `abc\r$`
does); a `\r` alone, a form feed `\f` (PDF page breaks) and the Unicode line separators are
not line breaks. `line` is 1 plus the number of `\n` before the match. `context` is the
match's `\n`-delimited line, clipped to `CONTEXT_CHARS` on each side, with `\r`, `\f`, tabs and
every other control character (and U+2028, U+2029) shown as a space. The scan runs in a
worker process (`adr_store.grep_worker`) with a deadline (`timeout`, default 10 s, at most
60 s) on the time spent matching; a pattern that runs longer (catastrophic backtracking, as
`(\w+\s?)+X`) is stopped and refused. Results are those of the same scan in process. The
worker limits its own CPU time and dies with its parent (see `adr_store.grep_worker`).
Limits: the pattern is compiled in this process, outside the deadline; the worker is
POSIX-only (it is handed its pipes as file descriptors).

Document, element and chunk ids may be given as a unique prefix of at least 8 characters;
results always carry full ids.

Applicability filters (Phase 2 spec §4.4, §6.1). `search`, `grep` and `read` take the same
`filters` (`applicability.Filters`, or a dict as `Filters.parse` takes it; None is the
default). The applicability overlay of the store's HEAD snapshot is loaded when present (a
damaged one is refused). The default excludes superseded documents, `include_superseded`
drops that, `as_of`, `status`, `jurisdiction` and `max_tier` as §4.4. Search masks the
excluded documents inside the index before each channel's top-k cut (a filter never starves
the result); when the filters exclude nothing it is the Phase 1 call itself. Grep scans only
the admitted documents. A read, or a doc-scoped grep, of a document the filters exclude is
refused with the reason ("document <id> is excluded by the filters (<reason>); pass
include_superseded or another as_of"): filters are not secret. Without an overlay, filters
that read envelope fields (`Filters.needs_overlay`) are refused ("no applicability overlay;
run `adr applicability derive`") and the default and `include_superseded` exclude nothing
(the Phase 1 behaviour). Results carry `applicability` (the overlay id, or None), `filters`
(the filters applied, as `Filters.to_dict`) and, for search and grep, `excluded_by_filter`
(how many documents of the caller's view the filters excluded; for a doc-scoped grep, of
that one document). Log lines of these tools carry the
caller's `filters` in `args`, and `filters` and `applicability` beside them (null when the call
failed before they were known).

Dedup (Phase 2 spec §4.5). `search(..., dedup=None)` collapses copies when a dedup overlay
exists for the active index's chunks (`adr dedup build`; `dedup.load_overlay`, a damaged one
is refused; an overlay of other chunks, e.g. before a rechunk, is not theirs), `dedup=True`
requires one (refused with `dedup.missing`'s reason, which ends "run `adr dedup build`"), and
`dedup=False` is the uncollapsed ranking (the overlay is not read). Collapse walks the index's
full ranking (`StoreIndex.ranking`: the top 200 fused candidates, then every other candidate,
ranked only if the 200 run out), masked by the filters as above, and gives one hit per
connected component of a cluster's edges among the chunks the filters admit: the component's
canonical chunk with the best-ranked member's score (`scored_by`) and the other admitted
members as `alternates`. So a collapsed result has `top` hits unless fewer components match.
A reranked index collapses its reranked top 50 only; when that gives fewer than `top` hits
while the full ranking has more components, `short_by` says how many (0 otherwise, and
always 0 without a reranker or without collapse). Without collapse `scored_by` is the hit
itself and `alternates` is empty. The result carries `dedup` (the overlay id, or None) and
`dedup_note` (None when collapsed, else why not: `dedup.OFF`, or `dedup.missing`'s reason);
log lines of `search` carry `dedup`.

Per call (Phase 2 spec §5.5, planner's call 12). Every call re-reads HEAD (a new content
snapshot is used from the next call on), `index/active.json` (a new active index is loaded),
and stats the applicability and dedup overlays, reusing a parse while the file is unchanged;
nothing is cached as "absent". So a long-running process sees every change on its next call.

Permissions (Phase 2 spec §5.3–§5.6, §6.2). `Tools(..., acl=True, caller=USER)` resolves the
caller's access on entry to every call (`acl.resolve`: F1–F5, one ACL snapshot for the whole
call, `clock` for F3); a denial is an `AccessDenied` ("access denied (F<n>): <reason>") and
the call returns nothing. An allowed call sees only the caller's view (the documents whose
access list meets the caller's principals; no entry or an empty list: no one):
- search: `StoreIndex.retrieve(..., allowed_docs = view ∩ admitted, lexical = the view's
  BM25)`; the dense channel masks the shared vectors to the same set. The view's BM25 has
  statistics over the view's chunks only (no IDF side channel), from an LRU of `VIEW_CACHE`
  (32) by (index fingerprint, view id); a view of every chunk uses the index's own BM25, so
  a caller who sees everything gets the results of `acl=False`. Dedup components are
  restricted to visible, admitted members: a member outside the view is never shown, listed
  or counted, and never joins two visible ones.
- grep scans the visible, admitted documents only; read and a doc-scoped grep resolve ids
  (and prefixes) among visible ids only, so an invisible document, element or chunk gets
  byte for byte the message of a nonexistent one (an invisible document that the filters
  would exclude is "not found" too: the filter message is for visible documents).
- every count (`excluded_by_filter`, `truncated`, matches, `short_by`) covers the view.
- the dense channel scores each row by `dense.row_scores` (a function of row and query
  alone), a full view included, so scores equal a view-only store's bit for bit; acl=False
  keeps the Phase 1 matrix product (the two may differ in the last float32 bits).
- a view that holds some but not all versions of a chain is denied F1 (all versions of a
  source share access; `adr acl sync` refuses a policy that splits one).
`index`, `active_index` and `active_system` are operator calls, refused with the ACL layer
(`index` after access is resolved: logged `allowed` with the refusal as its error, or
`denied:F<n>`). `acl=False` is the tools without an ACL layer, as in Phase 1.

Every call, including a refused or failed one, appends one JSON line to the log (UTC time,
tool, arguments, snapshot id, result ids, and the error for a refused or failed call) with a
single `O_APPEND` write, after the result is computed; the log is never read, so it cannot
change a result. Every line carries `caller` (as given), `principals`, `acl_snapshot`,
`acl_decision` (`allowed`, `denied:F1`…`denied:F5`, or `off` without the ACL layer), `view`
and `not_visible` (the invisible ids a read or doc-scoped grep named, for audit only; [] when
none), null when not resolved. Every result names the snapshot it came from.

Tools as data (Phase 2 spec §8.2, §5.4). `search_tools(query, top, filters)` ranks the tools of
the store's tool catalog (`<store>/tools`, `adr_store.tool_catalog`) with the active tool index
(`tools_index(w_name, weight=, lexical_only=)` builds or loads a `ToolIndex` for `tools/HEAD`
under `<store>/tools/index/<fingerprint>/` and writes `<store>/tools/index/active.json`; an
operator call, refused with the ACL layer); a hit carries `rank`, `tool_id`, `name`, `summary`
(the first sentence of the description, at most 200 characters), `source_kind`, `source_uri`,
`score` and `tools_snapshot`, never the schema. `filters` is `{"source_kind": [...]}` (mcp,
openapi, toolret): a mask within the caller's tool view, like the applicability filters (it
changes no statistic; `excluded_by_filter` counts the view's tools it excluded).
`load_tool(tool_id)` returns the MCP Tool definition (`tool_records.definition`), the source
fields and `tools_snapshot`; a unique prefix of at least 8 characters resolves among the
caller's visible tools only. With the ACL layer:
- both see only the tools whose access list meets the caller's principals; an invisible tool
  does not exist (byte for byte the message of a nonexistent id; the invisible ids named are
  logged in `not_visible`);
- search scores with BM25 statistics over the caller's tool view (an LRU of `VIEW_CACHE` by
  (tool index fingerprint, tool view id), the tool view id being the SHA-256 of the sorted
  visible tool ids: `Access.view` hashes documents only, so two callers with one document view
  and different tool views never share statistics; a view of every indexed tool uses the
  index's own BM25) and the row-exact dense kernel, so results equal those of a catalog of the
  view's tools only;
- fail closed on the catalog (planner's call: code F2, the rule for content snapshots): the
  ACL snapshot's `tool_snapshot` must be `tools/HEAD` (a catalog changed since the last sync,
  a missing, unreadable or malformed `tools/HEAD` while the ACL names a tool snapshot, or an
  ACL snapshot without a tool snapshot while a catalog exists, all deny), and the tool
  snapshot file must read and hash to its id. With neither a catalog nor a tool snapshot the
  call is refused ("no tool catalog"); nothing is hidden there.
- a tool the ACL lists but the catalog lacks, or whose record does not match its snapshot
  hash, is "not found" with exactly the message of a nonexistent id (the reason is logged in
  `tool_error`, never returned).
Log lines of the tool tools carry `tools_snapshot`, `tool_index`, `tool_view`, `filters` and
`tool_error` beside the fields above.

Snapshot handles and cursors (Phase 2 spec §9.2, §9.3; Task 12). Every result of the tool calls
carries `handle` (`adr_store.handles`: the content snapshot, the active index with its system
and weight, the applicability and dedup overlays, the tool snapshot, the active tool index, the
tables (Phase 3) and the units (Phase 4) the call ran on; a part the store lacks is null), and
each of them takes `handle=`: the call then runs on exactly those parts (`handles.resolve`: a
part that is gone is "handle no longer available: <part>", parts that do not belong together a
"bad handle"; never a fallback to HEAD), so a replay with a result's handle gives that result
again. A handle is resolved after the caller's access (the ACL first: a caller without access
learns nothing about a handle) and never stands in for it (ruling R15): F1–F5 are decided
against HEAD and the current ACL snapshot whatever the handle names, an older content
snapshot's documents are visible only as the current ACL lists them (a document it holds that
the ACL no longer lists is "not found", byte for byte as one that never existed; a chain the
current ACL thereby splits is F1, whose message says to use a current handle and names
snapshots only), and an older tool snapshot's tools likewise; the `view` logged is that of the
snapshot read. A replay gives the result again, the dedup note of a handle without a dedup
overlay included (an overlay built since is not used, and the note is `dedup.missing`'s, as
before). Without a handle, a result's handle is the store as the call found it: what the call
used, and the rest as it is now (`handles.current`: a damaged record is a null part, so such a
call behaves as before handles existed). The units, the graph, the decision set in force and
with it the applicability overlay come from one reading per call (`Tools._served`), so a move
of them (`curation.state.move`) during the call does not mix two states; a damaged curation
state refuses the call, whatever the tool (Phase 6 spec §8). A handle given is logged in
`args` (as a dict); every line carries `handle` (the result's, or the one given when the call
failed). `search` and `grep` page with `cursor`, the previous result's `next_cursor`: for
`search` a rank offset (ranks offset+1 to offset+top of the same ranking, at most `CHANNEL_K`
deep, `RERANK_TOP` for a reranked index; `next_cursor` is set when the page is full and that
depth is not reached), for `grep` "<doc_id>:<offset>" after the last match (the continuation of
the same scan: the documents after that id, and that document from that offset when the caller
sees it; a cursor naming a document the caller cannot see behaves as one naming none;
`next_cursor` is set when the page was cut). An id, query, pattern or cursor that is not a
string is refused ("<argument> must be a string, got <type>"), the same message whatever the
store holds.

Typed tables (Phase 3 spec §8, §9; Task 6). `describe_tables(table=None)` returns the semantic
layer of the tables (`tables.semantic`: the index, or one table's detail), `query_table(table,
filters, op, fields=, order=, limit=)` one parameterised query (`tables.engine`: `count`,
`list`, `lookup`, `count_by`) and `sql(statement)` one guarded read-only SELECT
(`tables.sqlguard.run_sql`, the only way any tool reaches a database's connection). Each runs
through `_call` like the tools above (the ACL resolved on entry, then the handle pinned) and
reads the build that `tables/HEAD` names (moved only by the merge gate, `tables.gate`) when its
manifest is of the call's content snapshot, or the build its handle names (`handles.Handle.
tables`; a handle without one is refused with `NO_HANDLE_TABLES`); otherwise `NO_TABLES`.
`query_table` and `sql` take `applicability` (the `filters` of `search`: `Filters` or its
dict) and run on a database of the rows of the documents of the caller's view that the filters
admit, so counts, aggregates, groups and errors cover the view only: a table with no visible
rows exists and is empty, and a hidden row is a row that does not exist. The databases are
cached per instance, an LRU of `TABLE_DB_CACHE` by (tables id, the caller's view id, the
filters, the admitted documents), never shared across views or filters. `list` ids and
`count_by` groups are capped at `QUERY_ROW_CAP` (`truncated` beyond), `lookup` rows at
`limit`, `sql` rows at `sqlguard.SQL_ROW_CAP`. `QueryError`, `SqlRefused` and `UnknownTable` are
`ToolError`s with the same fixed text. Results carry the tables id, the applicability overlay
id, the filters applied (`applicability_filters`), `excluded_by_filter` (documents of the view)
and the handle. Log lines of the three carry `tables`; `query_table` and `sql` also
`applicability` and `applicability_filters`; `sql` logs `args` = {`statement_sha256`,
`applicability`}, `sql_sha256` and `sql_rows` (the row count), never the statement's text or a
row. The tables' `.report.json` files are operator reports and are never read here.

Knowledge units (Phase 4 spec §7, §8.3, §9.2, §11; Task 8). `define(term, context, as_of=,
include_superseded=)`, `rule_lookup(query | rule_id=, part=, as_of=, include_superseded=,
closure=, limit=)`, `procedure_lookup(task | id=, view=, as_of=, limit=)` and
`unit_search(query, types, as_of=, limit=)` run through `_call` like the tools above (the ACL
resolved on entry, then the handle pinned) and read the build that `units/HEAD` names (moved
only by the units merge gate, `units.gate`) when its manifest is of the call's content
snapshot, or the build the handle names (`handles.Handle.units`; a handle without one, such as
one saved before Phase 4, is refused with `NO_HANDLE_UNITS`); otherwise `NO_UNITS`. Never a
fallback to HEAD. Each unit belongs to one document and inherits its access and Phase 2
envelope (P5, P31): a call considers only the units of the documents of the caller's view that
the filters admit (the default drops superseded documents; `as_of` and `include_superseded` as
for `search`), and it does so before any ranking. The unit index (`units.index`, lexical-only
under preflight ruling C8, so no call loads an embedding model; built in memory, so no call
writes into the store; one per build, kept in the process LRU of `units.tools_units`) takes the
caller's view as `view`, which sets its BM25 statistics and concept expansion, and the admitted
documents as `admitted`, a mask only (P41), so a caller's results equal a store of the caller's
documents alone (criterion S1). A hidden unit, sense, label or closure entry does not exist: an
unknown, malformed, hidden or filtered rule id is `UNKNOWN_RULE`, a procedure id
`UNKNOWN_PROCEDURE`, both byte for byte; the hidden ids a request named are logged in
`not_visible`, never returned. `rule_lookup(rule_id=…)` normalises with
`units.ecfr.normalise_rule_id` ("§117.1081(a)(2)", "33 CFR 117.1081 (a)(2)", "117.1081(a)(2)")
and returns the cards whose provision id is it or lies under it (a section id gives every card
of the section), newest version first, then in document order; at most `limit`
(`UNIT_LIMIT_MAX` at most), with `truncated` when more matched. A query ranks cards; `part`
masks to one CFR part. Each card carries its closure (one level, in `RELATIONS` order, each
entry's text re-sliced from the document; an entry whose target the caller cannot see is
dropped; an entry already shown under an earlier card of the result is not repeated). `define`
matches the term's base key against preferred and alternate labels, then hidden labels, and
ranks senses by whether the scope holds `context` (a canonical ref or unit id; the subpart of a
bare ref comes from the visible card of its section in force), then narrowest scope, then unit
id; an unknown term gives no sense and at most `NEAREST` visible labels by edit distance (ties
by label), which clients show as `NO_DEFINITION`. `procedure_lookup` gives catalog entries
(canonical ref, title, `when_to_use`) ranked for a task, or one procedure as its catalog entry,
SKILL.md, Mermaid or IR (`units.render`; SKILL.md keeps the spec's own limits, and the IR is
the whole body however large). `unit_search` ranks units of any type; a hit carries the
envelope, the first span, a reader text (never aids) of at most `HIT_TEXT_MAX` characters with
`truncated` beyond, and a table record's pointer. Results carry the units id, the filters
applied (`applicability_filters`) and the handle; log lines carry `units`, `filters` and
`applicability` beside the Phase 2 fields.

`check_rules(intent, facts, as_of=)` (Phase 4 spec §12.7, Task 18) runs the gate's own decision
(`bindings.decide.judge`) in the store process on an intended call `{tool, args}` and the
caller's facts (`{name: {value, source}}` or bare values, N12) against `bindings/HEAD`
(`NO_BINDINGS` without), under the 33 CFR 117 version in force on `as_of`. It executes nothing
and issues no token; the rule ids are given whatever the caller may read, a rule's text only
when its source is visible (P5); its log line carries `bindings`, the decision and the SHA-256
of the facts, never the facts.

The graph tools (Phase 5 spec §6, §10; Task 4) `graph_find(text, kinds, limit=)`,
`graph_neighbors(node, predicates, direction=, history=, cursor=, limit=)`, `graph_paths(start,
predicates, end=, max_hops=, cursor=, limit=)` and `related(node | text=, k=)` (`limit`: the
page size, or graph_find's most nodes, up to the tool's bound), each with `as_of`,
`include_superseded`, `known_at` and `handle`, read the graph of `graph/HEAD` when its
manifest is of the call's content snapshot and of the store's units (`handles.graph_head`;
`tools_graph.NO_GRAPH` otherwise), or the handle's graph (`tools_graph.NO_HANDLE_GRAPH` for a
handle without one). The filters are applied first and the caller's view next (`_graph_scope`):
the tools see only the visible subgraph (`graph.view.visible`, P8), where a hidden node does not
exist. What they compute is in `adr_store.tools_graph`. Log lines carry `graph`, `filters` and
`applicability` beside the Phase 2 fields; node ids a request named that the caller cannot see
go to `not_visible`. The graph is resolved before any argument is checked, so `graph` is null
only on a refusal before it resolves (an ACL denial, no graph, a handle without one or a refused
handle).

`browse(path, page=)` (Phase 5 spec §9.1; Task 7), with `as_of`, `include_superseded` and
`handle`, reads the same graph the same way at its current build and shows one page of the
caller's navigation tree (`graph.tree`, built from the visible subgraph and the caller's facet
checks, `graph.facets.view_facets`): a directory's index page, a leaf's `read` handle, or the
place of a document or section node id (a hidden or absent one is `tools_graph.UNKNOWN_NODE`,
logged in `not_visible`; a path the caller's tree lacks is `tree.UNKNOWN_PATH`). The tree is
given the store, so a path under `/communities/` computes the caller's communities the first
time (`graph.communities`, cached write-once in the store, Task 9). `tree_view` is an
operator call, not served over MCP, that gives the same tree (view, facet checks, hidden titles,
store) to `adr graph export-tree | lint | facets`; it is logged as `tree_view`.

`report_gap(question, tried)` and `kb_propose(kind, target, change, evidence, reason)` (Phase 6 spec
§6.2, §7, §9) are the only tool calls that write more than the log: a line of `curation/gaps.jsonl`,
or a proposal, in the caller's name, for a steward to decide on. No build, HEAD or result changes.
They need the ACL layer and units in use, and take no handle. Their log lines carry `units`, the
number of characters of the text given (`args`) and the id of the proposal, never the text; a
refusal that can quote the text is logged without it (`Unquoted`). What they check is in
`adr_store.curation.agent`.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from itertools import chain
from multiprocessing.connection import Connection
from pathlib import Path
from re import _parser as re_parser
from typing import Any, Literal

import numpy as np

from adr_store import acl as acl_mod
from adr_store import dedup as dedup_mod
from adr_store import grep_worker
from adr_store import handles as handles_mod
from adr_store import tools_graph as tg
from adr_store.acl import Access, AclDenied
from adr_store.applicability import (
    Applicability,
    Filters,
    exclusion_reason,
    load_overlay,
    overlay_file,
)
from adr_store.curation.state import Ids
from adr_store.embedding import EmbeddingCache
from adr_store.graph import facets as facets_mod
from adr_store.graph import tree as tree_mod
from adr_store.graph import view as graph_view
from adr_store.graph.model import GraphError
from adr_store.graph.ppr import load_ppr_config, ppr
from adr_store.records import sha256_text
from adr_store.retrieval import Settings, StoreIndex
from adr_store.retrieval.index import CHANNEL_K, chunk_content_sha256
from adr_store.retrieval.lexical import FieldBM25, check_w_bc, doc_mask
from adr_store.retrieval.rerank import RERANK_TOP, CrossEncoderReranker
from adr_store.retrieval.tool_index import ToolIndex, tool_view_id
from adr_store.store import Store, StoreError, write_atomic
from adr_store.tables.engine import QUERY_LIMIT, QueryError, ViewDB, contracts_of, run_query
from adr_store.tables.overlay import Manifest
from adr_store.tables.parse import base_key
from adr_store.tables.semantic import UnknownTable, describe
from adr_store.tables.sqlguard import SQL_ROW_CAP, SqlRefused, run_sql
from adr_store.tool_catalog import ToolCatalog
from adr_store.tool_records import definition as tool_definition
from adr_store.tools_graph import (  # noqa: F401 - the graph tools' results, re-exported
    BrowseResult,
    EdgeOut,
    GraphFindResult,
    NeighborsResult,
    NodeOut,
    PathsResult,
    RelatedResult,
)
from adr_store.units import index as units_index
from adr_store.units import tools_units as tu
from adr_store.units.concepts import _KIND_RANK, _UNIT_ID, scope_contains
from adr_store.units.contracts import UNIT_TYPES
from adr_store.units.ecfr import normalise_rule_id
from adr_store.units.envelope import RETIRED, Unit, is_retired
from adr_store.units.overlay import load_units_manifest
from adr_store.units.procedures import ProcedureBody
from adr_store.units.render import render_mermaid, render_skill

GREP_MAX = 100
GREP_TIMEOUT, GREP_TIMEOUT_MAX = 10.0, 60.0  # seconds a grep pattern may spend matching
GREP_BATCH_CHARS = 4_000_000  # text sent to the grep worker per request
GREP_WORKER = grep_worker.__file__  # the worker's script
WORKER_START = 60.0  # seconds the grep worker may take to start
SEARCH_TOP = 10
CONTEXT_CHARS = 80  # characters of context on each side of a grep match
MIN_PREFIX = 8
DEFAULT_EMB_CACHE = Path(".cache/emb")
NO_OVERLAY = "no applicability overlay; run `adr applicability derive`"
VIEW_CACHE = 32  # per-view BM25 indexes kept in memory (LRU by index fingerprint and view)
_VIEW_LEXICAL: OrderedDict[tuple[str, str], FieldBM25] = OrderedDict()
_VIEW_LOCK = threading.Lock()
_TOOL_VIEW_LEXICAL: OrderedDict[tuple[str, str], FieldBM25] = OrderedDict()
SOURCE_KINDS = ("mcp", "openapi", "toolret")
CHAIN_CACHE = 8  # chain maps kept in memory, by content snapshot id
_CHAINS: OrderedDict[str, dict[str, tuple[str, ...]]] = OrderedDict()
OPERATOR_UNDER_ACL = ("{} is an operator call (the whole index, unfiltered) and does not run "
                      "with the ACL layer; use Tools(acl=False)")
INDEX_UNDER_ACL = ("index is an operator call and does not run with the ACL layer; use "
                   "Tools(acl=False) (`adr index`)")
NO_TABLES = "no tables for snapshot {}…; run `adr tables build` and `adr tables gate`"
NO_HANDLE_TABLES = "the handle names no tables; call without a handle or with a current one"
TABLE_DB_CACHE = 8  # per-view table databases per Tools instance (LRU, see `_view_db`)
QUERY_ROW_CAP = SQL_ROW_CAP  # ids of a `list`, groups of a `count_by` (one more: truncated)
NO_UNITS = "no units for snapshot {}…; run `adr units build` and `adr units gate`"
NO_HANDLE_UNITS = "the handle names no units; call without a handle or with a current one"
NO_UNIT_TUNING = "the unit index tuning cannot be read"
NOT_PINNED = ("the unit-index tuning in force is not pinned for units {}; run `adr units pin "
              "--store {}` (or `adr-eval p4-tune`)")
NO_BINDINGS = ("no bindings for snapshot {}…; run `adr units review` and `adr bindings "
               "promote`")
BINDINGS_UNITS = ("the current bindings {} were built against units {}, not the units {} this "
                  "call reads; promote bindings built against them")
BINDINGS_RETIRED = ("the current bindings {} hold a rule of a rule card that a decision retired; a "
                    "person must either remove the rule from the rulebook or withdraw the "
                    "retirement")
ENFORCEMENT_CACHE = 4  # loaded bindings contexts kept in memory (by store, bindings, units)
UNKNOWN_RULE = "no rule card with that rule_id is in force for this caller"
UNKNOWN_PROCEDURE = "no procedure with that id"
NO_DEFINITION = "no definition"
UNIT_LIMIT_MAX = 100  # most hits, cards or catalog entries one unit call returns
NEAREST = 5  # labels `define` suggests for an unknown term
HIT_TEXT_MAX = 1_000  # characters of reader text in a `unit_search` hit (`truncated` beyond)
PROCEDURE_VIEWS = ("catalog", "skill", "mermaid", "ir")
NO_WRITER = "this call is made in a caller's name, and runs only with the ACL layer"


class ToolError(Exception):
    """A call the tools refuse, with a message for the caller (exit code 2 on the CLI)."""


class AccessDenied(ToolError):
    """No access for the whole call (fail-closed rule `code`, F1–F5 of §5.4); the message
    is `access denied (F<n>): <reason>`."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Unquoted(ToolError):
    """A refusal whose message can quote the call; the log gets `logged` in its place."""

    def __init__(self, message: str, logged: str):
        super().__init__(message)
        self.logged = logged


@dataclass(frozen=True)
class SystemSpec:
    """A Phase 1 system's settings, as `adr_eval.systems.SPECS`."""

    prefix: bool
    tune_w_bc: bool
    rerank: bool


SYSTEMS = {
    "p1-struct": SystemSpec(prefix=False, tune_w_bc=False, rerank=False),
    "p1-struct-bc": SystemSpec(prefix=True, tune_w_bc=True, rerank=False),
    "p1-struct-bc-rr": SystemSpec(prefix=True, tune_w_bc=True, rerank=True),
}


def make_embedding_cache(cache_dir: Path = DEFAULT_EMB_CACHE, *,
                         threads: int = 1) -> EmbeddingCache:
    """The embedding cache of a dense index (tests replace this function); `threads` sets
    how the model runs, not the vectors (`EmbeddingCache`)."""
    return EmbeddingCache(Path(cache_dir), threads=threads)


def make_reranker() -> CrossEncoderReranker:
    """The cross-encoder of `p1-struct-bc-rr` (tests replace this function)."""
    return CrossEncoderReranker()


# -- results ------------------------------------------------------------------------------


def _fields(items: list[tuple[str, Any]]) -> dict:
    """A result's fields; those that only a curated unit gives are left out when null."""
    return {k: v for k, v in items if v is not None or k not in ("curated", "status")}


class _Result:
    def to_dict(self) -> dict:
        return asdict(self, dict_factory=_fields)


@dataclass(frozen=True)
class IndexInfo(_Result):
    system: str
    snapshot: str
    fingerprint: str
    lexical_only: bool
    prefix: bool
    rerank: bool
    w_bc: int
    w_bc_from: str  # "system", "tuning" or "override"
    w: float | None
    w_from: str | None  # "tuning", "override", or None without fusion
    n_chunks: int
    source: str  # "built" or "loaded"
    path: str
    tuning: dict | None = None


@dataclass(frozen=True)
class Hit(_Result):
    rank: int
    chunk_id: str
    doc_id: str
    char_start: int
    char_end: int
    breadcrumb: str
    score: float
    snapshot: str
    scored_by: str | None = None  # the chunk whose score this is (itself without collapse)
    alternates: list[dedup_mod.Alternate] = field(default_factory=list)


@dataclass(frozen=True)
class SearchResult(_Result):
    query: str
    top: int
    snapshot: str
    system: str
    lexical_only: bool
    fingerprint: str
    w: float | None
    hits: list[Hit] = field(default_factory=list)
    applicability: str | None = None
    filters: dict = field(default_factory=lambda: Filters().to_dict())
    excluded_by_filter: int = 0
    dedup: str | None = None  # the dedup overlay id when collapsed
    dedup_note: str | None = None  # why not collapsed (None when collapsed)
    short_by: int = 0  # slots a reranked collapse is missing although more components match
    cursor: str | None = None  # the cursor given (a rank offset), None for the first page
    next_cursor: str | None = None  # the cursor of the next page, None when none can follow
    handle: dict | None = None  # the snapshot handle of the parts the call ran on (§9.2)


@dataclass(frozen=True)
class ReadResult(_Result):
    snapshot: str
    doc_id: str
    uri: str
    path: str | None  # loose files: the document's path in the folder now (the snapshot's)
    char_start: int
    char_end: int
    text_sha256: str
    element_id: str | None
    chunk_id: str | None
    text: str
    applicability: str | None = None
    filters: dict = field(default_factory=lambda: Filters().to_dict())
    handle: dict | None = None


@dataclass(frozen=True)
class GrepMatch(_Result):
    doc_id: str
    char_start: int
    char_end: int
    line: int
    match: str
    context: str
    snapshot: str


@dataclass(frozen=True)
class GrepResult(_Result):
    pattern: str
    ignore_case: bool
    doc: str | None
    max: int
    snapshot: str
    truncated: bool
    matches: list[GrepMatch] = field(default_factory=list)
    applicability: str | None = None
    filters: dict = field(default_factory=lambda: Filters().to_dict())
    excluded_by_filter: int = 0
    cursor: str | None = None  # the cursor given ("<doc_id>:<offset>"), None for the first page
    next_cursor: str | None = None  # after the last match, when the page was cut (truncated)
    handle: dict | None = None


@dataclass(frozen=True)
class ToolIndexInfo(_Result):
    tool_snapshot: str
    fingerprint: str
    w_name: int
    w: float | None
    lexical_only: bool
    n_tools: int
    source: str  # "built" or "loaded"
    path: str


@dataclass(frozen=True)
class ToolHit(_Result):
    rank: int
    tool_id: str
    name: str
    summary: str
    source_kind: str
    source_uri: str
    score: float
    tools_snapshot: str


@dataclass(frozen=True)
class SearchToolsResult(_Result):
    query: str
    top: int
    tools_snapshot: str
    fingerprint: str
    lexical_only: bool
    w_name: int
    w: float | None
    hits: list[ToolHit] = field(default_factory=list)
    filters: dict = field(default_factory=lambda: {"source_kind": None})
    excluded_by_filter: int = 0
    handle: dict | None = None


@dataclass(frozen=True)
class LoadToolResult(_Result):
    tool_id: str
    definition: dict
    source_kind: str
    source_uri: str
    source_version: str
    operation: dict | None
    license: str
    definition_tokens: int
    tools_snapshot: str
    handle: dict | None = None


@dataclass(frozen=True)
class DescribeResult(_Result):
    snapshot: str
    tables: str  # the tables id the semantic layer describes
    semantic: dict  # `tables.semantic.describe`: the index, or one table's detail
    handle: dict | None = None


@dataclass(frozen=True)
class QueryResult(_Result):
    table: str
    op: str
    filters: dict
    fields: list[str] | None
    order: list[str] | None
    limit: int
    count: int | None  # op count
    ids: list[str] | None  # op list: sorted unique ids, at most QUERY_ROW_CAP
    rows: list[dict] | None  # op lookup: {doc_id, row, prov}, at most `limit`
    groups: list[dict] | None  # op count_by: {value, count}, at most QUERY_ROW_CAP
    value: Any  # op lookup: the one field of the one row matched, else None
    truncated: bool
    never_matches: list[str]  # the filter clauses that can never match, with the reason
    snapshot: str
    tables: str
    applicability: str | None  # the applicability overlay id
    applicability_filters: dict  # the applicability filters applied (`Filters.to_dict`)
    excluded_by_filter: int  # documents of the caller's view the filters excluded
    handle: dict | None = None


@dataclass(frozen=True)
class SqlResult(_Result):
    statement_sha256: str
    columns: list[str]
    rows: list[list]
    truncated: bool
    snapshot: str
    tables: str
    applicability: str | None
    applicability_filters: dict
    excluded_by_filter: int
    handle: dict | None = None


@dataclass(frozen=True)
class Sense(_Result):
    """One visible sense of a defined term: the concept unit, its scope and definition."""

    unit_id: str
    term: str  # the concept's preferred label
    scope: dict  # {kind, ref}
    definition: str  # the definition text (verbatim)
    doc_id: str
    start: int  # the definition's span in the document
    end: int
    curated: bool | None = None  # true for a unit that a decision changed or added


@dataclass(frozen=True)
class DefineResult(_Result):
    term: str
    senses: list[Sense]  # ranked: scope holds the context, then narrowest, then unit id
    nearest: list[str]  # with no sense: at most `NEAREST` visible labels by edit distance
    snapshot: str
    units: str
    applicability_filters: dict
    handle: dict | None = None


@dataclass(frozen=True)
class RuleCard(_Result):
    """A rule card as `rule_lookup` returns it; `closure` entries are `{relation, ref,
    unit_id, doc_id, start, end, text}`, the text re-sliced from the document."""

    unit_id: str
    rule_id: str  # the canonical ref, "33 CFR 117.1081(a)(2)"
    rule_version: str  # text_sha12
    doc_id: str
    modality: str
    text: str
    start: int
    end: int
    conditions: list | None  # where extracted (enrichment), else None
    bindings: list[dict]
    closure: list[dict]
    curated: bool | None = None  # as `Sense.curated`


@dataclass(frozen=True)
class RuleLookupResult(_Result):
    query: str | None
    rule_id: str | None
    cards: list[RuleCard]
    snapshot: str
    units: str
    applicability_filters: dict
    excluded_by_filter: int  # documents of the view (within `part`) the filters excluded
    truncated: bool = False  # a rule_id matched more cards than `limit`
    handle: dict | None = None


@dataclass(frozen=True)
class ProcedureLookupResult(_Result):
    task: str | None
    id: str | None
    view: str
    catalog: list[dict] | None  # {rank, unit_id, canonical_ref, title, when_to_use, doc_id,
    #                             score}; `curated` and `status` as below, only when set
    rendering: str | dict | None  # SKILL.md, Mermaid or the IR of the procedure `id`
    snapshot: str
    units: str
    applicability_filters: dict
    handle: dict | None = None


@dataclass(frozen=True)
class CuratedProcedureResult(ProcedureLookupResult):
    """The rendering of a procedure that a decision changed: a rendering has no room to say so."""

    curated: bool | None = None  # as `Sense.curated`
    status: str | None = None  # "retired", or left out


@dataclass(frozen=True)
class UnitSearchResult(_Result):
    query: str
    types: list[str]
    hits: list[dict]  # {rank, unit_id, type, title, canonical_ref, doc_id, start, end,
    #                   status, score, text, truncated, pointer}; and `curated` as above
    snapshot: str
    units: str
    applicability_filters: dict
    handle: dict | None = None


@dataclass(frozen=True)
class CheckRulesResult(_Result):
    """The gate's decision on an intended call (§12.7): its outcome, (rule id, version) pairs,
    each rule's text (None when its source document is hidden from the caller, P5),
    deciding sections, missing facts and next allowed time, under the bindings id."""

    outcome: str
    rule_ids: list[list[str]]
    rule_text: dict[str, str | None]
    deciding_sections: list[str]
    missing_facts: list[str]
    next_allowed: str | None
    evaluated_outcome: str | None  # deny_request: the outcome of the opening it judged
    bindings: str
    snapshot: str
    units: str
    handle: dict | None = None


@dataclass(frozen=True)
class Acknowledged(_Result):
    received: bool


@dataclass(frozen=True)
class Proposed(_Result):
    """The id of the open proposal that says what was proposed."""

    proposal_id: str


# -- helpers ------------------------------------------------------------------------------


def _short(s: str) -> str:
    return f"{s[:12]}…" if len(s) > 12 else s


def _resolve(given: str, candidates: list[str], what: str, where: str) -> str:
    """The full id for `given`: itself, or the one sorted candidate it is a prefix of."""
    _must_be_str(given, f"{what} id")
    i = bisect.bisect_left(candidates, given)
    if i < len(candidates) and candidates[i] == given:
        return given
    if len(given) < MIN_PREFIX:
        raise ToolError(f"no {what} {given!r} in {where}; give the full id or at least "
                        f"{MIN_PREFIX} characters of it")
    found = []
    while i < len(candidates) and candidates[i].startswith(given) and len(found) < 2:
        found.append(candidates[i])
        i += 1
    if not found:
        raise ToolError(f"no {what} {_short(given)} in {where}")
    if len(found) > 1:
        raise ToolError(f"{what} prefix {given!r} is ambiguous in {where}; give more of it")
    return found[0]


def _must_be_str(value: object, name: str, *, optional: bool = False) -> None:
    """ToolError when `value` is not a string (or None, when `optional`): the same message
    whatever the store holds, so an id of the wrong type tells nothing about hidden ones."""
    if not (isinstance(value, str) or (optional and value is None)):
        raise ToolError(f"{name} must be a string, got {type(value).__name__}")


def _search_cursor(cursor: object) -> int:
    """The rank offset of a `search` cursor (decimal digits), 0 for None."""
    if cursor is None:
        return 0
    _must_be_str(cursor, "cursor", optional=True)
    if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 6:
        raise ToolError(f"bad cursor {cursor!r}: a search cursor is a rank offset (the "
                        f"next_cursor of the previous page)")
    return int(cursor)


def _grep_cursor(cursor: object) -> tuple[str, int] | None:
    """(doc_id, offset) of a `grep` cursor "<doc_id>:<offset>", None for None."""
    if cursor is None:
        return None
    _must_be_str(cursor, "cursor", optional=True)
    doc, sep, off = cursor.rpartition(":")
    if not sep or not doc or not off.isascii() or not off.isdigit() or len(off) > 12:
        raise ToolError(f"bad cursor {cursor!r}: a grep cursor is '<doc_id>:<offset>' (the "
                        f"next_cursor of the previous page)")
    return doc, int(off)


def _load_tuning(path: Path, system: str, snapshot: str) -> dict:
    """The tuned values of an `adr-eval retrieval` run record, checked against the system
    and the store snapshot."""
    path = Path(path)
    if path.is_dir():
        path = path / "retrieval.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))["config"]
        if cfg["track"] != "retrieval":
            raise KeyError("track")
        rec = {"path": str(path), "run_id": cfg.get("run_id"), "system": cfg["system"],
               "lexical_only": bool(cfg["lexical_only"]), "fingerprint": cfg["fingerprint"],
               "store_snapshot": cfg["settings"]["store_snapshot"],
               "w_bc": cfg["settings"]["w_bc"], "w": cfg["w"]}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ToolError(f"tuning record {path} is not a readable adr-eval retrieval run of a "
                        f"Phase 1 system ({type(e).__name__}: {e})") from e
    if rec["system"] != system:
        raise ToolError(f"tuning record {path} is for {rec['system']}, not {system}")
    if rec["store_snapshot"] != snapshot:
        values = f"--w-bc {rec['w_bc']}" + ("" if rec["w"] is None else f" --weight {rec['w']}")
        raise ToolError(f"tuning record {path} was made on store snapshot "
                        f"{_short(rec['store_snapshot'])}, this store is at {_short(snapshot)}; "
                        f"rerun the retrieval run on this store, or pass {values} to use its "
                        f"values anyway")
    return rec


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _context(text: str, start: int, end: int) -> str:
    r"""The `\n`-delimited line around a match, clipped to `CONTEXT_CHARS` on each side, with
    every control character (and U+2028, U+2029) shown as a space."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line_end = len(text) if line_end < 0 else line_end
    left = max(line_start, start - CONTEXT_CHARS)
    right = min(line_end, end + CONTEXT_CHARS)
    match = text[start:end]
    if len(match) > 2 * CONTEXT_CHARS:
        match = f"{match[:CONTEXT_CHARS]}…{match[-CONTEXT_CHARS:]}"
    out = ("…" if left > line_start else "") + text[left:start] + match + text[end:right] + \
        ("…" if right < line_end else "")
    return _CONTROL.sub(" ", out)


def _filters_arg(filters: object) -> object:
    """The caller's `filters` as logged: a `Filters` as its dict, anything else as JSON."""
    if isinstance(filters, Filters):
        return filters.to_dict()
    try:
        return json.loads(json.dumps(filters, default=str))
    except (TypeError, ValueError, RecursionError):
        return repr(filters)


@dataclass(frozen=True)
class _Applied:
    """The filters of one call and what they admit: `allowed` None when they exclude
    nothing (the Phase 1 path)."""

    filters: Filters
    overlay: Applicability | None
    allowed: frozenset[str] | None
    excluded: int

    def reason(self, doc_id: str) -> str | None:
        if self.overlay is None:
            return None
        return exclusion_reason(self.overlay.records[doc_id], self.filters)

    def refuse_excluded(self, doc_id: str) -> None:
        reason = self.reason(doc_id)
        if reason is not None:
            raise ToolError(f"document {doc_id} is excluded by the filters ({reason}); pass "
                            f"include_superseded or another as_of")

    def fields(self) -> dict:
        return {"applicability": None if self.overlay is None else self.overlay.overlay_id,
                "filters": self.filters.to_dict()}


_UNLOADED = object()


# the fields of active.json the tools use, with their types
ACTIVE_FIELDS = {"system": str, "snapshot": str, "fingerprint": str, "lexical_only": bool,
                 "rerank": bool, "w": float | int | type(None)}


def _damaged(e: Exception | str) -> ToolError:
    reason = e if isinstance(e, str) else f"{type(e).__name__}: {e}"
    return ToolError(f"active index missing or damaged: {reason}; run `adr index`")


def _stat_key(path: Path) -> tuple | None:
    """What identifies a file's current version for a cache (device, inode, size, mtime and
    ctime in ns), or None when there is no such file."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _hidden_matches(given: object, visible: list[str], everything: list[str]) -> list[str]:
    """The ids of `everything` (sorted) not in `visible` that `given` names: itself, or the
    ids it is a prefix of (at least `MIN_PREFIX` characters), for the audit log only."""
    if not isinstance(given, str) or not given:
        return []
    shown = set(visible)
    i = bisect.bisect_left(everything, given)
    out = []
    while i < len(everything) and everything[i].startswith(given):
        if (everything[i] == given or len(given) >= MIN_PREFIX) and everything[i] not in shown:
            out.append(everything[i])
        i += 1
    return out


class _GrepWorker:
    """A worker process answering scan requests (`grep_worker.serve`), with a deadline on the
    time spent waiting for its answers; stopped when the `with` block ends."""

    def __init__(self, timeout: float):
        self.timeout, self.left = timeout, timeout
        r_req, w_req = os.pipe()
        r_res, w_res = os.pipe()
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-I", GREP_WORKER, str(r_req), str(w_res), repr(float(timeout)),
                 str(os.getpid())],
                pass_fds=(r_req, w_res), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        except BaseException:
            for fd in (r_req, w_req, r_res, w_res):
                os.close(fd)
            raise
        os.close(r_req)
        os.close(w_res)
        self.requests = Connection(w_req, readable=False)
        self.responses = Connection(r_res, writable=False)

    def __enter__(self) -> _GrepWorker:
        try:
            ready = self._receive(WORKER_START)
            if ready is None:
                raise RuntimeError(f"the grep worker did not start within {WORKER_START:g} s")
            if ready != "ready":
                raise RuntimeError(f"the grep worker did not start properly ({ready!r})")
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(self, *exc) -> None:
        try:
            if exc[0] is None:
                self.requests.send(None)
                self.proc.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            self._stop()

    def _stop(self) -> None:
        """Stop the worker if it still runs, wait for it, close the pipes."""
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
        finally:
            self.requests.close()
            self.responses.close()

    def _receive(self, seconds: float):
        if not self.responses.poll(seconds):
            return None
        try:
            return self.responses.recv()
        except EOFError:
            try:
                code = self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                code = None
            raise RuntimeError(f"the grep worker stopped (exit code {code})") from None

    def scan(self, pattern: str, flags: int, limit: int, docs: list[tuple[str, str]]):
        """`grep_worker.scan` of `docs` in the worker, within what is left of the deadline."""
        self.requests.send((pattern, flags, limit, docs))
        t0 = time.monotonic()
        answer = self._receive(max(self.left, 0.0))
        self.left -= time.monotonic() - t0
        if answer is None:
            raise ToolError(f"pattern took longer than {self.timeout:g} s; simplify it")
        status, value = answer
        if status != "ok":
            raise RuntimeError(f"grep worker: {value}")
        return value


# -- knowledge units (Phase 4) ---------------------------------------------------------------
# The units of a build, their index and the pure helpers are in `units.tools_units`; the
# argument checks (which raise `ToolError`) are here.

_UNIT_SETS = tu.UNIT_SETS  # the process cache of unit builds (tests read it)
_edit_distance = tu.edit_distance


def _part_prefix(part: str) -> str:
    prefix = tu.part_prefix(part)
    if prefix is None:
        raise ToolError(f"bad part {part!r}: give a CFR part, such as '33 CFR 117' or '117'")
    return prefix


def _unit_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or \
            not 1 <= limit <= UNIT_LIMIT_MAX:
        raise ToolError(f"limit must be between 1 and {UNIT_LIMIT_MAX}, got {limit!r}")
    return limit


def _unit_types(types: object) -> tuple[str, ...] | None:
    """The unit types a `unit_search` masks to (sorted, distinct), None for every type."""
    if types is None:
        return None
    if not isinstance(types, (list, tuple)) or not types or \
            not all(isinstance(t, str) and t in UNIT_TYPES for t in types):
        raise ToolError(f"types must be a non-empty list of unit types "
                        f"({', '.join(UNIT_TYPES)}), got {_filters_arg(types)!r}")
    return tuple(sorted(set(types)))


# -- the tools ------------------------------------------------------------------------------


_ENFORCEMENT: OrderedDict = OrderedDict()  # (store, bindings id, units id) -> Enforcement


def _caller_facts(facts: object) -> object:
    """The agent's facts as a record (N12): `{name: {value, source?, seq?}}` kept (source
    "caller" when absent), a bare value made `{value, source: "caller"}`; anything else is
    returned as it is (the decision then fails closed on it)."""
    if facts is None:
        return {}
    if not isinstance(facts, dict):
        return facts
    out = {}
    for name, v in facts.items():
        if isinstance(v, dict) and "value" in v and set(v) <= {"value", "source", "seq"}:
            out[name] = {"source": "caller", **v}
        elif isinstance(v, dict):
            out[name] = v                     # malformed: the decision fails closed
        else:
            out[name] = {"value": v, "source": "caller"}
    return out


def _facts_sha256(facts: object) -> str:
    try:
        text = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr(facts)
    return sha256_text(text)


class Tools:
    """The tools over the store at `store_path`. Every call re-reads HEAD (and so sees a new
    content snapshot), `index/active.json`, the overlays and, with `acl`, `acl/HEAD`.

    `acl=False` is the tools without an ACL layer (Phase 1 behaviour; log `acl_decision`
    "off"). `acl=True` resolves the caller's access on entry to every call (`acl.resolve`,
    one ACL snapshot per call, `clock` for F3) and enforces it; `caller` is a `user:`
    principal. Calls on one instance run one at a time.

    Only the tool methods (`search`, `read`, `grep`, `search_tools`, `load_tool`,
    `describe_tables`, `query_table`, `sql`, `define`, `rule_lookup`, `procedure_lookup`,
    `unit_search`, `check_rules`, `graph_find`, `graph_neighbors`, `graph_paths`, `related`,
    `browse`, and `report_gap` and `kb_propose`, which write) serve a caller; the MCP layer must
    call nothing else (`tree_view` gives the operator a caller's tree to export or lint).
    `index`, `tools_index`, `active_index`, `active_system` and `active_tool_index` are operator
    calls, refused with the ACL layer (`index` and `tools_index` after resolving access, so they
    are logged with the caller's decision)."""

    def __init__(self, store_path: Path, *, emb_cache: Path = DEFAULT_EMB_CACHE,
                 acl: bool = False, caller: str | None = None,
                 clock: Callable[[], datetime] = acl_mod.utc_now):
        if not isinstance(acl, bool):
            raise ToolError(f"acl must be true or false, got {acl!r}")
        self.store_path = Path(store_path)
        try:
            self._head = Store.open(self.store_path)  # the store at HEAD, refreshed per call
        except StoreError as e:
            raise ToolError(str(e)) from e
        # the snapshot a call reads: HEAD, or during a call with a handle the handle's
        self.store: Store = self._head
        self.snapshot: str = self._head.snapshot_id
        self._pin: handles_mod.Resolved | None = None  # the handle of the call running
        self.emb_cache = Path(emb_cache)
        self.acl, self.caller, self.clock = acl, caller, clock
        self._lock = threading.RLock()
        self._index: StoreIndex | None = None
        self._memo: dict = {}  # per call: active.json, as read once
        self._chunks: tuple[str, dict[str, dict]] | None = None  # (fingerprint, rows)
        self._content: tuple[str, str] | None = None  # (fingerprint, chunk_content_sha256)
        self._overlay: tuple[tuple, Applicability] | None = None  # (file key, overlay)
        # (key: fingerprint, snapshot, file or directory state), overlay or None, why none
        self._dedup: tuple[tuple, dedup_mod.Dedup | None, str | None] | None = None
        self._acl_cache: OrderedDict = OrderedDict()  # parsed ACL snapshots by id
        self._access_now: Access | None = None  # the access of the call running
        self._not_visible: list[str] | None = None  # requested ids that were invisible
        self._in_call = False
        self._tool_index: ToolIndex | None = None
        self._tool_catalog: tuple[tuple, ToolCatalog] | None = None  # (file key, catalog)
        self._catalog_now: ToolCatalog | None = None  # the checked catalog of the call
        # per-view table databases: (tables id, view, filters, admitted docs) -> ViewDB
        self._table_dbs: OrderedDict[tuple, ViewDB] = OrderedDict()

    @property
    def index_root(self) -> Path:
        return self.store_path / "index"

    @property
    def log_path(self) -> Path:
        return self.store_path / "log" / "retrieval.jsonl"

    # -- the log ----------------------------------------------------------------------

    def _append_log(self, entry: dict) -> None:
        line = (json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            written = os.write(fd, line)
            if written != len(line):  # never seen on a local file system; do not leave half
                raise StoreError(f"{self.log_path}: short write ({written} of {len(line)} "
                                 f"bytes)")
        finally:
            os.close(fd)

    def _logged_caller(self) -> str | None:
        c = self.caller
        return c if c is None or isinstance(c, str) else repr(c)

    def _call(self, tool: str, args: dict, fn: Callable[[], tuple[object, list, dict]],
              fields: dict | None = None, *, tool_call: bool = False, handle: object = None):
        """Run one tool call and log it; `fn` returns (result, result ids, extra fields).
        `fields` are logged on every line, refused or not: `fn` fills in what it learns.
        On entry the call re-reads HEAD and, with the ACL layer, resolves the caller's access
        against it, which `fn` sees as `self._access_now` (`tool_call`: and checks the tool
        catalog against it, `_check_tools`); then a `handle` pins the call to its parts
        (`_pin_handle`: `self.store` and `self.snapshot` are the handle's for the call). A
        handle given is logged in `args`; every line carries `handle`, the result's (or the
        one given, when the call failed)."""
        with self._lock:
            when = datetime.now(UTC).isoformat()
            fields = {} if fields is None else fields
            if handle is not None:
                args = {**args, "handle": handle.model_dump() if isinstance(
                    handle, handles_mod.Handle) else _filters_arg(handle)}
            acl_fields = {"caller": self._logged_caller(), "principals": None,
                          "acl_snapshot": None, "acl_decision": None if self.acl else "off",
                          "view": None, "not_visible": None}
            self._memo, self._access_now, self._not_visible = {}, None, None
            self._catalog_now = None
            self._in_call = True
            try:
                self._refresh()
                if self.acl:
                    self._enter(acl_fields, tool_call, handle)
                elif handle is not None:
                    self._pin_handle(handle)
                result, ids, extra = fn()
                read = self.snapshot  # the content snapshot the call read
            except BaseException as e:  # refused, unexpected or interrupted: logged, re-raised
                if isinstance(e, Unquoted):
                    error = e.logged
                elif isinstance(e, (ToolError, StoreError)):
                    error = str(e)
                elif isinstance(e, KeyboardInterrupt):
                    error = "interrupted"
                else:
                    error = f"unexpected {type(e).__name__}: {e}"
                acl_fields["not_visible"] = self._not_visible
                self._append_log({"time": when, "tool": tool, "args": args,
                                  "snapshot": self.snapshot, **fields, **acl_fields,
                                  "handle": args.get("handle"), "results": [],
                                  "error": error})
                if isinstance(e, StoreError):
                    raise ToolError(str(e)) from e
                raise
            finally:
                self._access_now, self._memo, self._in_call = None, {}, False
                self._catalog_now = None
                self._pin, self.store, self.snapshot = None, self._head, self._head.snapshot_id
            acl_fields["not_visible"] = self._not_visible
            self._append_log({"time": when, "tool": tool, "args": args,
                              "snapshot": read, **fields, **acl_fields, **extra,
                              "handle": getattr(result, "handle", None), "results": ids})
            return result

    # -- the content snapshot and access ------------------------------------------------

    def _refresh(self) -> None:
        """Re-read HEAD: a new content snapshot is used from the next call on (the same
        snapshot keeps the open store)."""
        try:
            head = (self.store_path / "HEAD").read_text(encoding="utf-8").strip()
        except OSError as e:
            raise StoreError(f"{self.store_path}: no store here (HEAD unreadable: "
                             f"{type(e).__name__})") from e
        if head != self._head.snapshot_id:
            self._head = Store.open(self.store_path, head)
        self.store, self.snapshot = self._head, self._head.snapshot_id

    def _chains(self) -> dict[str, tuple[str, ...]]:
        """The snapshot's chains of two or more documents (`acl.chains`), cached by content
        snapshot id (a snapshot's documents never change)."""
        with _VIEW_LOCK:
            if self.snapshot in _CHAINS:
                _CHAINS.move_to_end(self.snapshot)
                return _CHAINS[self.snapshot]
        found = acl_mod.chains(self.store)
        with _VIEW_LOCK:
            _CHAINS[self.snapshot] = found
            while len(_CHAINS) > CHAIN_CACHE:
                _CHAINS.popitem(last=False)
        return found

    def _resolve_access(self) -> Access:
        """The caller's access now (AclDenied F1–F5): `acl.resolve` against HEAD (F2: the ACL
        snapshot must be for the store's HEAD content snapshot, whatever snapshot the call
        reads), then the chain check on the snapshot the call reads."""
        access = acl_mod.resolve(self.store_path, self.caller, self._head.snapshot_id,
                                 clock=self.clock, cache=self._acl_cache)
        self._check_chains(access)
        return access

    def _check_chains(self, access: Access) -> None:
        """F1 when the access gives the caller some but not all versions of a chain of the
        snapshot the call reads (all versions of a source share access, §5.2: superseded_by
        and valid_to would show versions the caller cannot see). An older snapshot (by
        handle) is judged against the current ACL: a version it holds that the ACL no longer
        lists is visible to no one, which may split its chain."""
        if acl_mod.split_chain(self._chains(), access.docs) is None:
            return
        if self.snapshot != self._head.snapshot_id:  # a handle's older snapshot
            raise AclDenied("F1", f"the handle's content snapshot {self.snapshot[:12]} no "
                                  f"longer has consistent access under the current ACL "
                                  f"snapshot {access.acl_snapshot[:12]} (a chain of it "
                                  f"holds a version the ACL no longer lists, and all "
                                  f"versions of a source share access); call with a current "
                                  f"handle, or none", access.acl_snapshot)
        raise AclDenied("F1", f"the ACL snapshot {access.acl_snapshot[:12]} splits a chain "
                              f"across access lists (all versions of a source share "
                              f"access); fix the policy and run `adr acl sync`",
                        access.acl_snapshot)

    def _enter(self, acl_fields: dict, tool_call: bool = False, handle: object = None) -> None:
        """Resolve the call's access against HEAD (and for a tool tool, check the catalog
        against it), then pin the call to its handle, then check the chains of the snapshot
        it reads; a denial is an AccessDenied, logged with its code. The ACL comes first, so
        a caller without access learns nothing about a handle (R15: a handle never bypasses
        the ACL); a refused handle is logged `allowed` with its error."""
        try:
            access = acl_mod.resolve(self.store_path, self.caller, self._head.snapshot_id,
                                     clock=self.clock, cache=self._acl_cache)
            if tool_call:
                self._catalog_now = self._check_tools(access)
        except AclDenied as e:
            acl_fields.update(acl_decision=f"denied:{e.code}", acl_snapshot=e.acl_snapshot)
            raise AccessDenied(e.code, str(e)) from e
        allowed = {"principals": list(access.principals), "acl_snapshot": access.acl_snapshot,
                   "acl_decision": "allowed", "view": access.view}
        # (with a handle, the view logged is that of the snapshot the call reads, below)
        if handle is not None:
            try:
                self._pin_handle(handle)
            except ToolError:
                acl_fields.update(allowed)
                raise
        try:
            self._check_chains(access)
        except AclDenied as e:
            acl_fields.update(acl_decision=f"denied:{e.code}", acl_snapshot=e.acl_snapshot)
            raise AccessDenied(e.code, str(e)) from e
        if self.snapshot != self._head.snapshot_id:
            allowed["view"] = acl_mod.view_id(d for d in self.store.doc_ids()
                                              if d in access.docs)
        acl_fields.update(allowed)
        self._access_now, self._not_visible = access, []

    def _pin_handle(self, handle: object) -> None:
        """Pin the call to the parts `handle` names (`handles.resolve`: each must still exist,
        else "handle no longer available: <part>"; no fallback to HEAD): the call reads the
        handle's content snapshot, index, overlays, tool snapshot and tool index."""
        pin = handles_mod.resolve(self.store_path, handle)
        self._pin, self.store, self.snapshot = pin, pin.store, pin.store.snapshot_id

    def _result_handle(self) -> dict:
        """The handle of the call's parts: the one given, or the store as the call found it
        (what the call used, `self._memo`, and the rest as it is now: `handles.current`)."""
        if self._pin is not None:
            return self._pin.handle.model_dump()
        known = {}
        if "active" in self._memo:
            known["index"] = self._memo["active"]
        else:
            try:
                active = self._active_record()
            except ToolError:
                active = None
            if active is not None and handles_mod.index_meta(
                    self.store_path, active["fingerprint"]) is None:
                active = None
            known["index"] = active
        for part in ("applicability", "dedup", "tools", "tool_index", "tables", "units",
                     "unit_index", "graph"):
            if part in self._memo:
                known[part] = self._memo[part]
        if "dedup" not in known and known["index"] is not None and self._index is not None \
                and self._index.fingerprint == known["index"]["fingerprint"]:
            known["dedup"] = handles_mod.file_sha256(dedup_mod.overlay_path(
                self.store_path, self.snapshot, self._index.chunker,
                self._content_sha256(self._index)))
        return handles_mod.current(self.store_path, self.snapshot, ids=self._served(),
                                   **known).model_dump()

    def _served(self) -> Ids:
        """The decision set, units and graph the call runs on: the handle's, or the store's as
        the call first read them (`handles.served`), so one call never mixes two moves. Every
        result needs them for its handle, so a damaged curation state refuses the call."""
        if "served" not in self._memo:
            h = None if self._pin is None else self._pin.handle
            self._memo["served"] = handles_mod.served(self.store_path, self.snapshot) \
                if h is None else Ids(h.curation, h.units, h.graph)
        return self._memo["served"]

    def _access(self) -> Access | None:
        """The caller's access to the store as it is now (None without the ACL layer); a
        denial raises AccessDenied (not logged: not a tool call)."""
        with self._lock:
            self._refresh()
            if not self.acl:
                return None
            try:
                return self._resolve_access()
            except AclDenied as e:
                raise AccessDenied(e.code, str(e)) from e

    def _doc_ids(self) -> list[str]:
        """The sorted document ids this call may see: the snapshot's, or with the ACL layer
        those of the caller's view."""
        ids = self.store.doc_ids()
        a = self._access_now
        return ids if a is None else [d for d in ids if d in a.docs]

    def _find(self, given: str, visible: list[str], everything: list[str], what: str,
              where: str) -> str:
        """`_resolve` among the visible ids only; with the ACL layer, the invisible ids the
        request named are noted for the log (never returned)."""
        try:
            return _resolve(given, visible, what, where)
        except ToolError:
            if self._not_visible is not None and len(visible) < len(everything):
                self._not_visible += _hidden_matches(given, visible, everything)
            raise

    def _projection(self) -> np.ndarray:
        """The caller's visibility mask over the active index's chunks (in its chunk order):
        a pure function of (index, ACL snapshot, caller); all true without the ACL layer.
        Private: it carries the index's global chunk count."""
        access = self._access()
        with self._lock:
            idx = self._active_index()[0]
        doc_ids = np.array([c.doc_id for c in idx.chunks.values()], dtype=str)
        if access is None:
            return np.ones(len(doc_ids), dtype=bool)
        return doc_mask(doc_ids, access.docs)

    @staticmethod
    def _view_lexical(idx: StoreIndex, access: Access) -> FieldBM25:
        """BM25 over the chunks of the caller's view (§6.2: statistics per view, so a hidden
        document moves no score), from an LRU of `VIEW_CACHE` by (index fingerprint, view);
        the index's own BM25 when the view holds every chunk."""
        chunks = [c for c in idx.chunks.values() if c.doc_id in access.docs]
        if len(chunks) == len(idx.chunks):
            return idx.lexical
        key = (idx.fingerprint, access.view)
        with _VIEW_LOCK:
            if key in _VIEW_LEXICAL:
                _VIEW_LEXICAL.move_to_end(key)
                return _VIEW_LEXICAL[key]
        lex = FieldBM25(idx.lexical.w_bc, idx.lexical.bm25.k1, idx.lexical.bm25.b)
        lex.build(chunks)
        with _VIEW_LOCK:
            _VIEW_LEXICAL[key] = lex
            _VIEW_LEXICAL.move_to_end(key)
            while len(_VIEW_LEXICAL) > VIEW_CACHE:
                _VIEW_LEXICAL.popitem(last=False)
        return lex

    # -- applicability ------------------------------------------------------------------

    def _applicability(self) -> Applicability | None:
        """The applicability overlay of the snapshot and the decision set in force (its curated
        overlay, when it has one), or None: a stat on every call, the parse reused while the
        file is the same. With a handle: the overlay it names (by id), or none when it names
        none."""
        overlay = self._applicability_file()
        if self._pin is not None and (overlay is None or overlay.overlay_id !=
                                      self._pin.applicability):
            if self._pin.applicability is None:
                overlay = None
            else:  # the handle was checked on entry: the file changed since
                raise handles_mod.unavailable("applicability")
        self._memo["applicability"] = None if overlay is None else overlay.overlay_id
        return overlay

    def _applicability_file(self) -> Applicability | None:
        ids, pin = self._served(), self._pin
        curation = ids.curation
        named = None if curation is None else (
            pin and pin.applicability or handles_mod.dates_of(self.store_path, ids))
        path = overlay_file(self.store_path, self.snapshot, curation, named)
        key = _stat_key(path)
        if key is None:
            return None
        key = (self.snapshot, path.name, key)
        if self._overlay is not None and self._overlay[0] == key:
            return self._overlay[1]
        overlay = load_overlay(self.store_path, self.snapshot, named, curation=curation)
        self._overlay = None if overlay is None else (key, overlay)
        return overlay

    def _apply(self, filters: object, fields: dict) -> _Applied:
        """Parse the caller's filters and work out what they admit among the documents the
        call may see (logged in `fields`). `allowed` is None only when nothing is excluded
        by the filters or hidden by the ACL (the Phase 1 path); counts cover the view."""
        try:
            f = Filters.parse(filters)
        except (ValueError, TypeError) as e:
            raise ToolError(f"bad filters: {e}") from e
        fields["filters"] = f.to_dict()
        docs = self._doc_ids()
        hidden = self._access_now is not None and len(docs) < len(self.store.doc_ids())
        overlay = self._applicability()
        if overlay is None:
            if f.needs_overlay():
                raise ToolError(NO_OVERLAY)
            return _Applied(f, None, frozenset(docs) if hidden else None, 0)
        fields["applicability"] = overlay.overlay_id
        admitted, excluded = overlay.allowed_docs(docs, f)
        return _Applied(f, overlay, admitted if excluded or hidden else None, excluded)

    @staticmethod
    def _filter_fields() -> dict:
        return {"filters": None, "applicability": None}

    # -- index ------------------------------------------------------------------------

    def index(self, system: str, *, lexical_only: bool = False, w_bc: int | None = None,
              weight: float | None = None, tuning: Path | None = None,
              threads: int = 1) -> IndexInfo:
        """Build or load the index of `system` for the HEAD snapshot and make it active.
        `threads` is the embedding model's thread count while building (0: all cores); the
        vectors, and so the index, do not depend on it. A lexical-only index ignores it."""
        args = {"system": system, "lexical_only": lexical_only, "w_bc": w_bc,
                "weight": weight, "tuning": None if tuning is None else str(tuning),
                "threads": threads}

        def run():
            if self.acl:
                raise ToolError(INDEX_UNDER_ACL)
            info = self._index_impl(system, lexical_only, w_bc, weight, tuning, threads)
            return info, [info.fingerprint], {}

        return self._call("index", args, run)

    def _settings(self, system: str, lexical_only: bool, w_bc: int | None,
                  weight: float | None, tuning: Path | None):
        if system not in SYSTEMS:
            raise ToolError(f"unknown system {system!r}; expected one of "
                            f"{', '.join(SYSTEMS)}")
        spec = SYSTEMS[system]
        if w_bc is not None:
            try:
                check_w_bc(w_bc)
            except ValueError as e:
                raise ToolError(str(e)) from e
            if not spec.tune_w_bc and w_bc != 0:
                raise ToolError(f"{system} has w_bc 0 (no breadcrumb field); drop --w-bc")
        if weight is not None:
            if lexical_only:
                raise ToolError("a lexical-only index has no fusion; drop --weight")
            if isinstance(weight, bool) or not 0.0 <= float(weight) <= 1.0:
                raise ToolError(f"the fusion weight must be between 0 and 1, got {weight!r}")
        rec = None if tuning is None else _load_tuning(tuning, system, self.snapshot)
        if w_bc is not None:
            w_bc_value, w_bc_from = w_bc, "override"
        elif not spec.tune_w_bc:
            w_bc_value, w_bc_from = 0, "system"
        elif rec is not None:
            try:
                w_bc_value, w_bc_from = check_w_bc(rec["w_bc"]), "tuning"
            except ValueError as e:
                raise ToolError(f"tuning record {rec['path']}: {e}") from e
        else:
            raise ToolError(f"{system} needs a tuned w_bc: pass --tuning with the adr-eval "
                            f"retrieval run of {system} on this store, or --w-bc N")
        if lexical_only:
            w, w_from = None, None
        elif weight is not None:
            w, w_from = float(weight), "override"
        elif rec is not None and rec["w"] is not None:
            w, w_from = float(rec["w"]), "tuning"
        else:
            raise ToolError(f"{system} needs a tuned fusion weight: pass --tuning with a "
                            f"(not lexical-only) adr-eval retrieval run of {system} on this "
                            f"store, or --weight W, or use --lexical-only")
        settings = Settings(w_bc=w_bc_value, prefix=spec.prefix,
                            rerank=spec.rerank and not lexical_only)
        return settings, w_bc_from, w, w_from, rec

    def _index_impl(self, system, lexical_only, w_bc, weight, tuning,
                    threads: int = 1) -> IndexInfo:
        settings, w_bc_from, w, w_from, rec = self._settings(system, lexical_only, w_bc,
                                                             weight, tuning)
        dense = not lexical_only
        cache = make_embedding_cache(self.emb_cache, threads=threads) if dense else None
        reranker = make_reranker() if settings.rerank else None
        expected = StoreIndex.expected_fingerprint(self.store, settings, cache, reranker,
                                                   dense=dense)
        final = self.index_root / expected
        if (final / "meta.json").is_file():
            idx, source = StoreIndex.load(final, cache=cache, reranker=reranker), "loaded"
        else:
            idx, source = StoreIndex.build(self.store, settings, cache, reranker,
                                           dense=dense), "built"
            if idx.fingerprint != expected:
                raise StoreError(f"built index fingerprint {idx.fingerprint} differs from the "
                                 f"expected {expected}")
            tmp = self.index_root / f".{expected}.{os.getpid()}.tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            idx.save(tmp)
            try:
                os.rename(tmp, final)
            except OSError:
                if not (final / "meta.json").is_file():
                    raise
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        tuning_info = None
        if rec is not None:
            same = rec["lexical_only"] == lexical_only and settings.w_bc == rec["w_bc"] and \
                (lexical_only or w == rec["w"])
            tuning_info = {**rec, "fingerprint_match":
                           (rec["fingerprint"] == idx.fingerprint) if same else None}
        info = IndexInfo(system=system, snapshot=self.snapshot, fingerprint=idx.fingerprint,
                         lexical_only=lexical_only, prefix=settings.prefix,
                         rerank=settings.rerank, w_bc=settings.w_bc, w_bc_from=w_bc_from, w=w,
                         w_from=w_from, n_chunks=len(idx.chunks), source=source,
                         path=str(final), tuning=tuning_info)
        write_atomic(self.index_root / "active.json",
                     (json.dumps(info.to_dict(), indent=2, sort_keys=True) + "\n").encode())
        # queries are embedded single-threaded, as by the baseline: a dense index built with
        # other threads is reloaded with the default cache on the next search (a lexical
        # index has no embedding model, so `threads` does not apply to it)
        self._index = idx if threads == 1 or lexical_only else None
        self._memo["active"] = info.to_dict()
        return info

    # -- the active index -------------------------------------------------------------

    def _active_record(self) -> dict:
        """`active.json`, read (and checked) once per call; outside a call on every use. With
        a handle: the record of the index it names (`handles.Resolved.index`)."""
        if "active" in self._memo:
            return self._memo["active"]
        if self._pin is not None:
            if self._pin.index is None:
                raise ToolError("the handle names no index; call without a handle, or with "
                                "the handle of a result that has one")
            self._memo["active"] = self._pin.index
            return self._pin.index
        path = self.index_root / "active.json"
        if not path.is_file():
            raise ToolError(f"{self.store_path}: no index; run `adr index` first")
        try:
            active = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(active, dict):
                raise TypeError(f"not an object: {type(active).__name__}")
            missing = [k for k in ACTIVE_FIELDS if k not in active]
            if missing:
                raise KeyError(", ".join(missing))
            for k, kind in ACTIVE_FIELDS.items():
                v = active[k]
                if not isinstance(v, kind) or (kind is not bool and isinstance(v, bool)) or \
                        (kind is str and not v):
                    raise TypeError(f"{k} {_short(repr(v))}")
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
            raise _damaged(f"{path}: {type(e).__name__}: {e}") from e
        if active["snapshot"] != self.snapshot:
            raise ToolError(f"the index ({active['system']}) is for snapshot "
                            f"{_short(active['snapshot'])}, the store is at "
                            f"{_short(self.snapshot)}; run `adr index` again")
        self._memo["active"] = active
        return active

    def _active_index(self) -> tuple[StoreIndex, dict]:
        active = self._active_record()
        if self._index is None or self._index.fingerprint != active["fingerprint"]:
            dense = not active["lexical_only"]
            cache = make_embedding_cache(self.emb_cache) if dense else None
            reranker = make_reranker() if active["rerank"] else None
            try:
                idx = StoreIndex.load(self.index_root / active["fingerprint"], cache=cache,
                                      reranker=reranker)
            except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
                if self._pin is not None:  # checked on entry: removed or damaged since
                    raise handles_mod.unavailable("index") from e
                raise _damaged(e) from e
            if idx.fingerprint != active["fingerprint"]:
                raise _damaged(f"{self.index_root}: loaded index {idx.fingerprint} is not the "
                               f"active one {active['fingerprint']}")
            self._index = idx
        return self._index, active

    def active_index(self) -> StoreIndex:
        """The active index, loaded and checked as `search` loads it (not logged). An
        operator call: refused with the ACL layer."""
        if self.acl:
            raise ToolError(OPERATOR_UNDER_ACL.format("active_index"))
        with self._lock:
            if not self._in_call:
                self._refresh()
            return self._active_index()[0]

    def active_system(self) -> str:
        """The system name the active index was built as (`active.json`, checked). An
        operator call: refused with the ACL layer."""
        if self.acl:
            raise ToolError(OPERATOR_UNDER_ACL.format("active_system"))
        with self._lock:
            if not self._in_call:
                self._refresh()
            return self._active_record()["system"]

    def _dedup_overlay(self, idx: StoreIndex) -> dedup_mod.Dedup | None:
        """The dedup overlay of the index's chunks, or None."""
        return self._dedup_state(idx)[0]

    def _content_sha256(self, idx: StoreIndex) -> str:
        if self._content is None or self._content[0] != idx.fingerprint:
            self._content = (idx.fingerprint, chunk_content_sha256(idx.chunks.values()))
        return self._content[1]

    def _dedup_state(self, idx: StoreIndex) -> tuple[dedup_mod.Dedup | None, str | None]:
        """(the dedup overlay of the index's chunks or None, why None): a stat on every call
        (of the file, or of its directory when there is none), the parse reused while that
        is unchanged."""
        content = self._content_sha256(idx)
        path = dedup_mod.overlay_path(self.store_path, self.snapshot, idx.chunker, content)
        state = _stat_key(path)
        key = (idx.fingerprint, self.snapshot, state,
               _stat_key(path.parent) if state is None else None)
        if self._dedup is None or self._dedup[0] != key:
            dd = dedup_mod.load_overlay(self.store_path, self.snapshot, idx.chunker, content)
            why = None if dd is not None else dedup_mod.missing(
                self.store_path, self.snapshot, idx.chunker, content)
            self._dedup = (key, dd, why)
        dd, why = self._dedup[1], self._dedup[2]
        if self._pin is not None and (dd is None or dd.overlay_id != self._pin.dedup):
            if self._pin.dedup is not None:  # checked on entry: the file changed since
                raise handles_mod.unavailable("dedup")
            # an overlay made after the handle: the note the call without a handle gave
            # (`missing` passes over the overlay of these very chunks)
            dd, why = None, why or dedup_mod.missing(self.store_path, self.snapshot,
                                                     idx.chunker, content)
        self._memo["dedup"] = None if dd is None else dd.overlay_id
        return dd, why

    def _chunk_rows(self) -> dict[str, dict]:
        """The active index's chunks, from the index as `search` loads it (so its fingerprint
        is checked the same way)."""
        idx, _ = self._active_index()
        if self._chunks is None or self._chunks[0] != idx.fingerprint:
            self._chunks = (idx.fingerprint, {cid: asdict(c) for cid, c in idx.chunks.items()})
        return self._chunks[1]

    # -- search -----------------------------------------------------------------------

    def search(self, query: str, top: int = SEARCH_TOP, *,
               filters: Filters | dict | None = None,
               dedup: bool | None = None, cursor: str | None = None,
               handle: handles_mod.Handle | dict | None = None) -> SearchResult:
        """The top chunks of the active index for `query` among the documents the filters
        admit; with dedup (None: on when a dedup overlay exists for the index's chunks),
        one slot per admitted cluster component, showing its canonical member. `cursor` (a
        rank offset, the `next_cursor` of the previous page) gives the page after it: ranks
        offset+1 to offset+top of the same ranking, offset+top at most `CHANNEL_K` (a
        reranked index: `RERANK_TOP`). `next_cursor` is set when the page is full and that
        depth is not reached (the next page may be empty). `handle` pins the call (§9.2)."""
        fields = {**self._filter_fields(), "dedup": None}

        def run():
            _must_be_str(query, "query")
            if isinstance(top, bool) or not isinstance(top, int) or not 1 <= top <= CHANNEL_K:
                raise ToolError(f"top must be between 1 and {CHANNEL_K}, got {top!r}")
            if dedup is not None and not isinstance(dedup, bool):
                raise ToolError(f"dedup must be true, false or null, got {dedup!r}")
            offset = _search_cursor(cursor)
            applied = self._apply(filters, fields)
            active = self._active_record()
            if active["rerank"] and top > RERANK_TOP:
                raise ToolError(f"the index ({active['system']}) reranks its top {RERANK_TOP} "
                                f"chunks only; ask for --top {RERANK_TOP} or fewer")
            limit = RERANK_TOP if active["rerank"] else CHANNEL_K
            depth = offset + top
            if depth > limit:
                raise ToolError(f"cursor {cursor!r} with top {top} goes past rank {limit}, the "
                                f"deepest this index ranks; ask for fewer")
            idx, active = self._active_index()
            dd, why = (None, dedup_mod.OFF) if dedup is False else self._dedup_state(idx)
            if dedup is True and dd is None:
                raise ToolError(why)
            # with the ACL layer, dense scores are row-exact (`dense.row_scores`), a full view
            # included, so they equal a view-only store's bit for bit; they may differ from
            # the acl=False scores (the Phase 1 matrix product) in the last float32 bits
            exact = self._access_now is not None
            lexical = None
            if self._access_now is not None:
                lexical = self._view_lexical(idx, self._access_now)
                lexical = None if lexical is idx.lexical else lexical
            if lexical is not None and applied.allowed is None:  # cannot happen: guard
                raise RuntimeError("a per-view BM25 without the view's mask")
            short_by = 0
            if dd is None:
                slots = [dedup_mod.Slot(cid, score, cid, ()) for cid, score in idx.retrieve(
                    query, fusion="linear", w=active["w"], top=depth,
                    allowed_docs=applied.allowed, lexical=lexical, exact=exact)]
            else:
                fields["dedup"] = dd.overlay_id
                slots, short_by = self._collapsed(idx, active, query, depth, applied, dd,
                                                  lexical, exact)
            full = len(slots) == depth and depth < limit
            hits = []
            for rank, slot in enumerate(slots[offset:], start=offset + 1):
                c = idx.chunks[slot.chunk_id]
                hits.append(Hit(rank, slot.chunk_id, c.doc_id, c.char_start, c.char_end,
                                c.breadcrumb, slot.score, self.snapshot, slot.scored_by,
                                list(slot.alternates)))
            res = SearchResult(query, top, self.snapshot, active["system"],
                               active["lexical_only"], idx.fingerprint, active["w"], hits,
                               **applied.fields(), excluded_by_filter=applied.excluded,
                               dedup=None if dd is None else dd.overlay_id,
                               dedup_note=why if dd is None else None, short_by=short_by,
                               cursor=cursor, next_cursor=str(depth) if full else None,
                               handle=self._result_handle())
            return res, [h.chunk_id for h in hits], {"index": idx.fingerprint}

        args = {"query": query, "top": top, "filters": _filters_arg(filters), "dedup": dedup}
        if cursor is not None:
            args["cursor"] = _filters_arg(cursor)
        return self._call("search", args, run, fields, handle=handle)

    @staticmethod
    def _collapsed(idx: StoreIndex, active: dict, query: str, top: int, applied: _Applied,
                   dd: dedup_mod.Dedup, lexical: FieldBM25 | None = None,
                   exact: bool = False) -> tuple[list[dedup_mod.Slot], int]:
        """(the collapsed slots, short_by). Without a reranker: the collapse of the index's
        full ranking. A reranked index: the collapse of its reranked top 50, and how many
        more slots the full ranking after those 50 would fill, up to `top`. `applied.allowed`
        is the view's admitted documents (members outside it never join, show or count) and
        `lexical` the view's BM25; `exact` the row-exact dense kernel."""
        allowed = applied.allowed

        def admitted(cid: str) -> bool:
            return allowed is None or idx.chunks[cid].doc_id in allowed

        def collapse(ranked):
            return dedup_mod.collapse(ranked, dd, admitted, idx.chunks, applied.overlay,
                                      applied.filters.as_of, top)

        def full():
            return idx.ranking(query, w=active["w"], allowed_docs=allowed, lexical=lexical,
                               exact=exact)

        if idx.reranker is None:
            return collapse(full()), 0
        # the reranked head and the full ranking from one search of each channel (the
        # query is embedded once)
        head, rest = idx.retrieve_and_ranking(query, w=active["w"], top=RERANK_TOP,
                                              allowed_docs=allowed, lexical=lexical,
                                              exact=exact)
        slots = collapse(head)
        if len(slots) == top:
            return slots, 0
        seen = {cid for cid, _ in head}
        more = collapse(chain(head, ((cid, s) for cid, s in rest if cid not in seen)))
        return slots, len(more) - len(slots)

    # -- read -------------------------------------------------------------------------

    def read(self, doc_id: str, start: int | None = None, end: int | None = None, *,
             element: str | None = None, chunk: str | None = None,
             filters: Filters | dict | None = None,
             handle: handles_mod.Handle | dict | None = None) -> ReadResult:
        """The exact text of a range of a document: `start`/`end` (either may be left out),
        an element, a chunk of the active index, or (none given) the whole document. A
        document the filters exclude is refused with the reason. `handle` pins the call."""
        args = {"doc_id": _filters_arg(doc_id), "start": start, "end": end,
                "element": _filters_arg(element), "chunk": _filters_arg(chunk),
                "filters": _filters_arg(filters)}
        fields = self._filter_fields()

        def run():
            res = self._read_impl(doc_id, start, end, element, chunk, filters, fields)
            return res, [[res.doc_id, res.char_start, res.char_end]], {}

        return self._call("read", args, run, fields, handle=handle)

    def _read_impl(self, doc_id, start, end, element, chunk, filters=None,
                   fields=None) -> ReadResult:
        _must_be_str(doc_id, "doc_id")
        _must_be_str(element, "element", optional=True)
        _must_be_str(chunk, "chunk", optional=True)
        modes = (start is not None or end is not None, element is not None, chunk is not None)
        if sum(modes) > 1:
            raise ToolError("give one of --start/--end, --element or --chunk")
        applied = self._apply(filters, {} if fields is None else fields)
        where = f"snapshot {_short(self.snapshot)}"
        visible = self._doc_ids()
        doc_id = self._find(doc_id, visible, self.store.doc_ids(), "document", where)
        applied.refuse_excluded(doc_id)  # a visible document only: filters are not secret
        text = self.store.text(doc_id)
        element_id = chunk_id = None
        if element is not None:
            els = {e.element_id: e for e in self.store.elements(doc_id)}
            element_id = _resolve(element, sorted(els), "element", f"document {_short(doc_id)}")
            el = els[element_id]
            start, end = el.char_start, el.char_end
            if sha256_text(text[start:end]) != el.text_sha256:
                raise StoreError(f"element {element_id} does not re-slice to its text_sha256")
        elif chunk is not None:
            rows = self._chunk_rows()
            every = sorted(rows)
            seen = set(visible)
            shown = every if self._access_now is None else [
                c for c in every if rows[c]["doc_id"] in seen]
            chunk_id = self._find(chunk, shown, every, "chunk", "the active index")
            row = rows[chunk_id]
            if row["doc_id"] != doc_id:
                raise ToolError(f"chunk {_short(chunk_id)} belongs to document "
                                f"{_short(row['doc_id'])}, not {_short(doc_id)}")
            start, end = row["char_start"], row["char_end"]
            if text[start:end] != row["text"]:
                raise StoreError(f"chunk {chunk_id} does not re-slice to its text")
        start = 0 if start is None else start
        end = len(text) if end is None else end
        for name, v in (("start", start), ("end", end)):
            if isinstance(v, bool) or not isinstance(v, int):
                raise ToolError(f"{name} must be an integer, got {v!r}")
        if not 0 <= start <= end <= len(text):
            raise ToolError(f"range {start}:{end} is out of range for document "
                            f"{_short(doc_id)} (length {len(text)})")
        part = text[start:end]
        return ReadResult(self.snapshot, doc_id, self.store.source(doc_id).uri,
                          self.store.path_of(doc_id), start, end, sha256_text(part),
                          element_id, chunk_id, part, **applied.fields(),
                          handle=self._result_handle())

    # -- grep -------------------------------------------------------------------------

    def grep(self, pattern: str, doc: str | None = None, max: int = GREP_MAX,
             ignore_case: bool = False, timeout: float = GREP_TIMEOUT, *,
             filters: Filters | dict | None = None, cursor: str | None = None,
             handle: handles_mod.Handle | dict | None = None) -> GrepResult:
        """Regular-expression matches in (doc_id, offset) order, at most `max`, within
        `timeout` seconds of matching, in the documents the filters admit. `cursor`
        ("<doc_id>:<offset>", the `next_cursor` of the previous page: the last match's
        document and end) gives the matches after it: those of the documents after that id,
        and of that document (when the caller sees it) from that offset, exactly the
        continuation of the same scan. A cursor naming a document the caller cannot see
        behaves as one naming no document. `handle` pins the call."""
        args = {"pattern": _filters_arg(pattern), "doc": _filters_arg(doc), "max": max,
                "ignore_case": ignore_case, "timeout": timeout,
                "filters": _filters_arg(filters)}
        if cursor is not None:
            args["cursor"] = _filters_arg(cursor)
        fields = self._filter_fields()

        def run():
            res = self._grep_impl(pattern, doc, max, ignore_case, timeout, filters, fields,
                                  cursor)
            return res, [[m.doc_id, m.char_start, m.char_end] for m in res.matches], {}

        return self._call("grep", args, run, fields, handle=handle)

    def _grep_impl(self, pattern, doc, max_, ignore_case, timeout, filters=None,
                   fields=None, cursor=None) -> GrepResult:
        _must_be_str(pattern, "pattern")
        _must_be_str(doc, "doc", optional=True)
        after = _grep_cursor(cursor)
        if isinstance(max_, bool) or not isinstance(max_, int) or max_ < 1:
            raise ToolError(f"max must be a positive integer, got {max_!r}")
        if isinstance(timeout, bool) or not isinstance(timeout, int | float) or \
                not 0 < timeout <= GREP_TIMEOUT_MAX:
            raise ToolError(f"timeout must be more than 0 and at most {GREP_TIMEOUT_MAX:g} "
                            f"seconds, got {timeout!r}")
        if not pattern:
            raise ToolError("empty pattern; give a regular expression that matches some text")
        flags = re.MULTILINE | (re.IGNORECASE if ignore_case else 0)
        try:
            rx = re.compile(pattern, flags)
            min_width = re_parser.parse(pattern, flags).getwidth()[0]
        except re.error as e:
            raise ToolError(f"bad regular expression {pattern!r}: {e}") from e
        empty = (f"pattern {pattern!r} can match the empty string, which would give a match "
                 f"at every position; make it match at least one character")
        if min_width == 0 or rx.search("") is not None:
            raise ToolError(empty)
        applied = self._apply(filters, {} if fields is None else fields)
        doc_ids = self._doc_ids()
        excluded = applied.excluded
        if doc is not None:
            doc = self._find(doc, doc_ids, self.store.doc_ids(), "document",
                             f"snapshot {_short(self.snapshot)}")
            applied.refuse_excluded(doc)
            doc_ids = [doc]
            excluded = 0  # of this one document, which refuse_excluded let through
        elif applied.allowed is not None:
            doc_ids = [d for d in doc_ids if d in applied.allowed]
        skip = {}  # doc_id -> matches starting before this offset are the previous pages'
        if after is not None:
            doc_ids = doc_ids[bisect.bisect_left(doc_ids, after[0]):]
            if doc_ids and doc_ids[0] == after[0]:
                skip[after[0]] = after[1]
        matches: list[GrepMatch] = []
        status = grep_worker.DONE
        with _GrepWorker(timeout) as worker:
            i = 0
            while i < len(doc_ids) and status == grep_worker.DONE:
                batch, size = [], 0  # documents in order, up to GREP_BATCH_CHARS (at least one)
                while i < len(doc_ids) and (not batch or size < GREP_BATCH_CHARS):
                    text = self.store.text(doc_ids[i])
                    batch.append((doc_ids[i], text) if doc_ids[i] not in skip else
                                 (doc_ids[i], text, skip[doc_ids[i]]))
                    size += len(text)
                    i += 1
                found, status = worker.scan(pattern, flags, max_ - len(matches), batch)
                texts = {b[0]: b[1] for b in batch}
                matches += [GrepMatch(d, start, end, line, texts[d][start:end],
                                      _context(texts[d], start, end), self.snapshot)
                            for d, start, end, line in found]
        if status == grep_worker.EMPTY:  # the minimum-width check should have caught it
            raise ToolError(empty)
        more = status == grep_worker.MORE
        last = matches[-1] if matches else None
        return GrepResult(pattern, ignore_case, doc, max_, self.snapshot, more, matches,
                          **applied.fields(), excluded_by_filter=excluded, cursor=cursor,
                          next_cursor=f"{last.doc_id}:{last.char_end}" if more and last
                          else None, handle=self._result_handle())

    # -- tools as data ----------------------------------------------------------------

    @property
    def tool_index_root(self) -> Path:
        return self.store_path / "tools" / "index"

    def _tool_head(self) -> str | None:
        """`tools/HEAD` as written (stripped), None when there is no such file; one that
        cannot be read is a string that names no snapshot."""
        try:
            return (self.store_path / "tools" / "HEAD").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            return f"<tools/HEAD unreadable: {type(e).__name__}>"

    def _open_catalog(self, snapshot: str) -> ToolCatalog:
        """The tool catalog at `snapshot` (StoreError when its file is missing or does not
        hash to its id), the parse reused while the snapshot file is unchanged."""
        path = self.store_path / "tools" / "snapshots" / f"{snapshot}.json"
        key = (snapshot, _stat_key(path))
        if self._tool_catalog is not None and self._tool_catalog[0] == key:
            return self._tool_catalog[1]
        try:
            cat = ToolCatalog.open(self.store_path, snapshot)
        except (OSError, ValueError) as e:  # a schema-invalid file (pydantic) or unreadable
            raise StoreError(f"{self.store_path}: tool snapshot {_short(snapshot)} unreadable "
                             f"({type(e).__name__})") from e
        self._tool_catalog = (key, cat)
        return cat

    def _check_tools(self, access: Access) -> ToolCatalog | None:
        """The tool catalog the call may read, checked against the ACL snapshot (AclDenied F2
        otherwise, module docstring); None when there is neither a catalog nor a tool
        snapshot."""
        head, synced = self._tool_head(), access.tool_snapshot
        sid = access.acl_snapshot
        if head is None and synced is None:
            return None
        if synced is None:
            raise AclDenied("F2", f"the ACL snapshot {sid[:12]} covers no tool catalog, the "
                                  f"store has one; run `adr acl sync`", sid)
        if head != synced:
            now = "none" if head is None else _short(head)
            raise AclDenied("F2", f"the ACL snapshot {sid[:12]} is for tool snapshot "
                                  f"{synced[:12]}, the tool catalog is at {now}; run "
                                  f"`adr acl sync`", sid)
        try:
            return self._open_catalog(synced)
        except StoreError as e:
            raise AclDenied("F2", f"tool snapshot {synced[:12]} of the ACL snapshot "
                                  f"{sid[:12]} cannot be read ({type(e).__name__}); fix the "
                                  f"tool catalog and run `adr acl sync`", sid) from e

    def _catalog(self) -> ToolCatalog:
        """The call's tool catalog: the one `_check_tools` checked, or without the ACL layer
        the one at `tools/HEAD`."""
        if self._access_now is not None:
            cat = self._catalog_now
        else:
            head = self._tool_head()
            cat = None if head is None else self._open_catalog(head)
        if cat is None:
            raise ToolError(f"{self.store_path}: no tool catalog here (no tools/HEAD); run "
                            f"`adr tools ingest` first")
        if self._pin is not None and self._pin.tools != cat.snapshot_id:
            # the handle's tool snapshot (the ACL was checked against tools/HEAD on entry; a
            # tool of the handle's snapshot that the current ACL does not list is invisible)
            if self._pin.tools is None:
                raise ToolError("the handle names no tool catalog")
            try:
                cat = self._open_catalog(self._pin.tools)
            except StoreError:
                raise handles_mod.unavailable("tools") from None
        self._memo["tools"] = cat.snapshot_id
        return cat

    def tools_index(self, w_name: int, *, weight: float | None = None,
                    lexical_only: bool = False, threads: int = 1) -> ToolIndexInfo:
        """Build or load the tool index of `tools/HEAD` with name weight `w_name` and fusion
        weight `weight` (none for a lexical-only index) and make it the active tool index.
        An operator call: refused with the ACL layer. `threads` as for `index`."""
        args = {"w_name": w_name, "weight": weight, "lexical_only": lexical_only,
                "threads": threads}

        def run():
            if self.acl:
                raise ToolError(INDEX_UNDER_ACL.replace("index is", "tools_index is")
                                .replace("`adr index`", "`adr tools index`"))
            info = self._tools_index_impl(w_name, weight, lexical_only, threads)
            return info, [info.fingerprint], {}

        return self._call("tools_index", args, run)

    def _tools_index_impl(self, w_name, weight, lexical_only, threads) -> ToolIndexInfo:
        if isinstance(w_name, bool) or not isinstance(w_name, int) or w_name < 0:
            raise ToolError(f"w_name must be an integer >= 0, got {w_name!r}")
        if lexical_only and weight is not None:
            raise ToolError("a lexical-only tool index has no fusion; drop --weight")
        if not lexical_only:
            if weight is None:
                raise ToolError("a hybrid tool index needs a tuned fusion weight: pass "
                                "--weight W (from `adr-eval tools-retrieval`), or use "
                                "--lexical-only")
            if isinstance(weight, bool) or not isinstance(weight, int | float) or \
                    not 0.0 <= float(weight) <= 1.0:
                raise ToolError(f"the fusion weight must be between 0 and 1, got {weight!r}")
        cat = self._catalog()
        dense = not lexical_only
        cache = make_embedding_cache(self.emb_cache, threads=threads) if dense else None
        expected = ToolIndex.expected_fingerprint(cat, w_name, cache, dense=dense)
        final = self.tool_index_root / expected
        if (final / "meta.json").is_file():
            idx, source = ToolIndex.load(final, cache), "loaded"
        else:
            idx, source = ToolIndex.build(cat, w_name, cache, dense=dense), "built"
            if idx.fingerprint != expected:
                raise StoreError(f"built tool index fingerprint {idx.fingerprint} differs "
                                 f"from the expected {expected}")
            idx.save(final)
        info = ToolIndexInfo(tool_snapshot=cat.snapshot_id, fingerprint=idx.fingerprint,
                             w_name=w_name, w=None if lexical_only else float(weight),
                             lexical_only=lexical_only, n_tools=len(idx.rows), source=source,
                             path=str(final))
        write_atomic(self.tool_index_root / "active.json",
                     (json.dumps(info.to_dict(), indent=2, sort_keys=True) + "\n").encode())
        self._tool_index = idx if threads == 1 or lexical_only else None
        return info

    _TOOL_ACTIVE_FIELDS = {"tool_snapshot": str, "fingerprint": str, "w_name": int,
                           "lexical_only": bool, "w": float | int | type(None)}

    def _tool_active(self, catalog: ToolCatalog) -> tuple[ToolIndex, dict]:
        """The active tool index (checked: for the catalog's snapshot, its fingerprint)."""
        path = self.tool_index_root / "active.json"
        fix = "run `adr tools index`"
        if self._pin is not None:
            if self._pin.tool_index is None:
                raise ToolError("the handle names no tool index; call without a handle, or "
                                "with the handle of a result that has one")
            active = self._pin.tool_index
        else:
            active = self._tool_active_record(path, fix)
        self._memo["tool_index"] = active
        if active["tool_snapshot"] != catalog.snapshot_id:
            raise ToolError(f"the tool index is for tool snapshot "
                            f"{_short(active['tool_snapshot'])}, the tool catalog is at "
                            f"{_short(catalog.snapshot_id)}; {fix} again")
        if active["lexical_only"] != (active["w"] is None):
            raise ToolError(f"active tool index missing or damaged: {path}: lexical_only "
                            f"{active['lexical_only']} with w {active['w']!r}; {fix}")
        idx = self._tool_index
        if idx is not None and idx.fingerprint == active["fingerprint"]:
            self._check_tool_meta(active, {"fingerprint": idx.fingerprint,
                                           "tool_snapshot": idx.tool_snapshot,
                                           "w_name": idx.w_name,
                                           "dense": idx.dense is not None}, "the loaded index")
        else:
            # active.json against the index's meta.json before any embedder is made, so a
            # damaged record never loads (or downloads) a model
            meta_path = self.tool_index_root / active["fingerprint"] / "meta.json"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    raise TypeError(f"not an object: {type(meta).__name__}")
            except (OSError, ValueError, TypeError, RecursionError) as e:
                raise ToolError(f"active tool index missing or damaged: {meta_path}: "
                                f"{type(e).__name__}: {e}; {fix}") from e
            self._check_tool_meta(active, meta, str(meta_path))
            cache = None if active["lexical_only"] else make_embedding_cache(self.emb_cache)
            try:
                idx = ToolIndex.load(self.tool_index_root / active["fingerprint"], cache)
            except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
                raise ToolError(f"active tool index missing or damaged: {type(e).__name__}: "
                                f"{e}; {fix}") from e
            if idx.fingerprint != active["fingerprint"] or \
                    idx.tool_snapshot != catalog.snapshot_id:
                raise ToolError(f"active tool index missing or damaged: the loaded index "
                                f"{_short(idx.fingerprint)} is not the active one; {fix}")
            self._tool_index = idx
        return idx, active

    def _tool_active_record(self, path: Path, fix: str) -> dict:
        """`tools/index/active.json`, checked."""
        if not path.is_file():
            raise ToolError(f"{self.store_path}: no tool index; run `adr tools index` first")
        try:
            active = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(active, dict):
                raise TypeError(f"not an object: {type(active).__name__}")
            for k, kind in self._TOOL_ACTIVE_FIELDS.items():
                v = active[k]
                if not isinstance(v, kind) or (kind is not bool and isinstance(v, bool)):
                    raise TypeError(f"{k} {_short(repr(v))}")
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
            raise ToolError(f"active tool index missing or damaged: {path}: "
                            f"{type(e).__name__}: {e}; {fix}") from e
        return active

    @staticmethod
    def _check_tool_meta(active: dict, meta: dict, what: str) -> None:
        """ToolError ("damaged") when `active.json` contradicts the index's metadata."""
        want = {"fingerprint": active["fingerprint"], "tool_snapshot": active["tool_snapshot"],
                "w_name": active["w_name"], "dense": not active["lexical_only"]}
        differ = [f"{k} {active_v!r} in active.json, {meta.get(k)!r} in {what}"
                  for k, active_v in want.items() if meta.get(k) != active_v]
        if differ:
            name = "meta.json" if what.endswith("meta.json") else "meta.json (as loaded)"
            raise ToolError(f"active tool index missing or damaged: active.json contradicts "
                            f"the index's {name}: {'; '.join(differ)}; run `adr tools index`")

    def active_tool_index(self) -> ToolIndex:
        """The active tool index, loaded and checked as `search_tools` loads it (not
        logged). An operator call: refused with the ACL layer."""
        if self.acl:
            raise ToolError(OPERATOR_UNDER_ACL.format("active_tool_index"))
        with self._lock:
            head = self._tool_head()
            if head is None:
                raise ToolError(f"{self.store_path}: no tool catalog here (no tools/HEAD); "
                                f"run `adr tools ingest` first")
            try:
                cat = self._open_catalog(head)
            except StoreError as e:
                raise ToolError(str(e)) from e
            return self._tool_active(cat)[0]

    @staticmethod
    def _tool_filters(filters: object) -> list[str] | None:
        """The `source_kind` values of `{"source_kind": [...]}` (sorted, distinct), None for
        no filter; ToolError for anything else."""
        if filters is None:
            return None
        if not isinstance(filters, dict) or set(filters) - {"source_kind"}:
            raise ToolError(f"bad filters: expected {{\"source_kind\": [...]}} with kinds "
                            f"{', '.join(SOURCE_KINDS)}, got {_filters_arg(filters)!r}")
        kinds = filters.get("source_kind")
        if kinds is None:
            return None
        if not isinstance(kinds, list) or not kinds or \
                any(k not in SOURCE_KINDS for k in kinds):
            raise ToolError(f"bad filters: source_kind must be a non-empty list of "
                            f"{', '.join(SOURCE_KINDS)}, got {kinds!r}")
        return sorted(set(kinds))

    @staticmethod
    def _tool_view_lexical(idx: ToolIndex, view: frozenset[str], view_id: str) -> FieldBM25:
        """BM25 over the tools of the caller's view (§6.2), from an LRU of `VIEW_CACHE` by
        (tool index fingerprint, tool view id); the index's own when the view holds every
        indexed tool."""
        if len(view) == len(idx.rows):
            return idx.lexical
        key = (idx.fingerprint, view_id)
        with _VIEW_LOCK:
            if key in _TOOL_VIEW_LEXICAL:
                _TOOL_VIEW_LEXICAL.move_to_end(key)
                return _TOOL_VIEW_LEXICAL[key]
        lex = idx.view_lexical(view)
        with _VIEW_LOCK:
            _TOOL_VIEW_LEXICAL[key] = lex
            _TOOL_VIEW_LEXICAL.move_to_end(key)
            while len(_TOOL_VIEW_LEXICAL) > VIEW_CACHE:
                _TOOL_VIEW_LEXICAL.popitem(last=False)
        return lex

    @staticmethod
    def _tool_fields() -> dict:
        return {"filters": None, "tools_snapshot": None, "tool_index": None,
                "tool_view": None, "tool_error": None}

    def search_tools(self, query: str, top: int = SEARCH_TOP, *,
                     filters: dict | None = None,
                     handle: handles_mod.Handle | dict | None = None) -> SearchToolsResult:
        """The top tools of the active tool index for `query` among the caller's visible
        tools that the filters admit (module docstring). `handle` pins the call."""
        fields = self._tool_fields()

        def run():
            if isinstance(top, bool) or not isinstance(top, int) or not 1 <= top <= CHANNEL_K:
                raise ToolError(f"top must be between 1 and {CHANNEL_K}, got {top!r}")
            _must_be_str(query, "query")
            kinds = self._tool_filters(filters)
            fields["filters"] = {"source_kind": kinds}
            cat = self._catalog()
            fields["tools_snapshot"] = cat.snapshot_id
            idx, active = self._tool_active(cat)
            fields["tool_index"] = idx.fingerprint
            access = self._access_now
            lexical = view = None
            if access is not None:
                fields["tool_view"] = tool_view_id(access.tools)
                view = frozenset(t for t in access.tools if t in idx.rows)
                lexical = self._tool_view_lexical(idx, view, fields["tool_view"])
                lexical = None if lexical is idx.lexical else lexical
            pool = idx.rows.keys() if view is None else view
            admitted = pool if kinds is None else frozenset(
                t for t in pool if idx.rows[t].source_kind in kinds)
            excluded = len(pool) - len(admitted)
            allowed = None if view is None and kinds is None else frozenset(admitted)
            ranked = idx.retrieve(query, active["w"], top, allowed=allowed, lexical=lexical,
                                  exact=access is not None)
            hits = []
            for rank, (tid, score) in enumerate(ranked, start=1):
                r = idx.rows[tid]
                hits.append(ToolHit(rank, tid, r.name, r.summary, r.source_kind,
                                    r.source_uri, score, cat.snapshot_id))
            res = SearchToolsResult(query, top, cat.snapshot_id, idx.fingerprint,
                                    active["lexical_only"], idx.w_name, active["w"], hits,
                                    {"source_kind": kinds}, excluded,
                                    handle=self._result_handle())
            return res, [h.tool_id for h in hits], {}

        return self._call("search_tools", {"query": _filters_arg(query), "top": top,
                                           "filters": _filters_arg(filters)}, run, fields,
                          tool_call=True, handle=handle)

    def load_tool(self, tool_id: str, *,
                  handle: handles_mod.Handle | dict | None = None) -> LoadToolResult:
        """The MCP Tool definition of a visible tool (full id or a unique prefix of at least
        8 characters), its source fields and the tool snapshot (module docstring). `handle`
        pins the call; a tool of the handle's tool snapshot that the current ACL does not
        list is invisible, as one that does not exist."""
        fields = self._tool_fields()

        def run():
            _must_be_str(tool_id, "tool_id")
            cat = self._catalog()
            fields["tools_snapshot"] = cat.snapshot_id
            where = f"tool snapshot {_short(cat.snapshot_id)}"
            everything = cat.ids()
            access = self._access_now
            if access is None:
                visible = everything
            else:
                fields["tool_view"] = tool_view_id(access.tools)
                visible = sorted(access.tools)
                if self._pin is not None and cat.snapshot_id != access.tool_snapshot:
                    visible = sorted(access.tools.intersection(everything))
                everything = sorted(set(everything) | access.tools)
            tid = self._find(tool_id, visible, everything, "tool", where)
            try:
                rec = cat.get(tid)
            except (KeyError, StoreError, OSError, ValueError) as e:
                # an inconsistent store: exactly what a nonexistent id gets; the reason is
                # for the operator's log only
                fields["tool_error"] = f"{type(e).__name__}: {e}"
                try:
                    _resolve(tool_id, [], "tool", where)
                except ToolError as nf:
                    raise ToolError(str(nf)) from None
                raise AssertionError("unreachable") from None
            res = LoadToolResult(rec.tool_id, tool_definition(rec), rec.source_kind,
                                 rec.source_uri, rec.source_version, rec.operation, rec.license,
                                 rec.definition_tokens, cat.snapshot_id,
                                 handle=self._result_handle())
            return res, [rec.tool_id], {}

        return self._call("load_tool", {"tool_id": _filters_arg(tool_id)}, run, fields,
                          tool_call=True, handle=handle)

    # -- typed tables (Phase 3) -------------------------------------------------------

    def _tables(self, fields: dict) -> tuple[str, Manifest]:
        """The tables id and manifest the call reads (logged in `fields`): the handle's, or
        `tables/HEAD` when its manifest is of the call's content snapshot (NO_TABLES
        otherwise: a build not yet promoted, or one of an older snapshot, is never used)."""
        if self._pin is not None:
            tables_id = self._pin.tables
            if tables_id is None:
                raise ToolError(NO_HANDLE_TABLES)
        else:
            tables_id = handles_mod.tables_head(self.store_path, self.snapshot)
            if tables_id is None:
                raise ToolError(NO_TABLES.format(self.snapshot[:12]))
        m = handles_mod.tables_manifest(self.store_path, tables_id)
        if m is None or m.snapshot != self.snapshot:
            if self._pin is not None:  # checked on entry: removed or damaged since
                raise handles_mod.unavailable("tables")
            raise ToolError(NO_TABLES.format(self.snapshot[:12]))
        fields["tables"] = self._memo["tables"] = tables_id
        return tables_id, m

    def _view_db(self, tables_id: str, manifest: Manifest, applicability: object,
                 fields: dict) -> tuple[ViewDB, _Applied]:
        """The database of the rows the call may read: those of the documents of the
        caller's view that the applicability filters admit (logged in `fields`). Built from
        the table overlay, never shared with another view or filter set: an LRU of
        `TABLE_DB_CACHE` per instance by (tables id, caller's view id, filters, admitted
        documents)."""
        logged: dict = {}
        applied = self._apply(applicability, logged)
        fields["applicability_filters"] = logged.get("filters")
        fields["applicability"] = logged.get("applicability")
        admitted = applied.allowed
        key = (tables_id, None if self._access_now is None else self._access_now.view,
               json.dumps(applied.filters.to_dict(), sort_keys=True),
               None if admitted is None else acl_mod.view_id(admitted))
        db = self._table_dbs.get(key)
        if db is not None:
            self._table_dbs.move_to_end(key)
            return db, applied
        db = ViewDB.build(self.store_path, manifest, tables_id, admitted)
        self._table_dbs[key] = db
        while len(self._table_dbs) > TABLE_DB_CACHE:
            self._table_dbs.popitem(last=False)[1].close()
        return db, applied

    @staticmethod
    def _table_fields() -> dict:
        return {"tables": None, "applicability": None, "applicability_filters": None}

    def describe_tables(self, table: str | None = None, *,
                        handle: handles_mod.Handle | dict | None = None) -> DescribeResult:
        """The semantic layer of the tables (`tables.semantic.describe`, generated from the
        contracts of the build): the index of every table, or with `table` that table's
        column descriptions and allowed values. Names no row. `handle` pins the call."""
        fields = {"tables": None}

        def run():
            tables_id, m = self._tables(fields)
            try:
                semantic = describe(list(contracts_of(m, tables_id).values()), table)
            except UnknownTable as e:
                raise ToolError(str(e)) from None
            return DescribeResult(self.snapshot, tables_id, semantic,
                                  handle=self._result_handle()), [], {}

        return self._call("describe_tables", {"table": _filters_arg(table)}, run, fields,
                          handle=handle)

    def query_table(self, table: str, filters: dict | None = None, op: str = "count", *,
                    fields: list[str] | None = None, order: list[str] | None = None,
                    limit: int = QUERY_LIMIT, applicability: Filters | dict | None = None,
                    handle: handles_mod.Handle | dict | None = None) -> QueryResult:
        """One parameterised query (`tables.engine.run_query`) over the rows of the caller's
        view that the applicability filters admit: `count`, `list` (sorted unique ids, at
        most `QUERY_ROW_CAP`), `lookup` (rows with provenance, at most `limit`) or
        `count_by` (groups, at most `QUERY_ROW_CAP`); `truncated` when more were found.
        `handle` pins the call."""
        log = self._table_fields()

        def run():
            tables_id, m = self._tables(log)
            db, applied = self._view_db(tables_id, m, applicability, log)
            try:
                out = run_query(db, table, filters, op, fields=fields, order=order, limit=limit)
            except QueryError as e:
                raise ToolError(str(e)) from None
            ids, groups, truncated = out.ids, out.groups, out.truncated
            if ids is not None and len(ids) > QUERY_ROW_CAP:
                ids, truncated = ids[:QUERY_ROW_CAP], True
            if groups is not None and len(groups) > QUERY_ROW_CAP:
                groups, truncated = groups[:QUERY_ROW_CAP], True
            res = QueryResult(table, op, {} if filters is None else dict(filters),
                              None if fields is None else list(fields),
                              None if order is None else list(order), limit, out.count, ids,
                              out.rows, groups, out.value, truncated, out.never_matches,
                              self.snapshot, tables_id, **self._applied_fields(applied),
                              handle=self._result_handle())
            shown = ids if ids is not None else [r["doc_id"] for r in out.rows or []]
            return res, shown, {}

        args = {"table": _filters_arg(table), "filters": _filters_arg(filters),
                "op": _filters_arg(op), "fields": _filters_arg(fields),
                "order": _filters_arg(order), "limit": _filters_arg(limit),
                "applicability": _filters_arg(applicability)}
        return self._call("query_table", args, run, log, handle=handle)

    def sql(self, statement: str, *, applicability: Filters | dict | None = None,
            handle: handles_mod.Handle | dict | None = None) -> SqlResult:
        """One guarded read-only SELECT statement (`tables.sqlguard.run_sql`) over the rows
        of the caller's view that the applicability filters admit, in a total order, at most
        `SQL_ROW_CAP` rows (`truncated` beyond). A refusal is one of the guard's fixed
        messages. The log carries the statement's SHA-256 and row count, never its text or
        rows. `handle` pins the call."""
        digest = hashlib.sha256(statement.encode("utf-8", "surrogatepass")).hexdigest() \
            if isinstance(statement, str) else None
        log = {**self._table_fields(), "sql_sha256": digest, "sql_rows": None}

        def run():
            tables_id, m = self._tables(log)
            db, applied = self._view_db(tables_id, m, applicability, log)
            try:
                out = run_sql(db, statement)
            except SqlRefused as e:
                raise ToolError(str(e)) from None
            log["sql_rows"] = len(out.rows)
            res = SqlResult(digest, out.columns, out.rows, out.truncated, self.snapshot,
                            tables_id, **self._applied_fields(applied),
                            handle=self._result_handle())
            return res, [], {}

        args = {"statement_sha256": digest, "applicability": _filters_arg(applicability)}
        return self._call("sql", args, run, log, handle=handle)

    @staticmethod
    def _applied_fields(applied: _Applied) -> dict:
        return {"applicability": None if applied.overlay is None else applied.overlay.overlay_id,
                "applicability_filters": applied.filters.to_dict(),
                "excluded_by_filter": applied.excluded}

    # -- knowledge units (Phase 4) -----------------------------------------------------

    def _units(self, fields: dict) -> tu.UnitSet:
        """The unit build the call reads (logged in `fields`): the handle's, or `units/HEAD`
        when its manifest is of the call's content snapshot (NO_UNITS otherwise: a build not
        yet promoted, or one of an older snapshot, is never used; NO_HANDLE_UNITS for a
        handle without units). Never a fallback to HEAD.

        Its index runs on a tuning entry (spec P42): the handle's pinned one (the uniform
        lexical default for a handle saved before Task 12, with a null `unit_index`), or the
        tuning file's entry for the build's corpus when it is pinned for the build or is the
        corpus's default; any other entry is refused (`NOT_PINNED`, fail closed). Below
        `w = 1` the index fuses the stored dense vectors (refused when they are missing). A
        read never writes."""
        if self._pin is not None:
            units_id = self._pin.units
            if units_id is None:
                raise ToolError(NO_HANDLE_UNITS)
        else:
            units_id = self._served().units
            if units_id is None:
                raise ToolError(NO_UNITS.format(self.snapshot[:12]))
        m = handles_mod.units_manifest(self.store_path, units_id)
        if m is None or m.snapshot != self.snapshot:
            if self._pin is not None:  # checked on entry: removed or damaged since
                raise handles_mod.unavailable("units")
            raise ToolError(NO_UNITS.format(self.snapshot[:12]))
        if self._pin is not None:
            tuning = self._pin.unit_tuning or units_index.default_tuning(m.corpus)
            unit_index = self._pin.handle.unit_index
        else:
            try:
                tuning = units_index.load_tuning(m.corpus)
            except (OSError, ValueError) as e:
                raise ToolError(f"{NO_UNIT_TUNING}: {e}") from e
            unit_index = units_index.tuning_id(tuning)
            if units_index.pinned_tuning(self.store_path, units_id, unit_index,
                                         corpus=m.corpus) is None:
                raise ToolError(NOT_PINNED.format(units_id[:12], self.store_path))
        fields["units"] = self._memo["units"] = units_id
        self._memo["unit_index"] = unit_index
        emb = self._unit_embedding() if tuning["w"] < 1 else None
        try:
            return tu.UnitSet.of(self.store_path, units_id, m, tuning, emb)
        except units_index.UnitVectorsMissing as e:
            raise ToolError(f"{e}; {NOT_PINNED.format(units_id[:12], self.store_path)}") \
                from e

    def _unit_embedding(self) -> EmbeddingCache:
        """The embedding cache of a call's unit index; a new one hashes the model file."""
        return make_embedding_cache(self.emb_cache)

    def _unit_scope(self, filters: dict, fields: dict
                    ) -> tuple[_Applied, frozenset[str] | None, frozenset[str] | None,
                               frozenset[str]]:
        """(the filters applied, the caller's view, the documents the filters admit in it,
        the documents whose units the call may return). The view (None without the ACL
        layer: every document) sets the unit index's statistics; the admitted documents
        (None: the whole view) only mask it, before any cut (P41, Phase 2 §6.2)."""
        applied = self._apply(filters, fields)
        view = None if self._access_now is None else frozenset(self._doc_ids())
        admitted = applied.allowed
        allowed = frozenset(self.store.doc_ids()) if admitted is None else admitted
        return applied, view, admitted, allowed

    def _note_hidden(self, units: list[Unit], view: frozenset[str] | None) -> None:
        """Log (never return) the ids of units a request named that the caller cannot see."""
        if self._not_visible is not None and view is not None:
            self._not_visible += [u.unit_id for u in units if u.doc_id not in view]

    @staticmethod
    def _unit_fields() -> dict:
        return {"units": None, "filters": None, "applicability": None}

    def _sense_context(self, context: str | None, us: tu.UnitSet, allowed: frozenset[str]
                       ) -> tuple[str | None, str | None, str | None]:
        """(the ref `context` stands for, the subpart holding it, the document of a context
        unit). A unit id the caller may see stands for where the unit sits
        (`tools_units.context_ref`: a card's provision, a concept's scope, another unit's
        section, chapter or document scope) and its document, with the unit's own subpart; a
        unit id the caller may not see is read as the ref it names, as an absent one is.
        Another context is normalised as a rule id when it is one. Without a visible context
        unit, the subpart comes from a visible rule card in force (the filters applied) of the
        context's section."""
        if context is None:
            return None, None, None
        c = context.strip()
        if m := _UNIT_ID.match(c):
            u = us.units.get(c)
            if u is not None and u.doc_id in allowed:
                return tu.context_ref(u, us.corpus), tu.subpart(u), u.doc_id
            ref = m.group(1)
        else:
            ref = normalise_rule_id(c) or c
        section = tu.section_of(ref)
        unit = next((u for u in us.by_type.get("rule_card", ())
                     if u.doc_id in allowed and tu.section_of(u.canonical_ref) == section),
                    None)
        return ref, None if unit is None else tu.subpart(unit), None

    def _nearest(self, key: str, concepts: list[Unit]) -> list[str]:
        """The `NEAREST` labels of `concepts` closest to the base key `key`. It takes time by the
        length of the term, so `curation.gaps`, which runs lookups again, leaves it out."""
        labels = sorted({x for u in concepts for x in tu.labels(u)})
        return sorted(labels, key=lambda x: (tu.edit_distance(key, base_key(x)), x))[:NEAREST]

    def define(self, term: str, context: str | None = None, *, as_of=None,
               include_superseded: bool = False,
               handle: handles_mod.Handle | dict | None = None) -> DefineResult:
        """Every visible sense of `term` (§7): concepts whose preferred or alternate label
        has its base key, else whose hidden labels hold it, among the units of the
        documents of the caller's view that the filters (`as_of`, `include_superseded`)
        admit; ranked by whether the scope holds `context` (a canonical ref, or a unit id
        standing for where the unit sits: `_sense_context`),
        then narrowest scope, then unit id. No sense: `nearest` holds at most `NEAREST`
        visible labels by edit distance (ties by label). `handle` pins the call."""
        fields = self._unit_fields()

        def run():
            _must_be_str(term, "term")
            _must_be_str(context, "context", optional=True)
            us = self._units(fields)
            applied, _, _, allowed = self._unit_scope(
                {"as_of": as_of, "include_superseded": include_superseded}, fields)
            concepts = [u for u in us.by_type.get("concept", ()) if u.doc_id in allowed]
            key = base_key(term)
            found = [u for u in concepts if key and key in {base_key(x) for x in tu.labels(u)}]
            if not found:
                found = [u for u in concepts if key and key in u.body["hidden_labels"]]
            ref, sub, doc = self._sense_context(context, us, allowed)

            def rank(u: Unit) -> tuple:
                scope = u.body["scope"]
                # a document scope holds every unit of its document
                inside = (doc is not None and scope["kind"] == "document" and u.doc_id == doc) \
                    or (ref is not None and scope_contains(scope["ref"], ref, subpart=sub))
                return (not inside, _KIND_RANK.get(scope["kind"], len(_KIND_RANK)), u.unit_id)

            senses = [Sense(u.unit_id, u.body["pref_label"], dict(u.body["scope"]),
                            u.body["definition"]["text"], u.doc_id,
                            *u.body["definition"]["span"], curated=tu.curated(u))
                      for u in sorted(found, key=rank)]
            nearest = [] if senses else self._nearest(key, concepts)
            res = DefineResult(term, senses, nearest, self.snapshot, us.units_id,
                               applied.filters.to_dict(), handle=self._result_handle())
            return res, [x.unit_id for x in senses], {}

        args = {"term": _filters_arg(term), "context": _filters_arg(context),
                "as_of": _filters_arg(as_of), "include_superseded": include_superseded}
        return self._call("define", args, run, fields, handle=handle)

    def rule_lookup(self, query: str | None = None, *, rule_id: str | None = None,
                    part: str | None = None, as_of=None, include_superseded: bool = False,
                    closure: bool = True, limit: int = 10,
                    handle: handles_mod.Handle | dict | None = None) -> RuleLookupResult:
        """Rule cards (§8, §11.2): ranked for `query` by the unit index, or every card of
        `rule_id` (normalised: "§117.1081(a)(2)", "33 CFR 117.1081 (a)(2)", "117.1081(a)(2)";
        a section id returns every card at or under it, newest version first, then in
        document order), at most `limit` (`truncated` when a rule id matched more). Only
        cards of the documents of the caller's view that the filters admit, and of `part`
        when given, are considered, before any ranking. An unknown, malformed, hidden or
        filtered rule id is `UNKNOWN_RULE`. With `closure`, each card carries its closure
        (one level, in `RELATIONS` order) with the text re-sliced; an entry already shown
        under an earlier card is not repeated. `excluded_by_filter` counts the documents of
        the view (of `part`, when given) that the filters excluded. `handle` pins the
        call."""
        fields = self._unit_fields()

        def run():
            _must_be_str(query, "query", optional=True)
            _must_be_str(rule_id, "rule_id", optional=True)
            _must_be_str(part, "part", optional=True)
            if (query is None) == (rule_id is None):
                raise ToolError("give a query or a rule_id, not both")
            if not isinstance(closure, bool):
                raise ToolError(f"closure must be true or false, got {closure!r}")
            n = _unit_limit(limit)
            prefix = None if part is None else _part_prefix(part)
            us = self._units(fields)
            applied, view, admitted, allowed = self._unit_scope(
                {"as_of": as_of, "include_superseded": include_superseded}, fields)
            cards = us.by_type.get("rule_card", [])
            excluded = applied.excluded
            if prefix is not None:
                in_part = {u.doc_id for u in cards if u.canonical_ref.startswith(prefix + ".")}
                # the count covers the documents of the view the part would otherwise admit
                excluded = len(in_part.intersection(self._doc_ids()) - allowed)
                allowed = allowed & in_part
                admitted = allowed
            truncated = False
            if rule_id is not None:
                rid = normalise_rule_id(rule_id)
                named = [] if rid is None else [u for u in cards if tu.under(u.canonical_ref, rid)]
                self._note_hidden(named, view)
                hits = sorted((u for u in named if u.doc_id in allowed), key=tu.card_order)
                if not hits:
                    raise ToolError(UNKNOWN_RULE)
                truncated, hits = len(hits) > n, hits[:n]
            else:
                hits = [us.units[i] for i, _ in us.index.search(
                    query, types=("rule_card",), view=view, admitted=admitted, k=n)]
            out = self._rule_cards(hits, us, allowed, closure)
            res = RuleLookupResult(query, rule_id, out, self.snapshot, us.units_id,
                                   applied.filters.to_dict(), excluded, truncated,
                                   handle=self._result_handle())
            return res, [c.unit_id for c in out], {}

        args = {"query": _filters_arg(query), "rule_id": _filters_arg(rule_id),
                "part": _filters_arg(part), "as_of": _filters_arg(as_of),
                "include_superseded": include_superseded, "closure": closure,
                "limit": _filters_arg(limit)}
        return self._call("rule_lookup", args, run, fields, handle=handle)

    def _rule_cards(self, hits: list[Unit], us: tu.UnitSet, allowed: frozenset[str],
                    closure: bool) -> list[RuleCard]:
        texts: dict[str, str] = {}

        def text(doc_id: str, start: int, end: int) -> str:
            if doc_id not in texts:
                texts[doc_id] = self.store.text(doc_id)
            return texts[doc_id][start:end]

        shown: set[tuple[str, int, int]] = set()
        out = []
        for u in hits:
            entries = []
            if closure:
                mine = set()
                for e in u.body["closure"]:
                    target = us.units.get(e["unit_id"]) if e["unit_id"] is not None else None
                    if e["doc_id"] not in allowed or (e["unit_id"] is not None and (
                            target is None or target.doc_id not in allowed)):
                        continue  # a hidden target does not exist
                    key = (e["doc_id"], *e["span"])
                    if key in shown:
                        continue
                    mine.add(key)
                    entries.append({"relation": e["relation"], "ref": e["ref"],
                                    "unit_id": e["unit_id"], "doc_id": e["doc_id"],
                                    "start": key[1], "end": key[2], "text": text(*key)})
                shown |= mine
            b = u.body
            out.append(RuleCard(u.unit_id, u.canonical_ref, u.version, u.doc_id, b["modality"],
                                b["text"], *tu.span(u), tu.model_value(b.get("conditions")),
                                [{"id": x} for x in b.get("bindings", [])], entries,
                                tu.curated(u)))
        return out

    def procedure_lookup(self, task: str | None = None, *, id: str | None = None,
                         view: Literal["catalog", "skill", "mermaid", "ir"] = "catalog",
                         as_of=None, limit: int = 5,
                         handle: handles_mod.Handle | dict | None = None
                         ) -> ProcedureLookupResult:
        """Procedures (§9.2): catalog entries (canonical ref, title, `when_to_use`) ranked
        for `task`, at most `limit`; or the procedure `id` (a unit id or canonical ref) as
        its catalog entry, SKILL.md, Mermaid or IR (`view`). Only procedures of the
        documents of the caller's view that the filters admit (`as_of`; superseded ones
        excluded) are considered; an unknown or hidden id is `UNKNOWN_PROCEDURE`. One that a
        decision retired is found by its unit id only, and says so. One level of
        disclosure. `handle` pins the call."""
        fields = self._unit_fields()

        def run():
            _must_be_str(task, "task", optional=True)
            _must_be_str(id, "id", optional=True)
            if view not in PROCEDURE_VIEWS:
                raise ToolError(f"view must be one of {', '.join(PROCEDURE_VIEWS)}, got "
                                f"{_filters_arg(view)!r}")
            if (task is None) == (id is None):
                raise ToolError("give a task or an id, not both")
            if task is not None and view != "catalog":
                raise ToolError(f"view {view} renders one procedure: give its id (from the "
                                f"catalog of a task)")
            n = _unit_limit(limit)
            us = self._units(fields)
            applied, docs, admitted, allowed = self._unit_scope({"as_of": as_of}, fields)
            catalog = rendering = marks = None
            if task is not None:
                catalog = [tu.catalog_entry(us.units[i], rank, score) for rank, (i, score)
                           in enumerate(us.index.search(task, types=("procedure",), view=docs,
                                                        admitted=admitted, k=n), 1)]
                shown = [e["unit_id"] for e in catalog]
            else:
                named = us.units.get(id)
                named = [named] if named is not None and named.type == "procedure" else [
                    u for u in us.by_type.get("procedure", ()) if u.canonical_ref == id]
                self._note_hidden(named, docs)
                unit = next((u for u in named if u.doc_id in allowed), None)
                if unit is None:
                    raise ToolError(UNKNOWN_PROCEDURE)
                if view == "catalog":
                    catalog = [tu.catalog_entry(unit, 1, None)]
                elif view == "skill":
                    rendering = render_skill(unit)
                elif view == "mermaid":
                    rendering = render_mermaid(ProcedureBody.model_validate(unit.body))
                else:
                    rendering = json.loads(json.dumps(unit.body))
                if view != "catalog" and tu.curated(unit):
                    marks = {"curated": True, "status": RETIRED if is_retired(unit) else None}
                shown = [unit.unit_id]
            made = ProcedureLookupResult if marks is None else CuratedProcedureResult
            res = made(task, id, view, catalog, rendering, self.snapshot, us.units_id,
                       applied.filters.to_dict(), handle=self._result_handle(), **(marks or {}))
            return res, shown, {}

        args = {"task": _filters_arg(task), "id": _filters_arg(id), "view": _filters_arg(view),
                "as_of": _filters_arg(as_of), "limit": _filters_arg(limit)}
        return self._call("procedure_lookup", args, run, fields, handle=handle)

    def unit_search(self, query: str, types: list[str] | None = None, *, as_of=None,
                    limit: int = 10,
                    handle: handles_mod.Handle | dict | None = None) -> UnitSearchResult:
        """Units of any type (or of `types`) ranked for `query` by the unit index (§11.1,
        §11.2: no question-type routing), at most `limit`, among the units of the documents
        of the caller's view that the filters admit (`as_of`; superseded ones excluded).
        A hit carries the unit's envelope, its first span, its reader text (at most
        `HIT_TEXT_MAX` characters, `truncated` beyond; never its aids) and, for a table
        record, its pointer. `handle` pins the call."""
        fields = self._unit_fields()

        def run():
            _must_be_str(query, "query")
            wanted = _unit_types(types)
            n = _unit_limit(limit)
            us = self._units(fields)
            applied, docs, admitted, _ = self._unit_scope({"as_of": as_of}, fields)
            ranked = us.index.search(query, types=wanted, view=docs, admitted=admitted, k=n)
            hits = [tu.hit(us.units[i], rank, score, HIT_TEXT_MAX)
                    for rank, (i, score) in enumerate(ranked, 1)]
            res = UnitSearchResult(query, list(us.types if wanted is None else wanted), hits,
                                   self.snapshot, us.units_id, applied.filters.to_dict(),
                                   handle=self._result_handle())
            return res, [h["unit_id"] for h in hits], {}

        args = {"query": _filters_arg(query), "types": _filters_arg(types),
                "as_of": _filters_arg(as_of), "limit": _filters_arg(limit)}
        return self._call("unit_search", args, run, fields, handle=handle)

    def _enforcement(self, bindings_id: str, units_id: str):
        """The loaded bindings context (`gate.server.load_enforcement`, which verifies every
        binding), cached by store, bindings id and units id (bindings sets are write-once)."""
        from adr_store.gate.server import load_enforcement

        key = (str(self.store_path.resolve()), bindings_id, units_id)
        with _VIEW_LOCK:
            if key in _ENFORCEMENT:
                _ENFORCEMENT.move_to_end(key)
                return _ENFORCEMENT[key]
        enf = load_enforcement(self.store_path, bindings_id)
        with _VIEW_LOCK:
            _ENFORCEMENT[key] = enf
            while len(_ENFORCEMENT) > ENFORCEMENT_CACHE:
                _ENFORCEMENT.popitem(last=False)
        return enf

    def check_rules(self, intent: dict, facts: dict | None = None, *, as_of: str | None = None,
                    handle: handles_mod.Handle | dict | None = None) -> CheckRulesResult:
        """The gate's decision (§12.6, `decide.judge`, the function the gate process runs) on
        an intended call `intent` = `{tool, args}` with the caller's `facts` (§12.7, N12):
        `{name: {value, source}}` or bare values (normalised to `{value, source: "caller"}`).
        For `deny_request` the args carry `requested_open_at`, `rule_id` and `reason`, as the
        gated tool does; every gated call names its `section` and `draw`. `as_of` (an ISO
        date or datetime; default the version not superseded) picks the 33 CFR 117 version in
        force. It executes nothing and issues no token. The bindings are `bindings/HEAD`'s
        (NO_BINDINGS when there is none for the snapshot the call reads; refused when they
        were built against other units than the call reads, or bind a rule to a retired card);
        bindings that do not load, or
        anything the decision fails closed on, give a deny under `adr.gate.fail-closed@1`.
        Enforcement ignores visibility: the rule ids and versions are given whatever the
        caller can see, and a rule's text only when its source document is visible (P5).
        Logged as a read, with the SHA-256 of the facts and never the facts. `handle` pins
        the call's snapshot and units."""
        from adr_store.bindings import decide as dm
        from adr_store.bindings.manifest import BINDINGS_DIR, RetiredRuleError

        fields = {**self._unit_fields(), "bindings": None}

        def run():
            us = self._units(fields)
            try:
                bindings_id = (self.store_path / BINDINGS_DIR / "HEAD").read_text(
                    encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                raise ToolError(NO_BINDINGS.format(self.snapshot[:12])) from None
            fields["bindings"] = bindings_id
            try:
                enf = self._enforcement(bindings_id, us.units_id)
            except RetiredRuleError:
                raise ToolError(BINDINGS_RETIRED.format(bindings_id[:12])) from None
            except Exception as e:  # noqa: BLE001 - bindings that do not load deny (P15)
                enf, d = None, dm.fail_closed(f"the bindings do not load: {type(e).__name__}")
            if enf is not None:
                if enf.snapshot != self.snapshot:
                    raise ToolError(NO_BINDINGS.format(self.snapshot[:12]))
                if enf.units_id != us.units_id:
                    raise ToolError(BINDINGS_UNITS.format(bindings_id[:12], enf.units_id[:12],
                                                          us.units_id[:12]))
                if isinstance(intent, dict) and set(intent) == {"tool", "args"}:
                    d = dm.judge(enf, intent["tool"], intent["args"], _caller_facts(facts),
                                 as_of)
                else:
                    d = dm.fail_closed("malformed intent: give {tool, args}")
            a = self._access_now
            text: dict[str, str | None] = {}
            for rule_id, _ in d.rule_ids:
                if rule_id in dm.SYSTEM_TEXT:
                    text[rule_id] = dm.SYSTEM_TEXT[rule_id]
                    continue
                doc = d.sources.get(rule_id)
                seen = a is None or doc in a.docs
                text[rule_id] = enf.texts.get((rule_id, doc)) if seen and enf else None
            res = CheckRulesResult(d.outcome, [list(r) for r in d.rule_ids], text,
                                   list(d.deciding_sections), list(d.missing_facts),
                                   d.next_allowed, d.evaluated_outcome, bindings_id,
                                   self.snapshot, us.units_id,
                                   handle=self._result_handle())
            return res, [], {"decision": d.outcome,
                             "rule_ids": [list(r) for r in d.rule_ids],
                             "fail_closed": d.fail_closed}

        args = {"intent": _filters_arg(intent), "facts_sha256": _facts_sha256(facts),
                "as_of": _filters_arg(as_of)}
        return self._call("check_rules", args, run, fields, handle=handle)

    # -- what an agent may write (Phase 6) ---------------------------------------------

    def report_gap(self, question: str, tried: list[str] | None = None) -> Acknowledged:
        """Record for the store's stewards that the caller could not find enough about `question`,
        with what they `tried` (Phase 6 spec §6.2). Nothing that is served changes. The limits are
        those of `curation.agent`."""
        def write(agent, caller, now):
            agent.report(self.store_path, caller, question, tried, now)
            return Acknowledged(True), []

        return self._write_call("report_gap", (question, tried), write)

    def kb_propose(self, kind: Literal["add_alias", "add_unit"], target: dict, change: dict,
                   evidence: list[dict], reason: str | None = None) -> Proposed:
        """Propose an alias of a concept (`target` {unit_id}, `change` {label}) or a unit that
        quotes one document ({doc_id}, {type, title, body}) as the caller, for a steward to decide
        on (Phase 6 spec §7). `evidence` is quotes {doc_id, start, end, quote}. Nothing that is
        served changes. A target or a quoted document that the caller cannot see is refused in the
        words for one that does not exist. The limits are those of `curation.agent`."""
        def write(agent, caller, now):
            pid = agent.offer(self.store_path, caller, kind, target, change, evidence, reason, now)
            return Proposed(pid), [pid]

        return self._write_call("kb_propose", (kind, target, change, evidence, reason), write)

    def _write_call(self, tool: str, given: tuple, write: Callable):
        """Run `write` for the caller as the call resolved them, on a store that serves units. The
        log line has the length of the text `given`, and not the text (`Unquoted`)."""
        from adr_store.curation import agent  # it imports this module
        from adr_store.curation.audit import Caller

        fields, length = {"units": None}, agent.characters(*given)

        def run():
            try:
                access = self._access_now
                if access is None:
                    raise ToolError(NO_WRITER)
                agent.check_length(length)
                fields["units"] = self._whole_units()
                caller = Caller(self.caller, access.docs, False, self.snapshot)
                return *write(agent, caller, datetime.now(UTC)), {}
            except AclDenied as e:
                raise AccessDenied(e.code, str(e)) from e
            except agent.CurationError as e:
                raise Unquoted(str(e), agent.logged(e)) from e

        return self._call(tool, {"characters": length}, run, fields)

    def _whole_units(self) -> str:
        """The units in use, for a call that searches nothing: refused as by `_units` when there
        are none or a file is damaged, but with no index, and so without a model or a tuning."""
        units_id = self._served().units
        m = None if units_id is None else handles_mod.units_manifest(self.store_path, units_id)
        if m is None or m.snapshot != self.snapshot:
            raise ToolError(NO_UNITS.format(self.snapshot[:12]))
        load_units_manifest(self.store_path, units_id)      # reads each file against its hash
        return units_id

    # -- the statement graph (Phase 5) -------------------------------------------------

    @staticmethod
    def _graph_fields() -> dict:
        return {"graph": None, "filters": None, "applicability": None}

    def _graph_id(self, fields: dict) -> str:
        """The id of the graph the call reads (logged in `fields`): the handle's, or
        `graph/HEAD` when it is of the call's content snapshot and the store's units (never a
        fallback to HEAD). Resolved first, before any argument is checked, so every line
        written after it (an answer or any later refusal) names the graph (S2)."""
        if "graph" in self._memo:
            return self._memo["graph"]
        if self._pin is not None:
            graph_id = self._pin.graph
            if graph_id is None:
                raise ToolError(tg.NO_HANDLE_GRAPH)
        else:
            graph_id = handles_mod.graph_head(self.store_path, self.snapshot, self._served())
            if graph_id is None:
                raise ToolError(tg.NO_GRAPH.format(self.snapshot[:12]))
        fields["graph"] = self._memo["graph"] = graph_id
        return graph_id

    def _graph_scope(self, fields: dict, as_of: object, include_superseded: object,
                     known_at: object) -> tg.Scope:
        """The graph the call reads (`_graph_id`), loaded; the filters applied, then the
        caller's view of it at build `known_at`."""
        graph_id = self._graph_id(fields)
        try:
            g = graph_view.load(self.store_path, graph_id)
        except GraphError as e:
            if self._pin is not None:  # checked on entry: removed or damaged since
                raise handles_mod.unavailable("graph") from e
            raise ToolError(f"{tg.NO_GRAPH.format(self.snapshot[:12])} ({e})") from e
        seq = g.manifest.seq
        k = tg.known_at_arg(known_at, seq)
        applied, view, admitted, _ = self._unit_scope(
            {"as_of": as_of, "include_superseded": include_superseded}, fields)
        f = applied.filters
        gv = graph_view.visible(g, admitted, as_of=f.as_of,
                                include_superseded=f.include_superseded,
                                known_at=None if k == seq else k)
        return tg.Scope(g, gv, view, k, f.to_dict(), admitted, applied)

    def _graph_args(self, args: dict, as_of, include_superseded, known_at) -> dict:
        return {k: _filters_arg(v) for k, v in args.items()} | {
            "as_of": _filters_arg(as_of), "include_superseded": include_superseded,
            "known_at": _filters_arg(known_at)}

    def graph_find(self, text: str, kinds: list[str] | None = None, *, limit: int | None = None,
                   as_of=None, include_superseded: bool = False, known_at: int | None = None,
                   handle: handles_mod.Handle | dict | None = None) -> GraphFindResult:
        """The visible nodes `text` names (`tools_graph.find`): exact label, then lexicon key,
        then alias (a concept's alternate label, a rule id, a Phase 3 entity key); by match
        type, degree in the view, id; at most `limit` (1 to `FIND_LIMIT`, its default).
        `handle` pins the call."""
        fields = self._graph_fields()

        def run():
            self._graph_id(fields)
            _must_be_str(text, "text")
            wanted = tg.kinds_arg(kinds)
            size = tg.limit_arg(limit, tg.FIND_LIMIT)
            sc = self._graph_scope(fields, as_of, include_superseded, known_at)
            found, truncated, hidden = tg.find(sc, text, wanted, size)
            if self._not_visible is not None:
                self._not_visible += hidden
            res = GraphFindResult(text, None if wanted is None else list(wanted),
                                  [tg.node_out(n) for n, _ in found], [m for _, m in found],
                                  truncated, self.snapshot, sc.graph_id, sc.filters,
                                  sc.known_at, handle=self._result_handle(), limit=size)
            return res, [n.node_id for n, _ in found], {}

        args = self._graph_args({"text": text, "kinds": kinds, "limit": limit}, as_of,
                                include_superseded, known_at)
        return self._call("graph_find", args, run, fields, handle=handle)

    def graph_neighbors(self, node: str, predicates: list[str] | None = None, *,
                        direction: Literal["out", "in", "both"] = "out", history: bool = False,
                        cursor: str | None = None, limit: int | None = None, as_of=None,
                        include_superseded: bool = False, known_at: int | None = None,
                        handle: handles_mod.Handle | dict | None = None) -> NeighborsResult:
        """One hop from a visible node (`tools_graph.neighbor_edges`): its edges of
        `predicates` (None: any) in `direction`, with the invalidated ones when `history`; a
        page of `limit` edges (1 to `NEIGHBOR_PAGE`, its default) at `cursor`, an offset in
        that order that holds across limits. `handle` pins the call."""
        fields = self._graph_fields()

        def run():
            self._graph_id(fields)
            if direction not in tg.DIRECTIONS:
                raise ToolError(f"direction must be one of {', '.join(tg.DIRECTIONS)}, got "
                                f"{_filters_arg(direction)!r}")
            if not isinstance(history, bool):
                raise ToolError(f"history must be true or false, got {history!r}")
            preds = tg.predicates_arg(predicates, inverse=False, optional=True)
            offset = tg.cursor_arg(cursor)
            size = tg.limit_arg(limit, tg.NEIGHBOR_PAGE)
            sc = self._graph_scope(fields, as_of, include_superseded, known_at)
            center = sc.require(node, self._not_visible)
            every = tg.neighbor_edges(sc.view, center.node_id, preds, direction, history)
            edges, nxt = tg.page(every, offset, size)
            others = sorted({e.dst if e.src == center.node_id else e.src for e in edges})
            res = NeighborsResult(tg.node_out(center), None if preds is None else list(preds),
                                  direction, history, [tg.edge_out(e) for e in edges],
                                  [tg.node_out(sc.view.nodes[i]) for i in others],
                                  self.snapshot, sc.graph_id, sc.filters, sc.known_at,
                                  cursor=cursor, next_cursor=nxt,
                                  handle=self._result_handle(), limit=size, total=len(every))
            return res, [e.edge_id for e in edges], {}

        args = self._graph_args({"node": node, "predicates": predicates,
                                 "direction": direction, "history": history,
                                 "cursor": cursor, "limit": limit}, as_of, include_superseded,
                                known_at)
        return self._call("graph_neighbors", args, run, fields, handle=handle)

    def graph_paths(self, start: str, predicates: list[str], *, end: str | None = None,
                    max_hops: int = 3, cursor: str | None = None, limit: int | None = None,
                    as_of=None, include_superseded: bool = False, known_at: int | None = None,
                    handle: handles_mod.Handle | dict | None = None) -> PathsResult:
        """Typed walks from a visible node: without `end`, the nodes reached by following
        `predicates` in order, one witness path each (`tools_graph.typed_walk`); with `end`,
        every simple path of at most `max_hops` hops over `predicates`
        (`tools_graph.all_paths`). `^name` follows `name` backwards. A page of `limit` paths
        (1 to `PATH_PAGE`, its default) at `cursor`, an offset in that order that holds across
        limits. `handle` pins the call."""
        fields = self._graph_fields()

        def run():
            self._graph_id(fields)
            if isinstance(max_hops, bool) or not isinstance(max_hops, int) or \
                    not 1 <= max_hops <= tg.MAX_HOPS:
                raise ToolError(f"max_hops must be from 1 to {tg.MAX_HOPS}, got "
                                f"{_filters_arg(max_hops)!r}")
            preds = tg.predicates_arg(predicates, inverse=True)
            if end is None and len(preds) > max_hops:
                raise ToolError(f"predicates: a walk without an end follows one predicate per "
                                f"hop, at most max_hops ({max_hops}); got {len(preds)}")
            offset = tg.cursor_arg(cursor)
            size = tg.limit_arg(limit, tg.PATH_PAGE)
            sc = self._graph_scope(fields, as_of, include_superseded, known_at)
            first = sc.require(start, self._not_visible).node_id
            if end is None:
                found = [p for _, p in tg.typed_walk(sc.view, first, preds)]
            else:
                last = sc.require(end, self._not_visible).node_id
                found = tg.all_paths(sc.view, first, last, preds, max_hops)
            shown, nxt = tg.page(found, offset, size)
            ids = sorted({first} | {x for p in shown for x, _ in p}) if shown else []
            res = PathsResult(first, end, list(preds), max_hops,
                              [tg.path_out(first, p) for p in shown],
                              [tg.node_out(sc.view.nodes[i]) for i in ids], self.snapshot,
                              sc.graph_id, sc.filters, sc.known_at, cursor=cursor,
                              next_cursor=nxt, handle=self._result_handle(), limit=size,
                              total=len(found))
            return res, ids, {}

        args = self._graph_args({"start": start, "predicates": predicates, "end": end,
                                 "max_hops": max_hops, "cursor": cursor, "limit": limit}, as_of,
                                include_superseded, known_at)
        return self._call("graph_paths", args, run, fields, handle=handle)

    def related(self, node: str | None = None, *, text: str | None = None, k: int = 10,
                as_of=None, include_superseded: bool = False, known_at: int | None = None,
                handle: handles_mod.Handle | dict | None = None) -> RelatedResult:
        """The top `k` (at most `RELATED_MAX`) visible section and unit nodes by Personalized
        PageRank (`graph.ppr`, `config/graph/ppr.json`) from `node`, or from the seeds of
        `text` (`tools_graph.text_seeds`, as `p5-ppr` seeds): the visible nodes whose labels
        occur in it, longest match first (`w_lex`), and the section nodes of the top `k_seed`
        hits of `search(text)` (`w_dense` times the max-normalised score). `handle` pins the
        call."""
        fields = self._graph_fields()

        def run():
            self._graph_id(fields)
            if (node is None) == (text is None):
                raise ToolError("give a node or a text, not both")
            _must_be_str(text, "text", optional=True)
            if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= tg.RELATED_MAX:
                raise ToolError(f"k must be between 1 and {tg.RELATED_MAX}, got "
                                f"{_filters_arg(k)!r}")
            try:
                cfg = load_ppr_config()
            except ValueError as e:
                raise ToolError(f"the PPR configuration cannot be read: {e}") from e
            sc = self._graph_scope(fields, as_of, include_superseded, known_at)
            extra = {}
            if node is not None:
                seeds = {sc.require(node, self._not_visible).node_id: 1.0}
            else:
                hits, extra = self._seed_chunks(text, cfg.k_seed, sc.applied)
                seeds, candidates = tg.text_seeds(sc.graph, sc.view, text, hits,
                                                  w_lex=cfg.w_lex, w_dense=cfg.w_dense)
                if self._not_visible is not None:
                    self._not_visible += sc.hidden(candidates)
            ranked = [(i, s) for i, s in ppr(sc.view, seeds, damping=cfg.damping,
                                             weights=cfg.all_weights(),
                                             default_weight=cfg.default_weight)
                      if sc.view.nodes[i].kind in tg.RELATED_KINDS][:k]
            res = RelatedResult(node, text, k,
                                [{"node_id": i, "weight": w} for i, w in sorted(seeds.items())],
                                [tg.node_out(sc.view.nodes[i]) for i, _ in ranked],
                                [s for _, s in ranked], cfg.damping, self.snapshot,
                                sc.graph_id, sc.filters, sc.known_at,
                                handle=self._result_handle())
            return res, [i for i, _ in ranked], extra

        args = self._graph_args({"node": node, "text": text, "k": k}, as_of,
                                include_superseded, known_at)
        return self._call("related", args, run, fields, handle=handle)

    def _tree_scope(self, fields: dict, as_of: object, include_superseded: object
                    ) -> tuple[tg.Scope, list]:
        """The call's graph scope at the current build and the caller's facet checks
        (`facets.view_facets`: values and coherence on the view's documents only)."""
        sc = self._graph_scope(fields, as_of, include_superseded, None)
        return sc, facets_mod.view_facets(self.store_path, sc.graph, sc.view)

    def browse(self, path: str = "/", *, page: int = 1, as_of=None,
               include_superseded: bool = False,
               handle: handles_mod.Handle | dict | None = None) -> BrowseResult:
        """One page of the caller's navigation tree (`graph.tree`): the index page `page` of
        the directory at `path` ("/" the root; "…/index-N.md" names a page), a leaf's `read`
        handle with the text of that range (`text`, FR3), or the place of a document or section
        node id. A hidden or absent node is
        `UNKNOWN_NODE`, a path the caller's tree lacks `tree.UNKNOWN_PATH`. `handle` pins the
        call."""
        fields = self._graph_fields()

        def run():
            self._graph_id(fields)
            sc, facets = self._tree_scope(fields, as_of, include_superseded)
            if isinstance(path, str) and path.split(":", 1)[0] in ("document", "section") \
                    and not path.startswith("/"):
                sc.require(path, self._not_visible)
            try:
                p = tree_mod.browse_page(sc.view, facets, path, page,
                                         store_path=self.store_path)
            except tree_mod.TreeError as e:
                raise ToolError(str(e)) from e
            text = None
            if p.kind == "leaf" and p.read is not None:     # the leaf's section (FR3)
                whole = self.store.text(p.read["doc_id"])
                end = p.read.get("end")
                text = whole[p.read.get("start") or 0:len(whole) if end is None else end]
            res = BrowseResult(p.path, p.kind, p.title, p.page, p.pages, p.text, p.children,
                               p.node_id, p.read, self.snapshot, sc.graph_id, sc.filters,
                               sc.known_at, handle=self._result_handle(), text=text)
            return res, [p.path + c["name"] for c in p.children] or [p.path], {}

        args = self._graph_args({"path": path, "page": page}, as_of, include_superseded, None)
        return self._call("browse", args, run, fields, handle=handle)

    def tree_view(self, *, as_of=None, include_superseded: bool = False,
                  handle: handles_mod.Handle | dict | None = None) -> tree_mod.TreeView:
        """Operator call (not served over MCP; `adr graph export-tree | lint | facets` and the
        probes): the caller's view of the graph, their facet checks and the titles of the
        documents the view hides (`tree.hidden_titles`, for lint), to export, lint or report
        exactly the tree `browse` serves that caller. Logged as `tree_view`."""
        fields = self._graph_fields()

        def run():
            self._graph_id(fields)
            sc, facets = self._tree_scope(fields, as_of, include_superseded)
            res = tree_mod.TreeView(sc.graph_id, self.snapshot, sc.view, facets,
                                    tree_mod.hidden_titles(sc.graph, sc.view), sc.filters,
                                    self._result_handle(), self.store_path)
            return res, [], {}

        args = self._graph_args({}, as_of, include_superseded, None)
        return self._call("tree_view", args, run, fields, handle=handle)

    def _seed_chunks(self, text: str, k: int, applied: _Applied
                     ) -> tuple[list[tuple[str, int, int, float]], dict]:
        """The top `k` hits of `search(text, top=k)` under the call's filters (`applied`, in
        the caller's view), its dedup on as `search` has it by default (on when a dedup
        overlay exists for the index's chunks: one slot per admitted cluster component, its
        canonical member), as (doc id, start, end, score) each; and the log fields naming the
        index and the dedup overlay. The ranking `p2-default` gives, so `related(text=)` seeds
        as the `p5-ppr` harness system does (spec §7)."""
        idx, active = self._active_index()
        k = min(k, RERANK_TOP if active["rerank"] else CHANNEL_K)
        exact = self._access_now is not None
        lexical = None
        if self._access_now is not None:
            lexical = self._view_lexical(idx, self._access_now)
            lexical = None if lexical is idx.lexical else lexical
        dd, _ = self._dedup_state(idx)
        if dd is None:
            slots = [(cid, score) for cid, score in idx.retrieve(
                text, fusion="linear", w=active["w"], top=k, allowed_docs=applied.allowed,
                lexical=lexical, exact=exact)]
        else:
            collapsed, _ = self._collapsed(idx, active, text, k, applied, dd, lexical, exact)
            slots = [(s.chunk_id, s.score) for s in collapsed]
        hits = [(idx.chunks[cid].doc_id, idx.chunks[cid].char_start, idx.chunks[cid].char_end,
                 float(score)) for cid, score in slots]
        return hits, {"index": idx.fingerprint, "dedup": None if dd is None else dd.overlay_id}
