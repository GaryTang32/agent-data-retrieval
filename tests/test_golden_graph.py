"""The gov-graph and research-graph golden generators, their plans and K0 (Phase 5 spec §13,
§16 K0, ruling P18; Task 10): the gold is drawn by code from the raw sources (eCFR XML, FR JSON,
the papers manifest, PDF reference lists), never from the graph; the phrasing is a stub model
behind the reply cache; the plans run the graph tools of `adr_store.tools.Tools`. No test calls
a model; the fixture stores sit under `tmp_path` and the graph golden directories are fresh per
test (conftest)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from adr_eval import phase5, runner
from adr_eval.cache import Cache
from adr_eval.cli import main
from adr_eval.golden import graph as graph_golden
from adr_eval.golden import graph_plans
from adr_eval.golden.graph import (
    GOV_TEMPLATES,
    MAX_GOLD,
    PROMPT_VERSION,
    RESEARCH_TEMPLATES,
    SEED5,
    GraphGoldenError,
    GraphItem,
    answer_key,
    draw_items,
    gold_of,
    phrase,
)
from adr_eval.golden.graph_plans import execute_plan, k0, plan_calls
from adr_eval.golden.verify import assign_split
from adr_eval.llm import CachedStubClient
from adr_store.store import Store
from adr_store.tools import Tools
from tests.store.graph_fixtures import (
    DOC_117_OLD,
    make_gov_store,
    make_research_store,
    promote_graph,
)

REPO = Path(__file__).resolve().parents[1]
ONE_EACH_GOV = dict.fromkeys(GOV_TEMPLATES, 1)
ONE_EACH_RESEARCH = dict.fromkeys(RESEARCH_TEMPLATES, 1)


@pytest.fixture(scope="module")
def gov_store(tmp_path_factory):
    path = tmp_path_factory.mktemp("graph-golden") / "gov"
    make_gov_store(path)
    promote_graph(path)
    return Store.open(path)


@pytest.fixture(scope="module")
def research_store(tmp_path_factory):
    path = tmp_path_factory.mktemp("graph-golden") / "research"
    make_research_store(path)
    promote_graph(path)
    return Store.open(path)


def counts(monkeypatch, gov: dict | None = None, research: dict | None = None) -> None:
    """Size the draw to the fixture stores (the real counts need the real stores)."""
    if gov is not None:
        monkeypatch.setattr(graph_golden, "GOV_TEMPLATES", gov)
    if research is not None:
        monkeypatch.setattr(graph_golden, "RESEARCH_TEMPLATES", research)


ENTITY_LINE = re.compile(r"^- [^:]+: (.+)$", re.MULTILINE)


def echo_reply(system: str, user: str, repeat: int) -> str:
    """A clean phrasing: it names every entity line of the message as given, nothing else."""
    names = ENTITY_LINE.findall(user)
    return json.dumps({"question": "Which ones concern " + " and ".join(names) + "?"})


def stub(tmp_path, fn=echo_reply, name: str = "stub-sonnet") -> CachedStubClient:
    return CachedStubClient(name, Cache(tmp_path / "llm"), fn)


def reslices(store: Store, item: GraphItem) -> bool:
    return all(store.text(e.doc_id)[e.char_start:e.char_end] == e.quote
               for e in item.gold_evidence)


# -- P18 -------------------------------------------------------------------------------------------


def test_gold_code_does_not_import_the_graph_package():          # P18
    assert "adr_store.graph" not in Path(graph_golden.__file__).read_text()
    assert "adr_store.graph" not in Path(graph_plans.__file__).read_text()   # plans use Tools only
    # nor transitively: importing the gold code loads no module of the graph package
    code = ("import sys, adr_eval.golden.graph; "
            "print(sorted(m for m in sys.modules if m.startswith('adr_store.graph')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=REPO, check=True).stdout.strip()
    assert out == "[]"


def test_constants_and_paths_are_owned_by_the_gold_module():
    from adr_eval.probes import graph as probes_graph

    assert PROMPT_VERSION == "graph_question@1" and graph_golden.MAX_TOKENS == 400
    assert SEED5 == probes_graph.SEED5 == 20261211
    assert GOV_TEMPLATES == {"amends_between": 13, "cites_out": 13, "cites_in": 16,
                             "exception_then_cites": 4, "docket_predecessor": 12,
                             "waterway_sections": 12, "asof_cites": 17, "agency_part": 13}
    assert sum(GOV_TEMPLATES.values()) == 100 and sum(RESEARCH_TEMPLATES.values()) == 80
    assert set(RESEARCH_TEMPLATES.values()) == {16}
    assert graph_golden.DEV_SHARE == 0.20 and MAX_GOLD == 25
    # phase5 reads the graph sets from the paths this module owns (redirected per test)
    assert phase5.GRAPH_DIRS == {"gov-graph": graph_golden.GOV_GRAPH_DIR,
                                 "research-graph": graph_golden.RESEARCH_GRAPH_DIR}
    for d in (graph_golden.GOV_GRAPH_DIR, graph_golden.RESEARCH_GRAPH_DIR):
        assert not str(d).startswith(str(REPO / "golden"))
    assert graph_golden.GOV_GRAPH_DIR.parts[-2:] == ("gov-graph", "v0.1")
    assert graph_golden.RESEARCH_GRAPH_DIR.parts[-2:] == ("research-graph", "v0.1")
    prompt = (Path(graph_golden.__file__).parent / "prompts" / "graph_question.txt").read_text()
    assert prompt.startswith(f"Prompt: {PROMPT_VERSION}\n")


def test_research_graph_items_are_gitignored_and_gov_graph_is_not():
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def ignored(rel: str) -> bool:
        r = subprocess.run(["git", "check-ignore", "--no-index", "-q", rel], cwd=REPO,
                           capture_output=True)
        assert r.returncode in (0, 1), r.stderr
        return r.returncode == 0

    for name in ("items.jsonl", "rejected.jsonl"):
        assert ignored(f"golden/research-graph/v0.1/{name}")
        assert not ignored(f"golden/gov-graph/v0.1/{name}")
    assert (REPO / "golden" / "gov-graph" / "v0.1" / "README.md").is_file()
    committed = REPO / "golden" / "gov-graph" / "v0.1" / "items.jsonl"   # Task 15 commits it
    if committed.exists():
        assert {i.corpus for i in graph_golden.load_items(committed)} == {"gov"}


# -- the draw --------------------------------------------------------------------------------------


def test_templates_draw_counts_and_splits(gov_store, research_store, monkeypatch):
    counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
    for corpus, store, templates in (("gov", gov_store, GOV_TEMPLATES),
                                     ("research", research_store, RESEARCH_TEMPLATES)):
        report: dict = {}
        items = draw_items(corpus, store, report=report)
        assert [i.template for i in items] == list(templates)          # template order
        assert [i.item_id for i in items] == [f"{corpus}-graph-{n:03d}"
                                              for n in range(1, len(templates) + 1)]
        assert all(i.corpus == corpus and i.question is None and i.prompt_version is None
                   for i in items)
        assert all(i.split == assign_split(i.item_id) for i in items)
        assert all(1 <= len(i.gold_ids) <= MAX_GOLD for i in items)
        assert all(len(i.gold_evidence) == len(i.gold_ids) for i in items)
        assert all(i.gold_ids == sorted(set(i.gold_ids)) for i in items)
        assert all(reslices(store, i) for i in items)
        assert set(report) == set(templates)
        assert all(r["drawn"] == 1 and r["gold_sizes"]["min"] >= 1 for r in report.values())
        # deterministic: the same seed draws the same bytes
        again = draw_items(corpus, store)
        assert [i.model_dump_json() for i in again] == [i.model_dump_json() for i in items]
    asof = next(i for i in draw_items("gov", gov_store) if i.template == "asof_cites")
    assert asof.as_of == date(2025, 6, 27) and asof.params["as_of"] == "2025-06-27"
    assert {e.doc_id for e in asof.gold_evidence} == {DOC_117_OLD}


def test_gold_size_rule_redraws_and_fails_loudly(gov_store, monkeypatch):
    # agency_part's candidates hold one or two FR documents (three hold one): a bound of 1
    # redraws the others, wherever the seed ranks them
    counts(monkeypatch, {"agency_part": 3})
    monkeypatch.setattr(graph_golden, "MAX_GOLD", 1)
    redrawn = 0
    for seed in range(SEED5, SEED5 + 20):
        report: dict = {}
        items = draw_items("gov", gov_store, seed=seed, report=report)
        assert len(items) == 3 and all(len(i.gold_ids) == 1 for i in items)
        assert report["agency_part"]["attempts"] == 3 + report["agency_part"]["redraws"]
        redrawn += report["agency_part"]["redraws"]
    assert redrawn >= 1
    # a template that cannot fill its count fails, naming the template and the attempts
    counts(monkeypatch, {"waterway_sections": 2})
    with pytest.raises(GraphGoldenError, match=r"waterway_sections: 1 of 2 items after \d+ "
                                               r"draw attempts"):
        draw_items("gov", gov_store)
    # the attempts are bounded: never more than DRAWS_PER_ITEM per wanted item (a bound of 0
    # redraws every candidate)
    monkeypatch.setattr(graph_golden, "MAX_GOLD", 0)
    monkeypatch.setattr(graph_golden, "DRAWS_PER_ITEM", 1)
    counts(monkeypatch, {"amends_between": 3})
    with pytest.raises(GraphGoldenError, match=r"amends_between: 0 of 3 items after 3 draw "
                                               r"attempts"):
        draw_items("gov", gov_store)


GOV_TRUTH = [
    ("cites_out", {"section": "33 CFR 117.1081"}, ["33 CFR 117.31", "33 CFR 117.5"]),
    ("cites_in", {"section": "33 CFR 117.5"}, ["33 CFR 117.1081"]),
    ("cites_in", {"section": "33 CFR 117.31"}, ["33 CFR 117.1081"]),
    ("exception_then_cites", {"section": "33 CFR 117.901"}, ["33 CFR 117.31", "33 CFR 117.5"]),
    ("docket_predecessor", {"document": "2025-20001"}, ["2025-20002"]),
    ("docket_predecessor", {"document": "2025-20002"}, []),
    ("waterway_sections", {"document": "2025-20001"}, ["33 CFR 117.821"]),
    ("amends_between", {"part": "33 CFR 117", "start": "2025-12-01", "end": "2026-01-31"},
     ["2025-20001"]),
    ("amends_between", {"part": "33 CFR 117", "start": "2025-08-01", "end": "2025-08-31"},
     []),                                          # 2025-20002 is a proposed rule
    ("amends_between", {"part": "47 CFR 73", "start": "2025-10-01", "end": "2025-10-31"},
     []),             # 2025-20003: a Rule with no effective_on took effect on no stated day
    ("asof_cites", {"section": "33 CFR 117.1081", "as_of": "2025-06-27"},
     ["33 CFR 117.31", "33 CFR 117.5"]),
    ("agency_part", {"agency": "Coast Guard", "part": "33 CFR 117", "year": 2025},
     ["2025-20001", "2025-20002"]),
    ("agency_part", {"agency": "Federal Communications Commission", "part": "47 CFR 73",
                     "year": 2025}, ["2025-20003"]),
]

RESEARCH_TRUTH = [
    ("coauthored", {"authors": ["A. Smith", "B. Jones"]}, ["2501.00001"]),
    ("coauthored", {"authors": ["A. Smith", "Bo Chen."]}, ["2501.00001"]),   # one id, two rows
    ("author_venues", {"author": 'Dr "Bob" Smith'}, ["arxiv"]),
    ("author_venues", {"author": "Ann Lee"}, ["arxiv"]),
    ("topics_both", {"topics": ["01_surveys", "02_agents"]},
     ["a. smith", "ann lee", "b. jones", "bo chen"]),
    ("citing_in_topic", {"paper": "10.1000/x", "topic": "01_surveys"}, ["2501.00001"]),
    ("citing_in_topic", {"paper": "10.1000/x", "topic": "03_data"}, []),
    ("citing_in_topic", {"paper": "10.1000/y", "topic": "01_surveys"}, []),   # body, not refs
    ("author_topic_papers", {"author": "A. Smith", "topic": "01_surveys"}, ["2501.00001"]),
    ("author_topic_papers", {"author": "C. Doe", "topic": "03_data"}, ["10.1000/x"]),
]


def test_gold_from_raw_sources_matches_fixture_truth(gov_store, research_store):
    for corpus, store, truth in (("gov", gov_store, GOV_TRUTH),
                                 ("research", research_store, RESEARCH_TRUTH)):
        for template, params, gold in truth:
            ids, evidence = gold_of(corpus, store, template, params)
            assert ids == gold, (template, params)
            assert len(evidence) == len(ids)
            assert all(store.text(e.doc_id)[e.char_start:e.char_end] == e.quote
                       for e in evidence)
    # the evidence says where each answer is stated: the citing reference, the FR number
    _, ev = gold_of("gov", gov_store, "cites_out", {"section": "33 CFR 117.1081"})
    assert all("117." in e.quote for e in ev)
    _, ev = gold_of("gov", gov_store, "docket_predecessor", {"document": "2025-20001"})
    assert [e.quote for e in ev] == ["2025-20002"]
    _, ev = gold_of("research", research_store, "topics_both",
                    {"topics": ["01_surveys", "02_agents"]})
    assert sorted(e.quote for e in ev) == ["A. Smith", "Ann Lee", "B. Jones", "Bo Chen."]


# -- phrasing --------------------------------------------------------------------------------------


def test_phrasing_rejections_and_redraws_with_stub(gov_store, tmp_path, monkeypatch):
    counts(monkeypatch, {"cites_in": 1, "agency_part": 1, "amends_between": 1})
    drawn = draw_items("gov", gov_store)
    cites_in, agency, between = drawn
    answer = agency.gold_ids[0]

    def leaky(system: str, user: str, repeat: int) -> str:
        names = ENTITY_LINE.findall(user)
        if "agency_part" in user:            # names its entities and states an answer
            return json.dumps({"question": f"Is {answer} among {' and '.join(names)}?"})
        if "amends_between" in user:         # leaves out an entity
            return json.dumps({"question": f"Which ones concern {names[0]}?"})
        return echo_reply(system, user, repeat)

    kept, rejected = phrase(drawn, stub(tmp_path / "a", leaky))
    assert [i.item_id for i in kept] == [cites_in.item_id]
    assert kept[0].question and kept[0].prompt_version == PROMPT_VERSION
    assert kept[0].gold_ids == cites_in.gold_ids and kept[0].params == cites_in.params
    reasons = {r["item_id"]: r["reason"] for r in rejected}
    assert reasons[agency.item_id] == "states an answer"
    assert reasons[between.item_id].startswith("missing entity")
    assert all(r["question"] for r in rejected)
    # malformed replies and input rejections are rejections too, never items
    kept, rejected = phrase([cites_in], stub(tmp_path / "b", lambda s, u, r: "not json"))
    assert kept == [] and rejected[0]["reason"] == "malformed phrasing"

    # generation redraws a rejected item within its template's share: the first phrasing of
    # each template is rejected (it names nothing), the next draw is kept under the same id
    seen: set[str] = set()

    def first_fails(system: str, user: str, repeat: int) -> str:
        template = re.search(r"^Template: (\w+)$", user, re.MULTILINE).group(1)
        if template not in seen:
            seen.add(template)
            return json.dumps({"question": "Which ones?"})
        return echo_reply(system, user, repeat)

    counts(monkeypatch, {"cites_in": 1, "agency_part": 1})
    report: dict = {}
    items, rejected = graph_golden.generate("gov", gov_store, stub(tmp_path / "c", first_fails),
                                            report=report)
    assert [i.template for i in items] == ["cites_in", "agency_part"]
    assert [i.item_id for i in items] == ["gov-graph-001", "gov-graph-002"]
    assert [r["template"] for r in rejected] == ["cites_in", "agency_part"]
    assert [r["item_id"] for r in rejected] == ["gov-graph-001", "gov-graph-002"]
    assert all(r["params"] != i.params for r, i in zip(rejected, items, strict=True))
    assert report["cites_in"]["phrasing_rejected"] == 1
    assert report["calls"] == {"made": 4, "cached": 0, "failed": 0}


def test_phrasing_message_names_entities_never_answers(gov_store, research_store, monkeypatch):
    counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
    for corpus, store in (("gov", gov_store), ("research", research_store)):
        for item in draw_items(corpus, store):
            message = graph_golden.phrasing_message(item)
            assert f"Template: {item.template}" in message
            assert ENTITY_LINE.findall(message)
            for gold in item.gold_ids:
                assert gold.casefold() not in message.casefold(), (item.template, gold)


# -- plans and K0 ----------------------------------------------------------------------------------


def test_plans_are_fixed_typed_tool_calls(gov_store, research_store, monkeypatch):
    counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
    # FR1: the graph tools alone (an FR document's type and dates are its node's attrs), no read
    tools = {"graph_find", "graph_neighbors", "graph_paths"}
    for corpus, store in (("gov", gov_store), ("research", research_store)):
        for item in draw_items(corpus, store):
            calls = plan_calls(item)
            assert calls and all(name in tools for name, _ in calls), item.template
            assert calls == plan_calls(item)                      # fixed
            assert calls[0][0] == "graph_find"
            if item.as_of is not None:
                assert all(kw.get("as_of") == item.as_of.isoformat() for _, kw in calls)


def test_fr_plans_admit_ended_edges(gov_store, monkeypatch):
    """A temporary rule's edges end with its envelope (real gov: K0 84 of 100 before), so the
    hops over FR document edges pass include_superseded; the eCFR hops keep the default."""
    counts(monkeypatch, ONE_EACH_GOV)
    fr_edges = {"amends_part", "in_docket", "issued_by"}
    for item in draw_items("gov", gov_store):
        for name, kw in plan_calls(item)[1:]:
            preds = {p.lstrip("^") for p in kw.get("predicates", [])}
            if preds & fr_edges or (item.template == "waterway_sections"
                                    and kw.get("direction") == "out"):
                assert kw.get("include_superseded") is True, (item.template, kw)
            elif name != "graph_find":
                assert "include_superseded" not in kw, (item.template, kw)


def test_k0_on_fixture_is_exact(gov_store, research_store, monkeypatch):     # K0 machinery
    counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
    for corpus, store in (("gov", gov_store), ("research", research_store)):
        items = draw_items(corpus, store)
        tools = Tools(store.path)
        for item in items:
            assert execute_plan(tools, item) == item.gold_ids, item.template
        result = k0(tools, items)
        assert result["n"] == len(items) and result["exact"] == len(items)
        assert result["share"] == 1.0 and result["misses"] == {}
        assert all(v == {"n": 1, "exact": 1} for v in result["by_template"].values())
    # a miss is listed by item id with its reason and the differing ids
    items = draw_items("gov", gov_store)
    wrong = items[0].model_copy(update={"gold_ids": [*items[0].gold_ids, "2099-99999"]})
    result = k0(Tools(gov_store.path), [wrong, *items[1:]])
    assert result["exact"] == len(items) - 1 and result["share"] == pytest.approx(
        (len(items) - 1) / len(items))
    miss = result["misses"][wrong.item_id]
    assert miss["missing"] == ["2099-99999"] and miss["extra"] == []
    assert miss["reason"] == "plan misses gold ids"


def test_k0_counts_a_graph_error_as_a_miss_with_its_kind(gov_store, monkeypatch):
    """K0 never crashes on the graph's own error: the item is a miss naming the error kind."""
    from adr_store.graph.model import GraphError

    counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
    items = draw_items("gov", gov_store)
    tools = Tools(gov_store.path)

    def broken(*a, **kw):
        raise GraphError("graph/builds/x: shard altered")

    monkeypatch.setattr(tools, "graph_find", broken)
    result = k0(tools, items)
    assert result["exact"] == 0 and len(result["misses"]) == len(items)
    miss = next(iter(result["misses"].values()))
    assert miss["error"] == "GraphError" and miss["reason"].startswith("graph error: ")


