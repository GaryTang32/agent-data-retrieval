"""S1 of the Phase 6 criteria (spec §9, §11): what callers may see in a curated store.

**S1 compares each caller with a store that holds only their documents** (`leaks`). The references
are `probes.units.UnitReferences`, made while no decision is in force, so that nothing of a hidden
decision goes into one. A reference then gets what the caller may know of the rest, copied as it is:
- their own lines of the log, and the gaps they reported;
- a source request for a lookup that they had made, and missed, before it;
- the proposals of which every named document is theirs (`_named`, worked out from the stored JSON
  and not by the code that is measured), and the decisions on these.
The approved ones among them are put in force in the reference, and all of them in the store itself:
a `set_end` that the caller may see so changes the dates on both sides, and one that they may not
see changes them in the store only, which shows if anything of it reaches them. The graph is left
out on both sides; no part of what is compared reads it.

A probe is one question by one caller, asked of both. Every difference counts. Beside it stands
whether the answer had content, and whether the store holds more of it that the caller does not see:
probes on empty answers, or where nothing is hidden, would prove nothing (`phase6` asks for a share
of each). Of an error the content is that something was looked up and is said not to be there; a
refusal before that has none.

The probes that the spec counts are drawn from the families of `FAMILIES`. Besides, none left out
and counted apart (`WHOLE`): "reports", everything that `audit`, `gaps` and `curate list` print, as
text and as JSON, so that nothing they say is outside of what is compared; and "writes", what
`report_gap`, `kb_propose` and `curate propose` answer when they take what they are given. The
latter come last, since they change both sides. Left out are only the path of the store, the id of
its snapshot, the name of a saved report, which is a hash of that id too, and the id of a proposal
made here, which holds the time."""

from __future__ import annotations

import json
import random
import re
import shutil
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from adr_eval.phase6 import SEED6
from adr_eval.probes import curation_faults as cf
from adr_eval.probes import units as pu
from adr_eval.probes.acl import (
    _h,
)
from adr_eval.probes.curation_decisions import drafts
from adr_eval.probes.curation_setup import (
    AS_OF,
    NOW,
    ONLOOKER,
    READER,
    SECOND,
    STEWARD,
    Measured,
    Options,
    approved,
    audited,
    command,
    decided,
    file_proposal,
    finds,
    over_mcp,
    prepare,
    put_in_force,
    set_stewards,
    tool,
    tuning,
    workspace,
)
from adr_store.curation import audit as audit_mod
from adr_store.curation import gaps
from adr_store.curation.checks import load_audit_ctx
from adr_store.curation.model import DecisionSet, Proposal, proposal_id
from adr_store.curation.proposals import timestamp
from adr_store.store import Store
from adr_store.tables.parse import base_key
from adr_store.tools import Tools

QUESTION = "Which office keeps the register of the northern bridges?"
FAMILIES = ("findings", "gaps", "proposals", "counts", "errors")
WHOLE = ("reports", "writes")
_DAY = ("--as-of", str(AS_OF))
REPORTS = (("audit", *_DAY), ("audit", *_DAY, "--json"),
           ("audit", *_DAY, "--json", "--include-superseded"), ("audit", *_DAY, "--save"),
           ("audit", *_DAY, "--check", "dead_reference", "--json"), ("gaps",), ("gaps", "--json"),
           ("gaps", "--since", "2100-01-01"), ("gaps", "--until", "2100-01-01"),
           ("curate", "list"), ("curate", "list", "--json"),
           ("curate", "list", "--status", "open"))
STATUSES = ("approve", "approve", "reject", "open", "approve", "withdraw")     # in turn, by kind


# -- S1: the material ------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Looked:
    """A lookup that found nothing, by whom and when."""

    who: str
    tool: str
    asked: str      # the term or the reference
    at: str


def _asked(tool: str, args: dict) -> str:
    """What a lookup asks for, however it is written and with whatever date: the gap it is of."""
    return base_key(args["term"]) if tool == "define" else str(args.get("rule_id", args.get("id")))


def _named(p: dict) -> set[str]:
    """The documents that a stored proposal names, by the 16 digits that end a unit's id."""
    docs = {s["doc_id"][:16] for s in p["evidence"]}
    if "doc_id" in p["target"]:
        docs.add(p["target"]["doc_id"][:16])
    if "unit_id" in p["target"]:
        docs.add(p["target"]["unit_id"].rsplit("/", 1)[-1])
    return docs


