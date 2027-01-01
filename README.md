# agent-data-retrieval

> **Status: work in progress.** This repository is under active development and is not
> ready for use. So far it contains the research, the design, the Phase 0 evaluation
> harness, a recorded baseline, the Phase 1 evidence store with its `adr` tools, Phase 2:
> applicability filters, permissions, tools as data and an MCP server, and Phase 3, the typed
> database (merged, #8): 13 of its 15 exit criteria pass, and two (Q2 and E1) fail. Phase 4,
> knowledge units: Part 4A is measured (the procedure criterion R2 passes, the rule criterion R1
> fails), and Part 4B waits for approval to run; Phase 5's Part 5A is measured and keeps no layer; Phase 6's
> Part 6A, audit and repair, is measured and merged (#10), Part 6B, store export and import, is built and
> measured (23 result rows pass, 7 are not measured), and Part 6C is not designed yet. Interfaces, file formats and
> results may change without notice.

An all-in-one toolkit that turns unstructured documents and tools into a data lake that AI
agents can retrieve from deterministically, built on schema engineering and graph
engineering. It targets domain-specific and rare knowledge, where general-purpose search
is weakest.

**To review the project end to end** (objective, logic, implementation, tests, results and
adoption), open [`reports/agent-data-retrieval-status.html`](reports/agent-data-retrieval-status.html)
in a browser; Part 0 is the overview.

## Vision

An agent that answers a question about a rule, a procedure or an obscure fact should get
the same, best-supported evidence every time, and be able to show where it came from.

Today most retrieval stacks are tuned for popular knowledge, return different results from
run to run, and cannot say which version of which document an answer rests on. This project
aims for the opposite: one open toolkit that compiles any raw material into versioned data
products, turns each question into a structured query over those products, and retrieves
from a pinned snapshot so that the same question on the same data always returns the same
result, with every answer traceable to a stored span.

## Objectives

| Goal | What it means |
|---|---|
| **G1 Compile** | From raw documents in any form, build the data products that make later search work: a data lake of evidence with hashes and character spans, typed tables, typed relations, searchable knowledge units (rules, procedures, concepts, FAQs) and tool records. |
| **G2 Query understanding** | From a user's input, produce the structured form that best matches the G1 data products: which store, which operation, which filters and entities, and as of which date. |
| **G3 Retrieval** | Deterministically retrieve the best related results from those products, with quality measured separately for domain-specific and rare knowledge. |

Two terms are used precisely:

- **Deterministic** means: identical question + identical data snapshot ⇒ identical
  results. This is guaranteed by construction (pinned snapshots, fixed tie-breaks, no
  language-model call inside retrieval) and tested on every run.
- **Best related result** cannot be proven, only measured. That is why the evaluation
  harness comes first: every later component is accepted only if it beats the recorded
  baseline on its track without breaking determinism.

## Progress at a glance

```mermaid
flowchart LR
    P0["Phase 0<br/>Evaluation first<br/>✅ merged"]
    P1["Phase 1<br/>Evidence store<br/>✅ built and measured<br/>baseline kept"]
    P2["Phase 2<br/>Permissions and<br/>applicability<br/>✅ merged"]
    P3["Phase 3<br/>Typed database<br/>✅ merged<br/>13 of 15 criteria pass"]
    P4["Phase 4<br/>Knowledge units<br/>🟡 4A measured<br/>4B awaits approval"]
    P5["Phase 5<br/>Graph and<br/>navigation<br/>🟡 5A measured<br/>no layer kept"]
    P6["Phase 6<br/>Closed loop and<br/>governance<br/>🟡 6A, 6B measured<br/>6C not designed"]
    P0 --> P1 --> P2
    P2 --> P3 --> P5
    P2 --> P4 --> P5
    P5 --> P6
    classDef done fill:#d8f0e3,stroke:#1d7a4f,color:#0b3d27
    classDef active fill:#fff1cc,stroke:#a86b00,color:#4a3000
    class P0,P1,P2 done
    class P3,P4,P5,P6 active
```

| Phase | What it delivers | Status | Steps done | Progress |
|---|---|---|---|---|
| 0. Evaluation first | Golden question sets, the evaluation harness, a recorded baseline | ✅ Merged | 12 of 12 | `██████████` |
| 1. Evidence store | Record format, content-addressed store, structure-led chunks, hybrid search tools | ✅ Built and measured ([results](results/phase1/README.md)) | 6 of 6 | `██████████` |
| 2. Permissions and applicability | Access control on every record, version and validity filters, tools as data, an MCP server | ✅ Merged (#7) ([results](results/phase2/README.md)) | 13 of 13 | `██████████` |
| 3. Typed database | Grounded extraction into typed tables, guarded SQL, identical rebuilds | ✅ Merged (#8, [results](results/phase3/README.md)): 13 of 15 criteria pass; Q2 and E1 fail | 12 of 12 | `██████████` |
| 4. Knowledge units | Rules, procedures and concepts as searchable records with citations | 🟡 Part 4A measured ([results](results/phase4/README.md)): R2 passes, R1 fails, and U2 is below its bar. Part 4B (rule bindings, the gate and the simulation) has not run and waits for approval | 21 of 23 | `█████████░` |
| 5. Graph and navigation | Statement graph and navigation tree, kept only if they beat Phases 1–4 | 🟡 Part 5A measured ([results](results/phase5/README.md)): the builds pass their checks, but K2 fails and all five layers are dropped (off by default). Part 5B not run | 16 of 16 | `██████████` |
| 6. Closed loop and governance | Audits, gap mining, exporters, a public harness | 🟡 Part 6A, audit and repair, merged (#10, [results](results/phase6/README.md)): 11 of 12 criteria pass; A4 passes on gov and is not measured on the other two stores. The 26 errors found in the gov store are [decided and applied](results/phase6/gov-decisions/README.md). Part 6B, store export and import, is built and measured ([results](results/phase6b/README.md)): 23 result rows pass, 7 are not measured (E3, A1 and W1), 0 fail. 6C (public harness) is not designed | 13 of 13 (6A), 8 of 8 (6B) | `███████░░░` |

Phases 3 and 4 can run in parallel. "Steps" are the steps in each phase's implementation plan,
so a bar shows work done, not quality reached: a phase counts as done only when its exit
criteria pass.

### Phase 1 steps

| # | Step | Purpose | Status |
|---|---|---|---|
| 1 | Metric definitions version 2 | Scoring rules that do not reward the wrong thing, settled before anything is measured against them | ✅ Merged ([`results/README.md`](results/README.md)) |
| 2 | Record format, structure parsers, store | A lossless, content-addressed record of every document and its sections | ✅ Built; 2,425 documents round-trip losslessly |
| 3 | Structure-led chunks | Chunks that follow headings and carry a breadcrumb | ✅ Built; a 1% edit re-embeds at most 0.6% of chunks |
| 4 | Retrieval over the store | Breadcrumb-weighted keyword search, dense search, an optional reranker | ✅ Built; reranker switched off (it lowers quality) |
| 5 | `search`, `read` and `grep` tools | The interface agents call, with a retrieval log | ✅ Built (`adr ingest`, `index`, `search`, `read`, `grep`) |
| 6 | Measure against the baseline | Keep each component only if it beats the baseline | ✅ Measured: level with the baseline, not better, so the baseline stays the reference ([`results/phase1/README.md`](results/phase1/README.md)) |

Design: [`docs/superpowers/specs/2026-11-13-phase1-evidence-store-design.md`](docs/superpowers/specs/2026-11-13-phase1-evidence-store-design.md).
Plan: [`docs/superpowers/plans/2026-11-13-phase1-evidence-store.md`](docs/superpowers/plans/2026-11-13-phase1-evidence-store.md).

### Phase 2 steps

| # | Step | Purpose | Status |
|---|---|---|---|
| 1 | Applicability overlay and deriver | Every document's version chain, validity dates and status, derived from the corpus alone | ✅ Built (`adr applicability derive`) |
| 2 | Filters in the index and the tools | Default search drops superseded versions; `as_of`, status, jurisdiction and tier filters | ✅ Built |
| 3 | Dedup overlay and collapse | Exact and near copies (MinHash, Jaccard ≥ 0.90) shown once, with their alternates | ✅ Built (`adr dedup build`) |
| 4 | Harness `as_of`, Phase 2 configurations, temporal probes | Dated questions searched as of their date; the five configurations of the design | ✅ Built |
| 5 | Measure A1–A6 | Applicability and dedup against Phase 1 | ✅ All six pass ([2A](results/phase2/README.md#2a-applicability-and-duplicates)) |
| 6 | Directory, policy and ACL sync | Synthetic tenants, groups and users; a versioned ACL snapshot synced apart from content | ✅ Built (`adr acl sync`) |
| 7 | Projection, per-view BM25, fail-closed rules, log fields | Each caller searches only their view, with statistics of that view; a broken ACL denies everything | ✅ Built |
| 8 | Leak, equivalence and fail-closed probes; measure B1–B5 | No leak; filtering equals an allowed-only store | ✅ Pass for `search`, `grep`, `read` ([2B](results/phase2/README.md#2b-permissions-content-tools)) |
| 9 | Tool records, adapters, ToolRet catalog | Tools as data: MCP and OpenAPI definitions and 14,059 real tools | ✅ Built (`adr tools ingest`) |
| 10 | Tool index, `search_tools`, `load_tool` | Find and load a few tools instead of the whole catalog, under the same ACL | ✅ Built (`adr tools index`, `adr search-tools`, `adr load-tool`) |
| 11 | Measure C1–C3; B1, B3, B4 for the tool tools | Tool search at least as complete as BM25, with 99.8% less tool context | ✅ All three pass ([2C](results/phase2/README.md#2c-tools-as-data)) |
| 12 | Snapshot handles and the MCP server | Replayable results; the five tools over MCP, one caller per server | ✅ Built (`adr mcp`) |
| 13 | MCP probes, determinism, write-up | B1 through MCP, X1, the Phase 2 results | ✅ Measured ([`results/phase2/README.md`](results/phase2/README.md)) |

Design: [`docs/superpowers/specs/2026-11-16-phase2-design.md`](docs/superpowers/specs/2026-11-16-phase2-design.md).
Plan: [`docs/superpowers/plans/2026-11-16-phase2.md`](docs/superpowers/plans/2026-11-16-phase2.md).

### Phase 3 steps

Part 3A builds typed tables from metadata the corpora already hold, with no model call; part 3B
extracts drawbridge facts from 33 CFR part 117 with a model, inside a budget of 1,500 calls the
user approved.

| # | Step | Purpose | Status |
|---|---|---|---|
| 1 | Contracts, provenance, validator, table overlay | Every value typed, traced to a spec and to a span, in write-once files named by their hash | ✅ Built |
| 2 | 3A loaders for the Federal Register and the papers manifest | Tables from the metadata the corpora already hold | ✅ Built |
| 3 | Entity resolution, eCFR structure, waterway links | Agencies, dockets, CFR parts, waterways, authors, venues and licences as entities, by exact normalised keys | ✅ Built |
| 4 | Query engine and merge gate | `query_table` reproduces the gold record semantics exactly; a new build is promoted only with no regressions | ✅ Built (`adr tables build`, `adr tables gate`) |
| 5 | Guarded SQL and the semantic layer | One read-only, bounded `SELECT` with fixed error messages; `describe_tables` | ✅ Built (`adr sql`) |
| 6 | The three tools under the ACL, with applicability and handles; MCP | Rows inherit document access; hidden equals nonexistent; replayable results | ✅ Built (`adr query`, `adr sql`, `adr mcp`) |
| 7 | Table probes S1–S3 and the MCP leg of D1 | No leak, no write, fail closed, equal to an allowed-only store | ✅ All pass ([access](results/phase3/README.md#access-s1s3-and-d1)) |
| 8 | `p3-typed` in the harness; Q1 with no model call | Answer the frozen count questions from the tables | ✅ Q1 passes: gov 27 of 27, research 26 of 27 ([3A](results/phase3/README.md#3a-metadata-tables-and-q1)) |
| 9 | The 3B extractor, tested with a stub model | Grounded extraction with span checks, a second independent pass, draw matching | ✅ Built (`adr tables extract`) |
| 10 | gov-tables golden generator and the harness's tables mode | New drawbridge questions answered by code from the second pass | ✅ Built (`adr-eval golden tables`) |
| 11 | The 3B run, gov-tables v0.1, Q2, E1, E2, T1–T6 | Measure extraction and the typed answers, 1,411 of 1,500 calls | 🟡 Measured: Q2 fails on accuracy (0.680 < 0.80), E1 fails on two columns; E2 and T1–T6 pass ([3B](results/phase3/README.md#3b-extraction-from-33-cfr-117-and-q2)) |
| 12 | Determinism, the write-up, README and status page | X1 and the Phase 3 results | ✅ X1 passes ([`results/phase3/README.md`](results/phase3/README.md)) |

Design: [`docs/superpowers/specs/2026-11-20-phase3-design.md`](docs/superpowers/specs/2026-11-20-phase3-design.md).
Plan: [`docs/superpowers/plans/2026-11-20-phase3.md`](docs/superpowers/plans/2026-11-20-phase3.md).

## Plan

The roadmap runs from Phase 0 to Phase 6, and each phase is gated. The order follows one principle: build what is hard to
retrofit first. A phase is done only when its exit criteria pass in CI. The criteria are
design targets taken from the research, not results.

| Phase | Scope | Status |
|---|---|---|
| **0. Evaluation first** | Golden question sets over three corpora, an evaluation harness with five tracks (compile, query understanding, retrieval, determinism, end-to-end), and a recorded flat hybrid baseline (BM25 + dense). | **Merged**; three exit items still need outside input (see below) |
| **1. Evidence store and spec core** | Record spec with conformance tests, content-hash registry, per-page parse routing, structure-led chunks, hybrid search with reranking, `search` / `read` / `grep` tools, snapshot-tied indexes. | **Built and measured.** Three exit criteria met, one partly (no bounding boxes), one deferred (parse routing needs layout models), one not applicable. Retrieval is level with the baseline, which stays the reference ([results](results/phase1/README.md)) |
| **2. Permissions, applicability and tools as data** | Access-control principals on every row, version chains, validity and jurisdiction filters, deduplication, tool records ingested from MCP and OpenAPI. | **Merged** (#7). All 16 exit criteria pass, with synthetic tenants and a stdio-only MCP server ([results](results/phase2/README.md)) |
| **3. Typed deterministic database** | Schema contracts, grounded extraction with span checks, entity resolution, a semantic layer with guarded SQL, zero-call rebuilds with identical checksums. | **Merged (#8).** 13 of 15 exit criteria pass; Q2 (accuracy on new drawbridge questions) and E1 (grounding of two columns) fail ([results](results/phase3/README.md)) |
| **4. Knowledge units and enforcement** | Concepts, rule cards with citations, procedure records, FAQ and table records, executable rule bindings behind review and tests. | **Part 4A measured.** Procedures (R2) pass; rules (R1) fail ([results](results/phase4/README.md)). Part 4B, the rule bindings, has not run |
| **5. Graph and navigation layers** | Bitemporal statement graph with typed graph tools, markdown navigation tree, facet taxonomy. Each layer is kept only if it beats the earlier phases on accuracy or tokens. | **Part 5A measured; no layer kept.** The graph agent answers 0.420 of the held-out graph questions exactly, against a 0.90 bar and 0.739 for the earlier tools ([results](results/phase5/README.md)). Part 5B not run |
| **6. Closed loop, interoperability and governance** | Gap mining and audits, spec v1.0, exporters to external catalogs and graph stores, a public neutral harness. | **Part 6A merged (#10)** (gap mining and audits, with repairs that a person approves): 11 of 12 criteria pass and one is measured on one store only ([results](results/phase6/README.md)). **Part 6B** (export to DuckLake, Iceberg, PostgreSQL and Neo4j, and import; exchange format 1.0): 23 result rows pass, 7 are not measured, 0 fail ([results](results/phase6b/README.md)). Catalog exporters and 6C are not built |

The full roadmap with exit criteria is in
[`reports/Agent data retrieval research summary.md`](reports/Agent%20data%20retrieval%20research%20summary.md).

### Phase 0 status

| Item | Status |
|---|---|
| Evaluation harness (`adr-eval`): corpora, chunking, BM25 + dense index, golden generation and verification, scoring, statistics, runner, reports | Built; tests run in CI on Python 3.12 and 3.13 |
| Model backends: Claude Code subscription now; Anthropic, OpenAI-compatible, Gemini, DeepSeek, OpenRouter and self-hosted profiles ready for when API keys are added | Built ([`docs/eval/providers.md`](docs/eval/providers.md)) |
| Golden sets v0.1: `gov` 297 items, `research` 275 items, `bench` 728 items | Generated and verified automatically; 9 `gov` items removed after review ([`golden/gov/v0.1/README.md`](golden/gov/v0.1/README.md)). `gov` is committed; `research` and `bench` items stay local, pinned by hash in [`golden/research/v0.1/README.md`](golden/research/v0.1/README.md) and [`golden/bench/v0.1/README.md`](golden/bench/v0.1/README.md) |
| Baseline recorded (RRF and linear fusion, all five tracks) | Recorded with 1 repeat under version 2 of the metric definitions: [`results/README.md`](results/README.md). The version 1 numbers are kept in `results/v1/`. The 5-repeat run, which adds answer agreement, is not yet run |
| Judge agreement with human labels | Open: needs a human-labelled sample |
| Judge from a different model family than the generator | Open: needs a second provider |
| Human-vetted golden items | Open: items are model-drafted and code-checked only |

The only results so far are the baseline's own numbers. They describe a deliberately simple
system and are not a performance claim about the toolkit.

### Phase 1 results

Measured on the test split of all three corpora against `baseline-linear`
([`results/phase1/README.md`](results/phase1/README.md)):

| Question | Answer |
|---|---|
| Does the store keep every document intact? | Yes: 2,425 documents round-trip losslessly; every leaf element has a character span, every PDF leaf a page |
| Is re-indexing after an edit cheap? | Yes: editing 1% of documents re-embeds 0.03–0.55% of chunks |
| How long until 100 PDFs are searchable? | 8.4 minutes on a 4-core machine with all cores embedding |
| Is retrieval repeatable? | Yes: identical rankings across runs and rebuilds |
| Does it retrieve better than the baseline? | Only on gov (Recall@10 0.771 → 0.802, significant in its own test but fragile: part of it comes from turning off dense search); level on research and bench |
| Are the answers better? | No significant difference on any corpus (accuracy 0.731 vs 0.752 on gov, 0.779 vs 0.806 on research, 0.813 vs 0.801 on bench) |
| Did the reranker help? | No: it lowered quality on every corpus and is switched off |

So the baseline stays the reference for later phases; the store, its spans and its tools are
what Phases 2–5 build on.

### Phase 2 results

Measured with no model calls, against Phase 1's `p1-struct-bc` with its Phase 1 weights
([`results/phase2/README.md`](results/phase2/README.md)). All 16 exit criteria pass, with
margins fixed before any result:

| Question | Answer |
|---|---|
| Does default search hide superseded versions? | Yes: 0 superseded chunks in any default top 10 (Phase 1 filled 52.9% of gov test slots with them) |
| Does `as_of` give the version in force? | Yes: 0 chunks from documents not in force on the date, over 545 gov probes |
| Are dated questions served better? | Yes: on the 34 dated gov test questions nDCG@10 rises from 0.567 to 0.820 (+0.254 [+0.182, +0.325]); Recall@10 is unchanged |
| Are other questions served worse? | No: gov +0.023 Recall@10 and +0.035 nDCG@10 on in-force questions; research and bench unchanged. 21 gov questions whose evidence is only superseded are reported apart |
| Does dedup help? | It removes every repeated passage from the top 10, but under the default filters it changes no quality metric |
| Can a caller see what they should not? | No leak in 1,053 leak probes through the Python API, nor in 300 of them re-run through the MCP server; filtering equals an allowed-only index in 12,000 of 12,000 checks; 350 fail-closed probes returned nothing |
| Does a revocation take effect? | Yes, within one sync, also in an MCP server that was already running |
| How much tool context does search save? | 99.846%: an agent loads 1,256 tokens instead of the 816,284-token catalog of 14,059 real tools |
| Is tool search as complete as BM25? | Yes, by a thin margin: Completeness@10 0.411 against 0.384 (+0.027 [+0.002, +0.053]) |
| Is it deterministic? | Yes: every configuration, tool system and probe set gave identical results when run again in fresh processes |

The permissions are synthetic (3 tenants, 12 groups, 20 users), the MCP server is stdio only,
and eCFR dates come from pinned snapshots; the write-up lists every limit.

### Phase 3 results

Merged (#8) ([`results/phase3/README.md`](results/phase3/README.md)).
Part 3A made no model call; part 3B made 1,411 of the 1,500 calls the user approved. 13 of the
15 exit criteria pass, with thresholds fixed before any result:

| Question | Answer |
|---|---|
| Do typed tables answer the frozen count questions? | Yes: gov 27 of 27 and research 26 of 27, against the baseline's 2 and 16 (McNemar p 6.0 × 10⁻⁸ on gov). But this was close to certain by construction: the queries were the baseline's own, read from the cache |
| Do they answer new questions about drawbridge rules? | Not well enough: 0.680 on 97 test questions, below the 0.80 bar, though far above the baseline's 0.237 (+0.443 [+0.330, +0.557]). In 26 of the 31 misses the query was right and the two model extraction passes disagree on the value; which is right is not known |
| Is the extraction grounded in the text? | 99.1% of values overall, but two columns fall below the 95% bar: `seasonal` 94.6% and `closed_periods` 89.9% |
| Does it agree with an independent second pass? | Yes on the four required columns (0.921–0.979); less on `owner_or_agency` (0.797) and `closed_periods` (0.707) |
| Can a caller see rows they should not? | No leak in 700 table leak probes, 60 of them re-run through MCP per build; the table tools equal an allowed-only store in 1,500 of 1,500 calls; 120 of 120 SQL attacks per corpus refused or bounded; every fail-closed case returned nothing |
| Do tables rebuild exactly? | Yes: every table rebuilt from the cache with zero calls is byte-identical, every one of 32,889 spans re-slices, and every run and probe set repeats exactly. Phase 2 retrieval is unchanged |

The gold for the drawbridge questions is a model's reading that no person checked, errors both
passes share are invisible, the tenants are synthetic, and the research tables are all-or-nothing
for access; the write-up lists every limit.

## What is in the repository

| Path | Contents |
|---|---|
| `reports/` | Five research reports, two methods catalogs, a combined summary and an HTML brief. |
| `research_notes/` | Working notes behind the reports. |
| `papers/` | Catalog of about 2,570 sources (`README.md`, `manifest.csv`). The PDFs are kept local only; rebuild them with `scripts/download_papers.py` (see the warning below). |
| `docs/superpowers/` | The design specs and implementation plans of Phases 0, 1, 2 and 3. |
| `src/adr_eval/`, `tests/` | The evaluation harness and its tests. |
| `src/adr_store/` | The evidence store: record format, structure parsers, content-addressed store, structure-led chunks, retrieval and the `adr` tools (Phase 1); applicability and dedup overlays, the ACL snapshot and its enforcement, tool records and the tool index, snapshot handles and the MCP server (Phase 2); typed tables, entity resolution, the query engine, guarded SQL, the merge gate and the grounded extractor (`src/adr_store/tables/`, Phase 3). |
| `config/` | Run settings, model profiles and price table; the synthetic ACL directory and policy (`config/acl/`); the table contracts and the extraction specs (`config/tables/`). No API keys are stored here. |
| `corpora/` | Pinned manifests (SHA-256 per file) and notes for the three corpora and the ToolRet tool catalog (`corpora/tools/`). Corpus files download into `data/`, which is not committed. |
| `golden/` | Golden question sets: `gov` and `gov-tables` (Phase 3's drawbridge questions) committed; `research` and `bench` items local only, with READMEs that pin their hashes and counts. |
| `results/` | Recorded baseline runs and their summary; Phase 1 results in `results/phase1/`, Phase 2 results in `results/phase2/`, Phase 3 results in `results/phase3/`, Phase 6B results in `results/phase6b/`. |

## Evaluation harness

Requires Python 3.12 or later. Dependencies are pinned to exact versions, because extracted text offsets and retrieval scores depend on them.

```bash
pip install -e ".[dev]"
```

```bash
adr-eval doctor
```

`doctor` prints one line per model profile and says which are usable. Then, for a corpus
(`gov`, `research` or `bench`):

```bash
adr-eval fetch gov
```

```bash
adr-eval index gov
```

```bash
adr-eval golden gov --verify
```

```bash
adr-eval run gov --system baseline-rrf --split test --repeats 5 --dry-run
```

`--dry-run` prints the number of model calls and the estimated cost without making any.
Drop it to run; add `--max-calls N` or `--max-dollars X` to cap a run. Then
`adr-eval report <run_id>` writes `report.json` and `report.md`.

Three corpora are used so that results do not rest on one kind of text:

| Corpus | Content |
|---|---|
| `gov` | US federal regulations at several dated versions, Internal Revenue Manual chapters and Federal Register metadata (public domain). |
| `research` | This repository's own reports, notes and source catalog, plus a fixed sample of 200 of the local PDFs. |
| `bench` | A 2,000-document subset of EnterpriseRAG-Bench (MIT) with its own questions. |

Reproducibility limits:

- `gov` is fetched from live government sites, and four Internal Revenue Manual pages are
  pinned by exact bytes. The corpus bytes are not committed, so if irs.gov changes those
  pages, `adr-eval fetch gov` fails with a hash mismatch and others can no longer rebuild
  the corpus or reproduce the `gov` baseline.
- `research` and its golden set are local only: the corpus needs the local PDF library,
  and the golden items quote the PDFs. Without the PDFs, `adr-eval fetch research` lists
  the missing files.
- `scripts/download_papers.py` rewrites the tracked `papers/manifest.csv`, which is a pinned
  `research` corpus document: rerunning it changes the research snapshot. Restore the file
  afterwards with `git checkout papers/manifest.csv`.
- Build corpora in a clean `data/` directory.

## Evidence store tools

The `adr` command works on one store and one index. For example, for loose files:

```bash
adr ingest --path <folder> --store <store>
```

```bash
adr index <store> --system p1-struct-bc --w-bc 2 --weight 0.9 --threads 0
```

```bash
adr search "<question>" --store <store> --top 10
```

```bash
adr read <doc_id> --store <store> --start 0 --end 500
```

```bash
adr grep "<pattern>" --store <store> --max 20
```

`adr ingest <corpus>` ingests a pinned corpus instead. `p1-struct-bc` needs its breadcrumb weight and fusion weight: give them with `--w-bc` and `--weight`, or with `--tuning <run>` to take the values an `adr-eval retrieval` run tuned on the dev split. `--json` gives machine-readable output, and
every call appends one line to `<store>/log/retrieval.jsonl`. `--threads 0` embeds on all cores;
the vectors are identical to single-threaded ones.

Phase 2 adds, for a store:

```bash
adr applicability derive --store <store>        # version chains and validity dates
adr dedup build --store <store>                 # exact and near-duplicate clusters
adr acl sync --store <store>                    # the ACL snapshot from config/acl/
adr search "<question>" --store <store> --as user:acme-0 --as-of 2024-01-01
adr tools ingest --toolret                      # the ToolRet tool catalog (local only)
adr search-tools "<task>" --store <store> --as user:acme-0
adr mcp --store <store> --as user:acme-0        # the five tools over MCP (stdio); needs the [mcp] extra
```

Phase 3 adds typed tables for a store (`gov` or `research`):

```bash
adr tables build --store <store>                # a candidate build (no model call)
adr tables gate --store <store> --candidate <tables id> --gold golden/gov/v0.1 --max-flips 0
adr tables show --store <store>                 # the manifest and the semantic layer
adr query --store <store> --as user:acme-0 --table fr_documents --filters '{"type": "Rule"}' --op count
adr sql --store <store> --as user:acme-0 "SELECT type, count(*) FROM fr_documents GROUP BY type"
adr tables extract --store <store> --generator <profile> --max-calls N   # 3B: calls a model
```

The MCP server gains the three table tools (`describe_tables`, `query_table`, `sql`); rows
inherit their document's access, and a hidden row behaves exactly like a missing one.

Search hides superseded versions by default; `--include-superseded` restores the Phase 1 view.
`--as` enforces the caller's view and fails closed when the ACL snapshot is missing, stale or
does not know the caller. `adr` itself is not a security boundary: the enforcement point is
the Tools API, served over MCP, one caller per server process. Every result carries a snapshot
handle that replays it exactly.

### Audit and repair: how you become the steward of your store

`adr audit` lists the faults of a store and `adr gaps` what callers looked for in vain. A repair is
a proposal, and only a steward of the store can approve it. If the store is yours alone, make
yourself its steward:

1. Add your name to `users` in `config/acl/directory.json`, as in `"user:maria": [...]`, with
   **every group listed under `groups`** if the whole store is yours (`user:auditor` there is an
   example). The role shows you no further document: with only some groups you see only some of the
   faults, and nothing tells you that there are more. To check, compare the counts of
   `adr audit --store <store>` with those of the same command and `--as user:maria`.
2. Run `adr acl sync --store <store>`. Run it again when a command says that the ACL snapshot is
   too old (after an hour, `max_sync_age_s` in `config/acl/policy.json`). A user who is not in the
   directory gets `access denied (F4)`.
3. Create the directory `<store>/curation` if it is not there, and write `stewards.json` in it by
   hand; no command writes it:

```json
{"stewards": ["user:maria"], "allow_self_approval": true}
```

`allow_self_approval` lets a steward approve their own proposals. Without it another steward must,
so a sole owner needs it for the proposals they write. It gives up the second pair of eyes; such an
approval is marked `self-approved`. The proposals of `adr curate suggest` are not your own: you can
approve them without it.

**What stewards see:** in `adr gaps`, the lookups and the reported questions of every caller, with
their text, and who reported a question. Tell your callers so.

Then, in this order:

```bash
adr curate suggest --store <store>              # the repairs that code can work out, as proposals
adr curate list --store <store> --as user:maria --status open
adr curate show --store <store> --as user:maria <id>
adr curate approve --store <store> --as user:maria <id> --note "<why>"      # or: reject
adr curate apply --store <store> --as user:maria <gold> --dry-run     # compares, moves nothing
adr curate apply --store <store> --as user:maria <gold>               # puts them in force
```

A repair of your own is written with `adr curate propose`, for a fault that `suggest` leaves out or
repairs in another way than you want. This one gives a rule its end; `valid_to` is the first day
**no longer** in force, and the evidence is a span of the stored text, which `adr curate suggest`
and `adr audit` print beside the fault:

```bash
adr curate propose --store <store> --as user:maria set_end --target '{"doc_id": "<doc id>"}' \
  --change '{"valid_to": "2020-11-02"}' --evidence <doc id>:1548:1649 --reason "<why>"
```

`<gold>` is the golden sets of the corpus, on which `apply` refuses a loss. For `gov`:
`--units-gold golden/gov-rules/v0.1 golden/gov-procedures/v0.1 --graph-gold gov-graph --golden
golden/gov/v0.2/items.jsonl`; for `research`: `--graph-gold research-graph`; for `bench`:
`--units-gold golden/bench-procedures/v0.1`.

To undo a repair, withdraw its approval and apply again; with nothing left approved, `apply` needs
no `<gold>` and moves back to the builds from before the decisions:

```bash
adr curate withdraw --store <store> --as user:maria <id> --note "<why>"
adr curate apply --store <store> --as user:maria <gold>
```

A repair can be **stuck**: it is approved, and a steward who may see every document would not see
it, since its document left the store or the finding that it waived is gone. This lists the full id,
the kind and the reason of each, and nothing else; `withdraw` takes such a repair by its full id
only:

```bash
adr curate list --store <store> --as user:maria --stuck
```

The list is refused while units or tables are missing, damaged or from before the last ingest, since
a finding can then only look gone. `adr audit` says what to repair first. A waiver whose finding
cannot be looked up now, for example because a text or the golden file cannot be read, is not
listed, and the list never says that there is one.

A decision to reject or withdraw is final for that proposal: to change your mind, propose the
repair again. If a command says that a move is pending, the next `adr curate apply` finishes it.

### Export and import

`adr export` writes a store to DuckLake, Apache Iceberg, PostgreSQL or Neo4j, with where each value
came from and who may read it; `adr import` makes the same store again from a full export. They
need the `[export]` extra:

```bash
pip install -e ".[export]"
```

```bash
adr export --store <store> --to ducklake --target <new dir> --full
adr export --store <store> --to postgres --target <new schema> --as user:acme-0
adr import --from ducklake --target <dir> --store <new store>
```

There is no default scope: `--full` writes everything, for the owner, and `--as USER` writes what
that user may see now, which cannot be imported. Two warnings:

- **A full copy in DuckLake, Iceberg or Neo4j protects nothing.** Whoever can open it reads all of
  it. Only a full export to PostgreSQL has row rules.
- **An export keeps the access list of its moment.** A permission that is withdrawn later is not
  withdrawn in it: delete the export and make a new one.

The tables, the version rule, how to open each target and what PostgreSQL enforces are in
[`docs/exchange-format.md`](docs/exchange-format.md); what was measured, and what was not, is in
[`results/phase6b/README.md`](results/phase6b/README.md).

## License

Apache-2.0. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
