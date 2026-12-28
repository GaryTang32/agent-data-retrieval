"""The fixed plan of each graph golden template, and K0 (Phase 5 spec §13.3, §16.1 K0).

A plan is a fixed sequence of typed tool calls (`plan_calls`), code and never a model, run
through `adr_store.tools.Tools` only: `graph_find`, `graph_neighbors` and `graph_paths` (the graph
package is not imported here, P18). A call's argument may name an earlier step: `"$k"` fans the
call out over the nodes step k returned, and `"@name"` over the values of the item's parameter
`name`. Paginated calls are followed to their last page. Each template's answer code
(`_ANSWERS`) then combines the steps' nodes and edges into answer keys (`graph.answer_key`):
intersections, and an FR document's `type`, `publication_date` and `effective_date` as its node
shows them (the node attrs the graph tools return, FR1); a provision keys to its section
(`answer_key`).

| Template | Calls |
|---|---|
| `amends_between` | find the part; its `amends_part` edges in (type, dates) |
| `cites_out`, `asof_cites` | find the section by heading; walk `has_unit`, `cites` |
| `cites_in` | find each provision of the section; their `cites` edges in |
| `exception_then_cites` | find the section; walk `has_unit`, `exception_of`; their `cites` out |
| `docket_predecessor` | find the document; walk `in_docket`, `^in_docket` (dates) |
| `waterway_sections` | find the document; its `names_waterway` edges out; theirs in (sections) |
| `agency_part` | find the agency and the part; their `issued_by` and `amends_part` edges in |
| `coauthored` | find both authors; their `authored_by` edges in |
| `author_venues` | find the author; walk `^authored_by`, `published_in` |
| `topics_both` | find both topics; walk `^in_topic`, `authored_by` from each |
| `citing_in_topic` | find the paper and the topic; `cites_paper` and `in_topic` edges in |
| `author_topic_papers` | find the author and the topic; `authored_by` and `in_topic` edges in |

The hops over FR document edges admit ended edges (`include_superseded`): an FR question is about
documents of any date, and a temporary rule's edges end with its envelope. An item with `as_of`
passes it to every call. K0 (`k0`) executes every item's plan and counts the items whose answer
equals `gold_ids` exactly; each miss is listed by item id with its reason and the ids missing and
extra. K0 shows the graph exposes the raw sources the gold was drawn from; both read them
through partly shared parsers (`golden.graph`'s docstring says which, §13.2). Its output
(`write_k0`) is local: committed results hold totals only.

`answerable` (FR1, the compact rendering; `adr-eval golden graph --answerable`, no model call)
runs the plans on what the G graph arm's agent is shown: every result cut as the agent reads it
(the server's rendering at `agent5.RESULT_CHARS`), only whole lines read (a graph_find node
line; a graph_neighbors or graph_paths row, which carries the other end's id, labels and
attrs; the header's next cursor). A paged call is read page after page through the cursor; when
a page is cut, the agent pays that call and reads the call again from the start at the largest
`limit` whose every page it reads whole (`fitting_limit`). The calls count against the agent's
caps (`within_caps`: `agent5.G_MAX_CALLS` - 1 replies of `agent5.MAX_TOOL_CALLS` calls, the last
reply giving the answer; `by_reply_cap`: the same at larger caps, measurement only). Without the
caps (`answerable_uncapped`) the count is an upper bound: any number of calls, and the page size
picked knowing every page.

`strata` (the user's stratification, Task 15, pre-registered before the test run): every test item
of a final graph golden set gets `within_caps` when `answerable`'s within-caps predicate holds for
it at `agent5.G_MAX_CALLS` (`is_within_caps`), else `cap_bound`; `write_strata` records them
locally (they name item ids) with the golden file's hash and the graph they were computed on, and
`load_strata` reads them back for the agent runs, which store each item's stratum in their rows.
The §16 K2 and L1 verdicts read every test item; the strata are reported beside them only.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from adr_eval.golden.graph import GraphItem, answer_key
from adr_store.store import StoreError
from adr_store.tools import AccessDenied, ToolError, Tools

__all__ = ["OUT_ROOT", "REPLY_CAPS", "STRATA", "StrataError", "answerable", "answerable_totals",
           "execute_plan", "fitting_limit", "is_within_caps", "k0", "load_strata", "plan_calls",
           "strata", "strata_path", "write_k0", "write_strata"]

OUT_ROOT = Path("runs")      # where `adr-eval golden graph --verify --plans` writes K0 (local)


def _find(text: str, *kinds: str) -> tuple[str, dict]:
    return "graph_find", {"text": text, "kinds": list(kinds)}


# an FR question asks about documents of any date, and a temporary rule's edges end with its
# envelope, so its hops admit ended edges (`include_superseded`)
_ANY_DATE = {"include_superseded": True}


def _hop(node: str, predicate: str, direction: str, **kw) -> tuple[str, dict]:
    return "graph_neighbors", {"node": node, "predicates": [predicate], "direction": direction,
                               **kw}


def _walk(start: str, *predicates: str, **kw) -> tuple[str, dict]:
    return "graph_paths", {"start": start, "predicates": list(predicates), **kw}


def plan_calls(item: GraphItem) -> list[tuple[str, dict]]:
    """The fixed typed tool calls of `item`'s template, with its parameters (module
    docstring)."""
    p, t = item.params, item.template
    if t == "amends_between":
        calls = [_find(p["part"], "cfr_part"), _hop("$0", "amends_part", "in", **_ANY_DATE)]
    elif t in ("cites_out", "asof_cites"):
        calls = [_find(p["heading"], "section"), _walk("$0", "has_unit", "cites")]
    elif t == "cites_in":
        calls = [_find("@refs", "provision"), _hop("$0", "cites", "in")]
    elif t == "exception_then_cites":
        calls = [_find(p["heading"], "section"), _walk("$0", "has_unit", "exception_of"),
                 _hop("$1", "cites", "out")]
    elif t == "docket_predecessor":
        calls = [_find(p["document"], "fr_document"),
                 _walk("$0", "in_docket", "^in_docket", **_ANY_DATE)]
    elif t == "waterway_sections":
        calls = [_find(p["document"], "fr_document"),
                 _hop("$0", "names_waterway", "out", **_ANY_DATE),
                 _hop("$1", "names_waterway", "in")]
    elif t == "agency_part":
        calls = [_find(p["agency"], "agency"), _hop("$0", "issued_by", "in", **_ANY_DATE),
                 _find(p["part"], "cfr_part"), _hop("$2", "amends_part", "in", **_ANY_DATE)]
    elif t == "coauthored":
        a, b = p["authors"]
        calls = [_find(a, "author"), _find(b, "author"), _hop("$0", "authored_by", "in"),
                 _hop("$1", "authored_by", "in")]
    elif t == "author_venues":
        calls = [_find(p["author"], "author"), _walk("$0", "^authored_by", "published_in")]
    elif t == "topics_both":
        a, b = p["topics"]
        calls = [_find(a, "topic"), _find(b, "topic"), _walk("$0", "^in_topic", "authored_by"),
                 _walk("$1", "^in_topic", "authored_by")]
    elif t == "citing_in_topic":
        calls = [_find(p["paper"], "paper"), _hop("$0", "cites_paper", "in"),
                 _find(p["topic"], "topic"), _hop("$2", "in_topic", "in")]
    elif t == "author_topic_papers":
        calls = [_find(p["author"], "author"), _find(p["topic"], "topic"),
                 _hop("$0", "authored_by", "in"), _hop("$1", "in_topic", "in")]
    else:
        raise ValueError(f"unknown template {t!r}")
    if item.as_of is not None:
        calls = [(name, {**kw, "as_of": item.as_of.isoformat()}) for name, kw in calls]
    return calls


# -- execution -------------------------------------------------------------------------------------

Hit = dict     # {"from": node id or None, "node": NodeOut, "edge": EdgeOut | dict | None}


def _node_ids(hits: list[Hit]) -> list[str]:
    return list(dict.fromkeys(h["node"].node_id for h in hits if "node" in h))


def _fan(value, steps: list[list[Hit]], item: GraphItem) -> list:
    if isinstance(value, str) and value.startswith("$"):
        return _node_ids(steps[int(value[1:])])
    if isinstance(value, str) and value.startswith("@"):
        return list(item.params[value[1:]])
    return [value]


def _pages(call, **kw) -> list:
    """Every page of a paged call at the default limit, through `next_cursor`."""
    out, cursor = [], None
    while True:
        out.append(call(**kw, cursor=cursor))
        cursor = out[-1].next_cursor
        if cursor is None:
            return out


def _run(tools: Tools, name: str, kw: dict, steps: list[list[Hit]], item: GraphItem,
         reader=None) -> tuple[list[Hit], list[int]]:
    """(the hits of one plan step, the tool calls of each call it fans out to: a call and its
    next pages). `reader`, when given, is what an agent reads (`answerable`): `reader(name,
    call, kw)` makes the calls an agent would (pages, a smaller limit) and returns them cut to
    what their renderings show, with how many calls they took."""
    kw = dict(kw)
    hits: list[Hit] = []
    chains: list[int] = []

    def pages(call, **kw2) -> list:
        if reader is None:
            got = _pages(call, **kw2)
            chains.append(len(got))
            return got
        got, calls = reader(name, call, kw2)
        chains.append(calls)
        return got

    if name == "graph_find":
        for text in _fan(kw.pop("text"), steps, item):
            if reader is None:
                res, calls = tools.graph_find(text, **kw), 1
            else:
                (res,), calls = reader(name, tools.graph_find, {"text": text, **kw})
            chains.append(calls)
            hits += [{"from": None, "node": n} for n in res.nodes]
    elif name == "graph_neighbors":
        for node in _fan(kw.pop("node"), steps, item):
            for res in pages(tools.graph_neighbors, node=node, **kw):
                others = {n.node_id: n for n in res.nodes}
                for e in res.edges:
                    other = e.dst if e.src == node else e.src
                    if other in others:
                        hits.append({"from": node, "node": others[other], "edge": e})
    elif name == "graph_paths":
        for start in _fan(kw.pop("start"), steps, item):
            for res in pages(tools.graph_paths, start=start, **kw):
                nodes = {n.node_id: n for n in res.nodes}
                for path in res.paths:
                    if path["nodes"][-1] in nodes:
                        hits.append({"from": start, "node": nodes[path["nodes"][-1]],
                                     "edge": path["edges"][-1]})
    else:
        raise ValueError(f"a plan calls graph_find, graph_neighbors or graph_paths, "
                         f"not {name!r}")
    return hits, chains


def _kind(hits: list[Hit], kind: str) -> dict[str, object]:
    return {h["node"].node_id: h["node"] for h in hits if "node" in h and h["node"].kind == kind}


def _key_of(node_id: str) -> str:
    return node_id.split(":", 1)[1]


def _sections(hits: list[Hit], kind: str = "provision") -> set[str]:
    return {answer_key("provision", n.labels[0]) for n in _kind(hits, kind).values()
            if n.labels}


def _day(value) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _published(n) -> date | None:
    return _day(n.attrs.get("publication_date"))


def _amends_between(item: GraphItem, s: list[list[Hit]]) -> set[str]:
    """FR documents of type Rule amending the part whose effective date, as their node shows
    it, is in the window (a Rule with no effective date took effect on no stated day)."""
    start, end = _day(item.params["start"]), _day(item.params["end"])
    out = set()
    for n in _kind(s[1], "fr_document").values():
        day = _day(n.attrs.get("effective_date"))
        if day is not None and start <= day <= end and n.attrs.get("type") == "Rule":
            out.add(answer_key("fr_document", _key_of(n.node_id)))
    return out


def _docket_predecessor(item: GraphItem, s: list[list[Hit]]) -> set[str]:
    mine = next((d for n in _kind(s[0], "fr_document").values()
                 if (d := _published(n)) is not None), None)
    out = set()
    for node_id, n in _kind(s[1], "fr_document").items():
        day = _published(n)
        if mine is not None and day is not None and day < mine:
            out.add(answer_key("fr_document", _key_of(node_id)))
    return out


def _agency_part(item: GraphItem, s: list[list[Hit]]) -> set[str]:
    issued, amending = _kind(s[1], "fr_document"), _kind(s[3], "fr_document")
    out = set()
    for node_id in set(issued) & set(amending):
        day = _published(issued[node_id])
        if day is not None and day.year == int(item.params["year"]):
            out.add(answer_key("fr_document", _key_of(node_id)))
    return out


def _papers(hits: list[Hit]) -> set[str]:
    return {answer_key("paper", _key_of(i)) for i in _kind(hits, "paper")}


def _labels(hits: list[Hit], kind: str, answer_type: str) -> set[str]:
    return {answer_key(answer_type, n.labels[0]) for n in _kind(hits, kind).values() if n.labels}


def _not_section(item: GraphItem, found: set[str]) -> set[str]:
    return found - {answer_key("provision", item.params["section"])}


_ANSWERS = {
    "amends_between": _amends_between,
    "cites_out": lambda item, s: _not_section(item, _sections(s[1])),
    "asof_cites": lambda item, s: _not_section(item, _sections(s[1])),
    "cites_in": lambda item, s: _not_section(item, _sections(s[1])),
    "exception_then_cites": lambda item, s: _sections(s[1]) | _sections(s[2]),
    "docket_predecessor": _docket_predecessor,
    "waterway_sections": lambda item, s: _sections(s[2], "section"),
    "agency_part": _agency_part,
    "coauthored": lambda item, s: _papers(s[2]) & _papers(s[3]),
    "author_venues": lambda item, s: _labels(s[1], "venue", "venue"),
    "topics_both": lambda item, s: {answer_key("author", n.labels[0]) for i, n in
                                    _kind(s[2], "author").items()
                                    if i in _kind(s[3], "author") and n.labels},
    "citing_in_topic": lambda item, s: _papers(s[1]) & _papers(s[3]),
    "author_topic_papers": lambda item, s: _papers(s[2]) & _papers(s[3]),
}


def execute_plan(tools: Tools, item: GraphItem) -> list[str]:
    """The answer keys `item`'s plan finds through `tools`, sorted. ToolError propagates."""
    steps: list[list[Hit]] = []
    for name, kw in plan_calls(item):
        steps.append(_run(tools, name, kw, steps, item)[0])
    return sorted(k for k in _ANSWERS[item.template](item, steps) if k)


