"""The agent comparisons G and N (Phase 5 spec §12, §15, §16.1 T2; Task 12), with a stub agent
only: no model is called. The store is `graph_fixtures.make_gov_graph_store` (per-document access
synced at `T0`, a lexical index, its graph at graph/HEAD); every tool call runs as the auditor at
`NOW`, so the ACL stays fresh and `keep_fresh` re-syncs nothing. The stub agent
(`stub_agent`) is a `CachedStubClient` that finds the item by its question in the rendered
transcript, counts the replies already given, and answers with `script(item, turn, system,
user)` (a dict is sent as JSON, a string as it is)."""

from __future__ import annotations

import difflib
import json
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from adr_eval import agent5  # noqa: E402
from adr_eval.cache import Cache  # noqa: E402
from adr_eval.golden import graph as gg  # noqa: E402
from adr_eval.golden import units as gu  # noqa: E402
from adr_eval.llm import CachedStubClient  # noqa: E402
from adr_eval.models import Evidence, Provenance  # noqa: E402
from adr_store import tools  # noqa: E402
from adr_store.tables.extract import metered_client  # noqa: E402
from adr_store.units.ecfr import provisions  # noqa: E402
from tests.store.graph_fixtures import DOC_117_NEW, make_gov_graph_store  # noqa: E402
from tests.store.tables_fixtures import T0  # noqa: E402

NOW = T0 + timedelta(minutes=1)


# -- fixtures --------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def gov(tmp_path_factory):
    """(the gov graph store's path, its ACL directory, its ACL policy)."""
    store = make_gov_graph_store(tmp_path_factory.mktemp("agent5") / "gov")
    config = store.path.parent / f"{store.path.name}-acl"
    return store.path, config / "directory.json", config / "policy.json"


class ServedStub(CachedStubClient):
    """A cached stub whose provider reports the model that answered (as Claude Code does)."""

    def _attempt(self, system, user, max_tokens, repeat):
        return replace(super()._attempt(system, user, max_tokens, repeat),
                       served_model=self.model)


def stub_agent(cache_dir: Path, script, items, *, model: str = "stub-agent"):
    by = {i.question: i for i in items}

    def fn(system: str, user: str, repeat: int) -> str:
        (q,) = [q for q in by if q in user]
        turn = user.count(agent5.REPLY_MARK) - 1
        out = script(by[q], turn, system, user)
        return out if isinstance(out, str) else json.dumps(out)

    return ServedStub(model, Cache(Path(cache_dir)), fn)


def _ev(store_path: Path, ref: str) -> Evidence:
    from adr_store.store import Store

    p = next(x for x in provisions(Store.open(store_path), DOC_117_NEW) if x.provision_id == ref)
    return Evidence(doc_id=p.doc_id, char_start=p.start, char_end=p.end, quote=p.text)


def graph_item(store_path: Path, n: int, question: str, refs: list[str],
               template: str = "cites_out", corpus: str = "gov") -> gg.GraphItem:
    gold = sorted({gg.section_key(r) for r in refs})
    return gg.GraphItem(item_id=f"{corpus}-graph-{n:03d}", corpus=corpus, template=template,
                        params={"n": n}, question=question, answer_type="provision",
                        gold_ids=gold, gold_evidence=[_ev(store_path, r) for r in refs],
                        as_of=None, split="test", prompt_version=gg.PROMPT_VERSION)


@pytest.fixture
def g_items(gov):
    path = gov[0]
    items = [
        graph_item(path, 1, "Which sections does the drawtender rule cite?",
                   ["33 CFR 117.31(a)", "33 CFR 117.5(p1)"]),
        graph_item(path, 2, "Which sections set out the definitions of the part?",
                   ["33 CFR 117.4(p1)"], template="cites_in"),
        graph_item(path, 3, "Which sections cite the general opening rule?",
                   ["33 CFR 117.31(b)"], template="cites_in"),
    ]
    return [agent5.AgentItem(i, i.corpus, path) for i in items]


def n_item(store_path: Path, n: int, question: str, gold: list[Evidence],
           golden: str = "gov-v0.2", group: str = "factoid") -> agent5.AgentItem:
    item = agent5.NItem(f"{golden}-{n:03d}", golden, "gov", group, question, None, tuple(gold))
    return agent5.AgentItem(item, "gov", store_path)


def run(kind, arm, items, client, out_dir, gov, **kw):
    _, directory, policy = gov
    return agent5.run_comparison(kind, arm, items, client, out_dir, directory=directory,
                                 policy=policy, clock=lambda: NOW, **kw)


def make_tools(store_path: Path) -> tools.Tools:
    return tools.Tools(store_path, acl=True, caller=agent5.CALLER, clock=lambda: NOW)


def first_leaf(t: tools.Tools):
    """The first leaf of the auditor's tree (depth first, in index order)."""
    stack = ["/"]
    while True:
        b = t.browse(stack.pop())
        if b.kind == "leaf":
            return b
        stack += [b.path + c["name"] for c in reversed(b.children)]


def rows(out_dir: Path) -> list[dict]:
    return [json.loads(x) for x in (out_dir / "rows.jsonl").read_text().splitlines()]


def summary(out_dir: Path) -> dict:
    return json.loads((out_dir / "summary.json").read_text())


def answer_g(item, turn, system, user):
    """Turn 0 calls a tool of the arm; turn 1 answers with the gold."""
    if turn == 0:
        call = ({"tool": "graph_find", "args": {"text": "§117.31"}} if "graph_find" in system
                else {"tool": "search", "args": {"query": "drawtender"}})
        return {"tool_calls": [call], "answer": None}
    return {"tool_calls": [], "answer": list(item.item.gold_ids)}


def never_answers(item, turn, system, user):
    return {"tool_calls": [{"tool": "read", "args": {"doc_id": DOC_117_NEW, "start": 0,
                                                     "end": 40}}], "answer": None}


# -- the prompts ---------------------------------------------------------------------------------

def _tool_block(prompt: str) -> tuple[int, int]:
    start = prompt.index(agent5.TOOLS_START)
    return start, prompt.index(agent5.TOOLS_END, start) + len(agent5.TOOLS_END)


