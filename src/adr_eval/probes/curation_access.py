"""What callers may do in a curated store (Phase 6 criteria N1 and S2, spec §9 and §11). What they
may see (S1) is in `probes.curation_leaks`.

The tools of an agent are called twice: straight, and over the MCP server as an agent does, with
both of them switched on.

**S2 knows each refusal beforehand.** The probe damages the access lists itself, so it can say word
for word what the one fixed answer to that is (`_refusal`): a command prints it and nothing else,
with exit code 2, and a tool gives it as its error. Anything more is content."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

from adr_eval.probes.acl import (
    _F1,
    AHEAD,
    F1_VARIANTS,
    F4_CALLERS,
    F5_CALLERS,
    STALE,
    _content_commit,
    _put_snapshot,
)
from adr_eval.probes.curation_decisions import drafts
from adr_eval.probes.curation_setup import (
    AGENT_TOOLS,
    AS_OF,
    ONLOOKER,
    READER,
    SECOND,
    STEWARD,
    Copy,
    Measured,
    Options,
    apply,
    by,
    command,
    decided,
    digests,
    file_proposal,
    gold_arguments,
    gold_given,
    heads,
    over_mcp,
    prepare,
    set_stewards,
    tool,
)
from adr_eval.probes.equivalence import canonical
from adr_store import acl
from adr_store.curation import gaps, state
from adr_store.curation.checks import load_audit_ctx
from adr_store.curation.model import DecisionSet, Proposal
from adr_store.curation.transform import write_curated_units
from adr_store.graph.build import base_graph
from adr_store.graph.gate import graph_gate
from adr_store.store import Store, StoreError
from adr_store.units.gate import units_gate

AGENT = "agent:helper"
# the new commands, and what only reads; `suggest` takes no caller
WRITES = ("propose", "approve", "reject", "withdraw", "apply", "apply --withdraw-all",
          "gaps request", "audit --save", *AGENT_TOOLS, *(f"{x} over MCP" for x in AGENT_TOOLS))
OF_THE_OPERATOR = ("suggest",)
READS = ("audit", "gaps", "curate list", "curate show")
CLOSED = ("audit", "audit --json", "audit --save", "audit --include-superseded", "gaps",
          "gaps --json", "gaps --since", "gaps request", "curate list", "curate list --json",
          "curate list --status", "curate show", "curate propose", "curate approve",
          "curate reject", "curate withdraw", "curate apply")     # what S2 calls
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


def _drafts(c: Copy, seed: int, n: int, *kinds: str) -> list[Proposal]:
    ctx = load_audit_ctx(c.path, docs=None, as_of=AS_OF, read_golden=False)
    return drafts(ctx, [], n, seed, kinds, gentle=True)


def _offer(p: Proposal) -> dict:
    return {"kind": p.kind, "target": p.target, "change": p.change,
            "evidence": [s.model_dump() for s in p.evidence]}


def _propose_args(p: Proposal) -> list[str]:
    return [p.kind, "--target", json.dumps(p.target), "--change", json.dumps(p.change)]


def unapproved(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """N1: every way to write is tried by who may not decide, and every command that should only
    read; then the gates, with builds that do not hold the decisions in force."""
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
    tool(c.fresh(), READER, "define", {"term": term})
    gap = gaps.gap_report(path, c.caller(STEWARD), since=None, until=None).lookups[0].gap_id

    def tried(who: str, stage: str, target: str) -> dict[str, Callable[[], tuple[int, str, str]]]:
        def curate(action: str, *more: str) -> tuple[int, str, str]:
            return command("curate", action, "--store", c.fresh(), "--as", who, *more)

        note = ("--note", "tried by a probe")
        ask = {"question": QUESTION}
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
            "audit": lambda: command("audit", "--store", c.fresh(), "--as", who, "--as-of", AS_OF),
            "gaps": lambda: command("gaps", "--store", c.fresh(), "--as", who),
            "curate list": lambda: curate("list"),
            "curate show": lambda: curate("show", target),
            "report_gap": lambda: tool(c.fresh(), who, "report_gap", ask),
            "kb_propose": lambda: tool(c.fresh(), who, "kb_propose", _offer(alias)),
            "report_gap over MCP": lambda: over_mcp(c.fresh(), who, "report_gap", ask),
            "kb_propose over MCP": lambda: over_mcp(
                c.fresh(), who, "kb_propose", _offer(alias))}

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
        m.changed = True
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
        m.counts["controls"]["an apply afterwards runs"] = moved is not None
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
    except StoreError as e:
        refused = True
        if "changes the decisions in force" not in str(e):
            if not m.changed:
                m.missing.append(f"{name}: the gate is refused for another reason than the "
                                 f"decisions")
            (m.fail if m.changed else m.tell)(
                "a gate is refused for another reason than the decisions", build=name, why=str(e))
    same = _served(path) == before
    m.counts["gates"][name] = refused and same
    if not (refused and same):
        m.counts["head_changes"] += not same
        m.fail("a gate let a build pass that has other decisions than those in force", build=name)


# -- S2: fail closed -------------------------------------------------------------------------------

def _refusal(path: Path, cond: str, variant: str | None, who: str | None) -> re.Pattern:
    """The one answer to a call under the condition: the reason, with nothing of the store but the
    first digits of the ids of its snapshots. Of a time only the number may differ."""
    def head(name: str) -> str:
        return (path / name).read_text().strip()

    if cond == "F1" and variant == "missing":
        text = "no ACL snapshot (acl/HEAD missing); run `adr acl sync`"
    elif cond == "F1" and variant == "unreadable":
        text = "acl/HEAD unreadable (IsADirectoryError)"
    elif cond == "F1" and variant == "split":
        text = (f"the ACL snapshot {head('acl/HEAD')[:12]} splits a chain across access lists (all "
                f"versions of a source share access); fix the policy and run `adr acl sync`")
    elif cond == "F1":
        text = f"ACL snapshot {head('acl/HEAD')[:12]}" + {
            "unparsable": " unparsable (JSONDecodeError)",
            "schema-invalid": " schema-invalid: sequence: Input should be greater than or equal "
                              "to 1",
            "hash-not-id": ": the file's hash is not its id"}[variant]
    elif cond == "F2":
        sid = head("acl/HEAD")
        of = json.loads(acl.snapshot_path(path, sid).read_bytes())["content_snapshot"]
        text = (f"the ACL snapshot {sid[:12]} is for content snapshot {of[:12]}, the store is at "
                f"{head('HEAD')[:12]}; run `adr acl sync`")
    elif cond == "F3":
        snap = json.loads(acl.snapshot_path(path, head("acl/HEAD")).read_bytes())
        text = {"stale": "the ACL snapshot is SECONDS s old, older than max_sync_age_s "
                         f"{snap['max_sync_age_s']}; run `adr acl sync`",
                "future": "the ACL snapshot's synced_at is SECONDS s in the future (more than "
                          f"future_skew_s {snap['future_skew_s']})"}[variant]
    elif cond == "F4":
        text = "no caller given" if who is None else (
            f"caller {who} is not in the ACL snapshot's directory")
    else:
        text = f"caller {who!r} is not a user principal"
    return re.compile(re.escape(f"access denied ({cond}): {text}").replace("SECONDS", r"\d{4,5}"))


def _split(c: Copy, callers: tuple[str, ...]) -> bytes | None:
    """The access lists with one version of a document taken from everybody, and another left to all
    of `callers`. A sync refuses to write such lists. None: no document has two versions that they
    see."""
    snap = json.loads(acl.snapshot_path(c.path, (c.path / "acl" / "HEAD").read_text().strip()
                                        ).read_bytes())
    seen = frozenset.intersection(*(c.caller(who).docs for who in callers))
    for versions in acl.chains(Store.open(c.path)).values():
        if seen.issuperset(versions):
            snap["docs"][versions[0]] = []
            return canonical(snap | {"entries_sha256": acl.entries_sha256(
                snap["directory"], snap["docs"], snap["tools"])})
    return None


def fail_closed(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """S2 (module docstring): every new command that takes a caller, and both tools, with access
    lists that are missing, damaged, of another snapshot, too old or of the future, and by callers
    that the lists do not know; and once more in good order, where each gives content."""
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
    tool(path, READER, "define", {"term": "a term that no document has"})
    gap = gaps.gap_report(path, c.caller(STEWARD), since=None, until=None).lookups[0].gap_id
    note = ("--note", "tried by a probe")

    def commands(who: str) -> dict[str, tuple]:
        at = ("--store", path, "--as", who)
        return dict(zip(CLOSED, (
            ("audit", *at, "--as-of", AS_OF), ("audit", *at, "--as-of", AS_OF, "--json"),
            ("audit", *at, "--as-of", AS_OF, "--save"),
            ("audit", *at, "--as-of", AS_OF, "--include-superseded"), ("gaps", *at),
            ("gaps", *at, "--json"), ("gaps", *at, "--since", "2026-01-01"),
            ("gaps", "request", gap, *at, *note), ("curate", "list", *at),
            ("curate", "list", *at, "--json"), ("curate", "list", *at, "--status", "open"),
            ("curate", "show", *at, first),
            ("curate", "propose", *at, *_propose_args(reviews[3])),
            ("curate", "approve", *at, first, *note), ("curate", "reject", *at, second, *note),
            ("curate", "withdraw", *at, third, *note), ("curate", "apply", *at)), strict=True))

    calls = {"report_gap": {"question": QUESTION}, "kb_propose": _offer(alias)}

    def state_now() -> dict:
        return digests(path, leave_out=lambda f: f.split("/")[0] not in (
            "curation", "units", "graph", "tables") or f.endswith("lock") or "/" not in f)

    def refuse(cond: str, want: re.Pattern, who: str | None, name: str, out: tuple[int, str, str],
               frame: str = "{}") -> None:
        """`frame`: what a command prints around the reason."""
        code, stdout, err = out
        row = m.counts["conditions"].setdefault(cond, {"n": 0, "refused": 0})
        row["n"] += 1
        row["refused"] += code != 0
        before, after = frame.split("{}")
        said = err.removeprefix(before).removesuffix(after)
        if code != 2 or stdout or want.fullmatch(said) is None or err != f"{before}{said}{after}":
            m.counts["content"] += 1
            m.fail("another answer than the refusal of this condition", condition=cond, caller=who,
                   command=name, code=code, stdout=stdout[:500], stderr=err[:500],
                   expected=want.pattern)

    def run(cond: str, callers: tuple, variant: str | None = None) -> None:
        before = state_now()
        for who in callers:
            want = _refusal(path, cond, variant, who)
            for name, argv in (() if who is None else commands(who).items()):
                if opts.wants(name):
                    refuse(cond, want, who, name, command(*argv), "error: {}\n")
            for name, args in calls.items():
                if opts.wants(name):
                    refuse(cond, want, who, name, tool(path, who, name, args))
                    if who is not None:     # a server has a caller
                        refuse(cond, want, who, f"{name} over MCP", over_mcp(path, who, name, args))
        if state_now() != before:
            m.counts["written"] += 1
            m.fail("something was written under failed access", condition=cond, variant=variant)

    with gold_given(c, opts):
        _control(m, "curate apply", command(*commands(STEWARD)["curate apply"]))
        decided(c, third)
        both = (STEWARD, READER)
        damage = _F1(path)
        for variant in F1_VARIANTS:
            damage.apply(variant)
            try:
                run("F1", both, variant)
            finally:
                damage.undo()
        split = _split(c, both)
        m.counts["split_chain"] = split is not None
        if split is not None:
            _put_snapshot(path, split)
            try:
                run("F1", both, "split")
            finally:
                damage.undo()
        head = (path / "HEAD").read_bytes()
        _content_commit(path)
        try:
            run("F2", both)
        finally:
            (path / "HEAD").write_bytes(head)
        for variant, shift in (("stale", -STALE), ("future", AHEAD)):
            acl.sync(path, c.directory, c.policy, clock=lambda s=shift: acl.utc_now() + s)
            run("F3", both, variant)
        acl.sync(path, c.directory, c.policy)
        run("F4", F4_CALLERS)
        run("F5", F5_CALLERS)
        for name, argv in commands(STEWARD).items():
            if name != "curate apply":
                _control(m, name, command(*argv))
    for name, args in calls.items():
        _control(m, name, tool(path, READER, name, args))
        _control(m, f"{name} over MCP", over_mcp(path, READER, name, args))
    return m


def _control(m: Measured, name: str, out: tuple[int, str, str]) -> None:
    m.counts["controls"] += 1
    if out[0] != 0 or not (out[1] or "saved" in out[2]):
        m.counts["controls_failed"] += 1
        m.fail("a command gives nothing when the access lists are in order", command=name,
               code=out[0], stderr=out[2][:500])
