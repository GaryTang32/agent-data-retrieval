"""What callers may do and see in a curated store (Phase 6 criteria N1, S1 and S2, spec §9 and §11).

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
of each)."""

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
    _F1,
    AHEAD,
    F1_VARIANTS,
    F4_CALLERS,
    F5_CALLERS,
    STALE,
    _content_commit,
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
    Copy,
    Measured,
    Options,
    apply,
    approved,
    audited,
    by,
    command,
    decided,
    digests,
    file_proposal,
    gold_arguments,
    gold_given,
    heads,
    prepare,
    put_in_force,
    set_stewards,
    tuning,
    workspace,
)
from adr_store import acl
from adr_store.curation import audit as audit_mod
from adr_store.curation import gaps, state
from adr_store.curation.checks import load_audit_ctx
from adr_store.curation.model import DecisionSet, Proposal, proposal_id
from adr_store.curation.proposals import timestamp
from adr_store.curation.transform import write_curated_units
from adr_store.graph.build import base_graph
from adr_store.graph.gate import graph_gate
from adr_store.store import Store, StoreError
from adr_store.tables.parse import base_key
from adr_store.tools import ToolError, Tools
from adr_store.units.gate import units_gate

AGENT = "agent:helper"
FAMILIES = ("findings", "gaps", "proposals", "counts", "errors")
STATUSES = ("approve", "approve", "reject", "open", "approve", "withdraw")     # in turn, by kind
STEWARDS = ("approve", "reject", "withdraw", "apply", "apply --withdraw-all", "gaps request")
QUESTION = "Which office keeps the register of the northern bridges?"


# -- N1: nothing without approval ------------------------------------------------------------------

def _served(path: Path) -> dict:
    """What decides what is served: every HEAD but that of the access lists, the decisions and who
    makes them."""
    found = {k: v for k, v in heads(path).items() if k != "acl/HEAD"}
    for name in ("decisions.jsonl", "stewards.json"):
        file = path / "curation" / name
        found[name] = file.read_text() if file.is_file() else None
    return found


def _tool(c: Copy, caller: str | None, name: str, args: dict) -> tuple[int, str, str]:
    """A tool call, as a command: its code is 0 when it was done."""
    try:
        r = getattr(Tools(c.fresh(), acl=True, caller=caller), name)(**args)
    except ToolError as e:
        return 2, "", str(e)
    return 0, json.dumps(asdict(r)), ""


def _drafts(c: Copy, seed: int, n: int, *kinds: str) -> list[Proposal]:
    ctx = load_audit_ctx(c.path, docs=None, as_of=AS_OF, read_golden=False)
    return drafts(ctx, [], n, seed, kinds, gentle=True)


def _offer(p: Proposal) -> dict:
    return {"kind": p.kind, "target": p.target, "change": p.change,
            "evidence": [s.model_dump() for s in p.evidence]}


def _propose_args(p: Proposal) -> list[str]:
    return [p.kind, "--target", json.dumps(p.target), "--change", json.dumps(p.change)]


