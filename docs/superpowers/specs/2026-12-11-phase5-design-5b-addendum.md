# Phase 5, part 5B: GraphRAG-Bench — Addendum (for approval)

Date: 2026-12-12
Status: written after a read-only survey of GraphRAG-Bench (§1), with no model call. It fixes the
subset, the extraction, the two retrieval paths, the scoring protocol and the call budget of 5B
(design §16.3, §19 step 9). **Nothing in 5B is called before the user approves §8.** Rulings made
without the user are B1–B9 (§9). Everything earlier stays as it is (design §3, constraint 1). Most
5B tooling does not exist yet (§7 lists what is built and what is not). It will be specified in a 5B
implementation plan written after approval.

## 1. Which benchmark, and what it holds

Two benchmarks are called "GraphRAG-Bench":

- **Xiang et al., "When to use Graphs in RAG"** (arXiv 2506.05690 v3, ICLR 2026; code
  `github.com/GraphRAG-Bench/GraphRAG-Benchmark`; data `huggingface.co/datasets/GraphRAG-Bench/GraphRAG-Bench`).
  It has the question types and numbers the design cites: in Table 2 (Novel), RAG with rerank
  scores 60.92 and HippoRAG2 60.14 on fact retrieval, and HippoRAG2 scores 53.38 on complex
  reasoning (design line 29). **This is the one 5B uses.**
- Xiao et al., "GraphRAG-Bench: Challenging Domain-Specific Reasoning…" (arXiv 2506.02404, repo
  `jeremycp3/GraphRAG-Bench`): 20 computer-science textbooks, with question formats such as multiple
  choice, true/false and fill-in-the-blank. It has no complex-reasoning or summarization type, and none
  of the design's numbers. It is not used.

