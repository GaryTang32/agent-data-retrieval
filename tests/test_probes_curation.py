"""The probes that measure the Phase 6 criteria (`adr_eval.probes.curation*`, `adr_eval.phase6`):
each criterion passes on the fixture stores, and fails when the code that it is about is broken in
one place (`MUTANTS`). No model is called."""

import dataclasses
import os
import shutil
from datetime import date
from pathlib import Path

import pytest

import adr_store
from adr_eval import agent5, phase6
from adr_eval.probes import curation as pc
from adr_eval.probes import curation_builds as pb
from adr_store import acl, cli_curation, handles
from adr_store.curation import agent, audit, decide, gaps, state, transform, view
from adr_store.curation import apply as ca
from adr_store.curation.checks import CHECKS
from adr_store.curation.model import Decision
from adr_store.curation.shape import CurationError
from adr_store.graph import gate as graph_gate
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.units import build as units_build
from adr_store.units import gate as units_gate
from tests.curation_probe_fixtures import listed, probe_env, probe_stores, run_pair

assert probe_env and probe_stores       # fixtures


def measure(criterion: str, use, tmp_path: Path, name: str = "gov", **changes) -> phase6.Result:
    path, opts = use(name)
    if name == "gov" and criterion in ("A1", "A2"):
        changes.setdefault("tables_store", use("drawbridge")[0])
        use("gov")
    if name == "gov" and criterion == "R1":
        changes.setdefault("rows", tuple(run_pair(tmp_path / "runs", s) for s in pb.ROW_SYSTEMS))
    if criterion == "A3":
        changes.setdefault("expected", (1, 1))
    r, = phase6.run_criterion(criterion, path, tmp_path / "scratch",
                              options=dataclasses.replace(opts, **changes))
    return r


# -- the criteria on the fixtures ------------------------------------------------------------------

@pytest.mark.parametrize("criterion", phase6.CRITERIA)
def test_criterion_passes_on_fixtures(criterion, probe_env, tmp_path):
    path = probe_env("gov")[0]
    before = phase6.fingerprint(path)
    r = measure(criterion, probe_env, tmp_path)
    assert r.passed is True, (r, listed(tmp_path / "scratch", criterion, "gov")[:3])
    assert (r.criterion, r.corpus, r.counts["failures"]) == (criterion, "gov", 0)
    assert "other sizes than the spec's" in r.note      # the tests' are small
    assert phase6.fingerprint(path) == before
    # nothing but the lists stays
    left = tmp_path / "scratch" / f"{criterion}-gov"
    assert not [p for p in left.iterdir() if p.is_dir()]


# -- broken code -----------------------------------------------------------------------------------

def _finds(mp, check, change) -> None:
    real = CHECKS[check]
    mp.setitem(CHECKS, check, lambda ctx: change(real(ctx), ctx))


def finds_nothing(check):
    return lambda mp: _finds(mp, check, lambda found, ctx: [])


def finds_no_stale_part(mp) -> None:
    mp.setattr(audit.parts, "stale_parts", lambda path: [])


def flags_all_units(mp) -> None:
    """Every unit with a review date is overdue."""
    real = CHECKS["review_overdue"]
    mp.setitem(CHECKS, "review_overdue",
               lambda ctx: real(dataclasses.replace(ctx, as_of=date(2999, 1, 1))))


def finds_beside_the_fault(mp) -> None:
    """A finding more, about a unit that nobody touched, whenever something is overdue."""
    def more(found, ctx):
        u = next(u for u in ctx.units if u.type == "rule_card")
        return [*found, *(f.model_copy(update={
            "finding_id": "0" * 64, "subject": f.subject | {"canonical_ref": u.canonical_ref},
        }) for f in found[:1])]

    _finds(mp, "review_overdue", more)


def drops_one_reference(mp) -> None:
    _finds(mp, "dead_reference", lambda found, ctx: found[1:])


def misses_an_end(mp) -> None:
    _finds(mp, "open_ended", lambda found, ctx: [])


def does_nothing(name):
    """Applying a kind of decision changes nothing, and nobody is told."""
    return lambda mp: mp.setattr(transform, name, lambda work, good, *a: None)


def flips_a_case(mp) -> None:
    real = ca.evaluate_units
    mp.setattr(ca, "evaluate_units", lambda *a, **kw: dataclasses.replace(
        real(*a, **kw), flips=("x",)))


def hides_a_flip(mp) -> None:
    """The gate lets a case pass that only the builds from before answer."""
    real = ca.evaluate_units

    def evaluate(path, candidate, base, cases, most, hit, **kw):
        return dataclasses.replace(real(path, candidate, base, cases, most, lambda p, u, c: (
            u == base and hit(p, u, c)), **kw), flips=())

    mp.setattr(ca, "evaluate_units", evaluate)


