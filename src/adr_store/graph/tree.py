"""The navigation tree: one virtual tree per caller view (Phase 5 spec §4.3, §9.1, §16.1 N1, rulings
P13 and P16), served by `Tools.browse`, linted by `lint` and written to disk for one view by
`export_tree`. It is built from the caller's visible subgraph (`graph.view.visible`, P8) and the
caller's facet checks (`facets.view_facets`) only, so a hidden document, its title, its facet
values and its count never appear: a group with no visible document is not listed at all, and
every count is a count of visible children.

Layout (paths are absolute; a directory ends with "/"):

    /                         index.md: the root (the corpus's facet groups and their counts)
    /<facet>/<value>/         index.md: a group's documents and sub-groups
    .../<doc>/                a document (its id's first 16 hex), its section tree below
    .../<doc>/<section>/      a section with sub-sections (its element id's first 12 hex)
    .../<doc>/<section>.md    a leaf section: its `read` handle

**Splitting.** The first facet of `facets.json` order that is coherent over the view's documents
(P16, `facets.coherence`) splits the root into one group per value. A group whose index (one line
per document) exceeds `INDEX_LIMIT` bytes is split by the next facet, the first in that order not
yet used on its path that is coherent over the group's documents; when none is, or when a split
would put documents deeper than `MAX_DEPTH`, its index continues on `index-2.md`, `index-3.md`, …
(each linked from the one before). A document with no value of the splitting facet is listed in
the split directory itself; a document with several values of a multi-valued facet is in each of
their groups. A directory's level is the number of indexes followed from the root (the root is 0,
its groups 1, their documents 2): every visible document is at level `MAX_DEPTH` or less.

**Index pages** (`render_index`). A header (the title, the path, the kind and count, a `read`
handle for a document or section), then one line per child, `- [title](name) — kind, count`:
groups first by facet value, then documents by title then id; a document's sections in document
order. Each page is at most `INDEX_LIMIT` bytes. Titles are cut to `TITLE_MAX` characters, path
segments made from values or titles to `SLUG_MAX`.

`/concepts/` and `/communities/` are added by the layers that make them (Tasks 8 and 9) through
`SUBTREES`: each named builder adds its directories under `/<name>/` and returns its root line,
or None to add nothing (its layer off). A builder may instead register its directories to be
added lazily (`Tree.lazy`): they are added the first time a path under `/<name>/` is asked for
(`Tree.page`), or every file of the tree is (`Tree.files`: export and lint).

**Concept pages** (`concepts_subtree`, while the `pages` layer of `config/graph/layers.json` is
on): `/concepts/index.md` lists the view's pages (`GraphView.pages`: the pages of the view's
page-worthy concepts, chosen by degree in the view, each cut to the view by
`pages.page_for_view`), by title then page id, one line per page with its claim count;
each page is the leaf `/concepts/<slug>.md` (the title's slug, `-2`, `-3`, … when titles
repeat), its text `pages.render_page` of the caller's page, its node the concept. A view with no
visible page has no `/concepts/`. The index continues on `index-2.md`, … like any other.

**Communities** (`communities_subtree`, while the `communities` layer is on, the tree is given
its store and networkx is installed): the root lists `communities/` (one scope) at once, but
nothing is computed until a path under `/communities/` is asked for (P14). Then
`communities.communities` gives the view's communities at corpus scope (computed and cached
write-once, or read from the cache): `/communities/index.md` lists the scope
`corpus/`, and `/communities/corpus/index.md` lists the communities in their order, one line
per community (its name, `communities.title`, and its size), as many as keep the page at most
`communities.LISTING_TOKENS` tokens and one page (the title then says how many of how many);
each listed community is the leaf `/communities/corpus/<cid>.md`, its text the summary. Without
the store (`store_path` None) the tree has no `/communities/`.

A tree is built once per (view, facet checks, store) and kept in an LRU of `TREE_CACHE`.
"""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from adr_store.graph import facets as fc
from adr_store.graph.facets import FacetCheck
from adr_store.graph.model import NODE_KINDS, Node
from adr_store.graph.view import GraphView
from adr_store.tools_graph import UNKNOWN_NODE

