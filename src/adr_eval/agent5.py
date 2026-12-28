"""The agent comparisons G and N (Phase 5 spec §12, §15, §16.1 T2; Task 12): two arms per
comparison that differ only in their tools, the same model, template and caps, scored by code.

**Arms** (`G_ARMS`, `N_ARMS`). G (graph tools): arm `graph` has the four graph tools and `read`,
arm `flat` the Phase 2-4 tools; N (navigation): arm `tree` has `browse`, `read` and `grep`, arm
`flat` `search`, `read` and `grep`. **The same template for both arms of a comparison**
(`prompts/graph_agent.txt`, `G_PROMPT_VERSION`; `prompts/nav_agent.txt`, `N_PROMPT_VERSION`):
the system prompt differs between arms only inside its tool list block (between `TOOLS_START`
and `TOOLS_END`), and the user message not at all. The tool list is what an MCP client of `adr
mcp` would see (`tool_specs`): each tool's name, description and input schema as the server
lists them (`mcp_server.build_server(..., all_layers=True)`, `list_tools`), with three changes
made the same way for every tool: the `handle` argument is left out (the harness pins every call
to the store versions of the run, below), the schemas' `title` keys are dropped, and descriptions
are dedented as Python 3.13 does it, so 3.12 shows the same text. The `mcp` extra is therefore
required.

**One item** (`run_item`): up to `G_MAX_CALLS` (3) or `N_MAX_CALLS` (4) agent calls,
`client.complete(system, <rendered transcript>, max_tokens=MAX_TOKENS, cache_failures=True)`.
A reply is one JSON object, `{"tool_calls": [...], "answer": [...] | null}` (G) or
`{"tool_calls": [...], "done": bool}` (N); prose around it is recovered with
`parse_json_recovering` (`json_recovered`). Tool calls written in the native encoding
(`<invoke name="tool"><parameter name="arg">value</parameter></invoke>`, `parse_invoke`) are
read when the reply's JSON object has none (no object, or `tool_calls` empty or absent): each
invoke block a tool call, its parameters the arguments (a value is taken as JSON where the
tool's schema does not admit a string, `_coerce`), trailing junk such as repeated closing tags
ignored; the `answer` or `done` is the JSON object's, else a parameter beside the blocks
(`invoke_encoded` on the turn and counted in the row; it counts as recovered). JSON tool calls,
when there are any, win; a reply with no invoke block parses as JSON alone. A reply that is
neither (or whose `answer` is not a list of strings, or `done` not a boolean) still counts its
call and records a parse error; it does not end the item. Up to `MAX_TOOL_CALLS` (3) tool
calls of a reply run in order (the rest are dropped and the agent is told); a final `answer`
or `done: true` ends the item (that reply's tool calls run first, so a read in it is opened);
running out of calls ends it unanswered (`ended` "cap"). A call the provider rejected for its
input (stored, Phase 3 P21) ends the item (`ended` "input_rejected"; a call made, as the
budget counts it, or cached when read back); every other model failure and a budget stop
propagate to `run_comparison`. **A tool call** names a tool of the arm and a JSON object of
arguments checked against the tool's input schema (as the MCP SDK checks them); it runs as the
`Tools` method of the same name with the run's pinned `handle`, and its result is the server's
text rendering (`mcp_server.render`, less the handle line) cut at `RESULT_CHARS` characters
(the cut is said, with what to do instead: a graph page's first line holds its counts and
`next_cursor`, so a cut keeps them, and the note names `next_cursor` and a smaller `limit`;
a `read` keeps its header line and cuts the document text at `RESULT_CHARS`,
the window `shown_span` credits, and a `browse` of a leaf keeps the leaf page and cuts the text
of its read range at the same window). An unknown tool, invalid arguments, a refusal
(`ToolError`) or any other error of the call is returned to the agent as the call's result and
counted (`tool_errors`), never raised.

**Scoring by code.** G (`score_g`): the answer's identifiers keyed by `golden.graph.answer_key`
of the item's answer type (provisions key to their section), duplicates once; `exact` is set
equality with `gold_ids`, `f1` from precision and recall (an unanswered item: not exact, F1 0).
N (`score_n`): `opened` credits exactly the span shown to the agent, in both arms, through one
rule (`shown_span`): every `read` range and every `browse` leaf's `read` range, each cut at the
same `RESULT_CHARS` window (a range longer than the window credits only its first
`RESULT_CHARS` characters), as `Evidence` (document and span); `found` is whether any opened
span overlaps a gold evidence span.

**Items.** G (`g_items`): the phrased items of the `split` (default `test`) of gov-graph and
research-graph v0.1, each run against its own corpus's store. N (`n_items`): `N_GOV_ITEMS` (40)
gov v0.2 test items, `insufficient` excluded, stratified by question type (largest-remainder
proportional allocation, ties by type name) and drawn within each type by the SHA-256 of
`<seed>:<item id>` (`N_SEED`), plus every bench-procedures test item (35), each against its
corpus's store. Each item is an `AgentItem` (the item, its corpus, its store and, for a G test
item whose corpus has strata pre-registered by `adr-eval golden graph --strata`, its stratum:
the user's stratification, Task 15, which rows store and summaries split by in `by_stratum`;
the §16 gates read every item). `n_items(split="dev")` gives the dev items, for canaries only.

**The run** (`run_comparison`), as the Phase 4 loop (`sim.agent.run_rounds`) runs its rounds:
before any call or file it refuses an unknown kind or arm, no items, a store whose `graph/HEAD`
is not its current graph (the handle of each store, `handles.current`, must name `graph/HEAD`;
every tool call of the run is pinned to it), and an output directory that holds a run. The ACL
of the item's store is kept fresh before every item (`probes.tables.keep_fresh`). When the
remaining budget (`client.budget`, every transport attempt counts) is below the item's call cap,
the run stops before the item (`status` "stopped at budget"); a stop inside an item (a retry,
or a replay that misses the cache) drops that item, so rows and transcripts hold whole items
only. `canary` runs the first item only and stops for inspection (`status` "canary"); a replay
(`replay=True`) has no pre-check: every call must be a cache hit. Any other failure writes
the summary (`failed: <type>`) for the whole items done and is raised again.

**Outputs** (local, under the run directory in `OUT_ROOT`, `runs/`, gitignored): `config.json`
(kind, arm, tools, prompt version, model, caps, the stores and their pinned handles),
`items.jsonl` (the planned items' ids, corpora and groups), `rows.jsonl` (one row per whole item:
calls, `made` and `cached`, prompt and completion tokens, seconds, served models, how it ended,
the score), `transcripts/<item>.json` (every reply and tool result), and `summary.json`, which
holds totals only (overall, per corpus, per template for G and per question type for N): no
item id, question, answer or transcript.

**Replay** (T2, `replay_compare`): a replay of a run (the `adr-eval agent replay` command: the
run's items in its order, its model profile at `--max-calls 0`, `replay=True`) must give byte
for byte the same transcripts and the same rows less `made`, `cached` and `seconds`.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import re
import statistics
import time
from dataclasses import dataclass
from datetime import date
from importlib import resources
from pathlib import Path
from string import Template
from typing import Any, Literal

from adr_eval.golden.graph import GraphItem, answer_key
from adr_eval.llm import CachedFailure, ModelError, ModelOutputError, parse_json_recovering
from adr_eval.models import Evidence
from adr_eval.pipeline import BudgetExceeded
from adr_store import acl

__all__ = ["CALLER", "G_ARMS", "G_MAX_CALLS", "G_PROMPT_VERSION", "MAX_TOKENS", "MAX_TOOL_CALLS",
           "N_ARMS", "N_GOV_ITEMS", "N_MAX_CALLS", "N_PROMPT_VERSION", "N_SEED", "OUT_ROOT",
           "REPLY_MARK", "RESULT_CHARS", "TOOLS_END", "TOOLS_START", "AgentError", "AgentItem",
           "NItem", "g_items", "n_items", "pinned_handle", "render_transcript", "replay_compare",
           "run_comparison", "run_item", "score_g", "score_n", "shown_span", "system_prompt",
           "tool_specs"]

G_ARMS = {"graph": ("graph_find", "graph_neighbors", "graph_paths", "related", "read"),
          "flat": ("search", "read", "grep", "sql", "describe_tables", "query_table", "define",
                   "rule_lookup", "unit_search")}
N_ARMS = {"tree": ("browse", "read", "grep"), "flat": ("search", "read", "grep")}
G_MAX_CALLS = 3
N_MAX_CALLS = 4
MAX_TOOL_CALLS = 3
MAX_TOKENS = 1500
G_PROMPT_VERSION = "graph-agent@1"
N_PROMPT_VERSION = "nav-agent@1"
N_GOV_ITEMS = 40
N_SEED = 20261108
OUT_ROOT = Path("runs")    # where `adr-eval agent graph | nav` writes by default (tests redirect)
CALLER = "user:auditor"    # every tool call runs as the auditor (the Phase 5 harness's caller)
RESULT_CHARS = 8000        # a tool result shown to the agent is cut here (the cut is said)
CONFIG_FORMAT = "agent5-config@1"
SUMMARY_FORMAT = "agent5-summary@1"
TOOLS_START = "== Tools =="
TOOLS_END = "== End of tools =="
REPLY_MARK = "== Your reply "
QUESTION = "== The question =="
DONE = "== What happened =="
KINDS = ("G", "N")
_ARMS = {"G": G_ARMS, "N": N_ARMS}
_CAPS = {"G": G_MAX_CALLS, "N": N_MAX_CALLS}
_VERSIONS = {"G": G_PROMPT_VERSION, "N": N_PROMPT_VERSION}
_TEMPLATES = {"G": "prompts/graph_agent.txt", "N": "prompts/nav_agent.txt"}
_ANSWER_KINDS = {
    "provision": 'sections of the Code of Federal Regulations, each as "33 CFR 117.31"',
    "fr_document": 'Federal Register document numbers, each as "2019-27958"',
    "paper": 'papers, each by its arXiv id (as "2501.00001"), its DOI (as "10.1000/xyz") or the '
             'catalogue id the tools show (as "url:0123456789abcdef")',
    "author": "author names, each as the papers write it",
    "venue": "venues (journals or conferences), each named as the papers name it"}
_REPLAY_ONLY = ("made", "cached", "seconds")   # a replay reads from the cache what a run made


class AgentError(Exception):
    """A comparison that cannot run (refused before any call or file)."""


# -- items -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class NItem:
    """An item of comparison N: its gold is evidence spans."""

    id: str
    golden: str                      # "gov-v0.2" or "bench-procedures"
    corpus: str                      # "gov" or "bench"
    group: str                       # the gov v0.2 question type, or "bench-procedures"
    question: str
    as_of: date | None
    gold: tuple[Evidence, ...]


@dataclass(frozen=True)
class AgentItem:
    """An item (`GraphItem` for G, `NItem` for N) bound to its corpus's store."""

    item: GraphItem | NItem
    corpus: str
    store: Path
    stratum: str | None = None       # G test items: the pre-registered stratum (Task 15)

    @property
    def id(self) -> str:
        return self.item.item_id if isinstance(self.item, GraphItem) else self.item.id

    @property
    def group(self) -> str:
        return self.item.template if isinstance(self.item, GraphItem) else self.item.group

    @property
    def question(self) -> str:
        return self.item.question or ""


