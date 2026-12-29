"""The probes that measure the Phase 6 criteria (`adr_eval.probes.curation*`, `adr_eval.phase6`):
each criterion passes on the fixture stores, and fails when the code that it is about is broken in
one place (`MUTANTS`). No model is called."""

import argparse
import asyncio
import dataclasses
import functools
import json
import os
import shutil
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import adr_store
from adr_eval import agent5, phase6
from adr_eval.probes import curation as pc
from adr_eval.probes import curation_access as pa
from adr_eval.probes import curation_builds as pb
from adr_eval.probes import curation_faults as cf
from adr_eval.probes import curation_leaks as pl
from adr_eval.probes import curation_repairs as pr
from adr_eval.probes import curation_setup as cs
from adr_eval.probes import curation_unchanged as pu
from adr_store import acl, cli, cli_curation, handles, mcp_server
from adr_store.curation import agent, audit, decide, gaps, state, transform, view
from adr_store.curation import apply as ca
from adr_store.curation import config as cc
from adr_store.curation.checks import CHECKS, conflicts, load_audit_ctx, validity
from adr_store.curation.model import Decision, DecisionSet, Proposal, Stewards
from adr_store.curation.shape import CurationError
from adr_store.graph import gate as graph_gate
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.tools import ToolError, Tools
from adr_store.units import build as units_build
from adr_store.units import closure
from adr_store.units import gate as units_gate
from adr_store.units import index as ui
from adr_store.units.gate import UnitCase
from adr_store.units.overlay import load_units, load_units_manifest, read_units_head
from tests.curation_probe_fixtures import listed, probe_env, probe_stores, run_pair
from tests.store import curation_fixtures as cx
from tests.store import units_fixtures as uf

assert probe_env and probe_stores       # fixtures


def measure(criterion: str, use, tmp_path: Path, name: str = "gov", **changes) -> phase6.Result:
    path, opts = use(name)
    if name == "gov" and criterion in ("A1", "A2"):
        changes.setdefault("tables_store", use("drawbridge")[0])
        use("gov")
    if name == "gov" and criterion == "R1":
        changes.setdefault("rows", tuple(run_pair(tmp_path / "runs", s) for s in pu.ROW_SYSTEMS))
    if criterion == "A3":
        changes.setdefault("expected", (1, 1))
    r, = phase6.run_criterion(criterion, path, tmp_path / "scratch",
                              options=dataclasses.replace(opts, **changes))
    return r


@pytest.fixture
def pointed_at(monkeypatch, tmp_path):
    """Where golden files are looked for before `probe_env` is made, as in the repository."""
    monkeypatch.setattr(cc, "GOLDEN_ROOT", tmp_path / "repository")
    return cc.GOLDEN_ROOT


def test_the_fixture_writes_its_golden_file_to_a_directory_of_its_own(pointed_at, probe_env):
    """Whoever uses it: outside `tests/` nothing else keeps it from the files of the repository."""
    probe_env("gov")
    assert not pointed_at.exists()
    assert (cc.GOLDEN_ROOT / cc.curation_config().golden["gov"]).is_file()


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


COMMITTED = Path(adr_store.__file__).parents[2] / "config" / "units" / "tuning.json"


def _pinned_tuning(name: str, path: Path, mp) -> str:
    """The tuning of the repository, or for gov its weights without the dense part: no default, so
    units serve it only once it is pinned for them, and one that needs no encoder."""
    if name == "bench":
        mp.setenv(ui.TUNING_ENV, str(COMMITTED))      # `conftest` puts a default one there
        assert ui.load_tuning(name)["w"] == 1 and ui.load_tuning(name) != ui.default_tuning(name)
        return "committed"
    for corpus in ui.CORPUS_TYPES:
        ui.write_tuning(corpus, ui.load_tuning(corpus, COMMITTED) | {"w": 1.0}, path)
    assert ui.load_tuning(name, path) != ui.default_tuning(name)
    return str(path)


def _gold(name: str) -> dict:
    """The gold that an apply on the store asks for, which the fixture of bench has none of."""
    return {} if name == "gov" else {"gold": lambda copy: {
        "unit_cases": [UnitCase("one", "procedure", {"corpus": "bench-procedures"})],
        "unit_hit": lambda *a: True, "graph_cases": [], "retrieval": None}}


@pytest.mark.parametrize("name,criterion", [
    *(("gov", c) for c in ("A2", "A4", "A5", "R2", "R3", "N1", "S1", "S2")),
    ("bench", "A4"), ("bench", "A5")])
def test_a_probe_pins_the_tuning_for_units_it_puts_in_use(name, criterion, probe_env, tmp_path,
                                                          monkeypatch):
    r = measure(criterion, probe_env, tmp_path, name, **_gold(name),
                tuning=_pinned_tuning(name, tmp_path / "tuning.json", monkeypatch))
    assert r.counts["tuning"]["w"] == 1 and r.counts["tuning"]["tuning"] != "lexical"
    assert r.passed is not False and r.counts["failures"] == 0, (
        r, listed(tmp_path / "scratch", criterion, name)[:3])
    assert "refused" not in r.note
    assert name == "bench" or r.passed is True, r


