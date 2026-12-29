"""R1 of the Phase 6 criteria (spec §11): without a decision nothing is changed.

Today's code builds the units and the graph that the store has; a handle has exactly the parts it
had, each as the store's files say it, and the same bytes; applying no decision changes no byte;
every prompt is what it was; the retrieval runs that are given have the same rows. And the code from
before Phase 6 (`--before-src`), run in a process of its own on the same scratch copy, says the same
of everything in `probes.curation_before`: handle, ids, served tools, and the results of calls."""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

import adr_eval
import adr_store
from adr_eval.probes import curation_before
from adr_eval.probes.curation_setup import (
    BEFORE,
    READER,
    Copy,
    Measured,
    Options,
    ProbeError,
    apply,
    digests,
    prepare,
    rebuild_units,
    recipe,
    replay,
)
from adr_store import acl, handles
from adr_store.curation import state
from adr_store.curation.gaps import QuietTools
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.overlay import load_graph_manifest, write_graph
from adr_store.retrieval.index import StoreChunk, chunk_content_sha256
from adr_store.store import Store
from adr_store.units.envelope import Unit
from adr_store.units.index import INDEX_DIR, default_tuning, load_tuning, tuning_id
from adr_store.units.overlay import load_units, load_units_manifest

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
    """R1 (module docstring)."""
    m = Measured({})
    c = prepare(store, work, "unchanged", opts, stewards=False)
    path, ids = c.path, state.serving(c.path)
    m.counts["curation_directory"] = (path / "curation").exists()
    if opts.wants("builds"):
        um = load_units_manifest(path, ids.units)
        m.counts["units_equal"] = rebuild_units(path, um, opts) == ids.units
        if not m.counts["units_equal"]:
            m.fail("the units are built otherwise", was=ids.units)
        if ids.graph is None:
            m.missing.append("the id of the graph: the store has none")
        else:
            _same_graph(path, ids.graph, opts, m)
    if opts.wants("handle"):
        _same_handle(path, m)
    if opts.wants("before"):
        if opts.before_src is None:
            m.missing.append("the code from before Phase 6 beside today's: not run (--before-src)")
        else:
            _as_before(c, work, opts, seed, m)
    if opts.wants("prompts"):
        _prompts(path, m)
    if opts.wants("rows"):
        _same_rows(c.corpus, opts, m)
    if opts.wants("empty"):
        def held() -> dict[str, str]:       # an empty `curation/` changes what the gates do
            return digests(path) | {f"{p.relative_to(path).as_posix()}/": "directory"
                                    for p in path.rglob("*") if p.is_dir()}

        before = held()
        r = apply(c, opts)
        after = held()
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


# -- the handle ------------------------------------------------------------------------------------

# the parts of a handle before Phase 6, in their order
PARTS = ("snapshot", "index", "applicability", "dedup", "tools", "tool_index", "tables", "units",
         "unit_index", "graph")


def _json_of(file: Path) -> dict | None:
    return json.loads(file.read_bytes()) if file.is_file() else None


def _handle_of_files(path: Path) -> dict[str, str | None]:
    """What a handle should name, every part, read from the files of the store."""
    def head(name: str) -> str | None:
        file = path / name
        return file.read_text().strip() if file.is_file() else None

    def sha(file: Path | None) -> str | None:
        return hashlib.sha256(file.read_bytes()).hexdigest() if file and file.is_file() else None

    snapshot, units = head("HEAD"), head("units/HEAD")
    active = _json_of(path / "index" / "active.json")
    index = dedup = None
    if active is not None:
        index = f"{active['fingerprint']}:{active['system']}:{json.dumps(active['w'])}"
        with (path / "index" / active["fingerprint"] / "chunks.jsonl").open("rb") as f:
            content = chunk_content_sha256(StoreChunk(**json.loads(x)) for x in f)
        dedup = next((file for file in sorted((path / "dedup" / snapshot).glob("*.json"))
                      if _json_of(file)["chunk_content_sha256"] == content), None)
    tool_index = _json_of(path / "tools" / "index" / "active.json")
    unit_index = None
    if units is not None:
        corpus = load_units_manifest(path, units).corpus
        entry = load_tuning(corpus)
        pinned = path / INDEX_DIR / units / f"tuning-{tuning_id(entry)}.json"
        # the entry that every corpus has without a tuning is served without a file
        unit_index = tuning_id(entry) if entry == default_tuning(corpus) and not pinned.exists(
            ) else sha(pinned)
    return {
        "snapshot": snapshot, "index": index,
        "applicability": sha(path / "applicability" / snapshot / "envelope-1.json"),
        "dedup": sha(dedup), "tools": head("tools/HEAD"),
        "tool_index": None if tool_index is None else
        f"{tool_index['fingerprint']}:{json.dumps(tool_index['w'])}",
        "tables": head("tables/HEAD"), "units": units,
        "unit_index": unit_index,
        "graph": head("graph/HEAD")}