def test_answerable_reads_only_what_the_graph_arm_is_shown(gov_store, research_store,
                                                          monkeypatch):
    """FR1 (c): on the fixture every item's plan works from the rendered results alone; the
    plans of two dependent steps fit the agent's caps (a plan of three dependent steps, or one
    that fans out over many provisions, needs more replies than the agent has); a window too
    small to show the answers makes them unanswerable."""
    from adr_eval import agent5

    counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
    for corpus, store in (("gov", gov_store), ("research", research_store)):
        items = draw_items(corpus, store)
        got = graph_plans.answerable(Tools(store.path), items)
        assert got["n"] == got["answerable_uncapped"] == len(items), corpus
        by = got["by_template"]
        assert all(v["answerable_uncapped"] == 1 for v in by.values())
        assert got["within_caps"] == sum(v["within_caps"] for v in by.values())
        for t in ("amends_between", "docket_predecessor", "agency_part", "cites_out",
                  "coauthored", "author_venues", "author_topic_papers"):
            assert t not in by or by[t]["within_caps"] == 1, t
        if "exception_then_cites" in by:              # find, walk, hop, then the answer: 4
            assert by["exception_then_cites"]["within_caps"] == 0
    items = draw_items("gov", gov_store)
    monkeypatch.setattr(agent5, "RESULT_CHARS", 60)       # not even the header line whole
    got = graph_plans.answerable(Tools(gov_store.path), items)
    assert got["answerable_uncapped"] == 0