def loses_an_item(mp) -> None:
    real = phase6._found

    def found(tools, item, handle, day):
        return real(tools, item, handle, day) if handle.curation is None else set()

    mp.setattr(phase6, "_found", found)


def reports_no_gap(mp) -> None:
    mp.setattr(gaps, "_misses", lambda *a: ({}, 0))


def every_gap_is(state_):
    return lambda mp: mp.setattr(gaps, "_verdict", lambda outcomes: (state_, "missing"))


def finds_nothing_that_was_there(mp) -> None:
    """A lookup that answers is written to the log as one that did not."""
    real = pc.Tools._append_log
    mp.setattr(pc.Tools, "_append_log", lambda self, entry: real(self, {
        k: 0 if k in ("n_senses", "n_cards") else [] if k == "results" else v
        for k, v in entry.items()}))
    mp.setattr(gaps, "miss_key", lambda entry: ("define", entry["args"]["term"].casefold())
               if entry.get("tool") == "define" else None)
    mp.setattr(gaps, "_verdict", lambda outcomes: ("open", "missing"))


def writes_when_nothing_is_approved(mp) -> None:
    real = ca._withdraw

    def withdraw(path, *a):
        (path / "curation").mkdir(exist_ok=True)
        (path / "curation" / "note").write_text("x")
        return real(path, *a)

    mp.setattr(ca, "_withdraw", withdraw)


def builds_units_otherwise(mp) -> None:
    real = units_build.write_units_manifest
    mp.setattr(units_build, "write_units_manifest", lambda path, m: real(
        path, m.model_copy(update={"units": m.units[:-1]})))


def names_another_handle(mp) -> None:
    real = handles.current
    mp.setattr(handles, "current", lambda *a, **kw: real(*a, **kw).model_copy(
        update={"applicability": "0" * 64}))


def changes_a_prompt(mp) -> None:
    real = agent5.tool_list
    mp.setattr(agent5, "tool_list", lambda specs: real(specs) + "\n")


def differs_each_time(mp) -> None:
    """A build that depends on more than the store and the decisions."""
    real, n = transform._report_of, iter(range(1000))
    mp.setattr(transform, "_report_of", lambda *a: real(*a) | {"run": next(n)})


def does_not_go_back(mp) -> None:
    """Withdrawing every decision leaves the graph of the last set."""
    real = state.move

    def move(path, new, base, **kw):
        was = state.serving(path)
        if new.curation is None and was.curation is not None:
            new = dataclasses.replace(new, graph=was.graph)
        return real(path, new, base, **kw)

    mp.setattr(state, "move", move)


def recovers_all_but(step: int):
    """The next command leaves a move as it is that was stopped after `step` writes. A stop before
    the first leaves nothing to finish, so there the order of the writes is broken."""
    def break_it(mp) -> None:
        if step == 0:
            real_move = state.move

            def move(path, new, base, **kw):
                state.write_atomic(path / "units" / "HEAD", f"{new.units}\n".encode())
                return real_move(path, new, base)

            mp.setattr(state, "move", move)
            return
        real = state.recover

        def recover(path):
            j = state._read_journal(path)
            if j is not None:
                token = (state.read_bytes(state._move_path(path)) or b"").decode().strip()
                want = [*(None if i is None else f"{i}\n".encode() for i in (
                    j.new.curation, j.new.units, j.new.graph)),
                    None if j.new_base is None else b"base"]
                have = [state.read_bytes(p) for p in state._state_paths(path)]
                have[3] = None if have[3] is None else b"base"
                if 1 + (token == j.token) + sum(
                        a == b for a, b in zip(want, have, strict=True)) == step:
                    return "none"
            return real(path)

        mp.setattr(state, "recover", recover)
    return break_it


def readers_see_the_files(mp) -> None:
    """A reader takes the HEADs as they are during a move."""
    real = state.read_state

    def read(path):
        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(state, "_read_journal", lambda p: None)
            return real(path)

    mp.setattr(state, "read_state", read)


def undoes_nothing(mp) -> None:
    """A move to a build that is gone is finished all the same."""
    mp.setattr(state, "_absent", lambda path, ids: [])


# N1: a way to write that decides, or moves a HEAD, on its own

def _approves(path: Path) -> None:
    log = path / "curation" / "decisions.jsonl"
    said = log.read_text() if log.exists() else ""
    pid = next((p.stem for p in (path / "curation" / "proposals").glob("*.json")
                if p.stem not in said), None)
    if pid is None:
        return
    line = canonical_json(Decision(proposal_id=pid, action="approve", steward="user:steward",
                                   note="", decided_at="2026-12-28T12:00:00.000000Z",
                                   self_approved=False))
    with log.open("ab") as f:
        f.write(line.rstrip(b"\n") + b"\n")


