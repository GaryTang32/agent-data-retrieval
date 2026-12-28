# gov golden set v0.2

The gov golden set v0.1 (`golden/gov/v0.1/README.md`) after the 2026-12-08 re-pin of four
IRM pages (`corpora/gov/README.md`, "Re-pin of the four IRM pages"). No item was redrafted,
re-checked or re-judged. The only changes are 64-hex ids, by this one-to-one map:

| Id | v0.1 | v0.2 | Occurrences (items / rejected) |
|---|---|---|---|
| manifest snapshot | `2ad8a136abbc…` | `4e08cf2557d6…` | 297 / 53 |
| IRM 20.1.1 doc_id | `968a8c95cbe8…` | `eb5637ba752e…` | 3 / 0 |
| IRM 21.4.1 doc_id | `a6494c916809…` | `4b5139f9adfb…` | 2 / 1 |
| IRM 21.5.1 doc_id | `c45a720083ff…` | `93093c6a8556…` | 3 / 0 |
| IRM 5.19.1 doc_id | `6bcaf92be718…` | `a69435d68fd1…` | 11 / 0 |

`review_exclusions.json` is unchanged. `tests/test_pinned_files.py` checks that the files differ
from v0.1 only through this map.

The 19 evidence spans in the re-pinned pages keep their `char_start` and `char_end`: the
extracted text of each page is identical. `adr-eval golden gov --verify` reports 297 ok,
0 failed against the re-pinned corpus.

Counts, splits, rejection reasons, review exclusions and known weak spots are those of v0.1.

Runs read this set (`runner.GOLDEN_VERSIONS`). The run flag `--golden v0.1` still means "the
corpus's own set", so a gov run's `config.json` records `golden/gov/v0.2/items.jsonl` and
that file's sha256. v0.1 stays committed: the gov results committed before 2026-12-08 were
scored on it, under the old snapshot.

`adr-eval golden gov --gen` now writes into this directory. It refuses to overwrite without
`--overwrite`, and a regenerated set would be a new version, not v0.2. To reproduce v0.1 byte
for byte as its README describes, check out code at or before commit `a925c08`, together with
the pre-re-pin IRM bytes.