def test_answerable_pages_with_a_smaller_limit_when_a_page_is_cut(gov_store, research_store,
                                                                monkeypatch):
    """The compact rendering: with a window that cuts default pages but holds a few rows, every
    item stays answerable (the cursor is in the header, and the agent asks again with a smaller
    limit), at the price of more tool calls; the extra calls count against the caps."""
    from adr_eval import agent5

    counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
    for corpus, store in (("gov", gov_store), ("research", research_store)):
        items = draw_items(corpus, store)
        wide = graph_plans.answerable(Tools(store.path), items)
        monkeypatch.setattr(agent5, "RESULT_CHARS", 800)
        narrow = graph_plans.answerable(Tools(store.path), items)
        monkeypatch.undo()
        counts(monkeypatch, ONE_EACH_GOV, ONE_EACH_RESEARCH)
        assert narrow["answerable_uncapped"] == wide["answerable_uncapped"] == len(items), corpus
        calls = [sum(v["tool_calls"] for v in r["items"].values()) for r in (wide, narrow)]
        assert calls[1] > calls[0], corpus
        assert narrow["within_caps"] < wide["within_caps"], corpus
        assert all(narrow["items"][i]["tool_calls"] >= wide["items"][i]["tool_calls"]
                   for i in wide["items"])


