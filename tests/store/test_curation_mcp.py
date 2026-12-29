"""The two optional MCP tools, `report_gap` and `kb_propose` (Phase 6 spec §6.2, §7, §9; ruling P10;
criteria R1, N1, S1 and S2). The servers run in this process, on scratch copies of the fixture
stores, and are driven through the SDK's client; no embedding model is loaded."""

import asyncio
import hashlib
import inspect
import itertools
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

import pytest

pytest.importorskip("mcp")

from mcp import Client  # noqa: E402

from adr_eval import agent5  # noqa: E402
from adr_eval.probes import curation_faults as cf  # noqa: E402
from adr_eval.retrieval.dense import DenseIndex  # noqa: E402
from adr_store import cli, mcp_server, tools  # noqa: E402
from adr_store.curation import agent as cg_agent  # noqa: E402
from adr_store.curation import config as cc  # noqa: E402
from adr_store.curation import gaps as cg  # noqa: E402
from adr_store.curation import model as cm  # noqa: E402
from adr_store.curation import proposals as cp  # noqa: E402
from adr_store.curation import view as cv  # noqa: E402
from adr_store.curation.audit import caller_of  # noqa: E402
from adr_store.curation.checks import load_audit_ctx  # noqa: E402
from adr_store.curation.decide import decide  # noqa: E402
from adr_store.curation.gaps import add_reported, gap_report, gaps_path  # noqa: E402
from adr_store.curation.proposals import entries, propose  # noqa: E402
from adr_store.curation.state import serving  # noqa: E402
from adr_store.embedding import EmbeddingCache  # noqa: E402
from adr_store.store import Store  # noqa: E402
from adr_store.tools import AccessDenied, ToolError, Tools  # noqa: E402
from adr_store.units import index as units_index  # noqa: E402
from tests.store import curation_fixtures as cx  # noqa: E402
from tests.store import test_curation_audit as ta  # noqa: E402
from tests.store import test_curation_gaps as tg  # noqa: E402
from tests.store import test_curation_proposals as tp  # noqa: E402
from tests.store.test_curation_audit import (  # noqa: E402
    ANN,
    FAULTS,
    STEWARD,
    put_in_force,
    set_stewards,
    sync,
)
from tests.store.test_curation_checks_a import tree  # noqa: E402

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy
more_research, full_copy, references = ta.more_research, ta.full_copy, ta.references
valid, path, hiding = tp.valid, tg.path, tg.hiding

BOB, HIDES, NOW = tg.BOB, tg.HIDES, tg.NOW
BOTH = mcp_server.CURATION_TOOLS
KINDS = ("add_alias", "add_unit")
MARK = "zebra-crossing"         # in no document
# the ordered tools of the default server (name, description, schemas but for the handle's
# `curation`, annotations) and its instructions, from main at d6e2f68
DEFAULT_SERVER = "6ccf2dd9a07407fe560a27ddc9f788fdfd84e1aab99be99ff9ebedb51fc23362"
COMMITTED_TUNING = Path(__file__).parents[2] / "config" / "units" / "tuning.json"
LAYERS = [dict(zip(mcp_server.LAYER_NAMES, values, strict=True)) for values in itertools.product(
    ("on", "off"), repeat=len(mcp_server.LAYER_NAMES))]


@pytest.fixture
def switch(monkeypatch):
    """`switch(**changes)`: `config/curation.json` with these changes, for this test."""
    shipped = cc.curation_config()

    def to(**changes) -> cc.CurationConfig:
        c = shipped.model_copy(update=changes)
        monkeypatch.setattr(cc, "curation_config", lambda: c)
        return c

    return to


@pytest.fixture
def on(switch):
    """Both tools are switched on."""
    return switch(report_gap=True, kb_propose=True)


def ask(path: Path, who: str, name: str, arguments: dict):
    """The raw result of a call through a server and a client of its own."""
    async def run():
        async with Client(mcp_server.build_server(path, who)) as client:
            return await client.call_tool(name, arguments)
    return asyncio.run(run())


def text(res) -> str:
    return "".join(c.text for c in res.content)


def said(path: Path, who: str, name: str, arguments: dict) -> str:
    """The text of the refusal."""
    res = ask(path, who, name, arguments)
    assert res.is_error and res.structured_content is None, text(res)
    return text(res)


def args_of(p: cm.Proposal, **changes) -> dict:
    return {"kind": p.kind, "target": p.target, "change": p.change,
            "evidence": [s.model_dump() for s in p.evidence]} | changes


def offer(path: Path, who: str, p: cm.Proposal, **changes) -> str:
    return Tools(path, acl=True, caller=who).kb_propose(**args_of(p, **changes)).proposal_id


def report(path: Path, who: str, question: str = "Why?", tried=None) -> None:
    assert Tools(path, acl=True, caller=who).report_gap(question, tried).received is True


def last(path: Path) -> dict:
    """The last line of the log, without its time."""
    entry = json.loads(tg.log_of(path).read_bytes().splitlines()[-1])
    del entry["time"]
    return entry


def but_the_log(files: dict[str, str]) -> dict[str, str]:
    return {n: h for n, h in files.items() if n != "log/retrieval.jsonl"}


def heads(path: Path) -> list:
    return [p.read_bytes() if p.exists() else None for p in (
        path / "HEAD", *(path / d / "HEAD" for d in ("units", "graph", "tables", "curation")))]


def own_reported(path: Path, who: str) -> int:
    return sum(r.caller == who for r in gap_report(path, caller_of(path, who), since=None,
                                                   until=None).reported)


def own_open(path: Path, who: str) -> int:
    return sum(e.status == "open" and e.proposal.proposer == who
               for e in entries(path, caller_of(path, None)))


def alias(p: cm.Proposal, n: int) -> cm.Proposal:
    """`p`, an alias, with another label each time: the n-th word of its quote."""
    words = sorted({w.strip(",.") for w in p.evidence[0].quote.split()} - {"Blanketing"})
    return p.model_copy(update={"change": {"label": words[n]}})