def _bind(item) -> AgentItem:
    if isinstance(item, AgentItem):
        return item
    return AgentItem(item, item.corpus, Path("."))


def g_items(stores: dict[str, Path], split: str = "test") -> list[AgentItem]:
    """The phrased `split` items of gov-graph and research-graph v0.1 (gov first, each sorted by
    id), each bound to `stores[corpus]`. A test item carries its corpus's pre-registered stratum
    (`golden.graph_plans.load_strata`) when the corpus has strata registered. AgentError when a
    set or a store is missing, or registered strata are stale or leave out a test item."""
    from adr_eval.golden import graph as gg
    from adr_eval.golden import graph_plans

    out = []
    for corpus in ("gov", "research"):
        if corpus not in stores:
            raise AgentError(f"no store given for corpus {corpus}")
        path = gg.graph_dir(corpus) / "items.jsonl"
        if not path.is_file():
            raise AgentError(f"{path}: {corpus}-graph v0.1 not found; `adr-eval golden graph "
                             f"--gen --corpus {corpus}` generates it")
        items = sorted((i for i in gg.load_items(path)
                        if i.question is not None and i.split == split),
                       key=lambda i: i.item_id)
        strata = None
        if split == "test":
            try:
                strata = graph_plans.load_strata(corpus, path)
            except graph_plans.StrataError as e:
                raise AgentError(str(e)) from e
            if strata is not None and (missing := [i.item_id for i in items
                                                   if i.item_id not in strata]):
                raise AgentError(f"{len(missing)} {corpus}-graph test item(s) have no "
                                 f"pre-registered stratum")
        out += [AgentItem(i, corpus, Path(stores[corpus]),
                          None if strata is None else strata[i.item_id]) for i in items]
    return out


