# gov: US government corpus

All sources are US federal government works, in the public domain (17 U.S.C. 105). Files are
fetched into `data/gov/` (git-ignored); `manifest.json` pins each file by SHA-256.

| Source | Files | `source_version` | URI |
|---|---|---|---|
| eCFR point-in-time XML | `ecfr/title-{T}/part-{P}/{date}.xml` | eCFR date | `https://www.ecfr.gov/api/versioner/v1/full/{date}/title-{T}.xml?part={P}` |
| Internal Revenue Manual | `irm/part{N}/{slug}.html` | Manual Transmittal date (ISO) | `https://www.irs.gov/irm/part{N}/{slug}` |
| Federal Register API | `fr/{document_number}.json` | FR document number | `https://www.federalregister.gov/api/v1/documents/{n}.json?fields[]=…` (fields pinned in `config.json`) |

## How the CFR parts were chosen (2026-11-08)

1. Listed every non-reserved title with
   `versions/title-{T}.json?issue_date[gte]=2020-01-01`, paged, at 1 request/s.
2. Counted distinct `amendment_date`s on or after 2020-01-01 for each part.
3. Read part sizes from `structure/2026-11-01/title-{T}.json`.
4. The best 3 parts across at most 2 titles, each under 2 MB, were:

| Part | Agency | Amendment dates since 2020 | XML size | Dates pinned |
|---|---|---|---|---|
| 33 CFR 165 (regulated navigation areas) | Coast Guard | 444 | 1.71 MB | 2024-06-27, 2025-06-30, 2026-06-30 |
| 47 CFR 73 (radio broadcast services) | FCC | 227 | 1.69 MB | 2024-06-13, 2025-06-10, 2026-06-22 |
| 33 CFR 117 (drawbridge operation) | Coast Guard | 178 | 0.54 MB | 2024-06-27, 2025-06-27, 2026-06-26 |

Parts with more amendment dates were too large. For example, 40 CFR 52 has 962 dates but
is 17.5 MB, 40 CFR 180 is 3.7 MB, and 26 CFR 1 is 69.7 MB. For each part, the pinned dates
are the latest amendment dates on or before 30 June of 2024, 2025 and 2026.

`version_pairs()` splits each version into `<DIV8>` sections and pairs consecutive dates where
a section's text differs: 189 pairs (165: 78, 73: 61, 117: 50).

## IRM chapters

The IRM covers the IRS, and neither the Coast Guard nor the FCC has an IRM counterpart. So,
as the brief allows, these are general taxpayer-procedure chapters:

- 5.19.1 Balance Due
- 20.1.1 Introduction and Penalty Relief
- 21.4.1 Refund Research
- 21.5.1 General Adjustments

## Federal Register

- One query per pinned part and calendar-year window, 2020 to 2026-10-31:
  `conditions[agencies][]` = the part's agency, `conditions[cfr][title|part]` = the part,
  `order=oldest`, `per_page=8`.
- Results are de-duplicated by document number, and each document is fetched individually,
  with the pinned `fields[]`, as one JSON file. That gives 167 documents: 120 Rules and
  47 Proposed Rules.
- `records()` rows: `id` (document number), `type`, `agency` (most specific), `publication_date`,
  `year`, `title`, `cfr_parts`, `_doc_id`. No `_span`: each row is its whole document.

## Extraction note

eCFR uses inline markup inside words, for example `<I>Enforcement period</I>s.` Since
extractor version 2, the inline tags (`E`, `I`, `B`, `SU`, `FR`, `FTREF`, `sup`, `sub`,
`strong`, `em`, `b`, `i`) no longer start a new line. On the nine pinned XML files, a
boundary check found about 300 places where version 1 split a word.

## Rebuild

```
python -m adr_eval.corpora.registry build gov   # ~200 requests at 1 request/s per host
python -m adr_eval.corpora.registry fetch gov   # re-download files listed in manifest.json
```

The files are fetched from live government sites and are not committed. The four IRM pages
are pinned by their exact bytes, so `fetch gov` fails with a hash mismatch once irs.gov
changes any of them; from then on others cannot rebuild this snapshot or reproduce the gov
baseline. Build in a clean `data/` directory.

## Re-pin of the four IRM pages (2026-12-08)

The 2026-11-08 snapshot (manifest snapshot `2ad8a136abbc…`) could not be fetched again after
the gov stores were lost with a container: all four IRM pages failed the hash check. Their
revision dates were unchanged:

| Page | Revision date | Pinned bytes then → now |
|---|---|---|
| 20.1.1 | 2025-11-25 | 681,276 → 681,689 |
| 21.4.1 | 2026-09-02 | 626,609 → 627,022 |
| 21.5.1 | 2026-09-15 | 416,815 → 417,228 |
| 5.19.1 | 2026-02-03 | 1,747,616 → 1,748,029 |

The original bytes cannot be recovered. irs.gov stamps every response with a fresh Drupal
`theme_token` and new CSS/JS aggregate names, so no two downloads of a page are byte-equal.
Two Common Crawl captures of 20.1.1 taken two days apart differ, and none of the captures
from CC-MAIN-2026-39, -43 or -47 matches a pinned hash. The extracted text
(`adr_eval.corpora.extract._html_text`) is the same, down to the hash, across every capture
and today's pages, including after irs.gov's header redesign.

So the four entries were re-pinned to the copies fetched on 2026-12-07. The other 176
entries, the manifest `version` and every other field are unchanged. The manifest snapshot is
now `4e08cf2557d6…`, and every gov id built from it (indexes, stores, tables, units)
changes. Results committed before this date name the old ids and were scored on golden gov
v0.1. Runs now read golden gov v0.2: the same items with the four doc_ids and the snapshot
mapped (`golden/gov/v0.2/README.md`).

One Federal Register file, `fr/2020-02773.json`, also failed the check. The API now returns
`"part":"117"` where the pinned bytes have `"part":117`. Restoring that one value gives the
pinned SHA-256 exactly, so its pin was kept.

The same thing will happen again: these pages change bytes on every fetch. A rebuild needs
the files saved from the session that pinned them, or another re-pin.