INDEX_LIMIT = 10_240
MAX_DEPTH = 4
TITLE_MAX = 200
SLUG_MAX = 80           # characters of a path segment made from a value or a title (a file name
                        # is at most 255 bytes; a bench Slack title runs to thousands of characters)
TREE_CACHE = 8
DOC_HEX = 16
SECTION_HEX = 12
UNKNOWN_PATH = "no such path in the tree"
NOT_IN_TREE = ("only document and section nodes have a place in the tree; give a tree path "
               "('/' is the root) or a document or section node id")
NOUNS = {"root": "documents", "group": "documents", "document": "sections",
         "section": "sections", "concepts": "pages", "communities": "scopes",
         "scope": "communities"}
CONCEPTS = "concepts"
COMMUNITIES = "communities"
_LINK = re.compile(r"(?<!\\)\]\(([^()\s]+)\)")
_PAGE = re.compile(r"^index(?:-(\d+))?\.md$")
_NAV = "\nprev: [index-999999.md](index-999999.md) · next: [index-999999.md](index-999999.md)\n"
_RESERVE = len(("page: 999999 of 999999\n" + _NAV).encode("utf-8"))


class TreeError(ValueError):
    """A path that is not in the caller's tree, or a page out of range."""


@dataclass(frozen=True)
class Listing:
    path: str
    index_pages: tuple[str, ...]                    # index.md, index-2.md, …
    children: tuple[tuple[str, str, int], ...]      # (name, kind, count)
    title: str = ""
    kind: str = "root"                              # root, group, document or section
    titles: tuple[str, ...] = ()                    # per child
    node_ids: tuple[str | None, ...] = ()           # per child (documents and sections)
    node_id: str | None = None                      # a document's or section's node
    read: tuple[str, int | None, int | None] | None = None   # (doc id, start, end)
    level: int = 0
    count: int = 0                                  # documents of a root or group, else children


@dataclass(frozen=True)
class Leaf:
    path: str
    title: str
    node_id: str | None                                 # None: a community summary
    read: tuple[str, int | None, int | None] | None    # None: a concept page or a summary
    level: int
    text: str


@dataclass(frozen=True)
class Page:
    """One page of `browse`: a directory's index page, or a leaf (`kind` "leaf")."""

    path: str
    kind: str
    title: str
    page: int
    pages: int
    text: str
    children: list[dict]
    node_id: str | None
    read: dict | None


@dataclass(frozen=True)
class TreeView:
    """A caller's tree as `Tools.tree_view` gives it to the operator (export, lint, facets)."""

    graph: str
    snapshot: str
    view: GraphView
    facets: list[FacetCheck]
    hidden_titles: frozenset[str]
    filters: dict
    handle: dict | None = None
    store_path: Path | None = None      # the store (its community cache, `/communities/`)


def read_dict(read: tuple | None) -> dict | None:
    if read is None:
        return None
    return {k: v for k, v in zip(("doc_id", "start", "end"), read, strict=True) if v is not None}


# -- rendering ---------------------------------------------------------------------------------

def _title(text: str) -> str:
    t = " ".join(str(text).split())
    if len(t) > TITLE_MAX:
        t = t[:TITLE_MAX - 1] + "…"
    return t.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _line(name: str, title: str, kind: str, count: int) -> str:
    return f"- [{_title(title)}]({name}) — {kind}, {count}\n"


def _head(listing: Listing) -> str:
    lines = [f"# {' '.join(listing.title.split()) or '/'}", "", f"path: {listing.path}",
             f"kind: {listing.kind} · {listing.count} "
             f"{NOUNS.get(listing.kind, 'children')[:-1 if listing.count == 1 else None]}"]
    if listing.read is not None:
        lines.append("read: " + json.dumps(read_dict(listing.read), sort_keys=True))
    return "\n".join(lines) + "\n"


def _page_name(i: int) -> str:
    return "index.md" if i == 1 else f"index-{i}.md"


