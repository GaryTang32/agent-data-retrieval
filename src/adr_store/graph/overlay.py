"""The graph overlay: a write-once, content-addressed statement graph beside the store
(Phase 5 spec §5.4), on the pattern of the units and table overlays.

    <store>/graph/builds/<graph_id>/manifest.json        the build manifest (canonical JSON)
    <store>/graph/builds/<graph_id>/shards/<h>.jsonl     nodes and edges of one evidence document
    <store>/graph/builds/<graph_id>/cross/<key>.jsonl    edges whose evidence spans documents
    <store>/graph/builds/<graph_id>/history.jsonl        edges invalidated by this or earlier builds
    <store>/graph/builds/<graph_id>/lexicon.json         label key -> sorted node ids
    <store>/graph/builds/<graph_id>/pages.jsonl          the evidence-first pages (`pages.py`)
    <store>/graph/HEAD                                   the current graph id

Every file is canonical JSON (one object per line, sorted by id); the manifest lists each file's
SHA-256, and the **graph id** is the SHA-256 of the manifest. A shard line is `{"node": ...}` or
`{"edge": ...}`. A shard's node lines are that document's contributions (`build.contributions`): a
node several documents emit has a line in each of their shards, and the graph's node is their merge
(`model.merge_contributions`; contributions that disagree in kind or in an attr are
refused, by `write_graph` and `load_graph` alike). Recorded time is the build sequence number: a new
build keeps `recorded_from` of unchanged edges (by edge id), stamps new ones with its `seq`, and
moves edges missing from it to `history.jsonl` with `recorded_to = seq`; nothing is deleted. An
existing file with other bytes is refused. `HEAD` moves only through the graph merge gate (`gate.py`
calls `_set_graph_head`).

`pages.jsonl` holds the build's pages (`pages.page_row`, one per line, sorted by page id), each
of a concept node of the build. A build made without pages (`BuiltGraph.pages` None, as before
the pages layer) has no such file and no `pages` key in its manifest, so a manifest written
before pages existed still loads, with no pages. Likewise `curation` is a key only of a build
whose units a decision set was applied to (Phase 6 spec §8); it names the set and the parent, the
uncurated graph that the set was applied to.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, model_serializer

from adr_store.curation.model import CurationRef
from adr_store.graph.model import Edge, GraphError, Node, merge_contributions
from adr_store.graph.pages import Page, page_from_row, page_row
from adr_store.records import _HEX64, drop_empty
from adr_store.store import write_atomic
from adr_store.tables.overlay import TablesError, _write_once
from adr_store.tables.parse import base_key

GRAPH_DIR = "graph"
# 0.2: the build holds its pages; 0.3: a page row holds each claim's other end and label keys
# (pages selected per view), so a 0.2 build is not a parent an incremental build may reuse;
# 0.4: an FR document node holds its type and dates with their evidence (FR1)
CODE_VERSION = "graph-0.4"


class ShardFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    sha256: str
    rows: int


class GraphManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    corpus: str
    snapshot: str
    tables_id: str | None
    units_id: str | None
    index_fingerprint: str | None  # the active index whose chunks near-duplicates lift
    dedup_id: str | None           # the dedup overlay of those chunks
    predicates_sha256: str
    patterns_sha256: str           # config/graph/patterns.json
    code_version: str
    seq: int
    parent: str | None
    shards: dict[str, ShardFile]  # key: doc_id
    cross: dict[str, ShardFile]  # key: sha256 of the sorted doc ids, first 16 hex
    history: ShardFile | None
    lexicon: ShardFile
    counts: dict[str, int]
    pages: ShardFile | None = None   # pages.jsonl (None: a build without pages)
    curation: CurationRef | None = None

    @model_serializer(mode="wrap")
    def _without_empty(self, handler):
        return drop_empty(handler(self), "curation")


@dataclass(frozen=True)
class BuiltGraph:
    corpus: str
    snapshot: str
    tables_id: str | None
    units_id: str | None
    shards: dict[str, tuple[list[Node], list[Edge]]]
    cross: dict[str, list[Edge]]
    predicates_sha256: str
    patterns_sha256: str
    index_fingerprint: str | None = None
    dedup_id: str | None = None
    code_version: str = CODE_VERSION
    pages: list[Page] | None = None     # the build's pages (`pages.py`); None: none written
    curation: str | None = None         # the decision set of the units; the parent is the base


@dataclass(frozen=True)
class Graph:
    graph_id: str
    manifest: GraphManifest
    nodes: dict[str, Node]
    edges: tuple[Edge, ...]
    lexicon: dict[str, tuple[str, ...]]
    # node id -> its per-document contributions (doc_id, node), in doc id order: what each
    # document states of the node, so a view can merge only the visible ones (P8)
    contributions: dict[str, tuple[tuple[str, Node], ...]] = field(default_factory=dict)
    pages: tuple[Page, ...] = ()        # the build's pages, sorted by page id


def lexicon_key(label: str) -> str:
    """The Phase 3 entity key of a label (`tables.parse.base_key`)."""
    return base_key(label)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(obj: Any) -> bytes:
    return (json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n").encode("utf-8")


def _manifest_bytes(m: GraphManifest) -> bytes:
    """The canonical bytes of a manifest; `pages` and `curation` left out when there is none
    (module docstring)."""
    return _json(drop_empty(m.model_dump(mode="json"), "pages"))


def _put(path: Path, data: bytes) -> None:
    try:
        _write_once(path, data, "graph file")
    except TablesError as e:
        raise GraphError(str(e)) from e


def _build_dir(store_path: Path, graph_id: str) -> Path:
    if not re.fullmatch(_HEX64, graph_id):
        raise GraphError(f"not a graph id: {graph_id!r}")
    return Path(store_path) / GRAPH_DIR / "builds" / graph_id


def _edge_lines(edges: list[Edge]) -> list[bytes]:
    return [_json({"edge": e.model_dump(mode="json")})
            for e in sorted(edges, key=lambda e: e.edge_id)]


def _shard_lines(nodes: list[Node], edges: list[Edge]) -> list[bytes]:
    return ([_json({"node": n.model_dump(mode="json")})
             for n in sorted(nodes, key=lambda n: n.node_id)] + _edge_lines(edges))


def _file(rel: str, lines: list[bytes]) -> tuple[ShardFile, bytes]:
    data = b"".join(lines)
    return ShardFile(path=rel, sha256=_sha256(data), rows=len(lines)), data


def write_graph(store_path: Path, built: BuiltGraph,
                parent: str | None) -> tuple[str, GraphManifest]:
    """Write `built` as the child of `parent` (None for a first build); returns (graph id,
    manifest). Writing an existing build again is a no-op; a file that exists with other bytes
    is refused (GraphError). The same edge id twice in one build is refused."""
    old = load_graph(store_path, parent, history=True) if parent else None
    seq = old.manifest.seq + 1 if old else 1
    prev = {e.edge_id: e for e in old.edges if e.recorded_to is None} if old else {}
    closed = [e for e in old.edges if e.recorded_to is not None] if old else []
    seen: set[str] = set()

    def stamp(e: Edge) -> Edge:
        if e.edge_id in seen:
            raise GraphError(f"edge {e.edge_id!r} is in the build twice")
        seen.add(e.edge_id)
        p = prev.get(e.edge_id)
        keep = p.recorded_from if p is not None else seq
        return e.model_copy(update={"recorded_from": keep, "recorded_to": None})

    files: dict[str, bytes] = {}
    contribs: list[tuple[str, Node]] = []
    shards: dict[str, ShardFile] = {}
    for doc_id, (ns, es) in sorted(built.shards.items()):
        if len({n.node_id for n in ns}) != len(ns):
            raise GraphError(f"shard {doc_id[:12]} holds a node twice")
        contribs += [(doc_id, n) for n in ns]
        sf, data = _file(f"shards/{_sha256(doc_id.encode())[:16]}.jsonl",
                         _shard_lines(ns, [stamp(e) for e in es]))
        shards[doc_id] = sf
        files[sf.path] = data
    cross: dict[str, ShardFile] = {}
    for key, es in sorted(built.cross.items()):
        if not re.fullmatch(r"[0-9a-f]{16}", key):
            raise GraphError(f"cross shard key {key!r} is not 16 hex")
        sf, data = _file(f"cross/{key}.jsonl", _edge_lines([stamp(e) for e in es]))
        cross[key] = sf
        files[sf.path] = data
    nodes = merge_contributions(contribs)      # the contributions must agree (kind, attrs)
    gone = [e.model_copy(update={"recorded_to": seq})
            for i, e in sorted(prev.items()) if i not in seen]
    kept = sorted(closed + gone, key=lambda e: (e.edge_id, e.recorded_from))
    history = None
    if kept:
        history, data = _file("history.jsonl", [_json({"edge": e.model_dump(mode="json")})
                                                for e in kept])
        files[history.path] = data
    lex: dict[str, set[str]] = {}
    for n in nodes.values():
        for label in n.labels:
            if k := lexicon_key(label):
                lex.setdefault(k, set()).add(n.node_id)
    lexicon, data = _file("lexicon.json", [_json({k: sorted(v) for k, v in sorted(lex.items())})])
    files[lexicon.path] = data
    pages = None
    if built.pages is not None:
        rows = sorted(built.pages, key=lambda p: p.page_id)
        if len({p.page_id for p in rows}) != len(rows):
            raise GraphError("the build holds a page twice")
        if bad := [p.page_id for p in rows if getattr(nodes.get(p.concept_id), "kind", None)
                   != "concept"]:
            raise GraphError(f"pages of no concept node of the build: {bad[:3]}")
        pages, data = _file("pages.jsonl", [_json(page_row(p)) for p in rows])
        files[pages.path] = data
    manifest = GraphManifest(
        corpus=built.corpus, snapshot=built.snapshot, tables_id=built.tables_id,
        units_id=built.units_id, index_fingerprint=built.index_fingerprint,
        dedup_id=built.dedup_id, predicates_sha256=built.predicates_sha256,
        patterns_sha256=built.patterns_sha256,
        code_version=built.code_version, seq=seq, parent=parent, shards=shards, cross=cross,
        history=history, lexicon=lexicon, pages=pages,
        counts={"nodes": len(nodes), "edges": len(seen), "history": len(kept),
                "shards": len(shards), "cross": len(cross), "labels": len(lex),
                **({"pages": pages.rows} if pages is not None else {})},
        curation=None if built.curation is None else CurationRef(id=built.curation, base=parent))
    mdata = _manifest_bytes(manifest)
    graph_id = _sha256(mdata)
    directory = _build_dir(store_path, graph_id)
    for rel, data in sorted(files.items()):
        _put(directory / rel, data)
    _put(directory / "manifest.json", mdata)
    return graph_id, manifest


def _read_file(directory: Path, f: ShardFile) -> bytes:
    path = directory / f.path
    try:
        data = path.read_bytes()
    except OSError as e:
        raise GraphError(f"{path} is missing or unreadable") from e
    if _sha256(data) != f.sha256:
        raise GraphError(f"{path} has hash {_sha256(data)[:12]}, the manifest says "
                         f"{f.sha256[:12]}")
    if data.count(b"\n") != f.rows:
        raise GraphError(f"{path} does not hold {f.rows} rows")
    return data


def load_graph_manifest(store_path: Path, graph_id: str) -> GraphManifest:
    """The manifest `graph_id`, checked: its hash is the id, it is canonical, and every file it
    lists is there with its hash and row count. Refuses (GraphError) otherwise."""
    directory = _build_dir(store_path, graph_id)
    path = directory / "manifest.json"
    try:
        data = path.read_bytes()
    except OSError as e:
        raise GraphError(f"no graph {graph_id[:12]} under {store_path}/{GRAPH_DIR}") from e
    if _sha256(data) != graph_id:
        raise GraphError(f"{path}: content hash is not the graph id {graph_id[:12]}")
    try:
        m = GraphManifest.model_validate_json(data)
    except ValidationError as e:
        raise GraphError(f"{path}: not a valid graph manifest: {e.errors()[0]['msg']}") from e
    if _manifest_bytes(m) != data:
        raise GraphError(f"{path}: not canonical JSON")
    for f in files_of(m):
        _read_file(directory, f)
    return m


def files_of(m: GraphManifest) -> list[ShardFile]:
    """Every file a manifest lists (its shards, cross shards, lexicon, history, pages)."""
    return [*m.shards.values(), *m.cross.values(), m.lexicon,
            *([m.history] if m.history else []), *([m.pages] if m.pages else [])]


def _pages(directory: Path, m: GraphManifest) -> tuple[Page, ...]:
    if m.pages is None:
        return ()
    try:
        return tuple(page_from_row(json.loads(line))
                     for line in _read_file(directory, m.pages).splitlines())
    except (ValueError, KeyError, TypeError, ValidationError) as e:
        raise GraphError(f"{directory / m.pages.path}: not a pages file: {e}") from e


def load_graph_pages(store_path: Path, graph_id: str) -> tuple[Page, ...]:
    """The pages of build `graph_id` as stored (none for a build without pages)."""
    m = load_graph_manifest(store_path, graph_id)
    return _pages(_build_dir(store_path, graph_id), m)


def _rows(data: bytes, nodes: list[Node], edges: list[Edge]) -> None:
    for line in data.splitlines():
        row = json.loads(line)
        if "node" in row:
            nodes.append(Node.model_validate(row["node"]))
        else:
            edges.append(Edge.model_validate(row["edge"]))


def load_graph(store_path: Path, graph_id: str, *, history: bool = False) -> Graph:
    """The graph `graph_id` in full. Edges are the live ones (shards, then cross, each sorted
    by edge id); with `history=True` the invalidated edges follow, with `recorded_to` set.
    `nodes` are the merged nodes, `contributions` each node's per-document rows."""
    m = load_graph_manifest(store_path, graph_id)
    directory = _build_dir(store_path, graph_id)
    contribs: list[tuple[str, Node]] = []
    edges: list[Edge] = []
    for k in sorted(m.shards):
        nodes: list[Node] = []
        _rows(_read_file(directory, m.shards[k]), nodes, edges)
        contribs += [(k, n) for n in nodes]
    for k in sorted(m.cross):
        _rows(_read_file(directory, m.cross[k]), [], edges)
    if history and m.history:
        _rows(_read_file(directory, m.history), [], edges)
    lex = {k: tuple(v) for k, v in json.loads(_read_file(directory, m.lexicon)).items()}
    by_node: dict[str, list[tuple[str, Node]]] = {}
    for d, n in contribs:               # shards in doc id order
        by_node.setdefault(n.node_id, []).append((d, n))
    return Graph(graph_id=graph_id, manifest=m, nodes=merge_contributions(contribs),
                 edges=tuple(edges), lexicon=lex,
                 contributions={k: tuple(v) for k, v in by_node.items()},
                 pages=_pages(directory, m))