@pytest.mark.parametrize("name,criterion,break_it", [
    ("gov", "A5", lambda mp: mp.setattr(pc, "pin_units", lambda path: None)),
    ("bench", "A5", lambda mp: mp.setattr(pc, "pin_units", lambda path: None)),
    ("gov", "A5", lambda mp: _old_lists(mp, renewed=False)),
    ("gov", "A5", lambda mp: mp.setattr(Tools, "define", _refuses)),
    ("gov", "S1", lambda mp: mp.setattr(Tools, "define", _refuses)),
    ("gov", "R3", lambda mp: mp.setattr(Tools, "define", _refuses)),
    ("gov", "A4", lambda mp: mp.setattr(Tools, "graph_find", _refuses))],
    ids=["A5-not pinned", "A5-not pinned-bench", "A5-old lists", "A5", "S1", "R3", "A4"])
def test_a_refusal_is_not_taken_for_a_miss(name, criterion, break_it, probe_env, tmp_path,
                                           monkeypatch):
    """Before the product has changed anything it says nothing of the criterion."""
    probe_env(name)
    break_it(monkeypatch)
    r = measure(criterion, probe_env, tmp_path, name, **_gold(name),
                tuning=_pinned_tuning(name, tmp_path / "tuning.json", monkeypatch))
    assert r.passed is None and r.counts["failures"] == 0, r
    assert "says nothing of the criterion" in r.note


def _old_lists(mp, *, renewed: bool) -> None:
    """The access lists of the copy with things removed are a month old when it is first asked;
    `renewed`: and the probe syncs such lists again, as it should."""
    real = pc.remove_terms_and_provisions

    def remove(path, *a, opts, **kw):
        out = real(path, *a, opts=opts, **kw)
        acl.sync(path, opts.directory, opts.policy,
                 clock=lambda: acl.utc_now() - timedelta(days=30))
        return out

    mp.setattr(pc, "remove_terms_and_provisions", remove)
    if not renewed:
        mp.setattr(cs.tp, "keep_fresh", lambda *a, **kw: False)


def test_old_access_lists_are_synced_again_before_a_lookup(probe_env, tmp_path, monkeypatch):
    _old_lists(monkeypatch, renewed=True)
    r = measure("A5", probe_env, tmp_path)
    assert r.passed is True, r


def _refuses(self, *a, **kw):
    raise ToolError("the store is being moved")


def _refuses_with_decisions(mp) -> None:
    """Once decisions are in force no term is looked up."""
    real = Tools.define

    @functools.wraps(real)
    def define(self, *a, **kw):
        if state.serving(self.store_path).curation is not None:
            raise ToolError("the store is being moved")
        return real(self, *a, **kw)

    mp.setattr(Tools, "define", define)


def _unpins(of: str):
    """After an apply the units in use (`new`), or those they were made from (`base`), have no
    pin."""
    def break_it(mp) -> None:
        real = ca.apply_set

        def broken(path, **kw):
            r = real(path, **kw)
            units = r.after.units if of == "new" else state.read_base(path).units
            for file in (Path(path) / ui.INDEX_DIR / units).glob("tuning-*.json"):
                file.unlink()
            return r

        mp.setattr(ca, "apply_set", broken)
    return break_it


def _unpins_the_base_and_empties(mp) -> None:
    _unpins("base")(mp)
    confirming_empties(mp)


def _reports_nothing_and_fails_later(mp) -> None:
    """What was taken away is in no report of gaps, and one lookup could not be run again."""
    real = pc.gap_report

    def report(path, *a, **kw):
        r = real(path, *a, **kw)
        return dataclasses.replace(r, lookups=[], failed=int(bool(r.lookups)))

    mp.setattr(pc, "gap_report", report)


@pytest.mark.parametrize("name,criterion,break_it,changes", [
    ("gov", "A5", lambda mp: mp.setattr(ca._Apply, "pin", lambda self, units, emb: None), {}),
    ("gov", "A5", _unpins("new"), {}), ("bench", "A5", _unpins("new"), {}),
    ("gov", "A4", _unpins("base"), {"only": ("unverified_field",)}),
    ("gov", "A4", _unpins_the_base_and_empties, {"only": ("unverified_field",)}),
    ("gov", "A5", _reports_nothing_and_fails_later, {}),
    ("bench", "A5", _reports_nothing_and_fails_later, {}),
    ("gov", "A5", _refuses_with_decisions, {}), ("gov", "R3", _refuses_with_decisions, {})],
    ids=["A5-never pins", "A5-unpins", "A5-unpins-bench", "A4-unpins the base",
         "A4-and empties a field", "A5-hides gaps", "A5-hides gaps-bench", "A5-refuses",
         "R3-refuses"])
def test_a_refusal_after_the_product_changed_the_store_fails(name, criterion, break_it, changes,
                                                             probe_env, tmp_path, monkeypatch):
    probe_env(name)
    tuning = _pinned_tuning(name, tmp_path / "tuning.json", monkeypatch)
    break_it(monkeypatch)
    r = measure(criterion, probe_env, tmp_path, name, **_gold(name), tuning=tuning, **changes)
    assert r.passed is False and r.counts["failures"] > 0, r
    assert "probe stopped" not in r.note, listed(tmp_path / "scratch", criterion, name)


