"""What the probes of the Phase 6 criteria share (`probes.curation`, `probes.curation_access`):
their options, scratch copies that are ready to be curated, whole builds from raw documents, and
decisions made and put in force.

Every write goes to a scratch copy under the criterion's own directory. A copy is made with
`curation_faults.scratch_copy`; its log of lookups is emptied, so that a gap in it is one of the
probe; its access lists are synced again from the same policy (they are the store's, or the copy is
refused) with three users more, who see everything: `STEWARD` and `SECOND` are its stewards, and
`ONLOOKER` is none."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from adr_eval.probes import curation_faults as cf
from adr_eval.probes import equivalence as eq
from adr_eval.probes import tables as tp
from adr_eval.probes.curation_faults.copies import _marked_path
from adr_store import acl, dedup, tools
from adr_store import applicability as ap
from adr_store.curation import apply as curation_apply
from adr_store.curation import config as curation_config
from adr_store.curation import state
from adr_store.curation.audit import Caller, audit, caller_of
from adr_store.curation.checks import CHECKS, load_audit_ctx
from adr_store.curation.checks.parts import corpus_of
from adr_store.curation.decide import approved_set, decide
from adr_store.curation.model import DecisionSet, Finding, Kind, Proposal, Span
from adr_store.curation.proposals import propose, timestamp
from adr_store.curation.state import Base, Ids
from adr_store.curation.transform import Orphan, write_curated_units
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.gate import graph_gate
from adr_store.graph.overlay import write_graph
from adr_store.store import Store
from adr_store.tables import extract as ex
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.build import build_tables
from adr_store.tables.gate import gate as tables_gate
from adr_store.units import index as units_index
from adr_store.units.build import build_units
from adr_store.units.gate import pin_promoted, units_gate
from adr_store.units.overlay import UnitsManifest, load_units_manifest
from adr_store.units.tools_units import pin_build

AS_OF = cf.AS_OF
NOW = datetime(2026, 12, 28, 12, 30, tzinfo=UTC)        # of the proposals and decisions made here
STEWARD, SECOND, ONLOOKER = "user:steward", "user:second-steward", "user:onlooker"
READER = "user:auditor"
WORK = "curation-probe.json"        # in the directory of a criterion: made by these probes
FRESH = timedelta(minutes=30)
UNITS_GOLD = {"gov": ("golden/gov-rules/v0.1", "golden/gov-procedures/v0.1"),
              "bench": ("golden/bench-procedures/v0.1",)}
GRAPH_GOLD = {"gov": ("gov-graph",), "research": ("research-graph",)}
BEFORE = "d6e2f68"          # the last commit before Phase 6
BEFORE_ID = "8d2142ef5428b53de998edd0c7abc8acce35d0e158c73756b4a5882e56ab54bf"
GOLDEN = {"gov": "golden/gov/v0.2/items.jsonl"}


class ProbeError(ValueError):
    """The probe cannot be run as it was asked: a fault of the call, not a measurement."""


class NoAnswer(Exception):
    """What a probe asked was refused where it should be answered, and it cannot go on. What that
    says is for `Measured.asking` to tell."""


@dataclass(frozen=True)
class Options:
    """How a criterion is measured. The sizes are those of the spec (§11), and a result says when it
    was measured with others. With `only` some parts a criterion can fail and not pass."""

    n: int = 20                 # A1, A2, A4: faults, and near misses, of each check
    removed: int = 40           # A5
    leaks: int = 500            # S1
    callers: int = 5            # S1: the callers whose view is compared
    only: tuple[str, ...] = ()  # the parts to measure (default: all)
    tuning: str = "committed"   # the unit-index tuning: committed, lexical or a file
    tables_store: Path | None = None        # a store that holds the drawbridge tables
    rows: tuple[tuple[Path, Path], ...] = ()    # R1: runs before and after
    before_src: Path | None = None  # R1: a `git archive` of the code before Phase 6
    before_id: str = BEFORE_ID      # R1: what that code must be (`curation_unchanged.code_id`)
    described: Path | None = None   # A3: what was found out of the other errors, by finding id
    expected: tuple[int, int] = (15, 11)    # A3: dead references, missing end dates
    units_gold: tuple[Path, ...] | None = None      # None: those of the corpus, as for the next two
    graph_gold: tuple[str, ...] | None = None
    golden: Path | None = None
    gold: Callable[[Path], dict] | None = None      # the gold arguments of `apply_set` themselves
    start: Callable[[], None] | None = None     # R2: called first in each process of a fresh build
    directory: Path = acl.DIRECTORY_PATH
    policy: Path = acl.POLICY_PATH
    gov_config: dict | None = None  # what validity dates are derived under (None: the repository's)
    generator: str | None = None    # the profile whose cached replies the builds replay
    keep: bool = False              # leave the scratch copies

    def wants(self, part: str) -> bool:
        return not self.only or part in self.only


@dataclass
class Measured:
    """What a probe counted: totals only in `counts`; `failures` names what failed, for the
    local list; `missing` says what the criterion asks for and was not measured."""

    counts: dict
    failures: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    failed: int = 0         # how many of `failures` count against the criterion
    changed: bool = False   # an apply or a gate of the product has changed the store that is asked
    ended: bool = False     # by a refusal, before all was measured

    @contextmanager
    def asking(self) -> Iterator[None]:
        """The probe runs in this, and what it counted stays when a refusal ends it (`NoAnswer`).
        After the product has changed the store the refusal is a failure. Before, it is due to the
        store or to the probe, and says nothing of what is measured."""
        try:
            yield
        except NoAnswer as e:
            self.ended = True
            (self.fail if self.changed else self.tell)(
                "a question is refused", why=str(e), where=traceback.format_exc(),
                after_a_change_of_the_product=self.changed)

    def fail(self, what: str, **where) -> None:
        self.failed += 1
        self.tell(what, **where)

    def tell(self, what: str, **where) -> None:
        """For the local list only."""
        self.failures.append({"what": what, **where})


@dataclass(frozen=True)
class Copy:
    """A scratch copy ready to be curated, and what its access lists are synced from."""

    path: Path
    corpus: str
    directory: Path
    policy: Path

    def fresh(self) -> Path:
        """The path, its access lists synced again when they would soon be too old."""
        tp.keep_fresh(self.path, self.directory, self.policy, acl.utc_now, FRESH)
        return self.path

    def caller(self, name: str | None) -> Caller:
        return caller_of(self.fresh(), name)


# -- directories -----------------------------------------------------------------------------------

def is_workspace(d: Path) -> bool:
    """Whether the directory was made by `workspace`."""
    try:
        return json.loads((d / WORK).read_bytes()) == {"path": str(d.resolve())}
    except (OSError, ValueError):
        return False


@contextmanager
def workspace(scratch: Path, name: str, keep: bool) -> Iterator[Path]:
    """The directory of one criterion and store under `scratch`, made anew: one that an earlier run
    left is removed when it has the mark of these probes, and refused otherwise. Its stores are
    removed at the end; the lists of failures stay."""
    work = Path(scratch) / name
    if work.exists():
        if not is_workspace(work):
            raise ProbeError(f"{work} exists and was not made by these probes; remove it, or give "
                             f"another --scratch")
        shutil.rmtree(work)
    work.mkdir(parents=True)
    (work / WORK).write_text(json.dumps({"path": str(work.resolve())}) + "\n", encoding="utf-8")
    try:
        yield work
    finally:
        if not keep:
            for p in sorted(work.iterdir()):
                if p.is_dir():
                    shutil.rmtree(p)


def drop(path: Path, opts: Options) -> None:
    if not opts.keep:
        shutil.rmtree(path)


# -- tuning ----------------------------------------------------------------------------------------

@contextmanager
def tuning(opts: Options, work: Path) -> Iterator[None]:
    """The unit-index tuning of the options in force, for this process and those it starts."""
    if opts.tuning == "committed":
        yield
        return
    path = Path(opts.tuning)
    if opts.tuning == "lexical":
        path = work / "tuning.json"
        for corpus in units_index.CORPUS_TYPES:
            units_index.write_tuning(corpus, units_index.default_tuning(corpus), path)
    was = os.environ.get(units_index.TUNING_ENV)
    os.environ[units_index.TUNING_ENV] = str(path)
    try:
        yield
    finally:
        if was is None:
            del os.environ[units_index.TUNING_ENV]
        else:
            os.environ[units_index.TUNING_ENV] = was


def tuning_record(opts: Options, corpus: str) -> dict:
    """Which tuning a result was measured with."""
    entry = units_index.load_tuning(corpus)
    name = opts.tuning if opts.tuning in ("committed", "lexical") else "file"
    return {"tuning": name, "w": entry["w"], "sha256": units_index.tuning_id(entry)}


def embeddings(corpus: str):
    """The embedding cache when the tuning in force needs dense vectors, else None."""
    return tools.make_embedding_cache() if units_index.load_tuning(corpus)["w"] < 1 else None


# -- scratch copies --------------------------------------------------------------------------------

def access_files(work: Path, opts: Options) -> tuple[Path, Path]:
    """The directory of users with the made-up users added, and the policy, in `work`."""
    data = json.loads(Path(opts.directory).read_bytes())
    for name in (STEWARD, SECOND, ONLOOKER):
        data["users"][name] = data["users"][READER]
    directory, policy = work / "directory.json", work / "policy.json"
    directory.write_text(json.dumps(data), encoding="utf-8")
    policy.write_bytes(Path(opts.policy).read_bytes())
    return directory, policy


def set_stewards(path: Path, *names: str) -> None:
    file = Path(path) / state.CURATION_DIR / "stewards.json"
    file.parent.mkdir(exist_ok=True)
    file.write_text(json.dumps({"stewards": names}), encoding="utf-8")


def prepare(store: Path, work: Path, name: str, opts: Options, *, stewards: bool = True) -> Copy:
    """A scratch copy of `store` in `work`, ready to be curated (module docstring). Without
    `stewards` it keeps the access lists it has and gets no `curation/`: for the operator only."""
    path = cf.scratch_copy(store, work / name)
    corpus = corpus_of(path)
    if corpus is None:
        raise ProbeError(f"{store}: nothing tells its corpus; build and promote units first")
    log = path / "log" / "retrieval.jsonl"
    if log.exists():
        log.write_bytes(b"")
    if opts.tuning == "lexical":
        lexical_index(path)
    directory, policy = access_files(work, opts)
    if stewards:
        try:
            was = acl.read_head(store)[1].docs
        except acl.AclDenied:
            was = None
        acl.sync(path, directory, policy)
        if was is not None and acl.read_head(path)[1].docs != was:
            raise ProbeError(f"{store}: the policy gives other access lists than the store has, so "
                             f"the probes would not measure this store")
        set_stewards(path, STEWARD, SECOND)
    units_id = state.serving(path).units
    if units_id is not None:
        pin_build(path, units_id, None, embeddings(corpus))
    return Copy(path, corpus, directory, policy)


def pin_units(path: Path) -> None:
    """Pin the tuning in force for the units in use in the scratch copy, as `adr units pin` does. A
    probe that puts other units in use without a gate or an apply has to: until then every lookup of
    a unit there is refused, and so is an apply on them."""
    pin_promoted(scratch_only(path), state.serving(path).units, embeddings(corpus_of(path)))


# what a lookup says of an id that it does not find; anything else that it refuses for is no answer
MISSES = {"rule_lookup": tools.UNKNOWN_RULE, "procedure_lookup": tools.UNKNOWN_PROCEDURE}


def finds(t: tools.Tools, name: str, args: dict) -> bool:
    """Whether a lookup of a unit finds something."""
    try:
        r = getattr(t, name)(**args)
    except tools.ToolError as e:
        if str(e) == MISSES.get(name):
            return False
        raise NoAnswer(f"{name} is refused: {e}") from e
    return bool(r.senses if name == "define" else r.cards if name == "rule_lookup" else True)


def scratch_only(path: Path) -> Path:
    """`path`; ValueError unless it is a scratch copy. Everything here that changes what is served
    asks this first."""
    if _marked_path(Path(path)) != str(Path(path).resolve()):
        raise ProbeError(f"{path} is not a scratch copy; nothing is proposed, decided or applied "
                         f"there")
    return Path(path)


def lexical_index(path: Path) -> None:
    """The chunk index of the copy without dense vectors: its own needs the embedding model."""
    file = path / "index" / "active.json"
    active = json.loads(file.read_bytes()) if file.is_file() else None
    if active is not None and not active["lexical_only"]:
        tools.Tools(path).index(active["system"], lexical_only=True, w_bc=active["w_bc"])


# -- whole builds ----------------------------------------------------------------------------------

def replay(passes: Iterable[str], opts: Options):
    """The client of a build with model passes: cached replies only, no call."""
    return ex.metered_client(0, profile=opts.generator) if tuple(passes) else None


def rebuild_units(path: Path, m: UnitsManifest, opts: Options) -> str:
    """A units build of the store with the corpus and the model passes of the manifest `m`."""
    return build_units(path, m.corpus, passes=tuple(m.passes),
                       client=replay(m.passes, opts)).units_id


@dataclass(frozen=True)
class Recipe:
    """How a store was built: its units manifest, the extraction of its tables, its chunk index, and
    whether it has a graph."""

    units: UnitsManifest
    extraction: dict | None
    active: dict
    graph: bool


def recipe(path: Path) -> Recipe:
    ids = state.serving(path)
    m = load_units_manifest(path, ids.units)
    return Recipe(m, None if m.tables_id is None else
                  tables_overlay.load_manifest(path, m.tables_id).extraction,
                  eq._active(path), ids.graph is not None)


def build_graph_again(path: Path, *, first: bool = False) -> None:
    """Build the graph of the scratch store from what is in use and put it in use, as the first or
    in place of the one there."""
    graph = write_graph(scratch_only(path), build_graph(graph_inputs(path)), None)[0]
    if first:
        graph_gate(path, graph, [])
    else:
        ids = state.serving(path)
        state.move(path, Ids(ids.curation, ids.units, graph), state.read_base(path))


def build_all(path: Path, like: Recipe, opts: Options, *, first: bool = True) -> Ids:
    """Build every part of the scratch store `path` as `like` says, from its documents: validity
    dates, tables, units, chunk index, duplicates, graph. `first`: the parts have no HEAD yet and go
    through their gates; else the units and the graph move together."""
    scratch_only(path)
    store, m = Store.open(path), like.units
    overlay, report = ap.derive(store, eq.gov_config() if opts.gov_config is None
                                else opts.gov_config)
    ap.write_overlay(path, overlay)
    ap.write_report(path, report)
    if m.tables_id is not None:
        built = build_tables(path, m.corpus, **({} if like.extraction is None else {
            "with_extraction": True, "generator_profile": opts.generator, "max_calls": 0}))
        tables_gate(path, built.tables_id, [], 0)
    units_id = rebuild_units(path, m, opts)
    if first:
        units_gate(path, units_id, [], 0, hit=None, emb=embeddings(m.corpus))
    active = like.active
    lexical = active["lexical_only"] or opts.tuning == "lexical"
    t = tools.Tools(path)
    t.index(active["system"], lexical_only=lexical, w_bc=active["w_bc"],
            weight=None if lexical else active["w"])
    idx = t.active_index()
    dedup.write_overlay(path, dedup.build(list(idx.chunks.values()), idx.snapshot, idx.chunker))
    if not first:
        pin_build(path, units_id, None, embeddings(m.corpus))
        state.move(path, Ids(None, units_id, None), None)
    if like.graph:
        build_graph_again(path, first=first)
    return state.serving(path)


def forget_builds(path: Path) -> None:
    """Take the HEADs of the scratch store's builds away, as if none had been promoted."""
    scratch_only(path)
    for part in ("tables", "units", "graph"):
        (path / part / "HEAD").unlink(missing_ok=True)


