# gov-rules golden set v0.1

Rule questions over three eCFR parts of the pinned `gov` corpus (Phase 4 spec §14). The gold is
the rule ID (canonical ref) of the provision a question was drawn from. The items are
committed: the sources are US government works in the public domain.

| File | Contents |
|---|---|
| `items.jsonl` | 100 accepted items |
| `rejected.jsonl` | 26 rejected phrasings, each with its source provision, repeat and reason in `reason` |

Every item names the store's content snapshot (`64dbc1370384…`, built from the re-pinned gov
manifest snapshot `4e08cf2557d6…`; see `corpora/gov/README.md`). The re-pin changed four IRM
pages only; no eCFR file changed.

## How it was made (spec §14, rulings P22, P36, P43)

The gold comes from code over the source structure; the model only words the question. No item
is checked by a person, and no unit is built, indexed or looked up to make an item.

- **Universe.** Per part, in every stored version, the modal provisions (the rule-card lexicon,
  §8.1) whose own text is at least 60 characters and whose span re-slices, less boilerplate (a
  provision whose normalised text is that of a provision of another section of the same
  version).
- **Draw.** Per part (`RULE_COUNTS`: 40 from 33 CFR 117, 30 from 165, 30 from 73), 20% from the
  older versions and the rest from the newest. An older-version draw is a provision whose text
  differs from the newest version's and occurs nowhere in the newest version of its part (P43);
  it carries `as_of` (that version's `valid_from`), which every compared system receives (P36).
  Each pool is ranked by the SHA-256 of `"<seed>:<doc id>:<start>:<end>"`, seed `20261121`.
- **Phrasing.** One cached call per draw with profile `claude_code_sonnet`, prompt
  `rule_question@1`. The model gets the provision's text, never a unit, and asks what a
  regulated party may, must or need not do.
- **Leak check.** Code rejects a question that holds the section number, any 3-gram of the
  heading's words after stop words, or any 6-gram of the source. A rejected or malformed phrasing
  is redrawn once at repeat 1; if that also fails, the draw is replaced by the next one of its
  pool.
- **Gold and evidence.** `gold_rules` is the drawn provision's rule ID; the evidence is its span
  in the drawn version. `closure_rules` (secondary) are the provision's in-part cross-reference
  targets, with their spans in `closure_evidence`.
- **Split.** Splits come from the existing `assign_split(id)`, which puts 20% in dev.

Every model reply is cached in `.cache/llm`, which is not committed. With that cache, this
command reproduces both files byte for byte (checked on 2026-12-10: 0 calls made, 126 cached):

```
adr-eval golden rules --gen --overwrite --store .cache/store-p2/gov \
    --generator claude_code_sonnet --max-calls 0
```

The command's share was 120 calls. A canary (`--limit 15 --max-calls 30`) used 15, and the full
run (`--overwrite --max-calls 105`) stopped at its cap 6 items short and wrote nothing (a
budget stop writes nothing). With the user's approval of 12 more calls, the rerun
(`--overwrite --max-calls 12`) made 6 new calls, replayed the 120 cached ones and finished: 126
calls in all. 26 phrasings were rejected (24 for a heading 3-gram, 2 for a source 6-gram); 18
draws were redrawn and 8 of those replaced, all from 33 CFR 165. From a cold cache the model may
word the questions differently, because Claude Code does not pin temperature. The draws and the
gold come from code, so they do not change.

## Counts

| Part | Newest version | Older versions | All |
|---|---|---|---|
| 33 CFR 117 | 32 | 8 | 40 |
| 33 CFR 165 | 24 | 6 | 30 |
| 47 CFR 73 | 24 | 6 | 30 |
| **all** | **80** | **20** | **100** |

Split: test 81, dev 19. 19 items have at least one closure rule.

## Limits (stated up front, as Phase 3 P9)

- The gold is code over the source structure, so it is exact about *which* provision a question
  was drawn from, but a question may also be answered by another provision; the evidence-group
  rule credits identical copies only.
- Rules without a modal word and boilerplate rules are outside the set.
- Questions phrased from the source text share vocabulary with it, which helps every system
  compared.
- The universe is defined by the same lexicon as the rule cards, so every gold rule has a card
  by construction: R1 measures ranking, not coverage.
- The questions are written by a model, not by the people who use the rules.
