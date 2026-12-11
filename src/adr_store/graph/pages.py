"""Extractive evidence-first pages (Phase 5 spec §9.3, §14.1, rulings P8 and P12; §2.3: no
model-written text).

**Which concepts** (`view_page_worthy`, P12, §9.3 "visible-graph degree"). Selection runs per
view, at serve time: by degree in the caller's visible graph (`GraphView.degree`: the view's
edges touching the concept, in or out), ties by id, the `TOP_GOV` gov and `TOP_RESEARCH`
research concepts with the highest degree, plus every concept, in any corpus, with at least
`MIN_USES` visible `uses_term` edges. So whether a caller has a page for a concept depends only
on what the caller can see: a concept whose degree comes from hidden documents is not selected
for that caller. `page_worthy(g, corpus)` is the same rule on a whole graph (its live edges).

**What a page holds** (`build_pages`, `pages_of`). The build stores a page candidate for every
concept with at least one claim (selection happens later, per view), its id
`page:<concept id>`, its title the concept's first label, and its claims, each one verbatim
span of a stored document (`Claim.text` is the stored text at `Claim.evidence`, re-sliced, never
written) with its source (`via`), in `CLAIM_KINDS` order. No label is stored in a claim: the
edge's other end is stored by id (`other`) and its citation is its label in the caller's view
(`page_for_view`):
- `definition`: each `has_unit` edge into the concept (the section or document holding its
  unit; the span is the unit's first span, its definition), via the edge, cited by the holder's
  visible label;
- `used_by`: each `uses_term` edge into it (the rule cards that use the term; the span is the
  card's text), via the edge, cited by the card's visible provision label (its citation), in
  citation order;
- `named_in`: each document and section of the graph whose title names the concept (a word
  n-gram of the title, as `tools_graph.lexicon_scan` forms them, whose `lexicon_key` is a key of
  one of the concept's labels; each concept matched on its own, the keys held recorded in
  `keys`) and whose title is in its stored text (a section's text begins with its heading; a
  document's title is taken at its first occurrence), so it re-slices: the title's span, via the
  document or section node. These are the Federal Register rules and the eCFR sections whose
  titles name the term; a caller sees the claim only when one of those keys is a key of the
  concept's visible labels;
- `neighbor`: every other edge touching the concept (by predicate: `defines`, `supersedes`, …),
  one claim per evidence span, via the edge, cited by the predicate, its direction and the other
  end's id (no label).
Within a kind, claims are ordered by citation, then document, start, end and source. Every claim
is kept in the build; `MAX_CLAIMS` caps what a caller is shown.

**A caller's page** (`page_for_view`, P8). Only claims whose evidence document is visible (its
document node is in the view) and whose source is visible in the view (the edge among the
concept's edges of the view, so every valid-time and recorded-time filter applies; the document
or section node among the view's nodes), each span once (the first claim quoting it), at most
`MAX_CLAIMS`; None when the concept node is not visible or no claim is left. The title is the
concept's visible first label. A view's pages (`pages_for_view`, `GraphView.pages`) are those
of its page-worthy concepts (`view_page_worthy`) that keep a claim. A hidden document's claim
never appears, a concept visible only through a hidden document has no page, and neither the
selection nor a page reveals anything the view does not hold.

**Where pages live.** `build.build_graph` and `incremental.build_incremental` compute the
candidates from the merged graph on every build (a global artifact: a candidate per concept with
a claim, `named_in` claims scanned over the whole graph) into `BuiltGraph.pages`;
`overlay.write_graph` writes them as `pages.jsonl` (one page per line, sorted by page id), listed
in the manifest, so they share the graph id and its merge gate. `overlay.load_graph` gives them
as `Graph.pages`, `view.visible` gives a view's own, selected and cut (`GraphView.pages`), and
the navigation tree serves those under `/concepts/` (`tree.py`).

**Rendering** (`render_page`): a fixed template (title, ids, a count, one heading per claim kind,
one `source:` line per claim with its citation) and the claims' text as quoted lines (`  > `):
no other text. **Index** (`page_docs`): one `UnitDoc` per page for a `units.index.UnitIndex`
(`p5-pages`), of type `concept` (the page index reuses the unit index's concept field weights):
title and labels the page title, ref the concept id, body the claims' text.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from adr_store.graph.model import Edge, EvidenceRef, Node, node_id

if TYPE_CHECKING:
    from adr_store.graph.overlay import Graph
    from adr_store.graph.view import GraphView
    from adr_store.store import Store
    from adr_store.units.index import UnitDoc

TOP_GOV = 50
TOP_RESEARCH = 30
MIN_USES = 10
MAX_CLAIMS = 40
TOP = {"gov": TOP_GOV, "research": TOP_RESEARCH}
CLAIM_KINDS = ("definition", "used_by", "named_in", "neighbor")
DEFINITION = "has_unit"
USES = "uses_term"
QUOTE = "  > "

ClaimKind = Literal["definition", "used_by", "named_in", "neighbor"]


@dataclass(frozen=True)
class Claim:
    kind: ClaimKind
    text: str                # the stored text at `evidence`, verbatim
    evidence: EvidenceRef
    via: str | None          # the edge id, or the document or section node id (named_in)
    cite: str = ""           # a citation; in the build only a neighbor's (`page_for_view`)
    other: str | None = None   # the edge's other end (definition, used_by, neighbor)
    keys: tuple[str, ...] = ()   # named_in: the label keys of the concept the title holds


@dataclass(frozen=True)
class Page:
    page_id: str
    concept_id: str
    title: str
    claims: tuple[Claim, ...]


def page_id_of(concept_id: str) -> str:
    return node_id("page", concept_id)


# -- selection (P12) ------------------------------------------------------------------------------

def degrees(edges: Iterable[Edge]) -> Counter:
    """node id -> the number of live edges (`recorded_to` None) touching it, in or out."""
    deg: Counter = Counter()
    for e in edges:
        if e.recorded_to is None:
            deg[e.src] += 1
            deg[e.dst] += 1
    return deg


def _select(concepts: Iterable[str], deg: Mapping[str, int], uses: Mapping[str, int],
            corpus: str) -> list[str]:
    """The P12 rule (module docstring) on these degrees and `uses_term` counts: the concept
    ids, by degree (descending) then id."""
    ranked = sorted(concepts, key=lambda i: (-deg.get(i, 0), i))
    top = set(ranked[:TOP.get(corpus, 0)])
    return [i for i in ranked if i in top or uses.get(i, 0) >= MIN_USES]


def worthy(nodes: Mapping[str, Node], edges: Iterable[Edge], corpus: str) -> list[str]:
    """The page-worthy concepts of these nodes and (live) edges, by degree then id."""
    edges = [e for e in edges if e.recorded_to is None]
    return _select((n.node_id for n in nodes.values() if n.kind == "concept"), degrees(edges),
                   Counter(e.dst for e in edges if e.predicate == USES), corpus)


def page_worthy(g: Graph, corpus: str) -> list[str]:
    """P12 on a whole graph `g` (its live edges): the concept ids, by degree then id."""
    return worthy(g.nodes, g.edges, corpus)


def view_page_worthy(view: GraphView, corpus: str) -> list[str]:
    """P12 on the caller's visible graph (module docstring): the visible concepts by their
    degree in the view, then id, with their visible `uses_term` edges."""
    concepts = [i for i, n in view.nodes.items() if n.kind == "concept"]
    return _select(concepts, {i: view.degree(i) for i in concepts},
                   {i: sum(e.predicate == USES for e in view.inn.get(i, ())) for i in concepts},
                   corpus)


# -- building -------------------------------------------------------------------------------------

def _gram_keys(title: str, max_words: int) -> set[str]:
    """The `lexicon_key` of every word n-gram (at most `max_words` words) of `title` that is not
    stop words alone (the n-grams `tools_graph.lexicon_scan` looks up)."""
    from adr_eval.retrieval.chunker import tokenize
    from adr_store.tables.parse import base_key

    words = title.split()
    out = set()
    for n in range(1, min(max_words, len(words)) + 1):
        for i in range(len(words) - n + 1):
            gram = " ".join(words[i:i + n])
            if (k := base_key(gram)) and tokenize(gram):
                out.add(k)
    return out


def _heading_claims(nodes: Mapping[str, Node], concepts: list[str],
                    text: Callable[[str], str]) -> dict[str, list[Claim]]:
    """concept id -> its `named_in` claims (module docstring): each title is matched against
    each concept on its own (every n-gram, so one concept's longer label never hides another's
    match), and the claim keeps every label key of the concept the title holds (`keys`), for
    `page_for_view` to check against the concept's visible labels."""
    from adr_store.tables.parse import base_key

    keys: dict[str, list[str]] = {}
    for c in concepts:
        for label in nodes[c].labels:
            if (k := base_key(label)) and c not in keys.get(k, ()):
                keys.setdefault(k, []).append(c)
    out: dict[str, list[Claim]] = {}
    if not keys:
        return out
    max_words = max(len(k.split()) for k in keys)
    for n in sorted((n for n in nodes.values() if n.kind in ("document", "section")
                     and n.labels), key=lambda n: n.node_id):
        heading = n.labels[0]
        held = _gram_keys(heading, max_words) & keys.keys()
        if not held:
            continue
        d = n.attrs["doc_id"]
        if n.kind == "section":
            start = n.attrs["start"]
            if start + len(heading) > n.attrs["end"] or text(d)[start:start + len(heading)] \
                    != heading:
                continue
        elif (start := text(d).find(heading)) < 0:
            continue
        ref = EvidenceRef(doc_id=d, start=start, end=start + len(heading))
        by_concept: dict[str, list[str]] = {}
        for k in sorted(held):
            for c in keys[k]:
                by_concept.setdefault(c, []).append(k)
        for c, ks in by_concept.items():
            out.setdefault(c, []).append(Claim("named_in", heading, ref, n.node_id,
                                               keys=tuple(ks)))
    return out