def test_an_agent_reads_a_cut_page_again_at_the_largest_limit_that_fits(gov_store,
                                                                       monkeypatch):
    """`_agent_reads`: a call whose default pages are read whole takes one call a page; one
    whose page is cut costs that call, then every page at `fitting_limit`, the largest limit
    whose every page is read whole, every row read once at that limit; the header line keeps
    the cursor of a page whose rows are all cut."""
    from adr_eval import agent5
    from adr_store import mcp_server

    t = Tools(gov_store.path)
    target = t.graph_find("33 CFR 117.31(b)", ["provision"]).nodes[0].node_id
    kw = {"node": target, "direction": "in", "include_superseded": True}
    whole = t.graph_neighbors(**kw)
    assert whole.next_cursor is None and len(whole.edges) >= 3
    got, calls = graph_plans._agent_reads("graph_neighbors", t.graph_neighbors, kw)
    assert calls == 1 and got[0].edges == whole.edges
    lines = agent5._render("graph_neighbors", whole).split("\n")
    rows = [len(x) for x in lines[1:]]
    # a window that holds the header and the two longest rows, never all rows
    window = len(lines[0]) + sum(sorted(rows)[-2:]) + 2
    assert window < len(agent5._render("graph_neighbors", whole))
    monkeypatch.setattr(agent5, "RESULT_CHARS", window)
    limit = graph_plans.fitting_limit("graph_neighbors", [whole])
    assert limit is not None and 2 <= limit < len(whole.edges)
    assert not graph_plans._fits("graph_neighbors", t.graph_neighbors(**kw, limit=limit + 1)) \
        or limit + 1 >= len(whole.edges)
    got, calls = graph_plans._agent_reads("graph_neighbors", t.graph_neighbors, kw)
    pages = -(-len(whole.edges) // limit)
    assert calls == 1 + pages and len(got) == 1 + pages
    assert [e for p in got[1:] for e in p.edges] == whole.edges          # every row, once
    assert len(got[0].edges) < len(whole.edges)                          # the cut page
    # a page whose rows are all cut still gives its cursor (the header comes first)
    one = t.graph_neighbors(**kw, limit=1)
    header = agent5._render("graph_neighbors", one).split("\n")[0]
    monkeypatch.setattr(agent5, "RESULT_CHARS", len(header) + 5)
    shown = graph_plans._shown("graph_neighbors", one)
    assert shown.edges == [] and shown.next_cursor == one.next_cursor == "1"
    assert "next_cursor: 1" in header and mcp_server._render_graph(
        "graph_neighbors", one)[0] == header


def test_answerable_gives_the_curve_over_reply_caps(gov_store, monkeypatch):
    """`by_reply_cap`: within-caps answerability at 3 (the agent's cap), 4, 5 and 6 replies
    an item, each reply of `MAX_TOOL_CALLS` calls and the last giving the answer; measurement
    only (the agent's caps stay). The cap of 3 is `within_caps`; a larger cap never counts
    fewer; none counts more than `answerable_uncapped`; worst-case calls are n × cap."""
    from adr_eval import agent5

    counts(monkeypatch, ONE_EACH_GOV)
    items = draw_items("gov", gov_store)
    got = graph_plans.answerable(Tools(gov_store.path), items)
    curve = got["by_reply_cap"]
    assert list(curve) == ["3", "4", "5", "6"] == [str(c) for c in graph_plans.REPLY_CAPS]
    assert curve["3"]["within_caps"] == got["within_caps"]
    assert curve["3"]["by_template"] == {t: x["within_caps"]
                                         for t, x in got["by_template"].items()}
    totals = [curve[c]["within_caps"] for c in curve]
    assert totals == sorted(totals) and totals[-1] <= got["answerable_uncapped"]
    assert totals[-1] > totals[0]          # exception_then_cites, waterway_sections need 4
    for c, x in curve.items():
        assert x["worst_case_calls"] == len(items) * int(c)
        assert x["within_caps"] == sum(v["answerable_uncapped"] and v["replies"] <= int(c) - 1
                                       for v in got["items"].values())
    assert (agent5.G_MAX_CALLS, agent5.MAX_TOOL_CALLS) == (3, 3)      # unchanged


def test_rounds_schedule_dependent_calls_in_later_replies():
    # find (1 call) -> hop over 4 nodes: 1 + ceil(4/3) replies
    assert graph_plans._rounds([([], [1]), ([0], [1, 1, 1, 1])], 3) == 3
    # two independent finds, then two hops: 2 replies
    assert graph_plans._rounds([([], [1]), ([], [1]), ([0], [1]), ([1], [1])], 3) == 2
    # a call with three pages takes three replies
    assert graph_plans._rounds([([], [3])], 3) == 3


def test_answer_key_normalises_rule_ids_fr_numbers_and_names():
    # the gold is section-level: a paragraph keys to its section
    assert answer_key("provision", "§ 117.5(a)") == "33 CFR 117.5"
    assert answer_key("provision", "33 C.F.R. § 117.1081 (a)(2)") == "33 CFR 117.1081"
    assert answer_key("provision", "33 CFR 117.31(b)") == answer_key(
        "provision", "33 CFR 117.31") == "33 CFR 117.31"
    assert answer_key("provision", "33 CFR 117.5(p1)") == "33 CFR 117.5"
    assert answer_key("provision", "§ 165.T01(c)") == "33 CFR 165.T01"
    assert answer_key("provision", "§ 117.821 Smith River.") == "33 CFR 117.821"
    assert answer_key("provision", "47 CFR 73.3555") == "47 CFR 73.3555"
    assert answer_key("fr_document", "FR Doc. 2025-20001") == "2025-20001"
    assert answer_key("fr_document", " 2025-20001 ") == "2025-20001"
    assert answer_key("paper", "arXiv:2501.00001v2") == "2501.00001"
    assert answer_key("paper", "https://arxiv.org/abs/2501.00001") == "2501.00001"
    assert answer_key("paper", "https://doi.org/10.1000/X") == "10.1000/x"
    assert answer_key("paper", "doi:10.1000/x") == "10.1000/x"
    assert answer_key("author", "Bo Chen.") == answer_key("author", "bo  chen") == "bo chen"
    assert answer_key("venue", "arXiv preprint (2026)") == answer_key("venue", "arXiv") == "arxiv"
    with pytest.raises(ValueError):
        answer_key("topic", "x")


def test_answer_key_strips_a_node_id_prefix():
    """FR2: an answer copied as a graph node id keys as its catalogue id or section; the
    trailing ")" of a paragraph is kept until the section is cut."""
    from adr_store.graph.model import NODE_KINDS

    # the node kinds whose ids an answer of each type may be copied as (P18: no graph import)
    assert set(graph_golden.NODE_PREFIXES) == set(graph_golden.ANSWER_TYPES.values())
    assert set(graph_golden.NODE_PREFIXES.values()) <= set(NODE_KINDS)
    assert answer_key("paper", "paper:2505.18458") == "2505.18458"
    assert answer_key("paper", "paper:url:0123456789abcdef") == "url:0123456789abcdef"
    assert answer_key("paper", "url:0123456789ABCDEF") == "url:0123456789abcdef"
    assert answer_key("paper", "paper:10.1000/X") == "10.1000/x"
    assert answer_key("provision", "provision:33 CFR 117.5(a)") == "33 CFR 117.5"
    assert answer_key("provision", "provision:33 CFR 117.5(a)@0123456789ab") == "33 CFR 117.5"
    assert answer_key("fr_document", "fr_document:2025-20001") == "2025-20001"
    assert answer_key("author", "author:bo chen") == "bo chen"
    assert answer_key("venue", "venue:arxiv") == "arxiv"
    # another kind's prefix is no node id of this answer type: kept
    assert answer_key("venue", "topic: Learning") == "topic: learning"


# -- the command -----------------------------------------------------------------------------------


def _stub_profiles(monkeypatch, tmp_path, fn=echo_reply):
    made = []

    def make_client(name, profiles, cache, max_retries=5):
        made.append(name)
        return CachedStubClient(f"stub-{name}", Cache(tmp_path / "llm"), fn)

    monkeypatch.setattr(runner, "make_client", make_client)
    return made


def golden(capsys, *args) -> tuple[int, str, str]:
    code = main(["golden", *map(str, args)])
    out, err = capsys.readouterr()
    return code, out, err


def test_gen_is_byte_stable_from_cache_with_zero_calls(gov_store, tmp_path, monkeypatch,
                                                       capsys):
    counts(monkeypatch, ONE_EACH_GOV)
    _stub_profiles(monkeypatch, tmp_path)
    out_dir = graph_golden.GOV_GRAPH_DIR
    args = ("graph", "--gen", "--corpus", "gov", "--store", gov_store.path, "--generator",
            "claude_code_sonnet")
    code, out, err = golden(capsys, *args, "--max-calls", 0)
    assert code == 1 and "stopped at --max-calls 0" in out and not out_dir.exists()
    # a canary: --limit stops after the first items of the full run, written for inspection
    code, out, err = golden(capsys, *args, "--max-calls", 3, "--limit", 3)
    assert code == 0, err
    assert "3 items (" in out and "3 model call(s) made, 0 cached" in out
    assert "limited to 3 item(s)" in out
    code, out, err = golden(capsys, *args, "--max-calls", 20, "--overwrite")
    assert code == 0, err
    assert "8 items (" in out and "5 model call(s) made, 3 cached" in out
    data = {n: (out_dir / n).read_bytes() for n in ("items.jsonl", "rejected.jsonl")}
    rows = [json.loads(x) for x in data["items.jsonl"].decode().splitlines()]
    assert [r["item_id"] for r in rows] == sorted(r["item_id"] for r in rows)
    assert all(r["question"] and r["prompt_version"] == PROMPT_VERSION for r in rows)
    code, out, err = golden(capsys, *args, "--max-calls", 0)
    assert code == 2 and "--overwrite" in err                      # frozen
    code, out, err = golden(capsys, *args, "--max-calls", 0, "--overwrite")
    assert code == 0, err
    assert "0 model call(s) made, 8 cached" in out
    assert {n: (out_dir / n).read_bytes() for n in data} == data
    # phase5 loads what was written
    assert {i.id for i in phase5.load_items("gov-graph")} == {r["item_id"] for r in rows}
    # --verify recomputes the gold from the raw sources; --plans runs K0 (no model call)
    code, out, err = golden(capsys, "graph", "--verify", "--corpus", "gov", "--store",
                            gov_store.path)
    assert code == 0, err
    assert "8 ok, 0 failed" in out
    code, out, err = golden(capsys, "graph", "--verify", "--corpus", "gov", "--store",
                            gov_store.path, "--plans")
    assert code == 0, err
    assert "K0: 8 items, 8 exact (1.0000)" in out
    k0_file = graph_plans.OUT_ROOT / "graph-k0" / "gov-graph.json"
    assert not str(k0_file).startswith(str(REPO / "runs"))
    saved = json.loads(k0_file.read_text())
    assert saved["share"] == 1.0 and saved["misses"] == {}
    # a tampered item fails --verify, by id
    rows[0]["gold_ids"] = ["2099-99999"]
    (out_dir / "items.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n"
                                                 for r in rows))
    code, out, err = golden(capsys, "graph", "--verify", "--corpus", "gov", "--store",
                            gov_store.path)
    assert code == 1 and f"{rows[0]['item_id']}: gold" in err