# -- K0 ------------------------------------------------------------------------------------------


def k0(tools: Tools, items: list[GraphItem]) -> dict:
    """{n, exact, share, by_template: {template: {n, exact}}, misses: {item id: {reason,
    missing, extra}}}: every item's plan executed through `tools`; exact when its answer is
    `gold_ids`. A refusal (`ToolError`) or an error of the graph itself (a `StoreError`, such as
    `GraphError`) is a miss whose `error` names its kind, never a crash."""
    misses: dict[str, dict] = {}
    by_template: dict[str, dict] = {}
    for item in sorted(items, key=lambda i: i.item_id):
        t = by_template.setdefault(item.template, {"n": 0, "exact": 0})
        t["n"] += 1
        try:
            got = execute_plan(tools, item)
        except (ToolError, StoreError) as e:     # a refusal, or the graph's own error (GraphError)
            what = "tool error" if isinstance(e, ToolError) else "graph error"
            misses[item.item_id] = {"reason": f"{what}: {' '.join(str(e).split())}",
                                    "error": type(e).__name__,
                                    "missing": list(item.gold_ids), "extra": []}
            continue
        missing = sorted(set(item.gold_ids) - set(got))
        extra = sorted(set(got) - set(item.gold_ids))
        if not missing and not extra:
            t["exact"] += 1
            continue
        reason = ("plan misses gold ids and returns others" if missing and extra
                  else "plan misses gold ids" if missing else "plan returns ids outside the gold")
        misses[item.item_id] = {"reason": reason, "missing": missing, "extra": extra}
    n = len(items)
    exact = n - len(misses)
    return {"n": n, "exact": exact, "share": exact / n if n else 0.0,
            "by_template": dict(sorted(by_template.items())), "misses": misses}


