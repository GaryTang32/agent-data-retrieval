"""The source builders every corpus shares (Phase 5 spec §5.1-§5.3), and the helpers the
corpus builders use.

- `structure`: a `document` node per document and a `section` node per section, with
  `contains` edges document → top section → child section. Sections are the element tree's
  (`parent_id`), except in IRM documents, whose canonical text keeps no body headings: there
  they are the numbered sections of `units.procedures.irm_sections`, nested by number (a
  section's parent is its longest number prefix that is a section, else the document).
- `units_nodes`: a node per Phase 4 unit (a rule card is the `provision` node of its provision
  id at its text version, shared by the versions whose text is the same; any other unit is a
  node of its type keyed by unit id) and `has_unit` from the deepest section holding the unit's
  first source span (else its document).
- `supersedes`: newer → older, between the documents of an applicability chain (evidence both
  documents whole) and between units the unit envelopes link (evidence both first source
  spans); a provision whose text did not change is one node, so it supersedes nothing.
- `near_duplicates`: each verified near-duplicate chunk edge of the dedup overlay lifted to the
  pair of the deepest sections holding the two chunks (P7); pairs inside one section and chunks
  in no section are dropped; one edge per unordered section pair, evidence the chunk spans.

Helpers for the corpus builders: `procedure_steps` (a `step` node per procedure step, keyed by
unit id and step id, with `next_step`, `calls_system` to the step's system or command code and
`calls_procedure` to the procedure units its "IRM <n>" reference names, evidence the reference
and, for a procedure in another document, that procedure's span) and `mentions_in` (the
`patterns.json` matches in a span, P6).

Every builder honours `ctx.docs` (`SourceCtx.touches`): with a set of documents it skips the
documents, units, applicability records and chunk pairs none of whose evidence documents is in
it, so it emits at least every node and edge whose evidence touches the set.

Valid time (P10, `evidence_time`): the Phase 2 envelope of the evidence document
(`valid_reason="envelope"`); for evidence in several documents, the intersection of their
intervals, except that `supersedes` holds over the newer (source) version's interval and
`near_duplicate_of` over the union of its documents' intervals. Open with `"no_valid_time"`
when an evidence document's envelope (for `supersedes`, the newer's) has no dates (research,
bench) or there is none.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from adr_eval.corpora import REPO_ROOT
from adr_store import applicability as ap
from adr_store.chunking import document_title
from adr_store.graph.model import Edge, EvidenceRef, GraphError, Node, edge_id, node_id
from adr_store.records import element_id
from adr_store.tables.provenance import ValueProv
from adr_store.units.envelope import Unit
from adr_store.units.procedures import irm_sections

if TYPE_CHECKING:
    from adr_store.graph.build import Emitted, SourceCtx

PATTERNS_PATH = REPO_ROOT / "config" / "graph" / "patterns.json"


@lru_cache(maxsize=4)
def load_patterns(path: Path = PATTERNS_PATH) -> dict:
    """`config/graph/patterns.json`: the mention patterns (each compiled as `regex`) by name,
    which corpus scans what with which, and the citation patterns."""
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        for p in cfg["mentions"].values():
            p["regex"] = re.compile(p["pattern"])
        cfg["citations"]["compiled"] = {k: re.compile(v) for k, v in
                                        cfg["citations"]["patterns"].items()}
    except (OSError, ValueError, KeyError, TypeError, re.error) as e:
        raise GraphError(f"{path}: not a valid pattern file: {e}") from e
    return cfg


# -- small helpers -----------------------------------------------------------------------------

def ev(doc_id: str, start: int, end: int) -> EvidenceRef:
    return EvidenceRef(doc_id=doc_id, start=start, end=end)


def valid_time(ctx: SourceCtx, doc_id: str) -> tuple[date | None, date | None, str]:
    """(valid_from, valid_to, reason) of a relation stated in `doc_id` (module docstring)."""
    env = None if ctx.applicability is None else ctx.applicability.records.get(doc_id)
    if env is None or (env.valid_from is None and env.valid_to is None):
        return None, None, "no_valid_time"
    return env.valid_from, env.valid_to, "envelope"


def evidence_time(ctx: SourceCtx, evidence, predicate: str = ""
                  ) -> tuple[date | None, date | None, str]:
    """The valid time of a relation with this evidence (module docstring): one document's
    envelope; for several, the intersection of their intervals (latest valid_from, earliest
    valid_to; an empty one is the empty interval at its valid_from), except `supersedes`,
    which holds over the newer (source, first) document's interval, and `near_duplicate_of`,
    over the union (earliest valid_from, latest valid_to, open when any end is). "envelope"
    only when every document has one (for `supersedes`, the newer)."""
    if predicate == "supersedes":
        return valid_time(ctx, evidence[0].doc_id)
    times = [valid_time(ctx, d) for d in sorted({e.doc_id for e in evidence})]
    if any(r == "no_valid_time" for _, _, r in times):
        return None, None, "no_valid_time"
    froms = [f for f, _, _ in times]
    tos = [t for _, t, _ in times]
    if predicate == "near_duplicate_of":
        vf = None if None in froms else min(froms)
        vt = None if None in tos else max(tos)
        return vf, vt, "envelope"
    known_from = [f for f in froms if f is not None]
    known_to = [t for t in tos if t is not None]
    vf = max(known_from) if known_from else None
    vt = min(known_to) if known_to else None
    if vf is not None and vt is not None and vt < vf:
        vt = vf
    return vf, vt, "envelope"


def prov_span(p) -> EvidenceRef | None:
    """The evidence of a Phase 3 value with a span (a `ValueProv`), else None."""
    if not isinstance(p, ValueProv) or p.start is None:
        return None
    return ev(p.doc_id, p.start, p.end)


def edge(ctx: SourceCtx, predicate: str, src: str, dst: str,
         evidence: list[EvidenceRef] | tuple[EvidenceRef, ...]) -> Edge:
    """An edge whose valid time is `evidence_time` of its evidence; `recorded_from` is
    stamped by `write_graph`."""
    evidence = tuple(evidence)
    vf, vt, reason = evidence_time(ctx, evidence, predicate)
    return Edge(edge_id=edge_id(predicate, src, dst, evidence), predicate=predicate, src=src,
                dst=dst, evidence=evidence, valid_from=vf, valid_to=vt, valid_reason=reason,
                recorded_from=0)


def node(kind: str, key: str, labels, evidence=(), **attrs) -> Node:
    labels = tuple(dict.fromkeys(x for x in labels if x))
    return Node(node_id=node_id(kind, key), kind=kind, labels=labels or (key,),
                evidence=tuple(evidence), attrs=attrs)


def doc_node_id(doc_id: str) -> str:
    return node_id("document", doc_id)


def first_ref(u: Unit) -> EvidenceRef | None:
    r = u.source_refs[0] if u.source_refs else None
    return None if r is None else ev(r.doc_id, r.start, r.end)


def provision_node_id(provision_id: str, version: str) -> str:
    """The provision `provision_id` at text version `version` (the rule card's `text_sha12`)."""
    return node_id("provision", f"{provision_id}@{version}")


def unit_node_id(u: Unit) -> str:
    if u.type == "rule_card":
        return provision_node_id(u.canonical_ref, u.version)
    return node_id(u.type, u.unit_id)


def is_irm(ctx: SourceCtx, doc_id: str) -> bool:
    return ap.family_of(ctx.store.source(doc_id).uri) == "irm"


# -- sections ----------------------------------------------------------------------------------

def _irm_tree(ctx: SourceCtx, doc_id: str) -> list[dict]:
    secs, _ = irm_sections(ctx.store, doc_id)
    by_number = {s.number: s for s in secs}
    out = []
    for s in secs:
        parts = s.number.split(".")
        parent = next((by_number[p] for k in range(len(parts) - 1, 0, -1)
                       if (p := ".".join(parts[:k])) in by_number), None)
        out.append({"key": element_id(doc_id, "irm_section", s.start, s.end),
                    "parent": None if parent is None else
                    element_id(doc_id, "irm_section", parent.start, parent.end),
                    "start": s.start, "end": s.end, "level": len(parts),
                    "title": f"IRM {s.number} {s.title}".strip(), "number": s.number})
    return out


def sections(ctx: SourceCtx, doc_id: str) -> list[dict]:
    """The sections of `doc_id` in document order as dicts: key (element id), parent key or
    None, start, end, level, title."""
    memo = ctx.cache.setdefault("sections", {})
    if doc_id not in memo:
        if is_irm(ctx, doc_id):
            memo[doc_id] = _irm_tree(ctx, doc_id)
        else:
            els = sorted((e for e in ctx.store.elements(doc_id) if e.type == "section"),
                         key=lambda e: (e.char_start, e.order))
            memo[doc_id] = [{"key": e.element_id, "parent": e.parent_id, "start": e.char_start,
                             "end": e.char_end, "level": e.level,
                             "title": e.title or (e.section_path[-1] if e.section_path
                                                  else "")} for e in els]
    return memo[doc_id]


def section_of(ctx: SourceCtx, doc_id: str, start: int, end: int) -> str | None:
    """The node id of the deepest section of `doc_id` holding [start, end), or None."""
    secs = sections(ctx, doc_id)
    idx = ctx.cache.setdefault("section_starts", {})
    if doc_id not in idx:
        idx[doc_id] = [s["start"] for s in secs]
    best = None
    for s in secs[:bisect_right(idx[doc_id], start)]:
        if s["start"] <= start and end <= s["end"] and (
                best is None or s["end"] - s["start"] <= best["end"] - best["start"]):
            best = s
    return None if best is None else node_id("section", best["key"])


def holder_of(ctx: SourceCtx, doc_id: str, start: int, end: int) -> str:
    """The deepest section holding the span, else the document."""
    return section_of(ctx, doc_id, start, end) or doc_node_id(doc_id)


# -- builders ----------------------------------------------------------------------------------

def structure(ctx: SourceCtx) -> Emitted:
    nodes: list[Node] = []
    edges: list[Edge] = []
    for d in ctx.store.doc_ids():
        if not ctx.touches(d):
            continue
        src = ctx.store.source(d)
        title = document_title(src, ctx.store.elements(d), ctx.text(d))
        nodes.append(node("document", d, [title], doc_id=d, uri=src.uri))
        for s in sections(ctx, d):
            nid = node_id("section", s["key"])
            nodes.append(node("section", s["key"], [s["title"]], doc_id=d,
                              start=s["start"], end=s["end"], level=s["level"]))
            parent = doc_node_id(d) if s["parent"] is None else node_id("section", s["parent"])
            edges.append(edge(ctx, "contains", parent, nid, [ev(d, s["start"], s["end"])]))
    return nodes, edges


def _unit_labels(u: Unit) -> list[str]:
    if u.type == "rule_card":
        return [u.canonical_ref]
    if u.type == "concept":
        return [u.body.get("pref_label") or u.title, *u.body.get("alt_labels", [])]
    if u.type == "procedure" and u.canonical_ref.startswith("IRM "):
        return [u.title, u.canonical_ref]
    return [u.title or u.canonical_ref]


def units_nodes(ctx: SourceCtx) -> Emitted:
    nodes: list[Node] = []
    edges: list[Edge] = []
    for u in ctx.units:
        r = first_ref(u)
        if r is None or not ctx.touches(*(x.doc_id for x in u.source_refs)):
            continue
        refs = [ev(x.doc_id, x.start, x.end) for x in u.source_refs]
        nid = unit_node_id(u)
        if u.type == "rule_card":
            nodes.append(node("provision", f"{u.canonical_ref}@{u.version}", _unit_labels(u),
                              refs, provision_id=u.canonical_ref, version=u.version))
        else:
            nodes.append(node(u.type, u.unit_id, _unit_labels(u), refs, unit_id=u.unit_id,
                              canonical_ref=u.canonical_ref))
        edges.append(edge(ctx, "has_unit", holder_of(ctx, r.doc_id, r.start, r.end), nid, [r]))
    return nodes, edges


def supersedes(ctx: SourceCtx) -> Emitted:
    edges: list[Edge] = []
    if ctx.applicability is not None:
        for d, env in sorted(ctx.applicability.records.items()):
            if env.supersedes is None or not ctx.touches(d, env.supersedes):
                continue
            old = env.supersedes
            edges.append(edge(ctx, "supersedes", doc_node_id(d), doc_node_id(old), [
                ev(d, 0, len(ctx.text(d))), ev(old, 0, len(ctx.text(old)))]))
    by_id = {u.unit_id: u for u in ctx.units}
    for u in ctx.units:
        older = by_id.get(u.applicability.supersedes or "")
        if older is None:
            continue
        src, dst = unit_node_id(u), unit_node_id(older)
        a, b = first_ref(u), first_ref(older)
        if src == dst or a is None or b is None or not ctx.touches(a.doc_id, b.doc_id):
            continue
        edges.append(edge(ctx, "supersedes", src, dst, [a, b]))
    return [], edges


def near_duplicates(ctx: SourceCtx) -> Emitted:
    if ctx.dedup is None:
        return [], []
    pairs: dict[tuple[str, str], tuple[set[EvidenceRef], set[EvidenceRef]]] = {}
    for c in ctx.dedup.clusters:
        for i, j, _ in c.edges:
            a, b = ctx.chunks.get(c.members[i]), ctx.chunks.get(c.members[j])
            if a is None or b is None or not ctx.touches(a.doc_id, b.doc_id):
                continue
            sa = section_of(ctx, a.doc_id, a.char_start, a.char_end)
            sb = section_of(ctx, b.doc_id, b.char_start, b.char_end)
            if sa is None or sb is None or sa == sb:
                continue
            ra = ev(a.doc_id, a.char_start, a.char_end)
            rb = ev(b.doc_id, b.char_start, b.char_end)
            if sb < sa:
                sa, sb, ra, rb = sb, sa, rb, ra
            got = pairs.setdefault((sa, sb), (set(), set()))
            got[0].add(ra)
            got[1].add(rb)
    edges = []
    for (sa, sb), (in_a, in_b) in sorted(pairs.items()):
        evidence = [*sorted(in_a, key=_ref_key), *sorted(in_b, key=_ref_key)]
        edges.append(edge(ctx, "near_duplicate_of", sa, sb, evidence))
    return [], edges


def _ref_key(r: EvidenceRef) -> tuple:
    return r.doc_id, r.start, r.end


# -- procedures and mentions (gov and bench) ---------------------------------------------------

def step_node_id(u: Unit, step_id: str) -> str:
    return node_id("step", f"{u.unit_id}#{step_id}")


def procedure_steps(ctx: SourceCtx) -> tuple[list[Node], list[Edge], list[tuple[Unit, dict]]]:
    """Step nodes and `next_step`, `calls_system` and `calls_procedure` edges of every procedure
    unit. A step's evidence is its span; a step without one (an `end` step, which has no text)
    takes its procedure's source span, and an edge into it only the span of the step before.
    Also returns (unit, step) for every step with a span, for the mention scans."""
    nodes: list[Node] = []
    edges: list[Edge] = []
    kept: list[tuple[Unit, dict]] = []
    procs = [u for u in ctx.units if u.type == "procedure"]
    by_ref: dict[str, list[Unit]] = {}
    for u in procs:
        by_ref.setdefault(u.canonical_ref, []).append(u)
    for u in procs:
        whole = first_ref(u)
        if whole is None or not ctx.touches(u.doc_id, *_targets(u, by_ref)):
            continue
        own = {s["id"]: ev(u.doc_id, *s["span"]) for s in u.body["steps"] if s.get("span")}
        ids = {s["id"] for s in u.body["steps"]}
        for s in u.body["steps"]:
            sid = step_node_id(u, s["id"])
            here = own.get(s["id"])
            nodes.append(node("step", f"{u.unit_id}#{s['id']}", [f"{u.title} step {s['id']}"],
                              [here or whole], unit_id=u.unit_id, step=s["id"],
                              type=s["type"]))
            if here is None:
                continue
            kept.append((u, s))
            for nxt in s.get("next", []):
                if nxt["to"] in ids:
                    there = own.get(nxt["to"])
                    edges.append(edge(ctx, "next_step", sid, step_node_id(u, nxt["to"]),
                                      [here] if there is None else [here, there]))
            a = here.start
            text = ctx.text(u.doc_id)[a:here.end]
            if s.get("tool"):
                tool = s["tool"]
                at = text.find(tool)
                span = [ev(u.doc_id, a + at, a + at + len(tool))] if at >= 0 else [here]
                nodes.append(node("system_code", tool, [tool], span))
                edges.append(edge(ctx, "calls_system", sid, node_id("system_code", tool), span))
            if s.get("subprocedure_ref"):
                ref = s["subprocedure_ref"]
                at = text.find(ref)
                span = [ev(u.doc_id, a + at, a + at + len(ref))] if at >= 0 else [here]
                for target in sorted(by_ref.get(ref, []), key=lambda t: t.unit_id):
                    there = first_ref(target)
                    across = [there] if there is not None and there.doc_id != u.doc_id else []
                    edges.append(edge(ctx, "calls_procedure", sid, unit_node_id(target),
                                      [*span, *across]))
    return nodes, edges, kept


def _targets(u: Unit, by_ref: dict[str, list[Unit]]) -> list[str]:
    """The documents of the procedures a procedure's steps call (`calls_procedure` evidence)."""
    return [r.doc_id for s in u.body["steps"] if s.get("subprocedure_ref")
            for t in by_ref.get(s["subprocedure_ref"], []) if (r := first_ref(t)) is not None]


def mention_key(match: str, how: str) -> str:
    key = " ".join(match.split()).rstrip("-")
    return key.lower() if how == "lower" else key.upper() if how == "upper" else key


def mentions_in(ctx: SourceCtx, src: str, doc_id: str, start: int, end: int,
                names: list[str]) -> Emitted:
    """`mentions` edges from `src` to a typed node per match of the named patterns in
    [start, end) of `doc_id`, each match its own evidence span (P6)."""
    cfg = load_patterns()["mentions"]
    text = ctx.text(doc_id)
    nodes: list[Node] = []
    edges: list[Edge] = []
    for name in names:
        p = cfg[name]
        for m in p["regex"].finditer(text, start, end):
            key = mention_key(m.group(0), p["key"])
            if not key:
                continue
            span = ev(doc_id, m.start(), m.start() + len(m.group(0).rstrip("-")))
            nodes.append(node(p["kind"], key, [key], [span], pattern=name))
            edges.append(edge(ctx, "mentions", src, node_id(p["kind"], key), [span]))
    return nodes, edges
