"""The joint HEAD state of curation, units and graph (Phase 6 spec §8, criterion R3): one
consistent set of ids for every reader, whatever a move is doing or wherever it stopped. Small
hand-made stores under `tmp_path`: `state.py` reads manifests only by their hash."""

import errno
import hashlib
import subprocess
import sys
import threading
from itertools import combinations_with_replacement

import pytest

from adr_store.curation import model as cm
from adr_store.curation import state as st
from adr_store.curation.state import (
    Base,
    CurationStateError,
    Ids,
    curated_overlay_path,
    in_force,
    load_set,
    move,
    read_base,
    recover,
    serving,
    write_set,
)
from adr_store.store import StoreError

SNAP, OTHER = "5" * 64, "6" * 64


@pytest.fixture(autouse=True)
def _no_fsync(monkeypatch):
    """A move forces about 15 writes to disk, slow on a busy machine; that it does so, and in
    which order, is `test_journal_is_durable...`'s subject."""
    monkeypatch.setattr(st.os, "fsync", lambda fd: None)


def journal(s):
    return s / "curation" / "journal.json"


def put_units(s, body: bytes) -> str:
    uid = hashlib.sha256(body).hexdigest()
    path = s / "units" / SNAP / f"units-{uid[:16]}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return uid


def put_graph(s, body: bytes) -> str:
    gid = hashlib.sha256(body).hexdigest()
    path = s / "graph" / "builds" / gid / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return gid


def decision_set(label="alias") -> cm.DecisionSet:
    return cm.DecisionSet(format_version="0.1", proposals=[cm.Proposal(
        format_version="0.1", kind="add_alias", target={"unit_id": "u1"},
        change={"label": label}, evidence=[], answers=None, proposer="user:ann", via="cli",
        proposed_at="2026-12-28T10:00:00Z", reason=None)])


class Case:
    """A store serving uncurated builds (OLD), with a curated set and builds ready (NEW)."""

    def __init__(self, tmp_path):
        self.s = tmp_path / "store"
        self.old = Ids(None, put_units(self.s, b"units 0\n"), put_graph(self.s, b"graph 0\n"))
        (self.s / "units" / "HEAD").write_text(f"{self.old.units}\n")
        (self.s / "graph" / "HEAD").write_text(f"{self.old.graph}\n")
        self.new = Ids(write_set(self.s, decision_set()), put_units(self.s, b"units 1\n"),
                       put_graph(self.s, b"graph 1\n"))
        self.base = Base(SNAP, self.old.units, self.old.graph)

    def files(self) -> dict[str, bytes]:
        """Every file but the two that outlive a move: its token and the lock."""
        return {rel: p.read_bytes() for p in sorted(self.s.rglob("*")) if p.is_file()
                and (rel := str(p.relative_to(self.s))) not in ("curation/MOVE", "curation/lock")}

    def token(self) -> bytes:
        return (self.s / "curation" / "MOVE").read_bytes()

    def apply(self) -> None:
        move(self.s, self.new, self.base)

    def withdraw(self) -> None:
        move(self.s, self.old, None)

    def undo(self) -> None:
        """Recover from a stopped apply whose graph build is gone; the build is put back."""
        manifest = self.s / "graph" / "builds" / self.new.graph / "manifest.json"
        data = manifest.read_bytes()
        manifest.unlink()
        try:
            assert recover(self.s) == "undone"
        finally:
            manifest.write_bytes(data)


@pytest.fixture
def case(tmp_path):
    return Case(tmp_path)


class Stop(BaseException):
    """A process that dies: nothing in the code under test may catch it."""


def stop_before(m, step: int, error=Stop) -> list[str]:
    """Raise `error` (default: die) instead of doing write or deletion number `step` (from 0) of
    `state.py`; returns the list of steps done, filled as they happen."""
    done: list[str] = []

    def wrap(real):
        def run(path, *a):
            if len(done) == step:
                raise error
            real(path, *a)
            done.append(path.name)
        return run

    m.setattr(st, "write_atomic", wrap(st.write_atomic))
    m.setattr(st, "_remove", wrap(st._remove))
    return done


def stopped_move(step, s, new, base) -> None:
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, step)
        with pytest.raises(Stop):
            move(s, new, base)