# -- what the G graph arm can see (FR1, the compact rendering) ------------------------------------


def _lines(name: str, res) -> tuple[str, set[str]]:
    """(the text the G graph arm's agent reads of `res`: the server's rendering less its handle
    line, cut at `agent5.RESULT_CHARS` with the cut said; its whole lines)."""
    from adr_eval import agent5

    text = agent5._cut(agent5._render(name, res), name)
    return text, set(text.split("\n"))


def _labels_shown(n, shown: str):
    """`n` as a row shows it: its first label only when the row shows it whole (the id spells
    it, or the row's labels begin with it), its attrs (the row shows them all), no evidence of
    its own (a row shows the edge's)."""
    from dataclasses import replace

    key = n.node_id.split(":", 1)[1]
    first = n.labels[0] if n.labels else None
    whole = first is not None and (first == key or shown.startswith(" ".join(first.split())))
    return replace(n, labels=list(n.labels) if whole else [], evidence=[])


def _shown(name: str, res):
    """`res` cut to what the G graph arm's agent reads of it (`_lines`). graph_find: a node is
    kept when its line is whole in the text (its labels only when the first is shown whole).
    graph_neighbors, graph_paths: an edge is kept when its row is a whole line of the text, a
    path when every hop's row is, with the other end as the row shows it (`_labels_shown`);
    the next cursor when the header line, which comes first, says it."""
    from dataclasses import replace

    from adr_store.mcp_server import _cut, _node_line, _row, _row_labels

    text, lines = _lines(name, res)
    if name == "graph_find":
        kept = []
        for n, m in zip(res.nodes, res.match, strict=True):
            if f"{m} {_node_line(n)}" in lines:
                first = _cut(" | ".join(n.labels)) if n.labels else ""
                kept.append((n if n.labels and first.startswith(n.labels[0])
                             else replace(n, labels=[]), m))
        return replace(res, nodes=[n for n, _ in kept], match=[m for _, m in kept])
    header = text.split("\n", 1)[0]
    cursor = res.next_cursor if f"next_cursor: {res.next_cursor}" in header else None
    nodes = {n.node_id: n for n in res.nodes}
    first = int(res.cursor or 0) + 1
    if name == "graph_neighbors":
        center, edges, others = res.node.node_id, [], {}
        for k, e in enumerate(res.edges):
            other = e.dst if e.src == center else e.src
            n = nodes[other]
            if _row(f"{first + k}.", e.predicate, e.src == center, n, e) in lines:
                edges.append(e)
                others[other] = _labels_shown(n, _row_labels(n))
        return replace(res, edges=edges, nodes=[others[i] for i in sorted(others)],
                       next_cursor=cursor)
    paths, reached = [], {}
    for i, p in enumerate(res.paths):
        rows = [_row(f"{first + i}.{j + 1}", e["predicate"], e["src"] == p["nodes"][j],
                     nodes[p["nodes"][j + 1]], e) for j, e in enumerate(p["edges"])]
        if all(r in lines for r in rows):
            paths.append(p)
            for x in p["nodes"][1:]:
                reached[x] = _labels_shown(nodes[x], _row_labels(nodes[x]))
    return replace(res, paths=paths, nodes=[reached[i] for i in sorted(reached)],
                   next_cursor=cursor)


