# Phase 4 results: knowledge units and enforcement

> **Part 4A only.** These are the measured numbers for Part 4A (units and retrieval), recorded
> on 10 December 2026 under the Phase 4 design (§17, thresholds fixed before any result).
> Part 4A made **399** model calls of the **465** the user approved for it, all in the three
> model-call commands of Task 13 Steps 1–4; every step after them, this write-up's included,
> ran from the reply cache with `--max-calls 0` or opened no model client. Part 4B has not run.

**Verdict (4A).** R2 passes and R1 fails; every other 4A criterion that was measured holds,
except U2, which was already below its bar before this run (Task 9) and is unchanged.
- **R2 passes.** `p4-units` (`procedure_lookup`) beats `p2-default` on Hit@5 over the 76
  pooled procedure test items by **+0.237 [+0.132, +0.342]**, and on each corpus (gov +0.268,
  bench +0.200).
- **R1 fails.** On the 81 gov-rules test items, `p4-units` (`rule_lookup` with closure)
  reaches a rule-ID recall at 2,000 tokens of 0.938 against `p2-default`'s 0.926:
  **+0.012 [−0.062, +0.086]**, below the bar of a lower bound above +0.02. The baseline
  already finds the drawn provision in 75 of 81 items, so there is little room. Units find
  closure targets far better (closure recall 1.000 against 0.539, +0.461 [+0.233, +0.694])
  in fewer tokens (2,155 against 3,194 at rank 10), and an older-version item is never missed
  (14 of 14 against 13 of 14).
