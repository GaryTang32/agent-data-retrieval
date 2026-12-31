# The exchange format, version 1.0

`adr export` writes a store as a set of tables, the same in DuckLake, Apache Iceberg, PostgreSQL and Neo4j. `adr import` makes the store again from a full export. This page lists every table and column. The source is `src/adr_store/exchange/model.py`; the JSON Schema is `src/adr_store/schema/exchange-1.0.schema.json`; a test (`tests/exchange/test_model.py`) holds the names on this page to the code. The design is [`superpowers/specs/2026-12-31-phase6b-export-design.md`](superpowers/specs/2026-12-31-phase6b-export-design.md), and what was measured is in [`../results/phase6b/README.md`](../results/phase6b/README.md).

## Commands

```text
adr export --store S --to ducklake|iceberg|postgres|neo4j --target WHERE (--as USER | --full)
           [--directory FILE --policy FILE | --without-access-files]        # with --full only
adr import --from ducklake|iceberg|postgres|neo4j --target WHERE --store NEW
```

They need the libraries of the `[export]` extra: `pip install -e ".[export]"` in a clone (`pip install 'adr-eval[export]'` is what an error message says). `WHERE` is a new or empty directory (DuckLake, Iceberg), the name of a new or empty schema (PostgreSQL) or the name of a database without any node (Neo4j). Nothing that exists is overwritten. There is no default scope: give `--as USER` or `--full`. A view cannot be imported. A store with a tool catalog or rule bindings is refused.

## Versions

The format version is `1.0`. A reader of 1.x reads a 1.y export only when what it does not know holds nothing: an unknown column must be null in every row, and there must be no rows of an unknown table. Else the import is refused and says that a newer version of `adr` is needed. An export of another major version (2.0 and up) is refused.

A change of the format needs a new version: a test fails when the schema changes and the version does not.

## `exchange_id`

1. Each row is written as canonical JSON (sorted keys, no padding), with a bytes value as its own SHA-256. Null columns are left out, and so are `export.access_enforced`, `export.complete`, `identity.exchange_id` and `identity.tables`. The SHA-256 of that text is the row's digest.
2. In each table the digests are sorted and hashed together, and the rows are counted. A table without rows is left out.
3. `exchange_id` is the SHA-256 of the canonical JSON of `{table: {rows, sha256}}`.

So it does not depend on the order in which a system returns rows, or on the target. It does depend on every other value, the access list's time (`export.acl_synced_at`) among them. In PostgreSQL the digests are of the text with U+0000 put back.

It finds damage, not forgery: whoever changes an export can compute it again. Compare the id that `adr import` prints with the one that the export printed. A decision log, reported gaps, reports, stewards and search settings have no other proof.

## Values

`text`, `int` (64-bit), `float`, `bool`, `date` (ISO `YYYY-MM-DD`), `json` (canonical JSON as text) and `bytes`. In DuckLake and Iceberg, `json` is a string column. In PostgreSQL it is `json`, and each `text` column `x` has a second column `x_nul` (`int4[]`): PostgreSQL text cannot hold U+0000, so it is written as U+FFFD, and `x_nul` has the positions, counted from 0. In Neo4j, `date` and `json` are text, and a null is a missing property.

Offsets (`start`, `end`) count characters (code points) of `documents.text` from 0, and `end` is the character after the last.

## Rules: who sees a row

Each table has a rule. It decides what a view holds and what a PostgreSQL full export shows a reader.

| Rule | A row is seen by |
|---|---|
| `all` | everybody |
| `doc` | who may see the document `doc_id` |
| `docs` | who may see both documents, `from_doc` and `to_doc` |
| `held` | who may see the document `doc_id` and holds `principal`; to others the row would tell who else may see the document |
| `node` | who sees a row of the node in node_parts |
| `edge` | who may see all documents of the edge in edge_sources and sees both of its nodes |
| `owner` | only the owner of the store |

## Tables