def _fits(name: str, res) -> bool:
    """Whether the agent reads all of `res` (its rendering is within the window)."""
    from adr_eval import agent5

    return len(agent5._render(name, res)) <= agent5.RESULT_CHARS


def _page_at(name: str, rows: list, first, offset: int, limit: int):
    """The page a call with `limit` at `offset` returns, made from the rows of every page at
    the default limit (`first`: one of them): its rows, the nodes it lists, its cursors."""
    from dataclasses import replace

    chunk = rows[offset:offset + limit]
    nxt = str(offset + limit) if offset + limit < len(rows) else None
    at = {"cursor": str(offset) if offset else None, "next_cursor": nxt, "limit": limit}
    if name == "graph_neighbors":
        center = first.node.node_id
        ids = {e.dst if e.src == center else e.src for e, _ in chunk}
        nodes = sorted({n.node_id: n for _, ns in chunk for n in ns if n.node_id in ids}.values(),
                       key=lambda n: n.node_id)
        return replace(first, edges=[e for e, _ in chunk], nodes=nodes, **at)
    ids = {first.start} | {x for p, _ in chunk for x in p["nodes"][1:]} if chunk else set()
    nodes = sorted({n.node_id: n for _, ns in chunk for n in ns if n.node_id in ids}.values(),
                   key=lambda n: n.node_id)
    return replace(first, paths=[p for p, _ in chunk], nodes=nodes, **at)


