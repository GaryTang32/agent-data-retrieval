# Phase 6B: Export and Import — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `adr export` writes a store to DuckLake, Iceberg, PostgreSQL or Neo4j, as one user's view or
in full, and `adr import` turns a full export back into the same store, byte for byte.

**Architecture:** A new package `adr_store/exchange/` turns a store into rows of one fixed set of
tables (format 1.0) and rows back into files. Scope is applied to rows before a backend sees them. Each
backend only writes and reads rows. Criteria are measured by `adr_eval` probes that read the targets with
their own query languages.

**Tech Stack:** Python 3.12/3.13, pydantic 2.14.3, pyarrow 26.0.1; optional extra `export`:
`duckdb==2.0.1`, `pyiceberg==0.12.0` (with SQLAlchemy for its SQLite catalog), `psycopg[binary]==3.3.11`,
`neo4j==6.4.1`. Servers for tests: PostgreSQL 16, Neo4j 2026.11.0 community.

**Spec:** `docs/superpowers/specs/2026-12-31-phase6b-export-design.md` (approved 2026-12-31, rulings
P1–P21). Section numbers (§), rulings (P) and criteria (E, A, D, W, R, T) refer to it. Read it first.

## Global Constraints

- **No model call.** No task builds a model client.
- **Nothing changes for a store that is not exported** (R1): no id, byte, tool result, MCP schema or prompt. Stored records stay `format_version` "0.1".
- The core install, `adr mcp` and `import adr_store.cli` never import `duckdb`, `pyiceberg`, `psycopg` or `neo4j`: each is imported inside its backend's functions. A missing one gives the message `install it with: pip install 'adr-eval[export]'`.
- No default scope; no MCP tool; nothing existing is ever overwritten; no password in an argument, message, log or export.
- **Never weaken a refusal to make a round trip pass.** The import trusts no value because the export says so.
- Hidden equals nonexistent: a refusal about something hidden has the words of the refusal for something absent.
- **Real stores (`.cache/store-p2/*`) are read-only in every task.** No decision, sync, log line or HEAD change there. Measurements that write use copies in the scratch directory. The assistant never decides on a proposal of a real store.
- Research and bench exports, rows, ids, titles and text stay in the scratch directory. Committed results hold totals only for them. Gov ids and text are allowed.
- Never edit pinned manifests or committed results. No tuning, tool, prompt or parser change.
- Tests never write the repo's `.cache/`, `data/`, `runs/` or `golden/`, and need no network: they `LOAD` a DuckLake extension that is already installed. PostgreSQL tests listen on a private socket only, Neo4j on 127.0.0.1 only.
- Never use `uv run`; do not change the project's `.venv`. Work in `$SCRATCH/venv6b-312` and `$SCRATCH/venv6b-313` (`pip install -e '.[dev,mcp,graph,export]'`). `ruff check .` and the tests of the touched area pass after every task on both; the full suite runs in CI.
- Tests added to CI take at most 3 minutes in total. Scripts for checks take about a minute; longer runs go to the background, at most 4 processes at once.
- Bars are §9's, fixed. Seed `SEED6B = 20261231`.
- Implementers commit and do not push. Every commit message ends with exactly:
  `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>` and
  `Claude-Session: https://claude.ai/code/session_01FPENEwNFvvjxureW6YKNDV`.

## Plan rulings

| # | Ruling | Why | Cost if wrong |
|---|---|---|---|
| M1 | DuckLake and Iceberg are written in place, `complete` last; the import maps old paths to where the copy is now | Both store full paths; a rename or a move breaks them (tried 2026-12-31) | A killed export leaves a directory to delete |
| M2 | `pages` is for the owner only and not in views | A caller's page is chosen and cut by code that a row rule cannot repeat. All that a page says is also in nodes, edges and units | A reader builds pages from those |
| M3 | Whole-store values of a unit (`tables_id`, `pointer.tables_id`, `hashes.meta`, `lineage.curated_by`, `cache_key_sha256`), whether its cross-references were resolved, and its search aids go to the owner's table `unit_private` | So a view and a PostgreSQL reader get the same row, and A2 needs no exception for blanked values. `units.curated` (yes or no) stays for readers, as the tools show it | One more table for the owner |
| M4 | The place in a stored list or file goes to the owner's table `positions`, only where sorting does not give it back (`table_rows`, `unit_links`) | A gap in the numbers would tell a reader that something is hidden | None known |
| M5 | A `rest` value that holds the id of another document or unit is an error of the exporter, unless that id stands in the row's own document (its text, uri or bytes), which the reader has anyway. Anything in the form of an id counts, whether or not the store has it | It enforces §6.1's rule by code for unit types that come later, and a view must not tell whether a quoted document exists | An export stops until the reference has a table |
| M6 | `exchange_id` is made from sorted digests of single rows | Each system returns rows in its own order | None known |
| M7 | A repair is not "stuck" while the store is too damaged to say whether its finding exists | `View.shows` answers "not visible" to damage today; that must not open a way to withdraw | The steward repairs the store first |