@pytest.mark.parametrize("kind", ["G", "N"])
def test_arms_differ_only_in_tools(kind, gov, g_items):
    """The two arms of a comparison render the same template for the same item: the system
    prompts differ only inside the tool list block, the first user messages not at all, and
    each tool's description is the MCP server's, dedented as Python 3.13 does it."""
    path = gov[0]
    arms = agent5.G_ARMS if kind == "G" else agent5.N_ARMS
    item = g_items[0] if kind == "G" else n_item(path, 1, "How must a drawtender act?", [])
    rendered = {}
    for arm, names in arms.items():
        specs = agent5.tool_specs(path, names)
        assert [s["name"] for s in specs] == list(names)
        rendered[arm] = (agent5.system_prompt(kind, specs),
                         agent5.render_transcript(kind, item, []))
    (a_sys, a_user), (b_sys, b_user) = rendered.values()
    assert a_user == b_user and item.question in a_user
    assert a_sys != b_sys
    (sa, ea), (sb, eb) = _tool_block(a_sys), _tool_block(b_sys)
    assert a_sys[:sa] == b_sys[:sb] and a_sys[ea:] == b_sys[eb:]
    lines_a, lines_b = a_sys.splitlines(), b_sys.splitlines()
    block_a = range(a_sys[:sa].count("\n"), a_sys[:ea].count("\n") + 1)
    block_b = range(b_sys[:sb].count("\n"), b_sys[:eb].count("\n") + 1)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, lines_a, lines_b,
                                                       autojunk=False).get_opcodes():
        if tag != "equal":
            assert all(i in block_a for i in range(i1, i2))
            assert all(j in block_b for j in range(j1, j2))
    # the descriptions are the MCP server's, and the handle is the harness's (pinned)
    mcp = {t.name: t for t in agent5._mcp_tools(str(path))}
    for s in agent5.tool_specs(path, ("read", "browse", "graph_paths")):
        assert s["description"] == agent5._compiled_doc(mcp[s["name"]].description)
        if sys.version_info >= (3, 13):       # nothing to dedent: the server's own bytes
            assert s["description"] == mcp[s["name"]].description
        assert s["description"] in agent5.system_prompt(kind, [s])
        assert "handle" not in s["input_schema"]["properties"]
    assert agent5.G_PROMPT_VERSION == "graph-agent@1"
    assert agent5.N_PROMPT_VERSION == "nav-agent@1"


# -- scoring ---------------------------------------------------------------------------------------

def test_g_scoring_exact_and_f1(gov, g_items):
    item = g_items[0].item           # gold: 33 CFR 117.31, 33 CFR 117.5
    assert item.gold_ids == ["33 CFR 117.31", "33 CFR 117.5"]
    exact = agent5.score_g(item, ["§ 117.31(a)", "33 CFR 117.5"])
    assert exact["exact"] is True and exact["f1"] == 1.0
    half = agent5.score_g(item, ["33 CFR 117.31", "33 CFR 117.40"])
    assert half["exact"] is False and half["f1"] == pytest.approx(0.5)
    assert half["precision"] == pytest.approx(0.5) and half["recall"] == pytest.approx(0.5)
    dup = agent5.score_g(item, ["33 CFR 117.31", "§ 117.31", "33 CFR 117.5"])
    assert dup["exact"] is True            # duplicates by key count once
    assert agent5.score_g(item, [])["f1"] == 0.0
    none = agent5.score_g(item, None)
    assert none["exact"] is False and none["f1"] == 0.0 and none["answered"] is False
    fr = item.model_copy(update={"answer_type": "fr_document", "gold_ids": ["2025-20001"]})
    assert agent5.score_g(fr, ["FR Doc. 2025-20001"])["exact"] is True


def test_g_paper_answers_name_the_catalogue_id_the_tools_show(gov, g_items):      # FR2
    """A paper with neither arXiv id nor DOI is keyed `url:<hash>`: the answer hint names that
    form, and an answer given as the graph node id scores."""
    item = g_items[0].item.model_copy(update={
        "answer_type": "paper", "gold_ids": ["2505.18458", "url:0123456789abcdef"],
        "corpus": "research"})
    hint = agent5._first_message("G", agent5.AgentItem(item, "research", gov[0]))
    assert "url:" in hint and "arXiv id" in hint and "DOI" in hint
    got = agent5.score_g(item, ["paper:2505.18458", "paper:url:0123456789abcdef"])
    assert got["exact"] is True


def test_n_scoring_by_opened_evidence(gov, tmp_path):
    path = gov[0]
    gold = Evidence(doc_id="d" * 64, char_start=100, char_end=200, quote="x" * 100)
    item = n_item(path, 1, "q", [gold]).item

    def ev(doc, s, e):
        return Evidence(doc_id=doc, char_start=s, char_end=e, quote="")

    assert agent5.score_n(item, [])["found"] is False
    assert agent5.score_n(item, [ev("d" * 64, 0, 100)])["found"] is False     # touching only
    assert agent5.score_n(item, [ev("d" * 64, 150, 300)])["found"] is True
    assert agent5.score_n(item, [ev("e" * 64, 100, 200)])["found"] is False
    # `opened` is every read range and every browse leaf fetched
    t = make_tools(path)
    leaf = first_leaf(t)
    target = _ev(path, "33 CFR 117.31(a)")
    items = [n_item(path, 2, "How must a drawtender act for an emergency vehicle?", [target])]

    def tree(item, turn, system, user):
        return {"tool_calls": [{"tool": "browse", "args": {"path": "/"}},
                               {"tool": "browse", "args": {"path": leaf.path}},
                               {"tool": "read", "args": {"doc_id": DOC_117_NEW,
                                                         "start": target.char_start,
                                                         "end": target.char_start + 20}}],
                "done": True}

    res = agent5.run_item("N", "tree", items[0], t,
                          stub_agent(tmp_path / "llm", tree, items))
    assert res["ended"] == "done" and res["calls"] == 1
    assert [tuple(o) for o in res["opened"]] == [
        (leaf.read["doc_id"], leaf.read["start"], leaf.read["end"]),
        (DOC_117_NEW, target.char_start, target.char_start + 20)]
    assert res["found"] is True and res["n_opened"] == 2
    # the flat arm has no browse: the call is a tool error returned to the agent, not raised
    res = agent5.run_item("N", "flat", items[0], t,
                          stub_agent(tmp_path / "llm-flat", tree, items))
    assert res["tool_errors"] == 2 and res["found"] is True
    turn = res["transcript"]["turns"][0]
    assert "unknown tool" in turn["calls"][0]["result"]