def paginate(listing: Listing) -> list[tuple[str, int, int]]:
    """The index pages of `listing`, each (text, first child, end child), each at most
    `INDEX_LIMIT` bytes (module docstring)."""
    head = _head(listing)
    lines = [_line(n, t, k, c) for (n, k, c), t in zip(listing.children, listing.titles,
                                                       strict=True)]
    whole = head + ("\n" + "".join(lines) if lines else "")
    if len(whole.encode("utf-8")) <= INDEX_LIMIT:
        return [(whole, 0, len(lines))]
    budget = INDEX_LIMIT - len(head.encode("utf-8")) - 1 - _RESERVE
    chunks: list[tuple[int, int]] = []
    start, used = 0, 0
    for i, line in enumerate(lines):
        size = len(line.encode("utf-8"))
        if i > start and used + size > budget:
            chunks.append((start, i))
            start, used = i, 0
        used += size
    chunks.append((start, len(lines)))
    n = len(chunks)
    out = []
    for k, (a, b) in enumerate(chunks, 1):
        nav = []
        if k > 1:
            nav.append(f"prev: [{_page_name(k - 1)}]({_page_name(k - 1)})")
        if k < n:
            nav.append(f"next: [{_page_name(k + 1)}]({_page_name(k + 1)})")
        text = (head + f"page: {k} of {n}\n\n" + "".join(lines[a:b]) + "\n" + " · ".join(nav)
                + "\n")
        out.append((text, a, b))
    return out


def render_index(listing: Listing) -> list[str]:
    """The index pages of `listing` (index.md first), each at most `INDEX_LIMIT` bytes."""
    return [text for text, _, _ in paginate(listing)]


def _leaf_text(path: str, title: str, read: tuple) -> str:
    return (f"# {' '.join(title.split())}\n\npath: {path}\nkind: section (leaf)\n"
            f"read: {json.dumps(read_dict(read), sort_keys=True)}\n")


# -- building ----------------------------------------------------------------------------------

def _slug_list(values: Iterable[str], *, page_name: bool = False) -> list[str]:
    """A path segment per value in order (lower-case letters, digits and '-'), unique among
    them (`-2`, `-3`, … for a repeat), cut to its first `SLUG_MAX` characters before the
    suffix. With `page_name` (a leaf `<seg>.md` beside an index), a segment that would name an
    index page (`index`, `index-N`) gets `-term` added."""
    out: list[str] = []
    taken: set[str] = set()
    for v in values:
        base = re.sub(r"[^a-z0-9]+", "-", v.lower())[:SLUG_MAX].strip("-") or "_"
        if page_name and _PAGE.match(base + ".md"):
            base += "-term"
        seg, k = base, 1
        while seg in taken:
            k += 1
            seg = f"{base}-{k}"
        taken.add(seg)
        out.append(seg)
    return out


def _slugs(values: Iterable[str]) -> dict[str, str]:
    """A path segment per (distinct) value, unique among them (`_slug_list`)."""
    values = list(values)
    return dict(zip(values, _slug_list(values), strict=True))


def _short(ids: list[str], n: int) -> dict[str, str]:
    """A prefix of at least `n` characters per id, unique among them."""
    out = {}
    for i in ids:
        k = n
        while k < len(i) and sum(j.startswith(i[:k]) for j in ids) > 1:
            k += 1
        out[i] = i[:k]
    return out


def _in_order(n: Node) -> tuple:
    return n.attrs.get("start", 0), n.attrs.get("end", 0), n.node_id


Subtree = Callable[[GraphView, "Tree"], tuple[str, str, int] | None]
SUBTREES: dict[str, Subtree] = {}       # name -> builder (Tasks 8 and 9: concepts, communities)