## Review Focus

1. **A hostile export:** `store_files.path` that is absolute, has `..`, is a link, or names a file twice; a `unit_id` or `table` with a path in it. Expected: refused, nothing written outside the staging directory. Task 2.
2. **Awkward text:** U+0000 beside a real U+FFFD, `""` against null, `\r\n`, U+2028, characters beyond U+FFFF, `1.0` against `1`, a 64-bit integer. Expected: equal after the round trip in all four. Tasks 2 and 4–6 (the shared set).
3. **A small store:** a folder that was only ingested and synced, with no units, tables, graph or index; a table with no rows. Expected: exports and imports; the message lists only the commands that apply. Tasks 2 and 4.
4. **A target name with quotes, spaces or SQL in it,** and a directory path with a quote. Expected: used as a name or refused, never run. Tasks 4–6.
5. **A store whose move was stopped half-way (`curation` journal), or that moves during the export.** Expected: the first is refused with the command that settles it; the second starts over once, then stops. Task 4.

---

## File structure

| File | Responsibility | Task |
|---|---|---|
| `src/adr_store/curation/view.py`, `decide.py`, `cli_curation.py` (changed) | Stuck repairs | 1 |
| `src/adr_store/exchange/model.py` | Columns, tables, keys, row rules, version, digests, schema | 2 |
| `src/adr_store/exchange/layout.py` | Which files a full export has; allowed `store_files` | 2 |
| `src/adr_store/exchange/rows.py` | Store → rows | 2 |
| `src/adr_store/exchange/rebuild.py` | Rows → files in staging, with every check | 2 |
| `src/adr_store/exchange/scope.py` | View rows; refusals on scope and access | 3 |
| `src/adr_store/exchange/backend.py` | Writer and reader protocols, registry | 4 |
| `src/adr_store/exchange/{ducklake,iceberg}.py` | Two backends | 4 |
| `src/adr_store/exchange/run.py`, `src/adr_store/cli_exchange.py` | `export_store`, `import_store`, commands | 4 |
| `src/adr_store/exchange/postgres.py` | Backend and row rules | 5 |
| `src/adr_store/exchange/neo4j.py` | Backend | 6 |
| `src/adr_store/schema/exchange-1.0.schema.json` | Generated schema | 2 |
| `src/adr_eval/phase6b.py`, `src/adr_eval/probes/exchange*.py` | Criteria | 7 |
| `tests/exchange/` | `fixtures.py`, `backend_suite.py`, one test file per module | 2–7 |

## The tables

`rule` says who sees a row in a PostgreSQL full export, and what a view keeps: `all`; `doc` (its
`doc_id` is visible); `docs` (every document it names is visible); `node` (at least one part is
visible); `edge` (all its source documents and both end nodes are visible); `owner` (never in a view).

| Table | Key | Rule |
|---|---|---|
| `export` | `format_version` | all |
| `identity` | `exchange_id` | owner (a view holds `exchange_id` only) |
| `documents` | `doc_id` | doc |
| `elements` | `element_id` | doc |
| `validity` | `doc_id` | doc |
| `access` | `doc_id`, `principal` | held: doc, and the reader holds the principal |
| `members` | `user`, `principal` | owner |
| `table_rows` | `table`, `row_id` (SHA-256 of the stored line) | doc |
| `value_sources` | `table`, `row_id`, `column`, `item` (0 for a single value) | doc |
| `units` | `unit_id` | doc |
| `unit_sources` | `unit_id`, `item` | doc |
| `unit_links` | `link_id` (SHA-256 of from, relation, ref, to, span, count of equal ones before it) | docs (`from_doc`, `to_doc`) |
| `unit_private`, `validity_private` | `unit_id`; `doc_id` | owner |
| `nodes` | `node_id` | node |
| `node_parts`, `node_sources` | `node_id`, `doc_id`(, `item`) | doc |
| `edges` | `edge_id`, `recorded_from` | edge |
| `edge_sources` | `edge_id`, `recorded_from`, `item` | edge |
| `pages`, `names`, `duplicates`, `proposals`, `decision_log`, `gaps`, `positions`, `store_files` | natural key; `decision_log` and `gaps` by line number, `store_files` by `path` | owner |
| `base_` + `validity`, `units`, `unit_sources`, `unit_links`, `unit_private`, `nodes`, `node_parts`, `node_sources`, `edges`, `edge_sources`, `pages`, `names`, `positions` | as above | owner |