def _sort_key(c: Claim) -> tuple:
    r = c.evidence
    return (CLAIM_KINDS.index(c.kind), c.cite, r.doc_id, r.start, r.end, c.via or "")


def pages_of(nodes: Mapping[str, Node], edges: Iterable[Edge], corpus: str,
             text: Callable[[str], str]) -> list[Page]:
    """The page candidates of the graph of these nodes and (live) edges (module docstring): one
    per concept with at least one claim, sorted by page id; `text(doc_id)` is a document's
    stored text. (`corpus` is not used: selection is per view.)"""
    edges = [e for e in edges if e.recorded_to is None]
    concepts = sorted(n.node_id for n in nodes.values() if n.kind == "concept")
    wanted = set(concepts)
    touching: dict[str, list[Edge]] = {}
    for e in edges:
        for end in {e.src, e.dst} & wanted:
            touching.setdefault(end, []).append(e)
    named = _heading_claims(nodes, concepts, text)

    def claim(kind: ClaimKind, r: EvidenceRef, via: str, other: str, cite: str = "") -> Claim:
        return Claim(kind, text(r.doc_id)[r.start:r.end], r, via, cite, other)

    pages = []
    for c in concepts:
        claims: list[Claim] = []
        for e in touching.get(c, ()):
            other = e.dst if e.src == c else e.src
            if e.predicate == DEFINITION and e.dst == c:
                claims += [claim("definition", r, e.edge_id, other) for r in e.evidence]
            elif e.predicate == USES and e.dst == c:
                claims += [claim("used_by", r, e.edge_id, other) for r in e.evidence]
            else:
                arrow = "→" if e.src == c else "←"
                claims += [claim("neighbor", r, e.edge_id, other,
                                 f"{e.predicate} {arrow} {other}") for r in e.evidence]
        claims += named.get(c, [])
        claims = sorted(dict.fromkeys(claims), key=_sort_key)
        if not claims:
            continue
        pages.append(Page(page_id_of(c), c, nodes[c].labels[0], tuple(claims)))
    return sorted(pages, key=lambda p: p.page_id)