def test_n_opened_credits_the_shown_window_in_both_arms(gov, tmp_path, monkeypatch):
    """`opened` credits exactly the span shown, in both arms, through one rule (`shown_span`):
    a browse leaf longer than RESULT_CHARS credits only its shown prefix, a read of the same
    range credits the identical span, and a gold span wholly past the window is not found in
    either arm."""
    path = gov[0]
    t = make_tools(path)
    leaf = first_leaf(t)
    doc, start, end = leaf.read["doc_id"], leaf.read["start"], leaf.read["end"]
    window = 50
    assert end - start > window
    monkeypatch.setattr(agent5, "RESULT_CHARS", window)
    assert agent5.shown_span(doc, start, end) == Evidence(
        doc_id=doc, char_start=start, char_end=start + window, quote="")
    past = Evidence(doc_id=doc, char_start=start + window + 10, char_end=end, quote="x")
    inside = Evidence(doc_id=doc, char_start=start + 5, char_end=start + 15, quote="x")
    items = [n_item(path, 1, "Where are the terms of the part defined?", [past]),
             n_item(path, 2, "Which term is defined first in the part?", [inside])]
    calls = {"tree": {"tool": "browse", "args": {"path": leaf.path}},
             "flat": {"tool": "read", "args": {"doc_id": doc, "start": start, "end": end}}}
    got = {}
    for arm, call in calls.items():
        def script(item, turn, system, user, call=call):
            return {"tool_calls": [call], "done": True}

        for it in items:
            res = agent5.run_item("N", arm, it, t, stub_agent(tmp_path / f"{arm}-{it.id}",
                                                               script, items))
            got[arm, it.id] = (res["opened"], res["found"])
    for it, found in zip(items, (False, True), strict=True):
        assert got["tree", it.id] == got["flat", it.id] == ([[doc, start, start + window]],
                                                            found)
    # the read shows that window of text and says it cut the rest
    res = agent5.run_item("N", "flat", items[0], t, stub_agent(
        tmp_path / "flat-show", lambda *a: {"tool_calls": [calls["flat"]], "done": True},
        items))
    shown = res["transcript"]["turns"][0]["calls"][0]["result"]
    from adr_store.store import Store

    text = Store.open(path).text(doc)
    assert text[start:start + window] in shown and text[start:start + window + 1] not in shown
    assert f"[cut: {end - start - window} more characters not shown" in shown
    # FR3: a browse of the same leaf shows the same window of text, its header kept
    res = agent5.run_item("N", "tree", items[0], t, stub_agent(
        tmp_path / "tree-show", lambda *a: {"tool_calls": [calls["tree"]], "done": True},
        items))
    shown = res["transcript"]["turns"][0]["calls"][0]["result"]
    assert shown.startswith(leaf.index_text.rstrip("\n"))           # the leaf page, whole
    assert text[start:start + window] in shown and text[start:start + window + 1] not in shown
    assert f"[cut: {end - start - window} more characters not shown" in shown


def test_a_cut_graph_page_keeps_its_cursor_and_names_limit(gov, monkeypatch):     # compact
    """The G graph arm reads a graph page as the server renders it, cut at RESULT_CHARS: the
    header line (counts, limit, next_cursor) comes before every row, so the cut never hides
    the cursor, and the cut note names next_cursor and a smaller limit (graph_neighbors,
    graph_paths), a smaller limit (graph_find); the flat tools keep their note."""
    from adr_store.graph.model import node_id

    path = gov[0]
    t = make_tools(path)
    handle = agent5.pinned_handle(path)
    names = ("graph_find", "graph_neighbors", "graph_paths", "search")
    specs = {s["name"]: s for s in agent5.tool_specs(path, names)}
    fr1 = node_id("fr_document", "2025-20001")
    full = t.graph_neighbors(fr1, limit=2, handle=handle)
    header = agent5._render("graph_neighbors", full).splitlines()[0]
    assert "next_cursor: 2" in header
    monkeypatch.setattr(agent5, "RESULT_CHARS", len(header) + 30)
    calls = {"graph_neighbors": {"node": fr1, "limit": 2},
             "graph_paths": {"start": fr1, "predicates": ["in_docket", "^in_docket"]},
             "graph_find": {"text": "Drawbridge Operation Regulation; Smith River, NC"},
             "search": {"query": "drawbridge"}}
    shown = {name: agent5._call_tool(t, specs, {"tool": name, "args": args}, handle)[0]
             for name, args in calls.items()}
    assert all(x["ok"] for x in shown.values())
    nb = shown["graph_neighbors"]["result"]
    assert nb.startswith(header) and "\n2. " not in nb
    assert nb.endswith("more characters not shown; use next_cursor (in the first line) for "
                       "the next page, or a smaller limit for shorter pages]")
    assert shown["graph_paths"]["result"].endswith(
        "more characters not shown; use next_cursor (in the first line) for the next page, or "
        "a smaller limit for shorter pages]")
    assert shown["graph_find"]["result"].endswith(
        "more characters not shown; ask for fewer nodes with a smaller limit or kinds]")
    assert shown["search"]["result"].endswith(
        "more characters not shown; ask for less, e.g. a narrower range]")


# the SHA-256 of `tool_list` of each arm whose tools the compact graph rendering left alone, as
# at a966f14: only the G graph arm's tool documentation changed
UNCHANGED_ARMS = {
    ("G", "flat"): "c60e389d35404dfe9c37ba1d2b11a68fadb89fb9a1a86748699a02f9f6d90493",
    ("N", "tree"): "3db8ed300ab6b6c74a98f4fa05cac31327fdf602a938b13e245c674957ac184f",
    ("N", "flat"): "017d69d5e414d9e78806d1d1186b1482f09eec4a8c1e9f36d27876fb7571a613"}


# the same of the G graph arm, on Python 3.13 at 8bbc861: the documentation its measured run used
GRAPH_ARM = "2461caa5a162a95596e1032a22aba3bf363728e6330a29e66543cb0677b99133"


def test_only_the_graph_arm_tool_documentation_changed(gov):
    import hashlib

    for (kind, arm), want in UNCHANGED_ARMS.items():
        names = (agent5.G_ARMS if kind == "G" else agent5.N_ARMS)[arm]
        got = agent5.tool_list(agent5.tool_specs(gov[0], names))
        assert hashlib.sha256(got.encode()).hexdigest() == want, (kind, arm)
    graph = agent5.tool_list(agent5.tool_specs(gov[0], agent5.G_ARMS["graph"]))
    assert "next_cursor" in graph and '"limit"' in graph
    assert hashlib.sha256(graph.encode()).hexdigest() == GRAPH_ARM