`unit_links.relation` is one of `supersedes`, `superseded_by`, `closure:<relation>`, `cross_ref`,
`defined_term`, `broader`, `narrower`. A cross-reference's own words stay in the unit's `rest`; only its
target goes to `unit_links`. An edge's file follows from its data: `recorded_to` set → history; one
source document → that document's shard; more → the cross shard of the sorted documents' hash. The
manifest's hashes prove it.

---

### Task 1: Every approved repair can be withdrawn (§5, W1)

**Files:** Modify `src/adr_store/curation/view.py`, `src/adr_store/curation/decide.py`, `src/adr_store/cli_curation.py`, `README.md` (the `curate` commands). Test: `tests/store/test_curation_proposals.py`, `tests/store/test_curation_apply.py`.

**Interfaces — produces:**
```python
# view.py
@dataclass(frozen=True)
class Stuck:
    pid: str
    kind: Kind
    reason: Literal["document gone", "finding gone"]

def stuck(store_path: Path) -> list[Stuck]   # sorted by pid; StoreError when damage hides the answer (M7)
```
`decide(..., "withdraw", ...)` keeps its signature.

- [ ] **Step 1: Write the failing tests** (fixtures of `tests/store/curation_fixtures.py`; decisions through `propose`, `decide`, `apply_set`):

```python
def test_a_repair_whose_document_left_the_store_is_stuck_and_can_be_withdrawn(...)
    # approve a set_end on D, apply, commit a snapshot without D, rebuild and promote
    assert [(s.kind, s.reason) for s in stuck(path)] == [("set_end", "document gone")]
    decide(path, steward, full_pid, "withdraw", "gone", NOW)
    assert stuck(path) == []
def test_a_waiver_without_a_quote_whose_finding_is_gone_is_stuck(...)      # reason "finding gone"
def test_a_value_conflict_waiver_whose_finding_is_gone_is_stuck(...)
def test_a_quoted_waiver_whose_finding_is_gone_is_not_stuck(...)
def test_a_repair_hidden_from_this_steward_only_is_refused_like_an_unknown_id(...)
    assert str(refusal(hidden_pid)) == str(refusal("0" * 64)).replace("0" * 64, hidden_pid)
def test_a_stuck_repair_needs_its_full_id(...)              # pid[:12] → "there is no proposal …"
def test_a_stuck_repair_cannot_be_approved_or_rejected(...)
def test_damaged_units_make_no_waiver_stuck(...)            # stuck() raises StoreError; withdraw is refused
def test_after_withdrawing_the_last_repair_apply_restores_the_base_ids(...)
    assert serving(path) == Ids(None, base.units, base.graph)
def test_the_list_of_stuck_repairs_shows_no_document_quote_or_target(capsys, ...)
    # adr curate list --stuck: id, kind and reason only; refused for one who is no steward
```
- [ ] **Step 2:** Run `pytest tests/store/test_curation_proposals.py tests/store/test_curation_apply.py -q -W error -k "stuck or gone or hidden or damaged or restores"`. Expected: FAIL (`cannot import name 'stuck'`).
- [ ] **Step 3: Implement.** `stuck` takes the approved entries of `all_entries` and asks a `View` whose caller has every document of the snapshot and is a steward. Split `View.shows` so that this caller gets the error that `shows` turns into False. `decide` tries `find(entries(...))` first; only for `withdraw`, a 64-character id and a pid in `stuck(path)` does it take the entry from `all_entries`. The second look, under the lock, does the same.
- [ ] **Step 4:** Run the same command, then all of `tests/store/test_curation_*.py`, in two halves at once. Expected: PASS.
- [ ] **Step 5:** Commit `fix: let a steward withdraw a repair that nobody can see any more`.

**Review:** full and independent (it can show hidden content).