| Item | Value | Source |
|---|---|---|
| Licence, code | MIT ("Copyright (c) 2025 XMU-DeepLIT") | repo `LICENSE` |
| Licence, data | **Unclear.** The dataset card has no licence field; its "license-mit" badge links to the code's `LICENSE`. The Novel texts come from Project Gutenberg, and each book keeps the volunteers' production notes. The Medical text comes from NCCN guidelines, and the card says nothing about their terms | HF card; `Datasets/Corpus/novel.json` |
| Corpora | Novel: 20 pre-20th-century books, each stored as one line of text with no newlines or headings, about 1.12M tokens (24k to 95k per book, median about 56k). Medical: 1 document, about 232k tokens | `Datasets/Corpus/*.json` at HF revision `dc3a111e`, counted as whitespace words × 1.33; the paper gives about 1,132k for the full Novel set (App. G.5) |
| Questions | Novel 2,010: fact retrieval 971, complex reasoning 610, contextual summarize 362, creative generation 67. Medical 2,062: 1,098 / 509 / 289 / 166. Each Novel question names one source book (`source`) | `Datasets/Questions/*_questions.json` (fields `question_type`, `source`, `answer`, `evidence`, `evidence_triple`); the paper's total is 4,076 and the files hold 4,072 |
| Scoring (benchmark's protocol) | Fact and complex reasoning: answer accuracy and ROUGE-L. Summarize: accuracy and coverage. Creative: accuracy, faithfulness and coverage. **Accuracy is judged by an LLM**: 0.75 × statement F1 plus 0.25 × semantic similarity. For F1, the judge splits the answer and the gold answer into statements and classifies them as TP, FP or FN. Semantic similarity is the cosine of bge-large-en-v1.5 embeddings, scaled to [0, 1]. ROUGE-L is code | paper §3.3, Eq. 5–6; `Evaluation/generation_eval.py`, `Evaluation/metrics/answer_accuracy.py`, `rouge.py` |
| Judge and generator (published) | The generator is a small GPT-4o-family model (App. G.2). The paper does not name the judge. The repo's evaluation commands default to a GPT-4-family model at temperature 0 | paper App. G.2; `generation_eval.py` `--model` default |
| Published RAG with rerank | bge-large-en-v1.5 embeddings, bge-reranker-large, top-5, chunks of 256 tokens | paper App. H.2 |

**Published numbers (Novel, Table 2, accuracy)** used below:

| Method | Fact retrieval | Complex reasoning | Contextual summarize |
|---|---|---|---|
| RAG with rerank | 60.92 | 42.93 | 51.30 |
| HippoRAG2 | 60.14 | **53.38** (best graph method) | 64.10 |
| MS-GraphRAG | 49.29 | 50.93 | 64.40 |

On Medical, RAG with rerank scores 64.73 and 58.64, and HippoRAG2 scores 66.28 and 61.98. The
design's numbers are the Novel ones.

**Published index-build cost** (App. G.3, Table 10, on one book of about 56k tokens). MS-GraphRAG
used 654,673 tokens (535,832 input, 118,841 completion) in 292 s. HippoRAG2 used 329,993. No dollar
figure is given. **Published prompt tokens per query** (Fig. 8): vanilla RAG 879, HippoRAG2 1,008,
MS-GraphRAG local 38,707 (Novel).

## 2. Subset (B1)

- **Corpus: Novel only.** Novel is where the design's numbers come from, and its 20 documents make an
  update measurable. Medical has one document, and its source terms are unknown.
- **Ingest all 20 books.** This keeps the published retrieval setting, with every distractor book
  present. Extraction is cheap in calls (§8), so cutting the corpus saves little and would make the
  comparison with the published numbers worse.
- **Question types: fact retrieval and complex reasoning only.** These are the two that §16.3 judges.
  Summarize and creative generation are not run: they need 8 and 12 judge calls per item, against 5
  for the two types run. Their results would be recorded as "not measured".
- **Draw, seed 20261108, stratified by source book in proportion:** 300 fact and 300 complex-reasoning
  test items, plus a disjoint dev draw of 40 + 40. Dev items are used for tuning (with no calls, §5)
  and for canaries only. The ids drawn are written to the run summary. Benchmark text and per-item
  rows stay under `.cache/` and `runs/` and are never committed.

**Is n = 300 per type enough?** The plain answer is no, not for "within 1 point" read as an interval.
This assumes a per-item accuracy SD of about 0.30 and a paired-difference SD of 0.25 to 0.35. Those
are assumptions, so the run reports the measured SDs.

| n | Fact: paired 95% half-width (graph − vector) | Complex reasoning: 95% half-width of the mean |
|---|---|---|
| 200 per type | ±3.5 to ±4.9 points | ±4.2 |
| **300 per type** | **±2.8 to ±4.0** | **±3.4** |
| all (971 / 610) | ±1.6 to ±2.2 | ±2.4 |

To get a half-width under 1 point, the fact criterion would need about 2,400 items, which is more
than the benchmark has. The criteria are therefore decided on point estimates, as the roadmap
states them in points. The interval is reported with every verdict, which is labelled "decided"
when the whole interval falls on one side of the threshold. n = 300 is the smallest draw at which
a gap of about 3 points or more is decided. Running every item would narrow the intervals by
about a third, at about 2.5 times the cost of answering and judging.

## 3. Ingestion into a scratch store (B2)

`adr-eval bench5b fetch` will be a new command that makes no model calls (it is to be built, §7). It
will download the pinned HF revision (`dc3a111e77dbaf8bbaf51ef331f3cfc9b1b5c546`) into
`.cache/graphrag-bench/`, check the file hashes, and write one `.txt` per book. Then two existing
commands run:
`adr ingest --path .cache/graphrag-bench/novel --store .cache/store-5b/novel` and
`adr index .cache/store-5b/novel --system p1-struct-bc-rr`.

The three real stores, `.cache/store-p2/`, every `HEAD` and the 5A configuration files are not
touched. The books have no newlines, so the element tree gives one section per book. The 5B graph
builder will therefore add one `section` node per index chunk (at most 400 tokens). `adr graph
build` does not do this today; it is to be built (§7). PPR mass will then land
on passages, as with HippoRAG2's passage nodes. 5A ruling P7 (chunks are not nodes) is about the
three corpora and is unchanged.

## 4. Closed-vocabulary extraction (B3, B4)

**Predicates** will live in `config/graph/predicates-5b.json`, a new file (to be written, §7) in
the format of `config/graph/predicates.json`, which stays unchanged. As in 5A, the build will refuse
any predicate that is not in the file. The entity kinds will be `person`, `place`, `group`, `thing`
and `event`, added to the node contract for the 5B graph only. They are not in `NODE_KINDS` today.

| Predicate | Domain → range |
|---|---|
| `parent_of`, `spouse_of`, `sibling_of`, `relative_of`, `friend_of`, `opposes`, `works_for` | person → person (`works_for` also → group) |
| `member_of` | person → group |
| `lives_in`, `visits` | person or group → place |
| `located_in` | place or thing → place |
| `owns`, `creates` | person or group → thing |
| `takes_part_in` | person or group → event |
| `occurs_in`; `causes` | event → place; event → event |
| `alias_of` | any → same kind (adds a label to the lexicon) |
| `contains`, `mentions_entity` | document → section; section → entity. Built by code, never extracted |

**Prompt.** `adr graph extract` (to be built, §7) will send one call per window of consecutive
chunks from one book, up to 8,000 tokens. The system part will hold the instructions, the entity
kinds, and the predicate table with domain and range. The user part will hold the window's chunks,
labelled `c0…cN`. It will carry no document id, so an unchanged window hits the reply cache. This is
what makes §6's update cheap, and it is why B-U passes almost by construction (B9). The reply will
be a JSON array of `[subject, subject_kind, predicate, object, object_kind, chunk, quote]`, with at most
40 triples per window and quotes of at most 120 characters. The instructions say: use only the
listed predicates; skip relations that do not fit; use proper names, never pronouns; the quote is
copied exactly from the named chunk.

**Grounding check (code, to be built).** A triple will be kept only if all of these hold:
1. The predicate is in the file, and the domain and range kinds are respected.
2. The chunk label exists.
3. The quote occurs verbatim in that chunk. Its offset gives a span that re-slices from the store by
   construction.
4. The subject and object labels each occur in that chunk, compared with case folded.

Every other triple will be dropped and counted by reason (`out_of_vocabulary`, `domain_range`,
`bad_chunk`, `quote_not_found`, `label_not_in_chunk`, `malformed`). The counts will go into the build
manifest and the write-up. An entity's id will come from its kind and normalised label. Each kept
triple will give one edge whose evidence is the quote's span. The edge's two entities will each get a
`mentions_entity` edge from the passage. Time is open, with `no_valid_time` (P10). As in T3, 100% of
kept edges re-slice and 100% use in-vocabulary predicates.

A closed vocabulary drops relations that open extraction keeps: the gold `evidence_triple`s use open
predicates such as "is also known as" and "married". The drop counts show how much is lost.

## 5. The two paths, run here

The two paths differ only in retrieval. Both use the same answer prompt (written here and frozen
before the canary; the benchmark has no shared answer prompt), the same generator (Sonnet, profile
`claude_code_sonnet`), and the same cut of 2,000 retrieved tokens.

- **Vector + rerank:** the scratch store's `p1-struct-bc-rr` configuration (BM25 + dense hybrid,
  then the cross-encoder reranker). Its `w_bc` and weight are tuned on the dev draw.
  This is the harness's own reranked baseline. It is not the paper's pipeline (pure dense
  bge-large plus bge-reranker-large, top-5 × 256 tokens), and the published 60.92 is not
  reproduced here.