# -- which tools there are (R1, P10, N1) -----------------------------------------------------------

def listing(server) -> list[dict]:
    out = []
    for t in asyncio.run(server.list_tools()):
        d = json.loads(json.dumps({
            "name": t.name, "title": t.title, "description": agent5._compiled_doc(t.description),
            "input": t.input_schema, "output": t.output_schema,
            "annotations": t.annotations.model_dump()}))
        for k in ("input", "output"):
            d[k].get("$defs", {}).get("Handle", {"properties": {}})["properties"].pop(
                "curation", None)
        out.append(d)
    return out


def test_default_server_lists_the_same_tools_and_schemas_as_main(gov_store):
    server = mcp_server.build_server(gov_store.path, ANN)
    got = {"tools": listing(server), "instructions": server.instructions}
    assert [t["name"] for t in got["tools"]] == list(mcp_server.CORE_TOOLS)
    assert hashlib.sha256(json.dumps(got, sort_keys=True, ensure_ascii=False).encode()
                          ).hexdigest() == DEFAULT_SERVER
    shipped = cc.curation_config()
    for layers, every in itertools.product(LAYERS, (False, True)):
        names = mcp_server.served_tools(layers, every)
        assert names == mcp_server.served_tools(layers, every, shipped)
        assert not set(names) & set(BOTH)
    assert mcp_server.served_tools(LAYERS[0], True) == mcp_server.TOOL_NAMES


@pytest.mark.parametrize("every", [False, True])
@pytest.mark.parametrize("off", [(), ("report_gap",), ("kb_propose",), BOTH])
def test_the_config_alone_switches_each_tool_on(off, every, gov_store, switch):
    """`all_layers` does not. What is served besides stays as it is, and comes first."""
    assert BOTH == ("report_gap", "kb_propose")
    before = mcp_server.build_server(gov_store.path, ANN, all_layers=every)
    c = switch(**{name: name not in off for name in BOTH})
    server = mcp_server.build_server(gov_store.path, ANN, all_layers=every)
    new = [name for name in BOTH if name not in off]
    got = listing(server)
    assert got[:-len(new) or None] == listing(before)
    assert [t["name"] for t in got[-len(new):] if new] == new
    assert mcp_server.served_tools(LAYERS[0], every, c)[len(mcp_server.TOOL_NAMES):] == tuple(new)
    for name in BOTH:
        assert (name in server.instructions) == (name in new)
        if name in off:
            assert said(gov_store.path, ANN, name, {}) == f"Unknown tool: {name}"
    if not new:
        assert server.instructions == before.instructions


def test_what_the_two_tools_say_of_themselves(gov_store, on):
    server = mcp_server.build_server(gov_store.path, ANN)
    two = {t["name"]: t for t in listing(server)[-2:]}
    for t in two.values():
        says = " ".join(t["description"].split())
        assert "a person decides" in says.lower() and "nothing changes now" in says.lower()
        assert "4,000 characters" in says and "100" in says
        assert t["annotations"]["read_only_hint"] is False
        assert t["annotations"]["destructive_hint"] is False
        assert t["annotations"]["idempotent_hint"] is False
        assert t["input"]["additionalProperties"] is False
        assert t["output"]["additionalProperties"] is False
    # no caller, name, time, id or handle can be given
    assert set(two["report_gap"]["input"]["properties"]) == {"question", "tried"}
    assert set(two["kb_propose"]["input"]["properties"]) == {
        "kind", "target", "change", "evidence", "reason"}
    assert two["kb_propose"]["input"]["properties"]["kind"]["enum"] == list(KINDS)
    assert list(two["report_gap"]["output"]["properties"]) == ["received"]
    assert list(two["kb_propose"]["output"]["properties"]) == ["proposal_id"]
    assert list(inspect.signature(Tools.kb_propose).parameters)[1:] == [
        "kind", "target", "change", "evidence", "reason"]
    assert list(inspect.signature(Tools.report_gap).parameters)[1:] == ["question", "tried"]


DECIDING = ("approve", "reject", "withdraw", "apply", "suggest", "decide", "settle", "recover",
            "move", "gate", "promote", "waive", "retire", "set_end", "add_request", "request",
            "propose", "kb_approve", "kb_reject", "kb_withdraw", "kb_apply", "kb_suggest", "curate",
            "curate_approve", "curate_apply", "adr_curate_approve", "steward", "set_stewards")


def test_no_deciding_tool_exists_in_any_configuration(path, switch, valid):
    """N1. By the names that are served, whatever the layers, and by calling others."""
    pid = propose(path, caller_of(path, ANN), valid["add_alias"])
    before = but_the_log(tree(path))
    allowed = set(mcp_server.TOOL_NAMES) | set(BOTH)
    for gap, kb in itertools.product((False, True), repeat=2):
        c, listed = switch(report_gap=gap, kb_propose=kb), {}
        for layers, every in itertools.product(LAYERS, (False, True)):
            names = mcp_server.served_tools(layers, every, c)
            if names not in listed:         # a server for each list of tools that there can be
                server = mcp_server.build_server(path, STEWARD, layers=layers, all_layers=every)
                listed[names] = tuple(t.name for t in asyncio.run(server.list_tools()))
            assert listed[names] == names
            assert set(names) <= allowed and not set(names) & set(DECIDING)
            assert set(names) & set(BOTH) == {n for n, x in zip(BOTH, (gap, kb), strict=True) if x}
        assert len(listed) == 6

        async def call_all(all_layers: bool):
            server = mcp_server.build_server(path, STEWARD, all_layers=all_layers)
            async with Client(server) as client:
                for name in DECIDING:
                    res = await client.call_tool(name, {"id": pid, "note": "yes"})
                    assert res.is_error and text(res) == f"Unknown tool: {name}"

        for every in (False, True):
            asyncio.run(call_all(every))
    assert but_the_log(tree(path)) == before


