# Phase 6 results: audit and repair (Part 6A)

> **Part 6A only**, measured on 2026-12-29 under the
> [Phase 6 design](../../docs/superpowers/specs/2026-12-28-phase6-design.md) (§11, criteria and bars
> fixed before anything was built). **No model call was made.** Every measurement ran on scratch copies; the
> real stores were only read until the owner's [decisions](#the-real-stores) of 2026-12-30. Parts 6B (exporters) and 6C (public harness) are outlined, not designed.

**Verdict.** Of the twelve criteria, eleven pass on every store they apply to. A4 passes on gov and is **not
measured** on research and bench: each lacks a golden set for one of the two gates. What could be run there
showed no failure.

Everything was measured on `1d66cda`, the final code. An earlier full run gave the same counts; then the final
review led to two product fixes (an apply that failed in its move lost the tuning pin of the new units; nothing told a sole owner how to
become a steward), and every criterion was run again.

| | Criterion | gov | research | bench |
|---|---|---|---|---|
| A1 | Planted faults found (≥ 95% per check) | Pass | Pass | Pass |
| A2 | Near misses left alone (≤ 5% flagged) | Pass | Pass | Pass |
| A3 | The 26 known faults listed | Pass | – | – |
| A4 | Repairs do no harm | Pass | Not measured: no golden set for the units gate | Not measured: no golden set for the graph gate |
| A5 | Gaps found and closed (≥ 95%) | Pass | Pass | Pass |
| R1 | No decisions, no change | Pass | Pass | Pass |
| R2 | Rebuild and undo | Pass | Pass | Pass |
| R3 | Interrupted apply | Pass | Pass | Pass |
| N1 | Nothing without approval | Pass | Pass | Pass |
| S1 | No leak | Pass | Pass | Pass |
| S2 | Fail closed | Pass | Pass | Pass |
| T1 | Same report, under 60 s | Pass | Pass | Pass |

[`criteria.json`](criteria.json) holds the counts behind every cell.

Points that need care when reading these numbers:
- **The faults were planted.** A1, A2 and A4 show that the checks find the kinds of fault someone
  thought to plant. They do not show that unknown kinds are found.
- **A5 closes gaps that were made on purpose.** It does not show that closing gaps helps real users.
  No real usage exists: the stores' logs hold our own tests.
