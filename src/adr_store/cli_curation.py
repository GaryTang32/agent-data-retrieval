"""The curation commands of `adr` (Phase 6 spec §5, §7): `adr audit` and `adr curate`. `cli.py`
calls `register` and turns the errors of a command into its exit code; the work is in
`adr_store.curation`. The text of proposals and decisions is untrusted: it is printed in blocks
whose lines begin with `BLOCK`, escaped."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import get_args

from pydantic import ValidationError

from adr_store.curation import audit as audit_mod
from adr_store.curation import proposals
from adr_store.curation.audit import AuditReport, Caller
from adr_store.curation.decide import decide
from adr_store.curation.model import Check, Finding, Kind, Proposal, Span, proposal_id
from adr_store.curation.proposals import CurationError, Entry, Status, escaped
from adr_store.curation.shape import one_line
from adr_store.curation.view import reading

AS_HELP = ("run as this user principal (e.g. user:acme-0) with the ACL enforced, as `adr search` "
           "does: on the caller's documents only, and refused when the ACL snapshot is missing, "
           "stale, for another content snapshot or does not know the caller (F1-F5). Without it "
           "the operator reads everything. For tests and simulation only: `adr` is not a security "
           "boundary")
BLOCK = "  | "
ID_HELP = "the id of the proposal, or the first 8 or more characters of it"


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
    _register_curate(subparsers)


def _register_curate(subparsers) -> None:
    curate = subparsers.add_parser(
        "curate", help="propose repairs of the store, and decide on them (Phase 6)",
        description="Proposals of repairs, and the decisions of the store's stewards on them. A "
                    "decision changes no build. Exit 0, or 2 when refused.")
    sub = curate.add_subparsers(dest="action", required=True)

    def command(name: str, fn, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, description=help_)
        p.add_argument("--store", type=Path, required=True, help="store directory")
        p.add_argument("--as", dest="as_user", default=None, metavar="USER", help=AS_HELP)
        p.set_defaults(fn=fn)
        return p

    p = command("propose", _propose, "write a proposal, once; its evidence must be quotes that "
                                     "the proposer can see")
    p.add_argument("kind", metavar="KIND", choices=get_args(Kind),
                   help=", ".join(get_args(Kind)))
    p.add_argument("--target", required=True, metavar="JSON", help="what to repair, an object")
    p.add_argument("--change", default="{}", metavar="JSON", help="the change, an object")
    p.add_argument("--evidence", nargs="+", action="extend", default=[], metavar="DOC:START:END",
                   help="spans of stored documents to quote (repeatable)")
    p.add_argument("--answers", default=None, metavar="FINDING",
                   help="the id of the finding or gap it answers")
    p.add_argument("--reason", default=None, metavar="TEXT", help="why; `retire` needs it")
    for name, what in (("approve", "approve an open proposal"),
                       ("reject", "reject an open proposal"),
                       ("withdraw", "withdraw the approval of a proposal")):
        p = command(name, _decide, f"{what}, as a steward of the store")
        p.add_argument("id", metavar="ID", help=ID_HELP)
        p.add_argument("--note", required=True, metavar="TEXT", help="why")
    p = command("list", _list, "list the proposals the caller can see")
    p.add_argument("--status", default=None, choices=get_args(Status), help="only these")
    p.add_argument("--json", action="store_true", help="print them as JSON")
    p = command("show", _show, "show a proposal: what it changes, its quotes and its decisions")
    p.add_argument("id", metavar="ID", help=ID_HELP)


def _json_object(option: str, text: str) -> dict:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as e:
        raise CurationError(f"{option} is not JSON: {type(e).__name__}") from e
    if not isinstance(value, dict):
        raise CurationError(f"{option} is not a JSON object")
    return value


def _span(store: Path, caller: Caller, text: str) -> Span:
    m = re.fullmatch(r"([^:]+):(\d{1,12}):(\d{1,12})", text, re.ASCII)
    if m is None or int(m[2]) > int(m[3]):
        raise CurationError(f"not a span (DOC:START:END): {text}")
    return proposals.quote(store, caller, m[1], int(m[2]), int(m[3]))


def _propose(a: argparse.Namespace) -> int:
    caller = audit_mod.caller_of(a.store, a.as_user)
    fields = {"target": _json_object("--target", a.target),
              "change": _json_object("--change", a.change),
              "evidence": [_span(a.store, caller, e) for e in a.evidence]}
    try:
        p = Proposal(format_version="0.1", kind=a.kind, answers=a.answers,
                     proposer=caller.name or "", via="cli",
                     proposed_at=proposals.timestamp(datetime.now(UTC)), reason=a.reason, **fields)
    except ValidationError as e:
        where = ".".join(map(str, e.errors()[0]["loc"]))
        raise CurationError(f"{where}: {e.errors()[0]['msg']}") from e
    pid = proposals.propose(a.store, caller, p)
    print(f"proposed {pid}" if pid == proposal_id(p) else
          f"already proposed, and open: {pid}")
    return 0


_DONE = {"approve": "approved", "reject": "rejected", "withdraw": "withdrew the approval of"}


def _decide(a: argparse.Namespace) -> int:
    d = decide(a.store, audit_mod.caller_of(a.store, a.as_user), a.id, a.action, a.note,
               datetime.now(UTC))
    print(f"{_DONE[a.action]} {d.proposal_id}{' (self-approved)' if d.self_approved else ''}")
    if a.action != "reject":
        print("no build has changed: run `adr curate apply` to apply the approved proposals")
    return 0


def _list(a: argparse.Namespace) -> int:
    found = [e for e in proposals.entries(a.store, audit_mod.caller_of(a.store, a.as_user))
             if a.status in (None, e.status)]
    if a.json:
        # ASCII: a terminal obeys some characters that JSON may hold as they are
        print(json.dumps([{"id": e.pid, "status": e.status,
                           "proposal": e.proposal.model_dump(mode="json"),
                           "decisions": [d.model_dump(mode="json") for d in e.decisions]}
                          for e in found], indent=2 if found else None))
        return 0
    for e in found:
        p = e.proposal
        print(f"{e.pid[:12]}  {e.status}  {p.kind}  by {escaped(p.proposer)} on "
              f"{escaped(p.proposed_at)}")
        _print_block(_pairs(p.target | p.change))
    return 0


def _show(a: argparse.Namespace) -> int:
    caller = audit_mod.caller_of(a.store, a.as_user)
    e = proposals.find(proposals.entries(a.store, caller), a.id)
    with reading(caller):
        notes = [proposals.effect_note(a.store, e.proposal)]
    try:
        with reading(caller):
            before, after = proposals.before_after(a.store, e.proposal)
        effect = [("before", before), ("after", after)]
    except CurationError as why:        # after an ingest, until units of the snapshot are in use
        effect = []
        notes.append(f"before and after are not available: {why}")
    _print_entry(e, effect, [n for n in notes if n is not None])
    return 0


def _print_entry(e: Entry, effect: list[tuple[str, str]], notes: list[str]) -> None:
    p = e.proposal
    print(f"proposal {e.pid}")
    print(f"{p.kind}, {e.status}, by {escaped(p.proposer)} through {p.via} on "
          f"{escaped(p.proposed_at)}")
    if p.answers is not None:
        print(f"answers {escaped(p.answers)}")
    blocks = [("target", _pairs(p.target)), ("change", _pairs(p.change)), *effect,
              ("reason", p.reason or "")]
    blocks += [(f"quote of {escaped(s.doc_id)} {s.start}-{s.end}", s.quote) for s in p.evidence]
    blocks += [(f"{d.action} by {escaped(d.steward)} on {escaped(d.decided_at)}"
                f"{' (self-approved)' if d.self_approved else ''}", d.note) for d in e.decisions]
    for title, text in blocks:
        if text or title.startswith(("approve", "reject", "withdraw")):
            print(f"{title}:")
            _print_block(text)
    for note in notes:
        print(f"note: {escaped(note)}")


def _pairs(values: dict) -> str:
    return "\n".join(f"{k}: {one_line(v)}" for k, v in values.items())


def _print_block(text: str) -> None:
    for line in text.split("\n") if text else ():
        print(f"{BLOCK}{escaped(line)}")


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