def _draw_rank(seed: int, item_id: str) -> str:
    return hashlib.sha256(f"{seed}:{item_id}".encode()).hexdigest()


def _allocate(counts: dict[str, int], n: int) -> dict[str, int]:
    """Largest-remainder proportional allocation of `n` over `counts` (ties by name)."""
    total = sum(counts.values())
    quota = {t: n * c / total for t, c in counts.items()}
    got = {t: int(q) for t, q in quota.items()}
    order = sorted(counts, key=lambda t: (-(quota[t] - got[t]), t))
    for t in order[:n - sum(got.values())]:
        got[t] += 1
    return got


def n_items(store_gov: Path, store_bench: Path, *, seed: int = N_SEED,
            split: str = "test") -> list[AgentItem]:
    """The items of comparison N (module text): `N_GOV_ITEMS` gov v0.2 test items stratified by
    question type (`insufficient` excluded), sorted by id, then every bench-procedures test item,
    sorted by id; bound to `store_gov` and `store_bench`. `split="dev"` (canaries only): every
    gov v0.2 dev item outside `insufficient`, then every bench-procedures dev item, each sorted
    by id."""
    from adr_eval import phase4, phase5

    if split not in ("test", "dev"):
        raise AgentError(f"split must be test or dev, got {split!r}")
    if split == "dev":
        gov_dev = sorted((i for i in phase5.load_items("gov-v0.2") if i.split == "dev"
                          and i.qtype not in (None, "insufficient")), key=lambda i: i.id)
        bench_dev = sorted((i for i in phase4.load_items("bench-procedures")
                            if i.split == "dev"), key=lambda i: i.id)
        return ([AgentItem(NItem(i.id, "gov-v0.2", "gov", i.qtype, i.question, i.as_of,
                                 tuple(i.gold)), "gov", Path(store_gov)) for i in gov_dev]
                + [AgentItem(NItem(i.id, "bench-procedures", "bench", "bench-procedures",
                                   i.question, None, tuple(i.gold)), "bench", Path(store_bench))
                   for i in bench_dev])
    pool: dict[str, list] = {}
    for i in phase5.load_items("gov-v0.2"):
        if i.split == "test" and i.qtype not in (None, "insufficient"):
            pool.setdefault(i.qtype, []).append(i)
    if sum(map(len, pool.values())) < N_GOV_ITEMS:
        raise AgentError(f"gov v0.2 has {sum(map(len, pool.values()))} test items outside "
                         f"insufficient, fewer than {N_GOV_ITEMS}")
    shares = _allocate({t: len(v) for t, v in pool.items()}, N_GOV_ITEMS)
    gov = sorted((i for t, items in pool.items()
                  for i in sorted(items, key=lambda i: (_draw_rank(seed, i.id), i.id))[:shares[t]]),
                 key=lambda i: i.id)
    bench = [i for i in phase4.load_items("bench-procedures") if i.split == "test"]
    return ([AgentItem(NItem(i.id, "gov-v0.2", "gov", i.qtype, i.question, i.as_of,
                             tuple(i.gold)), "gov", Path(store_gov)) for i in gov]
            + [AgentItem(NItem(i.id, "bench-procedures", "bench", "bench-procedures",
                               i.question, None, tuple(i.gold)), "bench", Path(store_bench))
               for i in sorted(bench, key=lambda i: i.id)])


# -- scoring ------------------------------------------------------------------------------------

def score_g(item: GraphItem, answer: list[str] | None) -> dict:
    """{answered, exact, f1, precision, recall} of `answer` against the item's `gold_ids`, by
    `answer_key` of its answer type (duplicates once)."""
    if answer is None:
        return {"answered": False, "exact": False, "f1": 0.0, "precision": 0.0, "recall": 0.0}
    got = {answer_key(item.answer_type, a) for a in answer}
    gold = set(item.gold_ids)
    hit = len(got & gold)
    p = hit / len(got) if got else 0.0
    r = hit / len(gold) if gold else 0.0
    return {"answered": True, "exact": got == gold, "f1": 2 * p * r / (p + r) if hit else 0.0,
            "precision": p, "recall": r}


def _overlaps(a: Evidence, b: Evidence) -> bool:
    return a.doc_id == b.doc_id and a.char_start < b.char_end and b.char_start < a.char_end


def score_n(item: NItem, opened: list[Evidence]) -> dict:
    """{found, n_opened}: whether any opened span overlaps a gold evidence span of the item."""
    item = getattr(item, "item", item)
    return {"found": any(_overlaps(o, g) for o in opened for g in item.gold),
            "n_opened": len(opened)}


