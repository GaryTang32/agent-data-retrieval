# Phase 5: Graph and Navigation Layers — Design

Date: 2026-12-11
Status: written by the assistant after the user said "just dive in, start with the Phase 5
design" (section 1). Every choice the user did not make is listed in section 18 as a ruling made
without the user, with its reason and what it costs if it is wrong. Nothing here is built yet.
The model-call budget in section 15 needs the user's approval before any call is made; everything
else in part 5A makes no model calls and can be built first. Rulings P22–P25 were made after the
builder check of this spec (2026-12-11) and are reflected in every section they touch.
Sources: `reports/Agent data retrieval research summary.md` (the Phase 5 row of the roadmap, "Graphs:
worth it for multi-hop and global questions…", "What goes where", the Phase 5 known unknown);
`reports/Agent ready data lake toolkit.md` (HippoRAG2 as the default graph path, Graphiti's
bitemporal edges, lazy communities, the GraphRAG-Bench criteria); the Phase 0–4 designs and code
(`docs/superpowers/specs/`, `src/adr_eval/`, `src/adr_store/`); `results/phase2/README.md`,
`results/phase3/README.md`, `results/phase4/README.md`. The numbers in section 4 come from a
read-only survey of the stores in `.cache/store-p2/`, the Phase 3 tables and the Phase 4 units,
run on 2026-12-11 with no model call; the survey scripts are scratch files and are not committed.

## 1. Purpose

Phase 5 adds the optional layers of the roadmap: a typed statement graph with graph tools and a
Personalized PageRank (PPR) retrieval path, lazy community summaries, a markdown navigation tree
with a small generated index, a facet taxonomy, and evidence-first pages for the most connected
concepts. It serves G2 (agents reach the stores through a small tool surface) and the roadmap's
open question: does a layered knowledge base beat a strong flat hybrid at all?

**Why a graph, and why carefully.** The evidence is mixed, and the roadmap says so:
- Reranked vector retrieval ties graph methods on fact questions (60.92 against 60.14 for
  HippoRAG2); graphs win on complex reasoning (53.38) and summarization (GraphRAG-Bench).
- Graph cost runs from about 1× to hundreds of times vector retrieval in tokens, and indexing cost
  is the top complaint (LightRAG over 757M tokens against 62M for naive RAG).
- Published wins shrink under fair evaluation (LightRAG 66.70% → 39.06%).
- Open predicates make exact queries impossible (966 relation types for 981 edges in KGGen);
  closed vocabularies fix it (EDC 0.956 precision).
- Compiled structures were accuracy-neutral under a strong harness, but cut query tokens by 38%
  (RAGFlow/ECNU).

So every Phase 5 layer is an experiment with a keep-or-drop gate fixed in advance (§16). A layer
that does not beat Phases 1–4 on accuracy or on tokens at acceptable latency is recorded as
dropped and is not served by default. A dropped layer is a valid Phase 5 result.

**Why now.** Phase 4's 4A run measured the units Phase 5 must beat (`p4-units`,
`p4-unit-search`), and the stores hold a great deal of typed structure that no tool exposes as
relations yet: 3,358 resolved rule citations, 221 Federal Register → CFR part links, 9,681
paper → author links, 7 version chains and more (§4). Phase 4's 4B run (enforcement) waits for the
user's budget decisions; Phase 5 does not depend on it (§3, constraint 1).

It has two parts, built and measured in this order:

| Part | What it adds | Model calls |
|---|---|---|
| 5A Layers on the three corpora | A closed-vocabulary bitemporal statement graph built by code; graph tools; the `p5-ppr` retrieval system; lazy communities; the navigation tree, facets and pages served through `browse`; two new golden sets; layer gates measured against Phases 1–4 | Golden-set phrasing and two agent comparisons, within §15 |
| 5B GraphRAG-Bench | The roadmap's external comparison: the 5A graph path on GraphRAG-Bench against reranked vector retrieval run in the same harness, with the index-build and update cost criteria | Graph extraction, answering and judging on an external corpus; sized in a 5B addendum before any approval is asked |

The user's decisions (2026-12-11):

- **Start Phase 5 before Phase 4 finishes.** Phase 4's 4B run and the gov 3B replies stay
  pending; Phase 5 builds on what exists.
- **Dive in, no questions.** The assistant makes the remaining design choices and records them
  (§18).
- Standing constraints hold: synthetic tenants (Phase 2), no spending beyond what the user
  approves, no model calls without approval, benchmark data and per-item rows never committed,
  research and bench golden items local.

## 2. Scope

### 2.1 Goals

1. One graph per corpus: typed nodes and edges from a closed vocabulary, every edge carrying its
   evidence (document and span) and both valid time and recorded time, rebuilt byte for byte with
   zero model calls.
2. Graph tools that answer relational and multi-hop questions without a free query language.
3. A PPR retrieval path (`p5-ppr`) comparable, item for item, with `p2-default` and the Phase 4
   unit systems.
4. A navigation tree per caller view with a generated index of at most 10 KB per directory, facets
   that pass a coherence test, evidence-first pages and lazy community summaries, all served
   through one `browse` tool.
5. A keep-or-drop verdict for every layer, against Phases 1–4, with thresholds fixed now.
6. Updates that cost what they touch: a 1% document update recomputes at most 3% of the graph.

### 2.2 Non-goals

