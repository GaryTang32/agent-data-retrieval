# Phase 5 results: graph and navigation (Part 5A)

> **Part 5A only**, measured in December 2026 under the
> [Phase 5 design](../../docs/superpowers/specs/2026-12-11-phase5-design.md) (§16, thresholds
> fixed before any result). It used **1,556** of the **1,710** model calls the user approved.
> Part 5B (GraphRAG-Bench) has not run.

**Verdict.** The graph, the tree and the pages are built correctly, and none of them earns its
place. **K2 fails and all five layers are dropped**, so `config/graph/layers.json` has every layer
off and `adr mcp` serves none of the graph tools by default. The code and tests stay (P21).

| | Criterion | Result | Deciding number |
|---|---|---|---|
| K2 | Graph arm's exact-set accuracy ≥ 0.90 | **Fail** | **0.420** (58 of 138) |
| L1 | Graph tools | **Dropped** | Exact accuracy 0.739 (flat) → 0.420 (graph): −0.319 [−0.420, −0.217]; and K2 fails |
| L2 | `p5-ppr` | **Dropped** | gov-graph recall −0.356 [−0.496, −0.210]; research-graph −0.445 [−0.570, −0.324] |
| L3 | Communities | **Dropped** | Overview recall +0.000 [0.000, 0.000], at the same tokens |
| L4 | Navigation tree and facets | **Dropped** | Gold opened 0.613 (flat) → 0.440 (tree): −0.173 [−0.280, −0.080], at 1.19× the tokens |
| L5 | Pages | **Dropped** | gov v0.2 −0.105 [−0.263, 0.000]; gov-rules −0.444 [−0.556, −0.333] |

Every interval is the paired 95% bootstrap (10,000 resamples, seed 20261108), layer − reference.
`verdicts.json` holds the verdicts as computed.