- **E1 passes** on every procedure field (99.7% to 100% of quotes grounded).
- **T1–T6 pass**, as do **U1, U3, S1, S2 and D1**. **U2 fails** as in Task 9 (98.55% of
  explicit in-part references resolved, bar 99%); see [U2](#u2-citation-closure).

Points that need care when reading these numbers:
- **The gold is code over the source structure; the questions are a model's.** Each question
  was phrased by a model from the source text (spec §14), so it shares vocabulary with it, which
  helps every system. The gold is exact about which provision or procedure a question came from,
  but another one may also answer it.
- **gov runs on the Phase 3A tables.** gov's `tables/HEAD` is the 3A build: the Phase 3B
  drawbridge tables and second-pass facts need a model cache that was lost with an earlier
  container, so the gov units hold no drawbridge table records. See [Limits](#limits-and-departures).
- **The tenants are synthetic**, as in Phases 2 and 3.

Design: [`docs/superpowers/specs/2026-11-21-phase4-design.md`](../../docs/superpowers/specs/2026-11-21-phase4-design.md).
Plan: [`docs/superpowers/plans/2026-11-21-phase4.md`](../../docs/superpowers/plans/2026-11-21-phase4.md), Task 13.
Phase 3 results: [`results/phase3/README.md`](../phase3/README.md).

## What was run

- **Model calls only in Task 13 Steps 1–4** (see [the ledger](#model-call-ledger)), every
  transport attempt counted. The reply cache `.cache/llm` (local, not committed) held 0 files
  before the run (it was lost with the previous container) and 399 after it.
- **Scratch stores only.** Every build and measurement used `.cache/store-p2/<corpus>`.
- **ACL.** Each store's ACL was re-synced (`adr acl sync`) before the gates, the runs and each
  probe, since the freshness check (3,600 s) refuses older snapshots (F3). A sync writes a new
  ACL snapshot id; its `entries_sha256` is unchanged.

| Store | Content snapshot | Tables HEAD | Units HEAD (promoted here) | Unit index (pinned) | ACL `entries_sha256` |
|---|---|---|---|---|---|
| `.cache/store-p2/gov` | `64dbc1370384…` (manifest snapshot `4e08cf2557d6…`, re-pinned) | `d8fdd761ecc940ea…` (3A) | `6dee13be195923e1d038cbd860fad58716a76d967e79120d519eaf6e0449123a` | `8cf1108f600b…` | `6c7f298fd4af…` |
| `.cache/store-p2/research` | `97c415b1aa71…` | `62604e913378…` | `a2e70511c9c567e4b7e9c89da1af10d16d0211b0508add5a0ae6e43942eb3acd` (unchanged: no procedures) | `3b49051b29b1…` | `7f8fb0e62d37…` |
| `.cache/store-p2/bench` | `7d8d1f8adda6…` | none | `a567debd4af7ba90bf6cea23de24925b446be4e6fe58b31a11661d4871671985` | `3f60df5c8723…` | `e1ca0a6ae0f1…` |

The gov active index (`p1-struct-bc`) has fingerprint `5f0ae51b8d9d…`.

## Units

| Store | concept | rule_card | procedure | faq | table_record | Total | Rejected |
|---|---|---|---|---|---|---|---|
| gov | 1,666 | 10,719 | 101 | – | 1,343 | 13,829 | 0 |
| research | 1,299 | – | – | – | 126 | 1,425 | 0 |
| bench | 171 | – | 70 | 63 | 90 | 394 | 0 |

- **Procedure pass** (`procedure-compile@1`, profile `claude_code_sonnet`): one call per
  procedure, 171 procedures (101 IRM sections, 70 bench documents), 0 failed calls, every reply
  served by the profile's model. Model-written fields left null: `not_for` `absent` 79 (gov) and
  43 (bench), i.e. stated only where the text says what a procedure is not for (P22);
  `problem_abstractions` `ungrounded` 1 (gov); `trigger_examples` `ungrounded` 1 and
  `unparseable` (over the limit of 3) 1 (gov). `adr units build --with-passes procedure
  --max-calls 0` fills the fields from the cache.
- **Promotion** (`adr units gate --max-flips 0`): gov, the first promotion (against an empty
  build), on gov-rules v0.1 and gov-procedures v0.1 dev and test items: 0 flips of 150 cases,
  126 gains. bench, against the Task 6 code-only build `d50f23029eed…`, on bench-procedures
  v0.1: 0 flips of 50 cases, 7 gains.
- **Tuning** (`adr-eval p4-tune`, dev items only, then fixed; `config/units/tuning.json`):

| Store | Dev items | Field weights changed from 1 | `w` | Dev nDCG@10 |
|---|---|---|---|---|
| gov (one command, both sets) | gov-rules 19, gov-procedures 9 | rule_card title 3, ref 3, body 3; procedure title 2, ref 3, labels 2, aids 3 | 0.50 | 0.739 (rule_card 0.613, procedure 0.889) |
| bench | bench-procedures 15 | procedure title 2, aids 2 | 1.00 | 0.826 |

  gov's `w` is the lowest value of the grid (0.50 to 1.00); a lower one was not tried.

## Golden sets

| Set | Items | dev | test | Committed | Rejected phrasings |
|---|---|---|---|---|---|
| [gov-rules v0.1](../../golden/gov-rules/v0.1/README.md) | 100 (117: 40, 165: 30, 73: 30; 20 from older versions) | 19 | 81 | yes | 26 |
| [gov-procedures v0.1](../../golden/gov-procedures/v0.1/README.md) | 50 | 9 | 41 | yes | 2 |
| [bench-procedures v0.1](../../golden/bench-procedures/v0.1/README.md) | 50 | 15 | 35 | README only (P30) | 0 |

Redraws: gov-rules 26 rejected phrasings in 126 calls (24 heading 3-grams, 2 source 6-grams;
22 of them in 33 CFR 165, whose safety-zone headings are distinctive), with 8 draws replaced
after a second rejection; gov-procedures 2 (both accepted at repeat 1); bench 0.

## R1: rule-ID recall at 2,000 tokens (gov-rules v0.1, test, 81 items)

Each system gets each item's `as_of` (P36); `p1-struct-bc` has none and is reported beside.
Paired bootstrap, 10,000 resamples, seed 20261108; differences are system − `p2-default`.
Evidence: `run-summaries/gov-rules-<system>-test-p4-20261210T0645…–0647…` (one per system;
the reference config records `phase1_repinned`, P57) and `run-summaries/p4-compare/r1-*.json`.

| System | Recall | Recall@10 | MRR | Tokens@10 | Closure recall (15 items) |
|---|---|---|---|---|---|
| `p2-default` (reference) | 0.926 | 0.926 | 0.695 | 3,194 | 0.539 |
| `p1-struct-bc` (no `as_of`) | 0.691 | 0.815 | 0.446 | 3,186 | 0.233 |
| `p2-default-scoped` (eCFR only) | 0.926 | 0.926 | 0.708 | 3,239 | 0.539 |
| **`p4-units`** (`rule_lookup`, closure on) | **0.938** | 0.926 | 0.755 | 2,155 | **1.000** |
| `p4-unit-search` (all types, no routing) | 0.938 | 0.889 | 0.735 | 943 | 0.333 |

| Comparison | Metric | Difference [95% CI] | Verdict |
|---|---|---|---|
| **`p4-units` − `p2-default`** | **recall** | **+0.012 [−0.062, +0.086]** | **R1 fails** (lower bound ≤ +0.02) |
| `p4-units` − `p2-default` | closure recall | +0.461 [+0.233, +0.694] | |
| `p4-units` − `p2-default` | MRR | +0.060 [−0.018, +0.139] | |
| `p4-units` − `p2-default` | recall@10 | +0.000 [−0.074, +0.074] | |
| `p4-units` − `p2-default-scoped` | recall | +0.012 [−0.062, +0.086] | |
| `p4-unit-search` − `p2-default` | recall | +0.012 [−0.062, +0.099] | |
| `p2-default-scoped` − `p2-default` | recall | +0.000 [+0.000, +0.000] | |
| `p1-struct-bc` − `p2-default` | recall | −0.235 [−0.333, −0.148] | |

By part, recall of `p2-default` → `p4-units`: 33 CFR 117 (32 items) 0.938 → 0.969;
33 CFR 165 (25) 1.000 → 0.960; 47 CFR 73 (24) 0.833 → 0.875. Older-version items (14):
0.929 → 1.000; newest (67): 0.925 → 0.925.

**Secondary R1** (golden gov v0.2, the 164 v0.1 test items with eCFR evidence, re-mapped to
the re-pinned doc ids): 23 of the 164 have evidence that overlaps no provision and are not
scored, so **141** are (165: 62, 73: 58, 117: 21), not the 164 of the plan. `p2-default` 0.411,
`p4-units` 0.313: **−0.098 [−0.153, −0.045]** (`gov-v0.1-ecfr-*-test-p4-20261210T0650…`,
`p4-compare/r1sec-p4-units-recall.json`). A likely reason, not tested here: these
questions were written for Phase 0 passages, which often span several paragraphs, while a rule
card is one paragraph.

## R2: procedure top-5 (test; gov-procedures 41 items, bench-procedures 35)

A ranked list is mapped to IRM sections or bench documents and deduplicated in rank order.
Evidence: `run-summaries/gov-procedures-<system>-test-p4-20261210T0647…–0650…`,
`run-summaries/bench-procedures-<system>-test-p4-20261210T0652…–0653…` (the bench reference
config records `reference_tuning`, P56) and `run-summaries/p4-compare/r2-*.json`.

| System | gov Hit@5 | gov Hit@1 | gov MRR | bench Hit@5 | bench Hit@1 | bench MRR |
|---|---|---|---|---|---|---|
| `p2-default` (reference) | 0.610 | 0.341 | 0.478 | 0.771 | 0.514 | 0.627 |
| `p1-struct-bc` | 0.610 | 0.341 | 0.478 | 0.771 | 0.514 | 0.627 |
| `p2-default-scoped` (candidates only) | 0.707 | 0.415 | 0.540 | 0.914 | 0.771 | 0.838 |
| **`p4-units`** (`procedure_lookup`) | **0.878** | 0.707 | 0.792 | **0.971** | 0.829 | 0.898 |
| `p4-unit-search` | 0.902 | 0.780 | 0.835 | 0.971 | 0.800 | 0.884 |

| Comparison | Metric | gov | bench | Pooled (76) | Verdict |
|---|---|---|---|---|---|
| **`p4-units` − `p2-default`** | **Hit@5** | +0.268 [+0.098, +0.439] | +0.200 [+0.086, +0.343] | **+0.237 [+0.132, +0.342]** | **R2 passes** (lower bound > +0.02; each point ≥ 0) |
| `p4-units` − `p2-default` | Hit@1 | +0.366 [+0.146, +0.561] | +0.314 [+0.114, +0.514] | +0.342 [+0.197, +0.474] | |
| `p4-units` − `p2-default` | MRR | +0.314 [+0.152, +0.468] | +0.270 [+0.128, +0.417] | +0.294 [+0.189, +0.401] | |
| `p4-units` − `p2-default-scoped` | Hit@5 | +0.171 [+0.024, +0.317] | +0.057 [−0.057, +0.171] | +0.118 [+0.026, +0.224] | |
| `p4-unit-search` − `p2-default` | Hit@5 | +0.293 [+0.146, +0.440] | +0.200 [+0.086, +0.343] | +0.250 [+0.145, +0.355] | |
| `p2-default-scoped` − `p2-default` | Hit@5 | +0.098 [+0.024, +0.195] | +0.143 [+0.029, +0.257] | +0.118 [+0.053, +0.197] | |

About half of the gain over `p2-default` comes from searching only procedure candidates
(`p2-default-scoped`); the rest, +0.118 pooled, from the unit representation.
`p1-struct-bc` equals `p2-default` on both procedure sets: procedure items carry no `as_of`,
so the two systems rank the same chunks.

## E1: grounding of the procedure fields

Share of the quotes the model gave that re-slice from the procedure's text, before ungrounded
values are dropped (`procedure-pass-report.json` of each store). Threshold ≥ 95% per field.

| Field | gov | bench | Both | Verdict |
|---|---|---|---|---|
| `when_to_use` | 258 / 258 | 179 / 180 | 437 / 438 (99.8%) | pass |
| `not_for` | 36 / 36 | 43 / 43 | 79 / 79 (100%) | pass |
| `trigger_examples` | 280 / 280 | 203 / 204 | 483 / 484 (99.8%) | pass |
| `problem_abstractions` | 442 / 443 | 304 / 305 | 746 / 748 (99.7%) | pass |

The rule enrichment pass (the other half of E1) belongs to Part 4B.

## T1–T6

| # | Result | Evidence |
|---|---|---|
| T1 | **Pass.** In a `cp -a` copy of each store with `units/` removed, `adr units build` (gov and bench `--with-passes procedure --max-calls 0`) in a fresh process gave the same units ids and byte-identical files (gov 9 of 9, research 5 of 5, bench 9 of 9). With `units-index/` also removed, the copies promoted and `adr units pin` rebuilt the same unit index ids (`8cf1108f600b`, `3b49051b29b1`, `3f60df5c8723`), the gov dense vectors byte-identical (4 of 4 files). | `run-summaries/4a-checks/checks.json` |
| T2 | **Pass.** Every R1 and R2 run and every probe set was run twice in fresh processes, with identical rows and summaries: 17 retrieval run pairs (gov-rules 5, gov-procedures 5, bench-procedures 5, secondary 2) and 14 probe-set pairs (gov: define, procedures, closure, applicability, fail-closed, leak, equivalence, MCP; bench: define, procedures, leak, equivalence, MCP; research: define). | `run-summaries/4a-checks/checks.json` |
| T3 | **Pass.** Every stored span of every promoted unit re-slices: gov 94,219 spans, research 3,346, bench 2,407 (the procedure fields' quotes included). | as T1 |
| T4 | **Pass.** 15,648 of 15,648 promoted units carry exactly one `doc_id`, the envelope (applicability, status, contract) and their compiler or spec version. | as T1 |
| T5 | **Pass.** `test_a_spec_change_recompiles_only_its_group` | `tests/store/test_units_procedure_pass.py` |
| T6 | **Pass.** `test_gate_refuses_too_many_flips_and_keeps_head` | `tests/store/test_units_build.py` |

## Access and units probes on the promoted builds (no model calls)

Every probe ran on the promoted units (gov `6dee13be1959`, bench `a567debd4af7`, research
`a2e70511c9c5`) after `adr acl sync`, as user and tenant callers of the synthetic directory.
The leak, equivalence and MCP probes build their reference stores' units with the store's
procedure pass from the cache (P55, `--generator claude_code_sonnet`).

| # | Result | Evidence runs (`run-summaries/`) |
|---|---|---|
| S1 | **Pass.** 0 leaks in 400 unit leak probes (gov 300, bench 100; by id, term, query, closure and error message), each compared with a store built from the caller's documents alone; 0 leaks in 120 of them re-run through MCP (gov 60, bench 60); the five unit tools equal a reference store in **1,000 of 1,000** calls (gov 500, bench 500; 20 views each). | `probes-units-leak-gov-20261210T070754`, `probes-units-leak-bench-20261210T061503`, `probes-units-mcp-gov-20261210T073049`, `probes-units-mcp-bench-20261210T061911`, `probes-units-equivalence-gov-20261210T071901`, `probes-units-equivalence-bench-20261210T062912` |
| S2 | **Pass.** 150 of 150 fail-closed probes (F1–F5 and no entry × 5 tools × 5 callers, gov) returned no content; every log line of every probe set carries the caller, principals, ACL snapshot, ACL decision and the units id (log scans complete in every set). bench has no rule card, which the fail-closed probe needs, so it ran on gov only, as in Task 9. | `probes-units-failclosed-gov-20261210T070711` |
| U1 | **Pass.** 12,242 of 12,242 `define` probes correct (gov 4,226, bench 1,071, research 6,945), 0 senses from hidden documents. | `probes-units-define-gov-20261210T070052`, `probes-units-define-bench-20261210T061450`, `probes-units-define-research-20261210T063957` |
| U2 | **Fail** (unchanged since Task 9). See below. | `probes-units-closure-gov-20261210T070604` |
| U3 | **Pass.** 171 of 171 procedures (gov 101, bench 70): valid IR, Mermaid and SKILL.md re-parse to the IR's graph and step count, stable renderings, names unique; the longest description is 450 characters (≤ 1,024). | `probes-units-procedures-gov-20261210T070556`, `probes-units-procedures-bench-20261210T061501` |
| D1 | **Pass.** The MCP legs above ran through an `adr mcp` server per caller; 144 of 144 handle replays identical (gov 67, bench 77), every handle naming the units. | the two `probes-units-mcp-*` runs |
| Applicability | 255 of 255 probes (default and `as_of` over 50 dates, the three eCFR versions); 0 units of documents not in force. | `probes-units-applicability-gov-20261210T070625` |

The first bench equivalence run (`…061652`, not kept) also passed 500 of 500, but its log scan
counted 70 extra lines in the bench store's log: bench retrieval runs (the T2 reruns) overlapped
it in time and wrote to the same log. It was rerun twice with nothing else running; both reruns
are complete and identical.

### U2: citation closure

Every explicit in-part reference of every gov rule card (census): 3,337 of 3,386 resolved
(98.55%) over all versions, 1,123 of 1,138 (98.68%) in the newest versions; bar 99%. Unresolved,
each listed with its reason: `paragraph_missing` 36, `part_reference` 21, `section_missing` 13
(all versions). The counts equal the build's closure report and Task 9's figures: the re-pin
touched only IRM pages, so the eCFR rule cards are unchanged.

## Model-call ledger

Shares are per command (§16); each canary's budget units count against its command's share.

| Command | Canary | Full run | Used / share |
|---|---|---|---|
| `adr units compile --procedures` | `--limit 3`: 3 | 168 (3 cached) | **171 / 225** |
| `adr-eval golden rules --gen` | `--limit 15`: 15 | 105, stopped at its cap (exit 1, nothing written); rerun with the user's extra 12: 6 (120 cached) | **126 / 132** (120 + 12 approved) |
| `adr-eval golden procedures --gen` | `--limit 15` per set: 30 | 72 (30 cached) | **102 / 120** |
| **Total** | | | **399 / 465** |

Every call was served by `claude-sonnet-5-5`, the profile's model. The gov-rules share ran out
after 94 of its 100 items because 33 CFR 165 needed many redraws; the run stopped cleanly and the
user approved 12 more calls, of which the rerun used 6. The 4A total stays within the 465
approved for Task 13.

## Limits and departures

- **gov runs on the 3A tables.** gov `tables/HEAD` is the 3A build `d8fdd761ecc940ea…`. The 3B
  drawbridge tables and second-pass facts need the model cache that was lost with an earlier
  container and are not present, so the gov units hold no drawbridge table records. **R1, R2,
  the gov tuning and the gov probes were measured on a build without them, and must be rerun with
  `--max-calls 0` once the 3B tables are restored or redone.** The golden generators and the
  procedure pass read source text, not units, so their model calls are unaffected.
- **gov IRM re-pin and golden gov v0.2.** Four IRM pages were re-pinned on 2026-12-08
  (`corpora/gov/README.md`), so every gov id changed (manifest snapshot `4e08cf2557d6…`, store
  `64dbc1370384…`, index `5f0ae51b8d9d…`). The secondary R1 reads golden gov v0.2: the v0.1
  items with the four doc ids and the snapshot mapped.
- **P55** (unit reference stores replay the procedure pass): the leak, equivalence and MCP probes
  build their reference stores' units with the store's procedure pass from the cache, at zero
  calls; before it they refused every store whose units the pass had filled.
- **P56** (recorded Phase 1 tuning): the bench and research v0.1 golden items were lost with the
  previous machine, so the Phase 1 reference under `p2-default` and `p2-default-scoped` takes on
  bench the `w_bc` 1 and `w` 0.7 recorded from its committed Phase 1 dev run
  (`config/phase1_tuning.json`), held to that run's store snapshot and index fingerprint. gov
  still tunes on its items.
- **P57** (re-pinned ids): after the re-pin, the check that the rebuilt gov reference reproduces
  the committed Phase 1 runs compares the store snapshot and index fingerprint through
  `config/repinned_ids.json` (`f002821f…` → `64dbc137…`, `54c12a3c…` → `5f0ae51b…`); weights are
  compared unmapped, and each gov run config records `phase1_repinned`.
- **The gov-rules share ran out** (126 of 132 after the user's extra 12; see the ledger).
- **The secondary R1 scores 141 items, not 164**: 23 test items' evidence overlaps no provision.
- **gov's tuned `w` is at the grid's lower edge** (0.50).
- **The units probes on bench skip `units-failclosed`**: it needs a rule card, and bench has
  none (as in Task 9, where it ran on gov only).

## Files

- `run-summaries/<run>/summary.json`: each retrieval run's config and summary, rows stripped
  (no item id); each probe run's `summary.json` and `summary.md`.
- `run-summaries/p4-compare/*.json`: the paired comparisons (no item id).
- `run-summaries/4a-checks/checks.json`: T1–T4, T2 pairs, E1 and the ledger.
- Earlier Phase 4 summaries (Tasks 6–9, the rebuild) stay where they are.