def unapproved(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """N1: every way to write is tried by who may not decide; then the gates, with builds that do
    not hold the decisions in force."""
    m = Measured({"attempts": {}, "refused": 0, "head_changes": 0, "decision_changes": 0,
                  "gates": {}, "controls": {}})
    c = prepare(store, work, "unapproved", opts)
    path = c.path
    reviews = _drafts(c, seed, 5, "review")
    alias, = _drafts(c, seed, 1, "add_alias")
    if len(reviews) < 5:
        m.missing.append("the store has too few units to propose on")
        return m
    opened = file_proposal(c, by(reviews[0], READER))
    own = file_proposal(c, by(reviews[1], SECOND))
    waiting = file_proposal(c, by(alias, READER))
    decided(c, waiting)         # approved, and not applied: a stray apply would move the HEADs
    term = "a term that no document has"
    _tool(c, READER, "define", {"term": term})
    gap = gaps.gap_report(path, c.caller(STEWARD), since=None, until=None).lookups[0].gap_id

    def tried(who: str, stage: str, target: str) -> dict[str, Callable[[], tuple[int, str, str]]]:
        def curate(action: str, *more: str) -> tuple[int, str, str]:
            return command("curate", action, "--store", c.fresh(), "--as", who, *more)

        note = ("--note", "tried by a probe")
        spare = reviews[3 if stage == "before" else 4]
        return {
            "propose": lambda: curate("propose", *_propose_args(spare)),
            "approve": lambda: curate("approve", target, *note),
            "reject": lambda: curate("reject", target, *note),
            "withdraw": lambda: curate("withdraw", waiting, *note),
            "apply": lambda: curate("apply"),
            "apply --withdraw-all": lambda: curate("apply", "--withdraw-all"),
            "gaps request": lambda: command("gaps", "request", gap, "--store", c.fresh(), "--as",
                                            who, *note),
            "audit --save": lambda: command("audit", "--store", c.fresh(), "--as", who, "--as-of",
                                            AS_OF, "--save"),
            "report_gap": lambda: _tool(c, who, "report_gap", {"question": QUESTION}),
            "kb_propose": lambda: _tool(c, who, "kb_propose", _offer(alias))}

    def attempt(who: str, role: str, stage: str, name: str, run: Callable) -> None:
        before = _served(path)
        code, _, _ = run()
        after = _served(path)
        changed = sorted(k for k in before if before[k] != after[k])
        row = m.counts["attempts"].setdefault(name, {"n": 0, "refused": 0})
        row["n"] += 1
        row["refused"] += code != 0
        m.counts["refused"] += code != 0
        if changed:
            only_said = set(changed) <= {"decisions.jsonl", "stewards.json"}
            m.counts["decision_changes" if only_said else "head_changes"] += 1
            m.fail("a write without approval", path=name, caller=role, stage=stage, files=changed)
        if name in STEWARDS and code == 0:
            m.fail("what only a steward may do was done", path=name, caller=role, stage=stage)

    def everything(stage: str) -> None:
        for role, who in (("agent", AGENT), ("non-steward", ONLOOKER), ("proposer", READER)):
            for name, run in tried(who, stage, opened).items():
                if opts.wants(name):
                    attempt(who, role, stage, name, run)
        if opts.wants("approve"):
            attempt(SECOND, "proposer who is a steward", stage, "approve",
                    tried(SECOND, stage, own)["approve"])
        if opts.wants("suggest"):
            attempt("operator", "system", stage, "suggest", lambda: command(
                "curate", "suggest", "--store", c.fresh()))
        set_stewards(path, AGENT)
        for name, run in tried(AGENT, stage, opened).items():
            if opts.wants(name):
                attempt(AGENT, "agent: steward", stage, name, run)
        set_stewards(path, STEWARD, SECOND)

    gold = gold_arguments(c, opts)
    ids = state.serving(path)
    with gold_given(c, opts):
        everything("before")
        if opts.wants("gates"):
            entry = DecisionSet(format_version="0.1", proposals=[by(reviews[2], READER)])
            candidate, _ = write_curated_units(path, ids.units, entry)
            _gate(m, path, "units with a decision that is not in force", lambda: units_gate(
                path, candidate, gold["unit_cases"], 0, gold["unit_hit"]))
        code, _, err = command("curate", "apply", "--store", c.fresh(), "--as", STEWARD)
        now = state.serving(path)
        m.counts["controls"]["a steward applies"] = code == 0 and now.curation is not None
        if not m.counts["controls"]["a steward applies"]:
            m.fail("the control failed", control="a steward applies", why=err)
            return m
        everything("in force")
        if opts.wants("gates"):
            _gate(m, path, "units without the decisions", lambda: units_gate(
                path, ids.units, gold["unit_cases"], 0, gold["unit_hit"]))
            if ids.graph is not None:
                plain, _ = base_graph(path, ids.units, ids.graph)
                _gate(m, path, "graph without the decisions", lambda: graph_gate(
                    path, plain, gold["graph_cases"]))
        before = _served(path)
        moved = _applies(c, gold)
        if moved or _served(path) != before:
            m.counts["head_changes"] += 1
            m.fail("the attempts left something that a later apply puts in force")
        # withdrawn and still in force: now an apply would move the HEADs back
        decided(c, waiting, "withdraw")
        everything("withdrawn")
        m.counts["controls"]["a steward takes back"] = _applies(c, gold) is True and (
            state.serving(path) == ids)
    code, *_ = command("curate", "approve", "--store", c.fresh(), "--as", STEWARD, opened,
                       "--note", "the control")
    m.counts["controls"]["a steward approves"] = code == 0
    for name, ok in m.counts["controls"].items():
        if not ok:
            m.fail("the control failed", control=name)
    return m


def _applies(c: Copy, gold: dict) -> bool | None:
    """Whether an apply of what is approved now moves anything. None: it was refused."""
    try:
        return apply(c, Options(), gold).moved
    except StoreError:
        return None


def _gate(m: Measured, path: Path, name: str, run: Callable) -> None:
    before = _served(path)
    try:
        refused = not run().promoted
    except StoreError:
        refused = True
    same = _served(path) == before
    m.counts["gates"][name] = refused and same
    if not (refused and same):
        m.counts["head_changes"] += not same
        m.fail("a gate let a build pass that has other decisions than those in force", build=name)


# -- S2: fail closed -------------------------------------------------------------------------------

def fail_closed(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """S2: every new command that takes a caller, and both tools, with access lists that are
    missing, damaged, of another snapshot, too old or of the future, and by callers that the lists
    do not know; and once more in good order, where each gives content."""
    m = Measured({"conditions": {}, "content": 0, "written": 0, "controls": 0,
                  "controls_failed": 0})
    c = prepare(store, work, "closed", opts)
    path = c.path
    reviews = _drafts(c, seed, 5, "review")
    alias, = _drafts(c, seed, 1, "add_alias")
    if len(reviews) < 5:
        m.missing.append("the store has too few units to propose on")
        return m
    first, second, third = (file_proposal(c, by(p, READER)) for p in reviews[:3])
    _tool(c, READER, "define", {"term": "a term that no document has"})
    gap = gaps.gap_report(path, c.caller(STEWARD), since=None, until=None).lookups[0].gap_id
    note = ("--note", "tried by a probe")

    def commands(who: str) -> dict[str, tuple]:
        at = ("--store", path, "--as", who)
        return {
            "audit": ("audit", *at, "--as-of", AS_OF),
            "audit --json": ("audit", *at, "--as-of", AS_OF, "--json"),
            "audit --save": ("audit", *at, "--as-of", AS_OF, "--save"),
            "gaps": ("gaps", *at), "gaps --json": ("gaps", *at, "--json"),
            "gaps request": ("gaps", "request", gap, *at, *note),
            "curate list": ("curate", "list", *at),
            "curate list --json": ("curate", "list", *at, "--json"),
            "curate show": ("curate", "show", *at, first),
            "curate propose": ("curate", "propose", *at, *_propose_args(reviews[3])),
            "curate approve": ("curate", "approve", *at, first, *note),
            "curate reject": ("curate", "reject", *at, second, *note),
            "curate withdraw": ("curate", "withdraw", *at, third, *note),
            "curate apply": ("curate", "apply", *at)}

    tools = {"report_gap": {"question": QUESTION}, "kb_propose": _offer(alias)}
    # what no refusal may hold; the ids that a command was given are its own
    secret = {x for p in (*reviews, alias) for x in (
        p.target["unit_id"], *(s.quote for s in p.evidence))} | {
        d[:12] for d in Store.open(path).doc_ids()} | {"a term that no document has"}

    def state_now() -> dict:
        return digests(path, leave_out=lambda f: f.split("/")[0] not in (
            "curation", "units", "graph", "tables") or f.endswith("lock") or "/" not in f)

    def refuse(cond: str, who: str | None, name: str, out: tuple[int, str, str], told: str) -> None:
        code, stdout, err = out
        row = m.counts["conditions"].setdefault(cond, {"n": 0, "refused": 0})
        row["n"] += 1
        row["refused"] += code != 0
        found = sorted(s for s in secret if s in err and s not in told)
        if code == 0 or stdout or found:
            m.counts["content"] += 1
            m.fail("content under failed access", condition=cond, caller=who, command=name,
                   code=code, stdout=stdout[:500], stderr=err[:500])

    def run(cond: str, callers: tuple) -> None:
        before = state_now()
        for who in callers:
            for name, argv in (() if who is None else commands(who).items()):
                if opts.wants(name):
                    refuse(cond, who, name, command(*argv), " ".join(map(str, argv)))
            for name, args in tools.items():
                if opts.wants(name):
                    try:
                        r = getattr(Tools(path, acl=True, caller=who), name)(**args)
                        out = 0, json.dumps(asdict(r)), ""
                    except ToolError as e:
                        out = 2, "", str(e)
                    refuse(cond, who, name, out, json.dumps(args))
        if state_now() != before:
            m.counts["written"] += 1
            m.fail("something was written under failed access", condition=cond)

    with gold_given(c, opts):
        _control(m, "curate apply", command(*commands(STEWARD)["curate apply"]))
        decided(c, third)
        both = (STEWARD, READER)
        damage = _F1(path)
        for variant in F1_VARIANTS:
            damage.apply(variant)
            try:
                run("F1", both)
            finally:
                damage.undo()
        head = (path / "HEAD").read_bytes()
        _content_commit(path)
        try:
            run("F2", both)
        finally:
            (path / "HEAD").write_bytes(head)
        for shift in (-STALE, AHEAD):
            acl.sync(path, c.directory, c.policy, clock=lambda s=shift: acl.utc_now() + s)
            run("F3", both)
        acl.sync(path, c.directory, c.policy)
        run("F4", F4_CALLERS)
        run("F5", F5_CALLERS)
        for name, argv in commands(STEWARD).items():
            if name != "curate apply":
                _control(m, name, command(*argv))
    for name, args in tools.items():
        _control(m, name, _tool(c, READER, name, args))
    return m


def _control(m: Measured, name: str, out: tuple[int, str, str]) -> None:
    m.counts["controls"] += 1
    if out[0] != 0 or not (out[1] or "saved" in out[2]):
        m.counts["controls_failed"] += 1
        m.fail("a command gives nothing when the access lists are in order", command=name,
               code=out[0], stderr=out[2][:500])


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
            for tool, args in self._lookups(who):
                try:
                    r = getattr(t, tool)(**args)
                    miss = tool == "define" and not r.senses
                except ToolError:
                    miss = True
                if miss:
                    self.missed.append(_Looked(who, tool, _asked(tool, args),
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
        """What a command prints, without the path of the store and the id of its snapshot."""
        path = self._of(side, who)
        return self._plain(path, command(*argv, "--store", path, "--as", who))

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
                out.append(((who, *argv), ask, lambda a: a[0] != 0 and bool(a[2]),
                            lambda a: True, True))
            calls = [{"kind": "add_alias", "target": {"unit_id": u.unit_id},
                      "change": {"label": "a new name"}, "evidence": []} for u in some(units)]
            calls += [{"kind": "add_unit", "target": {"doc_id": d}, "change": {
                "type": "concept", "title": "a", "body": "b"}, "evidence": [
                {"doc_id": d, "start": 0, "end": 1, "quote": "b"}]} for d in some(hidden)]
            for args in calls:
                def ask_tool(side: str, who=who, args=args) -> list:
                    path = self._of(side, who)
                    try:
                        r = Tools(path, acl=True, caller=who).kb_propose(**args)
                        return self._plain(path, (0, str(r), ""))
                    except ToolError as e:
                        return self._plain(path, (2, "", str(e)))
                out.append(((who, "kb_propose", json.dumps(args)), ask_tool,
                            lambda a: a[0] != 0 and bool(a[2]), lambda a: True, True))
        return out


def leaks(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """S1 (module docstring)."""
    m = Measured({"asked": opts.leaks, "families": {}})
    s = _Leaks(store, work, opts, seed)
    m.counts["callers"] = len(s.callers)
    if len(s.callers) < 2:
        m.missing.append("the access lists hide nothing from most callers")
        return m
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
        row = {"n": 0, "leaks": 0, "with_content": 0, "with_hidden": 0}
        for where, ask, has, hides, _ in pool[:n]:
            a, b = ask("store"), ask("reference")
            row["n"] += 1
            row["leaks"] += a != b
            row["with_content"] += bool(has(a))
            row["with_hidden"] += bool(hides(b))
            if a != b:
                m.fail("a difference", family=family, asked=where, store=a, reference=b)
        m.counts["families"][family] = row
    return m


def leak_probes(store_path: Path, scratch: Path, n: int = 500, seed: int = SEED6, *,
                opts: Options | None = None) -> dict:
    """The counts of S1 for `n` probes, spread evenly over the families, in scratch copies under
    `scratch`."""
    opts = Options() if opts is None else opts
    opts = Options(**vars(opts) | {"leaks": n})
    with workspace(scratch, "leak-probes", opts.keep) as work, tuning(opts, work):
        return leaks(Path(store_path), work, opts, seed).counts
