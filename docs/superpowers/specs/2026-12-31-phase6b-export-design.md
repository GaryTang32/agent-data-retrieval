# Phase 6B: Export and Import — Design

Date: 2026-12-31
Status: approved by the user on 2026-12-31, with full copies to unprotected files (section 7) as
written. Built and measured on 2026-12-31: 23 result rows pass, 7 are not measured and 0 fail;
some passing rows cover less than their bar, and one part of A1 is not met in four known cases
([results](../../../results/phase6b/README.md)). Written by the assistant after the user said "dive in your plan". Every choice the user did not make is a ruling in section 14, with its
reason and what it costs if it is wrong. P12–P21 follow a builder check of the same day against the
code and the stores, and are reflected in the sections they touch.
Sources: the Phase 6 design (`2026-12-28-phase6-design.md`, section 16), the Phase 6 row of
`reports/Agent data retrieval research summary.md`, `reports/Agent ready data lake toolkit.md`, and
trials on scratch copies on 2026-12-31 with no model call (section 4).

## 1. Purpose

A store can be read today only through this toolkit. Phase 6B writes a store into four systems that
other people and tools already use, and reads it back with nothing lost.

**Who it is for.** The user did not say, so this design assumes two readers (P1):
1. **Someone who queries the records in their own system,** for example joining rules or extracted
   values with their own tables, and who needs to see where each value came from and who may see it.
2. **The store's owner, moving or saving a store.** On 7 December every file outside git was lost
   with the old machine. A full export kept elsewhere would have brought the stores back.

**What the roadmap asks.** "Lossless round-trip of lineage, ACL and `spec_id` through ≥4 external
backends", and a format version 1.0. This design covers both. The roadmap's paid systems (Azure AI
Search, Bedrock, Unity, Snowflake) and its catalogs (DataHub, OpenMetadata) are not covered.

## 2. Scope

### 2.1 Goals
1. `adr export` writes a store to DuckLake, Apache Iceberg, PostgreSQL or Neo4j.
2. `adr import` turns a full export back into a store with the same ids, file for file.
3. The exported records can be used with the target's own query language, without this toolkit.
4. An export never holds more than was asked for, and says who may read what it holds.
5. The exchange format is written down as version 1.0, with a schema and a conformance check.
6. First of all: an approved repair can always be withdrawn (section 5).

### 2.2 Non-goals
- Paid or hosted systems, and data catalogs.
- Updating an export in place, or merging changes made in the target back into a store. An export
  is a copy of one moment. A new export goes to a new place.
- Search indexes and vectors. They are rebuilt from the store by code, with the same fingerprint.
- Importing a view export (section 7), or importing into a store that already holds something.
- The saved model replies. They live in the harness's cache, not in a store. What was made from
  them (tables, procedures) is in the store and is exported.
- Publishing any export. Research and bench stay local, so their exports do too.

## 3. Constraints
- **No model call.** No budget is asked for.
- **Nothing changes for a store that is not exported.** No id, byte, tool result or prompt changes.
- **Stored records stay at `format_version` 0.1.** A record's hash covers that field, so changing it
  would give every document, snapshot and recorded result a new id (P3).
- **New libraries are optional** and pinned, in an `export` extra: `duckdb` 2.0.1, `pyiceberg`
  0.12.0, `psycopg` 3.3.11, `neo4j` 6.4.1. The core install and the MCP server never import them.
  `psycopg` is LGPL and the Neo4j server GPLv3: neither is copied into this repository.
- **No export or import tool over MCP.** Only the command line, run by someone who can read the
  store's directory.
- Passwords come from the systems' usual environment variables. They are never an argument, and
  never printed, logged or written into an export.
- Python 3.12 and 3.13; the tests added to CI take at most 3 minutes.

## 4. What the trials showed

Run on scratch copies in this environment. Each is small: it shows that a way is open, not that the
criteria are met.

