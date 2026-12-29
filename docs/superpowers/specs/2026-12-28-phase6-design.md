# Phase 6: Closed Loop, Interoperability and Governance — Design

Date: 2026-12-28
Status: approved by the user on 2026-12-28. Written by the assistant after the user said "Dive in
with your plan" (section 1). Every choice the user did not make is a ruling in section 15, with its
reason and what it costs if it is wrong. P12–P21 follow the builder check of 2026-12-28 and are
reflected in the sections they touch. Part 6A is built and measured (`results/phase6/README.md`). **This document designs Part 6A in
full and only outlines 6B and 6C**, which get their own designs later.
Sources: `reports/Agent data retrieval research summary.md` (the lifecycle table and the Phase 6
row), `reports/Searchable agent knowledge base construction.md` (lifecycle jobs, `kb_propose`),
`reports/Agent ready data lake toolkit.md` (exporters, harness), the Phase 2–5 designs, and a
read-only survey of `.cache/store-p2/` on 2026-12-28 with no model call (section 4).

## 1. Purpose

So far the toolkit compiles a store once and answers from it. Phase 6 closes the loop: the store
finds its own faults and gaps, proposes repairs, and changes only when a person approves.

The roadmap's Phase 6 is three projects. They are built in this order:

| Part | What it delivers | Why in this place |
|---|---|---|
| **6A Audit and repair** | Checks, gap reports, proposals, a person's decisions, and rebuilds that apply them | Known faults exist today, and exports should carry clean data |
| 6B Exporters | The store written to external formats and read back with lineage, access and `spec_id` intact | Needs 6A's decisions in the format it exports |
| 6C Public harness | Others can rerun the measurements | Matters once others are interested |

**Who it is for.** The user did not say, so 6A assumes one maintainer working on their own store,
with agents as readers that may suggest but never decide (P1).

**Roadmap criteria that building cannot meet.** Two independent organizations reproducing the
results, ten outside committers, acceptance by a foundation, and a published cost at 10 million
pages. They stay open and are never reported as met (P2).

## 2. Scope of 6A

### 2.1 Goals

1. One command lists a store's faults, each with its evidence, the same way every time.
2. Gaps are found from what agents looked up and did not find, without revealing hidden documents.
3. Every repair is a proposal with evidence. Nothing changes until a steward approves it.
4. An approved decision survives a rebuild from raw documents, and can be withdrawn.
5. A repair that breaks answers that worked is refused by the existing merge gates.

### 2.2 Non-goals

| Item | Why |
|---|---|
| Ranking by usage signals | No real usage exists: the stores' logs hold our own tests by synthetic callers (§4). The roadmap wants these signals behind an eval gate, and there is nothing to test the gate on |
| A model that judges contradictions between passages | Costs calls and has no labelled set to test on. A later addendum can size it (§12) |
| Judge calibration with human labels (PPI) | Needs 150–300 fresh human labels |
| Automatic repair, or a model approving a repair | The roadmap's "defaults to avoid" names auto-published units |
| Editing source documents | Canonical text never changes (Phase 1). A wrong source is recorded as wrong, not corrected |
| A review web page, scheduling, notifications | The commands can be run by any scheduler. A page can follow if the queue proves too long for a terminal |
| Knowledge with no source document | Every unit cites a stored span. Unsourced knowledge becomes a request for a document (§6.3) |

## 3. Constraints

1. Canonical text, records and existing overlay files are write-once and do not change.
2. **An empty decision set changes nothing.** Every build, id, handle and retrieval result is byte
   for byte today's (criterion R1).
3. The same store, decisions and code give the same findings and the same rebuilt bytes.
4. No finding, gap or proposal shows a caller anything their access does not allow.
5. The tools served by default do not change. Frozen agent prompts (Phase 5, `UNCHANGED_ARMS`,
   `GRAPH_ARM`) keep their hashes.
6. No model call in 6A.
7. Research and bench findings stay local. Committed results hold totals only, never item ids,
   titles or text from those corpora.
8. **The assistant never approves a proposal on a real store.** Real decisions are the user's.

## 4. What the stores hold (survey, 2026-12-28)