class Tree:
    """The tree of one view (module docstring): `dirs` and `leaves` by path, `pages` (each
    directory's index pages with their child ranges) and `places` (a document's or section's
    node id -> its first path). `store_path` is the view's store (None: no `/communities/`)."""

    def __init__(self, view: GraphView, facets: list[FacetCheck],
                 store_path: Path | None = None):
        self.view, self.facets = view, list(facets)
        self.store_path = None if store_path is None else Path(store_path)
        self._lazy: dict[str, Callable[[], None]] = {}
        self._lazy_lock = threading.RLock()
        self.corpus = self.facets[0].scope.split(":", 1)[0] if self.facets else ""
        self.dirs: dict[str, Listing] = {}
        self.leaves: dict[str, Leaf] = {}
        self.pages: dict[str, list[tuple[str, int, int]]] = {}
        self.places: dict[str, str] = {}
        self.docs: dict[str, Node] = {n.attrs["doc_id"]: n for n in view.nodes.values()
                                      if n.kind == "document"}
        self.kids = self._sections()
        order = sorted(self.docs, key=lambda d: (self._doc_title(d), d))
        extra = []
        for name, build in SUBTREES.items():
            line = build(view, self)
            if line is not None:
                extra.append((f"{name}/", *line, None))
        self._group("/", self.corpus or "/", "root", 0, order, frozenset(), extra)

    # lazy subtrees
    def lazy(self, prefix: str, build: Callable[[], None]) -> None:
        """Add the directories under `prefix` ("/<name>/") by `build()` when first asked for."""
        self._lazy[prefix] = build

    def expand(self, path: str | None = None) -> None:
        """Add the lazy subtrees `path` lies in (None: all of them)."""
        with self._lazy_lock:
            for prefix in sorted(self._lazy):
                if path is None or path.startswith(prefix) or path + "/" == prefix:
                    self._lazy[prefix]()
                    del self._lazy[prefix]

    # the parts of a document
    def _sections(self) -> dict[str, list[Node]]:
        """node id -> its child sections in document order (sections a document's `contains`
        edges do not reach hang from the document)."""
        view = self.view
        out: dict[str, list[Node]] = {}
        by_doc: dict[str, list[Node]] = {}
        for n in view.nodes.values():
            if n.kind == "section" and n.attrs.get("doc_id") in self.docs:
                by_doc.setdefault(n.attrs["doc_id"], []).append(n)
        for d, secs in by_doc.items():
            ids = {n.node_id for n in secs}
            reached: set[str] = set()
            todo = [self.docs[d].node_id]
            while todo:
                src = todo.pop()
                kids = [view.nodes[e.dst] for e in view.out.get(src, ())
                        if e.predicate == "contains" and e.dst in ids and e.dst not in reached]
                reached.update(k.node_id for k in kids)
                if kids:
                    out.setdefault(src, []).extend(kids)
                    todo += [k.node_id for k in kids]
            lost = [n for n in secs if n.node_id not in reached]
            if lost:
                out.setdefault(self.docs[d].node_id, []).extend(lost)
        return {k: sorted(v, key=_in_order) for k, v in out.items()}

    def _doc_title(self, d: str) -> str:
        n = self.docs[d]
        return n.labels[0] if n.labels else d

    def _doc_line(self, d: str) -> tuple[str, str, str, int, str]:
        n = self.docs[d]
        return (d[:DOC_HEX] + "/", self._doc_title(d), "document",
                len(self.kids.get(n.node_id, ())), n.node_id)

    # directories
    def add_dir(self, path: str, title: str, kind: str, level: int,
                lines: list[tuple[str, str, str, int, str | None]], *, count: int,
                node_id: str | None = None, read: tuple | None = None) -> Listing:
        """Register a directory (lines: name, title, kind, count, node id) and its pages."""
        listing = Listing(path, (), tuple((n, k, c) for n, _, k, c, _ in lines), title, kind,
                          tuple(t for _, t, _, _, _ in lines), tuple(i for *_, i in lines),
                          node_id, read, level, count)
        pages = paginate(listing)
        listing = replace(listing, index_pages=tuple(_page_name(i)
                                                     for i in range(1, len(pages) + 1)))
        self.dirs[path] = listing
        self.pages[path] = pages
        if node_id is not None:
            self.places.setdefault(node_id, path)
        return listing

    def add_leaf(self, path: str, title: str, node_id: str, read: tuple, level: int) -> Leaf:
        leaf = Leaf(path, title, node_id, read, level, _leaf_text(path, title, read))
        self.leaves[path] = leaf
        self.places.setdefault(node_id, path)
        return leaf

    def _fits(self, path: str, title: str, docs: list[str]) -> bool:
        lines = [self._doc_line(d) for d in docs]
        probe = Listing(path, (), tuple((n, k, c) for n, _, k, c, _ in lines), title, "group",
                        tuple(t for _, t, _, _, _ in lines), count=len(docs))
        return len(paginate(probe)) == 1

    def _split_by(self, path: str, title: str, level: int, docs: list[str],
                  used: frozenset[str]) -> FacetCheck | None:
        if level + 2 > MAX_DEPTH or (level > 0 and self._fits(path, title, docs)):
            return None
        scope = frozenset(docs)
        for f in self.facets:
            if f.facet in used:
                continue
            if fc.coherence(f.values, scope, multi=f.multi, facet=f.facet).ok:
                return f
        return None

    def _group(self, path: str, title: str, kind: str, level: int, docs: list[str],
               used: frozenset[str], extra: list | None = None) -> None:
        split = self._split_by(path, title, level, docs, used)
        lines: list[tuple[str, str, str, int, str | None]] = []
        loose = docs
        if split is not None:
            by_value: dict[str, list[str]] = {}
            loose = []
            for d in docs:
                vs = split.values.get(d)
                if not vs:
                    loose.append(d)
                for v in dict.fromkeys(vs or ()):
                    by_value.setdefault(v, []).append(d)
            values = sorted(by_value)
            segs = _slugs(values)
            for v in values:
                name = f"{split.facet}/{segs[v]}/"
                sub_title = f"{split.facet}: {v}"
                self._group(path + name, sub_title, "group", level + 1, by_value[v],
                            used | {split.facet})
                lines.append((name, sub_title, "group", len(by_value[v]), None))
        for d in loose:
            self._document(path, d, level + 1)
            lines.append(self._doc_line(d))
        self.add_dir(path, title, kind, level, lines + list(extra or ()), count=len(docs))

    def _document(self, parent: str, d: str, level: int) -> None:
        n = self.docs[d]
        path = parent + d[:DOC_HEX] + "/"
        self._children(path, n.node_id, level)
        self.add_dir(path, self._doc_title(d), "document", level,
                     self._lines(n.node_id), count=len(self.kids.get(n.node_id, ())),
                     node_id=n.node_id, read=(d, None, None))

    def _segs(self, nid: str) -> dict[str, str]:
        kids = self.kids.get(nid, ())
        return _short([k.node_id.split(":", 1)[1] for k in kids], SECTION_HEX)

    def _lines(self, nid: str) -> list[tuple[str, str, str, int, str | None]]:
        segs = self._segs(nid)
        out = []
        for k in self.kids.get(nid, ()):
            n = len(self.kids.get(k.node_id, ()))
            seg = segs[k.node_id.split(":", 1)[1]]
            out.append((seg + ("/" if n else ".md"), k.labels[0] if k.labels else seg,
                        "section", n, k.node_id))
        return out

    def _children(self, path: str, nid: str, level: int) -> None:
        segs = self._segs(nid)
        for k in self.kids.get(nid, ()):
            seg = segs[k.node_id.split(":", 1)[1]]
            title = k.labels[0] if k.labels else seg
            read = (k.attrs["doc_id"], k.attrs.get("start"), k.attrs.get("end"))
            if self.kids.get(k.node_id):
                sub = path + seg + "/"
                self._children(sub, k.node_id, level + 1)
                self.add_dir(sub, title, "section", level + 1, self._lines(k.node_id),
                             count=len(self.kids[k.node_id]), node_id=k.node_id, read=read)
            else:
                self.add_leaf(path + seg + ".md", title, k.node_id, read, level + 1)

    # reading
    def files(self) -> dict[str, str]:
        """Every file of the exported tree, by path: each directory's index pages, each leaf
        (the lazy subtrees added first)."""
        self.expand()
        out = {}
        for path, listing in self.dirs.items():
            for name, (text, _, _) in zip(listing.index_pages, self.pages[path], strict=True):
                out[path + name] = text
        for path, leaf in self.leaves.items():
            out[path] = leaf.text
        return out

    def page(self, path: object, page: object = 1) -> Page:
        """What `browse(path, page=page)` shows (module docstring); TreeError otherwise."""
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise TreeError(f"page must be a whole number from 1, got {page!r}")
        if not isinstance(path, str):
            raise TreeError(f"path must be a string, got {type(path).__name__}")
        p = path.strip() or "/"
        if not p.startswith("/"):
            kind = p.split(":", 1)[0] if ":" in p else None
            if kind in ("document", "section"):
                if p not in self.places:
                    raise TreeError(UNKNOWN_NODE)
                p = self.places[p]
            elif kind in NODE_KINDS:
                raise TreeError(NOT_IN_TREE)
            else:
                raise TreeError(UNKNOWN_PATH)
        segs = p.split("/")
        if any(s in (".", "..") for s in segs):
            raise TreeError(UNKNOWN_PATH)
        self.expand(p)
        if p in self.leaves:
            if page != 1:
                raise TreeError("a leaf has one page")
            leaf = self.leaves[p]
            return Page(p, "leaf", leaf.title, 1, 1, leaf.text, [], leaf.node_id,
                        read_dict(leaf.read))
        if (m := _PAGE.match(segs[-1])) and (d := "/".join(segs[:-1]) + "/") in self.dirs:
            if page != 1:
                raise TreeError("give the page in the path or as `page`, not both")
            p, page = d, int(m.group(1) or 1)
            if m.group(1) == "1":
                raise TreeError(UNKNOWN_PATH)
        elif not p.endswith("/"):
            p += "/"
        listing = self.dirs.get(p)
        if listing is None:
            raise TreeError(UNKNOWN_PATH)
        pages = self.pages[p]
        if page > len(pages):
            raise TreeError(f"page must be from 1 to {len(pages)}, got {page}")
        text, a, b = pages[page - 1]
        children = [{"name": n, "title": t, "kind": k, "count": c, "node_id": i}
                    for (n, k, c), t, i in zip(listing.children[a:b], listing.titles[a:b],
                                               listing.node_ids[a:b], strict=True)]
        return Page(p, listing.kind, listing.title, page, len(pages), text, children,
                    listing.node_id, read_dict(listing.read))