### Task 2: The exchange model, rows and rebuild (§6, E1 in memory, D1)

**Files:** Create `src/adr_store/exchange/{__init__,model,layout,rows,rebuild}.py`, the schema file, `tests/exchange/{__init__,fixtures,test_model,test_rows,test_rebuild}.py`. Modify `src/adr_store/records.py` (`schemas()` gains `exchange-1.0.schema.json`), `pyproject.toml` (extra `export`).

**Interfaces — produces:**
```python
# model.py
EXCHANGE_VERSION = "1.0"
ColumnType = Literal["text", "int", "float", "bool", "date", "json", "bytes"]
Rule = Literal["all", "doc", "docs", "node", "edge", "owner"]
Row = dict[str, Any]     # date: ISO text; json: canonical JSON text; bytes: bytes
@dataclass(frozen=True)
class Column: name: str; type: ColumnType; null: bool = False
@dataclass(frozen=True)
class Table: name: str; columns: tuple[Column, ...]; key: tuple[str, ...]; rule: Rule; docs: tuple[str, ...] = ()
TABLES: dict[str, Table]
class ExchangeError(StoreError)
def row_digest(t: Table, row: Row) -> bytes            # canonical JSON; bytes columns as their SHA-256
def exchange_id(digests: Mapping[str, Iterable[bytes]]) -> str   # tables by name; count and sorted digests
def check_row(t: Table, row: Row) -> None              # types, nulls, no unknown column

# layout.py
def full_files(store_path: Path) -> list[str]          # §6.3, relative paths, sorted
def is_store_file(path: str) -> bool                   # the closed list
def store_state(store_path: Path) -> tuple[str | None, ...]   # every HEAD's id, for "did it move"
def refuse_unsupported(store_path: Path) -> None       # tool catalog, bindings, a journal, damage

# rows.py
@dataclass(frozen=True)
class AccessFiles: directory: bytes; policy: bytes
def full_rows(store_path: Path, access: AccessFiles | None) -> dict[str, Callable[[], Iterator[Row]]]

# rebuild.py
def rebuild(rows: Mapping[str, Callable[[], Iterable[Row]]], staging: Path) -> None
    # writes every file, then runs the checks of §6.3 step 3
```
**Decisions:**
- Files that mix a header and rows (validity, duplicates, the access list) keep the header, without its rows, in `store_files` as the same path with the suffix `#header`. Those are the only such entries.
- `rebuild` uses the project's own models and canonical writers (`DocRecord`, `Unit`, `RowRecord`, `Node`, `Edge`, `page_from_row`, `canonical_json`) and the loaders with their hash checks (`Store.open`, `load_units`, `load_rows`, `load_graph`, `load_set`, `load_overlay`, `acl.read_head`). Blobs are checked against `doc_id`, texts against `text_sha256`.
- `store_files` allowed: `HEAD`, `*/HEAD`, `snapshots/*.json`, `*.report.json`, `compile/*.json`, manifests of units, tables and graph, `units/*/procedure-pass-report.json`, `curation/{HEAD,MOVE,base.json,stewards.json,reports/*.json}`, `access/{directory,policy}.json`, and headers. The builder adds a kind only for a file that `full_files` lists and that holds no record.
- `unit_private` and `positions` hold M3 and M4. The id check in `rows.py` enforces M5 on every `rest` and `json` column.

- [ ] **Step 1: Write the failing tests.** `fixtures.py` gives six stores, built once per session and copied: `gov` (units, tables, graph, repairs in force), `gov_plain` (no `curation/`), `research`, `bench`, `folder` (ingest and access only), `awkward` (Review Focus 2, in document text, a title and a table value).