def test_a_gate_that_is_refused_for_another_reason(tmp_path, monkeypatch):
    """Before the steward's apply it is not measured, afterwards it is a fault."""
    monkeypatch.setattr(pa, "_served", lambda path: {})

    def refused():
        raise CurationError("the disk is full")

    for changed in (False, True):
        m = cs.Measured({"gates": {}, "head_changes": 0}, changed=changed)
        pa._gate(m, tmp_path, "a gate", refused)
        assert (m.failed, len(m.missing)) == ((1, 0) if changed else (0, 1))


def test_a_split_chain_that_was_not_tried_is_said(probe_env, tmp_path, monkeypatch):
    r = measure("S2", probe_env, tmp_path, only=("curate list",))
    assert r.counts["split_chain"] is True and "split" not in r.note
    monkeypatch.setattr(pa, "_split", lambda *a: None)
    r = measure("S2", probe_env, tmp_path, only=("curate list",))
    assert r.counts["split_chain"] is False and "split" in r.note


def test_the_repaired_references_that_have_a_card_are_counted(probe_env, tmp_path):
    r = measure("A4", probe_env, tmp_path, only=("dead_reference",), n=12)
    row = r.counts["repaired"]["resolve_ref"]
    assert 0 < row["with_a_card"] == row["n"] == row["as_proposed"]


@pytest.fixture(scope="module")
def far_card(tmp_path_factory):
    """Of a store, where § 117.31(a) refers to a new § 117.45 with five paragraphs that are no rule
    before the one that is: what the audit reads of it, with that reference made dangling; and the
    proposal that resolves it."""
    doc, raw = cx.ecfr_117_version(cx.ECFR_NEW)
    plain = "".join(f"<P>({m}) The bridge named {m} is painted green.</P>\n" for m in "abcde")
    at = b'<DIV8 N="117.40" TYPE="SECTION">'
    new = (raw.replace(b", as \xc2\xa7 117.40(a) requires", b", as \xc2\xa7 117.45 requires")
           .replace(at, f'''<DIV8 N="117.45" TYPE="SECTION">
<HEAD>&#xA7; 117.45 Paint.</HEAD>
{plain}<P>(f) The owner of a bridge shall keep its paint in good order.</P>
</DIV8>
'''.encode() + at))
    assert new.count(b"117.45") == 3
    path = tmp_path_factory.mktemp("far-card") / "gov"
    cx.make_audited(path, "gov", [uf._doc(new, "xml", cx.ECFR_NEW, doc.uri)])
    ctx = load_audit_ctx(path, docs=None, as_of=cs.AS_OF, read_golden=False)
    card, = (u for u in ctx.units if u.canonical_ref == "33 CFR 117.31(a)")
    assert [(e["ref"], e["unit_id"]) for e in card.body["closure"] if e["relation"] == "cites"] == [
        (f"33 CFR 117.45({m})", None) for m in "abcde"]
    to = "33 CFR 117.45"
    was = dataclasses.replace(ctx, units=[
        cf.references._dangling(u, to) if u is card else u for u in ctx.units])
    return was, cs.draft("resolve_ref", {
        "doc_id": card.doc_id, "canonical_ref": card.canonical_ref, "target_ref": to, "k": 0},
        {"resolved_ref": to})


@pytest.mark.parametrize("break_it,as_proposed", [
    (None, 1), (lambda mp: resolves_to_no_card(mp, card=False), 0),
    (lambda mp: mp.setattr(closure, "CITES_PER_REF", 6), 0)],
    ids=["whole", "cites none", "cites too many"])
def test_a_card_beyond_the_first_provisions_is_not_cited(break_it, as_proposed, far_card,
                                                         monkeypatch):
    """As in the build itself (`units.closure`): the first five provisions under a section are
    cited, whether they have a card or not."""
    was, p = far_card
    if break_it is not None:
        break_it(monkeypatch)
    work = transform._Work(was.units)
    transform._resolve_refs(work, [("0" * 64, p)], was.store)
    m = cs.Measured({})
    pr._as_proposed(was, dataclasses.replace(was, units=list(work.units.values())), [p], m)
    assert m.counts["repaired"]["resolve_ref"] == {
        "n": 1, "as_proposed": as_proposed, "with_a_card": 0}, m.failures
    assert m.failed == 1 - as_proposed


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


def resolves_to_another_dead_target(mp) -> None:
    """The reference is written anew, and leads nowhere again."""
    real = transform._resolve_refs

    def resolve(work, good, store):
        real(work, good, store)
        for pid, p in good:
            for u in [u for u in work.units.values() if u.type == "rule_card" and (
                    u.doc_id, u.canonical_ref) == (p.target["doc_id"], p.target["canonical_ref"])]:
                work.body(u.unit_id, [pid], cross_refs=[
                    {**x, "target_ref": f"{x['target_ref']}(z)", "resolution": "dangling",
                     "target_unit": None}
                    if x["target_ref"] == p.target["target_ref"] else x
                    for x in u.body["cross_refs"]])

    mp.setattr(transform, "_resolve_refs", resolve)


def reviews_in_the_past(mp) -> None:
    """A review is recorded with a next date that is over."""
    real = transform._review
    mp.setattr(transform, "_review", lambda work, good: real(work, [
        (pid, p.model_copy(update={"change": p.change | {"review_due": "2020-01-01"}}))
        for pid, p in good]))


def every_document_has_ended(mp) -> None:
    """Every item is lost, and each one is exempt."""
    loses_an_item(mp)
    real = phase6.retrieval_lost

    def check(store, golden, as_of):
        evaluate = real(store, golden, as_of)
        return lambda base, candidate, ended: evaluate(base, candidate, frozenset(
            Store.open(store).doc_ids()))

    mp.setattr(phase6, "retrieval_lost", check)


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