def concepts_subtree(view: GraphView, t: Tree) -> tuple[str, str, int] | None:
    """`/concepts/` (module docstring): its index and one leaf per page of the view; the root's
    line (title, kind, count), or None when the `pages` layer is off or the view has no page."""
    from adr_store import tools_graph as tg
    from adr_store.graph.pages import render_page

    try:
        if tg.load_layers(tg.LAYERS_PATH)["pages"] != "on":
            return None
    except ValueError:
        return None
    pages = sorted(view.pages, key=lambda p: (p.title, p.page_id))
    if not pages:
        return None
    base = f"/{CONCEPTS}/"
    lines: list[tuple[str, str, str, int, str | None]] = []
    titles = [p.title for p in pages]
    for p, seg in zip(pages, _slug_list(titles, page_name=True), strict=True):
        path = base + seg + ".md"
        t.leaves[path] = Leaf(path, p.title, p.concept_id, None, 2, render_page(p))
        lines.append((seg + ".md", p.title, "page", len(p.claims), p.concept_id))
    t.add_dir(base, "Concept pages", CONCEPTS, 1, lines, count=len(pages))
    return "Concept pages", "pages", len(pages)


SUBTREES[CONCEPTS] = concepts_subtree


def _communities_dirs(view: GraphView, t: Tree) -> None:
    """`/communities/` and `/communities/corpus/` with its leaves (module docstring)."""
    from adr_eval.phase4 import n_tokens
    from adr_store.graph import communities as cm

    comms = cm.communities(t.store_path, view, cm.view_key(view), "corpus")
    base = f"/{COMMUNITIES}/corpus/"
    lines = [(f"{c.cid}.md", cm.title(view, c.nodes), "community", len(c.nodes), None)
             for c in comms]

    def title(k: int) -> str:
        return "Communities of the corpus" + (
            f" (the {k} largest of {len(comms)})" if k < len(comms) else "")

    def fits(k: int) -> bool:
        probe = Listing(base, (), tuple((n, kd, c) for n, _, kd, c, _ in lines[:k]), title(k),
                        "scope", tuple(x for _, x, _, _, _ in lines[:k]), count=len(comms))
        pages = paginate(probe)
        return len(pages) == 1 and n_tokens(pages[0][0]) <= cm.LISTING_TOKENS

    k = len(lines)
    if not fits(k):
        lo, hi = 0, k - 1               # the most lines that fit (fewer lines, fewer tokens)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if fits(mid) else (lo, mid - 1)
        k = lo
    for c, (name, name_title, *_rest) in zip(comms[:k], lines[:k], strict=True):
        t.leaves[base + name] = Leaf(base + name, name_title, None, None, 3, c.summary)
    t.add_dir(base, title(k), "scope", 2, lines[:k], count=len(comms))
    t.add_dir(f"/{COMMUNITIES}/", "Communities", COMMUNITIES, 1,
              [("corpus/", title(k), "communities", len(comms), None)], count=len(cm.SCOPES))