| Item | Why |
|---|---|
| A free graph query language (Cypher, GQL, SPARQL) or guarded Cypher | The roadmap puts typed tools first, and K2 measures them "without free Cypher"; no graph engine is installed. Revisit in Phase 6 with the exporters |
| A graph database or engine (Neo4j, Kuzu, AGE) | Graphs are portable node and edge tables; engines are replaceable accelerators (Kuzu was archived in October 2025). Exporters are Phase 6 |
| Model-extracted relations on the three corpora | The survey found enough code-built structure (§4); model triples are the failure mode the research documents. 5B extracts on GraphRAG-Bench only, because that corpus has no structure |
| Model-written page narratives or community summaries | Anti-goal (auto-published model-written pages); pages and summaries are extractive (P12, P15) |
| `kb_propose`, lint of user contributions, gap mining, usage signals | Phase 6 |
| Drawbridge bridge and section nodes | They come from gov's 3B tables, whose replies are lost; added by a zero-call rebuild once restored (P20) |
| Changing any existing tool, index or ranking | Constraint 2 |
| A new version of any frozen golden set | Frozen sets stay frozen |

### 2.3 Anti-goals (what this phase must not do)

- Keep a layer because it was built. A layer that fails its gate is dropped from the default tool
  surface, even if it took most of the work.
- Store an edge without evidence, or with a predicate outside the closed vocabulary.
- Infer an edge with a model on the three corpora, or present a regex co-mention as a fact (bench
  co-mentions are `mentions`, never a typed business relation; P6).
- Filter by ACL after ranking or traversal: every walk, PPR run, listing and page is computed on the
  caller's visible subgraph.
- Recompute global artifacts (communities, PageRank priors) on every build or insert.
- Score anything with an LLM judge: every 5A score is computed by code (5B follows the benchmark's
  protocol and labels it).

### 2.4 In scope

Parts 5A and 5B, their harness support and tests, two new golden sets (`gov-graph v0.1`,
`research-graph v0.1`), a write-up in `results/phase5/`, and the 5B addendum.

## 3. Constraints

1. **Nothing earlier changes, and nothing waits for Phase 4's 4B run.** The canonical text, the
   Phase 1 records, the Phase 2 overlays, the Phase 3 tables and the Phase 4 units are read, never
   written. The graph, the tree, pages and community caches are new write-once files beside them,
   each naming the content snapshot, tables id and units id it was built from. Phase 5 reads the
   current `units/HEAD` (gov `6dee13be…`, built on the 3A tables); when gov's 3B tables come back,
   the graph is rebuilt with zero calls and every gov figure is re-run (P20).
2. **Phases 1–4 stay reproducible.** The 13 existing tools return identical results;
   `p2-default` and `p4-units` runs equal their committed runs; `tables/HEAD` and `units/HEAD` do
   not move.
3. **Determinism.** The same inputs give byte-identical graph, tree, page and community files.
   Every ranking sorts with a total order (score, then id); PPR runs a fixed number of iterations
   over adjacency in id order, so floating-point sums are reproducible. No wall clock: recorded
   time is a build sequence number (§5.3).
4. **Zero-call rebuilds.** Rebuilding every 5A artifact makes no model call (`--max-calls 0`) and
   reproduces the same checksums; replaying the agent comparisons from the cache reproduces every
   transcript.
5. **Model calls only inside the approved budget (§15),** with the Phase 3 and 4 discipline:
   per-command shares that sum to the cap; retries count; a canary of 3 calls per command, then a
   stop for inspection; only input-caused failures are cached.
6. **Access on every node, edge and file.** An edge is visible only when every document in its
   evidence is visible to the caller; a node only when at least one of its evidence documents is,
   and then it shows only the labels and evidence from visible documents (P8). Hidden equals
   nonexistent for every new tool.
7. **MCP.** Every new tool is served by `adr mcp` and returns a snapshot handle that names the
   graph id.
8. **Data.** Committed results hold totals only. `gov-graph v0.1` (US government works) is
   committed; `research-graph v0.1`, bench outputs and every agent transcript stay local.
9. **Dependencies.** The core install gains nothing. Community detection uses `networkx` in a new
   pinned optional extra `graph`; everything else is pure Python and NumPy, which is installed (P17).

## 4. What the stores hold (survey, 2026-12-11)

### 4.1 Typed structure available with no model call