```python
@pytest.mark.parametrize("name", STORES)
def test_rows_rebuild_every_file(name, ...):
    rebuild(full_rows(path, access), out)
    assert {p: read(out / p) for p in full_files(path)} == {p: read(path / p) for p in full_files(path)}
    assert files_under(out) == set(full_files(path)) | {"access/directory.json", "access/policy.json"}
def test_a_plain_count_of_units_counts_each_once(gov)       # rows["units"] == units in force; base_units == base
def test_base_tables_are_empty_without_repairs(gov_plain)
def test_every_spec_id_and_position_is_in_a_column(gov)     # value_sources against load_rows, field by field
def test_no_field_twice(gov)                                # no column's name or value key inside rest
def test_a_reference_in_rest_is_refused(gov)                # a unit body with an extra unit id → ExchangeError
def test_store_files_hold_no_record(gov)                    # is_store_file false for docs/, *.jsonl, shards/, proposals/
def test_the_exchange_id_ignores_row_order_and_sees_any_value()
@pytest.mark.parametrize("path", ["/etc/x", "../x", "a/../../x", "HEAD\x00", "docs/aa/x.json"])
def test_a_hostile_path_is_refused_and_nothing_is_written(path)
@pytest.mark.parametrize("table", sorted(TABLES)); @pytest.mark.parametrize("damage", ["value", "missing", "extra"])
def test_damage_is_found(table, damage)                     # rebuild + exchange_id refuse; the error names the table
def test_a_store_with_bindings_a_tool_catalog_or_a_journal_is_refused(...)
def test_schema_file_is_current_and_named_by_the_version()
```
- [ ] **Step 2:** Run `pytest tests/exchange -q -W error`. Expected: FAIL (no module `adr_store.exchange`).
- [ ] **Step 3: Implement** `model.py` and the schema, then `layout.py`, `rows.py`, `rebuild.py`. Rows are generators: one document's bytes in memory at a time.
- [ ] **Step 4:** Run the tests on both Pythons at once; `python -m adr_store.records` leaves no diff. Expected: PASS.
- [ ] **Step 5: Check on real data** (read only, output in scratch): a script runs `rebuild(full_rows(...))` on the three real stores at once and prints per store the number of files, the number that differ (expected 0) and the seconds. Fix what differs with a new fixture first.
- [ ] **Step 6:** Commit `feat: exchange format 1.0, from a store to rows and back`.

**Review:** full and independent (it can lose data).

### Task 3: Scope and access (§7, A1 and A3 on rows)

**Files:** Create `src/adr_store/exchange/scope.py`, `tests/exchange/test_scope.py`.

**Interfaces — consumes:** Task 2's `full_rows`, `TABLES`; `acl.resolve`, `acl.read_head`, `graph.view.visible`. **Produces:**
```python
@dataclass(frozen=True)
class Scope: user: str | None                       # None: full
@dataclass(frozen=True)
class Scoped:
    rows: dict[str, Callable[[], Iterator[Row]]]    # a view has no key for an owner table but `identity`
    access_synced_at: datetime
    not_public: int                                 # documents that `public` may not read (full only)
def scoped(store_path: Path, scope: Scope, access: AccessFiles | None, *, needs_fresh: bool,
           clock: Callable[[], datetime] = utc_now) -> Scoped
def access_files(store_path: Path, directory: Path, policy: Path) -> AccessFiles   # hashes must match the list in use
```
**Decisions:** `resolve` runs once and its documents decide every rule. A view's `access` rows keep only held principals. `needs_fresh` is True for a view and for PostgreSQL. Validity and unit version links are inside one access list (`acl._check_chains`); a store where they are not is refused with `ExchangeError`, not cut.

- [ ] **Step 1: Write the failing tests:**

```python
@pytest.mark.parametrize("user", USERS)
def test_a_view_equals_a_plain_filter_of_the_full_rows(user, gov)   # the rule column, applied by the test itself
def test_a_view_names_no_hidden_document_principal_title_or_label(user, gov)
    # every hidden doc_id, its first 16 digits, hidden titles, labels and principals: 0 hits in all row bytes
def test_hidden_documents_changed_and_rebuilt_leave_the_view_the_same(gov_builder)
    assert view_rows(store_a, user) == view_rows(store_b, user)     # identity's exchange_id too
def test_a_view_has_no_owner_table_and_no_whole_store_id(gov)
def test_an_edge_needs_all_its_documents_and_a_node_one(gov)
@pytest.mark.parametrize("fault", ["missing", "damaged", "stale", "unknown user", "other snapshot"])
def test_a_view_is_refused(fault)
def test_a_full_export_takes_a_stale_list_unless_it_must_be_fresh()
def test_a_full_export_is_refused_without_an_access_list()
def test_access_files_of_another_sync_are_refused()     # the message names the file, no hash of a principal
```
- [ ] **Step 2:** Run `pytest tests/exchange/test_scope.py -q -W error`. Expected: FAIL.
- [ ] **Step 3: Implement** `scope.py`. Nodes and edges of a view come from `visible(g, docs, as_of=None, include_superseded=True, known_at=None)`.
- [ ] **Step 4:** Run it on both Pythons. Expected: PASS.
- [ ] **Step 5:** Commit `feat: an export holds one user's view or, when asked, everything`.

