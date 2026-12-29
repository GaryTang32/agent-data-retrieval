"""The measurements of the Phase 6 criteria on builds, moves and reports (spec §11): no decisions
change nothing (R1), the same decisions give the same store and can be taken back (R2), an
interrupted move is finished or undone (R3), and an audit gives the same bytes twice (T1)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import adr_eval
import adr_store
from adr_eval.corpora.base import Document
from adr_eval.corpora.extract import extract_text
from adr_eval.probes import curation_faults as cf
from adr_eval.probes.curation_decisions import drafts
from adr_eval.probes.curation_setup import (
    AS_OF,
    READER,
    STEWARD,
    Copy,
    Measured,
    Options,
    ProbeError,
    apply,
    approved,
    audited,
    build_all,
    by,
    command,
    decided,
    digests,
    drop,
    file_proposal,
    gold_arguments,
    prepare,
    rebuild_units,
    recipe,
)
from adr_store import acl, handles
from adr_store.curation import apply as curation_apply
from adr_store.curation import state
from adr_store.curation.checks import load_audit_ctx
from adr_store.curation.gaps import QuietTools
from adr_store.curation.model import proposal_id
from adr_store.curation.state import Ids
from adr_store.curation.view import View
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.overlay import load_graph_manifest, write_graph
from adr_store.store import Store, StoreError
from adr_store.tools import ToolError
from adr_store.units.overlay import load_units_manifest


def ingest(s: Store, of: Store, doc_id: str) -> None:
    """Add a document of the store `of` to `s`, its text extracted again from its raw bytes. What
    the PDF reader warns of is not printed: it quotes the file."""
    source = of.source(doc_id)
    raw = (of.path / "blobs" / doc_id[:2] / doc_id).read_bytes()
    log = logging.getLogger("pypdf")
    was = log.level
    log.setLevel(logging.ERROR)
    try:
        text = extract_text(raw, source.format)
    finally:
        log.setLevel(was)
    s.add(Document(hashlib.sha256(raw).hexdigest(), text, source.format, source.source_version,
                   source.uri), raw, source.license)


# -- R1: no decisions, no change -------------------------------------------------------------------

# the SHA-256 of every prompt, and of the tool documentation in the prompts of the Phase 5 agents,
# at d6e2f68, the commit before Phase 6
PROMPTS = {
    "adr_eval/answer/prompts/answer.txt":
        "291ed9cc8d09274d0cfcce9f29ba16f7f61b33eac2eb10c9f0f9f082457d2943",
    "adr_eval/answer/prompts/query_gen.txt":
        "249b0449466325d45b4c05813b8fbff7bf108070bb816feaf72cffc88d5997c6",
    "adr_eval/answer/prompts/query_gen_tables.txt":
        "c6807021aa8db44cb2b21fcd685533cc2677f5f0f5167257e741c782f4e11292",
    "adr_eval/golden/prompts/count_filter.txt":
        "167e83cce48082635fb8ca87f7ef8608adcfd26a6543bad6cbdde5a2dbe60c2c",
    "adr_eval/golden/prompts/evidence_only.txt":
        "d5434a2b0c636c47353f2b3a7748aadba9413c836bdb718e6e127b17f2f70e78",
    "adr_eval/golden/prompts/extractive.txt":
        "b7c16f4fd8279744efb343bad9bb84f75722193c62d0e0de42a1e41d427497bd",
    "adr_eval/golden/prompts/graph_question.txt":
        "8a047bd1df307edfdc6b32b189ef5a96b85e743e2648fba4d8d4191c776bbd19",
    "adr_eval/golden/prompts/insufficient.txt":
        "e0a7d659c8185b016e86f6853130fd456700583cd4f85550aaa797624e7623ff",
    "adr_eval/golden/prompts/policy_asof.txt":
        "a10e338941d2686ea53d3bf7fe8bae727af23ef8c6eefd6423b8912bc4f77ade",
    "adr_eval/golden/prompts/procedure_question.txt":
        "d8a9aead1b84f379fe396e8fca3f037af87bc177bc340346d612c865bcc87158",
    "adr_eval/golden/prompts/rule_question.txt":
        "cc8d444062528de0422a5013630a87ef24ca07b53faf8f2f1c74ea02d5ab9657",
    "adr_eval/golden/prompts/tables_question.txt":
        "b010a09d5f6688c0174f98342759209280a74741c4ac169485f4811dbb324305",
    "adr_eval/prompts/graph_agent.txt":
        "4435103aa4ad015d929c9d4a474ef11b2793ac8c0ac52c42918745c0c0c51c6a",
    "adr_eval/prompts/nav_agent.txt":
        "bd771b165bebb4ef794861005c0f3dc54ba2fc590ef300df52f238cfce58b98a",
    "adr_eval/scoring/prompts/judge.txt":
        "fc9ac3a40405d5fbdacdb950026fae35cb79c4fbcfe7737020a95e8508c3d7f2",
    "adr_eval/sim/prompts/agent.txt":
        "ef4147c370b6ceecb9cc5506d5af67d08313decaaf37e9f061ad18f24951f4d5",
    "adr_store/tables/prompts/extract.txt":
        "cce16cc4b8afbe28b3342063f961b255066409cbcf39272f0c854b84d6e941ef",
    "adr_store/tables/prompts/second_pass.txt":
        "1789ecb7a6aa255422243966a1e588a35fb901f46e197e107dca429a5bbd9892",
    "adr_store/units/prompts/binding_review.txt":
        "4150fdb57ae0b0405b4f5a6c7be4b83cbe366b3b7a5e8c611edcdcad423fcca8",
    "adr_store/units/prompts/procedure_compile.txt":
        "492363c218a509571364d741839ec7f5bad427db3b142c0763f49dc9a2f26e7e",
    "adr_store/units/prompts/rule_enrich.txt":
        "8e6a4f89e0e2803e6f9afa52701c249f3a4e8ec34dbb81e551e57560404b47ab",
}
TOOL_LISTS = {
    "G graph":
        "2461caa5a162a95596e1032a22aba3bf363728e6330a29e66543cb0677b99133",
    "G flat":
        "c60e389d35404dfe9c37ba1d2b11a68fadb89fb9a1a86748699a02f9f6d90493",
    "N tree":
        "3db8ed300ab6b6c74a98f4fa05cac31327fdf602a938b13e245c674957ac184f",
    "N flat":
        "017d69d5e414d9e78806d1d1186b1482f09eec4a8c1e9f36d27876fb7571a613",
}
ROW_SYSTEMS = ("p4-units", "p2-default")
_SAME = ("corpus", "system", "split", "golden_sha256", "lexical_only", "caller", "depth", "budget")


def _prompts(path: Path, m: Measured) -> None:
    """Whether every prompt is what it was before Phase 6. One that is new is no change."""
    from adr_eval import agent5

    now = {}
    for package in (adr_eval, adr_store):
        root = Path(package.__file__).parent
        now |= {f"{root.name}/{p.relative_to(root).as_posix()}": hashlib.sha256(
            p.read_bytes()).hexdigest() for p in root.rglob("prompts/*.txt")}
    changed = [n for n, h in PROMPTS.items() if now.get(n) != h]
    for name, was in TOOL_LISTS.items():
        kind, arm = name.split()
        tools = agent5.tool_list(agent5.tool_specs(path, getattr(agent5, f"{kind}_ARMS")[arm]))
        if hashlib.sha256(tools.encode()).hexdigest() != was:
            changed.append(name)
    m.counts["prompts"] = {"n": len(PROMPTS) + len(TOOL_LISTS), "changed": len(changed)}
    for n in changed:
        m.fail("a prompt changed", prompt=n)


def _run_of(path: Path) -> dict:
    """The rows of a retrieval run: `p4.json` or `retrieval.json`, or a directory with one."""
    path = Path(path)
    files = [path] if path.is_file() else [
        path / n for n in ("p4.json", "retrieval.json") if (path / n).is_file()]
    if len(files) != 1:
        raise ProbeError(f"{path}: no p4.json and no retrieval.json")
    try:
        run = json.loads(files[0].read_bytes())
        ids = [r["item_id"] for r in run["rows"]]
        run["config"]["system"], run["config"]["run_id"]
    except (ValueError, KeyError, TypeError) as e:
        raise ProbeError(f"{files[0]}: not the rows of a retrieval run") from e
    if not ids or len(set(ids)) != len(ids):
        raise ProbeError(f"{files[0]}: no rows, or an item twice")
    return run


def _without_handle(x):
    if isinstance(x, dict):
        return {k: _without_handle(v) for k, v in x.items() if k != "handle"}
    return [_without_handle(v) for v in x] if isinstance(x, list) else x


def _same_rows(corpus: str, opts: Options, m: Measured) -> None:
    """The rows of each pair of runs, before and after Phase 6, but for the handle."""
    systems = m.counts["rows"] = {s: {"pairs": 0, "rows": 0, "different": 0} for s in ROW_SYSTEMS}
    for before, after in opts.rows:
        a, b = _run_of(before), _run_of(after)
        ca, cb = a["config"], b["config"]
        other = [k for k in _SAME if ca.get(k) != cb.get(k)]
        if other or ca["run_id"] == cb["run_id"]:
            raise ProbeError(f"{before} and {after} are not one run before and after: "
                             f"{', '.join(other) or 'the same run'}")
        if ca["system"] not in systems or ca["corpus"] != corpus or ca["split"] != "test":
            raise ProbeError(f"{before}: not a test run of {' or '.join(ROW_SYSTEMS)} on {corpus}")
        ra, rb = ({r["item_id"]: _without_handle(r) for r in x["rows"]} for x in (a, b))
        differ = sorted(i for i in ra.keys() | rb.keys() if ra.get(i) != rb.get(i))
        row = systems[ca["system"]]
        row["pairs"] += 1
        row["rows"] += len(ra)
        row["different"] += len(differ)
        for i in differ:
            m.fail("a row of a retrieval run changed", system=ca["system"], item=i)
    if corpus == "gov":
        m.missing += [f"rows of {s} test runs: not run (--rows BEFORE AFTER)"
                      for s, row in systems.items() if not row["pairs"]]


def unchanged(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """R1: today's code builds the units and the graph that the store has, its handle names what the
    store's files hold, applying no decision changes no byte, every prompt is what it was, and the
    retrieval runs that are given have the same rows."""
    m = Measured({})
    c = prepare(store, work, "unchanged", opts, stewards=False)
    path, ids = c.path, state.serving(c.path)
    m.counts["curation_directory"] = (path / "curation").exists()
    if opts.wants("builds"):
        um = load_units_manifest(path, ids.units)
        m.counts["units_equal"] = rebuild_units(path, um, opts) == ids.units
        if not m.counts["units_equal"]:
            m.fail("the units are built otherwise", was=ids.units)
        if ids.graph is not None:
            _same_graph(path, ids.graph, opts, m)
    if opts.wants("handle"):
        h = handles.current(path, Store.open(path).snapshot_id).model_dump()
        of_files = _handle_of_files(path)
        wrong = sorted(k for k, v in of_files.items() if h.get(k) != v)
        m.counts["handle_equal"] = not wrong and h.get("curation") is None
        m.counts["handle_parts"] = len(of_files)
        if not m.counts["handle_equal"]:
            m.fail("the handle names other ids than the store's files", parts=wrong)
    if opts.wants("prompts"):
        _prompts(path, m)
    if opts.wants("rows"):
        _same_rows(c.corpus, opts, m)
    if opts.wants("empty"):
        before = digests(path)
        r = apply(c, opts)
        after = digests(path)
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        m.counts["apply_nothing"] = {"moved": r.moved, "files_changed": len(changed)}
        if r.moved or changed:
            m.fail("applying no decision changed the store", files=changed)
    return m


def _same_graph(path: Path, graph: str, opts: Options, m: Measured) -> None:
    """Whether the store's graph is built again under its id: with the parent it names, since the id
    covers it. Where the chunk index was replaced by one without dense vectors, the graph is
    compared as one of the index it names."""
    gm = load_graph_manifest(path, graph)
    built = build_graph(graph_inputs(path))
    if opts.tuning == "lexical" and built.index_fingerprint != gm.index_fingerprint:
        built = replace(built, index_fingerprint=gm.index_fingerprint)
        m.missing.append("the graph was built beside another chunk index (the lexical tuning), and "
                         "compared but for the id of that index")
    m.counts["graph_equal"] = write_graph(path, built, gm.parent)[0] == graph
    if not m.counts["graph_equal"]:
        m.fail("the graph is built otherwise", was=graph)


def _handle_of_files(path: Path) -> dict[str, str | None]:
    """What a handle should name, read from the files of the store."""
    def head(name: str) -> str | None:
        file = path / name
        return file.read_text().strip() if file.is_file() else None

    snapshot = head("HEAD")
    overlay = path / "applicability" / snapshot / "envelope-1.json"
    return {"snapshot": snapshot, "tables": head("tables/HEAD"), "units": head("units/HEAD"),
            "graph": head("graph/HEAD"), "applicability": hashlib.sha256(
                overlay.read_bytes()).hexdigest() if overlay.is_file() else None}


# -- R2: built again, and taken back ---------------------------------------------------------------

def _runs_differ(name: str) -> bool:
    """The files that tell of a run and not of the store: access lists and their times, the log, the
    locks, the token of a move, and what these probes add."""
    return (name.split("/")[0] in ("acl", "log") or name.endswith(".lock")
            or name in ("curation/lock", "curation/MOVE", cf.MARKER))


def rebuilt(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """R2: a decision set made on a copy, put in force and withdrawn there; and two stores made from
    the raw documents alone, with the same decisions put in force."""
    m = Measured({})
    c = prepare(store, work, "withdrawn", opts)
    path, like, was = c.path, recipe(c.path), state.serving(c.path)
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
    source = Store.open(path)
    copies: list[dict[str, str]] = []
    ids: list[Ids] = []
    for k in range(2):
        d, of = _fresh(source, work / f"fresh-{k}", c, like, opts)
        ids.append(_put_decisions(d, of, kept, opts, m))
        copies.append(digests(d.path, leave_out=_runs_differ))
        # it names the directory of the store, which is the one thing that may differ
        active = (d.path / "index" / "active.json").read_text()
        copies[-1]["index/active.json"] = hashlib.sha256(
            active.replace(str(d.path), "<store>").encode()).hexdigest()
        drop(d.path, opts)
    differ = sorted(f for f in copies[0].keys() | copies[1].keys()
                    if copies[0].get(f) != copies[1].get(f))
    m.counts |= {"fresh_ids_equal": ids[0] == ids[1], "files": len(copies[0]),
                 "files_different": len(differ),
                 "fresh_set_in_force": all(i.curation == r.after.curation for i in ids)}
    for f in differ:
        m.fail("two builds differ in a file", file=f)
    return m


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


def _copy_decisions(path: Path, to: Path) -> None:
    shutil.copytree(path / "curation" / "proposals", to / "proposals", dirs_exist_ok=True)
    shutil.copyfile(path / "curation" / "decisions.jsonl", to / "decisions.jsonl")


def _fresh(source: Store, path: Path, c: Copy, like, opts: Options) -> tuple[Copy, Path]:
    """A store made from the raw documents of `source` with every part built, marked as a scratch
    copy of nothing."""
    s = Store.create(path)
    for d in source.doc_ids():
        ingest(s, source, d)
    s.commit(source.paths)
    (path / cf.MARKER).write_text(json.dumps({"path": str(path.resolve())}) + "\n")
    if s.snapshot_id != source.snapshot_id:
        raise StoreError("the raw documents give another snapshot than the store's")
    acl.sync(path, c.directory, c.policy)
    build_all(path, like, opts)
    return Copy(path, c.corpus, c.directory, c.policy), path


def _put_decisions(d: Copy, path: Path, kept: Path, opts: Options, m: Measured) -> Ids:
    (path / "curation").mkdir()
    shutil.copytree(kept / "proposals", path / "curation" / "proposals")
    shutil.copyfile(kept / "decisions.jsonl", path / "curation" / "decisions.jsonl")
    r = apply(d, opts)
    if not r.moved:
        m.fail("a fresh build does not take the decisions", flips=[
            *r.unit_flips, *r.graph_flips, *r.retrieval_lost])
    return state.serving(path)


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


def interrupted(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """R3: `apply_set` stopped half way and run again; then the same joint move, there and back,
    stopped before each of its writes, with a reader before every write and the next command
    after."""
    m = Measured({"steps": 0, "stops": 0, "reads": 0, "mixed_reads": 0, "finished": 0, "undone": 0,
                  "wrong_after": 0})
    c = prepare(store, work, "interrupted", opts)
    path = c.path
    _decide_some(c, 1, seed)
    old, gold = state.serving(path), gold_arguments(c, opts)
    labels = [p.change["label"] for p in approved(path).proposals if p.kind == "add_alias"]
    calls = [("define", {"term": x}) for x in labels] + [
        ("unit_search", {"query": x}) for x in labels[:1]]
    was = _reading(path, calls)

    def stop_at(k: int, reading: str) -> Callable[[int], None]:
        def before(i: int) -> None:
            _expect(path, calls, reading, m, step=i)
            if i == k:
                raise _Stop
        return before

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
        return m
    new, base = state.serving(path), state.read_base(path)
    m.counts["apply_after_stop"] = (new == r.after and new != old and not
                                    (path / "curation" / "journal.json").exists())
    if not m.counts["apply_after_stop"] or base is None:
        m.fail("an apply after a stopped one does not finish it", now=vars(new))
        return m
    is_ = _reading(path, calls)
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
    return m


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