def fitting_limit(name: str, pages: list) -> int | None:
    """The page size an agent reading `pages` (every page of a paged call at the default
    limit) takes: None when every page is read whole; else the largest limit at which every
    page is (1 when none is)."""
    if all(_fits(name, p) for p in pages):
        return None
    key = "edges" if name == "graph_neighbors" else "paths"
    rows = [(r, p.nodes) for p in pages for r in getattr(p, key)]
    for limit in range(pages[0].limit - 1, 0, -1):
        if all(_fits(name, _page_at(name, rows, pages[0], off, limit))
               for off in range(0, max(len(rows), 1), limit)):
            return limit
    return 1


def _agent_reads(name: str, call, kw: dict) -> tuple[list, int]:
    """What an agent reads of a call, and the tool calls it takes (`answerable`): graph_find as
    it comes (one call); a paged call page after page through next_cursor at the default
    limit when every page is read whole, else (having seen a page cut: one call) again from
    the start at the largest limit whose every page is read whole (`fitting_limit`), page
    after page. Every page is cut to what its rendering shows (`_shown`)."""
    if name == "graph_find":
        return [_shown(name, call(**kw))], 1
    pages = _pages(call, **kw)
    limit = fitting_limit(name, pages)
    if limit is None:
        return [_shown(name, p) for p in pages], len(pages)
    again = _pages(call, **kw, limit=limit)
    return [_shown(name, pages[0])] + [_shown(name, p) for p in again], 1 + len(again)