def test_answerable_command_prints_totals_only(tmp_path, monkeypatch, capsys):
    """`adr-eval golden graph --answerable`: the test draws counted as the agent's caller with
    the ACL layer (`graph_plans.answerable`), totals and per-template counts printed, no item id;
    a stale ACL is an error, never a count of zero."""
    from adr_eval import agent5
    from adr_store import acl
    from tests.store.graph_fixtures import make_gov_graph_store

    counts(monkeypatch, ONE_EACH_GOV)
    store = make_gov_graph_store(tmp_path / "gov")
    config = store.path.parent / f"{store.path.name}-acl"
    args = ("graph", "--answerable", "--corpus", "gov", "--store", store.path)
    code, out, err = golden(capsys, *args)
    assert code == 2 and "access denied (F3)" in err                  # synced at T0: stale
    acl.sync(store.path, config / "directory.json", config / "policy.json", clock=acl.utc_now)
    code, out, err = golden(capsys, *args)
    assert code == 0, err
    items = [i for i in draw_items("gov", store) if i.split == "test"]
    assert items
    want = graph_plans.answerable_totals(graph_plans.answerable(
        Tools(store.path, acl=True, caller=agent5.CALLER), items))
    lines = out.splitlines()
    n, tpl = want["n"], want["by_template"]
    assert lines[0].endswith(f": {want['within_caps']} of {n} within the caps (2 replies of 3 "
                             f"tool calls, then the answer); {want['answerable_uncapped']} of "
                             f"{n} answerable uncapped (any number of calls, page size chosen "
                             f"knowing every page: an upper bound)")
    assert lines[1:1 + len(tpl)] == [
        f"  {t}: {x['within_caps']} within the caps, {x['answerable_uncapped']} uncapped, n "
        f"{x['n']}" for t, x in tpl.items()]
    rest = lines[1 + len(tpl):]
    assert rest[0] == ("within the caps at a cap of R replies an item (3 tool calls a reply, "
                       "the last reply giving the answer; measurement only):")
    assert rest[1:] == [
        f"  R={c}: {x['within_caps']} of {n}; worst case {x['worst_case_calls']} model calls; "
        + ", ".join(f"{t} {k}" for t, k in x["by_template"].items())
        for c, x in want["by_reply_cap"].items()]
    assert not any(i.item_id in out for i in items)
    assert set(want) == {"n", "answerable_uncapped", "within_caps", "by_template",
                         "by_reply_cap"}


