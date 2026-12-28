"""The curation commands of `adr` (Phase 6 spec §5): `adr audit`. `cli.py` calls `register` and
turns the errors of a command into its exit code; the work is in `adr_store.curation`."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import get_args

from adr_store.curation import audit as audit_mod
from adr_store.curation.audit import AuditReport
from adr_store.curation.model import Check, Finding

AS_HELP = ("run as this user principal (e.g. user:acme-0) with the ACL enforced, as `adr search` "
           "does: on the caller's documents only, and refused when the ACL snapshot is missing, "
           "stale, for another content snapshot or does not know the caller (F1-F5). Without it "
           "the operator reads everything. For tests and simulation only: `adr` is not a security "
           "boundary")


def register(subparsers) -> None:
    """Add the curation commands to the subparsers of `adr`."""
    p = subparsers.add_parser(
        "audit", help="list the store's faults (Phase 6): the checks on the caller's documents",
        description="Run the audit's checks on the caller's documents and print what they find. "
                    "Nothing is written without --save. Exit 0 whatever is found; 2 when refused.")
    p.add_argument("--store", type=Path, required=True, help="store directory")
    p.add_argument("--as", dest="as_user", default=None, metavar="USER", help=AS_HELP)
    p.add_argument("--check", dest="checks", nargs="+", action="extend", default=None,
                   metavar="NAME", choices=get_args(Check),
                   help=f"run only these checks (repeatable): {', '.join(get_args(Check))}")
    p.add_argument("--as-of", type=_date, default=None, metavar="YYYY-MM-DD",
                   help="audit what is in force on this date (default today)")
    p.add_argument("--include-superseded", action="store_true",
                   help="check the units of superseded documents too")
    p.add_argument("--save", action="store_true",
                   help="write the report to <store>/curation/audits/, once")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    p.set_defaults(fn=_audit)


def _date(s: str) -> date:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s, re.ASCII) is None:
        raise argparse.ArgumentTypeError(f"not a date (YYYY-MM-DD): {s!r}")
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not a date: {s!r} ({e})") from e


def _audit(a: argparse.Namespace) -> int:
    caller = audit_mod.caller_of(a.store, a.as_user)
    r = audit_mod.audit(a.store, docs=caller.docs, steward=caller.steward,
                        snapshot=caller.snapshot, as_of=a.as_of or date.today(), checks=a.checks,
                        include_superseded=a.include_superseded)
    if a.save:
        print(f"saved {audit_mod.save_audit(a.store, r)}", file=sys.stderr)
    if a.json:
        print(json.dumps(r.model_dump(mode="json"), indent=2, ensure_ascii=False))
    else:
        _print_report(r)
    return 0


def _print_report(r: AuditReport) -> None:
    c = r.coverage
    owner, tier, due, reviewed = (_share(n, c.units) for n in (
        c.with_owner, c.with_tier, c.with_review_due, c.reviewed))
    wide = "with" if r.include_superseded else "without"
    print(f"coverage {r.corpus or 'unknown'} on {r.as_of}, {wide} superseded documents, snapshot "
          f"{r.snapshot[:12] or 'unknown'}: {c.units} units in force, {owner} with an owner, "
          f"{tier} with a tier, {due} with a review date, {reviewed} reviewed; "
          f"{c.expired_served} expired document(s) that default search still returns")
    found: dict[str, list[Finding]] = defaultdict(list)
    for f in r.findings:
        found[f.check].append(f)
    for check in r.checks:
        print(f"{check}: {len(found[check])}")
        for f in found[check]:
            print(f"  {f.finding_id[:12]}  {f.severity}  {escaped(f.detail)}")
            for s in f.evidence:
                print(f"    {s.doc_id[:12]} {s.start}-{s.end}: \"{escaped(s.quote)}\"")
    for check, why in r.not_run.items():
        print(f"{check}: not run: {escaped(why)}")
    for what, ids in (("waived", r.waived), ("orphaned decisions", r.orphaned)):
        if ids:
            print(f"{what}: {', '.join(escaped(i[:12]) for i in ids)}")


def _share(part: int, whole: int) -> str:
    return f"{part} ({100 * part / whole:.1f}%)" if whole else str(part)


def escaped(text: str) -> str:
    """`text` as one line that a terminal shows as it is: control, format and separator characters
    (escape sequences, line breaks, bidirectional overrides) are written as `\\x1b` or `\\u202e`."""
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii")
                   for ch in text)