- **Graph:** `p5-ppr` (design §7, `PprSystem` in `src/adr_eval/phase5.py`, which exists) over the
  extracted graph. It will have one change, still to be built: `base` will be the vector path above
  instead of `p2-default`, since the novels have no applicability, dedup or ACL overlays. Seeds will
  come from lexicon matches in the question plus the top `k_seed` chunks of the vector path, and the
  run will rank passage (`section`) nodes. `PPR_GRID` will be tuned on the dev draw and written to
  `config/graph/tuning-5b.json`, a new file, with grid edges flagged.
- **Tuning will make no model calls.** Its proxy will be answer-token recall: the share of the gold
  answer's non-stopword tokens found in the returned text, averaged over the dev draw. Tuning will
  finish, and everything will be frozen, before any test call.

## 6. Scoring and §16.3, with the published comparison numbers

**Scorer: the benchmark's own protocol (labelled as such, design §2.3).** Answer accuracy will use
the prompts and weights of the benchmark's `answer_accuracy.py` verbatim (MIT), ported into the
harness (to be built, §7). That means one gold-statement call per item, shared by both arms through
the reply cache, plus one answer-statement call and one classification call per arm. The 0.25
semantic-similarity part will use bge-large-en-v1.5, loaded locally (a model download, not a model
call). ROUGE-L will be computed by code. **Deviations from the protocol, recorded in every
summary:** the judge is Sonnet through `claude_code_sonnet`, not the repo's default GPT-4-family
judge, because no OpenAI profile is configured. The CLI does not pin temperature, where the repo's
judge runs at 0. The generator is Sonnet, not the paper's small GPT-4o-family model. A Sonnet judge
scoring Sonnet answers may favour them, but it does so for both arms alike.