# a docstring as written (Python 3.12 keeps it so) and as the 3.13 compiler stores it
DOCSTRINGS = [
    ("One line.", "One line."),
    ("  One line.  ", "One line.  "),
    ("Head.\n\n        Body.\n          Deeper.\n        ", "Head.\n\nBody.\n  Deeper.\n"),
    ("\n    Blank first.\n  \n      More.\n\n    ", "\nBlank first.\n\n  More.\n\n"),
    ("Head.\n\tTab.\n\t  Deeper.", "Head.\nTab.\n  Deeper."),
    ("Head.\n    \n  ", "Head.\n    \n  "),
    ("Head.\nNo margin.\n    In.", "Head.\nNo margin.\n    In."),
    ("", "")]


@pytest.mark.parametrize("written, stored", DOCSTRINGS)
def test_tool_documentation_is_the_same_on_every_python(written, stored):
    assert agent5._compiled_doc(written) == stored
    assert agent5._compiled_doc(stored) == stored     # 3.13's own docstrings do not change
    if sys.version_info >= (3, 13):
        ns: dict = {}
        exec(f"def f():\n    {written!r}\n", ns)
        assert ns["f"].__doc__ == stored


# -- the caps ------------------------------------------------------------------------------------

def test_call_cap_ends_item_unanswered(gov, g_items, tmp_path):
    path = gov[0]
    t = make_tools(path)
    res = agent5.run_item("G", "graph", g_items[0], t,
                          stub_agent(tmp_path / "a", never_answers, g_items))
    assert res["calls"] == agent5.G_MAX_CALLS == 3
    assert res["ended"] == "cap" and res["answer"] is None
    assert res["exact"] is False and res["f1"] == 0.0
    assert res["prompt_tokens"] > 0 and res["completion_tokens"] > 0
    assert res["served_models"] == ["stub-agent"]
    # a reply that is no JSON object counts its call and records parse_error; extra tool
    # calls beyond MAX_TOOL_CALLS are dropped; a bad tool or bad arguments is a tool error
    def messy(item, turn, system, user):
        if turn == 0:
            return "I think I will look around first."
        if turn == 1:
            return {"tool_calls": [{"tool": "graph_find", "args": {"text": "Coast Guard"}},
                                   {"tool": "graph_find", "args": {"nope": 1}},
                                   {"tool": "sql", "args": {"statement": "SELECT 1"}},
                                   {"tool": "graph_find", "args": {"text": "x"}}],
                    "answer": None}
        return "Here it is: " + json.dumps({"tool_calls": [], "answer": ["§ 117.31"]})

    res = agent5.run_item("G", "graph", g_items[0], t,
                          stub_agent(tmp_path / "b", messy, g_items))
    assert res["calls"] == 3 and res["parse_errors"] == 1
    assert res["tool_calls"] == 3 and res["dropped_tool_calls"] == 1
    assert res["tool_errors"] == 2
    assert res["ended"] == "answer" and res["answer"] == ["§ 117.31"]
    assert res["json_recovered"] == 1 and res["f1"] == pytest.approx(2 / 3)
    calls = res["transcript"]["turns"][1]["calls"]
    assert "invalid arguments" in calls[1]["result"] and "unknown tool" in calls[2]["result"]
    # N: four calls without `done`
    items = [n_item(path, 1, "How must a drawtender act?", [])]

    def browse_forever(item, turn, system, user):
        return {"tool_calls": [{"tool": "read", "args": {"doc_id": DOC_117_NEW, "start": 0,
                                                         "end": 10}}], "done": False}

    res = agent5.run_item("N", "flat", items[0], t,
                          stub_agent(tmp_path / "c", browse_forever, items))
    assert res["calls"] == agent5.N_MAX_CALLS == 4 and res["ended"] == "cap"
    assert res["n_opened"] == 4 and res["found"] is False


# -- the run -------------------------------------------------------------------------------------

def test_budget_stop_leaves_whole_rounds(gov, g_items, tmp_path):
    """The run stops before an item that could exceed --max-calls: rows and transcripts hold
    whole items only, and the summary says so with counts. --max-calls 0 makes no call; a
    stop inside an item (a replay that misses the cache) drops that item; a canary is one item.
    The summary holds totals only."""
    stub = stub_agent(tmp_path / "llm", never_answers, g_items)
    out = run("G", "graph", g_items, metered_client(5, client=stub), tmp_path / "r5", gov)
    assert summary(out)["status"] == "stopped at budget" and stub.calls == 3
    assert [r["item_id"] for r in rows(tmp_path / "r5")] == ["gov-graph-001"]
    assert sorted(p.name for p in (tmp_path / "r5" / "transcripts").iterdir()) == \
        ["gov-graph-001.json"]
    s = summary(tmp_path / "r5")
    assert s["status"] == "stopped at budget"
    assert s["items"] == {"planned": 3, "done": 1}
    assert s["calls"]["made"] == 3
    text = json.dumps(s)
    for i in g_items:
        assert i.id not in text and i.question not in text
    assert s["totals"]["all"]["items"] == 1
    assert set(s["totals"]["by_corpus"]) == {"gov"} and "cites_out" in s["totals"]["by_template"]
    # --max-calls 0 proves zero calls
    zero = stub_agent(tmp_path / "llm0", never_answers, g_items)
    out = run("G", "graph", g_items, metered_client(0, client=zero), tmp_path / "r0", gov)
    assert zero.calls == 0 and rows(tmp_path / "r0") == []
    assert summary(tmp_path / "r0")["items"] == {"planned": 3, "done": 0}
    # a stop inside an item drops it (the replay path has no pre-check)
    mid = stub_agent(tmp_path / "llm-mid", never_answers, g_items)
    out = run("G", "graph", g_items, metered_client(4, client=mid), tmp_path / "rm", gov,
              replay=True)
    assert summary(out)["status"] == "stopped at budget" and mid.calls == 4
    assert [r["item_id"] for r in rows(tmp_path / "rm")] == ["gov-graph-001"]
    assert len(list((tmp_path / "rm" / "transcripts").iterdir())) == 1
    # the canary: one item, then stop for inspection
    can = stub_agent(tmp_path / "llm-c", answer_g, g_items)
    out = run("G", "graph", g_items, metered_client(10, client=can), tmp_path / "rc", gov,
              canary=True)
    assert summary(out)["status"] == "canary" and can.calls == 2
    assert [r["item_id"] for r in rows(tmp_path / "rc")] == ["gov-graph-001"]
    assert rows(tmp_path / "rc")[0]["exact"] is True
    with pytest.raises(ValueError, match="holds a run"):
        run("G", "graph", g_items, metered_client(10, client=can), tmp_path / "rc", gov)