def communities_subtree(view: GraphView, t: Tree) -> tuple[str, str, int] | None:
    """`/communities/` (module docstring): its root line (title, kind, count: its scopes), the
    directories added lazily; None when the `communities` layer is off, the tree has no store
    or networkx is not installed."""
    from adr_store import tools_graph as tg
    from adr_store.graph import communities as cm

    if t.store_path is None or not cm.available():
        return None
    try:
        if tg.load_layers(tg.LAYERS_PATH)["communities"] != "on":
            return None
    except ValueError:
        return None
    t.lazy(f"/{COMMUNITIES}/", lambda: _communities_dirs(view, t))
    return "Communities", "scopes", len(cm.SCOPES)


SUBTREES[COMMUNITIES] = communities_subtree

_LOCK = threading.Lock()
_TREES: OrderedDict[int, tuple[GraphView, list[FacetCheck], Path | None, Tree]] = OrderedDict()


def tree_of(view: GraphView, facets: list[FacetCheck], store_path: Path | None = None) -> Tree:
    """The tree of `view` under these facet checks (with `/communities/` when given the store),
    built once (an LRU of `TREE_CACHE` keyed by the view and checks objects, which the entry
    keeps alive, and the store)."""
    key = id(view)
    store_path = None if store_path is None else Path(store_path)
    with _LOCK:
        hit = _TREES.get(key)
        if hit is not None and hit[0] is view and len(hit[1]) == len(facets) and all(
                a is b for a, b in zip(hit[1], facets, strict=True)) and hit[2] == store_path:
            _TREES.move_to_end(key)
            return hit[3]
    t = Tree(view, facets, store_path)
    with _LOCK:
        _TREES[key] = (view, list(facets), store_path, t)
        _TREES.move_to_end(key)
        while len(_TREES) > TREE_CACHE:
            _TREES.popitem(last=False)
    return t