def _rounds(steps: list[tuple[list[int], list[int]]], per_round: int) -> int:
    """The agent replies a plan's tool calls need: `steps` are (the steps it reads, the length
    of each call chain: a call and its next pages); a step's calls start in the reply after the
    steps it reads have ended, a next page in the reply after its page, and a reply runs at most
    `per_round` calls (greedy, earliest reply first)."""
    used: dict[int, int] = {}
    ends: list[int] = []
    for deps, chains in steps:
        ready = max((ends[d] for d in deps), default=0) + 1
        end = ready - 1
        for length in chains:
            r = ready - 1
            for _ in range(length):
                r += 1
                while used.get(r, 0) >= per_round:
                    r += 1
                used[r] = used.get(r, 0) + 1
            end = max(end, r)
        ends.append(end)
    return max(ends, default=0)


# the reply caps `answerable` gives within-caps answerability at (`by_reply_cap`): the agent's
# own (`agent5.G_MAX_CALLS`, 3) and larger ones, for deciding the cap; measurement only
REPLY_CAPS = (3, 4, 5, 6)


def answerable(tools: Tools, items: list[GraphItem]) -> dict:
    """How many items the G graph arm could answer from what its tool results show (FR1, the
    compact rendering). Each item's plan runs through `tools` as an agent would read it
    (`_agent_reads`: pages through next_cursor, a smaller limit when a page is cut; every
    result cut to what its rendering shows, `_shown`). `answerable_uncapped`: its answer is
    `gold_ids` exactly, with no bound on the calls (and the page size chosen knowing every
    page): an upper bound. `within_caps`: besides, its calls fit in `agent5.G_MAX_CALLS` - 1
    replies of `agent5.MAX_TOOL_CALLS` calls (the last reply gives the answer; `_rounds`).
    `by_reply_cap`: the same at each cap of `REPLY_CAPS` replies an item (measurement only),
    with the worst-case model calls an arm needs for the items at that cap (items × cap, as
    §15 sized 440 on 144 × 3). {n, within_caps, answerable_uncapped, by_template: {template:
    {n, within_caps, answerable_uncapped}}, by_reply_cap: {cap: {within_caps,
    worst_case_calls, by_template: {template: within_caps}}}, items: {item id:
    {answerable_uncapped, replies, tool_calls}}} (local: it names item ids). A tool error
    leaves the item unanswerable; an ACL denial (`AccessDenied`) is raised."""
    from adr_eval import agent5

    out: dict[str, dict] = {}
    template: dict[str, str] = {}
    for item in sorted(items, key=lambda i: i.item_id):
        steps: list[list[Hit]] = []
        sched: list[tuple[list[int], list[int]]] = []
        try:
            for name, kw in plan_calls(item):
                hits, chains = _run(tools, name, kw, steps, item, _agent_reads)
                steps.append(hits)
                deps = [int(v[1:]) for v in kw.values() if isinstance(v, str)
                        and v.startswith("$")]
                sched.append((deps, chains))
            got = sorted(k for k in _ANSWERS[item.template](item, steps) if k)
            ok = got == sorted(item.gold_ids)
        except AccessDenied:          # the caller's access, not the graph: never a miss
            raise
        except (ToolError, StoreError):
            ok = False
        template[item.item_id] = item.template
        out[item.item_id] = {"answerable_uncapped": ok,
                             "replies": _rounds(sched, agent5.MAX_TOOL_CALLS),
                             "tool_calls": sum(sum(c) for _, c in sched)}

    def within(cap: int, ids) -> int:
        return sum(is_within_caps(out[i], cap) for i in ids)

    groups: dict[str, list[str]] = {}
    for i, t in template.items():
        groups.setdefault(t, []).append(i)
    groups = dict(sorted(groups.items()))
    cap = agent5.G_MAX_CALLS
    return {"n": len(items), "within_caps": within(cap, out),
            "answerable_uncapped": sum(v["answerable_uncapped"] for v in out.values()),
            "by_template": {t: {"n": len(ids), "within_caps": within(cap, ids),
                                "answerable_uncapped": sum(out[i]["answerable_uncapped"]
                                                           for i in ids)}
                            for t, ids in groups.items()},
            "by_reply_cap": {str(c): {"within_caps": within(c, out),
                                      "worst_case_calls": len(items) * c,
                                      "by_template": {t: within(c, ids)
                                                      for t, ids in groups.items()}}
                             for c in REPLY_CAPS},
            "items": out}