@pytest.mark.parametrize("args,message", [
    (("graph", "--answerable", "--corpus", "gov", "--store", "s", "--max-calls", "1"),
     "golden --answerable makes no model calls"),
    (("graph", "--answerable", "--corpus", "gov", "--store", "s", "--plans"), "--plans"),
    (("graph", "--answerable", "--store", "s"), "golden graph --answerable needs --corpus"),
    (("gov", "--answerable"), "--answerable is an option of `golden graph` only"),
    (("graph", "--gen", "--corpus", "gov", "--store", "s", "--generator", "p"),
     "needs --max-calls"),
    (("graph", "--gen", "--store", "s", "--generator", "p", "--max-calls", "1"),
     "needs --corpus"),
    (("graph", "--gen", "--corpus", "gov", "--generator", "p", "--max-calls", "1"),
     "needs --store"),
    (("graph", "--verify", "--corpus", "gov", "--store", "s", "--max-calls", "1"),
     "makes no model calls"),
    (("graph", "--gen", "--corpus", "gov", "--store", "s", "--generator", "p",
      "--max-calls", "1", "--plans"), "--plans"),
    (("graph", "--gen", "--corpus", "gov", "--store", "s", "--generator", "p",
      "--max-calls", "-1"), "must not be negative"),
    (("graph", "--gen", "--corpus", "gov", "--store", "s", "--generator", "p",
      "--max-calls", "1", "--limit", "0"), "--limit must be at least 1"),
    (("graph", "--verify", "--corpus", "gov", "--store", "s", "--limit", "2"), "--limit"),
    (("rules", "--gen", "--store", "s", "--generator", "p", "--max-calls", "1", "--corpus",
      "gov"), "--corpus"),
])
def test_graph_command_arguments(args, message, capsys):
    with pytest.raises(SystemExit) as e:
        main(["golden", *args])
    assert e.value.code == 2
    assert message in capsys.readouterr().err