# -- the interface ------------------------------------------------------------------------------

def tree_root(view: GraphView, facets: list[FacetCheck], corpus: str,
              store_path: Path | None = None) -> Listing:
    """The root listing of the view's tree; `facets` must be `corpus`'s checks."""
    if any(not f.scope.startswith(f"{corpus}:") for f in facets):
        raise ValueError(f"the facet checks are not of corpus {corpus!r}")
    return tree_of(view, facets, store_path).dirs["/"]


def listing(view: GraphView, facets: list[FacetCheck], path: str,
            store_path: Path | None = None) -> Listing | str:
    """The directory at `path` (a `Listing`), or the text of the leaf there; TreeError when the
    view's tree has no such path."""
    t = tree_of(view, facets, store_path)
    got = t.page(path)
    return t.leaves[got.path].text if got.kind == "leaf" else t.dirs[got.path]


def browse_page(view: GraphView, facets: list[FacetCheck], path: object, page: object = 1,
                store_path: Path | None = None) -> Page:
    return tree_of(view, facets, store_path).page(path, page)


def _scanned(path: str, text: str) -> str:
    """What the hidden-title check reads of a file: all of it, except the quoted text
    (`pages.QUOTE` lines) of a concept page or a community summary, which is re-sliced from
    visible evidence and may quote any title; their titles, ids, headings, sources, citations
    and node labels are read."""
    from adr_store.graph.pages import QUOTE

    if not path.startswith((f"/{CONCEPTS}/", f"/{COMMUNITIES}/")) or \
            not path.endswith(".md") or _PAGE.match(path.rsplit("/", 1)[1]):
        return text
    return "\n".join(line for line in text.split("\n") if not line.startswith(QUOTE))