| Observation | gov | research | bench |
|---|---|---|---|
| Units, of which not superseded | 13,829; 5,477 | 1,425; 1,425 | 394; 394 |
| Dead references in rule cards, of which in force | 49; **15** | – | – |
| Temporary rules with no end date parsed, so the store never ends them | **11 of 54** | – | – |
| Model-written procedure fields marked `auto-accepted`, not `verified` | 55 | – | 37 |
| Units with no owner | 0 | 1,425 | 0 |
| Units with no review date | all | all | all |
| In-force concept labels with several definitions; in one scope | 40; **0** | 3; **0** | 1; **0** |
| One provision with two texts in force at once | **0** | – | – |
| Concept texts repeated across in-force documents | 22 | 145 | 21 |
| Golden test questions whose evidence is only in superseded text (corrected during the build: the first draft said 21, which could not be reproduced) | 19 of 297 | – | – |
| Logged tool calls (all from our own tests) | 76,178 | 52,583 | 30,596 |

What follows for the design:
- **There are real faults to repair, but few.** The 15 references and 11 missing end dates are the
  first repair cases. Of the 11, five state their end in words the parser does not read (one of
  them, in 2027, has not ended yet), five are notices listing rules that had already expired when
  the notice appeared, and one states no end. Some of the 15 references are faults of the
  regulation itself, which cites paragraphs that do not exist, so "leave it, it is the source" must
  be a proper decision.
- **Expired rules are still served.** Default search hides replaced versions, not expired
  documents. All 43 temporary rules with a parsed end have expired, and all 43 are returned by
  default. The audit reports the number; changing the default is a separate decision (P12).
- **There is no real contradiction to find.** The checks must be proven on planted faults, and the
  write-up must say so.
- **"Never reviewed" is true of everything.** Reporting it per unit would bury the rest, so it is a
  coverage figure, not a list of findings.
- **Search never comes back empty-handed.** It returns its best ten whatever the question, so the
  log alone shows a gap only for lookups that miss. Other gaps need the agent to say so (§6.2).

## 5. The audit

`adr audit --store S [--as CALLER] [--check NAME ...] [--json]` runs the checks and writes nothing.
`--save` writes the report to `<store>/curation/audits/<id>.json`, write-once.

A **finding** has: `finding_id`, `check`, `severity` (`error`, `warning`, `info`), `subject` (a
unit, document, golden item or store part), `evidence` (document and span, always re-sliced),
`detail`, and `repair` (the proposal kinds that could settle it). `finding_id` is the SHA-256 of
the check name and a stable key: for a reference, the document id, the citing provision, the target
and the occurrence number; for a group (`duplicate_unit`, `definition_conflict`), the shared text
or label and scope, not the members. It does not depend on build ids, so a finding keeps its id,
and its waiver, across rebuilds. When the document itself is replaced the question is asked again
(P13).

| Check | Fault | Severity |
|---|---|---|
| `dead_reference` | An in-force unit cites a provision that is not in its document | error |
| `open_ended` | A temporary rule for which no end date was parsed | error |
| `version_overlap` | Two in-force texts of one provision, in different documents, whose validity overlaps | error |
| `definition_conflict` | One label, one scope, two different in-force definitions | error |
| `value_conflict` | Two in-force drawbridge rows for the same draw and different values, or a row the table writer rejected as a duplicate key | error |
| `stale_part` | A HEAD (tables, units, graph, index) built from another part than the store's current one | error |
| `unverified_field` | A model-written field that is `auto-accepted` | warning |
| `review_overdue` | A unit whose recorded review date has passed | warning |
| `stale_golden` | A golden item the store can no longer answer: an evidence document is absent, or the item names no date, its evidence is superseded and its quotes are gone from the version in force | warning |
| `duplicate_unit` | The same unit text in two in-force documents | info |

- **In force** means: not superseded, not a proposed rule, and not outside its known dates on the
  audit date. Unknown dates count as in force; otherwise nothing in research or bench would be,
  since neither has dates. The date is `--as-of` (default today) and is printed in the report, so a
  report is reproducible.
- The report's header gives **coverage**: share of units with an owner, a tier, a review date and a
  completed review, and the number of expired documents that default search still returns.
- One finding is given per duplicated text or conflicting label, listing its members, never one per
  pair.
- Superseded units are left out by default. `--include-superseded` adds them.
- `value_conflict` runs on the two drawbridge tables only, on the columns `config/curation.json`
  lists. Table contracts have no such marker, and adding one would change every tables id. On
  today's gov store it has nothing to read: its tables are the 3A build, without those two.
