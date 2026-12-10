# gov-procedures golden set v0.1

Procedure questions over the procedure-like sections of the four Internal Revenue Manual
documents in the pinned `gov` corpus (Phase 4 spec §14). The gold is the IRM section a question
was drawn from. The items are committed: the sources are US government works in the public
domain.

| File | Contents |
|---|---|
| `items.jsonl` | 50 accepted items |
| `rejected.jsonl` | 2 rejected phrasings, each with its source section, repeat and reason in `reason` |

Every item names the store's content snapshot (`64dbc1370384…`, built from the re-pinned gov
manifest snapshot `4e08cf2557d6…`; see `corpora/gov/README.md`).

## How it was made (spec §14, rulings P22, P30, P36)

The gold comes from code over the source structure; the model only words the question. No item
is checked by a person, and no unit is built, indexed or looked up to make an item.

- **Candidates.** The procedure-like located sections of the IRM documents
  (`units.procedures.irm_sections`, `is_procedure_like`): 101 sections.
- **Draw.** The candidates are ranked by the SHA-256 of `"<seed>:<doc id>:<start>:<end>"`, seed
  `20261121`, and the first 50 whose phrasing is accepted are kept.
- **Phrasing.** One cached call per draw with profile `claude_code_sonnet`, prompt
  `procedure_question@1`. The model gets the section's title and text, never a unit, and writes
  a situation an employee would face and asks what should be done.
- **Leak check.** Code rejects a question that holds the section's IRM number (or that of a
  section merged into it), any 3-gram of the title's words after stop words, or any 6-gram of
  the source (case-folded tokens). A rejected or malformed phrasing is redrawn once at repeat 1;
  if that also fails, the draw is replaced by the next one.
- **Gold and evidence.** `gold` is `"IRM <number>"`; the evidence is the section's located span,
  re-sliced from the document text.
- **Split.** Splits come from the existing `assign_split(id)`, which puts 20% in dev.

Every model reply is cached in `.cache/llm`, which is not committed. With that cache, this
command reproduces both files (and those of bench-procedures v0.1) byte for byte (checked on
2026-12-10: 0 calls made, 102 cached):

```
adr-eval golden procedures --gen --overwrite --store .cache/store-p2/gov \
    --store .cache/store-p2/bench --generator claude_code_sonnet --max-calls 0
```

The original runs shared one command share of 120 calls between gov-procedures and
bench-procedures: a canary with `--limit 15 --max-calls 30` (30 calls, no rejection) and the
full run with `--overwrite --max-calls 90` (72 calls made, 30 cached). 102 of the 120 calls were
used. Two gov phrasings were rejected at repeat 0 (one heading 3-gram, one source 6-gram) and
both were accepted at repeat 1, so no draw was replaced. From a cold cache the model may word the
questions differently, because Claude Code does not pin temperature. The draws and the gold come
from code, so they do not change.

## Counts

| Split | Items |
|---|---|
| test | 41 |
| dev | 9 |
| **all** | **50** |

By IRM document: 5.19.1 35 (32 sections and 3 exhibits), 21.4.1 9, 20.1.1 4, 21.5.1 2.

## Limits (stated up front, as Phase 3 P9)

- The gold is code over the source structure, so it is exact about *which* section a question
  was drawn from, but a question may also be answered by another section; the evidence-group
  rule credits identical copies only.
- Questions phrased from the source text share vocabulary with it, which helps every system
  compared.
- The candidates are the sections the procedure classifier marks as procedure-like, the same
  classifier that decides which sections become procedure units: R2 measures ranking, not
  coverage.
- The questions are written by a model, not by the people who follow the procedures.