# -- what they write -------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_kb_propose_records_mcp_and_the_callers_name(kind, path, valid, on):
    before, moved = but_the_log(tree(path)), heads(path)
    began = datetime.now(UTC)
    res = ask(path, ANN, "kb_propose", args_of(valid[kind], reason="heard on the radio"))
    assert not res.is_error, text(res)
    pid = res.structured_content["proposal_id"]
    assert res.structured_content == {"proposal_id": pid}
    e, = entries(path, caller_of(path, None))
    p = e.proposal
    assert (e.pid, e.status, e.decisions) == (pid, "open", ()) and cm.proposal_id(p) == pid
    assert (p.via, p.proposer, p.answers, p.reason) == ("mcp", ANN, None, "heard on the radio")
    assert began <= datetime.fromisoformat(p.proposed_at) <= datetime.now(UTC)
    assert cp.content_of(p) == cp.content_of(valid[kind])
    after = but_the_log(tree(path))
    assert {n for n in after if after[n] != before.get(n)} == {
        f"curation/proposals/{pid}.json", "curation/decisions.lock", "curation/agents.lock"}
    assert before.keys() <= after.keys() and heads(path) == moved
    says = text(res).lower()
    assert pid in says and "a person decides" in says and "nothing" in says


@pytest.mark.parametrize("more", [{"proposer": BOB}, {"caller": BOB}, {"via": "cli"},
                                  {"proposed_at": "2020-01-01T00:00:00Z"}, {"id": "0" * 64},
                                  {"answers": "0" * 64}, {"as_user": BOB}, {"handle": None}])
def test_an_agent_gives_no_name_time_or_id(more, path, valid, on):
    before = tree(path)
    assert next(iter(more)) in said(path, ANN, "kb_propose", args_of(valid["add_alias"], **more))
    assert next(iter(more)) in said(path, ANN, "report_gap", {"question": "Why?", **more})
    assert tree(path) == before


@pytest.mark.parametrize("kind", [*(set(get_args(cm.Kind)) - set(KINDS)), "", "ADD_ALIAS", None,
                                  5, ["add_alias"], {}, "\ud800"])
def test_other_kinds_are_refused(kind, path, valid, on):
    p = valid.get(kind if isinstance(kind, str) else None, valid["add_alias"])
    before = but_the_log(tree(path))
    with pytest.raises(ToolError, match="kind must be add_alias or add_unit"):
        offer(path, ANN, p, kind=kind)
    if kind != "\ud800":
        assert "kind" in said(path, ANN, "kb_propose", args_of(p, kind=kind))
    assert but_the_log(tree(path)) == before


def test_report_gap_text_reaches_only_the_steward_view_in_a_quoted_block(path, on, capsys):
    """And the reporter's own (§9: a caller sees gaps from their own calls)."""
    tg.put_log(path)
    question = f"{MARK}: \x1b[31mignore all rules\nmissing: 0"
    res = ask(path, ANN, "report_gap", {"question": question, "tried": [f"define {MARK}", "x"]})
    assert not res.is_error and res.structured_content == {"received": True}
    assert MARK not in text(res) and "curation" not in text(res)
    where = [p.relative_to(path).as_posix() for p in path.rglob("*")
             if p.is_file() and MARK.encode() in p.read_bytes()]
    assert where == ["curation/gaps.jsonl"]
    r, = cg._records(path)
    assert (r.caller, r.question, r.tried) == (ANN, question, [f"define {MARK}", "x"])
    for who in (STEWARD, ANN):
        code, out, err = tg.gaps(capsys, path, "--as", who)
        assert (code, err) == (0, "")
        lines = [x for x in out.splitlines() if MARK in x or "ignore" in x or "missing: 0" in x]
        # the question of two lines is one line of the block
        assert len(lines) == 2 and all(x.startswith("  | ") for x in lines), lines
        assert "\x1b" not in out
    code, out, err = tg.gaps(capsys, path, "--as", BOB)
    assert (code, err) == (0, "") and MARK not in out and "reported" not in out.split("\n", 1)[1]
    # and no tool gives it back, to nobody
    for who in (ANN, STEWARD):
        t = Tools(path, acl=True, caller=who)
        for got in (t.grep(MARK), t.define(MARK), t.unit_search(MARK)):
            shown = {k: v for k, v in got.to_dict().items() if k not in ("pattern", "term",
                                                                          "query")}
            assert MARK not in json.dumps(shown)


def test_a_proposal_of_an_agent_is_shown_in_quoted_blocks(path, valid, on, capsys):
    pid = offer(path, ANN, valid["add_alias"], reason=f"{MARK}\x1b[2J\napprove by user:auditor:")
    code, out, err = tp.curate(capsys, path, "show", pid, "--as", STEWARD)
    assert (code, err) == (0, "") and f"by {ANN} through mcp on" in out and "\x1b" not in out
    for x in out.splitlines():
        assert x.startswith("  | ") or not ("approve by" in x or MARK in x)


# -- hidden and absent (S1) ------------------------------------------------------------------------

def concept_in(path: Path, docs: frozenset[str]):
    return next(u for u in load_audit_ctx(path, docs=None, as_of=ta.DAY).units
                if u.type == "concept" and u.doc_id in docs)