# -- the audit -------------------------------------------------------------------------------------

def audited(path: Path, as_of: date = AS_OF, *, wide: bool = False
            ) -> tuple[list[Finding], dict[str, str]]:
    """The findings of a whole audit of the copy, `wide` with superseded documents, and with those
    of the golden items planted in it; and why a check did not run."""
    r = audit(path, docs=None, steward=True, snapshot=None, as_of=as_of, include_superseded=wide)
    found, not_run = list(r.findings), dict(r.not_run)
    planted = Path(path) / cf.GOLDEN
    if planted.is_file():
        ctx = load_audit_ctx(path, docs=None, as_of=as_of, golden=planted,
                             include_superseded=wide)
        found += CHECKS["stale_golden"](ctx)
        not_run.pop("stale_golden", None)
    return found, not_run


def names(f: Finding, check: str, key: dict) -> bool:
    """Whether the finding is of `check` and names everything in `key`."""
    return f.check == check and all(k in f.subject and f.subject[k] == v for k, v in key.items())


@contextmanager
def golden_file(corpus: str, path: Path) -> Iterator[None]:
    """`stale_golden` reads the golden items `path` for the corpus, also when a proposal on one of
    its findings is checked: the file is named by the configuration, not by an argument."""
    real = curation_config.curation_config
    c = real()
    c = c.model_copy(update={"golden": c.golden | {corpus: str(Path(path).resolve())}})
    curation_config.curation_config = lambda *a: c
    try:
        yield
    finally:
        curation_config.curation_config = real