### The export itself

#### `export`

Key: `format_version`. Rule: `all`.

| Column | Type | Meaning |
|---|---|---|
| `format_version` | text | the version of this format, `1.0` |
| `scope` | text | `full`, or `view` (what one user may see) |
| `corpus` | text, or null | the corpus name that the units, tables or graph build states; null when the store has none of them |
| `acl_synced_at` | text | when the access list that the export has was made |
| `access_enforced` | bool | `true` only for a full export to PostgreSQL; `false` for a view (a view has no row rules to enforce) and for the other three systems (see "Who can read what") |
| `complete` | bool | set last; an export without `true` here cannot be imported |

### Documents, validity and access

#### `documents`

Key: `doc_id`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `doc_id` | text | SHA-256 of the document's bytes |
| `uri` | text | where the document came from |
| `format` | text | `md`, `txt`, `html`, `xml`, `pdf`, `json` or `csv` |
| `source_version` | text | the version that the source states |
| `license` | text, or null | licence of the source, when stated |
| `text` | text | the canonical text; every offset in the export counts characters of it |
| `raw` | bytes | the document's bytes |
| `text_length` | int | characters in `text` |
| `byte_length` | int | bytes in `raw` |
| `text_sha256` | text | SHA-256 of `text` as UTF-8 |
| `extractor` | text | what made the text |
| `parser` | text | what made the elements |

#### `elements`

Key: `element_id`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `element_id` | text | SHA-256 of the document id, type, start and end |
| `doc_id` | text | the document |
| `parent_id` | text, or null | the section that holds it; null at the top |
| `order` | int | place in the document |
| `type` | text | `section`, `heading`, `paragraph`, `list_item`, `table`, `code` or `record` |
| `level` | int, or null | heading level, where there is one |
| `title` | text, or null | the title, where there is one |
| `start` | int | first character in `documents.text`, counted from 0 |
| `end` | int | the character after the last |
| `page` | int, or null | page, for a PDF |
| `confidence` | float | the parser's confidence, 0 to 1 |
| `text_sha256` | text | SHA-256 of the element's text |
| `rest` | json | the record's other fields |

#### `validity`

Key: `doc_id`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `doc_id` | text | the document |
| `chain_id` | text, or null | the version chain; null when the document has none |
| `version_label` | text | the version's label |
| `status` | text | `codified`, `final_rule`, `temporary_rule`, `proposed_rule`, `notice`, `guidance` or `unknown` |
| `valid_from` | date, or null | first day in force |
| `valid_to` | date, or null | first day no longer in force |
| `validity_basis` | text | where the dates came from |
| `supersedes` | text, or null | `doc_id` of the version before |
| `superseded_by` | text, or null | `doc_id` of the version after |
| `jurisdiction` | text, or null | jurisdiction |
| `issuer` | text, or null | issuing body |
| `authority_tier` | int, or null | 1 (highest) to 4 |
| `provenance` | json | where each of these fields came from. For an end date that a decision gave, the source is `curation`; the proposal is in `validity_private` |

#### `validity_private`

Key: `doc_id`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `doc_id` | text | the document |
| `curated_by` | text | the proposal that gave the end date |

#### `access`

Key: `doc_id`, `principal`. Rule: `held`.

| Column | Type | Meaning |
|---|---|---|
| `doc_id` | text | the document |
| `principal` | text | a principal that may read it |

#### `members`

Key: `user`, `principal`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `user` | text | a user of the store's directory |
| `principal` | text | a principal that the user holds |

### Typed tables

#### `table_rows`

Key: `table`, `row_id`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `table` | text | the typed table |
| `row_id` | text | SHA-256 of the row's stored line |
| `doc_id` | text | the document that the row came from |
| `data` | json | the row's plain values, column by column |

#### `value_sources`