def test_seed_changes_the_draw_not_the_rules(gov_store, monkeypatch):
    counts(monkeypatch, {"agency_part": 2, "cites_in": 2})
    a = draw_items("gov", gov_store)
    b = draw_items("gov", gov_store, seed=SEED5 + 1)
    for item in (*a, *b):
        assert gold_of("gov", gov_store, item.template, item.params) == (item.gold_ids,
                                                                          item.gold_evidence)
    key = [hashlib.sha256(i.model_dump_json().encode()).hexdigest() for i in a]
    assert key == [hashlib.sha256(i.model_dump_json().encode()).hexdigest()
                   for i in draw_items("gov", gov_store)]


def test_amends_between_filters_on_the_effective_date(gov_store, tmp_path):
    """The question says "took effect between": the gold and the plan read `effective_on`
    only, never the publication date. 2025-20001 is published 2025-12-01 and effective
    2026-01-15; 2025-20003 is a Rule published 2025-10-01 with no effective_on."""
    def gold(part, start, end):
        return gold_of("gov", gov_store, "amends_between",
                       {"part": part, "start": start, "end": end})[0]
    assert gold("33 CFR 117", "2026-01-01", "2026-01-31") == ["2025-20001"]   # effective
    assert gold("33 CFR 117", "2025-12-01", "2025-12-31") == []      # published, not effective
    assert gold("47 CFR 73", "2025-10-01", "2025-10-31") == []       # no effective date
    # no candidate window is offered for a part whose only Rule has no effective date
    assert all(p["part"] != "47 CFR 73"
               for p in graph_golden._gov_candidates(graph_golden._Gov(gov_store),
                                                    "amends_between"))
    # the plan agrees with the gold on each window (K0 on the promoted fixture graph)
    tools = Tools(gov_store.path)
    for part, start, end, ids in (("33 CFR 117", "2026-01-01", "2026-01-31", ["2025-20001"]),
                                  ("33 CFR 117", "2025-12-01", "2025-12-31", []),
                                  ("47 CFR 73", "2025-10-01", "2025-10-31", [])):
        item = GraphItem(item_id="t", corpus="gov", template="amends_between",
                         params={"part": part, "start": start, "end": end},
                         question="q", answer_type="fr_document", gold_ids=ids,
                         gold_evidence=[], as_of=None, split="dev",
                         prompt_version=PROMPT_VERSION)
        assert sorted(execute_plan(tools, item)) == sorted(answer_key("fr_document", i)
                                                           for i in ids)