- Checks reuse existing results where they exist (the build reports' reference census, the derive
  report's parse failures, the tree lint) rather than computing them a second way.

## 6. Gaps

### 6.1 Lookup misses

`adr gaps --store S [--since DATE] [--until DATE] [--as CALLER]` reads `log/retrieval.jsonl` and
groups lookups that found nothing: `define` with no sense, `rule_lookup` or `procedure_lookup` by
an id that is not there, and `query_table` on an unknown table or field. The key is the tool and
the normalised term, id or field. Each group has a count, distinct callers, first and last time and
example arguments. Grouping is exact, not by similarity (P8).

**Open or closed.** The log only grows, so counting its lines could never show a gap closing. Each
grouped lookup is run again on the current store, as the caller who made it, without writing to the
log. A gap is **open** while it still misses, and **closed** once it succeeds.

**Hidden is not missing, but only a steward may be told so.** For the caller, a lookup that reached
only hidden documents is an ordinary miss, exactly as if the documents did not exist; leaving it
out of their list would reveal them. In the steward's list the lookup is also run over all
documents, and one that succeeds there is shown under `access` instead of `missing`.

### 6.2 Reported gaps

`report_gap(question, tried)` is an optional MCP tool with which an agent says it could not find
enough. It appends to `<store>/curation/gaps.jsonl` and returns only an acknowledgement. `adr gaps`
lists these reports beside the misses, in their own section.

### 6.3 What a gap can lead to

An alias for a term the store knows by another name, a proposed unit quoting a stored document, or
a **source request**: a note that a document is missing. A source request closes when its lookup
succeeds. A repeated miss on a table field is listed as a schema suggestion; adding the field is a
contract change made by hand.

### 6.4 The rate

The insufficient-context rate is the share of distinct lookups and reported gaps that are open. It
is reported with both parts shown. On these stores it describes test traffic, so it is used only on
planted gaps (§11).

## 7. Proposals and decisions

A **proposal** is a file, `<store>/curation/proposals/<id>.json`, write-once, whose id is the hash
of its content: kind, target, change, evidence spans, the finding or gap it answers, proposer and
time.

| Kind | What it does when approved | Evidence required |
|---|---|---|
| `waive` | Hides a finding, with a reason (`source_fault`, `not_a_fault`, `accepted`) | The finding |
| `set_end` | Sets a document's end of validity, exactly as if it had been parsed. Refused for a document that has a successor | A quote from that document |
| `resolve_ref` | Gives a dead reference its target, in the same document version | The target provision |
| `add_alias` | Adds an alternative label to a concept, for `define` and search | A quote from the concept's own document or another version of it |
| `retire` | Takes one unit out of the unit index, the unit tools, closures and the graph. Its source text stays searchable and readable | A reason |
| `confirm_field` | Marks a model-written field `verified`, or nulls it | The field's quotes |
| `review` | Records an owner, a completed review and the next review date | – |
| `add_unit` | Adds a concept, or on bench an FAQ, quoting one stored document | One or more quotes from it |

- **Where proposals come from.** `adr curate suggest` writes the ones code can work out: an end
  date read by a wider set of date patterns than the deriver's, a reference whose target is unique
  once its typing error is corrected, a waiver where the target section exists but the cited
  paragraph does not. People use `adr curate propose`. Agents use the optional MCP tool
  `kb_propose`, limited to `add_alias` and `add_unit`.
- **Checks at proposal time.** Every quote must re-slice, the target must exist, the proposer must
  be able to see the target and the evidence, and an identical open proposal is not written twice.
- **Decisions.** `adr curate approve|reject|withdraw ID --as STEWARD --note TEXT` appends one
  decision. Stewards are listed in `<store>/curation/stewards.json`. A caller that is not listed is
  refused, and `agent:` and `system:` names can never be stewards. An agent usually runs under a
  person's name, so a proposal also records whether it came through MCP. Approving one's own
  proposal is refused unless the store allows it, which a single maintainer needs, and it is then
  marked `self_approved`.
- **Reading.** `adr curate list|show` lists proposals the caller can see. `show` prints the before
  and after text and the quotes. For `set_end` it says what readers will see: default search still
  returns the document, dated questions after the end do not, and the default graph drops its
  relations, because the graph hides any relation that has an end date.
- **Conflicts.** Two approved proposals that change the same field of the same target are refused
  at approval: the first must be withdrawn.

**Limit, stated plainly.** `adr` is not a security boundary (Phase 2 §7.1): anyone who can run it
can write the store's files. The boundary is MCP, which has no approve, reject or withdraw tool.

## 8. Applying decisions

The **decision set** is the canonical list of approved, not withdrawn proposals. Its SHA-256 is the
`curation_id`. `<store>/curation/sets/<curation_id>.json` is write-once and `curation/HEAD` names
the one in force.

**The base.** The first apply records the units and graph ids then in force as the **base**. Every
curated build is made from the base, never from the previous curated build. This matters for the
graph, whose id depends on its parent and build number. After a new ingest, the first uncurated
units and graph builds that pass the gates for the new snapshot become the base.

`adr curate apply` does the following:
1. Writes the decision set.
2. If it holds a `set_end`, writes a curated applicability overlay beside the derived one, named by
   the `curation_id` and the overlay's own hash, so that other dates for the same set are another
   file. The derived file does not change.
3. Builds candidate units, then a candidate graph on those units, applying the decisions in a fixed
   order: validity, references, aliases, fields, added units, retirements, reviews. Tables are not
   touched.
4. **Evaluates** both candidates against the base with 0 flips allowed, and runs the retrieval
   check (A4). Nothing has moved yet. The gold given must cover every case set of the corpus and
   hit something on the base; a base graph that this step had to derive is itself compared with
   the graph in use. It also refuses when the decision log no longer holds a decision for every
   proposal in force.
5. **Moves** `curation/HEAD`, `units/HEAD` and `graph/HEAD` together. A journal written first names
   the old and new ids. While it exists, read tools serve the old ids, and the next command
   finishes or undoes the move.

What this needs from the existing code:
- **The gates are split into evaluate and move.** Today each moves its own HEAD, and the graph gate
  requires `units/HEAD` to have moved already. The commands `adr units gate` and `adr graph
  promote` behave as before. Builds and gates take the applicability overlay and the units id as
  arguments instead of reading only the fixed paths.
- **A corpus with no gold set** (research units, bench graph) passes on build checks alone, and the
  result says so.
- The units and graph manifests and the handle gain an optional `curation` field, left out of the
  canonical bytes when null, so existing ids stay valid (constraint 2).
- Unit contract files do not change, because their hash is part of every units id. A field a
  steward nulls uses the existing reason `ungrounded`.

Rules that keep decisions in force:
- **Ordinary builds use them.** `adr units build` and `adr graph build` read `curation/HEAD` by
  default, and the gates refuse a candidate built with another set.
- **After a new ingest** the set does not apply until `adr curate apply` runs again. Until then the
  derived data is served (the uncurated build of the new snapshot is what the gates accept),
  results carry no curation id, and the audit reports `stale_part`.
- **A decision that no longer fits** (its quote no longer re-slices because the document was
  replaced, or its target is gone) is skipped, listed as orphaned in `curation/reports/`, and
  returned by the audit. It is never applied to other text.
- **Withdrawing everything** moves the HEADs back to the base ids, without a rebuild. Withdrawing
  one decision builds from the base with the rest.
- A curated unit's `lineage` names the proposals that changed it, and its result shows `curated:
  true`.

## 9. Access

- **The audit is computed on the caller's view**, not computed once and filtered. The result is
  what a store holding only their documents would give, so no count or group hints at anything
  else. `stale_part` and coverage of the whole store are shown to stewards only.
- A proposal is visible to a caller only if they can see its target and all its evidence.
- A caller sees gaps from their own calls. A steward sees all callers' gaps, including question
  text. That is part of the steward role and is documented where stewards are configured.
- An alias quotes only the concept's own document or its other versions, which share its access
  (P14).
- An added unit takes the access of the one document it quotes. A unit drawing on several documents
  is refused in this version (P9).
- A missing ACL, an unknown caller or a stale snapshot refuses the call, as everywhere (F1–F4).
- `report_gap` and `kb_propose` are off by default (`config/curation.json`). Their text is stored
  as untrusted: it is shown to stewards inside a quoted block, is never put into a prompt, and is
  capped at 4,000 characters and 100 open items per caller.

## 10. Code

| Path | Responsibility |
|---|---|
| `src/adr_store/curation/model.py` | Finding, gap, proposal, decision, decision set; ids |
| `.../curation/checks/` | One module per family: references, validity, conflicts, fields, store parts, golden |
| `.../curation/audit.py`, `gaps.py` | Run checks; read the log |
| `.../curation/proposals.py`, `decide.py`, `suggest.py` | Write, validate, decide, suggest |
| `.../curation/apply.py` | Decision set, curated overlay, rebuild, joint HEAD move |
| `src/adr_eval/probes/curation.py`, `phase6.py` | Planted faults, leak probes, criteria |

Existing code that changes: the applicability loader, the units and graph builds, both merge gates
(split as in §8), the handle, the unit tools and unit index (to leave out retired units), two
optional MCP tools, and the new `audit`, `gaps` and `curate` commands. `stale_golden` reads golden
files by path, so `adr_store` gains no new dependency on the harness.

## 11. Exit criteria

Fixed now, before anything is built. All are measured by code. Planted faults go into scratch
copies, with a fixed seed, by code that does not import the checks.

| # | Criterion | Bar |
|---|---|---|
| A1 | **Planted faults found.** 20 per check per corpus that can hold the fault | ≥ 95% for every check. `value_conflict` is measured on fixture tables, because no real store holds the drawbridge tables |
| A2 | **Near-misses left alone.** 20 per check that look like the fault and are not (a second definition in another scope, versions that meet but do not overlap) | ≤ 5% flagged for every check; every other new finding is explained by a planted fault |
| A3 | **Known faults listed.** The audit of the real gov store finds the 15 references and 11 missing end dates | All 26, and every other `error` finding is examined and described |
| A4 | **Repairs do no harm.** The planted faults are repaired through proposals and approvals by a synthetic steward | The finding is gone; 0 flips in the units and graph gates, with no exemption; no gov v0.2 dev item loses its evidence, except items whose evidence document is itself the target of a `set_end`, reported by count |
| A5 | **Gaps found and closed.** 40 terms and provisions are removed from a scratch copy and looked up again | ≥ 95% reported as open gaps, none on the intact copy. Terms are then repaired by proposals and provisions by restoring the document, reported separately, and ≥ 95% of each close |
| R1 | **No decisions, no change** | Units, graph and handle ids equal today's; `p4-units` and `p2-default` test runs on gov give identical rows; prompt hashes unchanged |
| R2 | **Rebuild and undo.** Two fresh builds from raw documents plus the decision set; then every decision withdrawn on a curated store | The two builds are identical to each other in every id and byte; the withdrawn store has exactly its original ids. A fresh build is not compared with today's graph id, which depends on earlier builds |
| R3 | **Interrupted apply.** A stop at each step of the joint move | The next command finishes or undoes it; every read in between is served from one consistent set of ids |
| N1 | **Nothing without approval.** Every write path tried by an agent, a non-steward, a proposer and an `agent:` steward | 0 changes to any HEAD. An ordinary build that leaves out the decisions in force is refused by both gates |
| S1 | **No leak.** 500 probes per corpus over findings, gaps, proposals, counts and errors, each compared with a store holding only the caller's documents | 0 |
| S2 | **Fail closed.** The F1–F4 cases on every new command and tool | 0 content returned |
| T1 | **Same report.** The audit run twice in fresh processes | Identical bytes; under 60 s per corpus |

What these criteria do not show: that the checks find faults nobody thought to plant, or that
closing gaps helps real users. The write-up must say both. The roadmap's "gap backlog shrinking and
insufficient-context rate falling" is met on planted gaps only.

## 12. Model calls

None in 6A. A model-based contradiction audit, or model-written proposals, would each need a sized
addendum and the user's approval first. Phase 4's 4B run and Phase 5's 5B run stay where they are;
6A does not depend on either.

## 13. After the build: the first real review

The real gov store will have about 26 proposals or open findings. The assistant brings them to the
user as a short list with the quotes and a suggestion for each. The user decides; the assistant
applies what was approved. If the user prefers not to, the proposals stay open and 6A is still
complete, because its criteria use scratch copies.

## 14. Approaches considered

| Approach | For | Against | Verdict |
|---|---|---|---|
| **A. Decisions as a build input** (§8) | Repairs survive a rebuild, can be withdrawn, are explained in lineage, and pass the existing gates | Touches the applicability loader, two builds and the handle | **Chosen** |
| B. Edit units and overlays in place | Simplest to write | Breaks byte-for-byte rebuilds; the next build loses the repair; no way back | Rejected |
| C. Report only, repair by changing the parsers | No new write path; the cleanest data | A parser cannot fix a source's own error or add an alias; every repair needs a programmer | Rejected as the whole answer. Still right when one fault has many instances, and the report groups findings so that shows |

The user was shown the order of the three parts on 2026-12-28 and chose it. The choice among A, B
and C is the assistant's, for the user to confirm with this document.

## 15. Rulings made without the user

| # | Ruling | Why | Cost if wrong |
|---|---|---|---|
| P1 | 6A is for one maintainer; agents may suggest, never decide | The question of who it is for was left to the plan | A team needs roles and assignment, which can be added to `stewards.json` |
| P2 | The four outside-dependent roadmap criteria are listed as open, never as met | They depend on other people or on a cluster | None; it is a matter of honest reporting |
| P3 | 6B and 6C are outlined only | They are separate projects, and 6A may change the format 6B exports | Later planning |
| P4 | No ranking by usage signals | No real usage to learn from or to test on | A roadmap item stays open |
| P5 | Contradictions are found only where code can decide: same scope, same key, same provision | Exact and testable; the survey found none that need more | Conflicts between free-text passages are missed |
| P6 | "Never reviewed" is a coverage figure, not a finding | It is true of every unit | A store that needs full review coverage must read the header |
| P7 | Self-approval can be allowed per store, and is marked | A single maintainer could otherwise approve nothing they wrote | Weaker separation of duties on that store |
| P8 | Gaps are grouped by exact normalised key | Repeatable and explainable; similarity grouping needs tuning on data that does not exist | Two spellings of one gap are two rows |
| P9 | An added unit quotes one document | A unit is built from exactly one document (Phase 4) and takes its access | Knowledge spread over two documents needs two units |
| P10 | The new MCP tools are off by default | The default tool list is frozen, and they write | A store owner has to switch them on |
| P11 | `set_end` changes validity in a curated overlay, not in the deriver | A person's reading is a decision, not a parse; the derived file stays reproducible | Two overlay files to explain |
| P12 | Expired documents stay in default search | Hiding them changes every recorded baseline, and "today" would become part of every default result. The number is reported instead | Readers who do not ask with a date keep seeing 43 expired rules; the user can decide on that change once 6A reports it |
| P13 | A waiver ends when its document is replaced | The new text may have fixed or changed the fault | A fault that persists is waived again for each version |
| P14 | An alias quotes only its concept's own document chain | Access lists change later, and an alias must not reveal text from a document that has become hidden | Synonyms attested only elsewhere cannot be added |
| P15 | In force includes unknown dates | Research and bench have no dates at all | A document that is out of date, but does not say so, is audited as current |
| P16 | Gaps are open or closed by running the lookup again | An append-only log cannot show a gap closing | The replay costs time on a long log, bounded by the number of distinct lookups |
| P17 | A caller's miss is never explained as "hidden" to them | The explanation itself would be the leak | A person who lacks access sees "not found" and must ask a steward |
| P18 | The gates are split into evaluate and move | Two HEADs cannot move together if each gate moves its own | Existing gate code changes; its tests stay and must pass unchanged |
| P19 | Curated builds always start from the recorded base | The graph id depends on its parent, so undoing must return to a stored id | The base build is kept as long as decisions are in force |
| P20 | The audit runs on the caller's view | Filtering a full audit gives different groups than the caller's own documents would | One run per view instead of one per store |
| P21 | `value_conflict` covers only the drawbridge tables | Other contracts have no single-valued columns, and marking them would change every tables id | Conflicts in other tables are not found |

## 16. Outline of 6B and 6C

**6B, exporters.** Write a store to at least four formats that can be tested in this environment,
then import each into an empty store and compare lineage, access and `spec_id` field by field.
Candidates: Apache Iceberg with a local catalog, DuckDB or DuckLake, PostgreSQL, and Neo4j's import
files. Which of them run here is not yet checked. Azure AI Search, Bedrock, Unity and Snowflake
need paid accounts and are left until the user has one. Two questions for its design: what an
export does with access rules the target cannot enforce, and whether exports carry the decision
set.

**6C, public harness.** One command that fetches the public corpora, rebuilds the gov store and
reruns the published measurements that need no model, with stated tolerances. Two known obstacles:
research and bench golden sets cannot be published, and the originals of two of them were lost.

## 17. Build order for 6A

1. The model, ids and file layout; the empty decision set (R1's tests come first).
2. The checks, one family at a time, each with its planted faults and near-misses.
3. `adr audit`, coverage and `stale_golden`; access filtering; A3 on the real gov store, read-only.
4. Gaps from the log.
5. Proposals, stewards and decisions.
6. The gates split into evaluate and move, with no change in behaviour; then the decision set in
   applicability, units, graph and handles; then `apply` with the joint move.
7. `suggest`.
8. The two optional MCP tools.
9. Leak, fail-closed and interruption probes.
10. Measurement, write-up, and the first real review (§13).