def _same_handle(path: Path, m: Measured) -> None:
    """The handle of the store, and that in the result of a call: exactly the parts there were, in
    their order, each as the files say it, as the same bytes."""
    h = handles.current(path, Store.open(path).snapshot_id)
    want = _handle_of_files(path)
    text = json.dumps(want)
    given = {"the handle": h.model_dump(), "the handle as JSON": json.loads(h.model_dump_json()),
             "the handle in a result": QuietTools(path).search("a rule", 1).to_dict()["handle"]}
    wrong = {name: sorted(k for k in want.keys() | x.keys() if want.get(k, "no key") != x.get(
        k, "no key")) or "other bytes" for name, x in given.items() if json.dumps(x) != text}
    m.counts |= {"handle_equal": not wrong, "handle_parts": len(want),
                 "handle_parts_absent": sum(v is None for v in want.values())}
    if tuple(want) != PARTS:
        raise ProbeError("the parts of a handle are not those that are compared")
    for name, parts in wrong.items():
        m.fail("a handle is not what the store's files say", which=name, parts=parts)


# -- the code from before Phase 6 ------------------------------------------------------------------

ANSWERED = 0.5      # the least share of a caller's calls that give a result, not an error

def code_id(root: Path) -> str:
    """The SHA-256 of the names and bytes of `src/` and `config/` in `root`."""
    h = hashlib.sha256()
    for part in ("src/adr_eval", "src/adr_store", "config"):
        for p in sorted((Path(root) / part).rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                sha = hashlib.sha256(p.read_bytes()).hexdigest()
                h.update(f"{p.relative_to(root).as_posix()} {sha}\n".encode())
    return h.hexdigest()


def _calls(path: Path, seed: int) -> list[tuple[str, dict]]:
    """Calls of every kind of tool, with arguments drawn from the units of the store."""
    rng = random.Random(f"{seed}:before")
    units: dict[str, list[Unit]] = {}
    for u in load_units(path, load_units_manifest(path, state.serving(path).units)):
        units.setdefault(u.type, []).append(u)

    def some(type_: str, n: int) -> list[Unit]:
        return rng.sample(units.get(type_, []), min(n, len(units.get(type_, []))))

    every = rng.sample([u for us in units.values() for u in us], 3)
    out: list[tuple[str, dict]] = []
    for u in every:
        out += [("search", {"query": u.title, "top": 5}), ("unit_search", {"query": u.title}),
                ("read", {"doc_id": u.doc_id, "start": 0, "end": 300})]
    out += [("search", {"query": every[0].title, "filters": {"as_of": "2024-06-01"}}),
            ("search", {"query": every[1].title, "handle": curation_before.HANDLE}),
            ("search", {"query": every[2].title, "filters": {"include_superseded": True}}),
            ("read", {"doc_id": "0" * 64}), ("grep", {"pattern": r"\bshall\b", "max": 5}),
            ("grep", {"pattern": r"[A-Z][a-z]+ of", "max": 5}),
            ("define", {"term": "a term that no document has"})]
    for u in some("concept", 4):
        out += [("define", {"term": u.body["pref_label"]}),
                ("define", {"term": u.body["pref_label"], "as_of": "2024-06-01"}),
                ("graph_find", {"text": u.body["pref_label"]})]
    for u in some("rule_card", 3):
        out += [("rule_lookup", {"rule_id": u.canonical_ref}),
                ("rule_lookup", {"query": u.title, "limit": 3}),
                ("graph_find", {"text": u.canonical_ref})]
    for u in some("procedure", 2):
        out += [("procedure_lookup", {"task": u.title}),
                ("procedure_lookup", {"id": u.canonical_ref, "view": "skill"})]
    t = QuietTools(path)
    try:
        tables = [x["table"] for x in t.describe_tables().to_dict()["semantic"]["tables"]]
    except (adr_store.tools.ToolError, KeyError, TypeError):
        tables = []
    out.append(("describe_tables", {}))
    for name in tables[:3]:
        out += [("describe_tables", {"table": name}), ("query_table", {"table": name}),
                ("sql", {"statement": f"SELECT COUNT(*) FROM {name}"})]
    out += [("search_tools", {"query": "a tool"}), ("load_tool", {"tool_id": "0" * 64}),
            ("browse", {}), ("related", {"text": every[0].title}),
            ("graph_neighbors", {"node": f"section:{every[0].canonical_ref}"}),
            ("graph_paths", {"start": f"section:{every[0].canonical_ref}",
                             "predicates": ["cites"]})]
    return out


def _as_before(c: Copy, work: Path, opts: Options, seed: int, m: Measured) -> None:
    """Both codes on the one copy, and every difference in what they say."""
    src = Path(opts.before_src).resolve()
    if not (src / "src" / "adr_store").is_dir():
        raise ProbeError(f"{src}: no src/adr_store there (--before-src takes the directory of a "
                         f"`git archive`)")
    m.counts["before"] = row = {"same_code": code_id(src) == opts.before_id}
    if not row["same_code"]:
        m.missing.append(f"the code from before Phase 6: --before-src holds another than {BEFORE}")
        return
    path = c.path
    acl.sync(path, c.directory, c.policy)       # good for an hour, and read by both
    like = recipe(path)
    users = sorted(u for u in acl.read_head(path)[1].directory if u != READER)
    callers = [READER, *sorted(users, key=lambda u: u != "user:outsider")[:3]]
    client = replay(like.units.passes, opts)
    ids = state.serving(path)
    spec = {"corpus": like.units.corpus, "passes": sorted(like.units.passes),
            "index": like.active, "graph": like.graph, "callers": callers,
            "parent": load_graph_manifest(path, ids.graph).parent if like.graph else None,
            "calls": _calls(path, seed), "replies": {}, "client": ["", ""]}
    if client is not None:
        client = curation_before.Replies(spec["replies"], client)
        spec["client"] = [client.name, client.model]
    now = curation_before.said(path, spec, client)
    acl.sync(path, c.directory, c.policy)
    (work / "asked.json").write_text(json.dumps(spec), encoding="utf-8")
    r = subprocess.run(
        # -P: the directory of the script holds modules with everyday names
        [sys.executable, "-P", curation_before.__file__, str(path), str(work / "asked.json"),
         str(work / "said.json")], cwd=src, capture_output=True, check=False,
        env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": os.pathsep.join(
            [str(src / "src"), *filter(None, [os.environ.get("PYTHONPATH")])])})
    if r.returncode:
        m.fail("the code from before Phase 6 failed", why=r.stderr.decode()[-3000:])
        return
    answer = json.loads((work / "said.json").read_bytes())
    if Path(answer["code"]) != src / "src" / "adr_store":
        raise ProbeError(f"the other process ran {answer['code']}, not the code of {src}")
    was = answer["said"]
    calls = [k for k in now if k.startswith("call ")]
    differ = [k for k in dict.fromkeys([*was, *now]) if was.get(k) != now.get(k)]
    answered = Counter(by for k in calls for by in [k.partition(" by ")[2]]
                       if not now[k].startswith(("ToolError", "AccessDenied", "[true")))
    row |= {"compared": len(now), "different": len(differ), "calls": len(calls),
            "calls_with_results": sum(answered.values()), "callers": len(callers) + 1}
    asked = Counter(k.partition(" by ")[2] for k in calls)
    if few := [by for by in asked if answered[by] < ANSWERED * asked[by]]:
        m.missing.append(f"the results of calls: {len(few)} of {len(asked)} callers got an answer "
                         f"to fewer than {ANSWERED:.0%} of them")
    for k in differ:
        m.fail("the code from before Phase 6 says otherwise", of=k, before=was.get(k),
               now=now.get(k))