Points that need care when reading these numbers:
- **The reply cap is not the whole explanation for the graph arm's loss, but it is part of it.** The
  gap remains on the questions an ideal plan can answer within the cap; the cap still cost items
  there ([G](#k2-and-l1-comparison-g)).
- **Most of the graph arm's loss is on gov** ([by corpus](#by-corpus-and-stratum)).
- **The harness changed once after the freeze**, prompted by a test item, when both G runs were
  complete and one N arm was partly done ([departures](#departures)).
- **The gold and the graph read the same sources** ([circularity](#circularity)).
- **gov runs on the Phase 3A tables** ([limits](#limits)).
- One model played the agent, once per item; its sampling is not pinned.

## Build criteria (§16.1)

Measured with no model call. The evidence is [`realdata.json`](realdata.json) unless another file is
named.

| # | Result | Number |
|---|---|---|
| T1 | Pass | All 3 graphs rebuild in a fresh process to the same graph id and the same bytes, with the same lint report and community caches |
| T2 | Pass | All 4 agent test runs replay identically at 0 calls (138, 138, 75 and 75 items). N tree does so only with `config/graph/layers.json` as of `4d26f4c`, because the layers are now off ([limits](#limits)). All 35 test retrieval runs give the same rows and summaries when run again; only run times and ACL sync stamps differ. The probe sets were identical in Task 14 |
| T3 | Pass | Graph checks pass on every node and edge (closed vocabulary, domain, range, ids). Every stored span lies inside its document: 63,154 node spans and 180,258 edge spans. All 25,728 page claims equal the stored text. Document and section nodes carry no separate evidence; they are places in a document themselves ([`t3-t4-real-stores.json`](run-summaries/t3-t4-real-stores.json)) |
| T4 | Pass | Every edge has valid time or `no_valid_time`. 33 of 33 `as_of` probes over the 7 gov chains return the version in force. No edge of the real graphs has been invalidated yet, so keeping invalidated edges is shown on fixtures only |
| T5 | Pass | Median share of rows recomputed for a 1% edit: gov 0.04%, research 0.23%, bench 0.85% (bar 3%). Maximum: 9.68%, 0.42%, 1.33%. Local, and identical to a full build, in all 30 draws |
| T6 | Pass | A candidate with a flip is refused and `graph/HEAD` does not move (`tests/store/test_graph_gate.py`) |
| K0 | Pass | gov-graph 100 of 100 and research-graph 80 of 80 plans give exactly the gold (bar 98%) |
| N1 | Pass, with every layer on and with the shipped switches | 20 views per corpus, every layer on: largest index 10,240 bytes (limit 10,240), deepest level 3 (limit 4), 0 broken links, 0 hidden titles, 0 unreachable documents |
| F1 | Pass | Used: gov `doc_type`, research `group`, bench `source_system`. Failing and not used: gov `subpart`; research `topic`, `venue`, `year`; bench `channel` ([`facets.json`](facets.json)) |
| S1 | Pass | 0 leaks in 500 probes per corpus and in 60 exported trees; 1,000 of 1,000 calls per corpus equal a graph built from the allowed documents only |
| S2 | Pass | 225 of 225 fail-closed cases per corpus returned no content; every log line is complete |
| D1 | Pass | 120 MCP probes per corpus with 0 leaks. All handle replays identical (163, 178, 136), every handle naming its graph |
| X1 | Pass where measurable | `p4-units` equals the committed runs on gov-rules and bench-procedures, and `p2-default` equals its committed summary on gov; `tables/HEAD` and `units/HEAD` are unchanged. **Not measurable:** `p2-default` on research and bench, whose v0.1 golden items were lost with an earlier container, and `p4-units` on research, which has no Phase 4 golden set |

## K2 and L1: comparison G

138 test items (gov-graph 80, research-graph 58), 3 replies per item, scored by code. The flat arm
has `search`, `grep`, `read` and the table and unit tools; the graph arm has the graph tools and
`read`.

| | Flat | Graph | Graph − flat |
|---|---|---|---|
| Exact-set accuracy | 0.739 (102) | **0.420** (58) | **−0.319 [−0.420, −0.217]** |
| Mean F1 | 0.798 | 0.474 | −0.323 [−0.416, −0.229] |
| Median tokens per item | 24,292 | 17,696 | 0.73× |
| gov-graph exact | 58 of 80 | 24 of 80 | |
| research-graph exact | 44 of 58 | 34 of 58 | |

The graph arm uses fewer tokens, but the token route to "beats" requires accuracy not worse, and
it is worse.

**The user's stratification**, fixed before the test run and reported beside the gates. K2 and L1
read all 138 items. An item is `within_caps` when its plan can be answered in two replies of
three tool calls each, leaving the third reply for the answer. Otherwise it is `cap_bound`: the
3-reply cap alone can stop the graph arm.

| Stratum | Items | Exact, flat → graph | Difference | Median tokens, flat → graph |
|---|---|---|---|---|
| `within_caps` | 64 | 0.844 → 0.531 | −0.312 [−0.438, −0.188] | 23,968 → 17,574 (0.73×) |
| `cap_bound` | 74 | 0.649 → 0.324 | −0.324 [−0.473, −0.176] | 26,075 → 17,795 (0.68×) |

The gap remains on items an ideal plan can answer within the cap, so the cap is not the whole
explanation. It still cost items there: `within_caps` says that a plan exists that fits, not that
the agent had replies to spare. Every item, exact or not, used all 3 replies. Of the 30
`within_caps` misses, 9 were cut short on a route that takes one hop per reply:
- 5 `docket_predecessor` items had found the docket but never listed its documents.
- 2 more listed them with their last reply, which left none for the answer.
- 2 `author_venues` items had found the author's paper but never looked up its venue.

#### By corpus and stratum

The similar pooled gaps hide a difference between the corpora. **This split is descriptive: it was
looked at after the results and changes no verdict.**

| Corpus | Stratum | Items | Exact, flat → graph | Difference |
|---|---|---|---|---|
| gov | `within_caps` | 41 | 31 → 13 | −0.439 [−0.610, −0.268] |
| gov | `cap_bound` | 39 | 27 → 11 | −0.410 [−0.615, −0.205] |
| research | `within_caps` | 23 | 23 → 21 | −0.087 [−0.217, 0.000] |
| research | `cap_bound` | 35 | 21 → 13 | −0.229 [−0.457, 0.000] |

On gov the gap is large in both strata. On research it is small where a plan fits the cap and
larger where none does, but both research intervals reach 0.

By template, exact answers (flat → graph):

| gov-graph | n | Flat | Graph | research-graph | n | Flat | Graph |
|---|---|---|---|---|---|---|---|
| amends_between | 11 | 10 | 8 | coauthored | 13 | 13 | 13 |
| cites_out | 10 | 5 | 3 | author_venues | 10 | 10 | 8 |
| cites_in | 12 | 4 | 0 | topics_both | 13 | 12 | 0 |
| exception_then_cites | 1 | 1 | 0 | citing_in_topic | 14 | 1 | 6 |
| docket_predecessor | 10 | 9 | 0 | author_topic_papers | 8 | 8 | 7 |
| waterway_sections | 11 | 10 | 5 | | | | |
| asof_cites | 14 | 10 | 3 | | | | |
| agency_part | 11 | 9 | 5 | | | | |

K0 shows the graph holds every one of these answers, so the loss lies between the graph and the
answer: the shape of the tools, their defaults, the reply cap and the agent's use of them. Two
causes are visible in the transcripts:
- **Sections have no `cites` edges.** All 3,334 `cites` edges of the gov graph join paragraphs, so
  an agent that asks a section for them is told there are none. **28 of the 80 misses** met that
  empty answer, 15 of them `within_caps`. So did 4 items that were answered exactly.
- **Ended edges are hidden by default.** The edges of a temporary rule end when the rule does, and
  the tools show ended edges only when asked (`include_superseded`, or an `as_of` date while the
  rule was in force). 4 misses were told that a document has "no edges" for this reason: 3 of the
  10 `docket_predecessor` items and 1 `waterway_sections` item.

Meeting a cause does not prove that it alone produced the miss.

### Unreadable replies

A reply that is not the requested JSON counts as unreadable: **35 in the graph arm, 17 in the flat
arm**, all of them the last reply of an item. They are prose followed by a bare JSON list (all
35, and 13 of the 17) or a bare list alone (4 in the flat arm). The parser accepts only an object
with an `answer`, so these items count as unanswered. G was not re-tuned or re-run.

**Post-hoc sensitivity** (no calls; designed after the results were seen; **changes no verdict**):

| Reading | Flat | Graph | Difference |
|---|---|---|---|
| As measured | 0.739 | 0.420 | −0.319 [−0.420, −0.217] |
| (a) Upper bound: the 35 graph items counted correct, flat unchanged | 0.739 | 0.674 | −0.065 [−0.174, +0.043] |
| (b) The one bare list in the last reply scored, both arms | 0.783 | 0.464 | −0.319 [−0.413, −0.225] |

(a) is a bound that favours the graph arm, not an estimate. Even there K2 fails (0.674 < 0.90) and
L1 is dropped, although that gap could be chance. (b) scores 34 graph items and 16 flat items; 6
become exact in each arm and the difference does not move. One item per arm held more than one list
and was left out; taking its last list changes nothing.

(b) is not recovered retrieval. By a keyword match on the final reply ("from memory", "guess", "I
recall"), 5 of the 6 graph answers that become exact and 4 of the 6 flat ones say that at least
part of the answer came from memory or a guess. So do 4 of the graph arm's 58 measured exact
answers, and none of the flat arm's 102. Per-stratum figures are in
[`posthoc-G-unreadable-sensitivity.json`](run-summaries/posthoc-G-unreadable-sensitivity.json).

## L4: comparison N

75 test items (40 from gov v0.2, 35 bench-procedures), 4 replies per item. An item scores when the
agent opened a span that overlaps the gold evidence. The tree arm has `browse`, `grep` and `read`;
the flat arm has `search`, `grep` and `read`.

| | Flat | Tree | Tree − flat |
|---|---|---|---|
| Gold evidence opened | 0.613 (46) | **0.440** (33) | **−0.173 [−0.280, −0.080]** |
| Median tokens per item | 20,695 | 24,621 | 1.19× |
| gov v0.2 | 14 of 40 | 13 of 40 | |
| bench-procedures | 32 of 35 | 20 of 35 | |
| Refused items | 0 | 1 | |

Almost all of the loss is on bench-procedures. N1 and F1 pass, so the tree is dropped on results
alone.

**Refused requests.** One tree item ended on a request the model refused; it had not opened its gold
by then. The refused request adds no tokens to its item, though it used 17,492 as the CLI reports
them. The verdict does not change either way
([`sensitivity-N-refusals.json`](run-summaries/sensitivity-N-refusals.json)):

| Reading | Items | Difference | Token ratio | L4 |
|---|---|---|---|---|
| As measured | 75 | −0.173 [−0.280, −0.080] | 1.19× | Dropped |
| The refused pair left out | 74 | −0.176 [−0.284, −0.081] | 1.20× | Dropped |
| The refused request's tokens added back | 75 | −0.173 [−0.280, −0.080] | 1.20× | Dropped |

## L2, L3 and L5: retrieval

Test items, no model calls. Recall is at 2,000 tokens.

| Set (items) | Metric | `p2-default` | `p4-unit-search` | `p5-ppr` | `p5-pages` | `p5-communities` |
|---|---|---|---|---|---|---|
| gov-graph (80) | recall | 0.403 | **0.734** | 0.378 | 0.541 | 0.403 |
| research-graph (58) | recall | **0.445** | 0.000 | 0.000 | 0.000 | 0.445 |
| gov-rules (81) | recall | 0.926 | **0.938** | 0.630 | 0.494 | 0.926 |
| gov-procedures (41) | Hit@5 | 0.610 | **0.902** | 0.537 | 0.902 | 0.610 |
| bench-procedures (35) | Hit@5 | 0.771 | **0.971** | 0.771 | 0.971 | 0.771 |
| gov v0.2 (242, 213 scored) | recall | **0.452** | 0.238 | 0.278 | 0.166 | 0.452 |

- **L2 is dropped on both graph sets.** Against the better reference of each set: gov-graph −0.356
  [−0.496, −0.210] against `p4-unit-search`, research-graph −0.445 [−0.570, −0.324] against
  `p2-default`. Latency is acceptable on gov-graph (median 1.30×, p95 1.99×) but not on
  research-graph (2.95× and 5.21×; bounds 2× and 3×).
- **`p5-ppr` scores 0 on research-graph by design.** It ranks sections and units (§7), and
  research-graph's gold lies in rows of the paper catalogue. The catalogue is one section whose
  text is returned from its start, so the gold row never falls within 2,000 tokens. Dev items
  showed this before any test run; it was recorded as measured, with no fix.
- **L3 is dropped.** On the 36 overview items recall is 0.361 for both systems. The summaries take
  the first two places without quoting gold, so nDCG@10 falls from 0.582 to 0.364.
- **L5 is dropped on both its sets**: gov v0.2 items that name a page concept, 0.158 → 0.053 (24
  items, 19 scored), and gov-rules, 0.938 → 0.494.

## Model-call ledger

A unit is one transport attempt, retries included. No share was exceeded and no unit moved between
shares.

| Command | Dev canaries | Test or full run | Used / share |
|---|---|---|---|
| `golden graph --gen --corpus gov` | 3 | 97 | **100 / 120** |
| `golden graph --gen --corpus research` | 3 | 77 | **80 / 100** |
| `agent graph --arm graph` | 5 | 414 | **419 / 440** |
| `agent graph --arm flat` | 3 | 400 | **403 / 440** |
| `agent nav --arm tree` | 4 | 98 + 9 + 6 + 177 = 290 | **294 / 305** |
| `agent nav --arm flat` | 4 | 256 | **260 / 305** |
| **Total** | **22** | **1,534** | **1,556 / 1,710** |

**196 units came before the test runs**: 180 for the golden sets (their canaries included) and 16
for the agents' dev canaries. The configured model profile served every answered call.

**Units lost.** N tree lost 18 before its final run: 12 on the refused request (6 logged as
refusals; the other 6 were not logged and are inferred), and 6 on another request, not logged and
probably the usage limit, which later succeeded. G flat had 4 retried attempts, not logged, so their
cause is unknown. Each final N run had one retried timeout.

**Reply handling, final test runs:**

| Run | Replies | `json_recovered` | `invoke_encoded` | `parse_error` | Tool calls dropped over the limit of 3 | Items ended refused |
|---|---|---|---|---|---|---|
| G graph | 414 | 70 | 4 | 35 | 588 | 0 |
| G flat | 396 | 110 | 44 | 17 | 2,313 | 0 |
| N tree | 271 | 92 | 44 | 3 | 1,625 | 1 |
| N flat | 255 | 36 | 18 | 1 | 656 | 0 |

`json_recovered` counts replies whose JSON had to be picked out of other text, and includes the
`invoke_encoded` ones. Nearly all dropped calls come from a few replies that wrote dozens of calls each (4, 17, 9 and 4
replies, in the order of the table).

## Departures

1. **The harness changed after the freeze, prompted by a test item.** Both G runs were complete and
   N tree had 28 of 75 items. The model refused one N tree request on every logged attempt, the
   adapter attempted it six times and the run stopped there. The adapter now treats a refusal as a
   rejected input, final after one attempt (`58773a9`, re-frozen in `4d26f4c`). No request or prompt
   changed, and the G runs and the 28 items replay identically on the new code.
2. **This narrows Phase 3 ruling P21**; it is ruling P26 of the Phase 5 spec. Because sampling is
   not pinned, a request refused once might have passed on a retry.
3. **Why the model refused is not established.** The CLI's message said the request "looked like a
   request for Claude's internal reasoning" and that a session transcript can trigger this. The
   request does show the agent its own earlier replies, but no test isolated the cause.
4. **N tree took four commands.** It was stopped first by what was probably the account's usage limit
   and then twice by the refusal. Finished items were read back from the reply cache, so each was
   answered once.
5. **Gov test questions were read before the test run.** Gov test-item question names were read,
   zero-call, to measure how much the aliases cover. No answers and no agent results were seen. The
   aliases come from the citation grammar. No flat-arm counterpart check was made. No further
   changes were made based on that check.
6. **Fixes made after dev canaries and before any test call:**
   - `graph_find` could not resolve citations as the questions write them ("33 CFR part 117",
     "47 CFR 73.1941"), so CFR aliases were added (`4d5d732`). They resolve the names in 59 of
     59 gov test items that have one, against 0 before.
   - The agent sometimes wrote its native `<invoke>` call syntax instead of JSON, and the parser
     now reads it in every arm (`977ce6b`). A review then found that such calls were ignored when
     the reply also held a JSON object without tool calls; that was fixed too (`15d1ee7`).
7. **The gov-graph `amends_between` gold uses the effective date only** (`7b07953`). It had fallen
   back to the publication date when a rule had no effective date.
8. **`p5-ppr` was run again on the four gov sets for the verdicts.** The verdict command requires one
   system configuration per corpus, and an ACL sync between the first runs had changed the recorded
   sync stamp. The new runs share one sync; their rows and summaries equal the first ones exactly.
9. **The T3 and T4 checks on the real stores were run at the write-up**, after the results. They
   change nothing and make no calls.
10. **Two serving fixes followed the verdicts.** With every layer off, `adr mcp --layers FILE` chose its
    tools from FILE while the tree still read the shipped switches for its pages and communities; it
    now follows FILE, and the MCP probes pass their switches on. Tests of dropped layers now turn
    the layers on themselves, and one test holds `layers.json` to `verdicts.json`. No measured
    number depends on this.
11. **N1 and F1 reached the L4 verdict by hand.** The local evidence file given to
    `adr-eval p5-verdicts` states both as true. The values were copied from the pass flags in
    `realdata.json`, whose facet detail is in `facets.json`; the command read neither file itself.
12. **A replay needed Python 3.13 until a later fix.** Every run used 3.13, which strips the
    indentation of docstrings; 3.12 does not. The tool documentation in the agent prompts comes from
    docstrings, so on 3.12 the prompts differed in whitespace, and so did the reply-cache keys: a
    replay there would have missed the cache. The harness now strips the indentation itself. The
    system prompts of all four arms are the same bytes on 3.12 and 3.13, and their hashes equal
    those recorded in the test runs. No run has been replayed on 3.12.
13. **research-graph has 58 test items**, not the "about 64" of the spec.

## Known parser and alias limits

Found in review and left as they are, by ruling:
- **M1.** A section alias takes its CFR title from a table of parts (117 and 165 → 33, 73 → 47), not
  from the section's document. This is right for the present gov graph, where every § heading is in
  those parts, but would be wrong for a store with, say, 46 CFR part 117.
- **M3.** An `answer` or `done` parameter that is not JSON makes a whole `<invoke>` reply
  unreadable, valid calls included. The same holds in every arm.
- **M4.** In a reply cut off inside an `<invoke>` block, the block's parameters are read as
  top-level ones, so the reply counts as readable with no tool call. Nested blocks take the outer
  name with the inner parameters, and a `tool_calls` parameter outside the blocks is ignored.
- **M6.** `invoke_encoded` replies also count in `json_recovered`. Runs made before that field
  existed no longer replay as identical rows; the test runs are not affected.
- **M7.** The parser's test fixtures contain fragments of dev canary replies: an agency name, a few
  limits, a date and a public document number. They hold no item id, transcript or row.
- **Bare lists.** A final answer given as a bare JSON list is not accepted
  ([above](#unreadable-replies)).

## Circularity

The graph and the gold read the same sources through different code. Where the sources are the
whole story (tables, structure, explicit references), K0 shows that the graph exposes them
faithfully. It does not show that the relations are true in the world: an error in a source is in
both. The questions were phrased by a model from templates, so they are regular in form.

## Limits

- **gov runs on the Phase 3A tables (P20).** The Phase 3B drawbridge tables need a model cache that
  was lost, so the gov graph has none of them. gov is to be rebuilt with no calls and measured again
  when they return.
- **Tuning found edges and ties.** gov's `p5-ppr` optimum lies at the edge of the grid for damping,
  seed count and the structural weight. research scored 0 at every point and bench tied, so both
  keep the first grid point (`config/graph/tuning.json`).
- **Most graph gold sets are small**, often one identifier, so exact match and F1 are close.
- **L5 rests on 19 scored gov v0.2 items** and on gov-rules; no golden set asks for definitions (P23).
- **Tenants and permissions are synthetic**, as in Phases 2–4.
- **To replay N tree, put the layer switches back.** `browse` lists pages and communities only while
  those layers are on, as they were in the run. The replays above were made before the switches were
  written; with them off, the replay misses the reply cache. Use `config/graph/layers.json` as of
  `4d26f4c`.

## Files

Everything here holds totals only: no item id, question, answer, reply or transcript.

- `verdicts.json`: K2 and L1–L5 as `adr-eval p5-verdicts` computed them.
- `run-summaries/compare-*.json`: the paired comparisons (`compare-G-…`, `compare-N-…` and 25
  retrieval ones); `run-summaries/latency-*.json`: the latency records.
- `run-summaries/posthoc-G-unreadable-sensitivity.json`, `sensitivity-N-refusals.json`,
  `t3-t4-real-stores.json`: described above.
- `realdata.json`, `facets.json`: the build criteria on the real stores, and the facet report.