# -- the tools ----------------------------------------------------------------------------------

@functools.lru_cache(maxsize=8)
def _mcp_tools(store_path: str) -> tuple:
    """The tools `adr mcp` lists over the store (every layer served), as MCP `Tool`s."""
    from adr_store import mcp_server
    from adr_store.tools import ToolError

    try:     # McpUnavailable (no `mcp` extra) is a ToolError, as is a missing store
        server = mcp_server.build_server(Path(store_path), CALLER, all_layers=True)
    except ToolError as e:
        raise AgentError(str(e)) from e
    return tuple(asyncio.run(server.list_tools()))


def _schema(obj: Any, *, props: bool = False) -> Any:
    """A JSON schema without its `title` keys (a `properties` map keeps its argument names)."""
    if isinstance(obj, dict):
        return {k: _schema(v, props=k == "properties" and not props) for k, v in obj.items()
                if props or k != "title"}
    if isinstance(obj, list):
        return [_schema(v) for v in obj]
    return obj


def _compiled_doc(doc: str) -> str:
    """`doc` as the Python 3.13 compiler stores a docstring: tabs expanded, the first line's
    leading spaces and the other lines' common indentation removed. Python 3.12 keeps the source
    indentation, so without this the agent's prompt, and its reply-cache key, would depend on
    the interpreter. Every measured run used 3.13, whose docstrings this leaves as they are.
    Not `inspect.cleandoc`, which also drops blank lines at both ends."""
    first, *rest = doc.expandtabs().split("\n")
    margin = min((len(x) - len(x.lstrip(" ")) for x in rest if x.strip(" ")), default=0)
    return "\n".join([first.lstrip(" "),
                      *(x[min(margin, len(x) - len(x.lstrip(" "))):] for x in rest)])


def tool_specs(store_path: Path, names: tuple[str, ...]) -> list[dict]:
    """[{name, description, input_schema}] of `names`, in that order, as the MCP server lists
    them, with the `handle` argument and the schemas' titles left out (module text) and each
    description the same on every Python (`_compiled_doc`)."""
    listed = {t.name: t for t in _mcp_tools(str(Path(store_path)))}
    out = []
    for n in names:
        if n not in listed:
            raise AgentError(f"the MCP server lists no tool {n!r}")
        schema = json.loads(json.dumps(listed[n].input_schema))
        schema["properties"].pop("handle", None)
        if "required" in schema:
            schema["required"] = [r for r in schema["required"] if r != "handle"]
        schema.get("$defs", {}).pop("Handle", None)
        if not schema.get("$defs", True):
            schema.pop("$defs")
        out.append({"name": n, "description": _compiled_doc(listed[n].description),
                    "input_schema": _schema(schema)})
    return out