# -- proposals and decisions -----------------------------------------------------------------------

def draft(kind: Kind, target: dict, change: dict, evidence: Iterable[Span] = (), *,
          by: str = READER, answers: str | None = None, reason: str | None = None,
          at: datetime = NOW) -> Proposal:
    return Proposal(format_version="0.1", kind=kind, target=target, change=change,
                    evidence=list(evidence), answers=answers, proposer=by, via="cli",
                    proposed_at=timestamp(at), reason=reason)


def by(p: Proposal, who: str) -> Proposal:
    return p.model_copy(update={"proposer": who})


def file_proposal(copy: Copy, p: Proposal, view=None) -> str:
    """Propose `p` in the scratch copy as its proposer; its id."""
    scratch_only(copy.path)
    return propose(copy.path, copy.caller(p.proposer), p, view)


def decided(copy: Copy, pid: str, action: str = "approve", *, steward: str = STEWARD,
            at: datetime = NOW) -> None:
    scratch_only(copy.path)
    decide(copy.path, copy.caller(steward), pid, action, "made by a probe", at)


def put_in_force(path: Path, s: DecisionSet) -> list[Orphan]:
    """Put `s` in force on the units in use of a scratch store, without the graph and without the
    gates' comparison; what could not be applied."""
    scratch_only(path)
    ids, snapshot = state.serving(path), Store.open(path).snapshot_id
    units, orphans = write_curated_units(path, ids.units, s)
    pin_promoted(path, units, embeddings(corpus_of(path)))
    set_id = load_units_manifest(path, units).curation.id
    state.move(path, Ids(set_id, units, None), Base(snapshot, ids.units, None))
    return orphans