def load_graph_shards(store_path: Path, graph_id: str
                      ) -> tuple[GraphManifest, dict[str, tuple[list[Node], list[Edge]]],
                                 dict[str, list[Edge]]]:
    """The manifest of `graph_id` and its shards as stored, one file at a time: (manifest,
    doc_id -> (node contributions, edges), cross key -> edges). Edges keep their recorded
    time."""
    m = load_graph_manifest(store_path, graph_id)
    directory = _build_dir(store_path, graph_id)
    shards: dict[str, tuple[list[Node], list[Edge]]] = {}
    for doc_id, f in m.shards.items():
        nodes: list[Node] = []
        edges: list[Edge] = []
        _rows(_read_file(directory, f), nodes, edges)
        shards[doc_id] = (nodes, edges)
    cross: dict[str, list[Edge]] = {}
    for key, f in m.cross.items():
        edges = []
        _rows(_read_file(directory, f), [], edges)
        cross[key] = edges
    return m, shards, cross


def read_graph_head(store_path: Path) -> str | None:
    """The graph id in `<store>/graph/HEAD` when it names a build that loads, else None."""
    try:
        graph_id = (Path(store_path) / GRAPH_DIR / "HEAD").read_text(encoding="utf-8").strip()
        load_graph_manifest(store_path, graph_id)
    except (GraphError, OSError, UnicodeDecodeError):
        return None
    return graph_id


def _set_graph_head(store_path: Path, graph_id: str) -> None:
    """Move HEAD to a build that loads. Only the graph merge gate (`gate.py`) calls this."""
    load_graph_manifest(store_path, graph_id)
    write_atomic(Path(store_path) / GRAPH_DIR / "HEAD", f"{graph_id}\n".encode())
