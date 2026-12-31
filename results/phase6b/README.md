# Phase 6B results: export and import

A store can be written to DuckLake, Apache Iceberg, PostgreSQL or Neo4j and read back. The design and its bars are in [`2026-12-31-phase6b-export-design.md`](../../docs/superpowers/specs/2026-12-31-phase6b-export-design.md) (§9 has the criteria), the format in [`docs/exchange-format.md`](../../docs/exchange-format.md). The numbers below are those of [`exchange.json`](exchange.json), one row per criterion and store. No model was called.

**The 30 rows: 23 pass, 7 are "not measured", 0 fail.** "Not measured" means that the row is not a pass: the criterion was not measured, or only part of it was. The 7 are A1 on all three stores, E3 on all three, and W1.

Some rows that pass cover less than their bar asks (D1, D2, A2), and one part of A1's bar is known not to be met. Both are set out below.

The stores are the three real ones, gov (with the decisions in force), research and bench; the probes only read them. The users and groups are synthetic. For research and bench only totals are given.

## The criteria

"All four" is DuckLake, Iceberg, PostgreSQL and Neo4j.

| # | Bar (§9) | gov | research | bench | Result, as recorded |
|---|---|---|---|---|---|
| E1 | Full export and import: every file byte-identical, every id the same | pass | pass | pass | All four. 0 files differ, 0 extra, ids equal (1,006, 1,179 and 8,026 files) |
| E2 | Queries in the target's own language read lineage, access and `spec_id` equal to the store's, each quoted span too | pass | pass | pass | All four. 0 differences in lineage, spans and access (33,636, 181,358 and 460 rows) |
| E3 | After indexes and access sync, 100 recorded tool calls: 0 differences, equal index fingerprints | not measured | not measured | not measured | See below |
| E4 | The same `exchange_id` twice and in all four systems | pass | pass | pass | All four |
| A1 | A view equals a second, separate filter; 0 hidden ids, principals, titles or names in any byte | not measured | not measured | not measured | View equality only: 0 users differ (21, 20 and 20 users). See below |
| A2 | PostgreSQL: a role sees its view; 0 leaks in at least 500 attempts | pass | pass | pass | 21, 20 and 20 roles; 0 roles differ, 0 hidden documents seen; a removed row rule was caught. See below |
| A3 | No scope, both scopes, unknown user, missing, broken or stale access list, wrong access files: all refused | pass | pass | pass | 8 of 8 refused, nothing written |
| D1 | At least 40 changes per system, every import refused, nothing left | not run | not run | pass | **bench and DuckLake only:** 40 of 40 refused, 0 stores left. See below |
| D2 | A stop at every write step of export and import: no unfinished export imports, no store is left | not run | not run | pass | **bench and DuckLake, export steps only:** 64 stops, 0 importable, 0 stores left. See below |
| W1 | Both kinds of stuck repair, at least 10 each, and 10 hidden but not stuck | not measured | | | Partly measured. See below |
| R1 | The 6A comparison against the code before 6B: 0 differences in ids, bytes, tool results and prompts | pass | pass | pass | 0 differences (470, 353 and 389 compared) |
| T1 | Full export plus import of gov, each system, on 4 cores: at most 10 minutes | pass | pass | pass | All four. gov 159 to 241 s; research 65 to 109 s and bench 28 to 46 s (the bar is for gov). The Neo4j timings ran while another measurement was still running |

## What the rows leave open

### E3: the imported store's tool calls were not replayed

The indexes of the three real stores are dense. To build them again on the import means to embed the chunks, which is a model call, and this project's rules for the phase allow none. This is a limit of the environment in which it was measured. It is not a pass.

### A1: partly measured, and one part of the bar is not met

