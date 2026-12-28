"""The text renderings of `adr mcp` (`mcp_server.render`) for the tools before Phase 5's graph
tools: the 13 earlier tools and `browse` render byte for byte as they did at a966f14, the base
of the compact graph rendering (their `_tail`: `next_cursor`, then the handle). Results are
built here, with no store, so the pin depends on the renderer alone."""

from __future__ import annotations

import hashlib

from adr_store import mcp_server, tools
from adr_store.dedup import Alternate

SNAP = "a" * 64
HANDLE = {"snapshot": SNAP, "units": "b" * 64, "graph": None}
FILTERS = {"include_superseded": False, "as_of": None, "status": None, "jurisdiction": None,
           "max_tier": None}
LONG = "a heading path that runs on " * 8


def earlier_results() -> dict[str, list]:
    """Two results per tool (the second with `next_cursor` where the tool pages, or another
    branch of its rendering)."""
    hit = tools.Hit(1, "c" * 16, "d" * 64, 10, 250, LONG, 0.912345, SNAP,
                    alternates=[Alternate("e" * 16, "f" * 64, "exact", 1.0)])
    match = tools.GrepMatch("d" * 64, 5, 9, 3, "Smith", "the Smith River drawbridge\n" * 9, SNAP)
    th = tools.ToolHit(1, "t" * 16, "open_bridge", "Opens a bridge. " * 12, "mcp", "mcp://x",
                       0.5, SNAP)
    sense = tools.Sense("u1", "drawbridge", {"kind": "part", "ref": "33 CFR 117"},
                        "A bridge that opens. " * 15, "d" * 64, 0, 40)
    card = tools.RuleCard("u2", "33 CFR 117.5", "abc123", "d" * 64, "must", "Open on signal.",
                          3, 19, None, [], [{"relation": "cites", "ref": "33 CFR 117.1",
                                             "start": 0, "end": 5, "text": "Purpose. " * 30}])
    return {
        "search": [
            tools.SearchResult("drawbridge", 10, SNAP, "p2-default", False, "fp", 0.5,
                               hits=[hit], handle=HANDLE),
            tools.SearchResult("drawbridge", 1, SNAP, "p2-default", True, "fp", None,
                               hits=[hit], cursor="1", next_cursor="2", handle=HANDLE)],
        "read": [tools.ReadResult(SNAP, "d" * 64, "file://x", None, 0, 12, "0" * 64, None, None,
                                  "Opening text", handle=HANDLE)],
        "grep": [
            tools.GrepResult("Smith", False, None, 100, SNAP, False, matches=[match],
                             handle=HANDLE),
            tools.GrepResult("Smith", True, "d" * 64, 1, SNAP, True, matches=[match],
                             next_cursor=f"{'d' * 64}:9", handle=HANDLE)],
        "search_tools": [tools.SearchToolsResult("open", 5, SNAP, "fp", True, 2, None,
                                                 hits=[th], handle=HANDLE)],
        "load_tool": [tools.LoadToolResult("t" * 16, {"name": "open_bridge", "description": "d",
                                                      "inputSchema": {"type": "object"}},
                                           "mcp", "mcp://x", "1", None, "MIT", 12, SNAP,
                                           handle=HANDLE)],
        "describe_tables": [tools.DescribeResult(SNAP, "b" * 64, {"tables": ["bridges"]},
                                                 handle=HANDLE)],
        "query_table": [
            tools.QueryResult("bridges", "count", {}, None, None, 50, 3, None, None, None, None,
                              False, [], SNAP, "b" * 64, None, FILTERS, 0, handle=HANDLE),
            tools.QueryResult("bridges", "lookup", {"name": "x"}, ["name"], None, 1, None, None,
                              [{"doc_id": "d" * 64, "row": {"name": "x"}, "prov": {}}], None,
                              "x", True, ["name__gte: never"], SNAP, "b" * 64, "o" * 64,
                              FILTERS, 2, handle=HANDLE)],
        "sql": [tools.SqlResult("5" * 64, ["a", "b"], [[1, "x"], [2, None]], True, SNAP,
                                "b" * 64, None, FILTERS, 0, handle=HANDLE)],
        "define": [
            tools.DefineResult("drawbridge", [sense], [], SNAP, "b" * 64, FILTERS,
                               handle=HANDLE),
            tools.DefineResult("drawbrige", [], ["drawbridge", "bridge"], SNAP, "b" * 64,
                               FILTERS, handle=HANDLE)],
        "rule_lookup": [tools.RuleLookupResult("open", None, [card], SNAP, "b" * 64, FILTERS, 1,
                                               True, handle=HANDLE)],
        "procedure_lookup": [
            tools.ProcedureLookupResult("open", None, "catalog",
                                        [{"rank": 1, "canonical_ref": "IRM 1", "title": "T",
                                          "unit_id": "u3", "when_to_use": "When. " * 40},
                                         {"rank": 2, "canonical_ref": "IRM 2", "title": "U",
                                          "unit_id": "u4", "when_to_use": None}],
                                        None, SNAP, "b" * 64, FILTERS, handle=HANDLE),
            tools.ProcedureLookupResult(None, "u3", "skill", None, "# Skill\n\nStep 1.\n", SNAP,
                                        "b" * 64, FILTERS, handle=HANDLE),
            tools.ProcedureLookupResult(None, "u3", "ir", None, {"steps": [1, 2]}, SNAP,
                                        "b" * 64, FILTERS, handle=HANDLE)],
        "unit_search": [tools.UnitSearchResult(
            "open", ["rule_card"], [{"rank": 1, "type": "rule_card", "canonical_ref": "R",
                                     "score": 0.25, "doc_id": "d" * 64, "start": 0, "end": 9,
                                     "text": "Rule text. " * 20}],
            SNAP, "b" * 64, FILTERS, handle=HANDLE)],
        "check_rules": [
            tools.CheckRulesResult("deny", [["33 CFR 117.5", "abc"]], {"33 CFR 117.5": "Open. "
                                                                       * 50, "x": None},
                                   ["117.5"], ["notice_received_at"], "2026-01-01T00:00:00",
                                   "deny", "c" * 64, SNAP, "b" * 64, handle=HANDLE),
            tools.CheckRulesResult("allow", [], {}, [], [], None, None, "c" * 64, SNAP,
                                   "b" * 64, handle=HANDLE)],
        "browse": [
            tools.BrowseResult("/", "root", "Root", 1, 2, "# Root\n- a/\n", [], None, None, SNAP,
                               "g" * 64, FILTERS, 2, handle=HANDLE),
            tools.BrowseResult("/a/x.md", "leaf", "X", 1, 1, "# X\n", [], "section:x",
                               {"doc_id": "d" * 64, "start": 0, "end": 5}, SNAP, "g" * 64,
                               FILTERS, 2, handle=HANDLE, text="Hello")],
    }


# the SHA-256 of every rendering above, joined by "\n\x00\n", as at a966f14
EARLIER_SHA256 = "e95634c38787e0597816f17492f54ec499c23ed38bbdc19bd165b1c3ef78007e"


def test_the_earlier_tools_render_byte_for_byte_as_before():
    results = earlier_results()
    assert set(results) == set(mcp_server.CORE_TOOLS) | set(mcp_server.TREE_TOOLS)
    text = "\n\x00\n".join(mcp_server.render(name, r) for name, rs in results.items()
                           for r in rs)
    assert "next_cursor: 2\nhandle: " in text                 # the tail: cursor, then handle
    assert hashlib.sha256(text.encode()).hexdigest() == EARLIER_SHA256