| Corpus | Source | Relation | Count |
|---|---|---|---|
| gov | rule cards (`cross_refs`) | card cites provision | 3,358 resolved (421 external, 49 dangling); 642 distinct section pairs in current versions |
| gov | rule cards (`closure`) | `exception_of` / `context` / `cites` / `defines` | 22,692 / 19,595 / 10,644 / 2,517 (18,201 in current versions) |
| gov | rule cards (`defined_terms`) | card uses concept | 2,517 on 1,614 cards |
| gov | applicability overlay, unit envelopes | supersedes | 6 document links (7 chains); 8,038 unit links |
| gov | Phase 3 `fr_cfr_refs` | FR document amends CFR part | 221 (39 parts; every FR document cites one of the corpus's 3 parts) |
| gov | `fr_agencies` | FR document issued by agency; agency part of agency | 278; 111 |
| gov | `fr_dockets` | FR document in docket | 171 (18 FR pairs share a docket, 6 proposed → final) |
| gov | `waterways` (entity resolution) | eCFR heading or FR title names waterway | 1,210 + 110 rows over 467 waterways; 32 waterways link 49 FR documents to eCFR headings |
| gov | procedures | step next step; step calls system; calls subprocedure | 2,602; 306 steps naming 75 system codes; 33 (4 resolved) |
| gov | procedures (regex over step text) | mentions IRM section, form, letter | 832, 423, 126 |
| gov | dedup overlay | near-duplicate chunk | 5,352 edges |
| research | Phase 3 `papers`, `paper_authors` | paper authored by author; published in venue; in topic; also listed in | 9,681; 2,570; 2,570; 411 |
| research | regex over PDF references (arXiv id, DOI) | paper cites paper | 596 from 147 PDFs (73 with both ends in the corpus); 2,563 from markdown lists (299 to corpus PDFs) |
| bench | procedures | step next step | 886 |
| bench | regex over text | mentions ticket key / email / channel / user | 138 keys (1,461 document pairs), 298 emails (6,509), 2,499 channel pairs, 1,846 @mention pairs |
| all | element `parent_id` trees | section contains section | eCFR 3,855 sections (depth 3–4); research 4,791 (≤ 4); bench 5,270 (1,865 of 2,000 documents flat); IRM 416 numbered sections from `irm_sections` (depth 4–8) |

Units for reference: gov 1,666 concepts, 10,719 rule cards, 101 procedures, 1,343 table records;
research 1,299 concepts, 126 table records; bench 171 concepts, 70 procedures, 63 FAQ, 90 table
records.

### 4.2 Time

gov has valid time: 180 document envelopes with `valid_from` (2019-12-31 to 2026-09-15), 49 with
`valid_to`, every unit with `effective_from`. research and bench have none (every applicability
field `unknown`); their edges carry open valid time with the reason `no_valid_time` (P10).

### 4.3 Navigation sizes

eCFR section titles take 13.8–30.2 KB per part, part and subpart lines under 2 KB per part; IRM
numbers and titles about 20 KB; FR titles 12 KB; bench titles 96.6 KB (1.8–23.7 KB per source
system). An index of at most 10 KB therefore needs one grouping level (part and subpart, source
system, topic), which is what the facets supply (§9).

### 4.4 Access

Access is per document, keyed by chain. Principal mix: gov public 40 / tenant 105 / group 35
documents; research 46 / 124 / 75; bench 436 / 1,097 / 467. The whole research author and venue
graph comes from one document (`papers/manifest.csv`), so it is visible or hidden as one piece.

### 4.5 Golden sets on hand

gov v0.1 and v0.2 (297 items, 242 test), gov-rules (100; 19 with closure rules, the only
multi-hop-like items), gov-tables (120), gov-procedures (50), bench-procedures (50, local). The
research and bench v0.1 item files were lost with the old container and are not available. No
set has relational questions with a set answer, so Phase 5 needs its own (§13).

### 4.6 What would need model calls

Rule-card conditions and exceptions and the drawbridge facts (Phase 4 4B, Phase 3 3B); typed
cross-document concept links; procedure → rule links beyond regex mentions; research citations
without an arXiv id or DOI; typed bench relations (which ticket or customer a document is about);
valid time for research and bench. None is in 5A (§2.2).

## 5. The statement graph

### 5.1 Nodes

Each node has an `id` (stable, from the object it stands for), a `kind`, `labels` (preferred
first, then alternates; used by `graph_find`), and `evidence` (a list of `{doc_id, span}`; may be
empty only for document and section nodes, whose evidence is themselves).

| Kind | Id from | Corpora |
|---|---|---|
| `document` | `doc_id` | all |
| `section` | element id | all |
| `provision` | Phase 4 provision id ("33 CFR 117.5(a)") at a text version | gov |
| `concept`, `procedure`, `faq`, `table_record` | Phase 4 unit id | per §4.1 |
| `step` | procedure unit id + step id | gov, bench |
| `fr_document`, `cfr_part`, `agency`, `docket`, `waterway` | Phase 3 entity ids | gov |
| `paper`, `author`, `venue`, `topic` | Phase 3 entity ids; topics from the manifest | research |
| `system_code`, `form`, `irm_ref` | normalised string | gov |
| `ticket`, `email`, `channel`, `user` | normalised string | bench |

### 5.2 The closed vocabulary

Predicates live in `config/graph/predicates.json` with domain, range, cardinality, whether the
edge is versioned, and its source. Builds refuse a predicate not in the file.

| Predicate | Domain → range | Source |
|---|---|---|
| `contains` | document/section → section; part → subpart … | element trees, `irm_sections` |
| `cites` | provision → provision | `cross_refs` (resolved only) |
| `exception_of`, `context_of` | provision → provision | `closure` |
| `defines`, `uses_term` | provision → concept | `closure`, `defined_terms` |
| `supersedes` | document → document; provision → provision; unit → unit | applicability overlay, envelopes |
| `amends_part`, `issued_by`, `in_docket`, `part_of_agency` | fr_document → cfr_part / agency / docket; agency → agency | Phase 3 tables |
| `names_waterway` | fr_document or section → waterway | `waterways` |
| `authored_by`, `published_in`, `in_topic`, `also_listed_in` | paper → author / venue / topic | Phase 3 tables, manifest |
| `cites_paper` | paper or document → paper | regex on arXiv id or DOI (P5) |
| `next_step`, `calls_system`, `calls_procedure` | step → step / system_code / procedure | procedure IR |
| `mentions` | step or document → form, irm_ref, ticket, email, channel, user | regex (P6) |
| `near_duplicate_of` | section → section | dedup overlay (section level, P7) |
| `has_unit` | document/section → unit node | unit envelopes |

`same_label` concept groups are not edges: `graph_find` already returns every node a label names.

### 5.3 Bitemporal edges

Every edge carries four time fields:

- `valid_from`, `valid_to`: when the relation holds in the world, from the evidence's envelope
  (the version in force). Open (`null`) with `valid_reason: "no_valid_time"` for research and
  bench.
- `recorded_from`, `recorded_to`: the graph build sequence numbers in which the edge was first
  asserted and last asserted. A build is numbered by the length of the `graph/HEAD` lineage, not a
  clock.

Append and invalidate (P9): a new build compares its edges with HEAD. Unchanged edges keep their
`recorded_from`; edges missing from the new build get `recorded_to` and move to `history.jsonl`;
nothing is deleted. Tools filter valid time with `as_of` (the Phase 2 meaning) and recorded time
with `known_at` (a build number, default current).

### 5.4 Files, ids and the merge gate

```
<store>/graph/
  HEAD                         # current graph id
  builds/<graph_id>/
    manifest.json              # inputs (snapshot, tables id, units id), predicate file hash,
                               # code version, counts, sequence number, parent graph id
    nodes/<shard>.jsonl        # sharded by evidence document (§5.5)
    edges/<shard>.jsonl
    cross/<shard>.jsonl        # edges whose evidence spans more than one document
    history.jsonl              # invalidated edges
    lexicon.json               # label → node ids, for graph_find and PPR seeds
```

The graph id is the SHA-256 of the manifest, which lists every shard's hash. `graph/HEAD` moves
only through `adr graph promote`, which runs the graph merge gate: every dev item of
`gov-graph`/`research-graph` is executed through its recorded plan (§13.3) on HEAD and on the
candidate, and promotion is refused if any item correct on HEAD is wrong on the candidate
(0 flips, the Phase 3 and 4 rule).

### 5.5 Incremental builds

Shards are keyed by document (`doc_id`), so an edit to one document rebuilds that document's node
and edge shards and the cross shards that touch it (including `supersedes` edges to the other
versions of its chain); the lexicon is rebuilt from shard summaries. Node and edge ids keep
depending on `doc_id`: content addressing is the Phase 1 invariant, so an edited document's rows
are genuinely new and are part of the update's true cost (P22).

**What T5 edits (P22).** An edit is a deterministic byte change to one document: one sentence
appended to its last paragraph, which gives a new `doc_id` in the same chain. Upstream overlays
(Phase 1 records, Phase 2 overlays, 3A tables, Phase 4 units) are rebuilt for the edited copy with
`--max-calls 0` in a scratch store. Documents whose upstream rebuild would need a model call (IRM
and bench documents with procedure units, whose procedure pass would miss the cache) are excluded
from the draw and listed. The draw is uniform over the remaining documents, 1% per corpus rounded
up, ten seeded draws (seeds 20261108 + i). The cost measure is rows recomputed (nodes plus edges)
over rows in a full build, with wall time reported beside it.

## 6. Graph tools

Four tools, all filtered to the caller's view before any traversal, all accepting `as_of`,
`include_superseded` and `known_at`, all returning a snapshot handle with the graph id:

| Tool | Does | Bounds |
|---|---|---|
| `graph_find(text, kinds?)` | Resolves a name to nodes through the lexicon (exact, then normalised, then alias) | ≤ 20 nodes, ranked by match type then degree then id |
| `graph_neighbors(node, predicates?, direction?, history?)` | One hop, typed; `history` adds invalidated edges with their time fields | ≤ 100 edges per call, paginated with a cursor |
| `graph_paths(from, to?, predicates, max_hops ≤ 3)` | Typed walks; with no `to`, the set of nodes reached by following `predicates` in order (a typed multi-hop query) | ≤ 200 results, paginated |
| `related(node or text, k)` | PPR from the given seeds over the visible subgraph; returns nodes with their evidence (the roadmap's `kb_related`) | k ≤ 20 |

Every edge in a result carries its evidence and time fields; every node its labels and evidence.
Results are inline and paginated, never files (the research's 93.1 → 55.2 finding). Tool
descriptions say that counting and enumeration over table columns belong to `sql`.

## 7. The PPR retrieval path (`p5-ppr`)

HippoRAG2-style on the code-built graph (P11):

1. **Seeds.** Nodes whose labels occur in the question (the `graph_find` lexicon, longest match
   first), weight `w_lex`; and the section nodes of the top `k_seed` chunks of `p2-default`,
   weight `w_dense` × their normalised scores.
2. **Walk.** Personalized PageRank on the caller's visible subgraph, edges weighted per predicate
   (`config/graph/ppr.json`), damping `d`, a fixed 30 iterations, adjacency in id order.
3. **Rank.** Section and unit nodes by PPR mass; each mapped to its chunks (sections) or unit text;
   the list cut at 2,000 tokens like every Phase 4 system.

`w_lex`, `w_dense`, `k_seed`, `d` and the predicate weights are tuned on dev items only, on a fixed
grid, with the grid's edges reported (the 4A lesson: a best value at a grid edge is flagged, and
the grid is set wide enough beforehand that it should not be).

## 8. Lazy communities

Communities are computed only when `browse` first asks for them, for one (graph id, view,
scope), by Louvain modularity (`networkx.community.louvain_communities`, fixed seed 20261108,
resolution 1.0) over the visible subgraph without `contains` and `next_step` edges, and cached in a
write-once file keyed by those four values (P14). Never on build or insert.

A community summary is extractive and bounded (P15): its top nodes by degree, its top units by PPR
from those nodes with a quoted excerpt of each (a verbatim span), and the predicates that connect
it, at most 300 tokens; a listing of a scope's communities at most 2,000 tokens.

**For retrieval (`p5-communities`, P24).** An item's communities are those containing its `p5-ppr`
seed nodes (§7, step 1), computed at corpus scope for the caller's view; the two with the most seed
mass are used. Their summaries take the first two places of the ranked list, ahead of
`p2-default`'s chunks, and count against the 2,000-token budget and against the 10 places of
Recall@10. A summary touches the gold evidence that its quoted excerpts overlap, and nothing else.

## 9. Navigation tree, facets and pages

### 9.1 The tree

A virtual tree per caller view, served by `browse(path)`. It is not materialized as files for all
20 views; `adr graph export-tree --view V` writes one view's tree to disk for agents that grep
files (P13).

```
/                         index.md (≤ 10 KB): the corpus's facet groups and counts
/<facet>/<value>/         index.md (≤ 10 KB): documents and sub-groups in this group
/<facet>/<value>/<doc>/   the document's own section tree; leaves are `read` handles
/concepts/<label>.md      evidence-first page (§9.3), for page-worthy concepts
/communities/<scope>/     lazy community listing and summaries (§8)
```

Each `index.md` is generated: one line per child with its title, kind and count, ordered by facet
value then title then id. When a group's lines exceed 10 KB, the next coherent facet splits it; if
none is left, the index lists the first lines and a continuation (`index-2.md`, …), each ≤ 10 KB.
Lint (N1) checks sizes, reachability, links and that no hidden title appears.

### 9.2 Facets

Candidate facets come from metadata already stored: gov document type, CFR part, subpart, agency,
year; research topic, venue, year, group; bench source system, channel. A facet is used only if it
passes coherence (P16) in the scope it would split:

- non-null on at least 90% of the documents in scope (nullable facets are not used as filters);
- between 2 and 50 values, and no value holding more than 80% of documents;
- values either mutually exclusive, or declared multi-valued in `config/graph/facets.json`.

The coherence report is a committed result; facets that fail are listed with the failing test.

### 9.3 Evidence-first pages

A page for each page-worthy concept: the 50 gov and 30 research concepts with the highest
visible-graph degree, plus every concept with at least 10 `uses_term` edges (P12). A page is a set
of claims, each a verbatim span that re-slices: the definition, the rule cards that use the term
(by citation), the documents and FR rules that name it, and its neighbors by predicate, each with
its source. There is no model-written narrative. Pages are units of a new kind `page`, built by
code into the graph build (so they share its id and gate) and served through `browse`; they are
also searchable by `p5-pages` (§14.1) through a page index beside the unit index.

## 10. Access, handles and logs

Phase 2's view filter is applied first: the visible subgraph is the nodes and edges whose evidence
documents the view can see (constraint 6), computed per request from the view's document set, with
the per-view adjacency cached by (graph id, view id). Every new tool writes the Phase 2 log fields
plus the graph id; handles carry the graph id so a replay reads the same build. The freshness
check of Phase 2 still only denies.

## 11. CLI

`adr graph build | promote | export-tree | lint | stats`, `adr-eval golden graph --gen | --verify`,
and the systems below in `adr-eval run`. `adr mcp` serves `graph_find`, `graph_neighbors`,
`graph_paths`, `related` and `browse`.

## 12. Agent comparisons (5A, with model calls)

Two comparisons, each with two arms that differ only in tools, the same model (Sonnet,
`claude-sonnet-5-5`), the same prompt template and the same call cap per item:

| Comparison | Graph or tree arm | Flat arm | Items | Cap per item |
|---|---|---|---|---|
| G (graph tools) | `graph_find`, `graph_neighbors`, `graph_paths`, `related`, `read` | `search`, `read`, `grep`, `sql`, `describe_tables`, `query_table`, `define`, `rule_lookup`, `unit_search` | gov-graph and research-graph test (§13) | 3 calls |
| N (navigation) | `browse`, `read`, `grep` | `search`, `read`, `grep` | 40 gov v0.2 test items (stratified by type, seed 20261108) and the 35 bench-procedures test items | 4 calls |

G is scored by code: the agent's final answer is a JSON list of identifiers of the item's answer
type (provision refs, FR document numbers, author names, …), normalised with the Phase 3 entity
key rules; exact-set accuracy and F1 against `gold_ids`. N is scored by code on evidence: whether
the arm opened (via `read` or `browse` of a leaf) a section that overlaps the item's gold evidence,
and the tokens it consumed. Both record calls, prompt and completion tokens and wall time.

## 13. Golden sets

### 13.1 `gov-graph v0.1` (committed) and `research-graph v0.1` (local)

About 100 gov items (20 dev, 80 test) and 80 research items (16 dev, 64 test). Each item is drawn
by code from a template over the **raw sources** (eCFR XML structure and explicit references, FR
JSON fields, `papers/manifest.csv`, PDF reference lists), not from the graph, so the gold does not
come from the system under test; the model only phrases the question (P18).

| Template (examples) | Hops | Answer type |
|---|---|---|
| Final rules amending 33 CFR part N that took effect between two dates | 1 + filter | FR document numbers |
| Sections that § X cites; sections that cite § X | 1 | provisions |
| Sections that § X is an exception of, and what those sections cite | 2 | provisions |
| The proposed rule that preceded a final rule (same docket) | 2 | FR document numbers |
| eCFR sections governing a waterway named in an FR rule's title | 2 | provisions |
| The version of § X in force on date D and what it cited | 1 + `as_of` | provisions |
| Papers two named authors wrote together; venues of an author's papers | 1–2 | paper ids, venues |
| Authors with papers in both topic T1 and topic T2 | 2 | author names |
| Corpus papers citing paper P, restricted to topic T | 2 | paper ids |

Each item stores `template`, its parameters (the "plan"), `gold_ids`, `gold_evidence` (document and
span per answer), `as_of` where used, and the split. Code checks every phrasing names its required
entities and does not state the answer; failures are redrawn within the share.

### 13.2 Honesty about circularity

The graph and the gold read the same sources through different code. Where the sources are the
whole story (tables, structure, explicit references), K0 shows the graph exposes them faithfully;
it does not show the relations are true in the world. This is stated in the write-up, as Phase 3
stated it for Q1.

### 13.3 Plans

Each template maps to a fixed sequence of typed tool calls (code, not a model). K0 and the merge
gate execute plans; the agent comparison G does not see them.

## 14. What is measured

### 14.1 Systems (retrieval, no model calls)

| System | Returns |
|---|---|
| `p2-default` | Ranked chunks; the Phase 1–2 reference |
| `p4-units`, `p4-unit-search` | The Phase 4 references where their item types apply |
| `p5-ppr` | §7 |
| `p5-pages` | `p4-unit-search` with pages added to the candidate set |
| `p5-communities` | `p2-default` with community summaries of the seeded communities prepended within the token budget (overview items only) |

### 14.2 Metrics

- **Graph evidence recall at 2,000 tokens** on gov-graph and research-graph test items: the share
  of `gold_evidence` spans touched by returned text (the Phase 0 `touches` rule).
- On existing sets, each set's Phase 4 metric: rule-ID recall (gov-rules), Hit@5 (procedures);
  on gov v0.2, evidence recall at 2,000 tokens (every piece type counts by the spans it quotes),
  with Recall@10 and nDCG@10 reported beside it; tokens at the cut throughout.
- Agent comparisons: §12.
- Latency: per-query wall time, median and p95 over three runs on the same machine, reported beside
  `p2-default` (not deterministic, so never part of T2).
- Paired bootstrap, 10,000 resamples, seed 20261108, as Phases 2–4.

## 15. Model-call budget (needs the user's approval)

Sonnet (`claude-sonnet-5-5`) through the Claude Code adapter; every call records the model that
answered. Shares per command, retries included.

| Command | Purpose | Share (calls) |
|---|---|---|
| `adr-eval golden graph --gen --corpus gov` | Phrase about 100 items, plus redraws | 120 |
| `adr-eval golden graph --gen --corpus research` | Phrase about 80 items, plus redraws | 100 |
| `adr-eval agent graph --arm graph` | 144 test items × ≤ 3 calls, plus the canary | 440 |
| `adr-eval agent graph --arm flat` | the same items | 440 |
| `adr-eval agent nav --arm tree` | 75 items × ≤ 4 calls, plus the canary | 305 |
| `adr-eval agent nav --arm flat` | the same items | 305 |
| | **5A total cap** | **1,710** |

- The two G shares and the two N shares can be approved separately; without N the tree is judged
  on its code-level criteria only and its gate verdict is "not measured".
- Expected use is lower: about 2 calls per G item and 3 per N item put the agent runs near 1,030
  and 5A near 1,250.
- Kept out: answer generation and judging for retrieval runs, model-written pages or summaries,
  relation extraction on the three corpora.
- 5B is budgeted separately in its addendum after a read-only survey of GraphRAG-Bench (size,
  licence, question types, its scoring protocol). Nothing in 5B is called before that approval.

## 16. Exit criteria and layer gates

Fixed now, before any Phase 5 result. Paired intervals as §14.2; margins 0.02 as in Phases 2–4.

### 16.1 Build criteria (must pass before the Phase 5 write-up)

These are properties of the code and the builds. A failure is a defect to fix.

| # | Criterion | How measured | Threshold |
|---|---|---|---|
| T1 | Zero-call rebuild | Rebuild graph, pages, tree lint report and community caches with `--max-calls 0` in a fresh process | Byte-identical; same graph id |
| T2 | Identical results | Every retrieval run, probe set and tool replay twice in fresh processes; agent runs replayed from the cache | Identical |
| T3 | Evidence and vocabulary | Every node, edge and page claim | 100% carry evidence that re-slices; 100% of predicates in the closed vocabulary with domain and range respected |
| T4 | Bitemporal behaviour | Every edge; fixture with a superseded version; `as_of` probes on the 7 gov chains | 100% carry valid and recorded time (or `no_valid_time`); invalidated edges kept in history, none deleted; `as_of` returns the version in force in 100% of probes |
| T5 | Cheap updates | Ten seeded 1% edits per corpus as §5.5 | Locality: no shard recomputed beyond the edited documents' shards and the cross shards touching them, in every draw; median over the ten draws ≤ 3% of rows recomputed (maximum reported); byte-identical to a full rebuild |
| T6 | The graph merge gate blocks regressions | Fixture candidate with a flip | Refused; `graph/HEAD` unchanged |
| K0 | The graph exposes its sources | Every gov-graph and research-graph item's plan executed on the promoted graph | ≥ 98% exact `gold_ids`; every miss listed with its reason |
| N1 | The tree is small and sound | Lint over every view | Every `index.md` ≤ 10 KB; every visible document reachable within 4 levels; 0 broken links; 0 hidden titles |
| F1 | Facets are coherent | Coherence report | Only passing facets used; every failure listed |
| S1 | No leak | Graph and tree leak probes (≥ 500 per corpus across the five tools and exported trees); equivalence with a graph built from allowed documents only | 0 leaks; 1,000 of 1,000 equivalent |
| S2 | Fail closed and log | Broken ACL, stale sync, missing graph; every log line | No content in any case; 100% of lines carry the Phase 2 fields and the graph id |
| D1 | MCP and handles | MCP tests for the five tools; handle replays | All pass; every handle names the graph id |
| X1 | No regression | The 13 existing tools; one `p2-default` and one `p4-units` run per corpus; `tables/HEAD`, `units/HEAD` | Identical to committed runs; unchanged |

### 16.2 Result criteria and layer gates (measured once and recorded)

Like Phase 4's R1, these are measured once on the test items and recorded as pass or fail; a failure
drops a layer, it does not block the phase (P25). Tool descriptions, result formats, prompts and
every tuned value are frozen before the test run; dev items are used for tuning and canaries only,
and there is no iteration loop on test results.

| # | Criterion | How measured | Threshold |
|---|---|---|---|
| K2 | Typed tools answer held-out graph questions | Comparison G, graph arm, test items | Exact-set accuracy ≥ 0.90, with no free query language available |

Each layer gets a recorded verdict. "Beats" means: accuracy — the lower bound of the paired 95%
interval of the difference above +0.02 on its target set, with no point loss above 0.02 on any
other set it is run on; **or** tokens — accuracy not worse (lower bound above −0.02) at a median
token cost at most 0.8× the reference. "Acceptable latency" means a median at most 2× and a p95 at
most 3× the reference's on the same machine.

| Layer | Target set and metric | Reference | Kept if |
|---|---|---|---|
| L1 Graph tools | Comparison G: exact-set accuracy; tokens per item | Flat arm | Beats, and K2 passes |
| L2 PPR path | Graph evidence recall at 2,000 tokens on both graph sets; also gov-rules, procedures, gov v0.2 | Best of `p2-default`, `p4-unit-search` per set | Beats, at acceptable latency |
| L3 Communities | gov v0.2 overview test items: evidence recall at 2,000 tokens (Recall@10 reported) | `p2-default` | Beats |
| L4 Navigation tree and facets | Comparison N: gold evidence opened; tokens | Flat arm | Beats; N1 and F1 pass |
| L5 Pages | gov v0.2 test items whose question names a page-worthy concept (lexicon match, any type), evidence recall at 2,000 tokens; gov-rules test, rule-ID recall at 2,000 tokens | `p4-unit-search` | Beats (P23) |

A dropped layer stays in the code and its tests, is off in `config/graph/layers.json`, and is not
served by `adr mcp` by default. If an agent comparison is not approved, its layer's verdict is "not
measured", which is not "kept".

### 16.3 5B criteria (GraphRAG-Bench)

From the roadmap, measured in 5B: within 1 point of reranked vector retrieval on fact questions,
both run in this harness; within 2 points of the best published graph method on complex reasoning,
labelled as a comparison with a published number; median graph-path prompt tokens at most 1.5× the
vector path; index-build tokens at most 10% of MS-GraphRAG on the same corpus (its figure as
published, labelled); a 1% update at most 3% of a full build. The addendum fixes the subset and the
scoring protocol before any call.

## 17. Approaches considered

| Decision | Approach | For | Against | Outcome |
|---|---|---|---|---|
| Graph source | **Code over existing structure** | Zero calls; exact predicates; rebuildable; the survey found 60,000+ typed relations | Thin where the corpora have no structure (bench) | **Chosen** (P2) |
| | Model triple extraction (GraphRAG, LightRAG) | Covers unstructured text | Open predicates, cost, a third of facts lost, wins that shrink under fair evaluation | Rejected for the three corpora; 5B only |
| Graph storage | **Sharded JSONL node and edge tables** | Portable, diffable, the Phase 3 and 4 overlay pattern; incremental by chain | No query engine | **Chosen** (P3) |
| | Embedded graph engine | Fast traversal | Native dependency; Kuzu archived; engine lock-in | Rejected; Phase 6 exporters |
| Query surface | **Four typed tools** | Small, safe, measurable "without free Cypher" | Less expressive | **Chosen** (P4) |
| | Guarded Cypher or SQL over edge tables | Expressive | Needs an engine or changes `sql`'s tables (constraint 2) | Later |
| Graph retrieval | **PPR seeded by lexicon and dense hits (HippoRAG2 style)** | Near-vector token cost; deterministic | Needs tuning | **Chosen** (P11) |
| | Community-first (MS-GraphRAG global) | Good on sensemaking | 10⁴–10⁵ tokens per query | Communities lazy and optional (L3) |
| Pages and summaries | **Extractive, evidence-first** | Every sentence re-slices; deterministic | Less readable | **Chosen** (P12, P15) |
| | Model-written narratives | Readable | Anti-goal; varies by run | Rejected |
| Tree | **Virtual per view, export on demand** | One code path, no 20 copies, no stale files | `grep` over files needs an export | **Chosen** (P13) |
| | Materialized for every view | Plain files everywhere | 20× storage; per-view staleness | Rejected |
| Graph tools evaluation | **Agent comparison plus code-level plans** | Measures what an agent gains, and separately what the graph holds | Calls | **Chosen** |
| | Oracle routing only (as Phase 4) | No calls | Does not test "without free Cypher" | K0 only |

## 18. Rulings made without the user

| # | Ruling | Why | Cost if wrong |
|---|---|---|---|
| P1 | Model calls only for §15's purposes and caps; none before approval; 5B sized separately | The user's standing rule | Fewer measurements than an open budget |
| P2 | The three corpora's graphs are built by code only | §4 found enough structure; model triples are the documented failure mode | Unstructured relations (bench business links, untagged citations) are missing |
| P3 | Graphs are sharded JSONL tables in a write-once overlay with a graph id and a 0-flip merge gate | The Phase 3 and 4 pattern; portable | Traversal is in Python, not an engine |
| P4 | Four graph tools plus `browse`; no free query language | Small tool surface; the roadmap's order | Some questions need several calls |
| P5 | Paper citations only where a reference carries an arXiv id or DOI that matches the catalogue | Exact and checkable | Most references are missed (596 edges from 194 reference lists) |
| P6 | bench regex co-mentions are `mentions` edges to ticket, email, channel and user nodes, never typed business relations | They are exact strings, not meanings | Typed bench questions are not answerable by the graph |
| P7 | Near-duplicates enter at section level, not chunk level | Chunks are not graph nodes; sections are | Finer duplicate structure is lost |
| P8 | An edge is visible only if all its evidence documents are; a node if any is, showing only visible evidence | Never more visible than the source; Phase 4 closure rule | A relation stated only across a hidden document disappears |
| P9 | Append and invalidate between builds; recorded time is the build sequence number | Graphiti's model without a wall clock (constraint 3) | Recorded time has no calendar meaning |
| P10 | research and bench edges carry open valid time with `no_valid_time` | Their applicability fields are unknown | `as_of` does not filter them |
| P11 | `p5-ppr` seeds from the lexicon and `p2-default`'s top chunks; 30 fixed iterations; tuned on dev | HippoRAG2's design, made deterministic | A converged PPR might rank slightly differently |
| P12 | Pages for the top 50 gov and 30 research concepts by degree, plus concepts with ≥ 10 `uses_term` edges; extractive only | No traffic logs exist; degree is the stand-in for "high-traffic" | Pages for concepts nobody asks about |
| P13 | The tree is virtual per view; exported to files for one view on demand | One code path; no stale copies | Agents that only read files need an export step |
| P14 | Louvain with a fixed seed, computed lazily per (graph, view, scope) | Deterministic and cheap; never on insert | Louvain's communities can be poorly separated |
| P15 | Community summaries are extractive, ≤ 300 tokens each, ≤ 2,000 per listing | Bounded tokens; no model text | Less informative than written summaries |
| P16 | Facet coherence: ≥ 90% non-null, 2–50 values, no value > 80%, exclusive or declared multi-valued | Ranganathan's canons made measurable | Useful sparse facets are excluded |
| P17 | `networkx` pinned in an optional `graph` extra; nothing else added | Pure Python, maintained; only communities need it | One more dependency |
| P18 | Graph gold from raw sources by templates, phrased by the model; K0 states the circularity | Gold independent of the graph's code path | Gold and graph share the sources' errors |
| P19 | Agent comparisons score answers and evidence by code, never by a judge | Phase 4's anti-goal | Free-text answers outside the answer types are not scored |
| P20 | Phase 5 reads the current units (gov on 3A tables); gov is rebuilt with zero calls and re-measured when 3B returns | The user's order: Phase 5 before 4B | gov figures carry a caveat until then |
| P21 | A dropped layer stays in code and tests, off by default | Keeps the experiment reproducible; "each must earn its place" | Dead code until Phase 6 decides |
| P22 | Shards by document; ids keep depending on `doc_id`; T5 edits are appended sentences in documents whose upstream rebuild is zero-call, ten uniform 1% draws, judged on locality in every draw and on the median ratio | Content addressing is a Phase 1 invariant; a large document's edit genuinely changes its rows; the roadmap's concern is global recomputation | An edit to one eCFR version or the research manifest costs well over 3% on its own (reported as the maximum) |
| P23 | L5 is judged on gov v0.2 items that name a page-worthy concept (selected by code before any result) and on gov-rules | No golden set has definition items; no budget for a new one | The page layer is judged on questions it may help only indirectly |
| P24 | Community summaries take the first two places and count only the evidence they quote; communities chosen by `p5-ppr` seed mass | A rule fixed in advance under which L3 can win or lose on the merits | Summaries that help a reader without quoting gold evidence score nothing |
| P25 | K2 and the layer gates are result criteria, measured once and recorded; failure drops the layer, not the phase; no tuning on test results | Phase 4's R1 precedent; the budget covers one measured run | A layer that small tool changes would have saved is dropped |
| P26 (2026-12-28, during the test run) | A `claude_code` envelope whose `stop_reason` is "refusal" is an input rejection: final after one attempt, stored, and the item ends `input_rejected`. This narrows Phase 3 P21, under which that adapter raised none | One comparison N request was refused on every logged attempt, and the two later N tree runs stopped there (the first had stopped on a different request). Made after the freeze, with both G test runs complete and N tree at 28 of 75 items (`results/phase5/README.md`) | The adapter's sampling is not pinned, so a request refused once might have passed on a retry; its item keeps only the evidence opened before the refusal |

## 19. Build order

### 5A: graph and navigation on the three corpora

1. Predicate file, node and edge contracts, the overlay writer, shards, ids, the lexicon, the
   bitemporal fields; fixtures. T3, T4 on fixtures.
2. Builders per source (§5.2) for gov, research and bench; `adr graph build | stats`;
   incremental builds; T5.
3. Access: visible subgraph per view, handles, logs; the four graph tools; MCP; S1, S2, D1.
4. `p5-ppr` and its harness entry; tuning on dev with existing sets.
5. Facets and coherence, the virtual tree, `browse`, lint, export; pages; lazy communities; N1, F1.
6. The golden generator and verifier (stub model), plans, K0 on stub items, the graph merge gate;
   T6. The agent harness for comparisons G and N, tested with a stub agent.
7. X1 and T1, T2 on everything built so far.
8. **After the user approves §15:** canaries, then `golden graph` for gov and research; promote the
   graph; tune `p5-ppr`; run the retrieval measurements and L2, L3, L5; the agent comparisons; K0,
   K2, L1, L4; write up `results/phase5/README.md`.

### 5B: GraphRAG-Bench

9. A read-only survey of GraphRAG-Bench (licence, size, question types, scoring) and the 5B
   addendum to this spec with its budget; then, **after approval**, ingestion, graph extraction
   with a closed vocabulary, the graph and vector paths, and §16.3.