def is_within_caps(entry: dict, cap: int | None = None) -> bool:
    """`answerable`'s within-caps predicate for one item's entry (`result["items"][id]`): its
    plan answers `gold_ids` exactly from what the agent is shown, and its calls fit in `cap` - 1
    replies (default `agent5.G_MAX_CALLS`; the last reply gives the answer)."""
    if cap is None:
        from adr_eval import agent5
        cap = agent5.G_MAX_CALLS
    return bool(entry["answerable_uncapped"]) and entry["replies"] <= cap - 1


STRATA = ("within_caps", "cap_bound")
STRATA_FORMAT = "graph-strata@1"


class StrataError(Exception):
    """A strata file that is missing, malformed or not for the golden set at hand."""


def strata(result: dict, cap: int | None = None) -> dict[str, str]:
    """item id -> `within_caps` or `cap_bound` (`is_within_caps` at `cap`) of an `answerable`
    result, sorted by id."""
    return {i: STRATA[0] if is_within_caps(e, cap) else STRATA[1]
            for i, e in sorted(result["items"].items())}


def strata_path(corpus: str, out_root: Path | None = None) -> Path:
    """`<out_root>/graph-strata/<corpus>-graph.json` (local: it names item ids)."""
    return Path(OUT_ROOT if out_root is None else out_root) / "graph-strata" / \
        f"{corpus}-graph.json"