# -- the user's stratification (Task 15) -----------------------------------------------------------

@pytest.fixture
def no_strata():
    """No pre-registered strata before or after the test (the runs/ root is session-wide)."""
    import shutil as _shutil

    from adr_eval.golden import graph_plans as _gp

    _shutil.rmtree(_gp.strata_path("gov").parent, ignore_errors=True)
    yield
    _shutil.rmtree(_gp.strata_path("gov").parent, ignore_errors=True)


def test_strata_follow_answerables_within_caps_predicate(gov_store, monkeypatch):
    """Each item's stratum is `within_caps` exactly when `answerable`'s within-caps predicate
    holds for it at G_MAX_CALLS (answerable from what the arm is shown, its calls in
    G_MAX_CALLS - 1 replies), else `cap_bound`; the counts agree with `answerable`'s totals."""
    from adr_eval import agent5

    entry = {"answerable_uncapped": True, "replies": agent5.G_MAX_CALLS - 1}
    assert graph_plans.is_within_caps(entry)
    assert not graph_plans.is_within_caps({**entry, "replies": agent5.G_MAX_CALLS})
    assert graph_plans.is_within_caps({**entry, "replies": 3}, cap=4)
    assert not graph_plans.is_within_caps({**entry, "answerable_uncapped": False})
    counts(monkeypatch, ONE_EACH_GOV)
    items = draw_items("gov", gov_store)
    got = graph_plans.answerable(Tools(gov_store.path), items)
    st = graph_plans.strata(got)
    assert list(st) == sorted(i.item_id for i in items)
    assert set(st.values()) == set(graph_plans.STRATA)                 # both occur here
    assert sum(v == "within_caps" for v in st.values()) == got["within_caps"]
    for i in items:
        assert (st[i.item_id] == "within_caps") == (
            got["items"][i.item_id]["answerable_uncapped"]
            and got["items"][i.item_id]["replies"] <= agent5.G_MAX_CALLS - 1)
    by = {}
    for i in items:
        by.setdefault(i.template, []).append(st[i.item_id] == "within_caps")
    assert {t: sum(v) for t, v in by.items()} == {t: x["within_caps"]
                                                  for t, x in got["by_template"].items()}


def test_strata_command_preregisters_test_items_once(tmp_path, monkeypatch, capsys,
                                                    no_strata):
    """`adr-eval golden graph --strata`: the final set's test items (not dev) stratified as the
    agent's caller with the ACL layer, written once to runs/graph-strata/<corpus>-graph.json
    with the golden file's hash and the graph id; totals printed, no item id; a second run is
    refused unless --overwrite; a changed golden file makes the strata stale."""
    from adr_eval import agent5
    from adr_store import acl
    from tests.store.graph_fixtures import make_gov_graph_store

    counts(monkeypatch, ONE_EACH_GOV)
    store = make_gov_graph_store(tmp_path / "gov")
    config = store.path.parent / f"{store.path.name}-acl"
    acl.sync(store.path, config / "directory.json", config / "policy.json", clock=acl.utc_now)
    drawn = draw_items("gov", store)
    items = [i.model_copy(update={"question": f"Question {k}?"}) for k, i in enumerate(drawn)]
    graph_golden.write_items(graph_golden.GOV_GRAPH_DIR, items, [])
    golden_file = graph_golden.GOV_GRAPH_DIR / "items.jsonl"
    args = ("graph", "--strata", "--corpus", "gov", "--store", store.path)
    code, out, err = golden(capsys, *args)
    assert code == 0, err
    test = [i for i in items if i.split == "test"]
    assert test and len(test) < len(items)
    want = graph_plans.strata(graph_plans.answerable(
        Tools(store.path, acl=True, caller=agent5.CALLER), test))
    path = graph_plans.strata_path("gov")
    data = json.loads(path.read_text())
    assert data["strata"] == want and set(want) == {i.item_id for i in test}
    assert data["golden_sha256"] == hashlib.sha256(golden_file.read_bytes()).hexdigest()
    assert data["graph"] == (store.path / "graph" / "HEAD").read_text().strip()
    assert (data["g_max_calls"], data["max_tool_calls"]) == (3, 3)
    assert data["totals"] == {s: sum(v == s for v in want.values()) for s in graph_plans.STRATA}
    assert sum(sum(x.values()) for x in data["by_template"].values()) == len(test)
    assert graph_plans.load_strata("gov", golden_file) == want
    assert f"within_caps {data['totals']['within_caps']}, cap_bound " \
           f"{data['totals']['cap_bound']} of {len(test)}" in out
    assert not any(i.item_id in out for i in items)
    code, out, err = golden(capsys, *args)                            # write-once
    assert code == 2 and "pre-registered once" in err
    code, out, err = golden(capsys, *args, "--overwrite")
    assert code == 0, err
    graph_golden.write_items(graph_golden.GOV_GRAPH_DIR, items[:-1], [])
    with pytest.raises(graph_plans.StrataError, match="another version"):
        graph_plans.load_strata("gov", golden_file)
    with pytest.raises(SystemExit):
        main(["golden", "graph", "--strata", "--corpus", "gov", "--store", "s",
              "--max-calls", "1"])
    assert "golden --strata makes no model calls" in capsys.readouterr().err