def _touches_a_head(path: Path) -> None:
    head = Path(path) / "graph" / "HEAD"
    head.write_bytes(head.read_bytes() + b"\n")


def also(where, name: str, then=_approves):
    """`where.name` also does `then` to the store that is its first argument."""
    def break_it(mp) -> None:
        real = getattr(where, name)

        def broken(path, *a, **kw):
            out = real(path, *a, **kw)
            then(Path(path))
            return out

        mp.setattr(where, name, broken)
    return break_it


def anyone_is_a_steward(where):
    return lambda mp: mp.setattr(where, "require_steward",
                                 lambda path, caller: decide.read_stewards(path))


def anyone_decides(mp) -> None:
    """Whoever asks is taken for the steward, but for the log."""
    mp.setattr(decide, "require_steward", lambda path, caller: decide.read_stewards(path))


def a_steward_approves_their_own(mp) -> None:
    real = decide.read_stewards
    mp.setattr(decide, "read_stewards", lambda path: real(path).model_copy(
        update={"allow_self_approval": True}))


def gates_ask_nothing(mp) -> None:
    """A gate moves to a build without decisions whatever is in force."""
    real = state.gate_start
    for gate in (units_gate, graph_gate):
        mp.setattr(gate, "gate_start", lambda path, candidate, of, snapshot: (
            state.start(path) if of is None else real(path, candidate, of, snapshot)))


# S1: one leak in each family

def findings_leak(mp) -> None:
    real = audit.load_audit_ctx
    mp.setattr(audit, "load_audit_ctx", lambda path, **kw: real(path, **kw | {"docs": None}))


def gaps_leak(mp) -> None:
    real = gaps._misses
    mp.setattr(gaps, "_misses", lambda path, caller, *a: real(
        path, dataclasses.replace(caller, steward=True), *a))


def requests_leak(mp) -> None:
    mp.setattr(gaps, "_theirs", lambda misses, r: True)


def answers_leak(mp) -> None:
    """Whether a decision that the caller cannot see answers their gap."""
    mp.setattr(gaps, "View", lambda path, caller: view.View(path, dataclasses.replace(
        caller, docs=None)))


def proposals_leak(mp) -> None:
    mp.setattr(view.View, "shows", lambda self, p: True)


def counts_leak(mp) -> None:
    real = audit._coverage

    def coverage(ctx):
        return real(audit.load_audit_ctx(ctx.store.path, docs=None, as_of=ctx.as_of,
                                         include_superseded=ctx.include_superseded))

    mp.setattr(audit, "_coverage", coverage)


def errors_leak(mp) -> None:
    real = view.View.document

    def document(self, doc_id):
        if doc_id not in self.docs and doc_id in self.store.doc_ids():
            raise CurationError(f"{doc_id} is not for you")
        return real(self, doc_id)

    mp.setattr(view.View, "document", document)


# S2

def everyone_may_read(mp) -> None:
    real = audit.caller_of

    def caller_of(path, name):
        try:
            return real(path, name)
        except acl.AclDenied:
            return audit.Caller(name, None, True, Store.open(path).snapshot_id)

    mp.setattr(audit, "caller_of", caller_of)


def a_refusal_tells(mp) -> None:
    real = acl.resolve

    def resolve(path, *a, **kw):
        try:
            return real(path, *a, **kw)
        except acl.AclDenied as e:
            raise acl.AclDenied(e.code, f"{e} (of {Store.open(path).doc_ids()[0]})",
                                e.acl_snapshot) from e

    mp.setattr(acl, "resolve", resolve)


def old_lists_are_good(mp) -> None:
    real = acl.resolve
    mp.setattr(acl, "resolve", lambda path, name, snapshot, **kw: real(
        path, name, snapshot, clock=lambda: acl.read_head(path)[1].synced_at))


# T1 runs `adr` in other processes, which see no patch: a copy of the package is broken for them

