"""The four graph tools over MCP (Phase 5 spec §3 constraint 7, §6, §11; Task 4; criterion D1 for
the graph): `adr mcp` started as a subprocess and driven with `adr_store.mcp_client.McpTools` on
the gov graph store (`graph_fixtures.make_gov_graph_store`, its ACL re-synced with the real clock,
which the servers read). `tools/list` has the graph tools with input and output schemas and a
handle naming the graph (the D1 test serves every tool with `--all-layers` under a written
`--layers` file, so it holds whatever `config/graph/layers.json` says; the layer tests check
what each switch serves); fixed calls equal the Python API's results; a handle replay is
identical; a handle saved before Phase 5 is refused by the graph tools only.
The servers run with `HF_HUB_OFFLINE=1` on a lexical-only index: no model is loaded."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from adr_store import acl, mcp_server, tools  # noqa: E402
from adr_store import tools_graph as tg  # noqa: E402
from adr_store.graph.model import node_id  # noqa: E402
from adr_store.graph.overlay import read_graph_head  # noqa: E402
from adr_store.mcp_client import McpTools  # noqa: E402
from tests.store.graph_fixtures import make_gov_graph_store  # noqa: E402

REPO = Path(__file__).parents[1]
ENV = {"HF_HUB_OFFLINE": "1"}
CALLER = "user:acme-0"
FR1, FR2 = node_id("fr_document", "2025-20001"), node_id("fr_document", "2025-20002")


@pytest.fixture(scope="module")
def gov_store(tmp_path_factory):
    s = make_gov_graph_store(tmp_path_factory.mktemp("mcp-graph") / "gov")
    config = s.path.parent / f"{s.path.name}-acl"
    acl.sync(s.path, config / "directory.json", config / "policy.json", clock=acl.utc_now)
    return s


@pytest.fixture
def servers(tmp_path):
    made = []

    def start(store, caller=CALLER, **kw):
        made.append(McpTools(store.path, caller, cwd=REPO, env=ENV,
                             emb_cache=tmp_path / "emb", **kw))
        return made[-1]

    yield start
    for m in made:
        m.close()


def py(store, caller=CALLER) -> tools.Tools:
    return tools.Tools(store.path, acl=True, caller=caller)


def outcome(fn, args, kwargs):
    try:
        return fn(*args, **kwargs)
    except tools.ToolError as e:
        return type(e).__name__, str(e)


FIXED = [
    ("graph_find", ("Coast Guard",), {}),
    ("graph_find", ("§117.40(a)",), {"include_superseded": True}),
    ("graph_find", ("2025-20002",), {}),                               # hidden: no node
    ("graph_neighbors", (FR1,), {}),
    ("graph_neighbors", (FR1,), {"predicates": ["issued_by"], "direction": "both"}),
    ("graph_neighbors", (FR2,), {}),                                   # hidden: one message
    ("graph_paths", (FR1, ["in_docket", "^in_docket"]), {}),
    ("graph_paths", (FR1, ["amends_part", "^amends_part", "in_docket", "^in_docket"]),
     {"end": FR1, "max_hops": 3}),
    ("graph_neighbors", (FR1,), {"limit": 1}),
    ("graph_neighbors", (FR1,), {"limit": 2, "cursor": "1"}),           # a cursor of limit 1
    ("graph_paths", (FR1, ["amends_part", "^amends_part", "in_docket", "^in_docket"]),
     {"end": FR1, "max_hops": 3, "limit": 1}),
    ("graph_find", ("Coast Guard",), {"limit": 1}),
    ("related", (FR1,), {"k": 5}),
    ("related", (), {"text": "Smith River", "k": 3}),
]


@pytest.mark.parametrize("layer_off", [None, "graph_tools", "tree"])
def test_mcp_serves_the_four_graph_tools_with_handles(gov_store, servers, tmp_path,
                                                      layer_off):               # D1
    # every tool the server can serve, whatever a layers.json turns off (as FR5 made the table
    # and unit suites): a layer the Phase 5 verdicts drop must not turn this suite red
    layers = tmp_path / "layers.json"
    layers.write_text(json.dumps({n: "off" if n == layer_off else "on"
                                  for n in mcp_server.LAYER_NAMES}), encoding="utf-8")
    m = servers(gov_store, layers=layers, all_layers=True)
    listed = {t.name: t for t in m.list_tools().tools}
    assert set(listed) == set(mcp_server.TOOL_NAMES)
    assert set(mcp_server.GRAPH_TOOLS) <= set(listed)
    for name in mcp_server.GRAPH_TOOLS:
        t = listed[name]
        ins, outs = t.input_schema, t.output_schema
        assert ins["additionalProperties"] is False and "handle" in ins["properties"]
        assert {"as_of", "include_superseded", "known_at"} <= set(ins["properties"])
        fields = {f.name for f in dataclasses.fields(mcp_server.RESULTS[name])}
        assert set(outs["properties"]) == fields and set(outs["required"]) == fields
        assert outs == mcp_server.OUTPUTS[name].model_json_schema() | {
            k: v for k, v in outs.items() if k == "$defs"}
        assert "graph" in outs["properties"] and "graph" in outs["$defs"]["Handle"]["properties"]
        a = t.annotations
        assert (a.read_only_hint, a.idempotent_hint, a.open_world_hint) == (True, True, False)
    assert listed["related"].input_schema["properties"]["k"]["maximum"] == tg.RELATED_MAX
    assert listed["graph_paths"].input_schema["properties"]["max_hops"]["maximum"] == tg.MAX_HOPS
    for name, top in (("graph_find", tg.FIND_LIMIT), ("graph_neighbors", tg.NEIGHBOR_PAGE),
                      ("graph_paths", tg.PATH_PAGE)):
        limit = listed[name].input_schema["properties"]["limit"]
        assert (limit["minimum"], limit["maximum"], limit["default"]) == (1, top, top)
        assert "limit" in limit["description"] and "limit" in listed[name].description
        assert "first line" in listed[name].description       # the header comes first
    # what each description promises of the text: the header first, then one line a row
    promises = {"graph_find": ("first line", "whether more matched", "one node a line",
                               "match type", "first evidence"),
                "graph_neighbors": ("first line", "next_cursor", "one line per edge",
                                    "first evidence", "(ev [start:end])", "(rec)"),
                "graph_paths": ("first line", "next_cursor", "one line per hop", "path.hop",
                                "first evidence", "(ev)")}
    for name, said in promises.items():
        desc = " ".join(listed[name].description.split())
        assert all(x in desc for x in said), name
    p = py(gov_store)
    for name, args, kwargs in FIXED:
        assert outcome(getattr(m, name), args, kwargs) == outcome(
            getattr(p, name), args, kwargs), (name, args)
    first = m.graph_neighbors(FR1)
    assert first.handle["graph"] == read_graph_head(gov_store.path) == first.graph
    assert m.graph_neighbors(FR1, handle=first.handle) == first
    assert m.related(FR1, k=5, handle=first.handle) == p.related(FR1, k=5, handle=first.handle)
    old = {k: v for k, v in first.handle.items() if k != "graph"}
    with pytest.raises(tools.ToolError) as e:
        m.graph_find("Coast Guard", handle=old)
    assert str(e.value) == tg.NO_HANDLE_GRAPH
    assert m.search("drawbridge", handle=old).handle == {**old, "graph": None}
    text = "".join(c.text for c in m.call("graph_neighbors", {"node": FR1}).content
                   if c.type == "text")
    assert "issued_by" in text and "handle:" in text
    # the schema refuses what the method would
    for name, arguments in (("related", {"node": FR1, "k": tg.RELATED_MAX + 1}),
                            ("graph_paths", {"start": FR1, "predicates": ["cites"],
                                             "max_hops": tg.MAX_HOPS + 1}),
                            ("graph_neighbors", {"node": FR1, "direction": "up"}),
                            ("graph_neighbors", {"node": FR1, "limit": tg.NEIGHBOR_PAGE + 1}),
                            ("graph_paths", {"start": FR1, "predicates": ["cites"],
                                             "limit": 0}),
                            ("graph_find", {"text": "x", "limit": tg.FIND_LIMIT + 1}),
                            ("graph_find", {"text": "x", "caller": "user:auditor"})):
        assert m.call(name, arguments).is_error


def test_layers_select_the_graph_tools():
    on = {k: "on" for k in mcp_server.LAYER_NAMES}
    core = set(mcp_server.TOOL_NAMES) - set(mcp_server.GRAPH_TOOLS)
    assert set(mcp_server.served_tools(on)) == set(mcp_server.TOOL_NAMES)
    assert set(mcp_server.served_tools({**on, "graph_tools": "off"})) == core
    assert set(mcp_server.served_tools({**on, "ppr": "not_measured"})) == \
        set(mcp_server.TOOL_NAMES) - {"related"}
    assert set(mcp_server.served_tools({**on, "graph_tools": "off"}, all_layers=True)) == \
        set(mcp_server.TOOL_NAMES)
    # the shipped switches are the recorded verdicts (§16.2): only a kept layer is on, and
    # `adr mcp` serves no graph tool of a dropped one
    shipped = json.loads(mcp_server.LAYERS_PATH.read_text(encoding="utf-8"))
    recorded = json.loads((REPO / "results" / "phase5" / "verdicts.json").read_text(
        encoding="utf-8"))
    assert shipped == {k: {"kept": "on", "dropped": "off"}.get(v["verdict"], "not_measured")
                       for k, v in recorded.items()}
    assert set(shipped.values()) == {"off"}
    assert set(mcp_server.served_tools(shipped)) == core - set(mcp_server.TREE_TOOLS)
    with pytest.raises(ValueError):
        mcp_server.check_layers({**on, "ppr": "maybe"})
    with pytest.raises(ValueError):
        mcp_server.check_layers({k: v for k, v in on.items() if k != "tree"})


def test_layers_off_hides_tools_from_mcp(gov_store, servers, tmp_path):
    layers = tmp_path / "layers.json"
    base = {"graph_tools": "on", "ppr": "on", "communities": "on", "tree": "on", "pages": "on"}
    layers.write_text(json.dumps({**base, "graph_tools": "off"}), encoding="utf-8")
    listed = {t.name for t in servers(gov_store, layers=layers).list_tools().tools}
    assert listed == set(mcp_server.TOOL_NAMES) - set(mcp_server.GRAPH_TOOLS)
    listed = {t.name for t in servers(gov_store, layers=layers,
                                      all_layers=True).list_tools().tools}
    assert listed == set(mcp_server.TOOL_NAMES)
    layers.write_text(json.dumps({**base, "ppr": "off"}), encoding="utf-8")
    listed = {t.name for t in servers(gov_store, layers=layers).list_tools().tools}
    assert listed == set(mcp_server.TOOL_NAMES) - {"related"}