def tool_list(specs: list[dict]) -> str:
    return "\n\n".join(f"### {s['name']}\n{s['description'].strip()}\nInput schema: "
                       + json.dumps(s["input_schema"], ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")) for s in specs)


@functools.cache
def _template(kind: str) -> Template:
    return Template(resources.files("adr_eval").joinpath(_TEMPLATES[kind]).read_text(
        encoding="utf-8"))


def system_prompt(kind: str, specs: list[dict]) -> str:
    """The system prompt of comparison `kind` with the tools `specs` (the same template for
    every arm: only the tool list block differs)."""
    if kind not in KINDS:
        raise AgentError(f"kind must be G or N, got {kind!r}")
    return _template(kind).substitute(tools=tool_list(specs), max_calls=_CAPS[kind],
                                      max_tool_calls=MAX_TOOL_CALLS)


def pinned_handle(store_path: Path) -> dict:
    """The handle of the store as it is now, which must name its `graph/HEAD` (AgentError)."""
    from adr_store import handles
    from adr_store.graph.overlay import read_graph_head
    from adr_store.store import Store, StoreError

    try:
        store = Store.open(Path(store_path))
    except StoreError as e:
        raise AgentError(str(e)) from e
    head = read_graph_head(store.path)
    h = handles.current(store.path, store.snapshot_id)
    if head is None or h.graph != head:
        raise AgentError(f"{store_path}: graph/HEAD {'is missing' if head is None else 'is not '
                         'the graph of the content snapshot and units in force'}; build and "
                         f"promote the graph (`adr graph build`, `adr graph promote`)")
    return h.model_dump()


def _render(name: str, res) -> str:
    """The server's text rendering of a result, less its handle line (the run pins it)."""
    from adr_store import mcp_server

    text = mcp_server.render(name, res)
    return text.rsplit("\nhandle: ", 1)[0] if "\nhandle: " in text else text


# what a cut result tells the agent to do instead (`_cut_note`): a graph page's header line
# holds its next_cursor, and its rows shorten with `limit`; every other tool says ask for less
_ASK = {"graph_neighbors": "use next_cursor (in the first line) for the next page, or a smaller "
                           "limit for shorter pages",
        "graph_paths": "use next_cursor (in the first line) for the next page, or a smaller "
                       "limit for shorter pages",
        "graph_find": "ask for fewer nodes with a smaller limit or kinds",
        "related": "ask for fewer nodes with a smaller k"}
_ASK_LESS = "ask for less, e.g. a narrower range"


def _cut_note(more: int, name: str | None = None) -> str:
    return f"\n[cut: {more} more characters not shown; {_ASK.get(name, _ASK_LESS)}]"


def _cut(text: str, name: str | None = None) -> str:
    if len(text) <= RESULT_CHARS:
        return text
    return text[:RESULT_CHARS] + _cut_note(len(text) - RESULT_CHARS, name)


def shown_span(doc_id: str, start: int, end: int) -> Evidence | None:
    """The span of a document range the agent is credited with opening (N): the range's first
    `RESULT_CHARS` characters, the window a `read` shows; None for an empty range. The one rule
    for both arms: a `read` and a `browse` leaf of the same range credit the same span."""
    end = min(end, start + RESULT_CHARS)
    if end <= start:
        return None
    return Evidence(doc_id=doc_id, char_start=start, char_end=end, quote="")


def _read_text(res) -> str:
    """A `read` result as the agent sees it: the server's rendering with the document text cut
    at the `RESULT_CHARS` window (`shown_span`), the cut said."""
    text = _render("read", res)
    header = text[:len(text) - len(res.text)]                # the line before the text
    if len(res.text) <= RESULT_CHARS:
        return text
    return header + res.text[:RESULT_CHARS] + _cut_note(len(res.text) - RESULT_CHARS)


def _browse_text(res) -> str:
    """A `browse` result as the agent sees it (FR3): a leaf's page whole, then the text of its
    read range cut at the `RESULT_CHARS` window (`shown_span`), the cut said; a directory's
    page cut as any other result."""
    from dataclasses import replace

    if res.text is None:
        return _cut(_render("browse", res))
    if len(res.text) > RESULT_CHARS:
        res = replace(res, text=res.text[:RESULT_CHARS] + _cut_note(len(res.text) - RESULT_CHARS))
    return _render("browse", res)


def _opened(name: str, res, store) -> Evidence | None:
    """The span a `read` showed, or the same window of a `browse` leaf's read range (the
    leaf's end is the document's when absent): `shown_span` for both."""
    if name == "read":
        return shown_span(res.doc_id, res.char_start, res.char_end)
    if name == "browse" and res.kind == "leaf" and res.read is not None:
        r = res.read
        end = r.get("end")
        if end is None:
            end = len(store.text(r["doc_id"]))
        return shown_span(r["doc_id"], r.get("start") or 0, end)
    return None


def _call_tool(tools, specs: dict[str, dict], call: Any, handle: dict, *,
               coerce: bool = False) -> tuple[dict, Any]:
    """One tool call of the agent: ({tool, args, ok, result}, the result object or None).
    `coerce` (the parser read the call from invoke blocks; never a field the reply writes):
    its raw-text arguments are typed by the tool's schema first (`_coerce`)."""
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import best_match

    from adr_store.tools import ToolError

    if not isinstance(call, dict):
        return {"tool": None, "args": None, "ok": False,
                "result": 'error: a tool call is {"tool": <name>, "args": {...}}'}, None
    name, args = call.get("tool"), call.get("args")
    args = {} if args is None else args
    out = {"tool": name, "args": args}
    if not isinstance(name, str) or name not in specs:
        return out | {"ok": False, "result": f"error: unknown tool {name!r}; the tools are "
                                             f"{', '.join(specs)}"}, None
    if coerce and isinstance(args, dict):
        args = _coerce(args, specs[name]["input_schema"])
        out = {"tool": name, "args": args}
    if not isinstance(args, dict):
        return out | {"ok": False, "result": "error: invalid arguments: args must be a JSON "
                                             "object"}, None
    err = best_match(Draft202012Validator(specs[name]["input_schema"]).iter_errors(args))
    if err is not None:
        where = "/".join(map(str, err.absolute_path))
        return out | {"ok": False, "result": f"error: invalid arguments"
                                             f"{f' ({where})' if where else ''}: "
                                             f"{err.message}"}, None
    try:
        res = getattr(tools, name)(**args, handle=handle)
    except ToolError as e:
        return out | {"ok": False, "result": f"error: {e}"}, None
    except Exception as e:  # noqa: BLE001 - a tool error goes back to the agent, never raised
        return out | {"ok": False, "result": f"error: {type(e).__name__}: {e}"}, None
    shown = (_read_text(res) if name == "read" else _browse_text(res) if name == "browse"
             else _cut(_render(name, res), name))
    return out | {"ok": True, "result": shown}, res


# -- one item -----------------------------------------------------------------------------------

def _first_message(kind: str, item: AgentItem) -> str:
    inner = item.item
    lines = [QUESTION, item.question]
    if kind == "G":
        lines.append(f"Answer kind: {_ANSWER_KINDS[inner.answer_type]}.")
    if inner.as_of is not None:
        lines.append(f"The question is asked as of {inner.as_of.isoformat()}.")
    return "\n".join(lines)


def _dumps(v: Any) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False)


def _header(n: int, cap: int) -> str:
    return f"{REPLY_MARK}{n} of {cap}{', the last' if n == cap else ''} =="


def render_transcript(kind: str, item, turns: list[dict], cap: int | None = None) -> str:
    """The user message of the next agent call: the question, then each reply and what came of
    it, then the header of the reply to give."""
    item = _bind(item)
    cap = _CAPS[kind] if cap is None else cap
    parts = [_first_message(kind, item)]
    for n, t in enumerate(turns, 1):
        parts += [_header(n, cap), t["reply"], DONE]
        if t.get("failed"):
            parts.append(f"The call failed: {t['failed']}.")
            continue
        if not t["readable"]:
            parts.append("Your reply is not the JSON object the format asks for: nothing was "
                         "run.")
            continue
        for i, c in enumerate(t["calls"], 1):
            parts.append(f"Tool call {i}: {_dumps(c['tool'])} {_dumps(c['args'])}\n"
                         f"Result:\n{c['result']}")
        if t["dropped"]:
            parts.append(f"Only {MAX_TOOL_CALLS} tool calls of a reply run: {t['dropped']} more "
                         f"were not run.")
        if not t["calls"] and not t["dropped"]:
            parts.append("No tool call: nothing was run.")
    parts.append(_header(len(turns) + 1, cap))
    return "\n\n".join(parts)


_INVOKE = re.compile(r'<(?:\w+:)?invoke\s+name="([^"]*)"\s*>(.*?)</(?:\w+:)?invoke\s*>', re.DOTALL)
_PARAM = re.compile(r'<(?:\w+:)?parameter\s+name="([^"]*)"\s*>(.*?)</(?:\w+:)?parameter\s*>',
                    re.DOTALL)


