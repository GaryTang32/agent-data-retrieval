# bench-procedures golden set v0.1

Procedure questions over the procedure documents of the `bench` corpus (runbooks, playbooks and
guides; Phase 4 spec §14). The gold is the bench document a question was drawn from.

**The items stay local** (ruling P30): `items.jsonl` and `rejected.jsonl` are in `.gitignore`,
like every benchmark-derived golden item (keep benchmark data out of training corpora). Only
this README is committed.

| File (local) | Contents |
|---|---|
| `items.jsonl` | 50 accepted items |
| `rejected.jsonl` | 0 rejected phrasings |

Every item names the bench store's content snapshot (`7d8d1f8adda6…`).

## How it was made (spec §14, rulings P22, P30, P36)

The gold comes from code over the source structure; the model only words the question. No item
is checked by a person, and no unit is built, indexed or looked up to make an item.

- **Candidates.** The bench procedure documents (`units.procedures.bench_candidates`): 70.
- **Draw.** The candidates are ranked by the SHA-256 of `"<seed>:<doc id>:<start>:<end>"`, seed
  `20261121`, and the first 50 whose phrasing is accepted are kept.
- **Phrasing.** One cached call per draw with profile `claude_code_sonnet`, prompt
  `procedure_question@1`. The model gets the document's title and text, never a unit, and writes
  a situation an employee would face and asks what should be done.
- **Leak check.** Code rejects a question that holds any 3-gram of the title's words after stop
  words or any 6-gram of the source (case-folded tokens). A rejected or malformed phrasing is
  redrawn once at repeat 1; if that also fails, the draw is replaced by the next one.
- **Gold and evidence.** `gold` is the bench document id; the evidence is the whole document.
- **Split.** Splits come from the existing `assign_split(id)`, which puts 20% in dev.

Every model reply is cached in `.cache/llm`, which is not committed. With that cache, this
command reproduces both files (and those of gov-procedures v0.1) byte for byte (checked on
2026-12-10: 0 calls made, 102 cached):

```
adr-eval golden procedures --gen --overwrite --store .cache/store-p2/gov \
    --store .cache/store-p2/bench --generator claude_code_sonnet --max-calls 0
```

The command's share of 120 calls covered both procedure sets: a canary with `--limit 15
--max-calls 30` and the full run with `--overwrite --max-calls 90`, 102 calls in all. No bench
phrasing was rejected.

## Counts

| Split | Items |
|---|---|
| test | 35 |
| dev | 15 |
| **all** | **50** |

## Limits (stated up front, as Phase 3 P9)

- The gold is code over the source structure, so it is exact about *which* document a question
  was drawn from, but a question may also be answered by another document; the evidence-group
  rule credits identical copies only.
- Questions phrased from the source text share vocabulary with it, which helps every system
  compared.
- The candidates are the documents that become procedure units: R2 measures ranking, not
  coverage.
- The questions are written by a model, not by the people who follow the procedures.