def says_there_is_no_curation(mp) -> None:
    """The handle of a store without decisions names the part all the same."""
    real = handles.Handle.model_dump
    mp.setattr(handles.Handle, "model_dump", lambda self, **kw: {
        "curation": None} | real(self, **kw))


def leaves_the_index_out(mp) -> None:
    real = handles.Handle.model_dump
    mp.setattr(handles.Handle, "model_dump", lambda self, **kw: {
        k: v for k, v in real(self, **kw).items() if k != "index"})


def changes_a_prompt(mp) -> None:
    real = agent5.tool_list
    mp.setattr(agent5, "tool_list", lambda specs: real(specs) + "\n")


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


def ids_leak(mp) -> None:
    """The audit names the builds in use to everybody."""
    real = audit.audit
    mp.setattr(audit, "audit", lambda path, **kw: real(path, **kw).model_copy(update={
        "ids": dataclasses.asdict(state.serving(path))}))


def totals_leak(name: str):
    """The text of a command ends with how much the whole store holds."""
    def break_it(mp) -> None:
        real = getattr(cli_curation, name)

        def broken(a):
            code = real(a)
            if not a.json:
                files = list((a.store / "curation" / "proposals").glob("*.json"))
                asked = (a.store / "log" / "retrieval.jsonl").read_text().splitlines()
                print(f"{len(files)} proposal(s) and {len(asked)} lookup(s) in the store")
            return code

        mp.setattr(cli_curation, name, broken)
    return break_it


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


def a_refusal_quotes(mp) -> None:
    """A refusal holds the title and the definition of a concept."""
    real = acl.resolve

    def resolve(path, *a, **kw):
        try:
            return real(path, *a, **kw)
        except acl.AclDenied as e:
            u = next(u for u in load_units(path, load_units_manifest(path, read_units_head(path)))
                     if u.type == "concept")
            raise acl.AclDenied(e.code, f"{e.reason}: {u.title} is {u.body['definition']['text']}",
                                e.acl_snapshot) from e

    mp.setattr(acl, "resolve", resolve)


def old_lists_are_good(mp) -> None:
    real = acl.resolve
    mp.setattr(acl, "resolve", lambda path, name, snapshot, **kw: real(
        path, name, snapshot, clock=lambda: acl.read_head(path)[1].synced_at))


# T1 and R2 run other processes, which see no patch: a copy of the package is broken for them