def parse_invoke(text: str) -> tuple[list[dict], dict[str, str]] | None:
    """The native tool-call encoding of a reply (module text): ([{"tool", "args": {name: raw
    text}}, ...] in order, {name: raw text} of the parameters outside
    every invoke block), or None when the reply has neither an invoke block nor such a
    parameter. Unmatched or repeated closing tags are ignored."""
    calls = [{"tool": name, "args": {k: v.strip() for k, v in _PARAM.findall(body)}}
             for name, body in _INVOKE.findall(text)]
    top = {k: v.strip() for k, v in _PARAM.findall(_INVOKE.sub("", text))}
    return (calls, top) if calls or top else None


def _coerce(args: dict, schema: dict) -> dict:
    """Arguments read from the native encoding (raw text) typed by the tool's input schema: a
    value stays text where the schema admits a string (or says nothing), else it is read as
    JSON (left as text when it is none, for the schema check to report)."""
    props = schema.get("properties") or {}
    out = {}
    for k, raw in args.items():
        p = props.get(k) or {}
        types = set()
        for alt in [p, *(p.get("anyOf") or []), *(p.get("oneOf") or [])]:
            t = alt.get("type")
            types |= set(t) if isinstance(t, list) else ({t} if t else set())
        if not types or "string" in types or not isinstance(raw, str):
            out[k] = raw
            continue
        try:
            out[k] = json.loads(raw)
        except ValueError:
            out[k] = raw
    return out


def parse_reply(kind: str, text: str) -> dict:
    """{readable, json_recovered, tool_calls, final, invoke} of one reply: `final` is the answer
    (G; a list of strings or None) or `done` (N; a boolean, absent is false). The reply's JSON
    object (`parse_json_recovering`: one with `tool_calls`, else one with the answer or `done`)
    is read as it always was; when it has no tool calls (none, empty or absent, or there is no
    such object) and the reply holds invoke blocks (`parse_invoke`), the blocks are its tool
    calls (`invoke` true: their arguments are raw text for `_coerce`) and the answer or `done`
    is the JSON object's, else a parameter beside the blocks. JSON tool calls, when there are
    any, win; a reply with no invoke block parses exactly as before."""
    key = "answer" if kind == "G" else "done"
    none = {"readable": False, "json_recovered": False, "tool_calls": [], "final": None,
            "invoke": False}
    obj = None
    for required in (("tool_calls",), (key,)):
        try:
            obj, recovered = parse_json_recovering(text, required)
            break
        except ModelOutputError:
            continue
    invoke = False
    native = parse_invoke(text)
    if native is not None and (obj is None or not obj.get("tool_calls")):
        calls, top = native
        if obj is None:                   # no JSON object: the answer or done beside the blocks
            obj, recovered = {}, True
            if key in top:
                try:
                    obj[key] = json.loads(top[key])
                except ValueError:
                    return none
        if calls:                         # the blocks are the calls; JSON keeps answer / done
            obj, recovered, invoke = {**obj, "tool_calls": calls}, True, True
    if obj is None:
        return none
    calls, final = obj.get("tool_calls"), obj.get(key)
    calls = [] if calls is None else calls
    if not isinstance(calls, list):
        return none
    if kind == "G" and final is not None and not (
            isinstance(final, list) and all(isinstance(a, str) for a in final)):
        return none
    if kind == "N":
        final = False if final is None else final
        if not isinstance(final, bool):
            return none
    return {"readable": True, "json_recovered": recovered, "tool_calls": calls, "final": final,
            "invoke": invoke}


def run_item(kind: Literal["G", "N"], arm: str, item, tools, client, *,
             handle: dict | None = None, specs: list[dict] | None = None) -> dict:
    """One item in `arm` of comparison `kind` (module text): the row (item id, corpus, group,
    calls, made, cached, parse errors, tool calls and errors, prompt and completion tokens,
    seconds, served models, how it ended, the score: G answer and `score_g`, N opened and
    `score_n`) with its `transcript`. `tools` is a `Tools` over the item's store; `handle`
    (default `pinned_handle` of that store) pins every tool call."""
    if kind not in KINDS:
        raise AgentError(f"kind must be G or N, got {kind!r}")
    if arm not in _ARMS[kind]:
        raise AgentError(f"arm must be one of {', '.join(_ARMS[kind])}, got {arm!r}")
    item = _bind(item)
    handle = pinned_handle(tools.store_path) if handle is None else handle
    specs = tool_specs(tools.store_path, _ARMS[kind][arm]) if specs is None else specs
    by_name = {s["name"]: s for s in specs}
    system = system_prompt(kind, specs)
    cap = _CAPS[kind]
    t0 = time.perf_counter()
    turns: list[dict] = []
    opened: list[Evidence] = []
    served: set[str] = set()
    final, ended = None, "cap"
    calls = made = prompt_tokens = completion_tokens = 0
    for _ in range(cap):
        user = render_transcript(kind, item, turns, cap)
        calls += 1
        try:
            c = client.complete(system, user, max_tokens=MAX_TOKENS, cache_failures=True)
        except CachedFailure as e:          # an input rejection, stored (Phase 3 P21)
            # a fresh rejection (raised from the provider's InputRejected) is a call made,
            # as the budget counts it; one read back from the cache is a cached call
            made += e.__cause__ is not None
            turns.append({"reply": "", "readable": False, "failed": str(e)})
            ended = "input_rejected"
            break
        prompt_tokens += c.input_tokens
        completion_tokens += c.output_tokens
        made += not c.cached
        if c.served_model is not None:
            served.add(c.served_model)
        p = parse_reply(kind, c.text)
        turn = {"reply": c.text, "readable": p["readable"],
                "json_recovered": p["json_recovered"], "served_model": c.served_model,
                "calls": [], "dropped": max(0, len(p["tool_calls"]) - MAX_TOOL_CALLS),
                "final": p["final"]}
        if p["invoke"]:
            turn["invoke_encoded"] = True
        for call in p["tool_calls"][:MAX_TOOL_CALLS]:
            record, res = _call_tool(tools, by_name, call, handle, coerce=p["invoke"])
            turn["calls"].append(record)
            if res is not None and kind == "N":
                ev = _opened(record["tool"], res, tools.store)
                if ev is not None:
                    opened.append(ev)
        turns.append(turn)
        if p["readable"] and (p["final"] is not None if kind == "G" else p["final"]):
            final, ended = p["final"], "answer" if kind == "G" else "done"
            break
    all_calls = [c for t in turns for c in t.get("calls", [])]
    row = {"item_id": item.id, "corpus": item.corpus, "group": item.group, "kind": kind,
           "arm": arm, "calls": calls, "made": made,
           "cached": calls - made,
           "parse_errors": sum(not t["readable"] and not t.get("failed") for t in turns),
           "json_recovered": sum(bool(t.get("json_recovered")) for t in turns),
           "invoke_encoded": sum(bool(t.get("invoke_encoded")) for t in turns),
           "tool_calls": len(all_calls), "tool_errors": sum(not c["ok"] for c in all_calls),
           "dropped_tool_calls": sum(t.get("dropped", 0) for t in turns),
           "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
           "seconds": round(time.perf_counter() - t0, 3), "served_models": sorted(served),
           "ended": ended}
    if kind == "G":
        row |= {"answer": final} | score_g(item.item, final)
        if item.stratum is not None:
            row["stratum"] = item.stratum
    else:
        row |= {"opened": [[e.doc_id, e.char_start, e.char_end] for e in opened]} | \
            score_n(item.item, opened)
    row["transcript"] = {"kind": kind, "arm": arm, "prompt_version": _VERSIONS[kind],
                         "system_sha256": hashlib.sha256(system.encode()).hexdigest(),
                         "item_id": item.id, "first_message": _first_message(kind, item),
                         "turns": turns}
    return row


