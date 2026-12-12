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
(`write_k0`) is local: committed results hold totals only. `answerable` (FR1) runs the plans on
what the G graph arm's agent is shown.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from adr_eval.golden.graph import GraphItem, answer_key
from adr_store.store import StoreError
from adr_store.tools import ToolError, Tools

__all__ = ["OUT_ROOT", "answerable", "execute_plan", "k0", "plan_calls", "write_k0"]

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


def _run(tools: Tools, name: str, kw: dict, steps: list[list[Hit]], item: GraphItem,
         seen=None) -> list[Hit]:
    """The hits of one plan step. `seen(name, inputs, result)`, when given, returns the
    result cut to what its rendering shows (`answerable`)."""
    kw = dict(kw)
    hits: list[Hit] = []

    def show(res, *inputs):
        return res if seen is None else seen(name, inputs, res)

    def pages(call, **kw2) -> list:
        out, cursor, prev = [], None, ()
        while True:
            res = show(call(**kw2, cursor=cursor), *prev)
            out.append(res)
            cursor, prev = res.next_cursor, (len(out),)
            if cursor is None:
                return out

    if name == "graph_find":
        for text in _fan(kw.pop("text"), steps, item):
            hits += [{"from": None, "node": n} for n in show(tools.graph_find(text, **kw)).nodes]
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
    return hits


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
    """FR documents of type Rule amending the part whose effective date (else publication
    date), as their node shows it, is in the window."""
    start, end = _day(item.params["start"]), _day(item.params["end"])
    out = set()
    for n in _kind(s[1], "fr_document").values():
        day = _day(n.attrs.get("effective_date")) or _published(n)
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
        steps.append(_run(tools, name, kw, steps, item))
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


# -- what the G graph arm can see (FR1) ----------------------------------------------------------


def _shown_node(n, text: str):
    """`n` if its rendered line is in `text` (its labels only when the first is shown whole),
    else None."""
    from dataclasses import replace

    from adr_store.mcp_server import _cut, _node_line

    if _node_line(n) not in text:
        return None
    first = _cut(" | ".join(n.labels)) if n.labels else ""
    return n if n.labels and first.startswith(n.labels[0]) else replace(n, labels=[])


def _shown(name: str, res):
    """`res` cut to what the G graph arm's agent reads of it: the server's rendering less its
    handle line, cut at `agent5.RESULT_CHARS` (`agent5._render`, `agent5._cut`). A node, edge or
    path is kept only when its whole line is in that text; a next page only when its cursor is."""
    from dataclasses import replace

    from adr_eval import agent5
    from adr_store.mcp_server import _edge_line

    text = agent5._cut(agent5._render(name, res))
    if name == "graph_find":
        kept = [(n2, m) for n, m in zip(res.nodes, res.match, strict=True)
                if (n2 := _shown_node(n, text)) is not None]
        return replace(res, nodes=[n for n, _ in kept], match=[m for _, m in kept])
    nodes = [n2 for n in res.nodes if (n2 := _shown_node(n, text)) is not None]
    cursor = res.next_cursor if f"next_cursor: {res.next_cursor}" in text else None
    if name == "graph_neighbors":
        return replace(res, nodes=nodes, next_cursor=cursor,
                       edges=[e for e in res.edges if _edge_line(e) in text])
    paths = [p for p in res.paths if " -> ".join(p["nodes"]) in text
             and all(f"  {_edge_line(e)}" in text for e in p["edges"])]
    return replace(res, nodes=nodes, paths=paths, next_cursor=cursor)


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


def answerable(tools: Tools, items: list[GraphItem]) -> dict:
    """FR1: how many items the G graph arm could answer from what its tool results show. Each
    item's plan runs through `tools` with every result cut to what its rendering shows the agent
    (`_shown`: the plan reads only nodes, edges and next pages whose lines are in the text), and
    is answerable when its answer is `gold_ids` exactly; `within_caps` when, besides, its calls
    fit in `agent5.G_MAX_CALLS` - 1 replies of `agent5.MAX_TOOL_CALLS` calls (the last reply
    gives the answer; `_rounds`). {n, answerable, within_caps, by_template: {template: {n,
    answerable, within_caps}}, items: {item id: {answerable, replies, tool_calls}}} (local: it
    names item ids). A tool error leaves the item unanswerable."""
    from adr_eval import agent5

    out: dict[str, dict] = {}
    by_template: dict[str, dict] = {}
    for item in sorted(items, key=lambda i: i.item_id):
        t = by_template.setdefault(item.template, {"n": 0, "answerable": 0, "within_caps": 0})
        t["n"] += 1
        steps: list[list[Hit]] = []
        sched: list[tuple[list[int], list[int]]] = []
        try:
            for name, kw in plan_calls(item):
                chains: list[int] = []

                def seen(name, inputs, res, chains=chains):
                    if inputs:
                        chains[-1] += 1
                    else:
                        chains.append(1)
                    return _shown(name, res)

                steps.append(_run(tools, name, kw, steps, item, seen))
                deps = [int(v[1:]) for v in kw.values() if isinstance(v, str)
                        and v.startswith("$")]
                sched.append((deps, chains))
            got = sorted(k for k in _ANSWERS[item.template](item, steps) if k)
            ok = got == sorted(item.gold_ids)
        except (ToolError, StoreError) as e:
            ok, got = False, [f"tool error: {type(e).__name__}"]
        replies = _rounds(sched, agent5.MAX_TOOL_CALLS)
        fits = ok and replies <= agent5.G_MAX_CALLS - 1
        t["answerable"] += ok
        t["within_caps"] += fits
        out[item.item_id] = {"answerable": ok, "replies": replies,
                             "tool_calls": sum(sum(c) for _, c in sched)}
    return {"n": len(items), "answerable": sum(v["answerable"] for v in out.values()),
            "within_caps": sum(v["answerable"] and v["replies"] <= agent5.G_MAX_CALLS - 1
                               for v in out.values()),
            "by_template": dict(sorted(by_template.items())), "items": out}


def write_k0(result: dict, corpus: str, out_root: Path | None = None) -> Path:
    """Write a K0 result (local output: it names item ids) to
    `<out_root>/graph-k0/<corpus>-graph.json`; the path."""
    path = Path(OUT_ROOT if out_root is None else out_root) / "graph-k0" / f"{corpus}-graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, sort_keys=True, indent=1, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path