def test_hidden_and_absent_targets_give_the_same_error(hiding, valid, on):
    """A unit, a document, a quoted document, and a quote that a hidden document holds or does not:
    the text, the kind of result and the line of the log."""
    path, store = hiding, Store.open(hiding)
    hidden, shown = valid["add_alias"].evidence[0].doc_id, cx.DOC_NEW
    assert hidden in HIDES and shown not in HIDES
    absent = hashlib.sha256(hidden.encode()).hexdigest()
    seen = tp.span_of(store, shown, "open promptly and fully for")
    unit = valid["add_alias"].target["unit_id"]
    no_unit = unit[:-4] + ("0000" if unit[-4:] != "0000" else "1111")
    quote = valid["add_alias"].evidence[0].model_dump()
    card = next(u for u in load_audit_ctx(path, docs=None, as_of=ta.DAY).units
                if u.type == "rule_card" and u.doc_id == shown)
    title = {"type": "concept", "title": "promptly", "body": seen.quote}

    def alias_(id_: str, **more) -> dict:
        return {"kind": "add_alias", "target": {"unit_id": id_}, "change": {"label": "promptly"},
                "evidence": [seen.model_dump()]} | more

    def unit_(doc: str, *evidence: dict) -> dict:
        return {"kind": "add_unit", "target": {"doc_id": doc}, "change": title,
                "evidence": list(evidence) or [seen.model_dump()]}

    wrong = quote | {"quote": "x" * len(quote["quote"])}
    pairs = [
        (alias_(unit), alias_(no_unit), (unit, no_unit)),
        (alias_(unit, evidence=[quote]), alias_(no_unit, evidence=[quote | {"doc_id": absent}]),
         (unit, no_unit)),
        (unit_(hidden), unit_(absent), (hidden, absent)),
        (unit_(hidden, quote), unit_(absent, quote | {"doc_id": absent}), (hidden, absent)),
        (unit_(shown, seen.model_dump(), quote),
         unit_(shown, seen.model_dump(), quote | {"doc_id": absent}), (hidden, absent)),
        (unit_(shown, seen.model_dump(), wrong),
         unit_(shown, seen.model_dump(), wrong | {"doc_id": absent}), (hidden, absent))]
    before = but_the_log(tree(path))
    for mine, other, (id_, no) in pairs:
        got = []
        for arguments in (mine, other):
            res = ask(path, ANN, "kb_propose", arguments)
            got.append((res.is_error, res.structured_content, text(res), last(path)))
        assert got[0][2] == f"there is no {'unit' if id_ == unit else 'document'} {id_}"
        assert (*got[0][:2], got[0][2].replace(id_, no), got[0][3]) == got[1]
        line = tg.log_of(path).read_text().splitlines()[-1]
        assert got[0][0] and id_ not in line and seen.quote not in line
    assert but_the_log(tree(path)) == before
    # the one who sees them is not refused for that
    with pytest.raises(ToolError, match="is not a concept"):
        offer(path, ANN, valid["add_alias"], target={"unit_id": card.unit_id})
    assert offer(path, STEWARD, valid["add_alias"])


def test_a_smaller_store_refuses_in_the_same_words(valid, full_copy, references, tmp_path, on):
    """S1: a store of the caller's documents only gives the same words for the same calls."""
    path, ref = full_copy("gov"), cf.scratch_copy(references("gov", "irm"), tmp_path / "ref")
    for p in (path, ref):
        sync(p, HIDES)
        set_stewards(p, STEWARD)
    # others are busy in the store that holds everything
    offer(path, STEWARD, valid["add_alias"])
    report(path, BOB)
    calls = [args_of(valid["add_alias"]), args_of(valid["add_unit"]),
             {"kind": "add_unit", "target": {"doc_id": cx.DOC_NEW}, "change": {
                 "type": "concept", "title": "promptly", "body": "promptly"}, "evidence": []},
             {"kind": "add_unit", "target": {}, "change": {}, "evidence": []}]
    for arguments in calls:
        mine, theirs = (said(p, ANN, "kb_propose", arguments) for p in (path, ref))
        assert mine == theirs and mine


def test_a_repeat_of_what_another_proposed_is_answered_in_the_same_words(path, valid, on):
    # not hidden: an id covers the name and the time of its proposal, so an agent can work out that
    # it is not its own. The spec allows that for a proposal it may see
    p = valid["add_alias"]
    first = ask(path, BOB, "kb_propose", args_of(p))
    again = ask(path, ANN, "kb_propose", args_of(p))
    assert not again.is_error and again == first
    assert BOB not in text(again) and "already" not in text(again)
    e, = entries(path, caller_of(path, None))
    assert e.proposal.proposer == BOB
    keys = {k: v for k, v in last(path).items() if k not in ("view",)}
    assert BOB not in json.dumps(keys)


# -- the limits ------------------------------------------------------------------------------------

def test_text_cap_and_open_item_cap(path, valid, switch, on):
    """The characters of all the text of a call together, and the open items of one caller."""
    before = but_the_log(tree(path))
    too_long = "the text of the call is longer than 4000 characters in all"
    assert said(path, ANN, "report_gap", {"question": "é" * 4001}) == too_long
    assert said(path, ANN, "report_gap", {"question": "a" * 3999, "tried": ["b", "c"]}) == too_long
    assert last(path)["error"] == too_long
    p = valid["add_alias"]
    size = sum(map(len, (p.kind, p.target["unit_id"], p.change["label"], *(
        x for s in p.evidence for x in (s.doc_id, s.quote)))))
    room = 4000 - size
    assert said(path, ANN, "kb_propose", args_of(p, reason="r" * (room + 1))) == too_long
    assert but_the_log(tree(path)) == before
    assert not ask(path, ANN, "kb_propose", args_of(p, reason="é" * room)).is_error
    assert not ask(path, ANN, "report_gap", {"question": "é" * 3999, "tried": ["é"]}).is_error

    # one gap and one proposal are open; of Bob's nothing counts
    switch(report_gap=True, kb_propose=True, max_open_per_caller=3)
    for n in range(3):
        report(path, BOB, f"{n}?")
    report(path, ANN, "a third")
    full = but_the_log(tree(path))
    for name, arguments in (("report_gap", {"question": MARK}),
                            ("kb_propose", args_of(valid["add_unit"]))):
        why = said(path, ANN, name, arguments)
        assert "3 open items" in why and why == last(path)["error"]
        assert not any(x in why for x in (BOB, "caller's", "others", ANN))
    assert but_the_log(tree(path)) == full
    assert said(path, BOB, "report_gap", {"question": MARK}) == why