Key: `table`, `row_id`, `column`, `item`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `table` | text | the typed table |
| `row_id` | text | the row in `table_rows` |
| `column` | text | the column of the value |
| `item` | int | 0 for a column with one value; 1, 2, ... for the values of a list |
| `doc_id` | text | the document that the value came from |
| `start` | int, or null | first character of the source span in `documents.text`; null when the value has no span |
| `end` | int, or null | the character after the last; null with `start` |
| `spec_id` | text | the rule or prompt that extracted the value |
| `status` | text, or null | the check status of the value, when it has one |
| `null_reason` | text, or null | why the value is empty, when it is |
| `quote` | text, or null | the exact text of the span, for values that a model extracted |
| `regex_agrees` | bool, or null | whether the code check agrees with the model's value, when there is one |
| `checks_failed` | json | the checks that the value failed |

### Units

#### `units`

Key: `unit_id`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `unit_id` | text | the unit's id |
| `type` | text | `rule_card`, `procedure`, `concept`, `faq` or `table_record` |
| `doc_id` | text | the document |
| `title` | text | title |
| `canonical_ref` | text | the reference that names what the unit is about |
| `text` | text, or null | the unit's main text: a rule's text, a concept's definition, a table record's description, a procedure's "when to use", an FAQ's answer; null where the unit has none |
| `status` | text | validity status, as in `validity` |
| `effective_from` | date, or null | first day in force |
| `effective_to` | date, or null | first day no longer in force |
| `chain` | text, or null | version chain |
| `jurisdiction` | text, or null | jurisdiction |
| `owner` | text, or null | who owns the content |
| `verifier` | text, or null | who verified it |
| `authority_tier` | int, or null | 1 (highest) to 4 |
| `review_due` | date, or null | when a review is due |
| `last_verified_at` | date, or null | when it was last verified |
| `curated` | bool | whether a decision changed this unit (the proposals are in `unit_private`) |
| `version` | text | the unit's version |
| `contract` | text | the unit type and contract version, `type@version` |
| `text_sha256` | text | hash of the unit's text |
| `compiler` | text | what built the unit |
| `prompt_version` | text, or null | prompt version, for a unit that a model wrote |
| `served_model` | text, or null | model that answered, for a unit that a model wrote |
| `pointer_in_doc` | bool, or null | for a unit with a pointer, whether the pointer names the unit's own document; null without a pointer |
| `heading_path` | json | the headings above the unit |
| `rest` | json | the unit's other body fields |

#### `unit_sources`

