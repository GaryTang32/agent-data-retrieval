# The decisions on the gov store

The first repairs of a real store: 26 faults that the audit found, each with a decision of the store's owner
(`user:owner`), made and applied on 2026-12-30. The assistant recommended every action and the owner approved the whole list at once.
The assistant then recorded and applied it. Everything quoted here is United States federal text.

| File | What it holds |
|---|---|
| `proposals/` | 30 proposals: 19 that code suggested (`system:suggest`) and 11 written by hand |
| `decisions.jsonl` | 26 approvals and 4 rejections, each with its note |
| `decision-set.json` | The set in force, `f60ccc610b4e` |

**References corrected (5)**

| Citing provision | Cited | Corrected to | Why |
|---|---|---|---|
| 47 CFR 73.37(d) | 73.182(1) | 73.182(l) | The letter l typed as the digit 1 |
| 33 CFR 165.1141(c)(2) | 165.1141(a)(1) | 165.1141(a)(p1) | "(1) Section A" is a heading in the source; its text is stored as (p1) |
| 33 CFR 165.1141(c)(2) | 165.1141(a)(6) | 165.1141(a)(p6) | The same, for "(6) Section F" |
| 33 CFR 117.997(h)(2)(i) | 117.997(i)(2)(ii) | 117.997(h)(2)(ii) | The bridge was paragraph (i) in earlier versions |
| 47 CFR 73.3564(c) | 73.3580(h) | 73.3580(e)(1) | The certification of local public notice is there now |

**End dates added (6).** `valid_to` is the first day no longer in force.

| Rule | `valid_to` | Source |
|---|---|---|
| 2019-28191 | 2020-01-01 | Its DATES text |
| 2024-03462 | 2024-05-17 | Its DATES text ("until May 16, 2024", read as including that day) |
| 2025-05748 | 2028-01-01 | Its DATES text |
| 2026-02175 | 2026-06-27 | Its DATES text |
| 2020-04659 | 2020-11-02 | The published rule: it ends at midnight on November 1, 2020 |
| 2026-00326 | 2026-01-25 | The published rule: enforced on January 24, 2026 only |

**Left as they are (15).** Five are lists of rules that have already expired, not rules (2024-31658, 2025-00185, 2026-00346,
2026-00077, 2026-00149). In ten the source itself cites a provision it does not hold: 47 CFR 73.45, 73.182(a)(2), 73.182(i), 73.1670,
73.1690, 73.1740, 73.3594 and 73.6028 (twice), and 33 CFR 117.591. A waiver ends when its document is replaced.

## To restore them

This was tested: from a copy of the store as it was before, these files gave the same decision set, units and graph ids.

1. Copy `proposals/` and `decisions.jsonl` into `<store>/curation/`.
2. Make `user:owner` a steward as the [README](../../../README.md#audit-and-repair-how-you-become-the-steward-of-your-store) describes.
   They need every group in a directory file of your own, since the committed one does not name them.
3. Run `adr curate apply` with the gold arguments.