**Review:** full and independent (it can show hidden content).

### Task 4: Backends, commands, DuckLake and Iceberg (§8, E1, D2)

**Files:** Create `src/adr_store/exchange/{backend,ducklake,iceberg,run}.py`, `src/adr_store/cli_exchange.py`, `tests/exchange/{backend_suite,test_ducklake,test_iceberg,test_run}.py`. Modify `src/adr_store/cli.py` (register), `.github/workflows/ci.yml` (install `.[dev,mcp,graph,export]`; a step that installs the DuckLake extension; `ADR_REQUIRE_EXPORT=1`), `tests/conftest.py` (no `PG*`, `NEO4J_*` from outside).

**Interfaces — produces:**
```python
# backend.py
class Writer(Protocol):
    def write(self, table: Table, rows: Iterable[Row]) -> int
    def finish(self, export: Row) -> None      # the `export` row with complete = True, last of all
    def abort(self) -> None                    # removes what this writer wrote, and nothing else
class Reader(Protocol):
    def export_row(self) -> Row                # refuses a target that is no export
    def rows(self, table: Table) -> Iterable[Row]
    def close(self) -> None
@dataclass(frozen=True)
class Backend: name: str; enforces_access: bool; create: Callable[[str], Writer]; open: Callable[[str], Reader]
def backend(name: str) -> Backend              # ducklake, iceberg, postgres, neo4j
def write_step(what: str) -> None              # called before each write; tests raise or kill here (D2)

# run.py
@dataclass(frozen=True)
class ExportResult: exchange_id: str; rows: dict[str, int]; notes: tuple[str, ...]
def export_store(store: Path, to: str, target: str, scope: Scope, access: AccessFiles | None) -> ExportResult
@dataclass(frozen=True)
class ImportResult: ids: tuple[str | None, ...]; next_commands: tuple[str, ...]
def import_store(from_: str, target: str, store: Path) -> ImportResult
```
**Decisions:**
- DuckLake: `TARGET/catalog.ducklake` and `TARGET/data/`. Reading attaches with `DATA_PATH` of the place it is in now and `OVERRIDE_DATA_PATH true`. The extension is installed only when `LOAD` fails.
- Iceberg: `TARGET/catalog.db`, namespace `adr`. Reading maps the warehouse path noted in the catalog to the present one, in a `PyArrowFileIO` subclass, for paths under it only.
- `json` columns are text in both; `date` is a date; `bytes` is binary.
- The import stages in `NEW.importing-<random>/` beside `NEW`, checks `exchange_id` over the rows it read, renames, then writes `NEW-access/`. Its printed commands: `adr index NEW --system … --w-bc … --weight …` (with `--lexical-only` where set), `adr units pin --store NEW`, `adr acl sync … --directory … --policy …`; only those that apply.
- `export_store` compares `store_state` before and after; on a change it aborts and starts over once.

- [ ] **Step 1: Write the shared set and the failing tests.** `backend_suite.py` is a class `BackendSuite` with one abstract `target` fixture; each backend's test file subclasses it:

```python
class BackendSuite:
    def test_full_round_trip(self, name)                 # all six fixture stores; every file equal
    def test_awkward_values_come_back_equal(self)
    def test_same_exchange_id_as_the_rows(self)
    def test_an_empty_table_comes_back_empty(self)
    def test_a_target_that_holds_anything_is_refused_and_untouched(self)
    def test_a_name_with_quotes_and_sql_is_a_name_or_refused(self)
    def test_a_stop_before_each_write_step_leaves_no_importable_export(self)     # exception: target gone; kill: not complete
    def test_a_stop_during_import_leaves_no_store(self)
    def test_one_changed_missing_or_extra_row_is_refused(self, table)
    def test_a_view_cannot_be_imported(self)
```
  In `test_ducklake.py` and `test_iceberg.py` also `test_a_moved_copy_can_be_imported`. In `test_run.py`: no scope, both scopes, `--directory` with `--as` (all exit 2, nothing written); a store that moves during the export (once: succeeds; twice: error, nothing left); an unknown major version; `import adr_store.cli` loads none of the four libraries; the folder store's next commands hold no `units pin`; the imported gov store, after its next commands, gives the same results as the original for `search`, `rule_lookup`, `procedure_lookup`, `sql` and `adr audit`.