- **Measured on the real stores:** every user's view equals a second filter that reads the store's own files and shares no code with the exporter: 0 differences for all 21, 20 and 20 users.
- **Not re-run on the real stores:** the search of every byte for hidden ids, principals, titles and names, and writing the view to a system and reading it back. A whole view is too large to repeat there. So the three rows are "not measured".
- **On the gov fixture store** the full probe (view equality, byte search, round trip for three users) passes, with DuckLake only ([`tests/test_probes_exchange.py`](../../tests/test_probes_exchange.py)).
- **Not met in four known cases.** §9 also asks that hidden documents can be changed and everything rebuilt while a view's rows stay the same. They do not in these cases, which [`tests/exchange/test_scope.py`](../../tests/exchange/test_scope.py) keeps as strict expected failures. The tools show the same. The bar was not changed, and whether to change the builders is open:
  1. The build numbers of relations count builds of the whole graph, so a build for a hidden document raises later numbers that a user sees.
  2. A typed table has one row per key: a hidden catalogue with the same rows takes a visible catalogue's rows.
  3. A citation needs all its evidence: a hidden catalogue that lists a paper hides the citation.
  4. A hidden catalogue that was there for one build leaves a visible citation withdrawn and made again in the history.

### A2: what "0 leaks" covers

The row reads, on each real store, 14 tables as each mapped role and compares them with the user's view. gov and bench, which the bar names, make 574 such reads. The row does not record a number of attempts. Writes, role changes, functions and error messages were tried on fixture stores ([`tests/exchange/test_postgres.py`](../../tests/exchange/test_postgres.py)), not on the real ones. PostgreSQL 16 is the only version tried.

### D1 and D2: what was run where

The two rows in `exchange.json` are a check on real data: the bench store with DuckLake. The D2 row stops the export at each of its write steps. It does not stop the import.

On fixture stores, in CI, the shared test set ([`tests/exchange/backend_suite.py`](../../tests/exchange/backend_suite.py)) runs for DuckLake, Iceberg and PostgreSQL:

- D1: one change per table (40) on the gov fixture, for each of the three. Each import is refused and nothing is left.
- D2, export: a kill before each write step, on a small store of loose files, for each of the three.
- D2, import: a kill before each write step for Iceberg only. For DuckLake and PostgreSQL the import is stopped at every fifth step and the last three. The import's steps are the same for all systems.

So D2's "every write step of export and import" was not run in full for DuckLake and PostgreSQL. The probe tests run D1 and D2 on the gov fixture with DuckLake only.

**Neo4j** has one database, so D2's way of running stops side by side does not apply, and no Neo4j row of D1 or D2 is in `exchange.json`. The shared test set covers it, one stop after another, but **Neo4j is not tested in CI**: its tests need a server (a large download) and run with `-m neo4j`. This is weaker than the others.

### W1: stuck repairs

Measured on scratch curation stores (test fixtures, although the row is filed under gov):

- finding gone: 10 of 10 stuck repairs withdrawn;
- hidden but not stuck: 10 of 10 refused in the words for an unknown id;
- 0 content shown to a steward who may not see it.

The second kind of stuck repair, its document gone, and the return to the base ids after a withdrawal were not measured by the probe. They rest on one committed test, `test_a_repair_whose_document_left_the_store_is_stuck_and_can_be_withdrawn` in [`tests/store/test_curation_apply.py`](../../tests/store/test_curation_apply.py), which covers one case, not the ten that the bar asks for. The `base_ids_back: true` in the row's counts is set by the probe and is not a measurement of it.

## Limits

From §13 of the design:

- The users and groups are synthetic, so A1 and A2 say nothing about a real directory.
- One version of each system was tried, on one machine, with local files. Cloud storage and a remote Iceberg catalog were not.
- The largest store has 2,000 documents. Nothing is shown about much larger ones.
- Demand for such exports is assumed, not measured.
- No real store has tables built by a model at present, so `spec_id` is checked on the code-made tables and on fixtures of the model-made ones.

Also:

- Only PostgreSQL enforces access. A full copy in DuckLake, Iceberg or Neo4j protects nothing, and an export keeps the access list of its moment ([who can read what](../../docs/exchange-format.md#who-can-read-what)).
- The export does not force its files to disk, so a power cut is not covered.
- A store with a tool catalog or rule bindings cannot be exported yet. None of the three has either.
- An Iceberg export can be used by other programs only where it was written.

## Run it again

```bash
adr-eval export --criterion E1 --store <store> --to ducklake --to iceberg --scratch <dir> --out <dir>
```
