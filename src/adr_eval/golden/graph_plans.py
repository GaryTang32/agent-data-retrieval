"""The fixed plan of each graph golden template, and K0 (Phase 5 spec §13.3, §16.1 K0).

A plan is a fixed sequence of typed tool calls (`plan_calls`), code and never a model, run
through `adr_store.tools.Tools` only: `graph_find`, `graph_neighbors`, `graph_paths` and `read`
(the graph package is not imported here, P18). A call's argument may name an earlier step: `"$k"`
fans the call out over the nodes step k returned (for `read`, over the first evidence document
of each), and `"@name"` over the values of the item's parameter `name`. Paginated calls are
followed to their last page. Each template's answer code (`_ANSWERS`) then combines the steps'
nodes and edges into answer keys (`graph.answer_key`): intersections, an edge's valid time, an FR
document's `type` and `publication_date` from its own text (the graph keeps neither), a
provision's section.

| Template | Calls |
|---|---|
| `amends_between` | find the part; its `amends_part` edges in; read each FR document (type) |
| `cites_out`, `asof_cites` | find the section by heading; walk `has_unit`, `cites` |
| `cites_in` | find each provision of the section; their `cites` edges in |
| `exception_then_cites` | find the section; walk `has_unit`, `exception_of`; their `cites` out |
| `docket_predecessor` | find the document; walk `in_docket`, `^in_docket`; read both ends |
| `waterway_sections` | find the document; walk `names_waterway`, `^names_waterway` |
| `agency_part` | find the agency and the part; their `issued_by` and `amends_part` edges in; read |
| `coauthored` | find both authors; their `authored_by` edges in |
| `author_venues` | find the author; walk `^authored_by`, `published_in` |
| `topics_both` | find both topics; walk `^in_topic`, `authored_by` from each |
| `citing_in_topic` | find the paper and the topic; `cites_paper` and `in_topic` edges in |
| `author_topic_papers` | find the author and the topic; `authored_by` and `in_topic` edges in |

An item with `as_of` passes it to every call. K0 (`k0`) executes every item's plan and counts
the items whose answer equals `gold_ids` exactly; each miss is listed by item id with its reason
and the ids missing and extra. K0 shows the graph exposes the raw sources the gold was drawn
from; both read the same sources through different code (§13.2). Its output (`write_k0`) is
local: committed results hold totals only.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from adr_eval.golden.graph import GraphItem, answer_key, section_key
from adr_store.tools import ToolError, Tools

__all__ = ["OUT_ROOT", "execute_plan", "k0", "plan_calls", "write_k0"]

OUT_ROOT = Path("runs")      # where `adr-eval golden graph --verify --plans` writes K0 (local)


def _find(text: str, *kinds: str) -> tuple[str, dict]:
    return "graph_find", {"text": text, "kinds": list(kinds)}


def _hop(node: str, predicate: str, direction: str) -> tuple[str, dict]:
    return "graph_neighbors", {"node": node, "predicates": [predicate], "direction": direction}


def _walk(start: str, *predicates: str) -> tuple[str, dict]:
    return "graph_paths", {"start": start, "predicates": list(predicates)}


def _read(ref: str) -> tuple[str, dict]:
    return "read", {"doc_id": ref}


def plan_calls(item: GraphItem) -> list[tuple[str, dict]]:
    """The fixed typed tool calls of `item`'s template, with its parameters (module
    docstring)."""
    p, t = item.params, item.template
    if t == "amends_between":
        calls = [_find(p["part"], "cfr_part"), _hop("$0", "amends_part", "in"), _read("$1")]
    elif t in ("cites_out", "asof_cites"):
        calls = [_find(p["heading"], "section"), _walk("$0", "has_unit", "cites")]
    elif t == "cites_in":
        calls = [_find("@refs", "provision"), _hop("$0", "cites", "in")]
    elif t == "exception_then_cites":
        calls = [_find(p["heading"], "section"), _walk("$0", "has_unit", "exception_of"),
                 _hop("$1", "cites", "out")]
    elif t == "docket_predecessor":
        calls = [_find(p["document"], "fr_document"), _walk("$0", "in_docket", "^in_docket"),
                 _read("$0"), _read("$1")]
    elif t == "waterway_sections":
        calls = [_find(p["document"], "fr_document"),
                 _walk("$0", "names_waterway", "^names_waterway")]
    elif t == "agency_part":
        calls = [_find(p["agency"], "agency"), _hop("$0", "issued_by", "in"),
                 _find(p["part"], "cfr_part"), _hop("$2", "amends_part", "in"), _read("$1")]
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
#                or, for read, {"from": node id, "text": str}


def _pages(call, **kw) -> list:
    out, cursor = [], None
    while True:
        res = call(**kw, cursor=cursor)
        out.append(res)
        cursor = res.next_cursor
        if cursor is None:
            return out


def _node_ids(hits: list[Hit]) -> list[str]:
    return list(dict.fromkeys(h["node"].node_id for h in hits if "node" in h))


def _fan(value, steps: list[list[Hit]], item: GraphItem) -> list:
    if isinstance(value, str) and value.startswith("$"):
        return _node_ids(steps[int(value[1:])])
    if isinstance(value, str) and value.startswith("@"):
        return list(item.params[value[1:]])
    return [value]


def _run(tools: Tools, name: str, kw: dict, steps: list[list[Hit]], item: GraphItem
         ) -> list[Hit]:
    kw = dict(kw)
    hits: list[Hit] = []
    if name == "graph_find":
        for text in _fan(kw.pop("text"), steps, item):
            hits += [{"from": None, "node": n} for n in tools.graph_find(text, **kw).nodes]
    elif name == "graph_neighbors":
        for node in _fan(kw.pop("node"), steps, item):
            for res in _pages(tools.graph_neighbors, node=node, **kw):
                others = {n.node_id: n for n in res.nodes}
                for e in res.edges:
                    other = e.dst if e.src == node else e.src
                    hits.append({"from": node, "node": others[other], "edge": e})
    elif name == "graph_paths":
        for start in _fan(kw.pop("start"), steps, item):
            for res in _pages(tools.graph_paths, start=start, **kw):
                nodes = {n.node_id: n for n in res.nodes}
                for path in res.paths:
                    hits.append({"from": start, "node": nodes[path["nodes"][-1]],
                                 "edge": path["edges"][-1]})
    elif name == "read":
        ref = kw.pop("doc_id")
        sources = ({h["node"].node_id: h["node"] for h in steps[int(ref[1:])] if "node" in h}
                   if ref.startswith("$") else {})
        for node_id, node in sources.items():
            if node.evidence:
                text = tools.read(node.evidence[0]["doc_id"], **kw).text
                hits.append({"from": node_id, "text": text})
    else:
        raise ValueError(f"a plan calls graph_find, graph_neighbors, graph_paths or read, "
                         f"not {name!r}")
    return hits


def _kind(hits: list[Hit], kind: str) -> dict[str, object]:
    return {h["node"].node_id: h["node"] for h in hits if "node" in h and h["node"].kind == kind}


def _key_of(node_id: str) -> str:
    return node_id.split(":", 1)[1]


def _sections(hits: list[Hit], kind: str = "provision") -> set[str]:
    return {section_key(answer_key("provision", n.labels[0])) for n in _kind(hits, kind).values()
            if n.labels}


def _fr_json(hits: list[Hit]) -> dict[str, dict]:
    out = {}
    for h in hits:
        try:
            out[h["from"]] = json.loads(h["text"])
        except ValueError:
            out[h["from"]] = {}
    return out


def _day(value) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _edge_from(e) -> date | None:
    return _day(e.valid_from if hasattr(e, "valid_from") else e.get("valid_from"))


def _amends_between(item: GraphItem, s: list[list[Hit]]) -> set[str]:
    start, end = _day(item.params["start"]), _day(item.params["end"])
    docs = _fr_json(s[2])
    out = set()
    for h in s[1]:
        n, vf = h["node"], _edge_from(h["edge"])
        if n.kind == "fr_document" and vf is not None and start <= vf <= end \
                and docs.get(n.node_id, {}).get("type") == "Rule":
            out.add(answer_key("fr_document", _key_of(n.node_id)))
    return out


def _docket_predecessor(item: GraphItem, s: list[list[Hit]]) -> set[str]:
    first = _fr_json(s[2])
    mine = next((_day(j.get("publication_date")) for j in first.values()), None)
    others = _fr_json(s[3])
    out = set()
    for node_id in _kind(s[1], "fr_document"):
        day = _day(others.get(node_id, {}).get("publication_date"))
        if mine is not None and day is not None and day < mine:
            out.add(answer_key("fr_document", _key_of(node_id)))
    return out


def _agency_part(item: GraphItem, s: list[list[Hit]]) -> set[str]:
    docs = _fr_json(s[4])
    both = set(_kind(s[1], "fr_document")) & set(_kind(s[3], "fr_document"))
    out = set()
    for node_id in both:
        day = _day(docs.get(node_id, {}).get("publication_date"))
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
    "waterway_sections": lambda item, s: _sections(s[1], "section"),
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
    `gold_ids`."""
    misses: dict[str, dict] = {}
    by_template: dict[str, dict] = {}
    for item in sorted(items, key=lambda i: i.item_id):
        t = by_template.setdefault(item.template, {"n": 0, "exact": 0})
        t["n"] += 1
        try:
            got = execute_plan(tools, item)
        except ToolError as e:
            misses[item.item_id] = {"reason": f"tool error: {' '.join(str(e).split())}",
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


def write_k0(result: dict, corpus: str, out_root: Path | None = None) -> Path:
    """Write a K0 result (local output: it names item ids) to
    `<out_root>/graph-k0/<corpus>-graph.json`; the path."""
    path = Path(OUT_ROOT if out_root is None else out_root) / "graph-k0" / f"{corpus}-graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, sort_keys=True, indent=1, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path