# -- the run ------------------------------------------------------------------------------------

def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def _line(obj: dict) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n"


def _block(kind: str, rows: list[dict]) -> dict:
    """Totals of `rows` (no item id)."""
    tokens = [r["prompt_tokens"] + r["completion_tokens"] for r in rows]
    seconds = [r["seconds"] for r in rows]
    n = len(rows)
    out = {"items": n, "calls": sum(r["calls"] for r in rows),
           "prompt_tokens": sum(r["prompt_tokens"] for r in rows),
           "completion_tokens": sum(r["completion_tokens"] for r in rows),
           "tokens_median": statistics.median(tokens) if tokens else None,
           "seconds": round(sum(seconds), 3),
           "seconds_median": statistics.median(seconds) if seconds else None,
           "parse_errors": sum(r["parse_errors"] for r in rows),
           "tool_calls": sum(r["tool_calls"] for r in rows),
           "tool_errors": sum(r["tool_errors"] for r in rows),
           "ended": {e: sum(r["ended"] == e for r in rows)
                     for e in ("answer" if kind == "G" else "done", "cap", "input_rejected")}}
    if kind == "G":
        exact = sum(r["exact"] for r in rows)
        out |= {"answered": sum(r["answered"] for r in rows), "exact": exact,
                "exact_rate": exact / n if n else None,
                "f1_mean": sum(r["f1"] for r in rows) / n if n else None}
    else:
        found = sum(r["found"] for r in rows)
        out |= {"found": found, "found_rate": found / n if n else None,
                "opened": sum(r["n_opened"] for r in rows)}
    return out


def _totals(kind: str, rows: list[dict]) -> dict:
    """Totals overall, per corpus and per template (G) or question type (N); for G rows that
    carry a pre-registered stratum, also per stratum (`by_stratum`, every stratum named) and per
    stratum within each corpus (`by_corpus_stratum`)."""
    from adr_eval.golden.graph_plans import STRATA

    by = "by_template" if kind == "G" else "by_type"
    out = {"all": _block(kind, rows),
           "by_corpus": {c: _block(kind, [r for r in rows if r["corpus"] == c])
                         for c in sorted({r["corpus"] for r in rows})},
           by: {g: _block(kind, [r for r in rows if r["group"] == g])
                for g in sorted({r["group"] for r in rows})}}
    if kind == "G" and any(r.get("stratum") is not None for r in rows):
        out["by_stratum"] = {s: _block(kind, [r for r in rows if r.get("stratum") == s])
                             for s in STRATA}
        out["by_corpus_stratum"] = {
            c: {s: _block(kind, [r for r in rows if r["corpus"] == c and r.get("stratum") == s])
                for s in STRATA}
            for c in sorted({r["corpus"] for r in rows})}
    return out


def _items_sha256(items: list[AgentItem]) -> str:
    return hashlib.sha256("".join(_line({"id": i.id, "corpus": i.corpus, "group": i.group,
                                         "question": i.question}) for i in items)
                          .encode()).hexdigest()