def gold_files(corpus: str, opts: Options) -> tuple[list[Path], list[str], Path | None]:
    from adr_eval.runner import REPO_ROOT

    units = opts.units_gold if opts.units_gold is not None else [
        REPO_ROOT / d for d in UNITS_GOLD.get(corpus, ())]
    graph = opts.graph_gold if opts.graph_gold is not None else GRAPH_GOLD.get(corpus, ())
    golden = opts.golden or (REPO_ROOT / GOLDEN[corpus] if corpus in GOLDEN else None)
    return list(units), list(graph), golden


def gold_arguments(copy: Copy, opts: Options) -> dict:
    """The gold arguments of `apply_set`: the golden sets of the corpus, as `adr curate apply`
    reads them."""
    from adr_store.cli import apply_gold  # it imports the commands

    if opts.gold is not None:
        return opts.gold(copy.path)
    return apply_gold(copy.path, copy.corpus, *gold_files(copy.corpus, opts), AS_OF)


def apply(copy: Copy, opts: Options, gold: dict | None = None) -> curation_apply.ApplyResult:
    """`apply_set` on the scratch copy, with the gold of the options or the arguments `gold`."""
    scratch_only(copy.path)
    return curation_apply.apply_set(
        copy.path, **(gold_arguments(copy, opts) if gold is None else gold),
        emb=embeddings(copy.corpus))