def build_pages(g: Graph, store: Store) -> list[Page]:
    """The pages of graph `g` with their text from `store` (its snapshot); every claim's text
    re-slices."""
    texts: dict[str, str] = {}

    def text(doc_id: str) -> str:
        if doc_id not in texts:
            texts[doc_id] = store.text(doc_id)
        return texts[doc_id]

    return pages_of(g.nodes, g.edges, g.manifest.corpus, text)


# -- a caller's pages (P8) ------------------------------------------------------------------------

def page_for_view(page: Page, view: GraphView) -> Page | None:
    """The page as the view may see it (module docstring), or None. Everything shown comes from
    the view: a claim is kept only with a visible evidence document and a visible source; a
    `named_in` claim only when the title holds a key of one of the concept's visible labels
    (its `keys` cut to those); a definition's or use's citation is the other end's visible
    label; the title is the concept's visible label. Claims are then ordered (`_sort_key`),
    each span kept once, at most `MAX_CLAIMS`."""
    from adr_store.tables.parse import base_key

    c = view.nodes.get(page.concept_id)
    if c is None:
        return None
    edges = {e.edge_id for e in (*view.out.get(page.concept_id, ()),
                                 *view.inn.get(page.concept_id, ()))}
    labels = {base_key(x) for x in c.labels}
    shown: list[Claim] = []
    for claim in page.claims:
        r = claim.evidence
        if node_id("document", r.doc_id) not in view.nodes:
            continue
        if claim.kind == "named_in":
            keys = tuple(k for k in claim.keys if k in labels)
            if claim.via not in view.nodes or not keys:
                continue
            claim = replace(claim, keys=keys)
        elif claim.via not in edges:
            continue
        elif claim.kind in ("definition", "used_by"):
            other = view.nodes[claim.other]
            claim = replace(claim, cite=other.labels[0] if other.labels else other.node_id)
        shown.append(claim)
    keep: list[Claim] = []
    spans: set[tuple[str, int, int]] = set()
    for claim in sorted(shown, key=_sort_key):
        r = claim.evidence
        if (span := (r.doc_id, r.start, r.end)) in spans:
            continue
        spans.add(span)
        keep.append(claim)
        if len(keep) == MAX_CLAIMS:
            break
    if not keep:
        return None
    return Page(page.page_id, page.concept_id, c.labels[0] if c.labels else page.title,
                tuple(keep))


