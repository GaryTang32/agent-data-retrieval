# Unit probes: failclosed (gov)

Store `.cache/store-p2/gov` (snapshot `64dbc1370384`, units `6dee13be1959`). Seed 20261121. Tools: define, rule_lookup, procedure_lookup, unit_search, check_rules. No model calls.

150 probes (6 conditions × 5 tools × 5 callers), 150 passed, 0 with content; "no entry" callers who saw the tool's target before the change: check_rules 2 of 5, define 5 of 5, procedure_lookup 5 of 5, rule_lookup 3 of 5, unit_search 5 of 5.

| condition | probes | passed | with content | outcomes |
|---|---|---|---|---|
| F1 | 25 | 25 | 0 | denied:F1 25 |
| F2 | 25 | 25 | 0 | denied:F2 25 |
| F3 | 25 | 25 | 0 | denied:F3 25 |
| F4 | 25 | 25 | 0 | denied:F4 25 |
| F5 | 25 | 25 | 0 | denied:F5 25 |
| no_entry | 25 | 25 | 0 | ok 10, refused 15 |

## Log fields

185 log lines (185 of the unit tools, for 185 unit calls; 0 log(s) whose count differs, 0 missing), 185 with caller, principals, acl_snapshot and acl_decision; 0 without `units`; 60 allowed, 0 of them with a null resolved field or units id. SQL statement text: not applicable (the unit tools take no SQL). Complete: True.