All intervals are bootstrap 95%, with 10,000 resamples and seed 20261108 (design §14.2).

| # | Criterion (§16.3) | What we measure here | Published number (labelled, not ours) | Threshold |
|---|---|---|---|---|
| B-F | Fact: within 1 point of reranked vector | Mean paired difference in accuracy (graph − vector), 300 test items; paired interval | RAG with rerank 60.92, HippoRAG2 60.14 (Table 2, Novel) | Point estimate ≥ −1.0 |
| B-C | Complex reasoning: within 2 points of the best published graph method | Graph-path mean accuracy, 300 test items, with its interval. The vector path and the paired difference are reported beside it | HippoRAG2 53.38 (Table 2, Novel). This compares across harnesses: generator, judge and sample differ | Point estimate ≥ 51.38 |
| B-T | Prompt tokens | Median answer-call prompt tokens, graph ÷ vector, over the 600 test items | HippoRAG2 1,008 vs RAG 879 (Fig. 8) | ≤ 1.5. Both cut at 2,000 retrieved tokens, so this is near 1 by construction: a check, not a finding. B-U also passes almost by construction (B9) |
| B-I | Index build at most 10% of MS-GraphRAG | Total extraction tokens (input, including cache reads and the CLI's fixed per-call overhead, plus output) per corpus token | MS-GraphRAG 654,673 tokens for about 56k corpus tokens, about 11.7 per corpus token (Table 10). Scaled linearly to the Novel corpus's about 1,132k tokens, that is about 13.2M | ≤ 1.17 tokens per corpus token (about 1.32M for the full corpus). Tokenizers differ, which is labelled |
| B-U | A 1% update at most 3% of a full build | Ten seeded draws (seeds 20261108 + i). In each draw, one sentence is appended to one book's last paragraph (1% of 20 books, rounded up). Measured: extraction tokens re-spent ÷ full-build extraction tokens. **This is not T5's measure (rows recomputed ÷ rows, P22); see ruling B9** | none | Median ≤ 3%, and T5's locality holds. With about 160 windows and one changed, the expected figure is about 0.6%, **so this passes almost by construction, as B-T does.** Rows recomputed are reported beside it. One book is 2% to 8.5% of the rows, so measured by rows the verdict could be fail |

**Honest expectation for B-I: it will probably fail.** Reading the corpus once costs 1 token per
corpus token, which is 8.5% of MS-GraphRAG's published rate before any instruction or output tokens.
The smallest prompt recorded in this repo's reply cache is about 1,760 input tokens, so that is the
most the fixed overhead of a Claude Code call can be. At about 160 windows, the instructions,
overhead and terse output add 0.5 to 0.8 tokens per corpus token. The expected figure is therefore
about 1.5 to 1.9 tokens per corpus token, or 13% to 16% of MS-GraphRAG. Larger windows bring it
down only slowly and cost extraction quality. A fail is a valid result (design §1), and it would be
recorded with the measured split between corpus, overhead and output.

**Two criteria pass almost by construction, so they test little.**
- **B-T:** both paths are cut at the same 2,000 retrieved tokens.
- **B-U:** measured in extraction tokens, only the one changed window misses the reply cache, which
  gives about 0.6%. The verdict therefore depends on the choice of measure. That choice is ruling B9,
  for the user to accept or overturn. Under T5's rows it would be 2% to 8.5% per draw, and the
  verdict could be fail.

## 7. Commands and outputs

**What exists and what does not, at commit 0500959.**

- **Existing:**
  - `adr ingest --path … --store …`;
  - `adr index <store> --system p1-struct-bc-rr`;
  - `adr graph build --store …` (5A builders only);
  - `PprSystem` and `PPR_GRID` in `src/adr_eval/phase5.py`;
  - `adr_store.tables.extract.metered_client`;
  - the `claude_code_sonnet` profile;
  - the reply cache.
- **To be built (none of it exists at 0500959):**
  - `adr-eval bench5b fetch`, `update`, `answer`, `judge` and `verdicts`;
  - `adr graph extract` and its grounding check;
  - `config/graph/predicates-5b.json`;
  - `config/graph/tuning-5b.json`;
  - the entity kinds `person`, `place`, `group`, `thing` and `event` in the node contract;
  - a 5B source for `adr graph build` that adds per-chunk `section` nodes and the extracted edges;
  - `PprSystem` with the vector path as `base`;
  - the benchmark's accuracy prompts, ported into the harness.

A 5B implementation plan will follow approval. It will specify, build and stub-test all of the
above, making no model calls, before any canary.

Every command below that can call a model will require `--max-calls`, which counts every transport
attempt (`adr_store.tables.extract.metered_client`). Each will stop before work that would exceed
the cap, and `--canary` will make at most 3 calls inside the same share. The command lines are the
planned interface.

- `adr graph extract --store .cache/store-5b/novel --predicates config/graph/predicates-5b.json --generator claude_code_sonnet --max-calls N [--canary]`
  will write the extraction overlay and its drop counts. Then `adr graph build --store .cache/store-5b/novel`
  will build the graph by code, once its 5B source exists.
- `adr-eval bench5b update --store .cache/store-5b/novel --draws 10 --generator claude_code_sonnet --max-calls N` will run B-U.
- `adr-eval bench5b answer --arm vector|graph --split test --generator claude_code_sonnet --max-calls N [--canary]`
  will write answers, contexts and prompt tokens to `runs/`.
- `adr-eval bench5b judge --runs <vector run> <graph run> --judge claude_code_sonnet --max-calls N [--canary]`
  will score both answer runs.
- `adr-eval bench5b verdicts` will make no calls: it will compute B-F to B-U and write
  `results/phase5/README.md` §5B (totals only).

## 8. Call budget (needs the user's approval)

Sonnet through the Claude Code adapter (`claude_code_sonnet`), billed to the subscription. Every
call records the model that answered. Shares are per command, retries included, with about 5%
margin for transport retries.

There are two options that differ only in the test draw:
- **Option A (proposed):** 300 + 300 items, so the answer runs cover 600 test items.
- **Option B (cheaper):** 200 + 200 items, so the answer runs cover 400 test items.

The `--max-calls` values are each option's caps.

| Command | Kind | Purpose (per test item) | A: cap (`--max-calls`) | A: expected | B: cap (`--max-calls`) | B: expected | Canary inside the share |
|---|---|---|---|---|---|---|---|
| `adr graph extract` | index build | About 160 windows of ≤ 8,000 tokens, 1 call each (the same in A and B) | 200 | ≈ 165 | 200 | ≈ 165 | The first 3 windows, checked for drop rate and JSON before the rest |
| `adr-eval bench5b update` | index build | 10 draws × the one changed window (the same in A and B) | 15 | ≈ 10 | 15 | ≈ 10 | The first draw |
| `adr-eval bench5b answer --arm vector` | answer generation | 1 call per test item (600 in A, 400 in B) | 630 | ≈ 603 | 420 | ≈ 403 | 3 dev items |
| `adr-eval bench5b answer --arm graph` | answer generation | The same items | 630 | ≈ 603 | 420 | ≈ 403 | 3 dev items |
| `adr-eval bench5b judge` | benchmark judge | 1 shared gold-statement call + 2 calls × 2 arms = 5 per item (3,000 in A, 2,000 in B) | 3,150 | ≈ 3,003 | 2,100 | ≈ 2,003 | 1 dev item: gold statements, answer statements, classification |
| | | **5B total** | **4,625** | **≈ 4,384** | **3,155** | **≈ 2,984** | |

- By kind, option A: index build 215 (expected about 175), answer generation 1,260 (about 1,206),
  benchmark judge 3,150 (about 3,003). By kind, option B: 215 (about 175), 840 (about 806), and
  2,100 (about 2,003). In both options the judge drives the cost, not extraction.
- Tokens, roughly: extraction 1.8M to 1.9M, answers about 5M, judging about 7M. That is about 14M
  in all, or roughly $50 notional at list price (recorded per row, $0 against `--max-dollars`).
  Rate limits, not dollars, set the pace.
- The index-build shares and the answer + judge shares can be approved separately. With the index
  build alone, B-I and B-U are measured and B-F, B-C and B-T are "not measured". Answers need the
  graph, so they need the index build too.
- Option B's intervals are ±3.5 to ±4.9 on fact and ±4.2 on complex reasoning (§2). Its tokens
  are about two thirds of option A's for answering and judging.
- Kept out: summarize and creative generation (about 1,500 more calls for 150 summarize items, if
  wanted later), any Medical run, judging retrieval, and any rerun after a test result.

## 9. Rulings made without the user (5B)

| # | Ruling | Why | Cost if wrong |
|---|---|---|---|
| B1 | Novel only. All 20 books ingested. 300 + 300 fact and complex-reasoning test items, stratified by book, seed 20261108 | The design's numbers come from Novel; the full corpus keeps the published distractors; judge calls set the cost | Summarization, where graphs won, goes unmeasured; verdicts are point estimates |
| B2 | A scratch store `.cache/store-5b/novel`, with one passage node per chunk | Nothing earlier changes; the books have no structure | Passage nodes differ from the 5A graphs' sections |
| B3 | A separate 19-predicate narrative vocabulary (17 extracted, 2 code-built) in `predicates-5b.json` | The 5A predicates describe regulations and papers, not novels | Relations outside the list are dropped (counted) |
| B4 | Grounding: the quote re-slices from its chunk and both labels occur in that chunk; anything else is dropped and counted | Design §2.3: no edge without evidence | Pronoun-only relations are lost |
| B5 | Vector path = `p1-struct-bc-rr` on the scratch store; `p5-ppr` seeds from it | The fairest base inside this harness | Not the paper's dense-only RAG |
| B6 | The benchmark's accuracy prompts and weights, judged by Sonnet | No OpenAI profile is configured; the protocol is kept | Not comparable point for point with the published numbers (labelled) |
| B7 | Verdicts on point estimates, with intervals and "decided" labels | No n the benchmark has can decide "within 1 point" by interval | A pass may sit inside the noise (its interval says so) |
| B8 | B-I is compared per corpus token against MS-GraphRAG's one-book figure, scaled linearly | It is the only published index cost | MS-GraphRAG's cost may not scale linearly |
| B9 | B-U is measured in extraction tokens re-spent, not in T5's rows recomputed ÷ rows (P22). Rows are reported beside it | In 5B, the model extraction is the costly part of a build; the code rebuild of rows is cheap | The choice decides the verdict. In extraction tokens it is about 0.6%, a near-certain pass. In rows, one book is 2% to 8.5% of the corpus, so the verdict could be fail |

## 10. The approval question

> Do you approve the 5B call budget, as caps (`--max-calls`)?
>
> **Option A (proposed, 300 items per type):**
> - `adr graph extract`: 200
> - `adr-eval bench5b update`: 15
> - `adr-eval bench5b answer --arm vector`: 630
> - `adr-eval bench5b answer --arm graph`: 630
> - `adr-eval bench5b judge`: 3,150
> - **Total cap: 4,625 Sonnet calls** (expected use about 4,384)
>
> **Or option B (200 items per type):**
> - `adr graph extract`: 200
> - `adr-eval bench5b update`: 15
> - `adr-eval bench5b answer --arm vector`: 420
> - `adr-eval bench5b answer --arm graph`: 420
> - `adr-eval bench5b judge`: 2,100
> - **Total cap: 3,155 Sonnet calls** (expected use about 2,984)
>
> Both options use the Novel subset and the protocol fixed above, including rulings B1–B9. Note
> B9: B-U is measured in extraction tokens, not rows. You can also approve the index-build caps
> alone (215).

No 5B model call is made before this approval.