def pages_for_view(pages: Iterable[Page], view: GraphView, corpus: str) -> tuple[Page, ...]:
    """The view's pages, in the order given: the pages of the view's page-worthy concepts
    (`view_page_worthy`), each as `page_for_view` gives it, the empty ones left out."""
    chosen = set(view_page_worthy(view, corpus))
    return tuple(p for p in (page_for_view(x, view) for x in pages if x.concept_id in chosen)
                 if p is not None)


def cut_pages(pages: Iterable[Page] | None, docs: frozenset[str],
              concepts: frozenset[str] | set[str] | None = None) -> list[Page] | None:
    """The pages of a build restricted to `docs` (`build.build_graph(docs=...)`, the probes'
    reference stores): only the claims whose evidence lies in `docs`, and only the pages of
    `concepts` (the concept nodes the restricted build holds; None: every page) with a claim
    left."""
    if pages is None:
        return None
    out = []
    for p in pages:
        if concepts is not None and p.concept_id not in concepts:
            continue
        claims = tuple(c for c in p.claims if c.evidence.doc_id in docs)
        if claims:
            out.append(Page(p.page_id, p.concept_id, p.title, claims))
    return out


# -- rows and rendering ---------------------------------------------------------------------------

def page_row(p: Page) -> dict:
    return {"page_id": p.page_id, "concept_id": p.concept_id, "title": p.title,
            "claims": [{"kind": c.kind, "text": c.text,
                        "evidence": c.evidence.model_dump(mode="json"), "via": c.via,
                        "cite": c.cite, "other": c.other, "keys": list(c.keys)}
                       for c in p.claims]}


def page_from_row(row: dict) -> Page:
    return Page(row["page_id"], row["concept_id"], row["title"], tuple(
        Claim(c["kind"], c["text"], EvidenceRef.model_validate(c["evidence"]), c["via"],
              c["cite"], c["other"], tuple(c["keys"])) for c in row["claims"]))


def render_page(page: Page) -> str:
    """The page as markdown (module docstring): a fixed template and the claims' text."""
    lines = [f"# {' '.join(page.title.split())}", "", f"page: {page.page_id}",
             f"concept: {page.concept_id}", f"claims: {len(page.claims)}"]
    kind = None
    for c in page.claims:
        if c.kind != kind:
            kind = c.kind
            lines += ["", f"## {kind}"]
        r = c.evidence
        source = json.dumps({"doc_id": r.doc_id, "start": r.start, "end": r.end},
                            sort_keys=True)
        cite = " ".join(c.cite.split())
        lines.append(f"- source: {source}" + (f" · {cite}" if cite else ""))
        lines += [QUOTE + line for line in c.text.split("\n")]
    return "\n".join(lines) + "\n"


def page_docs(pages: Iterable[Page]) -> list[UnitDoc]:
    """One `UnitDoc` per page (module docstring), sorted by page id."""
    from adr_store.units.index import UnitDoc

    out = []
    for p in sorted(pages, key=lambda p: p.page_id):
        body = "\n".join(c.text for c in p.claims)
        out.append(UnitDoc(p.page_id, "concept", p.claims[0].evidence.doc_id if p.claims
                           else p.page_id,
                           {"title": p.title, "ref": p.concept_id, "labels": p.title,
                            "body": body, "aids": ""}, p.title + "\n" + body, ()))
    return out