| System | Trial | Limits found |
|---|---|---|
| DuckLake (DuckDB 2.0.1) | 180 gov documents with raw bytes, and 10,719 unit records: all equal after reopening, 2.5 s | Files anyone can read. Its add-on downloads on first use |
| Iceberg (local SQLite catalog) | The same data: all equal, under 1 s more | Files anyone can read |
| PostgreSQL 16 | A user logged in under a row rule saw only the allowed row, and could not read the access table | Text cannot hold the character U+0000. **32 research texts contain it** |
| Neo4j 2026.11.0, free edition | 20,000 nodes and 19,999 relations: equal, 5.9 s | Leaves out empty values. No roles, so no access control |

Copying only the files that the current ids name (no logs, indexes, older builds or caches) gave the
same `adr audit` report as the full gov store. So that set of files is what a full export must carry
(section 6.3 lists it).

## 5. First: every approved repair can be withdrawn

**The fault.** `decide` looks a proposal up among those the caller can see. Two kinds of approved
proposal are seen by nobody but the operator, and the operator cannot decide:
1. one whose target or quoted document is no longer in the store's snapshot;
2. a waiver that is shown only while its finding exists (one without a quote, or of the
   `value_conflict` check, `curation/view.py` `shows`), when that finding is gone, for example after
   tables were rebuilt. A waiver with a quote stays visible without its finding and is not affected.
   All 15 waivers in force on gov are of that kind.

They stay in every later decision set. One of the first kind also keeps the store from returning to
its base ids.