def run_comparison(kind: Literal["G", "N"], arm: str, items: list, client, out_dir: Path, *,
                   canary: bool = False, replay: bool = False,
                   directory: Path = acl.DIRECTORY_PATH, policy: Path = acl.POLICY_PATH,
                   clock=acl.utc_now, meta: dict | None = None,
                   handles: dict[str, dict] | None = None) -> Path:
    """Run `items` (`AgentItem`s) in `arm` of comparison `kind` into the run directory
    `out_dir` (module text) and return it. The ACL of each item's store is kept fresh from
    `directory` and `policy` at `clock` before every item; every tool call runs as `CALLER` at
    `clock`. `meta` is recorded in `config.json` (the command's profile and split). `handles`
    (a replay: the handles its run recorded, by store path) pins each store's calls to those
    instead of the store's current handle (`pinned_handle`)."""
    from adr_eval.probes import tables as tp
    from adr_store.tools import Tools

    if kind not in KINDS:
        raise AgentError(f"kind must be G or N, got {kind!r}")
    if arm not in _ARMS[kind]:
        raise AgentError(f"arm must be one of {', '.join(_ARMS[kind])}, got {arm!r}")
    items = [_bind(i) for i in items]
    if not items:
        raise AgentError("a comparison needs at least one item")
    if canary:
        items = items[:1]
    out_dir = Path(out_dir)
    if (out_dir / "rows.jsonl").exists():
        raise ValueError(f"{out_dir} holds a run: every run writes a new directory")
    names = _ARMS[kind][arm]
    stores: dict[Path, dict] = {}
    for i in items:                             # before any call or file
        if i.store not in stores:
            handle = (pinned_handle(i.store) if handles is None
                      else handles.get(str(i.store)))
            if handle is None:
                raise AgentError(f"no recorded handle for the store {i.store}")
            stores[i.store] = {"handle": handle,
                               "specs": tool_specs(i.store, names),
                               "tools": Tools(i.store, acl=True, caller=CALLER, clock=clock)}
    corpora = {}
    for i in items:
        corpora.setdefault(i.corpus, str(i.store))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "transcripts").mkdir(exist_ok=True)
    model = getattr(client, "model", None)
    cap = _CAPS[kind]
    _write_json(out_dir / "config.json", {
        "format": CONFIG_FORMAT, "kind": kind, "arm": arm, "tools": list(names),
        "prompt_version": _VERSIONS[kind], "model": model, "max_tokens": MAX_TOKENS,
        "max_calls_per_item": cap, "max_tool_calls_per_reply": MAX_TOOL_CALLS,
        "result_chars": RESULT_CHARS, "caller": CALLER, "canary": canary, "replay": replay,
        "stores": {c: {"path": p, "handle": stores[Path(p)]["handle"]}
                   for c, p in sorted(corpora.items())},
        "items": len(items), "items_sha256": _items_sha256(items), "meta": meta or {}})
    (out_dir / "items.jsonl").write_text("".join(_line({"item_id": i.id, "corpus": i.corpus,
                                                        "group": i.group}) for i in items),
                                         encoding="utf-8")
    (out_dir / "rows.jsonl").write_bytes(b"")
    budget = getattr(client, "budget", None)
    rows: list[dict] = []
    stop: dict | None = None
    failure: Exception | None = None
    for k, item in enumerate(items):
        if (not replay and budget is not None and budget.max_calls is not None
                and budget.max_calls - budget.calls < cap):
            stop = {"reason": "calls", "error": None, "before_item": k}
            break
        ctx = stores[item.store]
        try:
            tp.keep_fresh(item.store, directory, policy, clock)
            row = run_item(kind, arm, item, ctx["tools"], client, handle=ctx["handle"],
                           specs=ctx["specs"])
        except Exception as e:  # noqa: BLE001 - whole items are summarised; raised again below
            if isinstance(e, BudgetExceeded):
                reason = (budget.stop_reason if budget is not None else None) or "calls"
            elif isinstance(e, ModelError):   # CachedFailure ends its item in run_item
                reason = "error"
            else:
                reason, failure = "failed", e
            stop = {"reason": reason, "error": type(e).__name__, "before_item": k}
            (out_dir / "transcripts" / f"{item.id}.json").unlink(missing_ok=True)
            break
        _write_json(out_dir / "transcripts" / f"{item.id}.json", row.pop("transcript"))
        with open(out_dir / "rows.jsonl", "a", encoding="utf-8") as f:
            f.write(_line(row))
        rows.append(row)
    if failure is not None:
        status = f"failed: {type(failure).__name__}"
    elif stop is not None:
        status = ("stopped at budget" if stop["reason"] in ("calls", "budget")
                  else "stopped: model error")
    else:
        status = "canary" if canary else "complete"
    served = sorted({m for r in rows for m in r["served_models"]}
                    | set(getattr(client, "served_models", ())))
    _write_json(out_dir / "summary.json", {
        "format": SUMMARY_FORMAT, "kind": kind, "arm": arm, "status": status, "stop": stop,
        "canary": canary, "items": {"planned": len(items), "done": len(rows)},
        "calls": {"made": sum(r["made"] for r in rows), "cached": sum(r["cached"] for r in rows),
                  "input_rejected": sum(r["ended"] == "input_rejected" for r in rows),
                  "budget_units": None if budget is None else budget.calls},
        "prompt_version": _VERSIONS[kind], "model": model, "served_models": served,
        "totals": _totals(kind, rows)})
    if failure is not None:
        raise failure
    return out_dir


# -- T2: a replay against its run -----------------------------------------------------------------

def _rows(run: Path) -> list[dict]:
    return [json.loads(x) for x in (Path(run) / "rows.jsonl").read_text(
        encoding="utf-8").splitlines() if x.strip()]


def replay_compare(run: Path, replay: Path) -> dict:
    """T2 of an agent run: `replay` (a run of the same kind, arm and items) against `run`. Every
    item must give the same row less `made`, `cached` and `seconds`, and the same
    `transcripts/<item>.json` bytes. {"items", "identical", "differ": [item ids]} (local);
    ValueError when `replay` is no replay of `run`."""
    run, replay = Path(run), Path(replay)
    ca, cb = (json.loads((d / "config.json").read_text(encoding="utf-8")) for d in (run, replay))
    a, b = _rows(run), _rows(replay)
    if (ca["kind"], ca["arm"]) != (cb["kind"], cb["arm"]) or \
            [r["item_id"] for r in a] != [r["item_id"] for r in b]:
        raise ValueError(f"{replay} is not a replay of {run}: other kind, arm or items")
    differ = []
    for ra, rb in zip(a, b, strict=True):
        name = f"{ra['item_id']}.json"
        same = ({k: v for k, v in ra.items() if k not in _REPLAY_ONLY}
                == {k: v for k, v in rb.items() if k not in _REPLAY_ONLY}
                and (run / "transcripts" / name).read_bytes()
                == (replay / "transcripts" / name).read_bytes())
        if not same:
            differ.append(ra["item_id"])
    return {"items": len(a), "identical": len(a) - len(differ), "differ": differ}