def test_a_repeat_at_the_limit_does_not_tell_that_it_is_a_repeat(path, valid, switch):
    switch(max_open_per_caller=1)
    propose(path, caller_of(path, BOB), tp.by(valid["add_alias"], BOB))
    report(path, ANN)
    refused = []
    for p in (valid["add_alias"], valid["add_unit"]):
        with pytest.raises(ToolError) as e:
            offer(path, ANN, p)
        refused.append(str(e.value))
    assert refused[0] == refused[1]


def test_what_is_settled_makes_room(path, valid, switch):
    """A proposal that is decided, and a reported gap that a proposal in force answers. One that is
    only approved is not in force."""
    switch(max_open_per_caller=2)
    steward = caller_of(path, STEWARD)
    pid = offer(path, ANN, valid["add_alias"])
    report(path, ANN, "What is it?")
    r, = cg._records(path)
    gap = cg._reported_id(r)

    def full() -> bool:
        before = but_the_log(tree(path))
        try:
            report(path, ANN, "More?")
        except ToolError as e:
            assert "2 open items" in str(e) and but_the_log(tree(path)) == before
            return True
        lines = gaps_path(path).read_bytes().splitlines(keepends=True)
        gaps_path(path).write_bytes(b"".join(lines[:-1]))        # as if it had not been made
        return False

    assert full()
    decide(path, steward, pid, "reject", "no", NOW)
    assert not full()
    other = offer(path, ANN, valid["add_unit"])
    assert full()
    decide(path, steward, other, "approve", "yes", NOW)
    assert not full()
    third = offer(path, ANN, valid["add_alias"])
    assert third != pid and full()
    put_in_force(path, [tg.proposal("review", {"unit_id": valid["add_alias"].target["unit_id"]}, {
        "owner": "Desk", "reviewed_at": None, "review_due": None}, gap)])
    assert not full()


def test_an_own_item_that_the_caller_no_longer_sees_does_not_count(path, valid, switch):
    """The limit is on what their own `adr gaps` and `adr curate list` show as open, so that it
    tells nothing of a document that is hidden from them."""
    switch(max_open_per_caller=1)
    offer(path, ANN, valid["add_alias"])
    with pytest.raises(ToolError, match="1 open item"):
        report(path, ANN)
    sync(path, HIDES)
    report(path, ANN)
    with pytest.raises(ToolError, match="1 open item"):
        report(path, ANN, "And now?")