def lint(view: GraphView, facets: list[FacetCheck], hidden_titles: frozenset[str], *,
         store_path: Path | None = None) -> dict:
    """N1 on the view's tree (with `/communities/` when given the store, computing them): page
    sizes, links (every link of every index page resolves to a
    page, directory or leaf), reachability from the root by links (every visible document's
    directory at level `MAX_DEPTH` or less) and hidden titles (none of `hidden_titles` occurs in
    any file: listings, headers and titles, a concept page's or a summary's title, sources,
    citations and labels, but not their quoted text, re-sliced from visible evidence,
    `_scanned`). Counts only; `ok` when every check holds."""
    t = tree_of(view, facets, store_path)
    files = t.files()
    sizes = [len(text.encode("utf-8")) for path, listing in t.dirs.items()
             for text, _, _ in t.pages[path]]
    links = broken = 0
    level = {"/": 0}
    todo = ["/"]
    doc_level: dict[str, int] = {}
    while todo:
        d = todo.pop(0)
        listing_ = t.dirs[d]
        if listing_.kind == "document":
            doc = listing_.read[0]
            doc_level[doc] = min(doc_level.get(doc, level[d]), level[d])
        for text, _, _ in t.pages[d]:
            for target in _LINK.findall(text):
                links += 1
                full = d + target
                if full in t.dirs:
                    if full not in level:
                        level[full] = level[d] + 1
                        todo.append(full)
                elif full not in files:
                    broken += 1
    docs = set(t.docs)
    found = sum(1 for path, text in files.items() for x in hidden_titles
                if x and x in _scanned(path, text))
    report = {"directories": len(t.dirs), "pages": len(sizes), "leaves": len(t.leaves),
              "documents": len(docs), "reachable": len(docs & set(doc_level)),
              "unreachable": len(docs - set(doc_level)),
              "max_level": max(doc_level.values(), default=0),
              "too_deep": sum(1 for x in doc_level.values() if x > MAX_DEPTH),
              "max_page_bytes": max(sizes, default=0),
              "oversized": sum(1 for s in sizes if s > INDEX_LIMIT),
              "links": links, "broken_links": broken, "hidden_titles": found}
    report["ok"] = not (report["unreachable"] or report["too_deep"] or report["oversized"]
                        or broken or found)
    return report


def export_tree(view: GraphView, facets: list[FacetCheck], out: Path, *,
                store_path: Path | None = None) -> int:
    """Write the view's tree under `out` (empty or absent): each directory's index pages and
    each leaf, the bytes `browse` returns for their paths (with `/communities/` when given the
    store). The number of files written."""
    out = Path(out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError(f"{out}: not an empty directory")
    n = 0
    for path, text in tree_of(view, facets, store_path).files().items():
        f = out / path.lstrip("/")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(text.encode("utf-8"))
        n += 1
    return n


def hidden_titles(graph, view: GraphView) -> frozenset[str]:
    """The titles of the graph's documents outside the view that occur in none of the view's
    own document and section titles (what lint checks no file shows)."""
    shown = fc.view_docs(view)
    seen = "\n".join(n.labels[0] for n in view.nodes.values()
                     if n.kind in ("document", "section") and n.labels)
    return frozenset(n.labels[0] for n in graph.nodes.values()
                     if n.kind == "document" and n.attrs["doc_id"] not in shown and n.labels
                     and n.labels[0] and n.labels[0] not in seen)
