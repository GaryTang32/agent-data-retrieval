"""The measurements of the Phase 6 criteria on builds, moves and reports (spec §11): the same
decisions give the same store and can be taken back (R2), an interrupted move is finished or undone
(R3), and an audit gives the same bytes twice (T1). R1 is in `probes.curation_unchanged`."""

from __future__ import annotations

import json
import os
import pickle
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from adr_eval.probes.curation_decisions import drafts
from adr_eval.probes.curation_fresh import Fresh
from adr_eval.probes.curation_setup import (
    AS_OF,
    READER,
    STEWARD,
    Copy,
    Measured,
    NoAnswer,
    Options,
    Recipe,
    apply,
    approved,
    audited,
    by,
    command,
    decided,
    drop,
    file_proposal,
    gold_arguments,
    prepare,
    recipe,
)
from adr_store import handles
from adr_store.curation import apply as curation_apply
from adr_store.curation import state
from adr_store.curation.checks import load_audit_ctx
from adr_store.curation.gaps import QuietTools
from adr_store.curation.model import proposal_id
from adr_store.curation.state import Ids
from adr_store.curation.view import View
from adr_store.store import Store, StoreError
from adr_store.tools import ToolError

# -- R2: built again, and taken back ---------------------------------------------------------------

def rebuilt(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """R2: a decision set made on a copy, put in force and withdrawn there; and two stores made from
    the raw documents alone, each in a process of its own with another hash seed, with the same
    decisions put in force."""
    m = Measured({})
    c = prepare(store, work, "withdrawn", opts)
    path, like, was = c.path, recipe(c.path), state.serving(c.path)
    handle = _handle(path)
    n = _decide_some(c, 2, seed)
    m.counts["decisions"] = n
    gold = gold_arguments(c, opts)
    r = apply(c, opts, gold)
    m.counts["applied"] = r.moved and r.after != was and None not in (r.after.curation,
                                                                       r.after.units)
    m.counts["orphans"] = len(r.orphans)
    kept = work / "decisions"
    _copy_decisions(path, kept)
    for p in approved(path).proposals:
        decided(c, proposal_id(p), "withdraw")
    w = apply(c, opts, gold)
    now = state.serving(path)
    m.counts["withdrawn_ids_equal"] = w.moved and now == was
    if not m.counts["withdrawn_ids_equal"]:
        m.fail("withdrawing every decision gives other ids", was=vars(was), now=vars(now))
    after = _handle(path)
    m.counts["withdrawn_handle_equal"] = after == handle
    if after != handle:
        m.fail("withdrawing every decision gives another handle", was=handle, now=after)
    source = Store.open(path)
    copies: list[dict[str, str]] = []
    ids: list[Ids] = []
    for k in range(2):
        said = _in_a_process(source, work, k, c, like, kept, opts)
        ids.append(Ids(**said["ids"]))
        copies.append(said["files"])
        if not said["moved"]:
            m.fail("a fresh build does not take the decisions", flips=said["flips"])
    differ = sorted(f for f in copies[0].keys() | copies[1].keys()
                    if copies[0].get(f) != copies[1].get(f))
    m.counts |= {"fresh_ids_equal": ids[0] == ids[1], "files": len(copies[0]),
                 "files_different": len(differ),
                 "fresh_set_in_force": all(i.curation == r.after.curation for i in ids)}
    for f in differ:
        m.fail("two builds differ in a file", file=f)
    return m


def _handle(path: Path) -> dict:
    """The version of every part of the store that a call would use now."""
    return handles.current(path, Store.open(path).snapshot_id).model_dump(mode="json")


def _decide_some(c: Copy, n: int, seed: int) -> int:
    """Propose and approve `n` decisions of each kind that the copy can hold and a gate should let
    pass; how many."""
    ctx = load_audit_ctx(c.path, docs=None, as_of=AS_OF, read_golden=False)
    found = [f for f in audited(c.path)[0] if f.check != "stale_golden"]
    made = drafts(ctx, found, n, seed, gentle=True)
    view = View(c.path, c.caller(READER))
    for p in made:
        decided(c, file_proposal(c, by(p, READER), view))
    return len(made)


def _in_a_process(source: Store, work: Path, k: int, c: Copy, like: Recipe, kept: Path,
                  opts: Options) -> dict:
    """What `curation_fresh` says of the build number `k`, made in a process of its own: with one
    hash seed for both, an order that hangs on it would be the same."""
    from adr_eval.runner import REPO_ROOT

    path, asked, out = work / f"fresh-{k}", work / f"fresh-{k}.pickle", work / f"fresh-{k}.json"
    asked.write_bytes(pickle.dumps(Fresh(source.path, path, c, like, kept, opts)))
    r = subprocess.run([sys.executable, "-m", "adr_eval.probes.curation_fresh", str(asked),
                        str(out)], cwd=REPO_ROOT, capture_output=True, check=False,
                       env=os.environ | {"PYTHONHASHSEED": str(k + 1)})
    asked.unlink()
    if r.returncode:
        raise StoreError(f"a fresh build failed: {r.stderr.decode()[-3000:]}")
    said = json.loads(out.read_bytes())
    out.unlink()
    drop(path, opts)
    return said


def _copy_decisions(path: Path, to: Path) -> None:
    shutil.copytree(path / "curation" / "proposals", to / "proposals", dirs_exist_ok=True)
    shutil.copyfile(path / "curation" / "decisions.jsonl", to / "decisions.jsonl")


# -- R3: an interrupted move -----------------------------------------------------------------------

class _Stop(BaseException):
    """The process dies here. No `except Exception` catches it."""


@contextmanager
def _writes(before: Callable[[int], None]) -> Iterator[list[int]]:
    """Call `before(k)` before the k-th file that a move writes or deletes; how many there were."""
    count = [0]
    put, remove, unpin = state.write_atomic, state._remove, curation_apply._Apply.unpin

    def counted(real):
        def write(*args):
            k = count[0]
            count[0] += 1
            before(k)
            real(*args)
        return write

    state.write_atomic, state._remove = counted(put), counted(remove)
    curation_apply._Apply.unpin = lambda *a: None      # a process that died runs no `finally`
    try:
        yield count
    finally:
        state.write_atomic, state._remove = put, remove
        curation_apply._Apply.unpin = unpin


def _reading(path: Path, calls: list[tuple[str, dict]]) -> str:
    """What a reader gets now: the ids, the base, the handle, and the answers of the tools."""
    snapshot = Store.open(path).snapshot_id
    t = QuietTools(path)
    answers = []
    for name, args in calls:
        try:
            answers.append(getattr(t, name)(**args).to_dict())
        except ToolError as e:
            answers.append(str(e))
    return json.dumps([vars(state.serving(path)), str(state.serving_base(path, snapshot)[1]),
                       handles.current(path, snapshot).model_dump(), answers], sort_keys=True,
                      default=str)


def _refused(reading: str) -> list[str]:
    """What the lookups of a reading that were refused say."""
    return [a for a in json.loads(reading)[3] if isinstance(a, str)]


def interrupted(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """R3: `apply_set` stopped half way and run again; then the same joint move, there and back,
    stopped before each of its writes, with a reader before every write and the next command
    after."""
    m = Measured({"steps": 0, "stops": 0, "reads": 0, "mixed_reads": 0, "finished": 0, "undone": 0,
                  "wrong_after": 0})
    with m.asking():
        _interrupted(m, store, work, opts, seed)
    return m


def _interrupted(m: Measured, store: Path, work: Path, opts: Options, seed: int) -> None:
    c = prepare(store, work, "interrupted", opts)
    path = c.path
    _decide_some(c, 1, seed)
    old, gold = state.serving(path), gold_arguments(c, opts)
    labels = [p.change["label"] for p in approved(path).proposals if p.kind == "add_alias"]
    calls = [("define", {"term": x}) for x in labels] + [
        ("unit_search", {"query": x}) for x in labels[:1]]
    was = _reading(path, calls)
    if refused := _refused(was):
        raise NoAnswer(f"a lookup is refused before any move: {refused[0]}")

    def stop_at(k: int, reading: str) -> Callable[[int], None]:
        def before(i: int) -> None:
            _expect(path, calls, reading, m, step=i)
            if i == k:
                raise _Stop
        return before

    m.changed = True
    try:
        with _writes(stop_at(3, was)):
            apply(c, opts, gold)
        m.fail("the move of an apply has fewer than four writes")
    except _Stop:
        m.counts["stops"] += 1
    _expect(path, calls, was, m, step="stopped apply")
    try:
        r = apply(c, opts, gold)
    except StoreError as e:
        m.fail("an apply after a stopped one is refused", why=str(e))
        return
    new, base = state.serving(path), state.read_base(path)
    m.counts["apply_after_stop"] = (new == r.after and new != old and not
                                    (path / "curation" / "journal.json").exists())
    if not m.counts["apply_after_stop"] or base is None:
        m.fail("an apply after a stopped one does not finish it", now=vars(new))
        return
    is_ = _reading(path, calls)
    for why in _refused(is_):
        m.fail("a lookup is refused after the apply", why=why)
    m.counts["reads_tell_apart"] = json.loads(is_)[0] != json.loads(was)[0] and (
        json.loads(is_)[3] != json.loads(was)[3])
    ends = {"back": ((new, base, is_), (old, None, was)), "there": ((old, None, was),
                                                                    (new, base, is_))}
    with _writes(lambda k: None) as count:
        state.move(path, old, None)
        steps = count[0]
        state.move(path, new, base)
    m.counts["steps"] = steps
    for direction, ((from_, from_base, reading), (to, to_base, reached)) in ends.items():
        for k in range(steps):
            for lost in (False, True):
                _one_stop(c, k, lost, (from_, from_base, reading), (to, to_base, reached), calls,
                          stop_at(k, reading), m, direction)
        state.move(path, to, to_base)


def _one_stop(c: Copy, k: int, lost: bool, from_: tuple, to: tuple, calls: list, before: Callable,
              m: Measured, direction: str) -> None:
    """A move stopped before its write `k`, a reader, and the next command. `lost`: a build that the
    move goes to is gone, so that it must be undone."""
    path = c.path
    where = {"step": k, "direction": direction, "lost": lost}
    try:
        with _writes(before):
            state.move(path, to[0], to[1])
        m.fail("the move did not stop", **where)
    except _Stop:
        m.counts["stops"] += 1
    _expect(path, calls, from_[2], m, **where)
    begun = (path / "curation" / "journal.json").exists()
    manifest = next((path / "units").glob(f"*/units-{to[0].units[:16]}.json"))
    if lost:
        manifest.rename(manifest.with_suffix(".away"))
    try:
        _next_command(c)
    finally:
        if lost:
            manifest.with_suffix(".away").rename(manifest)
    want = to if begun and not lost else from_
    m.counts["finished" if want is to else "undone"] += begun
    settled = not (path / "curation" / "journal.json").exists()
    if not settled:
        m.fail("the next command leaves the move unfinished", **where)
    if _expect(path, calls, want[2], m, after=True, **where) and settled:
        # back to where the next stop begins, whatever this one left
        if want is to:
            state.move(path, from_[0], from_[1])
        return
    m.counts["wrong_after"] += 1
    (path / "curation" / "journal.json").unlink(missing_ok=True)
    state.move(path, from_[0], from_[1])


def _next_command(c: Copy) -> None:
    """A command of a steward that writes nothing of its own: it is refused, for its proposal does
    not hold, after it settled what an earlier one left."""
    command("curate", "propose", "review", "--store", c.fresh(), "--as", STEWARD, "--target", "{}")


def _expect(path: Path, calls: list, want: str, m: Measured, **where) -> bool:
    m.counts["reads"] += 1
    try:
        got = _reading(path, calls)
    except Exception as e:      # noqa: BLE001 - whatever stops a reader is a failure
        got = f"{type(e).__name__}: {e}"
    if got != want:
        m.counts["mixed_reads"] += 1
        m.fail("a reader does not get one consistent set of ids", got=got[:2000], **where)
    return got == want


# -- T1: the same report ---------------------------------------------------------------------------

def audit_twice(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """T1: `adr audit --json` of the store itself in two processes, with other hash seeds."""
    out, seconds = [], []
    m = Measured({})
    for k in (1, 2):
        began = time.monotonic()
        r = subprocess.run([sys.executable, "-m", "adr_store.cli", "audit", "--store", str(store),
                            "--as-of", AS_OF.isoformat(), "--json"], capture_output=True,
                           env=os.environ | {"PYTHONHASHSEED": str(k)}, check=False)
        seconds.append(round(time.monotonic() - began, 1))
        out.append(r.stdout)
        if r.returncode:
            m.fail("the audit failed", code=r.returncode, why=r.stderr.decode()[-2000:])
    m.counts |= {"identical": out[0] == out[1] and bool(out[0]), "bytes": len(out[0]),
                 "seconds": seconds, "ran": not m.failures}
    if out[0] != out[1]:
        m.fail("the two reports differ")
        for k, data in enumerate(out, 1):
            (work / f"report-{k}.json").write_bytes(data)
    if out[0] and not m.failures:
        m.counts["findings"] = len(json.loads(out[0])["findings"])
    return m