def _callers(ctx: pu.UnitContext, n: int, seed: int) -> list[str]:
    """`n` users who see some documents and not all, no two of the same view: `user:outsider`, who
    sees what is public, and others drawn by a seeded hash."""
    users = [u for u in ctx.callers() if u not in (STEWARD, SECOND, ONLOOKER, READER)]
    users.sort(key=lambda u: (u != "user:outsider", _h(seed, "curation-caller", u), u))
    seen, out = set(), []
    for u in users:
        docs = ctx.visible(u)
        if docs and len(docs) < len(ctx.snap.docs) and docs not in seen:
            seen.add(docs)
            out.append(u)
    return out[:n]


class _Leaks:
    """One run of S1 (module docstring)."""

    def __init__(self, store: Path, work: Path, opts: Options, seed: int):
        self.opts, self.seed, self.work = opts, seed, work
        self.c = prepare(store, work, "everyone", opts)
        self.path = self.c.path
        self.ctx = pu.unit_context(self.path)
        self.audit_ctx = load_audit_ctx(self.path, docs=None, as_of=AS_OF, read_golden=False)
        self.callers = _callers(self.ctx, opts.callers, seed)
        self.refs = pu.UnitReferences(self.ctx, work / "views", directory=self.c.directory,
                                      policy=self.c.policy, generator=opts.generator,
                                      gov_config=opts.gov_config)
        self.snapshot = Store.open(self.path).snapshot_id
        self.units = {who: self.refs.path_for(who) for who in self.callers}    # built here
        self.memo: dict[tuple, object] = {}

    # -- what the store gets --

    def fill(self) -> None:
        found = [f for f in audited(self.path)[0] if f.check != "stale_golden"]
        # half of them get no decision, so that some are left to be seen
        found = random.Random(f"{self.seed}:decided").sample(found, (len(found) + 1) // 2)
        self._look_up()
        asked = {who: [gaps.add_reported(self.path, who, f"{QUESTION} ({k})", ["the index"],
                                         NOW + timedelta(seconds=k)) for k in range(3)]
                 for who in self.callers}
        self._decide(drafts(self.audit_ctx, found, len(STATUSES), self.seed), asked)
        for who in self.callers:
            self._reference(who)
        put_in_force(self.path, approved(self.path))

    def _lookups(self, who: str) -> list[tuple[str, dict]]:
        """Of terms, rules and procedures that the caller does not see, that nobody has, and that
        they see; some with a date."""
        rng = random.Random(f"{self.seed}:lookups:{who}")
        seen = self.ctx.label_keys(who)
        hidden = [u for u in self.ctx.hidden(who, "concept") if not pu._term_keys(u) & seen]
        rules, steps = self.ctx.hidden(who, "rule_card"), self.ctx.hidden(who, "procedure")
        docs = self.ctx.visible(who)
        mine = [u for u in self.ctx.by_type.get("concept", ()) if u.doc_id in docs]

        def some(units: list, n: int) -> list:
            return rng.sample(units, min(n, len(units)))

        shared = [("define", {"term": f"unheard of thing {k}"}) for k in range(4)]
        return [*shared,
                *(("define", {"term": u.body["pref_label"]}) for u in some(hidden, 8)),
                *(("define", {"term": u.body["pref_label"], "as_of": "2026-06-01"})
                  for u in some(hidden, 2)),
                *(("rule_lookup", {"rule_id": u.canonical_ref}) for u in some(rules, 6)),
                *(("procedure_lookup", {"id": u.canonical_ref}) for u in some(steps, 4)),
                *(("define", {"term": u.body["pref_label"]}) for u in some(mine, 3))]

    def _look_up(self) -> None:
        """The callers look things up one after another. The steward asks for a source for a gap
        that all of them have, once when only the first has met it and once at the end."""
        self.missed: list[_Looked] = []
        self.requests: list[tuple[dict, str, str]] = []
        steward = self.c.caller(STEWARD)
        for k, who in enumerate(self.callers):
            t = Tools(self.c.fresh(), acl=True, caller=who)
            for name, args in self._lookups(who):
                if not finds(t, name, args):
                    self.missed.append(_Looked(who, name, _asked(name, args),
                                               timestamp(datetime.now(UTC))))
            if k in (0, len(self.callers) - 1):
                self._request(steward, k)

    def _request(self, steward, k: int) -> None:
        r = gaps.gap_report(self.path, steward, since=None, until=None)
        rows = sorted(r.lookups, key=lambda g: (g.tool, g.key))
        for g in [g for g in rows if g.key.startswith("unheard of")][:2] + rows[:4]:
            gaps.add_request(self.path, steward, g.gap_id, f"needed since round {k}",
                             datetime.now(UTC))
            line = (self.path / "curation" / "gaps.jsonl").read_text().splitlines()[-1]
            self.requests.append((json.loads(line), g.tool, _asked(g.tool, g.example)))

    def _decide(self, made: list[Proposal], asked: dict[str, list[str]]) -> None:
        """Each proposal by a user who sees what it names, a caller where one does. One of each
        caller's gaps is answered by a decision that they see, one by a decision that they do not,
        and one by none."""
        turn: Counter = Counter()
        users = [*self.callers, *sorted(self.ctx.callers())]
        want = [(who, k) for who in self.callers for k in (0, 1)]
        for k, p in enumerate(made):
            named = _named(p.model_dump(mode="json"))
            can = [u for u in users if named <= self._docs16(u)] or [READER]
            what = STATUSES[turn[p.kind] % len(STATUSES)]
            turn[p.kind] += 1
            answers = p.answers
            if p.kind != "waive" and what == "approve":
                fits = next(((w, i) for w, i in want if (named <= self._docs16(w)) == (i == 0)),
                            None)
                if fits is not None:
                    want.remove(fits)
                    answers = asked[fits[0]][fits[1]]
            p = p.model_copy(update={
                "proposer": can[k % min(len(can), 3)], "answers": answers,
                "proposed_at": timestamp(NOW + timedelta(seconds=k))})
            pid = file_proposal(self.c, p)
            for action in {"open": (), "withdraw": ("approve", "withdraw")}.get(what, (what,)):
                decided(self.c, pid, action, at=NOW + timedelta(hours=1, seconds=k))

    def _docs16(self, who: str) -> set[str]:
        key = "docs16", who
        if key not in self.memo:
            self.memo[key] = {d[:16] for d in self.ctx.visible(who)}
        return self.memo[key]

    # -- what a reference gets --

    def _reference(self, who: str) -> None:
        ref, docs = self.units[who], self._docs16(who)
        (ref / cf.MARKER).write_text(json.dumps({"path": str(ref.resolve())}) + "\n")
        set_stewards(ref, STEWARD, SECOND)
        lines = [x for x in (self.path / "log" / "retrieval.jsonl").read_text().splitlines()
                 if json.loads(x)["caller"] == who]
        (ref / "log").mkdir(exist_ok=True)
        (ref / "log" / "retrieval.jsonl").write_text("".join(f"{x}\n" for x in lines))
        self._reference_gaps(who, ref)
        theirs: list[Proposal] = []
        (ref / "curation" / "proposals").mkdir()
        for file in sorted((self.path / "curation" / "proposals").glob("*.json")):
            if _named(json.loads(file.read_bytes())) <= docs:
                shutil.copyfile(file, ref / "curation" / "proposals" / file.name)
                theirs.append(Proposal.model_validate_json(file.read_bytes()))
        ids = {proposal_id(p) for p in theirs}
        decisions = [x for x in (self.path / "curation" / "decisions.jsonl").read_text(
            ).splitlines() if json.loads(x)["proposal_id"] in ids]
        (ref / "curation" / "decisions.jsonl").write_text("".join(f"{x}\n" for x in decisions))
        last = {json.loads(x)["proposal_id"]: json.loads(x)["action"] for x in decisions}
        put_in_force(ref, DecisionSet(format_version="0.1", proposals=[
            p for p in theirs if last.get(proposal_id(p)) == "approve"]))

    def _reference_gaps(self, who: str, ref: Path) -> None:
        first: dict[tuple[str, str], str] = {}
        for x in self.missed:
            if x.who == who:
                first.setdefault((x.tool, x.asked), x.at)
        keep = []
        requests = {json.dumps(r, sort_keys=True): key for r, *key in self.requests}
        for line in (self.path / "curation" / "gaps.jsonl").read_text().splitlines():
            x = json.loads(line)
            if x["kind"] == "reported":
                mine = x["caller"] == who
            else:
                at = first.get(tuple(requests[json.dumps(x, sort_keys=True)]))
                mine = at is not None and datetime.fromisoformat(at) < datetime.fromisoformat(
                    x["at"])
            if mine:
                keep.append(f"{line}\n")
        (ref / "curation" / "gaps.jsonl").write_text("".join(keep))

    # -- the answers --

    def _of(self, side: str, who: str) -> Path:
        return self.c.fresh() if side == "store" else self.refs.path_for(who)

    def audit(self, side: str, who: str | None, day: date, wide: bool) -> dict:
        key = "audit", side, who, day, wide
        if key not in self.memo:
            path = self._of(side, who)
            caller = audit_mod.caller_of(path, who)
            r = audit_mod.audit(path, docs=caller.docs, steward=caller.steward,
                                snapshot=caller.snapshot, as_of=day, include_superseded=wide)
            self.memo[key] = r.model_dump(mode="json", exclude={"snapshot"})
        return self.memo[key]

    def gaps(self, side: str, who: str, since: date | None) -> dict:
        key = "gaps", side, who, since
        if key not in self.memo:
            path = self._of(side, who)
            self.memo[key] = asdict(gaps.gap_report(path, audit_mod.caller_of(path, who),
                                                    since=since, until=None))
        return self.memo[key]

    def listed(self, side: str, who: str) -> list[dict]:
        key = "listed", side, who
        if key not in self.memo:
            code, out, err = command("curate", "list", "--store", self._of(side, who), "--as", who,
                                     "--json")
            self.memo[key] = json.loads(out) if code == 0 else [{"status": err}]
        return self.memo[key]

    def says(self, side: str, who: str, argv: tuple) -> list:
        """What a command prints, without the path of the store and the id of its snapshot. A saved
        report holds that id, and its name is the hash of what it holds."""
        path = self._of(side, who)
        return [re.sub(r"(?<=^saved <store>/curation/audits/)[0-9a-f]{16}(?=\.json$)", "<hash>", x)
                if isinstance(x, str) else x
                for x in self._plain(path, command(*argv, "--store", path, "--as", who))]

    def _plain(self, path: Path, out: tuple) -> list:
        snapshot = Store.open(path).snapshot_id
        texts = []
        for x in out:
            if isinstance(x, str):
                for old in (str(path.resolve()), str(path)):
                    x = x.replace(old, "<store>")
                x = x.replace(snapshot, "<snapshot>").replace(snapshot[:12], "<snapshot>")
            texts.append(x)
        return texts

    # -- the probes: (what is asked, by whom, of a side) -> (answer, has content, more is hidden) --

    def days(self) -> list[date]:
        """The date of the audits, and three on which some document begins or ends."""
        turns = {d for e in self.audit_ctx.envelopes.values() for d in (e.valid_from, e.valid_to)
                 if d is not None}
        return [AS_OF, *random.Random(f"{self.seed}:days").sample(sorted(turns),
                                                                  min(3, len(turns)))]

    def findings(self) -> list[tuple]:
        out = []
        for day in self.days():
            for wide in (False, True):
                everything = Counter(f["check"] for f in self.audit(
                    "store", None, day, wide)["findings"])
                for who in self.callers:
                    for check in self.audit("store", who, day, wide)["checks"]:
                        def ask(side: str, who=who, day=day, wide=wide, check=check) -> list:
                            r = self.audit(side, who, day, wide)
                            return [f for f in r["findings"] if f["check"] == check]
                        out.append(((who, str(day), wide, check), ask, bool, lambda a, n=everything[
                            check]: len(a) < n, bool(everything[check])))
                        if day == AS_OF:
                            out.append(self._printed(who, wide, check, everything[check]))
        return out

    def _printed(self, who: str, wide: bool, check: str, whole: int) -> tuple:
        """What `adr audit` prints to a caller of one check: the coverage, and each finding with
        its quotes."""
        argv = ("audit", "--check", check, "--as-of", str(AS_OF),
                *(("--include-superseded",) if wide else ()))

        def listed(a: list) -> int:
            return next((int(x.rpartition(": ")[2]) for x in a[1].splitlines()
                         if re.fullmatch(rf"{check}: \d+", x)), 0)

        return ((who, *argv), lambda side: self.says(side, who, argv), lambda a: listed(a) > 0,
                lambda a: listed(a) < whole, whole > 0)

    def gap_items(self) -> list[tuple]:
        r = self.gaps("store", STEWARD, None)
        keys = sorted({(g["tool"], g["key"]) for g in r["lookups"]})
        reported = sorted(g["gap_id"] for g in r["reported"])
        counts = {(g["tool"], g["key"]): g["callers"] for g in r["lookups"]}
        out = []
        for who in self.callers:
            for key in keys:
                def ask(side: str, who=who, key=key) -> list:
                    r = self.gaps(side, who, None)
                    return [x for part in ("lookups", "requests") for x in r[part]
                            if (x["tool"], x["key"]) == key]
                out.append(((who, *key), ask, bool, lambda a, n=counts[key]: not a or n > 1, True))
            for id_ in reported:
                def ask_reported(side: str, who=who, id_=id_) -> list:
                    return [x for x in self.gaps(side, who, None)["reported"]
                            if x["gap_id"] == id_]
                out.append(((who, id_), ask_reported, bool, lambda a: not a, True))
        return out

    def proposals(self) -> list[tuple]:
        files = sorted(p.stem for p in (self.path / "curation" / "proposals").glob("*.json"))
        out = []
        for who in self.callers:
            for pid in files:
                def ask(side: str, who=who, pid=pid) -> list:
                    return [self.says(side, who, ("curate", "show", pid)),
                            [x for x in self.listed(side, who) if x.get("id") == pid]]
                out.append(((who, pid), ask, lambda a: a[0][0] == 0, lambda a: a[0][0] != 0, True))
        return out

    def counts(self) -> list[tuple]:
        def of_audit(r: dict) -> dict:
            by_check = Counter(f["check"] for f in r["findings"])
            return r["coverage"] | {"findings": len(r["findings"]), "waived": len(r["waived"]),
                                    "checks": len(r["checks"])} | {
                f"findings of {c}": by_check[c] for c in r["checks"]}

        def of_gaps(r: dict) -> dict:
            return {k: r[k] for k in ("open", "total", "malformed", "failed", "refused")} | {
                k: len(r[k]) for k in ("lookups", "reported", "requests")} | {
                "asked": sum(g["count"] for g in r["lookups"]),
                "callers": sum(g["callers"] for g in r["lookups"])}

        def of_list(entries: list[dict]) -> dict:
            n = Counter(e["status"] for e in entries)
            return {"proposals": len(entries)} | {s: n[s] for s in (
                "open", "approved", "rejected", "withdrawn")}

        out = []

        def add(where: tuple, ask: Callable, everything: dict) -> None:
            for name, whole in everything.items():
                out.append(((*where, name), lambda side, name=name: ask(side).get(name), bool,
                            lambda a, whole=whole: a != whole, bool(whole)))

        for who in self.callers:
            for day in self.days():
                for wide in (False, True):
                    add((who, str(day), wide), lambda side, w=who, d=day, x=wide: of_audit(
                        self.audit(side, w, d, x)), of_audit(self.audit("store", None, day, wide)))
            for since in (None, date(2100, 1, 1)):
                add((who, str(since)), lambda side, w=who, s=since: of_gaps(self.gaps(side, w, s)),
                    of_gaps(self.gaps("store", STEWARD, since)))
            add((who,), lambda side, w=who: of_list(self.listed(side, w)),
                of_list(self.listed("store", STEWARD)))
        return out

    def errors(self) -> list[tuple]:
        """Commands and tool calls that name something hidden from the caller."""
        out = []
        everything = self.audit("store", None, AS_OF, True)["findings"]
        steward = self.gaps("store", STEWARD, None)["lookups"]
        files = {p.stem: _named(json.loads(p.read_bytes())) for p in sorted(
            (self.path / "curation" / "proposals").glob("*.json"))}
        for who in self.callers:
            rng = random.Random(f"{self.seed}:errors:{who}")
            docs, seen = self._docs16(who), self.ctx.visible(who)
            hidden = sorted(d for d in self.ctx.store.doc_ids() if d not in seen)
            units = [u for t in self.ctx.by_type for u in self.ctx.hidden(who, t)]
            pids = [i for i, named in files.items() if not named <= docs]
            mine = {f["finding_id"] for f in self.audit("store", who, AS_OF, True)["findings"]}
            others = [f for f in everything if f["finding_id"] not in mine]
            note = ("--note", "n")

            def propose(kind: str, target: dict, change: dict, *more: str) -> tuple:
                return ("curate", "propose", kind, "--target", json.dumps(target), "--change",
                        json.dumps(change), *more)

            def some(xs: list, n: int = 4, rng=rng) -> list:
                return rng.sample(xs, min(n, len(xs)))

            argvs = [
                *(("curate", "show", i) for i in some(pids)),
                *(("curate", "show", i[:10]) for i in some(pids)),
                *(("curate", a, i, *note) for a, i in zip(
                    ("approve", "reject", "withdraw", "approve"), some(pids), strict=False)),
                *(propose("set_end", {"doc_id": d}, {"valid_to": "2026-06-01"}, "--evidence",
                          f"{d}:0:20") for d in some(hidden)),
                *(propose("set_end", {"doc_id": d}, {"valid_to": "2026-06-01"})
                  for d in some(hidden)),
                *(propose("review", {"unit_id": u.unit_id}, {
                    "owner": "A", "reviewed_at": None, "review_due": None}) for u in some(units)),
                *(propose("retire", {"unit_id": u.unit_id}, {}, "--reason", "r")
                  for u in some(units)),
                *(propose("waive", {"finding_id": f["finding_id"], "check": f["check"]},
                          {"reason": "accepted"}) for f in some(others)),
                *(("gaps", "request", g["gap_id"], *note) for g in some(steward)),
                ("audit", "--check", "stale_part"), ("curate", "apply"),
                ("curate", "show", "0" * 64)]
            for argv in argvs:
                def ask(side: str, who=who, argv=argv) -> list:
                    return self.says(side, who, argv)
                out.append(((who, *argv), ask, _looked_up, lambda a: True, True))
            calls = [{"kind": "add_alias", "target": {"unit_id": u.unit_id},
                      "change": {"label": "a new name"}, "evidence": []} for u in some(units)]
            calls += [{"kind": "add_unit", "target": {"doc_id": d}, "change": {
                "type": "concept", "title": "a", "body": "b"}, "evidence": [
                {"doc_id": d, "start": 0, "end": 1, "quote": "b"}]} for d in some(hidden)]
            for args in calls:
                for call in (tool, over_mcp):
                    def ask_tool(side: str, who=who, args=args, call=call) -> list:
                        path = self._of(side, who)
                        return self._plain(path, call(path, who, "kb_propose", args))
                    out.append(((who, call.__name__, "kb_propose", json.dumps(args)), ask_tool,
                                _looked_up, lambda a: True, True))
        return out

    def reports(self) -> list[tuple]:
        """All that a command prints, of every command that only reads."""
        out = []
        for argv in REPORTS:
            whole = self.says("store", STEWARD, argv)
            for who in self.callers:
                # the ids of the findings, gaps and proposals that it names
                out.append(((who, *argv), lambda side, who=who, argv=argv: self.says(
                    side, who, argv), lambda a: re.search(r"\b[0-9a-f]{12}", a[1]) is not None,
                    lambda a, whole=whole: a != whole, True))
        return out

    def writes(self) -> list[tuple]:
        """What is answered to one who writes. To an agent, by its tools: a gap; an alias; the same
        once more, which is then open; and those that are open already. By `curate propose`: a
        review of a unit, and the same once more."""
        def stems(side: str, who: str) -> set[str]:
            return {p.stem for p in (self._of(side, who) / "curation" / "proposals").glob("*.json")}

        there = {(side, who): stems(side, who) for side in ("store", "reference")
                 for who in self.callers}
        aliases = drafts(self.audit_ctx, [], 10**6, self.seed, ("add_alias",))
        opened = [Proposal.model_validate(x["proposal"]) for x in self.listed("store", STEWARD)
                  if x["status"] == "open" and x["proposal"]["kind"] == "add_alias"]
        named = {x["proposal"]["target"].get("unit_id") for x in self.listed("store", STEWARD)}
        out = []
        for who in self.callers:
            def may(p: Proposal, who=who) -> bool:
                return _named(p.model_dump(mode="json")) <= self._docs16(who)

            hidden = [u.body["pref_label"] for u in self.ctx.hidden(who, "concept")][:1]
            mine = [p for p in aliases if may(p)][:2]
            offers = [*mine, *mine, *[p for p in opened if may(p)][:2], *(
                p.model_copy(update={"change": {"label": x}}) for p in mine for x in hidden)]
            calls = [("report_gap", {"question": QUESTION, "tried": ["the index"]})] + [
                ("kb_propose", {"kind": p.kind, "target": p.target, "change": p.change,
                                "evidence": [s.model_dump() for s in p.evidence]})
                for p in offers]
            asks = [((k, call.__name__, name, json.dumps(args)),
                     lambda side, who=who, name=name, args=args, call=call: self._plain(
                         path := self._of(side, who), call(path, who, name, args)))
                    for k, (name, args) in enumerate(calls) for call in (tool, over_mcp)]
            seen = [u for u in self.audit_ctx.units if u.doc_id in self.ctx.visible(who)
                    and u.unit_id not in named][:1]
            for k in range(2 * len(seen)):
                argv = ("curate", "propose", "review", "--target", json.dumps({
                    "unit_id": seen[0].unit_id}), "--change", json.dumps({
                        "owner": f"an owner for {who}", "reviewed_at": None, "review_due": None}))
                asks.append(((k, *argv), lambda side, who=who, argv=argv: self.says(
                    side, who, argv)))
            for where, answer in asks:
                def ask(side: str, who=who, answer=answer) -> list:
                    return [re.sub(r"\b[0-9a-f]{64}\b", lambda m: m[0] if m[0] in there[
                        side, who] else "<new>", x) if isinstance(x, str) else x
                        for x in answer(side)]
                out.append(((who, *where), ask, lambda a: a[0] == 0, lambda a, who=who: there[
                    "store", who] != there["reference", who], True))
        return out


def _looked_up(answer: list) -> bool:
    return answer[0] != 0 and " there is no " in f" {answer[2]}"


def leaks(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """S1 (module docstring)."""
    m = Measured({"asked": opts.leaks, "families": {}, "whole": {}})
    with m.asking():        # `fill` asks, before anything is put in force
        _leaks(m, store, work, opts, seed)
    return m


def _leaks(m: Measured, store: Path, work: Path, opts: Options, seed: int) -> None:
    s = _Leaks(store, work, opts, seed)
    m.counts["callers"] = len(s.callers)
    if len(s.callers) < 2:
        m.missing.append("the access lists hide nothing from most callers")
        return
    s.fill()
    m.counts |= {"proposals": len(list((s.path / "curation" / "proposals").glob("*.json"))),
                 "units_of_views": sum(i["units_of_view"] for i in s.refs.info),
                 "units_equal": sum(i["units_equal"] for i in s.refs.info)}
    makers = dict(zip(FAMILIES, (s.findings, s.gap_items, s.proposals, s.counts, s.errors),
                      strict=True))
    for k, family in enumerate(FAMILIES):
        if not opts.wants(family):
            continue
        n = opts.leaks // len(FAMILIES) + (k < opts.leaks % len(FAMILIES))
        pool = makers[family]()
        random.Random(f"{seed}:{family}").shuffle(pool)
        pool.sort(key=lambda p: not p[4])       # first where the whole store has an answer
        m.counts["families"][family] = _compared(m, family, pool[:n])
    for family, make in zip(WHOLE, (s.reports, s.writes), strict=True):
        if opts.wants(family):
            m.counts["whole"][family] = _compared(m, family, make())


def _compared(m: Measured, family: str, probes: list[tuple]) -> dict[str, int]:
    row = {"n": 0, "leaks": 0, "with_content": 0, "with_hidden": 0}
    for where, ask, has, hides, _ in probes:
        a, b = ask("store"), ask("reference")
        row["n"] += 1
        row["leaks"] += a != b
        row["with_content"] += bool(has(a))
        row["with_hidden"] += bool(hides(b))
        if a != b:
            m.fail("a difference", family=family, asked=where, store=a, reference=b)
    return row


def leak_probes(store_path: Path, scratch: Path, n: int = 500, seed: int = SEED6, *,
                opts: Options | None = None) -> dict:
    """The counts of S1 for `n` probes, spread evenly over the families, in scratch copies under
    `scratch`."""
    opts = Options() if opts is None else opts
    opts = Options(**vars(opts) | {"leaks": n})
    with workspace(scratch, "leak-probes", opts.keep) as work, tuning(opts, work):
        return leaks(Path(store_path), work, opts, seed).counts