def command(*argv: object) -> tuple[int, str, str]:
    """Run `adr` in this process on the scratch store that follows `--store`: its exit code, and
    what it printed to each stream."""
    from adr_store import cli  # it imports the commands

    scratch_only(argv[argv.index("--store") + 1])
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main([str(a) for a in argv])
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 2
    return code, out.getvalue(), err.getvalue()


AGENT_TOOLS = ("report_gap", "kb_propose")


def tool(path: Path, caller: str | None, name: str, args: dict) -> tuple[int, str, str]:
    """A call of a tool, given as a command is: 0 and the result, or 2 and the refusal."""
    try:
        r = getattr(tools.Tools(scratch_only(path), acl=True, caller=caller), name)(**args)
    except tools.ToolError as e:
        return 2, "", str(e)
    return 0, json.dumps(asdict(r)), ""


def over_mcp(path: Path, caller: str, name: str, args: dict) -> tuple[int, str, str]:
    """The same call as an agent makes it: over the MCP server of the caller, which has both tools
    for agents switched on. Whatever it returns is in the answer."""
    from mcp import Client

    from adr_store import mcp_server

    real = curation_config.curation_config
    curation_config.curation_config = lambda *a: real(*a).model_copy(
        update=dict.fromkeys(AGENT_TOOLS, True))
    try:
        server = mcp_server.build_server(scratch_only(path), caller)

        async def run():
            async with Client(server) as client:
                return await client.call_tool(name, args)

        r = asyncio.run(run())
    finally:
        curation_config.curation_config = real
    text = "\n".join(c.text for c in r.content)
    if r.is_error:
        return 2, "" if r.structured_content is None else json.dumps(r.structured_content), text
    return 0, json.dumps([text, r.structured_content]), ""