def test_module_imports_no_other_store_module():
    code = ("import sys, adr_store.curation.state as s\n"
            "print(*sorted(m for m in sys.modules if m.startswith('adr_store.')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    base = subprocess.run([sys.executable, "-c", code.replace("curation.state", "store")],
                          capture_output=True, text=True, check=True)
    assert set(out.stdout.split()) - set(base.stdout.split()) == {
        "adr_store.curation", "adr_store.curation.model", "adr_store.curation.state"}


# -- reading ---------------------------------------------------------------------------------

def test_serving_without_a_curation_dir_reads_the_heads_and_creates_nothing(tmp_path):
    s = tmp_path / "store"
    u, g = put_units(s, b"u\n"), put_graph(s, b"g\n")
    (s / "units" / "HEAD").write_text(f"{u}\n")
    (s / "graph" / "HEAD").write_text(f"{g}\n")
    assert serving(s) == Ids(None, u, g)
    assert read_base(s) is None and in_force(s, SNAP) is None and recover(s) == "none"
    assert not (s / "curation").exists()


def test_serving_a_store_without_builds_names_none(tmp_path):
    assert serving(tmp_path) == Ids(None, None, None)
    assert list(tmp_path.iterdir()) == []


def test_in_force_is_none_for_another_snapshot(case):
    move(case.s, case.new, case.base)
    assert in_force(case.s, SNAP) == case.new.curation
    assert in_force(case.s, OTHER) is None


@pytest.mark.parametrize("name", ["HEAD", "base.json", "journal.json"])
def test_damaged_state_file_is_refused_not_read_as_absent(case, name):
    move(case.s, case.new, case.base)
    (case.s / "curation" / name).write_bytes(b'{"old"')
    with pytest.raises(CurationStateError, match=name):
        serving(case.s)


def test_reader_gives_up_when_the_heads_never_settle(case, monkeypatch):
    n = iter(range(1000))
    monkeypatch.setattr(st, "_read_files", lambda s: (str(next(n)),))
    with pytest.raises(CurationStateError, match="20"):
        serving(case.s)
    assert next(n) == 40


# -- decision sets ---------------------------------------------------------------------------

def test_set_is_written_once_and_loads_back(case):
    s, d = case.s, decision_set("other")
    cid = write_set(s, d)
    assert cid == cm.curation_id(d) and load_set(s, cid) == d
    path = s / "curation" / "sets" / f"{cid}.json"
    assert path.read_bytes() == cm.canonical(d)
    before = path.stat().st_mtime_ns
    assert write_set(s, d) == cid and path.stat().st_mtime_ns == before


def test_damaged_set_is_refused(case):
    cid = case.new.curation
    path = case.s / "curation" / "sets" / f"{cid}.json"
    data = path.read_bytes()
    path.write_bytes(data.replace(b"alias", b"aliaz", 1))
    with pytest.raises(CurationStateError, match="hash"):
        load_set(case.s, cid)
    with pytest.raises(CurationStateError, match="not replaced"):
        write_set(case.s, decision_set())
    path.unlink()
    with pytest.raises(CurationStateError, match="missing"):
        load_set(case.s, cid)
    assert issubclass(CurationStateError, StoreError)


@pytest.mark.parametrize("bad", ["", "../HEAD", "A" * 64, "a" * 63, "a" * 64 + "\n"])
def test_a_text_that_is_no_id_is_no_path(case, bad):
    with pytest.raises(CurationStateError, match="not a curation id"):
        load_set(case.s, bad)
    with pytest.raises(CurationStateError, match="not a curation id"):
        curated_overlay_path(case.s, SNAP, bad, "b" * 64)
    with pytest.raises(CurationStateError, match="not a curation id"):
        curated_overlay_path(case.s, SNAP, "b" * 64, bad)


def test_curated_overlay_path(case):
    cid = case.new.curation
    assert curated_overlay_path(case.s, SNAP, cid, "b" * 64) == (
        case.s / "applicability" / SNAP / f"curated-{cid[:16]}-{'b' * 16}.json")
    for bad in ("", "..", "a/b"):
        with pytest.raises(CurationStateError, match="snapshot"):
            curated_overlay_path(case.s, bad, cid, "b" * 64)


# -- moving ----------------------------------------------------------------------------------

def test_move_sets_all_three_heads_and_the_base(case):
    move(case.s, case.new, case.base)
    assert serving(case.s) == case.new and read_base(case.s) == case.base
    for part, want in zip(("curation", "units", "graph"),
                          (case.new.curation, case.new.units, case.new.graph), strict=True):
        assert (case.s / part / "HEAD").read_text() == f"{want}\n"
    assert not journal(case.s).exists() and recover(case.s) == "none"