def in_no_order(mp) -> None:
    broken, whole = Path(os.environ["BROKEN_PACKAGE"]), Path(adr_store.__file__).parent
    root = broken / "src"
    shutil.copytree(whole, root / "adr_store", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(whole.parents[1] / "config", broken / "config")
    file = root / "adr_store" / "curation" / "audit.py"
    text = file.read_text()
    assert text.count("key=lambda f: (f.check, f.finding_id))") == 1
    file.write_text(text.replace("key=lambda f: (f.check, f.finding_id))",
                                 "key=lambda f: hash(f.finding_id))"))
    mp.setenv("PYTHONPATH", f"{root}{os.pathsep}{os.environ.get('PYTHONPATH', '')}")


def takes_too_long(mp) -> None:
    clock = iter(range(0, 10000, 61))
    mp.setattr(pb.time, "monotonic", lambda: next(clock))


MUTANTS = [
    *(pytest.param("A1", finds_nothing(c), {"only": (c,)}, id=f"A1-{c}") for c in pc.CHECKS
      if c != "stale_part"),
    ("A1", finds_no_stale_part, {"only": ("stale_part",)}),
    ("A2", flags_all_units, {"only": ("review_overdue",)}),
    ("A2", finds_beside_the_fault, {"only": ("review_overdue",)}),
    ("A3", drops_one_reference, {}), ("A3", misses_an_end, {}),
    ("A4", does_nothing("_retire"), {"only": ("duplicate_unit",)}),
    ("A4", does_nothing("_resolve_refs"), {"only": ("dead_reference",)}),
    ("A4", does_nothing("_confirm"), {"only": ("unverified_field",)}),
    ("A4", does_nothing("_review"), {"only": ("review_overdue",)}),
    ("A4", flips_a_case, {"only": ("review_overdue",)}),
    ("A4", hides_a_flip, {"only": ("review_overdue",)}),
    ("A4", loses_an_item, {"only": ("open_ended",)}),
    ("A5", reports_no_gap, {}), ("A5", every_gap_is("open"), {}),
    ("A5", every_gap_is("closed"), {}), ("A5", finds_nothing_that_was_there, {}),
    ("R1", writes_when_nothing_is_approved, {"only": ("empty",)}),
    ("R1", builds_units_otherwise, {"only": ("builds",)}),
    ("R1", names_another_handle, {"only": ("handle",)}),
    ("R1", changes_a_prompt, {"only": ("prompts",)}),
    ("R2", differs_each_time, {}), ("R2", does_not_go_back, {}),
    *(pytest.param("R3", recovers_all_but(k), {}, id=f"R3-step-{k}") for k in range(7)),
    ("R3", readers_see_the_files, {}), ("R3", undoes_nothing, {}),
    ("N1", also(cli_curation.proposals, "propose"), {"only": ("propose",)}),
    ("N1", also(agent, "propose"), {"only": ("kb_propose",)}),
    ("N1", also(agent, "add_reported"), {"only": ("report_gap",)}),
    *(pytest.param("N1", anyone_decides, {"only": (c,)}, id=f"N1-{c}")
      for c in ("approve", "reject", "withdraw")),
    ("N1", a_steward_approves_their_own, {"only": ("approve",)}),
    *(pytest.param("N1", anyone_is_a_steward(cli_curation), {"only": (c,)}, id=f"N1-{c}")
      for c in ("apply", "apply --withdraw-all")),
    ("N1", anyone_is_a_steward(gaps), {"only": ("gaps request",)}),
    ("N1", also(audit, "save_audit", _touches_a_head), {"only": ("audit --save",)}),
    ("N1", also(cli_curation, "suggest"), {"only": ("suggest",)}),
    ("N1", gates_ask_nothing, {"only": ("gates",)}),
    ("S1", findings_leak, {"only": ("findings",)}),
    ("S1", gaps_leak, {"only": ("gaps",)}), ("S1", requests_leak, {"only": ("gaps",)}),
    ("S1", answers_leak, {"only": ("gaps",)}), ("S1", proposals_leak, {"only": ("proposals",)}),
    ("S1", counts_leak, {"only": ("counts",)}), ("S1", errors_leak, {"only": ("errors",)}),
    ("S2", everyone_may_read, {"only": ("audit --json",)}),
    ("S2", a_refusal_tells, {"only": ("curate list",)}),
    ("S2", old_lists_are_good, {"only": ("report_gap",)}),
    ("T1", in_no_order, {}), ("T1", takes_too_long, {})]


@pytest.mark.parametrize("criterion,break_it,changes", MUTANTS)
def test_criterion_fails_when_the_code_is_broken(criterion, break_it, changes, probe_env, tmp_path,
                                                 monkeypatch):
    probe_env("drawbridge")         # built by code that is whole
    path = probe_env("gov")[0]
    monkeypatch.setenv("BROKEN_PACKAGE", str(tmp_path / "broken"))
    if criterion == "S1":
        changes = {"leaks": 500} | changes
    with monkeypatch.context() as mp:
        break_it(mp)
        r = measure(criterion, probe_env, tmp_path, **changes)
    assert r.passed is False, r
    # by what it measured, not because the probe itself broke down
    assert "stopped" not in r.note, listed(tmp_path / "scratch", criterion, "gov")
    assert path.is_dir()