def _sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_strata(corpus: str, items: list[GraphItem], result: dict, golden_file: Path, *,
                 graph: str | None, out_root: Path | None = None,
                 overwrite: bool = False) -> Path:
    """Pre-register the strata of `items` (the test items `result` was computed on) for
    `corpus`: {format, corpus, golden_sha256 (of `golden_file`), graph, g_max_calls,
    max_tool_calls, predicate, totals: {stratum: n}, by_template: {template: {stratum: n}},
    strata: {item id: stratum}}. Write-once: StrataError when the file exists (unless
    `overwrite`) or `result` is not over exactly `items`."""
    from adr_eval import agent5

    path = strata_path(corpus, out_root)
    if path.exists() and not overwrite:
        raise StrataError(f"{path} exists: strata are pre-registered once (pass --overwrite "
                          f"to replace them before any test run)")
    ids = sorted(i.item_id for i in items)
    if sorted(result["items"]) != ids:
        raise StrataError("the answerable result is not over exactly the items given")
    st = strata(result)
    template = {i.item_id: i.template for i in items}
    by_template: dict[str, dict[str, int]] = {}
    for i, s_ in st.items():
        b = by_template.setdefault(template[i], dict.fromkeys(STRATA, 0))
        b[s_] += 1
    data = {"format": STRATA_FORMAT, "corpus": corpus, "golden_sha256": _sha256(golden_file),
            "graph": graph, "g_max_calls": agent5.G_MAX_CALLS,
            "max_tool_calls": agent5.MAX_TOOL_CALLS,
            "predicate": "within_caps: answerable_uncapped and replies <= g_max_calls - 1 "
                         "(golden.graph_plans.is_within_caps); else cap_bound",
            "totals": {s_: sum(v == s_ for v in st.values()) for s_ in STRATA},
            "by_template": dict(sorted(by_template.items())), "strata": st}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, sort_keys=True, indent=1, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path


def load_strata(corpus: str, golden_file: Path, out_root: Path | None = None
                ) -> dict[str, str] | None:
    """The pre-registered strata of `corpus` (item id -> stratum), or None when none are
    registered. StrataError when the file is malformed or was computed on another version of
    `golden_file`."""
    path = strata_path(corpus, out_root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ok = (data.get("format") == STRATA_FORMAT and data.get("corpus") == corpus
              and isinstance(data.get("strata"), dict)
              and all(v in STRATA for v in data["strata"].values()))
    except (OSError, ValueError) as e:
        raise StrataError(f"{path}: not readable JSON") from e
    if not ok:
        raise StrataError(f"{path}: not a {STRATA_FORMAT} file for {corpus}")
    if data.get("golden_sha256") != _sha256(golden_file):
        raise StrataError(f"{path}: pre-registered on another version of {golden_file}")
    return dict(data["strata"])


def answerable_totals(result: dict) -> dict:
    """The totals of an `answerable` result, without item ids (what may be committed)."""
    return {k: result[k] for k in ("n", "within_caps", "answerable_uncapped", "by_template",
                                   "by_reply_cap")}


def write_k0(result: dict, corpus: str, out_root: Path | None = None) -> Path:
    """Write a K0 result (local output: it names item ids) to
    `<out_root>/graph-k0/<corpus>-graph.json`; the path."""
    path = Path(OUT_ROOT if out_root is None else out_root) / "graph-k0" / f"{corpus}-graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, sort_keys=True, indent=1, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path