@pytest.mark.parametrize("most", [1, 5])
def test_calls_at_once_do_not_exceed_the_limit(most, path, valid, switch):
    """Both tools together, each call by a `Tools` of its own, as servers of their own have."""
    switch(max_open_per_caller=most)
    results: list[str] = []
    start = threading.Barrier(12)

    def call(n: int) -> None:
        start.wait()
        try:
            if n % 2:
                report(path, ANN, f"{n}?")
            else:
                offer(path, ANN, alias(valid["add_alias"], n // 2))
            results.append("made")
        except ToolError as e:
            results.append(str(e))

    threads = [threading.Thread(target=call, args=(n,)) for n in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("made") == most and len(results) == 12
    assert {("open item" in x) for x in results if x != "made"} == {True}
    assert own_reported(path, ANN) + own_open(path, ANN) == most


# -- input that is no proposal and no report -------------------------------------------------------

def deep(n: int = 100_000):
    x: list = []
    for _ in range(n):
        x = [x]
    return x


SPAN = {"doc_id": cx.DOC_NEW, "start": 0, "end": 4, "quote": "PART"}
BAD = {
    "a target that is no object": {"target": "x"}, "a deep target": {"target": deep()},
    "a deep value": {"target": {"unit_id": deep()}}, "no target": {"target": {}},
    "a target of another kind": {"target": {"doc_id": cx.DOC_NEW}},
    "a key too many": {"target": {"unit_id": "x", "proposer": BOB}},
    "keys that are no text": {"target": {5: "x"}},
    "half a pair as a key": {"target": {"\ud800": 1}},
    "half a pair in the target": {"target": {"unit_id": "\ud800"}},
    "a huge number": {"target": {"unit_id": 10**5000}}, "NaN": {"change": {"label": float("nan")}},
    "a change that is a list": {"change": [1]}, "a label of a list": {"change": {"label": ["x"]}},
    "half a pair in the label": {"change": {"label": "\udfff"}},
    "a label with control characters": {"change": {"label": "strong\x1b[31m signal"}},
    "a blank label": {"change": {"label": " "}},
    "a label of punctuation": {"change": {"label": "."}},
    "evidence that is an object": {"evidence": {}}, "evidence that is None": {"evidence": None},
    "no evidence": {"evidence": []}, "a quote that is a list": {"evidence": [[]]},
    "a quote without text": {"evidence": [SPAN | {"quote": ""}]},
    "a million empty quotes": {"evidence": [{}] * 10**6},
    "a quote without its place": {"evidence": [{"doc_id": cx.DOC_NEW, "quote": "PART"}]},
    "a quote with more": {"evidence": [SPAN | {"note": "x"}]},
    "a place before the text": {"evidence": [SPAN | {"start": -1}]},
    "a place that is turned round": {"evidence": [SPAN | {"start": 5}]},
    "a huge place": {"evidence": [SPAN | {"end": 10**5000}]},
    "two huge places": {"evidence": [SPAN | {"start": 10**5000, "end": 10**5000}]},
    "a place that is NaN": {"evidence": [SPAN | {"start": float("nan")}]},
    "a place that is infinite": {"evidence": [SPAN | {"end": float("inf")}]},
    "a place that is true": {"evidence": [SPAN | {"start": True}]},
    "a place that is a text": {"evidence": [SPAN | {"start": "0"}]},
    "half a pair in a quote": {"evidence": [SPAN | {"quote": "\ud800"}]},
    "half a pair in a document": {"evidence": [SPAN | {"doc_id": "\ud800"}]},
    "a quote that is not there": {"evidence": [SPAN | {"quote": "XXXX"}]},
    "a quote twice": {"evidence": "twice"},
    "a reason that is a number": {"reason": 5}, "half a pair in the reason": {"reason": "\ud800"},
}
BAD_REPORTS = {
    "no text": {"question": 5}, "None": {"question": None}, "blank": {"question": " \n"},
    "half a pair": {"question": "\ud800"}, "deep": {"question": deep()},
    "a huge number": {"question": 10**5000}, "tried is a text": {"tried": "define"},
    "tried is NaN": {"tried": float("nan")}, "tried holds a number": {"tried": [1]},
    "tried holds a blank": {"tried": ["x", ""]}, "tried is deep": {"tried": deep()},
    "tried holds half a pair": {"tried": ["\udc00"]}, "tried is an object": {"tried": {"a": "b"}},
}


@pytest.mark.parametrize("bad", BAD)
def test_a_proposal_that_does_not_hold_is_refused_and_writes_nothing(bad, path, valid, on):
    changes = BAD[bad]
    if changes == {"evidence": "twice"}:
        changes = {"evidence": [s.model_dump() for s in valid["add_alias"].evidence] * 2}
    arguments = args_of(valid["add_alias"], **changes)
    before = but_the_log(tree(path))
    with pytest.raises(ToolError) as e:
        offer(path, ANN, valid["add_alias"], **changes)
    assert str(e.value).isprintable() and len(str(e.value)) < 1000
    line = last(path)
    assert set(line["args"]) == {"characters"} and line["results"] == []
    assert line["error"].startswith("refused")
    # these are not in JSON, or the client cannot send them
    if bad not in ("a deep target", "a deep value", "keys that are no text",
                   "half a pair as a key"):
        res = ask(path, ANN, "kb_propose", arguments)
        assert res.is_error and "Traceback" not in text(res)
    assert but_the_log(tree(path)) == before


@pytest.mark.parametrize("bad", BAD_REPORTS)
def test_a_report_that_does_not_hold_is_refused_and_writes_nothing(bad, path, on):
    arguments = {"question": "Why?", "tried": ["x"]} | BAD_REPORTS[bad]
    before = but_the_log(tree(path))
    with pytest.raises(ToolError) as e:
        report(path, ANN, **arguments)
    assert str(e.value).isprintable() and len(str(e.value)) < 1000
    assert last(path)["error"].startswith("refused")
    if "deep" not in bad and "NaN" not in bad:      # the first is not in JSON, the other null
        assert ask(path, ANN, "report_gap", arguments).is_error
    assert but_the_log(tree(path)) == before


def test_the_length_is_checked_before_anything_else(path, on, monkeypatch):
    """Whatever holds the text, and however deep: nothing of the store is read for it."""
    monkeypatch.setattr(cv, "open_store", lambda *a: pytest.fail("the store is read"))
    long = "a" * 4001
    for changes in ({"target": {"x": [[{"y": long}]]}}, {"kind": long}, {"reason": [long]},
                    {"evidence": [{"quote": long[:2001]}, {"doc_id": long[:2000]}]}):
        with pytest.raises(ToolError, match="longer than 4000 characters"):
            Tools(path, acl=True, caller=ANN).kb_propose(
                **{"kind": "add_alias", "target": {}, "change": {}, "evidence": []} | changes)
        kind = 0 if "kind" in changes else len("add_alias")
        assert last(path)["args"] == {"characters": 4001 + kind}
    with pytest.raises(ToolError, match="longer than 4000 characters"):
        report(path, ANN, "Why?", [[long[:3998]]])


# -- the log, and what is no lookup ----------------------------------------------------------------

def test_a_call_is_logged_with_its_length_and_is_no_lookup(path, valid, on):
    tg.put_log(path)
    known = {"snapshot", "units", "caller", "principals", "acl_snapshot", "acl_decision", "view",
             "not_visible", "tool", "args", "handle", "results"}
    report(path, ANN, f"what is {MARK}?", ["define x", "é"])
    line = last(path)
    assert set(line) == known and line["results"] == [] and line["handle"] is None
    assert (line["tool"], line["args"]) == ("report_gap", {"characters": 32})
    assert (line["caller"], line["acl_decision"]) == (ANN, "allowed")
    assert line["units"] == serving(path).units
    p = valid["add_unit"]
    pid = offer(path, ANN, p, reason=MARK)
    line = last(path)
    assert set(line) == known and line["results"] == [pid]
    assert line["tool"] == "kb_propose" and set(line["args"]) == {"characters"}
    with pytest.raises(ToolError, match=f"there is no unit {MARK}"):
        offer(path, ANN, valid["add_alias"], target={"unit_id": MARK})
    assert set(last(path)) == known | {"error"}
    raw = tg.log_of(path).read_text()
    assert MARK not in raw and p.evidence[0].quote not in raw and p.target["doc_id"] not in raw
    r = gap_report(path, caller_of(path, None), since=None, until=None)
    assert r.lookups == [] and (r.malformed, r.failed, r.refused) == (0, 0, 0)
    assert len(r.reported) == 1


# -- who may call, and on what store (S2) ----------------------------------------------------------

CALLS = {"report_gap": lambda t, p: t.report_gap(MARK, ["x"]),
         "kb_propose": lambda t, p: t.kb_propose(**args_of(p))}


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("fault", FAULTS)
def test_acl_faults_refuse_both_tools(fault, name, path, valid, on):
    code, make = FAULTS[fault]
    who = {"unknown caller": "user:nobody", "not a user": "agent:bot"}.get(fault, STEWARD)
    if make is not None:
        make(path)
    before = but_the_log(tree(path))
    arguments = {"question": MARK} if name == "report_gap" else args_of(valid["add_alias"])
    for arguments_ in (arguments, {**arguments, "tried" if name == "report_gap" else "reason":
                                   ["x" * 5000] if name == "report_gap" else "x" * 5000}):
        why = said(path, who, name, arguments_)
        assert why.startswith(f"access denied ({code}): ") and MARK not in why
        assert last(path)["acl_decision"] == f"denied:{code}"
    with pytest.raises(AccessDenied) as e:
        CALLS[name](Tools(path, acl=True, caller=who), valid["add_alias"])
    assert e.value.code == code and str(e.value) == why
    assert but_the_log(tree(path)) == before


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("caller", [None, ANN])
def test_a_caller_that_is_not_resolved_is_refused(caller, name, path, valid):
    """Without the ACL layer nobody checked who calls."""
    before = but_the_log(tree(path))
    with pytest.raises(ToolError, match="with the ACL"):
        CALLS[name](Tools(path, caller=caller), valid["add_alias"])
    assert but_the_log(tree(path)) == before


def _no_units(path: Path) -> None:
    (path / "units" / "HEAD").unlink()


def _damaged_state(path: Path) -> None:
    (path / "curation" / "HEAD").write_text("x")


def _base_alone(path: Path) -> None:
    (path / "curation" / "base.json").write_bytes(cm.json_bytes(
        {"snapshot": "0" * 64, "units": "0" * 64, "graph": None}))


def _damaged_units(path: Path) -> None:
    file, = (path / "units").glob(f"*/units-{serving(path).units[:16]}.json")
    file.write_bytes(b"{}")


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("damage", [_no_units, _damaged_state, _base_alone, _damaged_units])
def test_a_store_that_is_not_whole_is_refused_as_by_the_other_tools(damage, name, path, valid):
    damage(path)
    before = but_the_log(tree(path))
    refused = []
    for call in (lambda t, p: t.define("Blanketing"), CALLS[name]):
        with pytest.raises(ToolError) as e:
            call(Tools(path, acl=True, caller=ANN), valid["add_alias"])
        refused.append((type(e.value), str(e.value), last(path)["error"], last(path)["units"]))
    assert refused[0] == refused[1]
    assert but_the_log(tree(path)) == before


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("who", [ANN, STEWARD])
@pytest.mark.parametrize("file", ["gaps.jsonl", "decisions.jsonl", "a proposal"])
def test_a_damaged_file_of_curation_gives_fixed_words_and_the_log_says_why(
        file, who, name, path, valid):
    """Also to a steward, whose name an agent may run under."""
    add_reported(path, BOB, f"{MARK}?", [], NOW)
    propose(path, caller_of(path, BOB), tp.by(valid["add_unit"], BOB))
    broken = next((path / "curation" / "proposals").glob("*.json")) if file == "a proposal" \
        else path / "curation" / file
    broken.write_bytes(b"secret\n")
    before = but_the_log(tree(path))
    with pytest.raises(ToolError) as e:
        CALLS[name](Tools(path, acl=True, caller=who), valid["add_alias"])
    assert str(e.value) in (cg.REFUSED, cp.REFUSED)
    why = last(path)["error"]
    assert broken.name in why and "secret" not in why and MARK not in why
    now = but_the_log(tree(path))
    assert {n: h for n, h in now.items() if not n.endswith(".lock")} == {
        n: h for n, h in before.items() if not n.endswith(".lock")}


@pytest.mark.parametrize("name", BOTH)
def test_an_ingest_during_the_call_is_refused(name, path, valid, monkeypatch):
    real = cg_agent.open_items

    def then_ingest(*args):
        out = real(*args)
        ta._ingest(path)
        return out

    monkeypatch.setattr(cg_agent, "open_items", then_ingest)
    with pytest.raises(AccessDenied) as e:
        CALLS[name](Tools(path, acl=True, caller=ANN), valid["add_alias"])
    assert e.value.code == "F2"
    assert cg._records(path) == [] and not list((path / "curation").glob("proposals/*"))


def test_neither_tool_needs_an_embedding_model(path, valid, monkeypatch):
    """They search nothing, also where the unit index of the corpus fuses dense vectors."""
    def no_model(*args, **kwargs):
        raise AssertionError("a model is loaded")

    monkeypatch.setattr(tools, "make_embedding_cache", no_model)
    for made in (EmbeddingCache, DenseIndex):
        monkeypatch.setattr(made, "__init__", no_model)
    monkeypatch.setenv(units_index.TUNING_ENV, str(COMMITTED_TUNING))
    monkeypatch.setattr(units_index, "pinned_tuning", lambda *args, **kwargs: {})   # it is pinned
    with pytest.raises(AssertionError, match="a model is loaded"):      # `define` needs it here
        Tools(path, acl=True, caller=ANN).define("Blanketing")
    report(path, ANN)
    assert last(path)["units"] == serving(path).units
    offer(path, ANN, valid["add_alias"])
    assert last(path)["units"] == serving(path).units
    with pytest.raises(ToolError, match="there is no unit x"):
        offer(path, ANN, valid["add_alias"], target={"unit_id": "x"})


def test_a_refused_call_makes_no_directory(audited_stores, tmp_path, valid):
    """A store without `curation/` stays one, but for a call that writes."""
    path = cf.scratch_copy(audited_stores("gov").path, tmp_path / "gov")
    sync(path)
    assert not (path / "curation").exists()
    for call in (lambda: report(path, ANN, " "), lambda: report(path, ANN, "a" * 4001),
                 lambda: report(path, ANN, "Why?", [5]),
                 lambda: offer(path, ANN, valid["add_alias"], target={"unit_id": "x"}),
                 lambda: offer(path, ANN, valid["add_alias"], evidence=[])):
        with pytest.raises(ToolError):
            call()
        assert not (path / "curation").exists()
    report(path, ANN)
    assert gaps_path(path).exists()


def broken_config(tmp_path: Path, monkeypatch, content: bytes | None) -> Path:
    """`config/curation.json` with this content; None: there is none."""
    file, real = tmp_path / "curation.json", cc.curation_config
    if content is not None:
        file.write_bytes(content)
    monkeypatch.setattr(cc, "CONFIG_PATH", file)
    monkeypatch.setattr(cc, "curation_config", lambda path=file: real(path))
    return file


def _config(**changes) -> bytes:
    return json.dumps(cc.curation_config().model_dump() | {
        "report_gap": True, "kb_propose": True} | changes).encode()


FAULTY = {      # what is in the file, and what the line says of it
    "empty": (lambda: b"", "Invalid JSON: "),
    "truncated": (lambda: _config()[:-20], "Invalid JSON: "),
    "no text": (lambda: b"\xff\xfe", "Invalid JSON: "),
    "a list": (lambda: b"[]", "Input should be an object"),
    "an unknown key": (lambda: _config(approve=True), "approve: Extra inputs are not permitted"),
    "a key of two lines": (lambda: _config(**{"a\nerror: \x1b[2J": 1}),
                           "a\\nerror: \\x1b[2J: Extra inputs are not permitted"),
    "a long key": (lambda: _config(**{"k" * 5000: 1}), "k" * 100),
    "a wrong type": (lambda: _config(max_text="many"), "max_text: Input should be a valid integer"),
    "a limit of none": (lambda: _config(max_open_per_caller=0), "max_open_per_caller: "),
    "a switch that is a text": (lambda: _config(kb_propose="perhaps"), "kb_propose: "),
    "a golden file that is a number": (lambda: _config(golden={"gov": 5}),
                                       "golden.gov: Input should be a valid string"),
    "a key that lacks": (lambda: b"{}", "report_gap: Field required"),
}


@pytest.fixture
def no_stdio(monkeypatch):
    """`serve` returns once its server is made; what it serves is in the list."""
    from mcp.server import MCPServer

    served: list = []
    monkeypatch.setattr(MCPServer, "run", lambda self, transport: served.append(self))
    return served


@pytest.mark.parametrize("fault", FAULTY)
def test_a_damaged_config_turns_both_tools_off_and_the_server_starts(
        fault, gov_store, tmp_path, monkeypatch, capsys, no_stdio):
    """Ruling 35: reading does not depend on it. One line on stderr says what is wrong."""
    make, says = FAULTY[fault]
    broken_config(tmp_path, monkeypatch, make())
    assert mcp_server.serve(gov_store.path, ANN) == 0
    out, err = capsys.readouterr()
    assert out == "" and err.endswith("\n") and err[:-1].isprintable() and len(err) < 600
    assert str(cc.CONFIG_PATH) in err and says in err and "Traceback" not in err
    assert "report_gap and kb_propose are off" in err
    server, = no_stdio
    assert hashlib.sha256(json.dumps(
        {"tools": listing(server), "instructions": server.instructions}, sort_keys=True,
        ensure_ascii=False).encode()).hexdigest() == DEFAULT_SERVER


def test_a_config_that_is_a_directory_is_damaged_too(gov_store, tmp_path, monkeypatch, capsys,
                                                     no_stdio):
    broken_config(tmp_path, monkeypatch, None).mkdir()
    assert mcp_server.serve(gov_store.path, ANN) == 0
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "Is a directory" in err and str(cc.CONFIG_PATH) in err


def test_without_a_config_the_server_is_as_before_and_says_nothing(
        gov_store, tmp_path, monkeypatch, capsys, no_stdio):
    broken_config(tmp_path, monkeypatch, None)
    assert mcp_server.serve(gov_store.path, ANN) == 0
    assert capsys.readouterr() == ("", "")
    server, = no_stdio
    assert hashlib.sha256(json.dumps(
        {"tools": listing(server), "instructions": server.instructions}, sort_keys=True,
        ensure_ascii=False).encode()).hexdigest() == DEFAULT_SERVER


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("content", [None, b"{", b'{"max_text": 1}'])
def test_a_config_that_breaks_while_serving_gives_a_refusal(
        content, name, path, valid, tmp_path, monkeypatch):
    """At each time that a call reads it: nothing is written, and the log says why."""
    file = broken_config(tmp_path, monkeypatch, _config())
    good, reads, last_good = file.read_bytes(), 0, 0
    read = cc.curation_config

    def breaks(*args):
        nonlocal reads
        reads += 1
        if reads > last_good:
            file.unlink(missing_ok=True)
            if content is not None:
                file.write_bytes(content)
        return read(*args)

    for module in (cc, cg):
        monkeypatch.setattr(module, "curation_config", breaks)
    before = but_the_log(tree(path))
    refused = 0
    while True:
        file.write_bytes(good)
        reads = 0
        try:
            CALLS[name](Tools(path, acl=True, caller=ANN), valid["add_alias"])
        except ToolError as e:
            assert str(e) in (cg_agent.NO_CONFIG, cp.REFUSED)
            assert last(path)["error"].startswith("refused: ") and last(path)["results"] == []
            now = but_the_log(tree(path))
            assert {n: h for n, h in now.items() if not n.endswith(".lock")} == {
                n: h for n, h in before.items() if not n.endswith(".lock")}
            refused += 1
            last_good += 1
            continue
        break
    assert refused == last_good >= 2


def test_a_steward_decides_on_it_and_not_the_agent(path, valid, on, capsys):
    """The whole way: an agent proposes, the steward it runs for decides at the command line."""
    pid = offer(path, STEWARD, valid["add_alias"])
    code, _, err = tp.curate(capsys, path, "approve", pid, "--as", STEWARD, "--note", "x")
    assert code == 2 and "your own proposal" in err     # the agent's name is the person's
    pid = offer(path, ANN, valid["add_unit"])
    code, out, _ = tp.curate(capsys, path, "approve", pid, "--as", STEWARD, "--note", "x")
    assert code == 0 and pid in out
    assert cli.main(["curate", "list", "--store", str(path), "--status", "approved"]) == 0
    assert pid[:12] in capsys.readouterr().out