- [ ] **Step 2:** Run `pytest tests/exchange -q -W error`. Expected: FAIL.
- [ ] **Step 3: Implement** `backend.py`, `run.py`, `cli_exchange.py`, then `ducklake.py`, then `iceberg.py`. Help texts state §7's two warnings: nothing protects a full copy in these files, and an export keeps the access list of its moment.
- [ ] **Step 4:** Run the two backends' files at once, on both Pythons in turn. Expected: PASS, under 90 seconds each.
- [ ] **Step 5:** Commit `feat: adr export and adr import, with DuckLake and Iceberg`.

### Task 5: PostgreSQL with row rules (§7, A2)

**Files:** Create `src/adr_store/exchange/postgres.py`, `tests/exchange/{pg_server,test_postgres}.py`.

**Interfaces — consumes:** `BackendSuite`, `Table.rule`. **Produces:** `backend("postgres")` with `enforces_access=True`; the pytest fixture `pg` (a private server started once: `initdb`, socket in a short temporary directory, `listen_addresses=''`; run as user `postgres` when the tests are root; skipped without `/usr/lib/postgresql/16/bin`, an error with `ADR_REQUIRE_EXPORT=1`).

**Decisions:**
- `TARGET` is a schema name, always quoted by `psycopg.sql.Identifier`. The connection comes from the `PG*` environment. One transaction; `finish` commits.
- `json` columns have the type `json`, which keeps the text; U+0000 in a text column becomes U+FFFD with the positions in `<column>_nul int[]`.
- For a full export: `reader_roles(role name, user_name text)`, empty, owner only. One `SECURITY DEFINER` function with a fixed `search_path` gives the visible documents of `session_user`; so `SET ROLE` to another reader changes nothing. Tables with a rule `doc`, `docs`, `node` or `edge` have row security with that rule; `access` also asks whether the reader holds the principal. Reader tables grant `SELECT` to `PUBLIC`; owner tables grant nothing. No table grants a write.
- A view export grants nothing to anyone and has no roles table.
- The command prints: `INSERT INTO <schema>.reader_roles VALUES ('<login role>', '<user of the store>');`

- [ ] **Step 1: Write the failing tests:** `class TestPostgres(BackendSuite)`, and

```python
@pytest.mark.parametrize("user", USERS)
def test_a_reader_sees_exactly_their_view(user)          # every reader table = the rows of Scope(user), from Task 3
def test_an_unmapped_role_sees_the_export_row_only()
def test_owner_tables_are_refused_to_readers(table)
def test_a_reader_cannot_write_or_change_the_mapping(statement)
@pytest.mark.parametrize("trick", TRICKS)
def test_no_trick_shows_a_hidden_document(trick)
    # SET ROLE, SET SESSION AUTHORIZATION, own function with RAISE NOTICE in WHERE, division by zero and cast
    # errors on hidden rows, own view, temp table named like ours, search_path, CREATE in the schema, COPY,
    # pg_stats, row_security = off
def test_replaced_characters_keep_every_position()       # a real U+FFFD stays apart from a replaced one
def test_a_stale_access_list_is_refused()
def test_the_password_is_in_no_message_or_table()
```
- [ ] **Step 2:** Run `pytest tests/exchange/test_postgres.py -q -W error`. Expected: FAIL.
- [ ] **Step 3: Implement** `postgres.py`; rows go in with `COPY`; indexes on keys and `doc_id` are made after loading.
- [ ] **Step 4:** Run it on both Pythons. Expected: PASS, under 60 seconds.
- [ ] **Step 5:** Commit `feat: export to PostgreSQL, with the store's access rules as row rules`.

**Review:** full and independent (it can show hidden content).

### Task 6: Neo4j (§6.1)

**Files:** Create `src/adr_store/exchange/neo4j.py`, `tests/exchange/{neo4j_server,test_neo4j}.py`. Modify `pyproject.toml` (marker `neo4j: needs a Neo4j server; run with -m neo4j`; `addopts` leaves it out as it does `realdata`), `tests/test_pytest_config.py`.

**Interfaces — consumes:** `BackendSuite`. **Produces:** `backend("neo4j")` with `enforces_access=False`; the fixture starts the server found at `ADR_NEO4J_HOME` on free local ports.