**The change.** A proposal is **stuck** when it is approved and would not be shown even to a steward
who may see every document of the store. That is one rule for both kinds, and it does not depend on who
asks (P17).
- `adr curate list --stuck` shows a steward each stuck proposal's id, kind and reason (`document
  gone` or `finding gone`), and nothing else: no document id, target, quote or text. Orphans are
  already listed to stewards this way.
- `adr curate withdraw` accepts a stuck proposal when a steward gives its **full** id. It can never be
  approved or rejected this way.
- A proposal that is not stuck but hidden from this steward stays refused exactly as today, with the
  same message as for an unknown id. Someone who sees its document can withdraw it.
- `apply` afterwards works as before. When nothing is approved any more, the store has its base ids.

## 6. The exchange format, version 1.0

### 6.1 One model, four writers
An export is a set of tables, the same in every system. One module turns a store into rows and rows
back into a store. Each system has a small writer and reader for rows and nothing else.

| Table | One row per | Main columns |
|---|---|---|
| `export` | export | format version, scope, corpus, time of the access list, `access_enforced`, `complete` |
| `identity` | export | `exchange_id`; in a full export also every id of the store's current state and the search settings (section 6.3) |
| `documents` | document | `doc_id`, `uri`, `format`, `source_version`, `license`, `text`, raw bytes |
| `elements` | section or paragraph | `element_id`, `doc_id`, `parent_id`, `order`, `type`, `title`, start, end, page |
| `validity` | document | chain, status, in force from and to, supersedes, tier, jurisdiction, basis |
| `access` | document and principal | `doc_id`, `principal` |
| `members` | user and principal | full exports only |
| `table_rows` | row of a typed table | table, row id, `doc_id`, one JSON object of plain values |
| `value_sources` | value of a typed table | table, row id, column, position in a list, `doc_id`, start, end, **`spec_id`**, status, null reason |
| `units` | rule, procedure, concept, FAQ, table record | `unit_id`, type, `doc_id`, title, text, validity |
| `unit_sources` | quoted span of a unit | `unit_id`, field, `doc_id`, start, end, `spec_id` where the record has one |
| `unit_links` | link between units | from, relation, reference text, to |
| `nodes` | graph node | `node_id`, kind |
| `node_parts` | node and document that mentions it | `node_id`, `doc_id`, labels, attributes |
| `edges` | dated relation | ids, predicate, valid and recorded intervals |
| `edge_sources`, `node_sources` | quoted span | id, `doc_id`, start, end |
| `pages`, `names`, `duplicates` | claim on a page of the graph, name in its lexicon, near-duplicate passage | full exports only |
| `positions`, `unit_private`, `validity_private` | place in a stored order; values of a unit that name the whole store; the proposal that gave an end date | full exports only |
| `proposals` | repair ever proposed | id, kind, target, change, evidence, reason, whether it is in force; full exports only |
| `decision_log` | decision | proposal, action, steward, note, time; full exports only |
| `base_…` | as the table of that name, for the build before repairs | full exports only |
| `store_files` | small file with no table of its own | path, bytes; full exports only |

The builder settles exact column lists from the record models. These rules bind them:
- **No field twice.** What a column holds is taken out of the rest of the record. What has no column
  goes into a `rest` column as canonical JSON. So a wrong column makes the round trip fail; a full
  copy beside it can't hide the fault.
- **No reference to another document inside `rest`.** Such a reference gets a row of its own, for example
  in `unit_links`, so that a row rule can hide it. In `rest` it would show with the visible record.
- **`store_files` is a closed list** of kinds: heads, manifests, reports, the curation journal,
  stewards, and the owner's access policy and directory. A document, row, unit, node, edge, page,
  proposal or decision there is an error.
- **One build in the main tables** (P13). While repairs are in force a store holds two builds of its
  units, graph and validity. The main tables hold the one that the tools serve, so a plain query counts
  nothing twice. The other goes to tables of the same form named `base_units`, `base_edges` and so on,
  for the owner only. They are empty when no repair is in force.
- **A node is stored by document** (P14). Many nodes are mentioned by several documents: 7,114 of
  gov's 18,483. `node_parts` keeps what each one contributes, as the store does. A merged row would lose
  that, and could show a label that comes from a hidden document.
- **Missing and empty** are told apart by the record model, not the target, because Neo4j drops empty
  values.
- **U+0000 in PostgreSQL:** the character is replaced by U+FFFD, one for one, so every position still
  holds, and the replaced positions are kept in a column. The same goes for any other text field. The
  other three systems keep the text as it is.
- **Neo4j** gets the same rows: documents, units and graph nodes as nodes, links and edges as
  relations, everything else as nodes with a label per table. Raw bytes are a byte property.

### 6.2 Identity and versions
`exchange_id` is the SHA-256 of all rows in a fixed order, without the time of export and the name of
the target. The same state of a store with the same scope has the same `exchange_id` in all four
systems.

Version 1.0 means: a reader of 1.x reads every 1.y. A minor version only adds tables or nullable
columns. Anything else is 2.0. The format is `schema/exchange-1.0.schema.json` and
`docs/exchange-format.md`. A test fails when the schema changes without a version change.

### 6.3 What a full export carries, and import
It carries what the store's current ids name: the snapshot with its documents (bytes, text,
records), validity (the base overlay and the curated one), duplicates, the access list, tables,
units (also the base build when decisions are in force), the graph build in use and its base with
their pages and lexicon, the reports beside them (`compile/` too), and everything under `curation/`
except locks. It does not carry logs, indexes, caches or older builds. A store with a tool catalog or
with rule bindings is refused for now, with a message that says why (P9); none of the three has either.

Two things are not in a store's files but are needed to use it again:
- **The owner's access policy and directory.** A store keeps only their hashes. A later sync with other
  files would silently change who may see what; on gov it would drop its only steward. A full export
  takes `--directory` and `--policy`, with the defaults of `adr acl sync`, and refuses files whose hashes
  are not those of the access list in use. `--without-access-files` leaves them out and says so (P12).
- **The search settings** (system and weights). They are in `index/active.json`, which also holds a
  path of the machine. The settings go to `identity`, the path does not (P16).

`adr import` writes a store into a new directory:
1. It refuses an export that is not `complete`, has an unknown major version, or is a view.
2. It rebuilds every file in a staging directory beside the target.
3. It checks each file against the hash that its id or manifest states, every manifest against its
   id, and all rows against `exchange_id`. **It trusts no value because the export says so.**
4. It renames the directory into place, and writes the access files to `NEW-access/` beside it. After a
   failure nothing is left but an error that names the table and row.

It then prints the commands that are left, complete with their values: `adr index` with the exported
settings, `adr units pin` when the store has units and this repository's tuning file knows them, and
`adr acl sync` with the two access files. The imported access list keeps its time, so the tools refuse
until that sync. That is wanted: access may have changed since.

## 7. Who may read an export

A copy that leaves the store leaves its access check behind. So the scope must be given. There is no
default, and a call without one is refused.

- **`--as USER`, a view export.** Only what this user may see now, by the same code that answers their
  tool calls. Access rows show only principals the user holds, so names of other groups stay hidden. No
  members, repairs, pages, names, duplicates, base tables or store files. A link to something hidden is left
  out, as the tools leave it out. Ids of the whole store are blanked wherever a record holds them: 662
  gov units name the tables build, and their `meta` hash is made with it, so both are empty in a view
  (P18). It is refused when the access list is missing, damaged or stale, like any call. It cannot be
  imported.
- **`--full`, a full export.** Everything, for the owner. The command prints how many documents are not
  public and whether the target enforces access. It is refused when the access list is missing or
  damaged. A stale one is accepted for files and Neo4j, with its age printed, because a backup must not
  depend on a working sync. PostgreSQL would go on enforcing it, so there it must be fresh (P15).

| Target | What protects a full export |
|---|---|
| PostgreSQL | Row rules made by the export. A reader logs in as a role that the owner maps to a user of the store. Every table with content has a rule, and a record is shown only when that user may see it by the tools' rule: a relation needs all its documents, a node at least one. Every reader sees the `export` row, with the time of the access list. Roles with no mapping see nothing else. All tables marked "full exports only", and `identity`, are for the owner |
| DuckLake, Iceberg, Neo4j free edition | Nothing. Whoever can open it reads all of it. The command says so, and the export's `export` row says `access_enforced: false` |

The export creates no login and sets no password. It creates the mapping table, empty, and prints the
statement that fills it.

**A withdrawn permission does not reach an export.** The tools refuse an access list older than an
hour; an export keeps the list of its moment. The `export` row gives that time. The remedy is to delete
the export and make a new one. This is a limit of copying and is stated in the help text.

## 8. Commands

```text
adr export --store S --to ducklake|iceberg|postgres|neo4j --target WHERE (--as USER | --full)
           [--directory FILE --policy FILE | --without-access-files]        # with --full only