@contextmanager
def gold_given(copy: Copy, opts: Options) -> Iterator[None]:
    """`adr curate apply` gets the gold of the options, whatever golden sets it is given."""
    from adr_store import cli

    real = cli.apply_gold
    cli.apply_gold = lambda *a: gold_arguments(copy, opts) if opts.gold is not None else real(
        copy.path, copy.corpus, *gold_files(copy.corpus, opts), AS_OF)
    try:
        yield
    finally:
        cli.apply_gold = real


def approved(path: Path) -> DecisionSet:
    return approved_set(path)


# -- what a store holds ----------------------------------------------------------------------------

def digests(path: Path, *, leave_out: Callable[[str], bool] = lambda name: False) -> dict[str, str]:
    """The SHA-256 of every file under `path`, by its path there."""
    out = {}
    for p in sorted(Path(path).rglob("*")):
        name = p.relative_to(path).as_posix()
        if p.is_file() and not leave_out(name):
            with p.open("rb") as f:
                out[name] = hashlib.file_digest(f, "sha256").hexdigest()
    return out


HEADS = ("HEAD", "acl/HEAD", "tables/HEAD", "units/HEAD", "graph/HEAD", "tools/HEAD",
         "bindings/HEAD", "index/active.json", "curation/HEAD", "curation/base.json",
         "curation/MOVE", "curation/journal.json")


def heads(path: Path) -> dict[str, str | None]:
    """What each HEAD of the store holds."""
    return {h: hashlib.sha256((path / h).read_bytes()).hexdigest() if (path / h).is_file() else None
            for h in HEADS}