def test_a_fresh_input_rejection_counts_as_made(gov, g_items, tmp_path):
    """A call the provider rejects for its input is a call made (the budget counts it); its
    stored rejection, met again on a replay, is a cached call. made + cached = calls."""
    from adr_eval.llm import InputRejected

    class Rejects(ServedStub):
        def _attempt(self, system, user, max_tokens, repeat):
            self.calls += 1
            raise InputRejected("HTTP 400: prompt too long")

    item = g_items[:1]
    client = metered_client(5, client=Rejects("stub-agent", Cache(tmp_path / "llm"),
                                              lambda *a: ""))
    out = run("G", "graph", item, client, tmp_path / "run", gov)
    s, r = summary(out), rows(out)[0]
    assert r["ended"] == "input_rejected" and (r["calls"], r["made"], r["cached"]) == (1, 1, 0)
    assert s["calls"]["made"] == s["calls"]["budget_units"] == 1
    again = metered_client(0, client=Rejects("stub-agent", Cache(tmp_path / "llm"),
                                             lambda *a: ""))
    out = run("G", "graph", item, again, tmp_path / "replay", gov, replay=True)
    r = rows(out)[0]
    assert (r["calls"], r["made"], r["cached"]) == (1, 0, 1)
    assert summary(out)["calls"]["budget_units"] == 0


def test_a_refused_n_item_keeps_its_row_and_what_it_opened(gov, tmp_path):
    """A `claude -p` refusal on a later reply ends the N item "input_rejected" for one unit; the
    run goes on. The row stays in the denominator, scored on the evidence opened before the
    refusal, with the tokens of its answered replies only. Its replay is identical and free."""
    import subprocess

    from adr_eval.llm import ClaudeCodeClient

    path = gov[0]
    gold = _ev(path, "33 CFR 117.31(a)")
    items = [n_item(path, 1, "How must the first drawtender act?", [gold]),
             n_item(path, 2, "How must the second drawtender act?", [gold]),
             n_item(path, 3, "How must the third drawtender act?", [gold])]
    seen = []

    def fake(argv, stdin, timeout):
        (n,) = [i for i, it in enumerate(items) if it.question in stdin]
        turn = stdin.count(agent5.REPLY_MARK) - 1
        seen.append((n, turn))
        env = {"usage": {"input_tokens": 100, "output_tokens": 10},
               "modelUsage": {"stub-agent": {}}}
        if n < 2 and turn == 1:                       # items 1 and 2: refused on reply 2
            env |= {"is_error": True, "stop_reason": "refusal"}
            return subprocess.CompletedProcess(argv, 1, json.dumps(env), "")
        start = 0 if n == 1 else gold.char_start      # item 2 has not opened its gold
        env |= {"is_error": False, "stop_reason": "end_turn", "result": json.dumps(
            {"tool_calls": [{"tool": "read", "args": {"doc_id": DOC_117_NEW, "start": start,
                                                      "end": start + 10}}], "done": n == 2})}
        return subprocess.CompletedProcess(argv, 0, json.dumps(env), "")

    def meter(n):
        return metered_client(n, client=ClaudeCodeClient(
            "stub-agent", Cache(tmp_path / "llm"), runner=fake))

    out = run("N", "flat", items, meter(12), tmp_path / "run", gov)
    s, got = summary(out), rows(out)
    assert s["status"] == "complete" and s["items"] == {"planned": 3, "done": 3}
    assert seen == [(0, 0), (0, 1), (1, 0), (1, 1), (2, 0)]       # one attempt per refusal
    assert [r["ended"] for r in got] == ["input_rejected", "input_rejected", "done"]
    assert [(r["calls"], r["made"], r["cached"]) for r in got] == [(2, 2, 0), (2, 2, 0),
                                                                  (1, 1, 0)]
    assert s["calls"] == {"made": 5, "cached": 0, "input_rejected": 2, "budget_units": 5}
    assert [r["found"] for r in got] == [True, False, True]
    assert [r["prompt_tokens"] + r["completion_tokens"] for r in got] == [110, 110, 110]
    assert s["totals"]["all"]["items"] == 3
    assert s["totals"]["all"]["found_rate"] == pytest.approx(2 / 3)
    run("N", "flat", items, meter(0), tmp_path / "replay", gov, replay=True)
    assert len(seen) == 5
    assert agent5.replay_compare(tmp_path / "run", tmp_path / "replay") == {
        "items": 3, "identical": 3, "differ": []}


def test_replay_is_identical_with_zero_calls(gov, g_items, tmp_path):
    for kind, arm in (("G", "graph"), ("G", "flat")):
        stub = stub_agent(tmp_path / f"llm-{arm}", answer_g, g_items)
        first = tmp_path / f"{arm}-run"
        out = run(kind, arm, g_items, metered_client(20, client=stub), first, gov)
        assert summary(out)["status"] == "complete" and stub.calls == 6
        assert [r["exact"] for r in rows(first)] == [True, True, True]
        again = stub_agent(tmp_path / f"llm-{arm}", answer_g, g_items)
        replay = tmp_path / f"{arm}-replay"
        out = run(kind, arm, g_items, metered_client(0, client=again), replay, gov,
                  replay=True)
        assert again.calls == 0 and summary(out)["status"] == "complete"
        cmp = agent5.replay_compare(first, replay)
        assert cmp == {"items": 3, "identical": 3, "differ": []}
        assert all(r["cached"] == r["calls"] for r in rows(replay))
    # a run of another arm is not a replay
    with pytest.raises(ValueError, match="not a replay"):
        agent5.replay_compare(tmp_path / "graph-run", tmp_path / "flat-run")