adr import --from ducklake|iceberg|postgres|neo4j --target WHERE --store NEW
adr curate list --stuck
```

- `WHERE` is a new directory for DuckLake and Iceberg, a schema name for PostgreSQL, and a database
  name for Neo4j. A target that exists and holds anything is refused; nothing is ever overwritten.
- A stopped export must not look finished. PostgreSQL is one transaction. The other three are written in
  place and `complete` is set last. After an error the command removes what it wrote. After a kill the
  rest stays, can't be imported, and the next export there is refused until the owner clears it.
- **A moved copy stays importable.** DuckLake and Iceberg note full paths inside their files, so a copy
  in another place can't be opened the usual way (tried on 2026-12-31, after the approval; the first
  text here planned a rename, which would have broken them). `adr import` is told where the copy is now
  and reads it. Another program must be told too: DuckLake has an option for it, Iceberg has none, so
  an Iceberg export is for use where it was written.
- While exporting, the store's ids are read once and checked again at the end. If the store moved, the
  export starts over once, then stops with an error.
- Both commands print the ids, the rows per table and `exchange_id`.

## 9. Exit criteria

Fixed now, before anything is built. A bar is never changed after a result. Everything here is
deterministic, so most bars are "all". Runs use copies of the three real stores: gov (with the 26
decisions in force), research and bench. "Each system" means all four.

| # | Criterion | Bar |
|---|---|---|
| E1 | **Round trip.** Full export and import, each store, each system | Every file of section 6.3 is byte-identical, and every id is the same |
| E2 | **Usable without this toolkit.** Separate queries in the target's own language, sharing no code with the exporter, read lineage (document, start, end), access and `spec_id` | Equal to the store's records for every row; and each quoted span, cut from the exported text, equals the store's (in PostgreSQL after putting U+0000 back) |
| E3 | **The imported store works.** After building indexes and syncing access: 100 recorded tool calls per store on the original and the import | 0 differences, and equal index fingerprints |
| E4 | **Repeatable.** Two exports per store and system | The same `exchange_id` twice and in all four systems |
| A1 | **A view holds nothing hidden.** All 20 synthetic users per store, rows made once per user and written to each system for 3 users | Row for row equal to a second filter that reads the store's raw files and shares no code with the exporter; 0 hidden ids, principals, titles or names when every byte of the export is searched for all of them. On fixture stores: hidden documents changed and everything rebuilt, and the view's rows stay the same |
| A2 | **PostgreSQL enforces.** Full export of gov and bench; 20 roles; reads of every table, writes, role changes, functions and error messages | Visible rows equal the user's view export, apart from `export`, `identity` and the values that section 7 blanks in a view; 0 leaks of a hidden document in at least 500 attempts |
| A3 | **No accidental export.** No scope; both scopes; an unknown user; a missing or broken access list, for both scopes; a stale one, for a view and for PostgreSQL; access files that do not match | All refused; nothing written |
| D1 | **Damage is found.** One change per table and system (value, missing row, extra row), at least 40 per system | Every import refused, with nothing left |
| D2 | **Interruption.** A stop at every write step of export and import | No unfinished export can be imported, and no store is left |
| W1 | **Stuck repairs.** Both kinds of section 5, at least 10 cases each, on scratch stores; and 10 hidden but not stuck | All stuck ones withdrawn and base ids back; the others refused as today; 0 content shown to a steward who may not see it |
| R1 | **No change without export.** The 6A comparison against `main` | 0 differences in ids, bytes, tool results and prompts |
| T1 | **Time.** Full export plus import of gov, each system, on 4 cores | At most 10 minutes |

**What a failure means.** A system that fails E1, E2, A1 or D1 is not shipped, and the write-up says so.
The roadmap's "at least four" is then not met. If A2 fails, full exports to PostgreSQL are refused.

A2 allows the values that a view blanks, because a row rule cannot hide one column. A reader of a full
PostgreSQL export can therefore learn the tables id, a hash. It tells whether two exports were made from
the same tables, and nothing about a hidden document's content.

## 10. Tests and where they run
- DuckLake and Iceberg: in CI, on small fixture stores.
- PostgreSQL: in CI with the server already on GitHub's machines, started on a private socket. Locally
  the tests skip without a server; in CI a missing server is a failure.
- Neo4j: on request (`-m neo4j`), because the server is a 257 MB download. It runs here for the
  measurement and before a release. This is weaker than CI and is stated in the README.
- Probes that produce the criteria: `adr-eval export`, one command per criterion.
- Each writer passes the same shared test set, so that a fifth system starts from it.

## 11. Approaches considered

| Approach | For | Against | |
|---|---|---|---|
| **A. One set of tables, four thin writers** | One mapping to get right and test; same id everywhere; a fifth system is small | The graph looks less natural in Neo4j than a hand-made model | **Chosen** (the assistant's pick, as the user asked) |
| B. A model made for each system | Most natural in each | Four mappings, four sets of faults, about twice the code | Rejected |
| C. Store files as attachments | Lossless almost for free | Nobody can query it, so it fails the first reader of section 1 | Rejected; `store_files` is limited so that A can't turn into it |

## 12. Build order

Eight tasks, against 13 in 6A. My estimate is 4,000–7,000 lines of code; line counts are a rough guide.

1. Stuck repairs (section 5). W1.
2. The exchange model: store to rows, rows to store, `exchange_id`, schema 1.0. In memory only.
3. Scope: view rows and the refusals. Row-level A1 and A3.
4. DuckLake and Iceberg, the commands, interruption, the shared test set.
5. PostgreSQL with row rules.
6. Neo4j.
7. Probes for all criteria, and the measurement.
8. Write-up, README, `docs/exchange-format.md`, status page.

Tasks 1, 3 and 5 can show hidden content, and 2 can lose data: they get a full independent review each.
The others get one review together at the end.

## 13. Limits known in advance
- The users and groups are synthetic, so A1 and A2 say nothing about a real directory.
- Only one version of each system is tested, on one machine, with local files. Cloud storage and a
  remote Iceberg catalog are not.
- The largest store has 2,000 documents. Nothing is shown about much larger ones.
- Demand for such exports is assumed, not measured. The roadmap says so too.
- Tables built by a model exist in no real store at present: the saved replies were lost, so `spec_id`
  is tested on the code-made tables and on fixtures of the model-made ones.

## 14. Rulings made without the user

| # | Ruling | Why | If wrong |
|---|---|---|---|
| P1 | Two readers: someone querying in their own system, and the owner moving a store | The user left it open; these are the uses that the roadmap and December's loss point to | Another reader may want other tables; a minor version can add them |
| P2 | These four systems | Free, and all ran here. They cover files, a lake catalog, a database server and a graph | A system someone needs is missing; writers are small |
| P3 | 1.0 is the exchange format; stored records stay 0.1 | A new number inside a record would change every id and make recorded results unrepeatable | Readers must learn two numbers |
| P4 | No default scope | The harmless-looking call must not copy everything | One more argument to type |
| P5 | A view can't be imported | It is no copy of the store; importing it would need new ids and rules | Someone wants to hand on a small store: a later addition |
| P6 | The import checks every hash and leaves nothing on failure | A half-right store looks right | A slightly damaged export is of no use as it is |
| P7 | Positions are kept by replacing U+0000 one for one in PostgreSQL | Real texts hold it, and every citation counts characters | Text in PostgreSQL differs in those places; the column says where |
| P8 | Neo4j tests don't run in CI | A large download on every push | A fault there is found later |
| P9 | A store with a tool catalog or rule bindings is refused | None of the three stores has one, and leaving it out in silence would break "nothing lost" | Its owner can't export yet; adding a table is a minor version |
| P10 | A steward sees ids of stuck repairs, though not their content | Someone must be able to remove them; orphans are shown that way already | A steward learns that a repair exists |
| P11 | The export is a full copy each time | Updating in place needs deletes and history in four systems | Slow for large stores |
| P12 | A full export carries the owner's access files, checked against the store's hashes | Without them the next sync changes who may see what | The owner must know where the files are, or give the option that leaves them out |
| P13 | The build before repairs goes to separate `base_` tables | A marker column would make every plain query count twice | More tables to look at |
| P14 | Nodes are kept by document, not merged | Needed for the round trip and for access | A query for a node's labels needs a join |
| P15 | A full export to files accepts a stale access list | A backup must work when the sync does not | The copy names old access rights; its time is printed |
| P16 | Search settings travel with the export | Without them the same store answers differently | None known |
| P17 | "Stuck" means invisible even to a steward who sees all documents | One rule, and nothing changes for repairs that someone can already withdraw | A repair that no present steward may see needs the operator to name one who may |
| P18 | A view blanks ids of the whole store | They change when hidden documents change | A view's units can't be checked by their `meta` hash |
| P19 | Proposals and decisions are tables, not files | One copy only, and rejected ones are kept too | None known |
| P20 | Pages, names and duplicates are exported, not made again on import | An old export must not depend on later code | A larger export |
| P21 | A1 compares with a second, separate filter, not with a store built from fewer documents | Units and links are built across documents, so such a store differs for good reasons | The second filter could share a mistake; the search of every byte and the changed-documents test are there for that |

## 15. For the user to decide

Nothing is open. The one question was whether a full export to files that anyone can read should exist
(section 7). The user approved it as written on 2026-12-31.