**Decisions:** `TARGET` is a database name; the address and login come from `NEO4J_URI`, `NEO4J_USERNAME`, `NEO4J_PASSWORD`. Labels are the table names in singular CamelCase (`Document`, `Unit`, `Node`, `NodePart`, …; base tables `BaseUnit`, …). `unit_links` and `edges` are relations `LINKS` and `EDGE` between units and nodes, with their columns as properties; a link whose target is no unit is a relation to the `Document`. `Document`–`Unit`, `Node`–`NodePart` and `NodePart`–`Document` relations carry no data and are left out of the read. A null is a missing property; the reader puts it back from the table's columns. Batches of 5,000 rows. A database that holds any node is refused.

- [ ] **Step 1: Write the failing tests:** `class TestNeo4j(BackendSuite)` marked `neo4j`, and `test_the_graph_can_be_walked` (a Cypher query from a document over `EDGE` to its neighbors equals `load_graph`'s edges, with `spec_id` reachable from a unit's sources).
- [ ] **Step 2:** Run `ADR_NEO4J_HOME=$SCRATCH/probe6b/neo pytest tests/exchange/test_neo4j.py -m neo4j -q -W error`. Expected: FAIL.
- [ ] **Step 3: Implement** `neo4j.py`.
- [ ] **Step 4:** Run it again. Expected: PASS.
- [ ] **Step 5:** Commit `feat: export to Neo4j`.

### Task 7: Probes and measurement (§9, §10)

**Files:** Create `src/adr_eval/phase6b.py`, `src/adr_eval/probes/{exchange,exchange_queries,exchange_filter,exchange_leaks}.py`, `tests/test_probes_exchange.py`, `results/phase6b/` (totals). Modify `src/adr_eval/cli.py` (`adr-eval export --criterion C --store S… --to B… --scratch D --out O`).

**Interfaces — consumes:** `export_store`, `import_store`, `backend`; the store guard and `fingerprint` of `adr_eval.phase6`. **Produces:** `run_criterion(name: str, store: Path, backends: list[str], scratch: Path, seed: int) -> list[Result]`, the `Result` shape of `phase6`.

**Decisions:**
- `exchange_queries.py` (E2) holds one query set per language and imports nothing from `adr_store.exchange`. `exchange_filter.py` (A1) reads the raw files with `json` and `hashlib` only, and imports nothing from `adr_store`. A test checks both imports.
- A1's rows are made once per user for all 20 users, and written to each backend for the 3 users with the fewest, the median and the most documents. A2's roles are the same 20 users.
- E3 draws 100 calls per store from its log, seeded, that name no handle; both stores get them under a fresh access sync on scratch copies.
- Each probe has a planted fault that must fail it: a dropped `spec_id`, a swapped offset, one hidden row, a disabled row rule, an import that skips one hash.

- [ ] **Step 1: Write the failing tests** on fixture stores: each criterion passes, and each planted fault makes its criterion fail.
- [ ] **Step 2:** Run `pytest tests/test_probes_exchange.py -q -W error`. Expected: FAIL.
- [ ] **Step 3: Implement** the probes and the command.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5: Measure** on the three real stores in the background, stores side by side, at most 4 processes, Neo4j last and alone: E1–E4, A1–A3, D1, D2, W1, R1. T1 runs alone on the machine. A miss is reported as a miss; a fix needs a failing fixture test first, then the whole criterion again.
- [ ] **Step 6:** Commit `feat: measure the export criteria` with the totals.

### Task 8: Write-up

**Files:** Create `docs/exchange-format.md`, `results/phase6b/README.md`. Modify `README.md`, `reports/agent-data-retrieval-status.html`, the spec's status line.

- [ ] **Step 1:** `docs/exchange-format.md`: every table and column with its meaning (a test compares its table and column names with `TABLES`), the version rule, `exchange_id`, how to open each target, one example query per system for "where does this value come from", and who can read what.
- [ ] **Step 2:** `results/phase6b/README.md`: each criterion, bar and result, what failed, §13's limits, and that Neo4j is not tested in CI. Totals only for research and bench.
- [ ] **Step 3:** `README.md` (commands, the extra, the two warnings) and the status page.
- [ ] **Step 4:** Run `pytest tests/test_pinned_files.py tests/exchange/test_model.py -q -W error` and `ruff check .`. Expected: PASS.
- [ ] **Step 5:** Commit `docs: export and import, results and format 1.0`.

**Then:** one review of the whole branch, weighted to Tasks 4, 6 and 7, which had none of their own; fixes; CI green on both Pythons. No pull request without the user's word.