def test_cli_agent_graph_and_replay(tmp_path, monkeypatch, capsys):
    """`adr-eval agent graph` over both corpora's stores under --max-calls (the ACL kept fresh
    at the real clock), then `adr-eval agent replay RUN` with zero calls; --max-calls is
    required."""
    from adr_eval import cli
    from adr_store.tables import extract

    store = make_gov_graph_store(tmp_path / "gov")
    path = store.path
    config = path.parent / f"{path.name}-acl"
    items = [graph_item(path, 1, "Which sections does the drawtender rule cite?",
                        ["33 CFR 117.31(a)", "33 CFR 117.5(p1)"]),
             graph_item(path, 2, "Which sections set out the definitions of the part?",
                        ["33 CFR 117.4(p1)"], template="cites_in")]
    research = graph_item(path, 9, "Which sections define a drawbridge for research?",
                          ["33 CFR 117.4(p2)"], template="coauthored", corpus="research")
    gg.write_items(gg.GOV_GRAPH_DIR, items + [items[0].model_copy(update={
        "item_id": "gov-graph-005", "split": "dev", "question": "A dev question?"})], [])
    gg.write_items(gg.RESEARCH_GRAPH_DIR, [research], [])
    bound = [agent5.AgentItem(i, i.corpus, path) for i in items + [research]]
    stub = stub_agent(tmp_path / "llm", answer_g, bound)
    made = []

    def meter(max_calls, *, client=None, profile=None):
        assert profile == "claude_code_sonnet"
        made.append(metered_client(max_calls, client=stub))
        return made[-1]

    monkeypatch.setattr(extract, "metered_client", meter)
    base = ["agent", "graph", "--arm", "graph", "--split", "test", "--store-gov", str(path),
            "--store-research", str(path), "--directory", str(config / "directory.json"),
            "--policy", str(config / "policy.json"), "--out", str(tmp_path / "runs")]
    with pytest.raises(SystemExit):
        cli.main(base)                                    # no --max-calls
    assert cli.main(base + ["--max-calls", "20"]) == 0
    out = capsys.readouterr().out
    assert "status: complete" in out and "3 of 3 item(s)" in out
    (run_dir,) = (tmp_path / "runs").iterdir()
    s = summary(run_dir)
    assert s["totals"]["by_corpus"]["gov"]["items"] == 2
    assert s["totals"]["by_corpus"]["research"]["items"] == 1
    assert s["totals"]["all"]["exact"] == 3
    assert s["served_models"] == ["stub-agent"] and s["model"] == "stub-agent"
    # the replay pins every call to the handles the run recorded, not to the store's current
    # ones (which a later promotion may have moved)
    def moved(store_path):
        raise agent5.AgentError("graph/HEAD has moved since the run")

    monkeypatch.setattr(agent5, "pinned_handle", moved)
    assert cli.main(["agent", "replay", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "3 of 3 item(s) identical" in out and "0 budget unit(s)" in out
    assert made[-1].budget.calls == 0 and stub.calls == 6
    (replay_dir,) = [d for d in (tmp_path / "runs").iterdir() if d != run_dir]
    stores = [json.loads((d / "config.json").read_text())["stores"] for d in (run_dir, replay_dir)]
    assert stores[0] == stores[1]


# -- the N items -----------------------------------------------------------------------------------

def _bench_items(n_test: int = 35, n_dev: int = 5) -> list[str]:
    prov = Provenance(model="stub", prompt_hash="0" * 64, seed=1,
                      created="2026-06-26T00:00:00Z")
    out = []
    for k in range(n_test + n_dev):
        ev = Evidence(doc_id="b" * 64, char_start=k * 10, char_end=k * 10 + 5, quote="xxxxx")
        item = gu.ProcedureItem(id=f"bench-procedures-{k:03d}", corpus="bench-procedures",
                                snapshot="0" * 64, question=f"How do I do task {k}?",
                                gold=f"doc{k}", evidence=[ev],
                                split="test" if k < n_test else "dev", provenance=prov,
                                status="auto_verified")
        out.append(item.model_dump_json() + "\n")
    return out


def test_n_items_sample_is_seeded_and_stratified(tmp_path):
    from adr_eval import phase5

    d = gu.procedures_dir("bench-procedures")
    d.mkdir(parents=True, exist_ok=True)
    (d / "items.jsonl").write_text("".join(_bench_items()), encoding="utf-8")
    gov_path, bench_path = tmp_path / "gov", tmp_path / "bench"
    items = agent5.n_items(gov_path, bench_path)
    gov_items = [i for i in items if i.corpus == "gov"]
    bench = [i for i in items if i.corpus == "bench"]
    assert len(gov_items) == agent5.N_GOV_ITEMS == 40 and len(bench) == 35
    assert all(i.store == gov_path for i in gov_items) and all(i.store == bench_path
                                                               for i in bench)
    assert agent5.N_SEED == 20261108
    pool = [i for i in phase5.load_items("gov-v0.2")
            if i.split == "test" and i.qtype != "insufficient"]
    by_type: dict[str, int] = {}
    for i in pool:
        by_type[i.qtype] = by_type.get(i.qtype, 0) + 1
    got: dict[str, int] = {}
    for i in gov_items:
        assert i.item.golden == "gov-v0.2" and i.group != "insufficient"
        got[i.group] = got.get(i.group, 0) + 1
    assert set(got) == set(by_type)               # every type of the pool, insufficient out
    for t, n in by_type.items():                  # proportional: within one of the share
        assert abs(got[t] - 40 * n / len(pool)) < 1
    assert len({i.id for i in items}) == 75
    assert {i.id for i in bench} == {f"bench-procedures-{k:03d}" for k in range(35)}
    # seeded: the same draw again, another under another seed
    assert [i.id for i in agent5.n_items(gov_path, bench_path)] == [i.id for i in items]
    other = agent5.n_items(gov_path, bench_path, seed=agent5.N_SEED + 1)
    assert {i.id for i in other if i.corpus == "gov"} != {i.id for i in gov_items}


# -- the user's stratification (Task 15) -----------------------------------------------------------

@pytest.fixture
def no_strata():
    """No pre-registered strata before or after the test (the runs/ root is session-wide)."""
    import shutil as _shutil

    from adr_eval.golden import graph_plans as _gp

    _shutil.rmtree(_gp.strata_path("gov").parent, ignore_errors=True)
    yield
    _shutil.rmtree(_gp.strata_path("gov").parent, ignore_errors=True)


def _strata_result(items, within: set[str]) -> dict:
    """An `answerable` result whose items in `within` are answerable within the caps and the
    others answerable only with a third tool reply."""
    return {"items": {i.item_id: {"answerable_uncapped": True,
                                  "replies": 2 if i.item_id in within else 3, "tool_calls": 3}
                      for i in items}}


def test_g_test_items_carry_their_preregistered_strata(gov, tmp_path, no_strata):
    """`g_items` binds each test item to its corpus's pre-registered stratum; the rows store it
    and the summary splits accuracy and tokens by stratum (and by corpus and stratum); dev items
    carry none; strata registered on another version of the golden set, or leaving out a test
    item, refuse the run before any call."""
    from adr_eval.golden import graph_plans

    path = gov[0]
    items = [graph_item(path, 1, "Which sections does the drawtender rule cite?",
                        ["33 CFR 117.31(a)", "33 CFR 117.5(p1)"]),
             graph_item(path, 2, "Which sections set out the definitions of the part?",
                        ["33 CFR 117.4(p1)"], template="cites_in"),
             graph_item(path, 3, "Which sections cite the general opening rule?",
                        ["33 CFR 117.31(b)"], template="cites_in")]
    dev = items[0].model_copy(update={"item_id": "gov-graph-009", "split": "dev",
                                      "question": "A dev question?"})
    gg.write_items(gg.GOV_GRAPH_DIR, items + [dev], [])
    gg.write_items(gg.RESEARCH_GRAPH_DIR, [], [])
    stores = {"gov": path, "research": path}
    assert all(i.stratum is None for i in agent5.g_items(stores))      # none registered
    golden = gg.GOV_GRAPH_DIR / "items.jsonl"
    graph_plans.write_strata("gov", items, _strata_result(items, {"gov-graph-001",
                                                                  "gov-graph-003"}),
                             golden, graph="g")
    bound = agent5.g_items(stores)
    assert [(i.id, i.stratum) for i in bound] == [("gov-graph-001", "within_caps"),
                                                  ("gov-graph-002", "cap_bound"),
                                                  ("gov-graph-003", "within_caps")]
    assert [i.stratum for i in agent5.g_items(stores, "dev")] == [None]
    stub = stub_agent(tmp_path / "llm", answer_g, bound)
    out = run("G", "graph", bound, metered_client(20, client=stub), tmp_path / "run", gov)
    assert [r["stratum"] for r in rows(out)] == ["within_caps", "cap_bound", "within_caps"]
    t = summary(out)["totals"]
    assert t["by_stratum"]["within_caps"]["items"] == 2
    assert t["by_stratum"]["cap_bound"]["items"] == 1
    assert t["by_stratum"]["within_caps"]["exact"] + t["by_stratum"]["cap_bound"]["exact"] \
        == t["all"]["exact"]
    assert t["by_corpus_stratum"]["gov"]["cap_bound"]["items"] == 1
    assert "gov-graph-00" not in (out / "summary.json").read_text()
    # a replay binds the same strata, so its rows are identical
    again = stub_agent(tmp_path / "llm", answer_g, bound)
    rep = run("G", "graph", agent5.g_items(stores), metered_client(0, client=again),
              tmp_path / "replay", gov, replay=True)
    assert agent5.replay_compare(out, rep)["identical"] == 3
    # stale: the golden set changed after the strata were registered
    gg.write_items(gg.GOV_GRAPH_DIR, items, [])
    with pytest.raises(agent5.AgentError, match="another version"):
        agent5.g_items(stores)
    # a test item without a stratum
    gg.write_items(gg.GOV_GRAPH_DIR, items + [dev], [])
    graph_plans.write_strata("gov", items[:2], _strata_result(items[:2], set()), golden,
                             graph="g", overwrite=True)
    with pytest.raises(agent5.AgentError, match="1 gov-graph test item"):
        agent5.g_items(stores)


def test_g_rows_without_strata_have_no_strata_totals(gov, g_items, tmp_path):
    stub = stub_agent(tmp_path / "llm", answer_g, g_items)
    out = run("G", "flat", g_items, metered_client(20, client=stub), tmp_path / "run", gov)
    assert all("stratum" not in r for r in rows(out))
    assert "by_stratum" not in summary(out)["totals"]


def test_n_dev_items_for_canaries(tmp_path):
    """`n_items(split="dev")`: every gov v0.2 dev item outside insufficient, then every
    bench-procedures dev item, each sorted by id (canaries only; never the test draw)."""
    from adr_eval import phase5

    d = gu.procedures_dir("bench-procedures")
    d.mkdir(parents=True, exist_ok=True)
    (d / "items.jsonl").write_text("".join(_bench_items()), encoding="utf-8")
    items = agent5.n_items(tmp_path / "gov", tmp_path / "bench", split="dev")
    gov_dev = sorted(i.id for i in phase5.load_items("gov-v0.2")
                     if i.split == "dev" and i.qtype not in (None, "insufficient"))
    assert [i.id for i in items if i.corpus == "gov"] == gov_dev and gov_dev
    assert [i.id for i in items if i.corpus == "bench"] == [f"bench-procedures-{k:03d}"
                                                             for k in range(35, 40)]
    test_ids = {i.id for i in agent5.n_items(tmp_path / "gov", tmp_path / "bench")}
    assert not test_ids & {i.id for i in items}
    with pytest.raises(agent5.AgentError, match="split"):
        agent5.n_items(tmp_path / "gov", tmp_path / "bench", split="train")


# -- the native tool-call encoding (Task 15 Stop 2b) -----------------------------------------------

def _tree_canary_shape() -> str:
    """The shape of the N tree canary's unreadable second reply: one invoke block, stray
    closing tags, a `tool_calls` parameter outside any block, then hundreds of `</invoke>`
    lines between runs of blank lines."""
    return ("\n<invoke name=\"grep\">\n<parameter name=\"pattern\">Federal Communications "
            "Commission</parameter>\n<parameter name=\"max\">100</parameter>\n</invoke>\n"
            "</invoke>\n</invoke>\n\n<parameter name=\"tool_calls\">[]</parameter>\n</invoke>"
            + "\n" * 54 + "</invoke>" + "".join("\n" * (1 + k % 3) + "</invoke>"
                                               for k in range(218)))


def _flat_canary_shape() -> str:
    """The shape of the N flat canary's unreadable second reply: the same invoke block twice,
    a JSON object as one parameter's value."""
    block = ("<invoke name=\"search\">\n<parameter name=\"query\">Federal Communications "
             "Commission</parameter>\n<parameter name=\"top\">50</parameter>\n<parameter "
             "name=\"filters\">{\"as_of\":\"2024-12-31\"}</parameter>\n</invoke>")
    return "\n" + block + "\n\n\n\n" + block


def test_the_native_invoke_encoding_parses_like_the_json_form():
    """A reply in the native tool-call encoding reads as the JSON form would: each invoke
    block a call (raw text arguments, typed later by the tool's schema), trailing junk
    ignored, an answer or `done` outside the blocks read as usual; the JSON form is
    unchanged, and a reply that is neither is still unreadable."""
    p = agent5.parse_reply("N", _tree_canary_shape())
    assert p["readable"] and p["invoke"] and p["json_recovered"] and p["final"] is False
    assert p["tool_calls"] == [{"tool": "grep", "args": {
        "pattern": "Federal Communications Commission", "max": "100"}}]
    p = agent5.parse_reply("N", _flat_canary_shape())
    assert p["readable"] and p["final"] is False
    assert [c["tool"] for c in p["tool_calls"]] == ["search", "search"]
    schema = {"properties": {
        "query": {"type": "string"}, "top": {"type": "integer"},
        "filters": {"anyOf": [{"type": "object"}, {"type": "null"}]},
        "as_of": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}
    assert agent5._coerce(p["tool_calls"][0]["args"], schema) == {
        "query": "Federal Communications Commission", "top": 50,
        "filters": {"as_of": "2024-12-31"}}
    assert agent5._coerce({"as_of": "2024-12-31", "top": "fifty"}, schema) == {
        "as_of": "2024-12-31", "top": "fifty"}          # not JSON: left for the schema check
    # an answer or done beside the blocks, as a parameter or a JSON object
    g = ('<invoke name="graph_find"><parameter name="text">33 CFR 117</parameter></invoke>'
         '<parameter name="answer">["2021-05770"]</parameter></invoke></invoke>')
    p = agent5.parse_reply("G", g)
    assert p["readable"] and p["final"] == ["2021-05770"] and len(p["tool_calls"]) == 1
    read = '<invoke name="read"><parameter name="doc_id">d</parameter></invoke>'
    want = [{"tool": "read", "args": {"doc_id": "d"}}]
    p = agent5.parse_reply("G", read + '\n{"answer": ["x"]}')
    assert (p["readable"], p["invoke"], p["tool_calls"], p["final"]) == (True, True, want, ["x"])
    # invoke blocks beside a JSON object without tool calls: the blocks are the calls, the
    # JSON object's answer or done is kept (fix round 1, I1)
    for kind, js, final in (("N", '{"done": true}', True),
                            ("N", '{"tool_calls": [], "done": false}', False),
                            ("G", '{"tool_calls": [], "answer": null}', None),
                            ("G", '{"answer": null}', None)):
        for reply in (read + "\n" + js, js + "\n" + read):
            p = agent5.parse_reply(kind, reply)
            assert (p["readable"], p["invoke"], p["tool_calls"], p["final"]) == (
                True, True, want, final), reply
    # JSON tool calls win; without invoke blocks every reply parses as before
    p = agent5.parse_reply("N", read + '{"tool_calls": [{"tool": "grep", "args": {}}], '
                                       '"done": true}')
    assert p["tool_calls"] == [{"tool": "grep", "args": {}}] and not p["invoke"]
    for kind, js in (("N", '{"done": true}'), ("N", '{"tool_calls": [], "done": false}'),
                     ("G", '{"tool_calls": [], "answer": null}'), ("G", '{"answer": ["a"]}')):
        p = agent5.parse_reply(kind, js)
        assert p["readable"] and not p["invoke"] and p["tool_calls"] == []
    p = agent5.parse_reply("N", '{"done": true}')
    assert (p["readable"], p["final"], p["json_recovered"]) == (True, True, False)
    p = agent5.parse_reply("N", '<parameter name="done">true</parameter>')
    assert p["readable"] and p["final"] is True and p["tool_calls"] == [] and not p["invoke"]
    many = "".join(f'<invoke name="grep"><parameter name="pattern">p{k}</parameter></invoke>'
                   for k in range(5))
    assert len(agent5.parse_reply("N", many)["tool_calls"]) == 5   # run_item runs the first 3
    # the JSON form is untouched; neither form is unreadable; a bad answer stays unreadable
    p = agent5.parse_reply("G", '{"tool_calls": [], "answer": ["a"]}')
    assert p["readable"] and not p["invoke"] and not p["json_recovered"]
    assert not agent5.parse_reply("N", "I will look around first.")["readable"]
    assert not agent5.parse_reply("N", '<parameter name="done">maybe</parameter>')["readable"]
    assert not agent5.parse_reply("G", '<invoke name="x"></invoke><parameter name="answer">'
                                       '"one"</parameter>')["readable"]


def test_an_invoke_encoded_reply_runs_its_first_calls_with_typed_arguments(gov, g_items,
                                                                          tmp_path):
    """run_item runs an invoke-encoded reply's first MAX_TOOL_CALLS calls, the arguments
    typed by each tool's input schema, marks the turn and counts it in the row."""
    t = make_tools(gov[0])

    def native(item, turn, system, user):
        if turn == 0:
            return "".join(f'<invoke name="graph_find"><parameter name="text">{x}</parameter>'
                           f'<parameter name="limit">5</parameter></invoke>'
                           for x in ("§117.31", "Coast Guard", "33 CFR part 117", "x"))
        return {"tool_calls": [], "answer": ["33 CFR 117.31"]}

    res = agent5.run_item("G", "graph", g_items[0], t,
                          stub_agent(tmp_path / "n", native, g_items))
    turn = res["transcript"]["turns"][0]
    assert turn["readable"] and turn["invoke_encoded"] and turn["dropped"] == 1
    assert [c["args"] for c in turn["calls"]] == [
        {"text": "§117.31", "limit": 5}, {"text": "Coast Guard", "limit": 5},
        {"text": "33 CFR part 117", "limit": 5}]
    assert all(c["ok"] for c in turn["calls"])
    assert res["parse_errors"] == 0 and res["invoke_encoded"] == 1
    assert res["dropped_tool_calls"] == 1 and res["ended"] == "answer"
    assert "invoke_encoded" not in res["transcript"]["turns"][1]


def test_a_json_call_cannot_ask_for_coercion(gov, g_items, tmp_path):
    """Coercion is the parser's own marker, never a field of the call (fix round 1, M5): a JSON
    tool call that writes "encoding": "invoke" keeps its arguments as written, so a string
    `limit` fails the schema check."""
    t = make_tools(gov[0])

    def sneaky(item, turn, system, user):
        if turn == 0:
            return {"tool_calls": [{"tool": "graph_find", "encoding": "invoke",
                                    "args": {"text": "Coast Guard", "limit": "5"}}],
                    "answer": None}
        return {"tool_calls": [], "answer": ["33 CFR 117.31"]}

    res = agent5.run_item("G", "graph", g_items[0], t,
                          stub_agent(tmp_path / "s", sneaky, g_items))
    (call,) = res["transcript"]["turns"][0]["calls"]
    assert call["args"] == {"text": "Coast Guard", "limit": "5"} and not call["ok"]
    assert "invalid arguments" in call["result"] and res["invoke_encoded"] == 0