def test_each_move_leaves_its_own_token(case):
    tokens = []
    for go in (case.apply, case.withdraw, case.apply):
        go()
        tokens.append(case.token())
    stopped_move(3, case.s, case.old, None)
    tokens.append(case.token())
    assert recover(case.s) == "finished" and case.token() == tokens[-1]
    assert len(set(tokens)) == 4


def test_an_undone_move_leaves_its_token_not_the_earlier_one(case):
    case.apply()
    case.withdraw()
    earlier = case.token()
    for steps in (1, 3):                # stopped before, and after, it wrote its token
        stopped_move(steps, case.s, case.new, case.base)
        case.undo()
        assert serving(case.s) == case.old and case.token() != earlier
        earlier = case.token()


def test_a_set_without_a_base_is_refused(case):
    before = case.files()
    with pytest.raises(CurationStateError, match="base"):
        move(case.s, case.new, None)
    assert case.files() == before


def test_moving_back_restores_the_store_byte_for_byte(case):
    before = case.files()
    move(case.s, case.new, case.base)
    move(case.s, case.old, None)
    assert serving(case.s) == case.old and read_base(case.s) is None
    assert case.files() == before


def test_a_store_without_a_graph_moves_and_gets_none(case):
    (case.s / "graph" / "HEAD").unlink()
    for p in sorted((case.s / "graph").rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    (case.s / "graph").rmdir()
    new, base = Ids(case.new.curation, case.new.units, None), Base(SNAP, case.old.units, None)
    move(case.s, new, base)
    assert serving(case.s) == new and read_base(case.s) == base
    assert not (case.s / "graph").exists()


def test_move_naming_a_manifest_that_is_not_there_is_refused(case):
    before = case.files()
    for new in (Ids("a" * 64, case.new.units, case.new.graph),
                Ids(case.new.curation, "a" * 64, case.new.graph),
                Ids(case.new.curation, case.new.units, "../builds")):
        with pytest.raises(CurationStateError, match="missing or altered"):
            move(case.s, new, case.base)
    assert case.files() == before


def test_move_over_an_unfinished_move_is_refused(case):
    stopped_move(2, case.s, case.new, case.base)
    before = case.files()
    with pytest.raises(CurationStateError, match="unfinished"):
        move(case.s, case.old, None)
    assert case.files() == before


@pytest.mark.parametrize("stop_after", range(7))  # steps done before the process dies
@pytest.mark.parametrize("direction", ["apply", "withdraw"])
def test_stop_at_each_step_serves_old_ids_then_recovers(stop_after, direction, case):
    old, new, old_base, new_base = case.old, case.new, None, case.base
    if direction == "withdraw":
        move(case.s, new, new_base)
        old, new, old_base, new_base = new, old, new_base, None
    stopped_move(stop_after, case.s, new, new_base)
    assert serving(case.s) == old and read_base(case.s) == old_base
    assert in_force(case.s, SNAP) == old.curation
    if stop_after == 0:                 # the journal is the commit point: nothing was begun
        assert not journal(case.s).exists()
        assert recover(case.s) == "none" and serving(case.s) == old
        return
    assert journal(case.s).exists()
    assert recover(case.s) == "finished"
    assert serving(case.s) == new and read_base(case.s) == new_base
    assert not journal(case.s).exists() and recover(case.s) == "none"


@pytest.mark.parametrize("step", range(7))
def test_a_move_that_cannot_write_says_what_it_left(step, case):
    """Not begun, or pending and what finishes it; the store says the same."""
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, step, OSError(errno.ENOSPC, "No space left on device"))
        with pytest.raises(CurationStateError, match="No space left on device") as e:
            case.apply()
    said = str(e.value)
    assert ("nothing was moved" in said) == (step == 0) == (not journal(case.s).exists())
    assert ("pending" in said and "adr curate apply" in said) == (step > 0)
    assert serving(case.s) == case.old
    assert recover(case.s) == ("finished" if step else "none")


def test_a_move_that_fails_after_its_last_write_is_not_called_pending(case, monkeypatch):
    """The journal is deleted, and only that this is on disk is not sure."""
    real = st.sync_path

    def fails(path):
        real(path)
        if path == case.s / "curation" and serving(case.s) == case.new:
            raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(st, "sync_path", fails)
    with pytest.raises(CurationStateError, match="move is made.*Input/output error") as e:
        case.apply()
    assert "pending" not in str(e.value) and "nothing was moved" not in str(e.value)
    assert serving(case.s) == case.new and not journal(case.s).exists()