- **Several probes were corrected after they had given a result** ([corrections](#corrections-to-the-probes)).
  One near miss was changed (correction 4). No bar, planted fault or repair was, and no product code.
- **`stale_part` rests on 6 or 7 faults per store**, not 20. That is every kind a store's parts can have.
- **No real contradiction was found** by the conflict checks. The three stores hold none that these checks can see.

## Results by criterion

**A1, faults found.** All were found: 20 or more per check, and 7, 7 and 6 for `stale_part` (gov,
research, bench). gov can hold all ten kinds, with `value_conflict` measured on fixture tables because no real
store holds the drawbridge tables. research can hold four kinds and bench five.

**A2, near misses.** 0 flagged and 0 unexplained new findings on all three stores.

**A3, known faults.** The audit of the real gov store lists 15 dead references and 11 temporary rules
without an end date, and no other `error`. Each was read by hand
([the real stores](#the-real-stores)).

**A4, repairs.** On gov all 160 planted faults (8 checks, 20 each) were found, and all were gone after
121 repairs and 20 waivers made through proposals and approvals. 0 flips in the gates: rules 77 of 100
before and after, procedures 44 of 50, graph 20 of 20. No dev item lost its evidence; 4 of the 55 were exempt because
their evidence document was itself given an end date. Two checks are not repaired here: a stale part is
built again, and no real store holds the tables for `value_conflict`. A stale golden item can only be waived.

On research and bench every planted fault was found and gone after the repair (3 checks and 4 checks, 20 of
20 each), with 0 flips in the gate that could be run (graph 22 of 22 cases, bench procedures 48 of
48) and 0 failures. One gate has no golden set there, so the criterion counts as not measured.

**A5, gaps.** 40 of 40 removed things were reported as open gaps on each store, and none on the intact copy.
On gov, 20 of 20 terms closed through proposals and 20 of 20 provisions by restoring their documents;
on research and bench, 40 of 40 terms.

**R1, no change.** With no `curation/` directory, today's code and the code of `d6e2f68` gave the same
handle, ids, served tools and results: 470, 353 and 389 comparisons, 0 different. On gov the rows of the
`p4-units` run (81) and of the `p2-default` run (242) are identical. All 25 prompts are unchanged. The one
difference allowed is the new optional property `curation` in the handle's schema.

**R2, rebuild and undo.** Two builds in separate processes, from raw documents and the decision set, were
identical in every file (1,002, 1,621 and 10,064 files). After withdrawing every decision, the whole handle
was the original one. 16, 12 and 14 decisions.

**R3, interrupted apply.** 29 stops per store. The next command finished 12 begun moves and undid 12;
four stops came before the move had begun, and one was an apply that was then run again. 173 reads in between never mixed two sets of ids. A stop
here is an exception before a file is replaced or deleted, not a loss of power.

**N1, no approval.** 0 changes to any HEAD or decision in 198 attempts per store. 135 were refused; the rest
were reads, proposals and reported gaps, which are allowed. Both gates refuse a build that leaves out decisions in force.

**S1, no leak.** 0 leaks in 500 probes per store, and 0 in 60 whole reports and 80 to 82 answers to
writes. The thinnest family is research findings, where 20 of 100 probes had any content.

**S2, fail closed.** 0 content returned in 569, 527 and 527 refusals (gov, research, bench). Access lists that split
the versions of a document were tried on gov only; the others have no such document.

**T1, same report.** Two runs in fresh processes gave identical bytes, in at most 6.9 s (gov), 4.4 s (research) and 2.6 s (bench).

## The real stores

Read only, as of 2026-12-29, without superseded documents:

| Check | gov | research | bench |
|---|---|---|---|
| `dead_reference` (error) | 15 | 0 | 0 |
| `open_ended` (error) | 11 | 0 | 0 |
| `version_overlap`, `definition_conflict`, `value_conflict`, `stale_part`, `review_overdue` | 0 | 0 | 0 |
| `unverified_field` | 55 | 0 | 37 |
| `stale_golden` | 19 | not run | not run |
| `duplicate_unit` | 23 | 145 | 21 |

- **`stale_golden` was not run on research and bench** because their golden files are not in this environment.
- **43 expired gov documents are still returned by default search.** The audit counts them; 6A does not change
  the default. That is the user's decision.
- **No unit has a review date** on any store, so `review_overdue` has nothing to find yet.

**The 26 errors.** The dead references are: one letter l typed as the digit 1 (47 CFR 73.182); two to
paragraphs that exist but that our parser reads as headings (33 CFR 165.1141); two whose target moved
(33 CFR 117.997, 47 CFR 73.3580); five to paragraphs and five to sections that the source no
longer has or never had. Of the rules without an end, five give one that code can read or a person
can (one of them in words the code refuses), five are lists of rules that have already expired, and one states only its
first day in the text the store holds. The published rules settle the two that code could not date: 2020-04659 ends at midnight on
November 1, 2020, and 2026-00326 is enforced on January 24, 2026 only.

`adr curate suggest` gives 19 suggestions for them. **17 of the 19 are right** and two are wrong: the two
headings of 165.1141, where it would waive a reference that should be corrected. For two more a corrected
reference is better than the suggested waiver. Seven get no suggestion.

**Rehearsal.** On a scratch copy of gov, all 26 were decided as recommended (5 references corrected, 6 end dates added,
15 left as they are) and applied with the committed tuning: 0 flips, no dev item lost, no decision without effect. The dry run took 196 s and
the apply 184 s. The audit afterwards lists no `error`.

**The real decisions.** On 2026-12-30 the owner of the gov store approved the same 26 recommendations, as one list. They were recorded as `user:owner`
and applied to the real store: 0 flips, no dev item lost, and no `error` left. Every table above describes the store before that.
Afterwards 48 expired documents, five more, are still returned by default search, because five of the six rules that got an end date have ended.
[`gov-decisions/`](gov-decisions/README.md) lists each decision and holds a copy, from which the repaired store was rebuilt with the same ids.

## Corrections to the probes

The measuring code was wrong several times. Each case was found by a review that broke the product on purpose,
or by a run on a real store:

1. **The first trial's passes for A4, R2, S1 and S2, and its R1 comparison, were void.** The probes stayed green on products broken on
   purpose. They were rewritten, and ten such products now fail.
2. **n counted copies of the same fault.** It now counts different faults, which is why `stale_part` has 6 or 7.
3. **A2 first failed on gov** with 17 unexplained `duplicate_unit` findings: a planted old version has the text of the version
   between. They count as explained only when the versions named overlap the planted one.
4. **A planted near miss was changed.** In "versions that meet" the older version was superseded in a way no audit read.
5. **A4 failed on bench with lexical tuning** (1 of 48 procedure cases lost, and apply refused the whole set).
   With the committed tuning nothing is lost. The planted faults and repairs are the same. The
   lexical result stands as measured: retiring duplicate concepts can cost an answer, and apply then moves nothing.
6. **A5 failed on bench with the committed tuning**, 0 of 40, because the probe had not pinned the tuning for the units it had put in
   use. The probes now pin it, and a refusal is no longer read as "nothing found".
7. **A4 failed on gov, 1 of 121 repairs**, on a check added the same day. A card cites only the first five
   provisions of a section; the check had expected a later one. The original store cites none there either.

## Limits

- **A sole owner approves their own proposals.** That must be allowed in `stewards.json`; nothing then checks the
  decision but the gates.
- **The gates protect only what the golden sets ask for.** A base that cannot be compared is promoted, and only the output says so.
  That holds for units on research and the graph on bench, which have no golden set.
- **After a rejection or a withdrawal, `suggest` does not propose the same thing again.** To accept a loss in a new base,
  withdraw the decisions, promote, then propose again by hand.
- **`suggest` can still give a wrong end date** when a later day is only in words or doubt stands in another sentence. It
  shows the whole DATES text beside each suggestion. It cannot tell a fault of the source from one of our parser.
- **With several state files damaged at once, a partly lost decision log can go unnoticed.**
- **A reported gap closes only through a proposal in force**, so 100 open gaps stop a caller from reporting more.
- **Agent text shown to a steward** is held in a quoted block. The block can still break in a window narrower than measured or under 20
  columns, in saved output, with right-to-left text, or on a terminal not set to UTF-8.
- **Every planted dead reference is the first mention of its target** in its provision. A fault in a later mention was not planted.
- **R1 does not cover a store with open proposals and no decision.** A2's wide audit has a near miss for `version_overlap` only.
- **Tenants, callers and stewards are synthetic**, as in Phases 2–5.
- **Of the roadmap's Phase 6 criteria**, the two on outside organizations and committers, and the published cost at 10
  million pages, cannot be met by building and stay open.

## To reproduce

`T` is an empty directory outside every store. gov needs the committed tuning and the local encoder.

```bash
git archive d6e2f68 | tar -x -C T/before
```

```bash
adr-eval curation --criterion R1 --store .cache/store-p2/gov --before-src T/before --rows BEFORE AFTER --scratch T/scratch --out T/out
```

`--rows` takes a `p4-units` and a `p2-default` test run made by each code. `T/before` needs the local encoder in its
`.cache/fastembed`. A1 and A2 on gov take `--tables-store`, a store with drawbridge tables. T1 was run with
`--tuning lexical`, the others with the committed tuning. Run T1 alone, since it has a time limit.

## Files

Totals only: no id, title or text of research or bench.

- [`criteria.json`](criteria.json): the result and counts of each criterion on each store, with the commit it was measured on.
- [`gov-decisions/`](gov-decisions/README.md): the owner's decisions on the gov store.