Key: `unit_id`, `item`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `unit_id` | text | the unit |
| `item` | int | place of the span in the unit's list, from 0 |
| `doc_id` | text | the document (the unit's own) |
| `start` | int | first character of the quoted span in `documents.text` |
| `end` | int | the character after the last |
| `spec_id` | text | the rule or prompt that took the span |

#### `unit_links`

Key: `link_id`. Rule: `docs`.

| Column | Type | Meaning |
|---|---|---|
| `link_id` | text | SHA-256 of from, relation, reference text, to, span and the count of equal ones before it |
| `from_unit` | text | the unit that links |
| `from_doc` | text | its document |
| `relation` | text | `supersedes`, `superseded_by`, `closure:<relation>`, `cross_ref`, `defined_term`, `broader` or `narrower` |
| `ref` | text, or null | the reference text of a closure entry; null for the other relations |
| `to_unit` | text, or null | the unit linked to; null when the link is to a document only |
| `to_doc` | text | the document of the target |
| `start` | int, or null | for a closure entry, first character of its span in the text of `to_doc`; else null |
| `end` | int, or null | the character after the last; null with `start` |

#### `unit_private`

Key: `unit_id`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `unit_id` | text | the unit |
| `tables_id` | text, or null | the tables build that the unit names |
| `pointer_tables_id` | text, or null | the tables build that its pointer names |
| `meta_sha256` | text | hash of the unit's metadata |
| `cache_key_sha256` | text, or null | key of the saved model reply, for a unit that a model wrote |
| `curated_by` | json | the proposals that changed the unit |
| `aids` | json | search aids: labels, keywords, problem abstractions, trigger examples |
| `resolutions` | json, or null | how each cross-reference of the unit was resolved, in order; null when it has none |

### Graph

#### `nodes`

Key: `node_id`. Rule: `node`.

| Column | Type | Meaning |
|---|---|---|
| `node_id` | text | the graph node |
| `kind` | text | its kind |

#### `node_parts`

Key: `node_id`, `doc_id`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `node_id` | text | the node |
| `doc_id` | text | a document that mentions it |
| `labels` | json | the labels that this document gives it |
| `unit_id` | text, or null | the unit that the node's attributes name, in this document |
| `names_doc` | bool | whether the attributes name this document |
| `rest` | json | the other attributes that this document gives |

#### `node_sources`

Key: `node_id`, `doc_id`, `item`. Rule: `doc`.

| Column | Type | Meaning |
|---|---|---|
| `node_id` | text | the node |
| `doc_id` | text | the document |
| `item` | int | place in the list of spans, from 0 |
| `start` | int | first character of the span in `documents.text` |
| `end` | int | the character after the last |

#### `edges`

Key: `edge_id`, `recorded_from`. Rule: `edge`.

| Column | Type | Meaning |
|---|---|---|
| `edge_id` | text | the relation |
| `recorded_from` | int | the graph build in which it was recorded |
| `recorded_to` | int, or null | the build in which it was withdrawn; null while it holds |
| `predicate` | text | what the relation says |
| `src` | text | node it starts at |
| `dst` | text | node it ends at |
| `valid_from` | date, or null | first day it holds |
| `valid_to` | date, or null | first day it no longer holds |
| `valid_reason` | text | `envelope` (the dates of the document) or `no_valid_time` |

#### `edge_sources`

Key: `edge_id`, `recorded_from`, `item`. Rule: `edge`.

| Column | Type | Meaning |
|---|---|---|
| `edge_id` | text | the relation |
| `recorded_from` | int | with `edge_id`, the row of `edges` |
| `item` | int | place in the list of spans, from 0 |
| `doc_id` | text | the document |
| `start` | int | first character of the span in `documents.text` |
| `end` | int | the character after the last |

### Owner's records

#### `pages`

Key: `page_id`, `item`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `page_id` | text | the page of the graph |
| `item` | int | place of the claim on the page, from 0 |
| `concept_id` | text | the concept of the page |
| `title` | text | the page's title |
| `kind` | text | kind of claim |
| `text` | text | the stored text of the claim |
| `doc_id` | text | the document of the claim |
| `start` | int | first character of the claim in `documents.text` |
| `end` | int | the character after the last |
| `via` | text, or null | the relation or node through which the claim is there |
| `cite` | text | a citation |
| `other` | text, or null | the other end of the relation |
| `keys` | json | label keys of the concept, for a claim named in a title |

#### `names`

Key: `name`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `name` | text | a name in the graph's lexicon |
| `node_ids` | json | the nodes that have it |

#### `duplicates`

Key: `overlay`, `chunk_id`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `overlay` | text | the duplicates file |
| `chunk_id` | text | a passage |
| `cluster_id` | text | its cluster of near-duplicates |
| `kind` | text | `exact` (one text) or `near` |
| `min_jaccard` | float | lowest similarity (Jaccard) in the cluster |
| `edges` | json | the passages before it that it is like, each with the similarity |

#### `proposals`

Key: `proposal_id`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `proposal_id` | text | id of the proposed repair |
| `kind` | text | kind of repair |
| `target` | json | what it changes |
| `change` | json | the change |
| `evidence` | json | the spans given as evidence |
| `answers` | text, or null | the finding or gap that it answers |
| `proposer` | text | who proposed it |
| `via` | text | `cli`, `suggest` or `mcp` |
| `proposed_at` | text | when |
| `reason` | text, or null | why |
| `in_force` | bool | whether the decision set in force holds it |
| `decision_sets` | json | the decision sets that hold it |

#### `decision_log`

Key: `line`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `line` | int | line number in the log, from 1 |
| `proposal_id` | text | the proposal |
| `action` | text | `approve`, `reject` or `withdraw` |
| `steward` | text | who decided |
| `note` | text | the note |
| `decided_at` | text | when |
| `self_approved` | bool | whether the proposer approved it |

#### `gaps`

Key: `line`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `line` | int | line number in the gap log, from 1 |
| `kind` | text | kind of entry |
| `at` | text | when |
| `rest` | json | the entry's other fields |

#### `positions`

Key: `list`, `id`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `list` | text | the list: `unit_links`, or `table_rows/<table>` |
| `id` | text | a `link_id` or a `row_id` |
| `position` | int | its place in the stored list, where sorting does not give it back |

#### `store_files`

Key: `path`. Rule: `owner`.

| Column | Type | Meaning |
|---|---|---|
| `path` | text | path of a small file in the store: heads, manifests, reports, the curation state, stewards, headers, and the owner's access files |
| `bytes` | bytes | the file |

### Tables of the build from before repairs

While repairs are in force, a store holds two builds. The tables above hold the one that the tools serve. These hold the other, with the columns and keys of the table they are named after. All of them are for the owner only (rule `owner`), and they are empty when no repair is in force.

| Table | As | Columns |
|---|---|---|
| `base_validity` | `validity` | `doc_id`, `chain_id`, `version_label`, `status`, `valid_from`, `valid_to`, `validity_basis`, `supersedes`, `superseded_by`, `jurisdiction`, `issuer`, `authority_tier`, `provenance` |
| `base_units` | `units` | `unit_id`, `type`, `doc_id`, `title`, `canonical_ref`, `text`, `status`, `effective_from`, `effective_to`, `chain`, `jurisdiction`, `owner`, `verifier`, `authority_tier`, `review_due`, `last_verified_at`, `curated`, `version`, `contract`, `text_sha256`, `compiler`, `prompt_version`, `served_model`, `pointer_in_doc`, `heading_path`, `rest` |
| `base_unit_sources` | `unit_sources` | `unit_id`, `item`, `doc_id`, `start`, `end`, `spec_id` |
| `base_unit_links` | `unit_links` | `link_id`, `from_unit`, `from_doc`, `relation`, `ref`, `to_unit`, `to_doc`, `start`, `end` |
| `base_unit_private` | `unit_private` | `unit_id`, `tables_id`, `pointer_tables_id`, `meta_sha256`, `cache_key_sha256`, `curated_by`, `aids`, `resolutions` |
| `base_nodes` | `nodes` | `node_id`, `kind` |
| `base_node_parts` | `node_parts` | `node_id`, `doc_id`, `labels`, `unit_id`, `names_doc`, `rest` |
| `base_node_sources` | `node_sources` | `node_id`, `doc_id`, `item`, `start`, `end` |
| `base_edges` | `edges` | `edge_id`, `recorded_from`, `recorded_to`, `predicate`, `src`, `dst`, `valid_from`, `valid_to`, `valid_reason` |
| `base_edge_sources` | `edge_sources` | `edge_id`, `recorded_from`, `item`, `doc_id`, `start`, `end` |
| `base_pages` | `pages` | `page_id`, `item`, `concept_id`, `title`, `kind`, `text`, `doc_id`, `start`, `end`, `via`, `cite`, `other`, `keys` |
| `base_names` | `names` | `name`, `node_ids` |
| `base_positions` | `positions` | `list`, `id`, `position` |

### The export's ids

#### `identity`

Key: `exchange_id`. Rule: `owner`. One row. A view has `exchange_id` only; its other columns are null.

| Column | Type | Meaning |
|---|---|---|
| `exchange_id` | text | the id of the export (see above) |
| `tables` | json, or null | number of rows and digest of each table; null in a view |
| `snapshot` | text, or null | the store's snapshot |
| `acl_snapshot` | text, or null | the access list in use |
| `applicability` | text, or null | the validity overlay that the tools serve |
| `duplicates` | json, or null | hashes of the duplicates files |
| `tables_id` | text, or null | the tables build |
| `units_id` | text, or null | the units build |
| `graph_id` | text, or null | the graph build |
| `curation` | text, or null | the decision set in force |
| `decision_sets` | json, or null | all decision sets |
| `base_applicability` | text, or null | the validity overlay from before the decisions |
| `base_units_id` | text, or null | the units build from before the decisions |
| `base_graph_id` | text, or null | the graph build from before the decisions |
| `search_settings` | json, or null | settings of the search index, without its path on the machine |

## Who can read what

| Target | What protects a full export |
|---|---|
| PostgreSQL | Row rules that the export makes. A login role sees only what the user may see to whom the owner maps it |
| DuckLake | Nothing. Whoever can open the directory reads all of it |
| Iceberg | Nothing. Whoever can open the directory reads all of it |
| Neo4j | Nothing. Whoever can query the database reads all of it |

A view (`--as USER`) holds only what that user may see at the time of the export. Nothing in DuckLake, Iceberg or Neo4j limits who reads the view itself. A view in PostgreSQL has no row rules and grants nothing: the role that made it reads it, and whoever is granted it reads all of it. Its `export.access_enforced` is therefore `false` — a view holds no row rules to enforce.

**An export keeps the access list of its moment.** A permission that is withdrawn later is not withdrawn in it. `export.acl_synced_at` gives the time of the list. Delete the export and make a new one.

A view can show that something changed which is hidden, in four known cases. They are listed in [`../results/phase6b/README.md`](../results/phase6b/README.md).

### PostgreSQL row rules

- PostgreSQL 16 or later is needed. The rules were checked on 16 only: a newer major is refused unless `ADR_PG_ALLOW_UNTESTED=1` is set, which prints a warning.
- The export creates the table `reader_roles (role, user_name)`, empty, and no login and no password. The owner maps a login role to a user of the store:

  ```sql
  INSERT INTO "<schema>".reader_roles VALUES ('<login role>', '<user of the store>');
  ```

  Without a mapping a role sees the `export` row only. The mapping goes by `session_user`, so `SET ROLE` changes nothing.
- The rules do not hold for superusers, the owner of the export, roles with BYPASSRLS or REPLICATION or access to the server's files, or members of such roles.
- Every login of the database can find out how many rows and bytes each table has, and how many rows have an empty field or a yes/no value, hidden ones included.
- Make no index on the tables that readers see and set no statistics for their columns: either tells readers what is in hidden rows.
- A dropped and remade role keeps its line in `reader_roles`; do not give a mapped role's name to another person. Readers should not run one another's functions or views.

## Opening an export

Open an export from a source that you trust. `adr import` looks at a copy before it reads it; your own client does not.

### DuckLake

`WHERE` holds `catalog.ducklake` and Parquet files in `data/`. The catalog notes the full path of `data/`, so a moved or copied export needs the path that it has now:

```sql
INSTALL ducklake;
LOAD ducklake;
ATTACH 'ducklake:/path/to/WHERE/catalog.ducklake' AS lake
  (DATA_PATH '/path/to/WHERE/data', OVERRIDE_DATA_PATH true, READ_ONLY);
```

The tables are `lake.main.<table>`.

### Apache Iceberg

`WHERE` holds `catalog.db`, a catalog in SQLite with the catalog name and namespace `adr`, and the tables in `data/`:

```python
from pyiceberg.catalog.sql import SqlCatalog

catalog = SqlCatalog("adr", uri="sqlite:////path/to/WHERE/catalog.db")
table = catalog.load_table("adr.value_sources")
```

Every file of an Iceberg table names the next by its full path, so a moved copy needs a path mapping. `adr import` maps the paths itself. Other programs have no option for it: use an Iceberg export where it was written.

### PostgreSQL

The tables are in the schema `WHERE` of the database that the `PG*` variables named. Log in with a mapped role (above), or as the owner.

### Neo4j

The tables are in the database `WHERE` of the server at `NEO4J_URI` (login in `NEO4J_USERNAME` and `NEO4J_PASSWORD`; the community edition has one database, `neo4j`). Neo4j protects nothing.

Each row is a node with the table as its label (`Document`, `ValueSource`, `Unit`, ...; tables from before repairs have the prefix `Base`), and the columns are its properties. `unit_links` rows are relations `LINKS` between `Unit` nodes, and `edges` rows are relations `EDGE` between `Node` nodes (`BASE_LINKS`, `BASE_EDGE` from before repairs). `from_unit`, `to_unit`, `src` and `dst` are the ends of these relations and not properties. A link to what is no unit of the export goes to the `Document` of `to_doc`. The export takes the whole database: it must have no node at the start, and nothing else should write to it.

## Example: where did this value come from?

Each query takes a row of a typed table and gives, for each of its values, the source document, the span, the spec that extracted it, and the quoted text. Replace `<table>` and `<row_id>` (from `table_rows`).

### DuckLake

```sql
SELECT v."column", v.item, d.uri, v."start", v."end", v.spec_id, v.status,
       substr(d.text, v."start" + 1, v."end" - v."start") AS quoted
FROM lake.main.value_sources v
LEFT JOIN lake.main.documents d ON d.doc_id = v.doc_id
WHERE v."table" = '<table>' AND v.row_id = '<row_id>'
ORDER BY v."column", v.item;
```

### Apache Iceberg

Iceberg has no query language of its own for a join or a substring, so the span is cut in Python:

```python
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.expressions import And, EqualTo, In

catalog = SqlCatalog("adr", uri="sqlite:////path/to/WHERE/catalog.db")
values = catalog.load_table("adr.value_sources").scan(
    row_filter=And(EqualTo("table", "<table>"), EqualTo("row_id", "<row_id>"))).to_arrow().to_pylist()
documents = {d["doc_id"]: d for d in catalog.load_table("adr.documents").scan(
    row_filter=In("doc_id", {v["doc_id"] for v in values}),
    selected_fields=("doc_id", "uri", "text")).to_arrow().to_pylist()}
for v in sorted(values, key=lambda v: (v["column"], v["item"])):
    d = documents[v["doc_id"]]
    quoted = None if v["start"] is None else d["text"][v["start"]:v["end"]]
    print(v["column"], v["item"], d["uri"], v["start"], v["end"], v["spec_id"], v["status"], quoted)
```

### PostgreSQL

Replace `<schema>` too. A mapped reader gets the rows of documents that their user may see. Where the text had U+0000, the quoted span has U+FFFD.

```sql
SELECT v."column", v.item, d.uri, v."start", v."end", v.spec_id, v.status,
       substring(d.text FROM (v."start" + 1)::int FOR (v."end" - v."start")::int) AS quoted
FROM "<schema>".value_sources v
LEFT JOIN "<schema>".documents d ON d.doc_id = v.doc_id
WHERE v."table" = '<table>' AND v.row_id = '<row_id>'
ORDER BY v."column", v.item;
```

### Neo4j

```cypher
MATCH (v:ValueSource {`table`: '<table>', row_id: '<row_id>'})
OPTIONAL MATCH (d:Document {doc_id: v.doc_id})
RETURN v.`column` AS `column`, v.item AS item, d.uri AS uri, v.`start` AS `start`,
       v.`end` AS `end`, v.spec_id AS spec_id, v.status AS status,
       CASE WHEN v.`start` IS NOT NULL
            THEN substring(d.text, v.`start`, v.`end` - v.`start`) END AS quoted
ORDER BY `column`, item;
```
