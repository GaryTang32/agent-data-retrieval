# gov-graph golden set v0.1

Relational questions over the pinned `gov` corpus whose answer is a **set of identifiers**:
sections of the Code of Federal Regulations or Federal Register (FR) document numbers (Phase 5
spec §13). The set measures whether the typed graph tools answer held-out graph questions
(comparison G, criterion K2) and whether the graph exposes its sources (criterion K0). The items
will be committed: the sources are US government works in the public domain. The sister set
`research-graph v0.1` (80 items over the research corpus) is made the same way and stays local.

**Status.** Generated in Task 15 (2026-12-16) on graph/HEAD `855bc0db74f1`: 100 items (20 dev,
80 test), 0 rejected phrasings (`rejected.jsonl` is empty), 100 model calls of the 120-call share
(3 for the canary, 97 for the full run, which reused the canary's 3 replies from the cache),
every reply served by the profile's model. `--verify`: 100 ok. K0: 100 of 100 exact. A rerun at
`--max-calls 0` reproduces both files byte for byte.

Gold sizes (number of ids per item: count of items):

| Template | Gold sizes |
|---|---|
| `amends_between` | 1: 10, 3: 1, 6: 1, 8: 1 |
| `cites_out` | 1: 8, 2: 3, 3: 1, 9: 1 |
| `cites_in` | 1: 6, 2: 2, 3: 3, 4: 2, 5: 2, 8: 1 |
| `exception_then_cites` | 3: 4 |
| `docket_predecessor` | 1: 10, 2: 1, 3: 1 |
| `waterway_sections` | 1: 11, 3: 1 |
| `asof_cites` | 1: 11, 2: 2, 3: 1, 4: 2, 15: 1 |
| `agency_part` | 1: 5, 2: 2, 8: 6 |

## Templates (100 items)

| Template | Items | Question asks for | Answer |
|---|---|---|---|
| `amends_between` | 13 | the final rules amending a CFR part that took effect (FR `effective_on`; a Rule without one is in no window) within a window of 1 to 12 months | FR document numbers |
| `cites_out` | 13 | the other sections a section cross-references | sections |
| `cites_in` | 16 | the other sections that cross-reference a section | sections |
| `exception_then_cites` | 4 | the sections a 33 CFR 117 subpart B section is an exception to, and what those cite | sections |
| `docket_predecessor` | 12 | the FR documents of the same docket published before a given one | FR document numbers |
| `waterway_sections` | 12 | the 33 CFR 117 sections governing the waterway an FR title names | sections |
| `asof_cites` | 17 | what a section cross-referenced in the version in force on a past date | sections |
| `agency_part` | 13 | the FR documents an agency issued on a CFR part in a year | FR document numbers |

Two templates depart from the spec's examples:

- **`exception_then_cites` has 4 items.** The closure has a single structural rule: every
  33 CFR 117 subpart B section is an exception of § 117.5 and § 117.31(b). So every item has the
  same three-section gold and differs only in the section it names. The rest of its share went
  to `cites_in` (16) and `asof_cites` (17); the total stays 100.
- **`docket_predecessor` covers earlier documents of any type in the same docket**, not only a
  proposed rule that preceded a final rule. Only 9 final rules in the corpus have an earlier
  proposed rule in their docket, too few for 12 items. 14 candidates qualify. If rejected
  phrasings exhaust them, generation fails loudly; the set is never shrunk.

## How it is made (spec §13, ruling P18)

- **Gold from the raw sources, by code.** Every gold set is computed from the eCFR XML
  (provisions and their explicit cross-references; the closure's one structural rule for
  exceptions; section headings) and the FR JSON (type, dates, CFR references, agencies,
  dockets, title), never from the graph: the generator imports no module of the graph package
  and reads no graph.
- **What the gold and the graph share.** The gold is not independent of the parsers the
  graph is built on. It calls the same eCFR provision and cross-reference parser and rule-id
  normaliser (`units.ecfr`: `provisions`, `cross_refs`, `normalise_rule_id`), the same
  closure rule file (`units.closure`), the same eCFR heading parser (`tables.ecfr`), the same
  Phase 3 entity keys, overrides and docket scanner (`tables.entities.entity_key`,
  `tables.parse`) and the same applicability overlay. What differs is the path from those
  parses to an answer: the gold walks the XML and JSON itself, while the graph goes through
  the rule cards, the closure entries and the Phase 3 tables. So K0 shows that the graph
  exposes what those parsers find. A parser error would be in both the gold and the graph, and
  K0 would not see it; nor does K0 show that the relations are true in the world.
- **Draw.** Per template, every candidate parameter set is ranked by a SHA-256 of seed
  `20261211`, the template and the parameters. A candidate whose gold set is empty or holds
  more than 25 ids is redrawn. A template takes at most 50 attempts per wanted item and fails,
  naming itself and its attempts, if it cannot fill its count; the set is never shrunk.
- **Answers.** Each item stores `template`, `params` (the plan's inputs), `answer_type`,
  `gold_ids` (sorted keys: section refs such as `33 CFR 117.31`, FR document numbers),
  `gold_evidence` (one span per answer: the cross-reference, the heading or the FR document
  number), `as_of` (for `asof_cites`) and the split.
- **Phrasing.** One cached call per item, prompt `graph_question@1`, with the template and the
  entities to name, never an answer. Code rejects a phrasing that misses a required entity,
  states an answer, or copies six words of the gold evidence; a rejected item is redrawn from
  its template's pool under the same item id.
- **Split.** `assign_split(item_id)`, which puts 20% in dev (about 20 dev and 80 test items).
- **Plans and K0.** Each template has a fixed sequence of typed tool calls
  (`adr_eval.golden.graph_plans`); K0 runs every item's plan on the promoted graph and must find
  the exact gold set for at least 98% of the items. The K0 output, which lists misses by item,
  stays local; committed results hold totals only.

## Generating it (Task 15)

Its share of the approved budget is 120 calls. With the gov store's graph promoted, a canary
of 3 calls first (`--limit 3 --max-calls 3` writes the first 3 items of the full run for
inspection), then the full run with `--overwrite` under the rest of the share (117 calls),
which reads the canary's replies from the cache:

```
adr-eval golden graph --gen --corpus gov --store .cache/store-p2/gov \
    --generator claude_code_sonnet --max-calls 3 --limit 3
adr-eval golden graph --gen --corpus gov --store .cache/store-p2/gov \
    --generator claude_code_sonnet --max-calls 117 --overwrite
adr-eval golden graph --verify --corpus gov --store .cache/store-p2/gov --plans
```

`--max-calls` is required. A stop at the cap writes nothing, and the completed calls stay
cached, so a rerun continues. Every reply is cached in `.cache/llm`, so rerunning with
`--overwrite --max-calls 0` reproduces both files byte for byte. `--verify` recomputes every
gold set from the raw sources and checks the phrasings; `--plans` adds K0. Neither makes a model
call.
