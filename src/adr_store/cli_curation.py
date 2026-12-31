"""The curation commands of `adr` (Phase 6 spec §5-§7): `adr audit`, `adr gaps` and `adr curate`.
`cli.py` calls `register` and turns the errors of a command into its exit code; the work is in
`adr_store.curation`. The text of proposals, decisions, lookups, reported gaps and documents is
untrusted: it is printed by `print_text`, escaped, most of it in blocks whose lines begin with
`BLOCK`. A line is broken at the width of the terminal and goes on after `MORE`, since the terminal
would go on at its left edge, where the text could pass for a line of ours."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TextIO, get_args

from pydantic import ValidationError

from adr_store.curation import audit as audit_mod
from adr_store.curation import gaps, proposals
from adr_store.curation.apply import ApplyResult, apply_set, settle
from adr_store.curation.audit import AuditReport, Caller
from adr_store.curation.checks.parts import corpus_of
from adr_store.curation.decide import decide, require_steward
from adr_store.curation.gaps import GapReport
from adr_store.curation.model import (
    STEWARDS_FILE,
    STEWARDS_FORM,
    Check,
    Finding,
    Kind,
    Proposal,
    Span,
    proposal_id,
)
from adr_store.curation.proposals import CurationError, Entry, Status, escaped
from adr_store.curation.shape import one_line
from adr_store.curation.state import Ids
from adr_store.curation.suggest import Around, suggest
from adr_store.curation.transform import Orphan
from adr_store.curation.view import reading, stuck
from adr_store.units.contracts import UNIT_TYPES

FILTERED = "in the store, but not for the date or part asked for"
AS_HELP = ("run as this user principal (e.g. user:acme-0) with the ACL enforced, as `adr search` "
           "does: on the caller's documents only, and refused when the ACL snapshot is missing, "
           "stale, for another content snapshot or does not know the caller (F1-F5). Without it "
           "the operator reads everything. For tests and simulation only: `adr` is not a security "
           "boundary")
BLOCK = "  | "
MORE = BLOCK + "> "     # begins each further row of a line
NARROWEST, UNKNOWN = 20, 80     # columns: of a width that is believed, and when none is
BLANKS = 8      # so many spaces are printed as they are; a longer run is counted
# printable to Python, and nothing on the screen
_BLANK = str.maketrans({c: f"\\u{ord(c):04x}" for c in "\u115f\u1160\u2800\u3164\uffa0"})
STEWARD_HELP = "; `adr curate --help` says how one becomes a steward"
ID_HELP = "the id of the proposal, or the first 8 or more characters of it"
WITHDRAW_HELP = "; the full id for one of `adr curate list --stuck`"
# with spaces in it (`units.envelope.unit_id`)
_UNIT_ID = re.compile(rf"((?:{'|'.join(UNIT_TYPES)})/.{{1,300}}?/[0-9a-f]{{12}}/[0-9a-f]{{16}})")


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
    _register_gaps(subparsers)
    _register_curate(subparsers)


def _register_gaps(subparsers) -> None:
    p = subparsers.add_parser(
        "gaps", help="list what callers looked for and the store could not answer (Phase 6)",
        description="List the lookups that found nothing, from the store's log, with whether they "
                    "do now, and the gaps that callers reported. A caller sees their own; a "
                    "steward or the operator those of everybody, with the text of their questions. "
                    "A lookup that would succeed without its date or part is shown apart. "
                    "Nothing is written. Exit 0 whatever is found; 2 when refused.")
    p.add_argument("--store", type=Path, default=None, help="store directory (required)")
    p.add_argument("--as", dest="as_user", default=None, metavar="USER", help=AS_HELP)
    p.add_argument("--since", type=_date, default=None, metavar="YYYY-MM-DD",
                   help="only what was asked or reported from this day on, in UTC (that day "
                        "included)")
    p.add_argument("--until", type=_date, default=None, metavar="YYYY-MM-DD",
                   help="only what was asked or reported up to the end of this day, in UTC (that "
                        "day included)")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    p.set_defaults(fn=lambda a: _with_store(p, a, _gaps))
    help_ = "record, as a steward, that a document is missing for the gap of a lookup"
    q = p.add_subparsers(dest="action", metavar="request").add_parser(
        "request", help=help_, description=f"{help_[0].upper()}{help_[1:]}. The callers who made "
        "the lookup before see the note. It closes when the lookup succeeds.")
    q.add_argument("gap", metavar="GAP",
                   help="the id of the gap, or the first 8 or more characters of it")
    # without a default, so that one given before `request` is kept
    q.add_argument("--store", type=Path, default=argparse.SUPPRESS, help="store directory")
    q.add_argument("--as", dest="as_user", default=argparse.SUPPRESS, metavar="USER",
                   help=AS_HELP)
    q.add_argument("--note", required=True, metavar="TEXT", help="what is missing")
    q.set_defaults(fn=lambda a: _with_store(q, a, _request))


def _with_store(p: argparse.ArgumentParser, a: argparse.Namespace, fn) -> int:
    if a.store is None:
        p.error("the following arguments are required: --store")
    return fn(a)


def _register_curate(subparsers) -> None:
    curate = subparsers.add_parser(
        "curate", help="propose repairs of the store, and decide on them (Phase 6)",
        description="Proposals of repairs, and the decisions of the store's stewards on them. A "
                    "decision changes no build: `apply` does. Exit 0, or 2 when refused; `apply` "
                    "exits 1 when the decisions would lose what the golden sets ask for. The "
                    f"operator names the stewards by hand in {STEWARDS_FILE}, in this form: "
                    f"{STEWARDS_FORM}. Each must be a user of the access directory too "
                    "(config/acl/directory.json, then `adr acl sync`). With allow_self_approval a "
                    "steward may approve their own proposals, which a sole owner needs: nobody "
                    "else then checks them. A steward sees, in `adr gaps`, the lookups and the "
                    "reported questions of every caller.")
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
    help_ = ("propose, as the operator, the repairs that code can work out: the target of a "
             "mistyped reference, the end that the dates of a temporary rule state, and waivers "
             "where the source is at fault or only lists expired rules")
    p = sub.add_parser("suggest", help=help_, description=f"{help_[0].upper()}{help_[1:]}. Each "
                       "is a proposal of system:suggest, for a steward to decide on. What was "
                       "proposed or decided before is not proposed again. The findings without a "
                       "suggestion are listed too, and beside each finding the whole dates or the "
                       "paragraph with the citation. Documents with a known end in the future are "
                       "left out; their dead references are counted.")
    p.add_argument("--store", type=Path, required=True, help="store directory")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be proposed, and write nothing")
    p.add_argument("--json", action="store_true", help="print the suggestions as JSON")
    p.set_defaults(fn=_suggest)
    for name, what in (("approve", "approve an open proposal"),
                       ("reject", "reject an open proposal"),
                       ("withdraw", "withdraw the approval of a proposal")):
        p = command(name, _decide, f"{what}, as a steward of the store{STEWARD_HELP}")
        p.add_argument("id", metavar="ID",
                       help=ID_HELP + (WITHDRAW_HELP if name == "withdraw" else ""))
        p.add_argument("--note", required=True, metavar="TEXT", help="why")
    p = command("apply", _apply, "put the approved proposals in force, as a steward: build the "
                                 "units and the graph with them, compare both with those from "
                                 "before any decision, and move to them; what was withdrawn is "
                                 "taken back; after an ingest, build and promote units of the "
                                 "new snapshot first, also to withdraw everything"
                                 + STEWARD_HELP)
    p.add_argument("--units-gold", nargs="+", action="extend", default=[], type=Path,
                   metavar="DIR", help="golden sets of units, as `adr units gate --gold` (gov and "
                                       "bench need one)")
    p.add_argument("--graph-gold", nargs="+", action="extend", default=[], metavar="NAME",
                   help="golden sets of the graph, as `adr graph promote --gold` (gov and research "
                        "need one)")
    p.add_argument("--golden", type=Path, default=None, metavar="FILE",
                   help="the golden file whose dev items must keep their evidence (gov needs it)")
    p.add_argument("--as-of", type=_date, default=None, metavar="YYYY-MM-DD",
                   help="search the dev items as of this date too (default today)")
    p.add_argument("--withdraw-all", action="store_true",
                   help="confirm that no decision is to be in force, when a damaged state does not "
                        "tell which ones were")
    p.add_argument("--dry-run", action="store_true",
                   help="build and compare, and move nothing")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p = command("list", _list, "list the proposals the caller can see")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--status", default=None, choices=get_args(Status), help="only these")
    which.add_argument("--stuck", action="store_true",
                       help="list instead, for a steward, the approved proposals that a steward "
                            "who may see every document would not see, since their document left "
                            "the store or their finding is gone: the full id, by which `adr "
                            "curate withdraw` takes them, the kind and the reason, and nothing "
                            "else; a waiver whose finding cannot be looked up now is not listed")
    p.add_argument("--json", action="store_true", help="print them as JSON")
    p = command("show", _show, "show a proposal: what it changes, its quotes and its decisions")
    p.description += (". Long lines are broken to fit the terminal: `adr curate list --json` gives "
                      "the full values")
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


def _settle(store: Path, caller: Caller) -> None:
    """Settle a move that was stopped, and say so. Only for a steward: it changes what is served."""
    if caller.name is not None and caller.steward and (note := settle(store)):
        print(note, file=sys.stderr)


def _propose(a: argparse.Namespace) -> int:
    caller = audit_mod.caller_of(a.store, a.as_user)
    _settle(a.store, caller)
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


def _suggest(a: argparse.Namespace) -> int:
    r = suggest(a.store, datetime.now(UTC), dry_run=a.dry_run)
    counts = {s: sum(x.status == s for x in r.suggested)
              for s in ("new", *get_args(Status), "invalid")} | {
                  "without": len(r.without), "left_out": r.left_out}
    around = {i: {"what": x.what, "span": x.span.model_dump(mode="json"), "before": x.before,
                  "after": x.after} for i, x in r.around.items()}
    if a.json:
        # without the time: the same store gives the same suggestions, whatever the day; only
        # `counts.left_out` depends on today's date
        print(json.dumps({"dry_run": a.dry_run, "counts": counts, "suggestions": [
            {"status": s.status, "id": s.pid, "problem": s.problem,
             "proposal": s.proposal.model_dump(mode="json", exclude={"proposed_at"}),
             "around": around.get(s.proposal.answers)}
            for s in r.suggested], "without": [f.model_dump(mode="json") for f in r.without],
            "around_without": {f.finding_id: around.get(f.finding_id) for f in r.without}},
            indent=2))      # ASCII, as in `_list`
        return 0
    print(f"{len(r.suggested)} suggestion(s) for {len(r.suggested) + len(r.without)} finding(s): "
          + ", ".join([f"{counts['new']} {'would be proposed' if a.dry_run else 'proposed'}",
                       *(f"{counts[s]} already {s}" for s in get_args(Status) if counts[s]),
                       *([f"{counts['invalid']} not valid"] if counts["invalid"] else [])]))
    for s in r.suggested:
        p = s.proposal
        print_text(f"{s.pid[:12] if s.pid else '-'}  {s.status}  {p.kind}  "
                   f"answers {p.answers[:12]}")
        _print_block(_pairs(p.target | p.change | {"why": p.reason}
                            | ({} if s.problem is None else {"not valid": s.problem})))
        for q in p.evidence:
            print_text(f"  quote of {q.doc_id} {q.start}-{q.end}:")
            _print_block(q.quote)
        _print_around(r.around.get(p.answers))
    print(f"{len(r.without)} finding(s) without a suggestion")
    for f in r.without:
        print_text(f"  {f.finding_id[:12]}  {f.check}  {f.detail}")
        _print_around(r.around.get(f.finding_id))
    print(f"{r.left_out} dead reference(s) left out, of documents with a known end in the future")
    return 0


def _print_around(x: Around | None) -> None:
    if x is None:
        return
    print_text(f"  {x.what} in {x.span.doc_id} {x.span.start}-{x.span.end}:")
    _print_block(x.span.quote)
    if x.before and x.after:
        print(f"  [cut: {x.before} characters are left out before this and {x.after} after it]")
    elif x.before or x.after:
        print(f"  [cut: {x.before or x.after} characters are left out "
              f"{'before' if x.before else 'after'} this]")


_DONE = {"approve": "approved", "reject": "rejected", "withdraw": "withdrew the approval of"}


def _decide(a: argparse.Namespace) -> int:
    caller = audit_mod.caller_of(a.store, a.as_user)
    _settle(a.store, caller)
    d = decide(a.store, caller, a.id, a.action, a.note, datetime.now(UTC))
    print(f"{_DONE[a.action]} {d.proposal_id}{' (self-approved)' if d.self_approved else ''}")
    if a.action != "reject":
        print("no build has changed: run `adr curate apply` to apply the approved proposals")
    return 0


def _apply(a: argparse.Namespace) -> int:
    from adr_store import cli, tools  # `cli` imports this module

    caller = audit_mod.caller_of(a.store, a.as_user)
    require_steward(a.store, caller)
    seen = {e.pid for e in proposals.entries(a.store, caller)}
    gold = cli.apply_gold(a.store, corpus_of(a.store), a.units_gold, a.graph_gold, a.golden,
                          a.as_of or date.today())
    try:
        r = apply_set(a.store, **gold, emb=tools.make_embedding_cache(), dry_run=a.dry_run,
                      withdraw_all=a.withdraw_all)
    except ValueError as e:
        raise CurationError(str(e)) from e
    shown = [o for o in r.orphans if o.pid in seen]
    if a.json:
        print(json.dumps(asdict(r) | {
            "refused": r.refused, "dry_run": a.dry_run, "orphans": [asdict(o) for o in shown],
            "orphans_not_shown": len(r.orphans) - len(shown)}, indent=2))
    else:
        _print_apply(r, shown, a.dry_run)
    return cli.EXIT_CONFORMANCE if r.refused else 0


def _print_apply(r: ApplyResult, shown: list[Orphan], dry_run: bool) -> None:
    def ids(i: Ids) -> str:
        return ", ".join(f"{what} {id_[:12] if id_ else 'none'}" for what, id_ in (
            ("decision set", i.curation), ("units", i.units), ("graph", i.graph)))

    if r.refused:
        what = "would be refused" if dry_run else "refused, nothing was moved"
    elif r.moved:
        what = "withdrawn" if r.after.curation is None else "applied"
    elif r.before == r.after:
        what = "unchanged"
    else:
        what = "would be withdrawn" if r.after.curation is None else "would be applied"
    print(f"{what}: {ids(r.after)}")
    print(f"  was: {ids(r.before)}")
    for title, found in (("flip(s) of units", r.unit_flips),
                         ("flip(s) of the graph", r.graph_flips),
                         ("flip(s) of the new graph of the base", r.base_graph_flips),
                         ("dev item(s) that lose their evidence", r.retrieval_lost)):
        print_text(f"  {len(found)} {title}" + (f": {', '.join(found)}" if found else ""))
    for c in r.checks:
        print(f"  {c.name}: {c.cases} case(s), {c.base_hits} found on the base, "
              f"{c.candidate_hits} with the decisions, {c.exempt} exempt; as of "
              f"{c.as_of or 'the date of each case'}")
    print(f"  {len(r.orphans)} orphan(s), decisions that could not be applied")
    for o in shown:
        print_text(f"    {o.pid[:12]}  {o.reason}")
    if more := len(r.orphans) - len(shown):
        print(f"    {more} more, of proposals that you do not see")
    for note in r.notes:
        print_text(f"  note: {note}")


def _list(a: argparse.Namespace) -> int:
    caller = audit_mod.caller_of(a.store, a.as_user)
    if a.stuck:
        return _list_stuck(a, caller)
    found = [e for e in proposals.entries(a.store, caller) if a.status in (None, e.status)]
    if a.json:
        # ASCII: a terminal obeys some characters that JSON may hold as they are
        print(json.dumps([{"id": e.pid, "status": e.status,
                           "proposal": e.proposal.model_dump(mode="json"),
                           "decisions": [d.model_dump(mode="json") for d in e.decisions]}
                          for e in found], indent=2 if found else None))
        return 0
    for e in found:
        p = e.proposal
        print_text(f"{e.pid[:12]}  {e.status}  {p.kind}  by {p.proposer} on {p.proposed_at}")
        _print_block(_pairs(p.target | p.change))
    return 0


def _list_stuck(a: argparse.Namespace, caller: Caller) -> int:
    require_steward(a.store, caller)
    found = stuck(a.store)
    if a.json:
        print(json.dumps([{"id": s.pid, "kind": s.kind, "reason": s.reason} for s in found],
                         indent=2 if found else None))
        return 0
    for s in found:
        print(f"{s.pid}  {s.kind}  {s.reason}")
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
    print_text(f"{p.kind}, {e.status}, by {p.proposer} through {p.via} on {p.proposed_at}")
    if p.answers is not None:
        print_text(f"answers {p.answers}")
    blocks = [("target", _pairs(p.target)), ("change", _pairs(p.change)), *effect,
              ("reason", p.reason or "")]
    blocks += [(f"quote of {s.doc_id} {s.start}-{s.end}", s.quote) for s in p.evidence]
    blocks += [(f"{d.action} by {d.steward} on {d.decided_at}"
                f"{' (self-approved)' if d.self_approved else ''}", d.note) for d in e.decisions]
    for title, text in blocks:
        if text or title.startswith(("approve", "reject", "withdraw")):
            print_text(f"{title}:")
            _print_block(text)
    for note in notes:
        print_text(f"note: {note}")


def _pairs(values: dict) -> str:
    return "\n".join(f"{k}: {one_line(v)}" for k, v in values.items())


def _print_block(text: str) -> None:
    for line in text.split("\n") if text else ():
        print_text(f"{BLOCK}{line}")


def print_text(line: str, file: TextIO | None = None) -> None:
    """Print a line that begins with our own words or with `BLOCK` and holds untrusted text:
    escaped, in rows that fit the terminal, a long run of spaces counted. What does not go to a
    terminal is ASCII unless the locale is of UTF-8: a pager shows each byte as `<E4>` otherwise.

    So no row of the terminal begins with the text, but in these cases: the window is narrower than
    was measured (made so later, or under `NARROWEST` columns, which is not believed), the output
    was kept and is shown elsewhere, or the terminal, or the pager against the locale, does not
    read UTF-8 (also when the locale named is not installed) and gives a character more than two
    columns. A row can then wrap; the counted spaces make it harder to choose what comes to the
    left edge, but other filler can still do it. And a terminal that reorders right-to-left text
    can show a part of a row left of where it stands, before the mark too. The output of `--json`
    is for programs: its lines are not broken, and wrap on a terminal."""
    line = escaped(line).translate(_BLANK)
    if not ((file or sys.stdout).isatty() or _utf8_locale()):
        line = line.encode("ascii", "backslashreplace").decode("ascii")
    line = re.sub(f" {{{BLANKS + 1},}}", lambda m: f" [{len(m[0])} spaces] ", line)
    for row in _rows(line, _width()):
        print(row, file=file)


def _utf8_locale() -> bool:
    """Whether the locale that a program beside this one has is of UTF-8, as its name says. Python
    itself sets LC_CTYPE to one of these three when it finds the locale C (PEP 538), so they count
    only when LANG says so too."""
    of_all, own, lang = (os.environ.get(k, "") for k in ("LC_ALL", "LC_CTYPE", "LANG"))
    name = of_all or (own if own not in ("C.UTF-8", "C.utf8", "UTF-8") else "") or lang
    return re.search(r"utf-?8", name, re.IGNORECASE) is not None


def _width() -> int:
    """The columns of the terminal: the fewest that `COLUMNS` or a standard stream names (stdout can
    be a pipe to a pager)."""
    c = os.environ.get("COLUMNS", "")
    said = [int(c)] if re.fullmatch(r"\d{1,6}", c, re.ASCII) else []
    for stream in (sys.__stdin__, sys.__stdout__, sys.__stderr__):
        try:
            said.append(os.get_terminal_size(stream.fileno()).columns)
        except (AttributeError, OSError, ValueError):       # none, closed, or no terminal
            pass
    return min((n for n in said if n >= NARROWEST), default=UNKNOWN)


def _rows(line: str, width: int) -> list[str]:
    """`line` in rows of at most `width` columns. An id or a word goes to the next row whole when
    that can hold it, and is broken when it cannot."""
    pieces = [p for n, part in enumerate(_UNIT_ID.split(line))
              for p in ([part] if n % 2 else re.findall(" +|[^ ]+", part))]
    out, row, used = [], "", 0
    for piece in pieces:
        if used + _columns(piece) > width >= len(MORE) + _columns(piece):
            out.append(row)
            row, used = MORE, len(MORE)
        for ch in piece:
            if used + _columns(ch) > width:
                out.append(row)
                row, used = MORE, len(MORE)
            row, used = row + ch, used + _columns(ch)
    return [*out, row]


def _columns(text: str) -> int:
    """The most columns that a terminal can give the text: two for each character that is not ASCII.
    Terminals have different tables of them, and newer ones than Python; some give a combining
    character a column or two of its own. A row can so be shorter than it need be, not longer."""
    return sum(1 if ch.isascii() else 2 for ch in text)


def _date(s: str) -> date:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s, re.ASCII) is None:
        raise argparse.ArgumentTypeError(f"not a date (YYYY-MM-DD): {s!r}")
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not a date: {s!r} ({e})") from e


def _gaps(a: argparse.Namespace) -> int:
    r = gaps.gap_report(a.store, audit_mod.caller_of(a.store, a.as_user), since=a.since,
                        until=a.until)
    if a.json:
        data = asdict(r)
        if r.malformed is None:     # what only a steward is told is not named to others
            del data["malformed"], data["failed"], data["refused"]
        print(json.dumps(data, indent=2))       # ASCII, as in `_list`
    else:
        _print_gaps(r)
    return 0


def _request(a: argparse.Namespace) -> int:
    id_ = gaps.add_request(a.store, audit_mod.caller_of(a.store, a.as_user), a.gap, a.note,
                           datetime.now(UTC))
    print(f"requested a source for gap {id_}")
    return 0


def _print_gaps(r: GapReport) -> None:
    rate = f" ({100 * r.open / r.total:.1f}%)" if r.total else ""
    print(f"open: {r.open} of {r.total}{rate} lookups that found nothing and reported gaps")
    if r.malformed:
        print(f"skipped: {r.malformed} malformed line(s) of the log")
    if r.failed:
        print(f"unknown: {r.failed} could not be checked again, and stay open: a part of the "
              f"store is damaged or not in use (`adr audit`), or its access lists are out of date "
              f"(`adr acl sync`)")
    if r.refused:
        print(f"unknown: {r.refused} could not be checked by the old query, which is refused now "
              f"for another reason, and stay open")
    missing = [g for g in r.lookups if g.section == "missing"]
    access = [g for g in r.lookups if g.section == "access"]
    filtered = [g for g in r.lookups if g.section == "filtered"]
    for title, found in (
            ("missing: {}", [g for g in missing if g.tool != "query_table"]),
            ("schema suggestions: {} (a table or a field that callers asked for)",
             [g for g in missing if g.tool == "query_table"]),
            (f"filtered: {{}} ({FILTERED}; not in the rate)", filtered),
            ("access: {} (found in documents that the caller does not see; not in the rate)",
             access)):
        if found:
            print(title.format(len(found)))
        for g in found:
            times = g.first if g.first == g.last else f"{g.first} to {g.last}"
            print(f"  {g.gap_id[:12]}  {g.state}  {g.tool}  {g.count} time(s) by {g.callers} "
                  f"caller(s), {times}")
            _print_block(_pairs({"key": g.key, "example": json.dumps(g.example)}))
    if r.reported:
        print(f"reported gaps: {len(r.reported)}")
    for g in r.reported:
        print_text(f"  {g.gap_id[:12]}  {g.state}  by {g.caller} on {g.at}")
        _print_block(_pairs({"question": g.question} | {
            f"tried {n}": t for n, t in enumerate(g.tried, 1)}))
    if r.requests:
        print(f"source requests: {len(r.requests)}")
    for q in r.requests:
        why = f": {FILTERED}" if q.section == "filtered" else ""
        print_text(f"  {q.gap_id[:12]}  {q.state}{why}  on {q.at}")
        _print_block(_pairs({"tool": q.tool, "key": q.key, "note": q.note}))


def _audit(a: argparse.Namespace) -> int:
    caller = audit_mod.caller_of(a.store, a.as_user)
    r = audit_mod.audit(a.store, docs=caller.docs, steward=caller.steward,
                        snapshot=caller.snapshot, as_of=a.as_of or date.today(), checks=a.checks,
                        include_superseded=a.include_superseded)
    if a.save:
        print(f"saved {audit_mod.save_audit(a.store, r)}", file=sys.stderr)
    if a.json:
        print(json.dumps(r.model_dump(mode="json"), indent=2))      # ASCII, as in `_list`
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
            print_text(f"  {f.finding_id[:12]}  {f.severity}  {f.detail}")
            for s in f.evidence:
                print_text(f"    {s.doc_id[:12]} {s.start}-{s.end}: \"{s.quote}\"")
    for check, why in r.not_run.items():
        print_text(f"{check}: not run: {why}")
    for what, ids in (("waived", r.waived), ("orphaned decisions", r.orphaned)):
        if ids:
            print_text(f"{what}: {', '.join(i[:12] for i in ids)}")


def _share(part: int, whole: int) -> str:
    return f"{part} ({100 * part / whole:.1f}%)" if whole else str(part)