def test_a_move_has_the_seven_steps_the_stop_test_covers(case):
    with pytest.MonkeyPatch.context() as m:
        done = stop_before(m, 99)
        move(case.s, case.new, case.base)
    assert len(done) == 7
    assert done[1:] == ["MOVE", "HEAD", "HEAD", "HEAD", "base.json", "journal.json"]


@pytest.mark.parametrize("part", ["curation", "units", "graph"])
@pytest.mark.parametrize("damage", ["missing", "altered"])
def test_recover_undoes_when_a_new_manifest_is_missing(part, damage, case):
    before = case.files()
    stopped_move(6, case.s, case.new, case.base)      # every HEAD moved, journal still there
    path = {"curation": case.s / "curation" / "sets" / f"{case.new.curation}.json",
            "units": case.s / "units" / SNAP / f"units-{case.new.units[:16]}.json",
            "graph": case.s / "graph" / "builds" / case.new.graph / "manifest.json"}[part]
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b" ")
    assert recover(case.s) == "undone" and serving(case.s) == case.old
    assert read_base(case.s) is None and not journal(case.s).exists()
    changed = str(path.relative_to(case.s))
    assert ({k: v for k, v in case.files().items() if k != changed}
            == {k: v for k, v in before.items() if k != changed})


@pytest.mark.parametrize("stop_after", range(6))      # of the six steps with a journal in place
@pytest.mark.parametrize("outcome", ["finished", "undone"])
def test_recover_that_is_stopped_can_run_again(outcome, stop_after, case):
    stopped_move(4, case.s, case.new, case.base)
    if outcome == "undone":
        (case.s / "graph" / "builds" / case.new.graph / "manifest.json").unlink()
    with pytest.MonkeyPatch.context() as m:
        stop_before(m, stop_after)
        with pytest.raises(Stop):
            recover(case.s)
    assert serving(case.s) == case.old and read_base(case.s) is None
    assert recover(case.s) == outcome
    assert (serving(case.s), read_base(case.s)) == (
        (case.new, case.base) if outcome == "finished" else (case.old, None))
    assert not journal(case.s).exists()


def test_recover_waits_for_a_running_move(case):
    """The move, in this process, is paused after `curation/HEAD`; `recover` runs in another."""
    code = ("import pathlib, sys\nfrom adr_store.curation import state\n"
            "print('ready', flush=True)\nprint(state.recover(pathlib.Path(sys.argv[1])))")
    other = []

    def pause(path, data, real=st.write_atomic):
        real(path, data)
        if path == case.s / "curation" / "HEAD":
            p = subprocess.Popen([sys.executable, "-c", code, str(case.s)],
                                 stdout=subprocess.PIPE, text=True)
            other.append(p)
            assert p.stdout.readline() == "ready\n"
            with pytest.raises(subprocess.TimeoutExpired):
                p.wait(timeout=1)
            assert journal(case.s).exists()

    with pytest.MonkeyPatch.context() as m:
        m.setattr(st, "write_atomic", pause)
        try:
            case.apply()
            out, _ = other[0].communicate(timeout=60)
        finally:
            for p in other:
                p.kill()
                p.wait()
    assert out == "none\n" and other[0].returncode == 0
    assert serving(case.s) == case.new


def test_journal_is_durable_before_a_head_moves_and_is_deleted_last(case, monkeypatch):
    events: list[tuple[str, str]] = []

    def log(name, real):
        def run(path, *a):
            real(path, *a)
            events.append((name, str(path.relative_to(case.s))))
        return run

    synced: list[int] = []
    monkeypatch.setattr(st.os, "fsync", synced.append)
    for f in ("write_atomic", "sync_path", "_remove"):
        monkeypatch.setattr(st, f, log(f, getattr(st, f)))
    move(case.s, case.new, case.base)
    # the journal's bytes are on disk before it gets its name, and its name before any HEAD moves
    assert events[:8] == [("write_atomic", "curation/journal.json.part"),
                          ("sync_path", "curation/journal.json.part"), ("sync_path", "curation"),
                          ("sync_path", "."), ("write_atomic", "curation/MOVE"),
                          ("sync_path", "curation/MOVE"), ("sync_path", "curation"),
                          ("write_atomic", "curation/HEAD")]
    gone = events.index(("_remove", "curation/journal.json"))
    for rel in ("curation/HEAD", "units/HEAD", "graph/HEAD", "curation/base.json"):
        at = events.index(("write_atomic", rel))
        assert at < events.index(("sync_path", rel)) < gone
        assert ("sync_path", rel.rsplit("/", 1)[0]) in events[at:gone]
    assert events[gone:] == [("_remove", "curation/journal.json"), ("sync_path", "curation")]
    assert len(synced) == sum(e[0] == "sync_path" for e in events)