def broken_package(mp, name: str, old: str, new: str) -> None:
    broken, whole = Path(os.environ["BROKEN_PACKAGE"]), Path(adr_store.__file__).parent
    root = broken / "src"
    shutil.copytree(whole, root / "adr_store", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(whole.parents[1] / "config", broken / "config")
    file = root / "adr_store" / name
    text = file.read_text()
    assert text.count(old) == 1
    file.write_text(text.replace(old, new))
    mp.setenv("PYTHONPATH", f"{root}{os.pathsep}{os.environ.get('PYTHONPATH', '')}")


def in_no_order(mp) -> None:
    broken_package(mp, "curation/audit.py", "key=lambda f: (f.check, f.finding_id))",
                   "key=lambda f: hash(f.finding_id))")


def differs_each_time(mp) -> None:
    """A build that depends on more than the store and the decisions."""
    broken_package(mp, "curation/transform.py", "return base | closure_census(",
                   'return base | {"run": __import__("os").getpid()} | closure_census(')


def reports_in_no_order(mp) -> None:
    """The report of a curated build lists the documents as a set gives them."""
    broken_package(mp, "curation/transform.py", "return base | closure_census(",
                   'return base | {"docs": sorted(docs, key=hash)} | closure_census(')


def takes_too_long(mp) -> None:
    clock = iter(range(0, 10000, 61))
    mp.setattr(pb.time, "monotonic", lambda: next(clock))


# more of them, two or so for each criterion

def with_severity(check: str, severity: str):
    return lambda mp: _finds(mp, check, lambda found, ctx: [
        f.model_copy(update={"severity": severity}) for f in found])


def quotes_nothing(mp) -> None:
    _finds(mp, "dead_reference", lambda found, ctx: [f.model_copy(update={"evidence": [
        s.model_copy(update={"end": s.start, "quote": ""}) for s in f.evidence]}) for f in found])


def versions_that_meet_overlap(mp) -> None:
    def overlap(ctx, a, b):
        x, y = ctx.envelopes[a], ctx.envelopes[b]
        return all((p.valid_from or date.min) <= (q.valid_to or date.max)
                   for p, q in ((x, y), (y, x)))

    mp.setattr(validity, "overlap", overlap)


def forgets_the_scope(mp) -> None:
    """Two definitions of one term are in conflict wherever each holds."""
    def groups(ctx, key):
        units = [u for u in ctx.units if u.type == "concept" and conflicts.audited(ctx, u.doc_id)]
        by = {}
        for u in units:
            by.setdefault(u.body["pref_label"].casefold(), []).append(u)
        return {key(us[0]): us for us in by.values() if len(us) > 1}

    mp.setattr(conflicts, "_groups", groups)


def finds_one_too_many(mp) -> None:
    _finds(mp, "dead_reference", lambda found, ctx: [*found, *(f.model_copy(update={
        "finding_id": "1" * 64, "subject": f.subject | {"target_ref": "1 CFR 1.1"}})
        for f in found[:1])])


def a_waiver_hides_the_check(mp) -> None:
    real = audit._waived

    def waived(findings, waivers, docs):
        out = real(findings, waivers, docs)
        checks = {f.check for f in findings if f.finding_id in out}
        return {f.finding_id for f in findings if f.check in checks}

    mp.setattr(audit, "_waived", waived)


def finds_nothing_with_decisions(mp) -> None:
    real = audit._waived
    mp.setattr(audit, "_waived", lambda findings, waivers, docs: {
        f.finding_id for f in findings} if waivers else real(findings, waivers, docs))


def misses_no_rule(mp) -> None:
    real = gaps.miss_key
    mp.setattr(gaps, "miss_key",
               lambda e: None if e.get("tool") == "rule_lookup" else real(e))


def describes_a_tool_otherwise(mp) -> None:
    real = mcp_server.build_server

    def build(*a, **kw):
        server = real(*a, **kw)
        server._tool_manager._tools["search"].description += " More."
        return server

    mp.setattr(mcp_server, "build_server", build)


def finds_one_hit_less(mp) -> None:
    real = Tools.search

    @functools.wraps(real)
    def search(self, *a, **kw):
        r = real(self, *a, **kw)
        return dataclasses.replace(r, hits=r.hits[:-1])

    mp.setattr(Tools, "search", search)


def leaves_a_directory(mp) -> None:
    real = ca._withdraw

    def withdraw(path, *a):
        (path / "curation").mkdir(exist_ok=True)
        return real(path, *a)

    mp.setattr(ca, "_withdraw", withdraw)


def leaves_the_journal(mp) -> None:
    real = state._put
    mp.setattr(state, "_put", lambda path, data: None if path.name == "journal.json" else real(
        path, data))


def undoes_all_but_the_base(mp) -> None:
    real = state.recover

    def recover(path):
        out = real(path)
        if out == "undone":
            (path / "curation" / "base.json").unlink(missing_ok=True)
        return out

    mp.setattr(state, "recover", recover)


def an_agent_is_a_steward(mp) -> None:
    """Three guards are gone: the access lists, the list of stewards and the decision itself."""
    real = audit.caller_of

    def caller_of(path, name):
        if not (name or "").startswith("agent:"):
            return real(path, name)
        store = Store.open(path)
        return audit.Caller(name, frozenset(store.doc_ids()), True, store.snapshot_id)

    mp.setattr(audit, "caller_of", caller_of)
    rules = Stewards.model_construct(stewards=["agent:helper"], allow_self_approval=False)
    mp.setattr(decide, "read_stewards", lambda path: rules)
    mp.setattr(decide, "require_steward", lambda path, caller: rules)


def applies_what_is_open(mp) -> None:
    mp.setattr(ca, "approved_set", lambda path: DecisionSet(format_version="0.1", proposals=[
        Proposal.model_validate_json(p.read_bytes())
        for p in sorted((path / "curation" / "proposals").glob("*.json"))]))


def the_server_approves(mp) -> None:
    also(mcp_server, "build_server")(mp)


def waivers_leak(mp) -> None:
    """The report names what waivers settle that the caller cannot see."""
    real = audit._waived
    mp.setattr(audit, "_waived", lambda findings, waivers, docs: real(
        findings, waivers, docs) | {p.target["finding_id"] for p in waivers})


def an_answer_counts_the_gaps_of_all(mp) -> None:
    real = agent.report

    def report(path, *a):
        real(path, *a)
        raise CurationError(f"kept, as one of {len(gaps._records(path))}")

    mp.setattr(agent, "report", report)


def refuses_with_another_code(mp) -> None:
    mp.setattr(cli, "EXIT_LOAD_OR_STORE", 1)


def lists_of_the_future_are_good(mp) -> None:
    real = acl.resolve

    def resolve(path, *a, **kw):
        try:
            return real(path, *a, **kw)
        except acl.AclDenied as e:
            if "in the future" not in str(e):
                raise
            return real(path, *a, **kw | {"clock": lambda: acl.read_head(path)[1].synced_at})

    mp.setattr(acl, "resolve", resolve)


def prints_before_it_refuses(mp) -> None:
    real = audit.caller_of

    def caller_of(path, name):
        store = Store.open(path)
        print(store.source(store.doc_ids()[0]).title)
        return real(path, name)

    mp.setattr(audit, "caller_of", caller_of)


def holds_the_time(mp) -> None:
    broken_package(mp, "curation/audit.py", 'format_version="0.1", corpus=got.ctx.corpus',
                   'format_version="0.1", corpus=str(__import__("time").time())')


def names_its_path(mp) -> None:
    broken_package(mp, "curation/transform.py", "return base | closure_census(",
                   'return base | {"at": __import__("sys").argv[-1]} | closure_census(')


def adds_a_made_up_text(mp) -> None:
    """In an audit of what is superseded as well, each overlap names a text that nothing has."""
    _finds(mp, "version_overlap", lambda found, ctx: [f.model_copy(update={
        "finding_id": f"{'0' * 32}{f.finding_id[32:]}",
        "subject": f.subject | {"texts": sorted([*f.subject["texts"], "f" * 64])}})
        for f in found] if ctx.include_superseded else found)


def reading_approves(name: str):
    """A command that is there to read approves a proposal."""
    def break_it(mp) -> None:
        real = getattr(cli_curation, name)

        def broken(a):
            code = real(a)
            _approves(a.store)
            return code

        mp.setattr(cli_curation, name, broken)
    return break_it


def confirming_empties(mp) -> None:
    """A field that is confirmed loses its value, as one that is rejected does."""
    def confirm(work, good):
        for pid, p in good:
            work.body(p.target["unit_id"], [pid], **{p.target["field"]: {
                "value": None, "quotes": [], "status": None, "null_reason": "ungrounded"}})

    mp.setattr(transform, "_confirm", confirm)


def resolves_to_no_card(mp, card: bool = True) -> None:
    """A repaired reference names no card of its own (`card`), or the card cites none for it."""
    real = transform._resolve_refs

    def resolve(work, good, store):
        real(work, good, store)
        for pid, p in good:
            for u in [u for u in work.units.values() if u.type == "rule_card" and (
                    u.doc_id, u.canonical_ref) == (p.target["doc_id"], p.target["canonical_ref"])]:
                body = u.body
                if card:
                    body = body | {"cross_refs": [x | {"target_unit": None} if x[
                        "target_ref"] == p.target["target_ref"] else x for x in body["cross_refs"]]}
                else:
                    body = body | {"closure": [e for e in body["closure"] if e[
                        "relation"] != "cites" or not e["ref"].startswith(p.target["target_ref"])]}
                work.body(u.unit_id, [pid], **body)

    mp.setattr(transform, "_resolve_refs", resolve)


def withdrawing_changes_the_index(mp) -> None:
    real = ca._withdraw

    def withdraw(path, *a):
        out = real(path, *a)
        file = Path(path) / "index" / "active.json"
        file.write_text(json.dumps(json.loads(file.read_bytes()) | {"w": 0.25}))
        return out

    mp.setattr(ca, "_withdraw", withdraw)


def totals_with(name: str, when):
    """A command prints how much the whole store holds, but only when it is asked in one way."""
    def break_it(mp) -> None:
        real = getattr(cli_curation, name)

        def broken(a):
            code = real(a)
            if when(a):
                asked = (a.store / "log" / "retrieval.jsonl").read_text().splitlines()
                print(f"{len(asked)} lookup(s) in the store")
            return code

        mp.setattr(cli_curation, name, broken)
    return break_it


def asks_no_lists_with(name: str, when):
    """A command does not ask the access lists when it is asked in one way."""
    def break_it(mp) -> None:
        real = getattr(cli_curation, name)

        def broken(a):
            with pytest.MonkeyPatch.context() as inner:
                if when(a):
                    inner.setattr(audit, "caller_of",
                                  lambda path, name: audit.Caller(None, None, True, None))
                return real(a)

        mp.setattr(cli_curation, name, broken)
    return break_it


def chains_may_be_split(mp) -> None:
    mp.setattr(acl, "split_chain", lambda chains, docs: None)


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
    ("A4", resolves_to_another_dead_target, {"only": ("dead_reference",)}),
    ("A4", reviews_in_the_past, {"only": ("review_overdue",)}),
    ("A4", every_document_has_ended, {"only": ("open_ended",)}),
    ("A5", reports_no_gap, {}), ("A5", every_gap_is("open"), {}),
    ("A5", every_gap_is("closed"), {}), ("A5", finds_nothing_that_was_there, {}),
    ("R1", writes_when_nothing_is_approved, {"only": ("empty",)}),
    ("R1", builds_units_otherwise, {"only": ("builds",)}),
    ("R1", names_another_handle, {"only": ("handle",)}),
    ("R1", says_there_is_no_curation, {"only": ("handle",)}),
    ("R1", leaves_the_index_out, {"only": ("handle",)}),
    ("R1", changes_a_prompt, {"only": ("prompts",)}),
    ("R2", differs_each_time, {}), ("R2", does_not_go_back, {}),
    ("R2", reports_in_no_order, {}),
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
    ("S1", ids_leak, {"only": ("reports",)}),
    ("S1", totals_leak("_list"), {"only": ("reports",)}),
    ("S1", totals_leak("_gaps"), {"only": ("reports",)}),
    ("S2", a_refusal_quotes, {"only": ("curate list",)}),
    ("S2", everyone_may_read, {"only": ("audit --json",)}),
    ("S2", a_refusal_tells, {"only": ("curate list",)}),
    ("S2", old_lists_are_good, {"only": ("report_gap",)}),
    ("T1", in_no_order, {}), ("T1", takes_too_long, {}),
    ("A1", with_severity("dead_reference", "warning"), {"only": ("dead_reference",)}),
    ("A1", quotes_nothing, {"only": ("dead_reference",)}),
    ("A2", versions_that_meet_overlap, {"only": ("version_overlap",)}),
    ("A2", forgets_the_scope, {"only": ("definition_conflict",)}),
    ("A3", with_severity("open_ended", "warning"), {}), ("A3", finds_one_too_many, {}),
    ("A4", a_waiver_hides_the_check, {"only": ("stale_golden",)}),
    ("A4", finds_nothing_with_decisions, {"only": ("stale_golden",)}),
    ("A5", misses_no_rule, {}),
    ("R1", describes_a_tool_otherwise, {"only": ("before",)}),
    ("R1", finds_one_hit_less, {"only": ("before",)}),
    ("R1", leaves_a_directory, {"only": ("empty",)}),
    ("R2", names_its_path, {}),
    ("R3", leaves_the_journal, {}), ("R3", undoes_all_but_the_base, {}),
    ("N1", an_agent_is_a_steward, {"only": ("approve",)}),
    ("N1", applies_what_is_open, {"only": ("gates",)}),
    ("N1", the_server_approves, {"only": ("kb_propose over MCP",)}),
    ("S1", waivers_leak, {"only": ("reports",)}),
    ("S1", an_answer_counts_the_gaps_of_all, {"only": ("writes",)}),
    ("S2", refuses_with_another_code, {"only": ("curate show",)}),
    ("S2", lists_of_the_future_are_good, {"only": ("curate show",)}),
    ("S2", prints_before_it_refuses, {"only": ("gaps",)}),
    ("T1", holds_the_time, {}),
    ("A2", adds_a_made_up_text, {"only": ("version_overlap",)}),
    *(pytest.param("N1", reading_approves(f), {"only": (c,)}, id=f"N1-{c}") for f, c in (
        ("_audit", "audit"), ("_gaps", "gaps"), ("_list", "curate list"),
        ("_show", "curate show"))),
    ("A4", confirming_empties, {"only": ("unverified_field",)}),
    ("A4", resolves_to_no_card, {"only": ("dead_reference",), "n": 12}),
    pytest.param("A4", functools.partial(resolves_to_no_card, card=False), {
        "only": ("dead_reference",)}, id="A4-cites_no_card"),
    ("R2", withdrawing_changes_the_index, {}),
    *(pytest.param("S1", totals_with(f, when), {"only": (c,)}, id=f"S1-{name}")
      for f, when, c, name in (
        ("_propose", lambda a: True, "writes", "curate propose"),
        ("_audit", lambda a: a.save, "reports", "audit --save"),
        ("_gaps", lambda a: a.until, "reports", "gaps --until"),
        ("_audit", lambda a: a.checks and a.json, "reports", "audit --check --json"))),
    *(pytest.param("S2", asks_no_lists_with(f, when), {"only": (c,)}, id=f"S2-{c}")
      for f, when, c in (
        ("_gaps", lambda a: a.since, "gaps --since"),
        ("_audit", lambda a: a.include_superseded, "audit --include-superseded"),
        ("_list", lambda a: a.status, "curate list --status"))),
    *(pytest.param("S2", chains_may_be_split, {"only": (c,)}, id=f"S2-split-{c}")
      for c in ("curate list", "kb_propose"))]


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


# -- what is asked, and what is said of it ---------------------------------------------------------

def _subcommands(p: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return {k: v for a in p._actions if isinstance(a, argparse._SubParsersAction)
            for k, v in a.choices.items()}


def test_every_command_is_asked():
    """A command that is added to the parser has to be added to N1, S2 and, if it reads, S1."""
    top = _subcommands(cli._parser())
    for file in (cli_curation,):        # what `register` adds, and nothing else
        added = argparse.ArgumentParser().add_subparsers()
        file.register(added)
    assert set(added.choices) == {"audit", "gaps", "curate"}
    curate = set(_subcommands(top["curate"]))
    parsed = {"audit", "gaps", *(f"gaps {x}" for x in _subcommands(top["gaps"])),
              *(f"curate {x}" for x in curate)}

    def whole(name: str) -> str:
        return f"curate {name}" if name.split(" ")[0] in curate else name

    def commands(names) -> set[str]:
        return {whole(n).split(" --")[0] for n in names if n.split(" ")[0] not in cs.AGENT_TOOLS}

    own = {f"curate {x}" for x in pa.OF_THE_OPERATOR}
    assert commands(pa.WRITES) | set(pa.READS) | own == parsed | {"audit"}
    assert commands(pa.CLOSED) == parsed - own
    assert {" ".join(a[:2]) if a[0] == "curate" else a[0] for a in pl.REPORTS} == set(
        pa.READS) - {"curate show"}         # which the family "proposals" asks of each


def test_every_new_tool_is_asked(probe_env, monkeypatch):
    path, _ = probe_env("gov")

    def served(**on) -> set[str]:
        with monkeypatch.context() as mp:
            c = cc.curation_config().model_copy(update=on)
            mp.setattr(cc, "curation_config", lambda *a: c)
            server = mcp_server.build_server(path, cs.READER, all_layers=True)
            return {t.name for t in asyncio.run(server.list_tools())}

    off = dict.fromkeys(cs.AGENT_TOOLS, False)
    assert served(**dict.fromkeys(cs.AGENT_TOOLS, True)) - served(**off) == set(cs.AGENT_TOOLS)
    # and no other part of the settings switches a tool on
    assert {k for k, v in cc.curation_config() if isinstance(v, bool)} == set(cs.AGENT_TOOLS)


def test_one_fault_counts_once(probe_env, tmp_path):
    """The parts that can be stale are few: planted again in the next copy they are the same."""
    r = measure("A1", probe_env, tmp_path, "bench", n=20, only=("stale_part",))
    row = r.counts["checks"]["stale_part"]
    assert row["n"] == row["found"] <= 7 and row["n_below_20"] and row["copies"] > 1
    assert row["ended"] != "as many as asked" and f"n below 20: {row['n']}" in r.note


def test_what_a_planted_version_explains_of_the_versions_between(monkeypatch):
    """Only its own provision and texts, only what is valid beside it, and nothing of another
    planted fault."""
    def card(ref: str, text: str, doc: str) -> SimpleNamespace:
        return SimpleNamespace(type="rule_card", unit_id=f"{ref}/{doc}", canonical_ref=ref,
                               doc_id=doc, hashes={"text": text})

    def valid(start: int | None, end: int | None) -> SimpleNamespace:
        return SimpleNamespace(valid_from=start and date(start, 1, 1),
                               valid_to=end and date(end, 1, 1))

    # "old" never ended; "now" has the other text of the fault; "z" ended when "old" began
    ctx = SimpleNamespace(
        units=[card("1 CFR 2", "a", "old"), card("1 CFR 2", "b", "now"),
               card("1 CFR 2", "c", "between"), card("1 CFR 2", "z", "before"),
               card("1 CFR 2", "a", "again"), card("1 CFR 3", "a", "between"),
               card("1 CFR 4", "a", "between"), card("1 CFR 3", "a", "before")],
        envelopes={"old": valid(2010, None), "now": valid(2020, None), "between": valid(2015, 2020),
                   "again": valid(2012, 2015), "before": valid(None, 2010)})
    monkeypatch.setattr(pc, "load_audit_ctx", lambda *a, **kw: ctx)
    versions = pc._Versions(Path("copy"))
    p = cf.Planted("version_overlap", {"canonical_ref": "1 CFR 2", "texts": ["a", "b"]}, False)

    def found(check: str, **subject) -> SimpleNamespace:
        return SimpleNamespace(check=check, subject=subject)

    def twice(text: str, *ids: str) -> SimpleNamespace:
        return found("duplicate_unit", type="rule_card", text_sha256=text, unit_ids=list(ids))

    def overlap(ref: str, *texts: str) -> SimpleNamespace:
        return found("version_overlap", canonical_ref=ref, texts=list(texts))

    assert versions.explain(overlap("1 CFR 2", "a", "b", "c"), p)
    assert versions.explain(twice("a", "1 CFR 2/old", "1 CFR 2/again"), p)
    assert versions.explain(twice("a", "1 CFR 2/old", "1 CFR 3/between"), p)
    for other in (overlap("1 CFR 2", "a", "c"), overlap("1 CFR 3", "a", "b", "c"),
                  overlap("1 CFR 2", "a", "b", "z"), overlap("1 CFR 2", "a", "b", "c", "made up"),
                  twice("c", "1 CFR 2/between"), twice("a", "1 CFR 3/between", "1 CFR 4/between"),
                  twice("a", "1 CFR 2/old", "1 CFR 3/before"),
                  twice("a", "1 CFR 2/old", "1 CFR 2/nowhere"), found("open_ended", doc_id="x")):
        assert not versions.explain(other, p), other
    ends = cf.Planted("open_ended", {"doc_id": "x"}, False)
    assert not versions.explain(twice("a", "1 CFR 2/old", "1 CFR 2/again"), ends)


def test_a_limit_of_copies_is_not_called_what_the_corpus_holds(probe_env, tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "COPIES", 1)
    r = measure("A1", probe_env, tmp_path, "gov", n=20, only=("stale_golden",))
    row = r.counts["checks"]["stale_golden"]
    assert row["ended"] == "stopped after 1 copies" and row["n_below_20"]


def test_a_fault_that_was_not_found_before_its_repair_fails(probe_env, tmp_path, monkeypatch):
    finds_nothing("review_overdue")(monkeypatch)
    r = measure("A4", probe_env, tmp_path, only=("review_overdue",))
    row = r.counts["checks"]["review_overdue"]
    assert r.passed is False and (row["planted"], row["found"], row["gone"]) == (2, 0, 0)


def test_a_gate_without_a_golden_set_is_not_measured(probe_env, tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "UNITS_GOLD", {})
    r = measure("A4", probe_env, tmp_path)
    assert r.passed is None and "there is no golden set of units for gov" in r.note


@pytest.mark.parametrize("changes,said", [
    ({"before_src": None}, "the code from before Phase 6"),
    ({"before_id": "0" * 64}, "holds another than")])
def test_without_the_code_from_before_r1_is_not_measured(changes, said, probe_env, tmp_path):
    r = measure("R1", probe_env, tmp_path, only=("before",), **changes)
    assert r.passed is None and said in r.note


def test_an_error_has_content_only_where_something_was_looked_up(tmp_path):
    assert pl._looked_up([2, "", "error: there is no proposal 12"])
    path = tmp_path / "store"
    path.mkdir()
    with pytest.raises(CurationError, match="is not a steward of this store") as e:
        decide.require_steward(path, audit.Caller("user:a", frozenset(), False, None))
    assert not pl._looked_up([2, "", f"error: {e.value}"])
    assert not pl._looked_up([0, "there is no such thing", ""])


def test_what_the_old_code_replays_is_what_was_asked():
    """A prompt that only one of the two codes gives is an error, and no model is asked."""
    from adr_eval.llm import ModelError
    from adr_eval.probes.curation_before import Replies

    r = Replies(json.loads("{}"), name="stub", model="m")
    with pytest.raises(ModelError, match="does not give"):
        r.complete("s", "u", max_tokens=1)