# A reading that no move disturbs opens 13 files: 0 journal, 1 token, 2-5 files (the three HEADs
# and the base), 6 journal, 7-10 files, 11 token, 12 journal.
READS = 13


def read_during(case, plan) -> tuple[Ids, Base | None]:
    """`read_state`, with each (n, action) of `plan` done just before it opens file number n."""
    real, opened = st.read_bytes, 0

    def read(path):
        nonlocal opened
        n, opened = opened, opened + 1
        st.read_bytes = real                # the actions' own reads are not counted
        try:
            for at, action in plan:
                if at == n:
                    action()
        finally:
            st.read_bytes = read
        return real(path)

    st.read_bytes = read
    try:
        return st.read_state(case.s)
    finally:
        st.read_bytes = real


def test_undisturbed_reading_opens_the_files_the_plans_count_on(case, monkeypatch):
    opened, real = [], st.read_bytes
    monkeypatch.setattr(st, "read_bytes", lambda p: opened.append(p.name) or real(p))
    serving(case.s)
    files = ["HEAD", "HEAD", "HEAD", "base.json"]
    assert opened == ["journal.json", "MOVE", *files, "journal.json", *files, "MOVE",
                      "journal.json"]
    assert len(opened) == READS


def test_reading_interleaved_with_a_move_at_every_point_is_never_a_mix(case):
    """The first `steps` of a move before one file of the reading, the rest, finished or undone by
    `recover`, before a later one."""
    want = {(case.old, None), (case.new, case.base)}
    seen = set()
    for steps in range(1, 7):
        def begin(n=steps):
            stopped_move(n, case.s, case.new, case.base)
        for at, then in combinations_with_replacement(range(READS), 2):
            for end in (lambda: recover(case.s), case.undo):
                got = read_during(case, [(at, begin), (then, end)])
                assert got in want, (steps, at, then)
                seen.add(got)
                recover(case.s)
                case.withdraw()
    assert seen == want


@pytest.mark.parametrize("at", [
    (3, 7, 8),      # both readings: no curation id, but the new units, graph and base
    (4, 7, 9),      # both readings: the old units with the new graph
])
def test_moves_that_leave_the_same_mix_twice_are_noticed(at, case):
    plan = list(zip(at, (case.apply, case.withdraw, case.apply), strict=True))
    assert read_during(case, plan) == (case.new, case.base)


def test_three_moves_within_a_reading_are_never_a_mix(case):
    want = {(case.old, None), (case.new, case.base)}
    for at in combinations_with_replacement(range(READS), 3):
        plan = list(zip(at, (case.apply, case.withdraw, case.apply), strict=True))
        assert read_during(case, plan) in want, at
        case.withdraw()


def test_undone_moves_that_leave_the_same_mix_twice_are_noticed(case):
    """Both readings find the new units with the old graph: a move stopped after `units/HEAD` and
    undone, twice. Putting the earlier token back on an undo would hide both."""
    def begin():
        stopped_move(4, case.s, case.new, case.base)

    case.apply()
    case.withdraw()
    # curation/HEAD is read before each move begins, so it says "none" both times
    plan = [(3, begin), (6, case.undo), (8, begin), (11, case.undo)]
    assert read_during(case, plan) == (case.old, None)


def test_reader_racing_a_move_never_sees_a_mix(case):
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)         # many thread switches inside each reading
    errors: list[BaseException] = []
    stop = threading.Event()

    def mover():
        try:
            for i in range(200):
                new, base = (case.new, case.base) if i % 2 == 0 else (case.old, None)
                move(case.s, new, base)
        except BaseException as e:      # reported by the main thread
            errors.append(e)
        finally:
            stop.set()

    t = threading.Thread(target=mover)
    t.start()
    seen: set[Ids] = set()
    applied: set[str | None] = set()
    try:
        while not stop.is_set():
            seen.add(serving(case.s))
            applied.add(in_force(case.s, SNAP))
    finally:
        t.join()
        sys.setswitchinterval(interval)
    assert not errors
    assert seen == {case.old, case.new}
    assert applied == {None, case.new.curation}
