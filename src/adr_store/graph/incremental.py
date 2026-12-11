"""Incremental graph builds and the T5 update measure (Phase 5 spec §5.4-§5.5, §16.1 T5, P22).

**Incremental builds** (`build_incremental`). Shards are keyed by document and ids depend on
`doc_id` (content addressing, the Phase 1 invariant), so an edited document is one removed and
one added document (`changed_docs`). The build rebuilds:
- the shard of every added document;
- the shard of every other document that holds a node whose evidence lies (in part) in a removed
  document (its evidence changes), or an edge to such a node whose id the edit makes vanish (a
  node id that embeds the document's id or text: a unit, a section, a provision version);
- the new home of a node that moves shard (a node lives in the shard of the first document of
  its evidence, which can change when a document leaves or joins its evidence);
- every cross shard whose documents include an added document (the cross shards of removed
  documents disappear), and a cross shard holding an edge to a vanished node.
The builders run on the documents those shards need (`SourceCtx.docs`: the rebuilt documents
plus every document in the evidence of a node they hold, so a merged node gets all its
emissions), and the result is checked against the previous build where it can be (a processed
document's edges, a fully processed node, a processed cross shard): a difference rebuilds that
shard too, until nothing more changes. Every other shard is taken from the previous build as
stored, and the whole graph passes `check_graph`. Locality (P22) holds when nothing outside
the changed documents' shards, their neighbours' (as above) and the cross shards touching them
is rebuilt; `UpdateCost` records what was. Its `seconds` is wall time, reported only: it never
enters an id or a build file.

**T5** (`t5_run`). In a scratch copy of the store, the full graph of the current inputs is the
base build; each of `draws` seeded draws (`draw_edits`, seeds `base_seed + i`: 1% of the
documents whose upstream rebuild makes no model call, rounded up, uniformly) is edited in its
own copy (`edit_documents`: `EDIT_SENTENCE` appended to the last paragraph, the document
re-ingested and every upstream overlay rebuilt with zero model calls), built incrementally from
the base and in full, and judged on identity (the same graph id: byte-identical), locality and
the ratio of rows recomputed (nodes plus edges) to rows in a full build. The store itself is
never written.

**Upstream rebuild** (`edit_documents`, in the copy only): a new snapshot with the edited
documents in place of the old (the CLI's `adr ingest`: bytes, `extract_text`, `Store.add`), the
applicability overlay derived again (`adr applicability derive`, under a gov config whose hash
is the old overlay's), one ACL sync cycle when the store has ACL state (`adr acl sync`), the
active index rebuilt for the new snapshot (same system and breadcrumb weight, lexical only: the
graph reads only its chunks, which a dense index of the same system shares) and its dedup
overlay (`adr dedup build`), the tables (`adr tables build`, `--max-calls 0`) and the units
(`adr units build` with HEAD's passes, `--max-calls 0`) built and made HEAD of the copy through
their merge gates (the tables gate with no gold case; the units gate as a first promotion, the
copy's units/HEAD of the old snapshot removed, its unit-index pin embedded through `emb_cache`,
never the repository's `.cache`). A step that would need a model call raises GraphError; no
model is ever called.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import random
import re
import shutil
import statistics
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from adr_eval.corpora import REPO_ROOT
from adr_eval.corpora.base import Document
from adr_eval.corpora.extract import extract_text
from adr_store.graph.build import (
    Inputs,
    build_graph,
    built_graph,
    cross_key,
    graph_inputs,
    home,
    load_ctx,
    predicates_sha256,
    run_sources,
    shard_key,
)
from adr_store.graph.model import Edge, GraphError, Node, check_graph, load_predicates
from adr_store.graph.overlay import (
    CODE_VERSION,
    BuiltGraph,
    GraphManifest,
    load_graph_shards,
    read_graph_head,
    write_graph,
)
from adr_store.store import Store

EDIT_SENTENCE = "This sentence was appended for the Phase 5 update test."
T5_MEDIAN_MAX = 0.03         # spec §16.1 T5: median rows recomputed over the draws
DRAW_SHARE = 0.01            # 1% of the eligible documents per draw, rounded up
GOV_CONFIG = REPO_ROOT / "corpora" / "gov" / "config.json"
_SELF_EVIDENT = ("document", "section")

Shards = dict[str, tuple[list[Node], list[Edge]]]


@dataclass(frozen=True)
class UpdateCost:
    """What an incremental build recomputed: the rows (nodes plus edges) of the shards it
    rebuilt over the rows of the whole graph, which shards and cross shards those were, the
    wall time (reported only), and the documents handed to the builders (`SourceCtx.docs`:
    the rebuilt ones and the evidence documents of the nodes they hold; a builder also reads
    a document an edge's evidence shares with them, such as a citing paper's)."""

    rows_recomputed: int
    rows_total: int
    shards_rebuilt: tuple[str, ...]
    cross_rebuilt: tuple[str, ...]
    seconds: float
    docs_processed: tuple[str, ...] = ()

    @property
    def ratio(self) -> float:
        return self.rows_recomputed / self.rows_total if self.rows_total else 0.0


# -- incremental builds ------------------------------------------------------------------------

def _docs_of(n: Node) -> set[str]:
    """The documents a node depends on: its evidence's, and a document or section's own."""
    own = {n.attrs["doc_id"]} if n.kind in _SELF_EVIDENT else set()
    return own | {r.doc_id for r in n.evidence}


def _ev_docs(e: Edge) -> set[str]:
    return {r.doc_id for r in e.evidence}


def _canon(x: Node | Edge) -> str:
    """A row as it is stored, recorded time left out (`write_graph` stamps it)."""
    if isinstance(x, Edge):
        x = x.model_copy(update={"recorded_from": 0, "recorded_to": None})
    return json.dumps(x.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _unstamped(es: Iterable[Edge]) -> list[Edge]:
    return [e.model_copy(update={"recorded_from": 0, "recorded_to": None}) for e in es]


def changed_docs(prev: GraphManifest, inputs: Inputs) -> frozenset[str]:
    """The documents added to or removed from the store since the build `prev`."""
    now = set(Store.open(inputs.store_path, inputs.snapshot).doc_ids())
    return frozenset(set(prev.shards) ^ now)


def _compatible(prev: GraphManifest, inputs: Inputs) -> None:
    """Refuse (GraphError) a parent built under other code, vocabulary, patterns or corpus:
    every row could differ, so only a full build is right."""
    diffs = [name for name, a, b in (
        ("corpus", prev.corpus, inputs.corpus),
        ("code version", prev.code_version, CODE_VERSION),
        ("predicate file", prev.predicates_sha256, predicates_sha256()),
        ("pattern file", prev.patterns_sha256, inputs.patterns_sha256)) if a != b]
    if diffs:
        raise GraphError(f"the parent build differs in its {', '.join(diffs)}; an incremental "
                         f"build cannot reuse its shards: run a full build")


def build_incremental(inputs: Inputs, prev_id: str) -> tuple[BuiltGraph, UpdateCost]:
    """The graph of `inputs` built from the build `prev_id` by rebuilding only the shards the
    changed documents reach (module docstring); equal to `build_graph(inputs)`."""
    t0 = time.perf_counter()
    prev_m, prev_shards, prev_cross = load_graph_shards(inputs.store_path, prev_id)
    _compatible(prev_m, inputs)
    changed = changed_docs(prev_m, inputs)
    removed = changed & set(prev_m.shards)
    added = changed - removed
    prev_nodes = {n.node_id: n for ns, _ in prev_shards.values() for n in ns}
    prev_home = {n.node_id: d for d, (ns, _) in prev_shards.items() for n in ns}
    hit = {i for i, n in prev_nodes.items() if _docs_of(n) & removed}
    pointing: dict[str, set[str]] = {}         # node id -> shards holding an edge to it
    for d, (_, es) in prev_shards.items():
        for e in es:
            for x in (e.src, e.dst):
                pointing.setdefault(x, set()).add(d)
    cross_docs = {k: _ev_docs(es[0]) for k, es in prev_cross.items()}
    gone = {k for k, ds in cross_docs.items() if ds & removed}
    cross_pointing: dict[str, set[str]] = {}
    for k, es in prev_cross.items():
        if k not in gone:
            for e in es:
                for x in (e.src, e.dst):
                    cross_pointing.setdefault(x, set()).add(k)
    # a hit node's shard changes; an edge to it only if its id vanishes (judged after a run)
    rebuild = set(added) | {prev_home[i] for i in hit} - removed
    redo: set[str] = set()
    need = set(hit)                  # node ids whose every emitting document must be processed
    ctx = load_ctx(inputs)
    while True:
        need |= {n.node_id for d in rebuild - added for n in prev_shards[d][0]}
        docs = set(rebuild).union(*(cross_docs[k] for k in redo))
        for i in need:
            docs |= _docs_of(prev_nodes[i]) - removed
        ctx.docs = frozenset(docs)
        nodes, edges = run_sources(ctx)
        grow: set[str] = set()
        more: set[str] = set()
        vanished = hit - set(nodes)  # every emitter of a hit node was processed
        for i in vanished:
            grow |= pointing.get(i, set()) - removed
        new_redo = redo.union(*(cross_pointing.get(i, set()) for i in vanished))
        for n in nodes.values():
            i, h, was = n.node_id, home(n), prev_home.get(n.node_id)
            if i in prev_nodes and not (_docs_of(prev_nodes[i]) - removed) <= docs:
                if _docs_of(n) & added:
                    more.add(i)      # a node of an added document also emitted elsewhere
                continue             # emitted in part: judged once its documents are processed
            if was is not None and was != h and was not in removed:
                grow.add(was)        # it leaves its old shard
            if h in rebuild:
                continue
            if (_docs_of(n) & added or i in hit or was != h
                    or _canon(n) != _canon(prev_nodes[i])):
                grow.add(h)
        own: dict[str, list[str]] = {}
        for e in edges.values():
            d = shard_key(e)
            if d is not None and d in docs and d not in rebuild:
                own.setdefault(d, []).append(_canon(e))
        for d in docs - rebuild - added:   # a processed document's edges are all emitted
            if sorted(own.get(d, [])) != sorted(_canon(e) for e in prev_shards[d][1]):
                grow.add(d)
            if any(n.node_id not in nodes and _docs_of(n) - removed <= docs
                   for n in prev_shards[d][0]):
                grow.add(d)                # a node every emitter of which was processed is gone
        if grow <= rebuild and more <= need and new_redo == redo:
            break
        rebuild |= grow
        need |= more
        redo = new_redo
    shards: Shards = {}
    for n in nodes.values():
        p = prev_nodes.get(n.node_id)
        if (h := home(n)) in rebuild and (p is None or _docs_of(p) - removed <= docs):
            shards.setdefault(h, ([], []))[0].append(n)   # a node emitted in part stays put
    emitted: dict[str, list[Edge]] = {}
    for e in edges.values():
        d = shard_key(e)
        if d is None:
            emitted.setdefault(cross_key(e), []).append(e)
        elif d in rebuild:
            shards.setdefault(d, ([], []))[1].append(e)
    cross: dict[str, list[Edge]] = {}
    for k, es in emitted.items():
        ds = _ev_docs(es[0])
        if ds & added or k in redo or k not in prev_cross or (
                sorted(map(_canon, es)) != sorted(map(_canon, prev_cross[k]))):
            cross[k] = es
    rebuilt_cross = set(cross)
    for k, ds in cross_docs.items():   # a processed cross shard no longer emitted is gone
        if k not in gone and k not in emitted and (k in redo or ds & docs):
            gone.add(k)
    for d, (ns, es) in prev_shards.items():
        if d not in rebuild and d not in removed:
            shards[d] = (ns, _unstamped(es))
    for k, es in prev_cross.items():
        if k not in gone and k not in cross:
            cross[k] = _unstamped(es)
    all_nodes: dict[str, Node] = {}
    for ns, _ in shards.values():
        for n in ns:
            if all_nodes.setdefault(n.node_id, n) is not n:
                raise GraphError(f"incremental build: node {n.node_id!r} is in two shards")
    all_edges = [e for _, es in shards.values() for e in es] + [e for es in cross.values()
                                                                for e in es]
    check_graph(all_nodes, all_edges, load_predicates())
    built = built_graph(inputs, shards, cross)
    rows_total = sum(len(ns) + len(es) for ns, es in built.shards.values()) + sum(
        len(es) for es in built.cross.values())
    rows = sum(len(built.shards[d][0]) + len(built.shards[d][1]) for d in rebuild
               if d in built.shards) + sum(len(built.cross[k]) for k in rebuilt_cross)
    cost = UpdateCost(rows_recomputed=rows, rows_total=rows_total,
                      shards_rebuilt=tuple(sorted(d for d in rebuild if d in built.shards)),
                      cross_rebuilt=tuple(sorted(rebuilt_cross)),
                      seconds=time.perf_counter() - t0, docs_processed=tuple(sorted(docs)))
    return built, cost


# -- edits ---------------------------------------------------------------------------------------

def _edit_text_end(text: str) -> str:
    """`text` with the sentence appended to its last line that is not blank."""
    body = text.rstrip()
    if not body:
        raise GraphError("no paragraph to append to: the document is empty")
    return f"{body} {EDIT_SENTENCE}{text[len(body):]}"


def _edit_pdf(raw: bytes) -> bytes:
    """An incremental update (the original bytes, then new objects) drawing the sentence in
    Helvetica at the foot of the last page, after its content: `extract_text` gives it as the
    last line of the text."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

    if not raw.startswith(b"%PDF"):
        raise GraphError("not a PDF file: its bytes cannot be edited as one")
    w = PdfWriter(PdfReader(io.BytesIO(raw)), incremental=True)
    page = w.pages[-1]
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica"),
                             NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})
    res = page.get("/Resources")
    res = DictionaryObject(res.get_object()) if res is not None else DictionaryObject()
    fonts = res.get("/Font")
    fonts = DictionaryObject(fonts.get_object()) if fonts is not None else DictionaryObject()
    fonts[NameObject("/FADRedit")] = w._add_object(font)
    res[NameObject("/Font")] = fonts
    page[NameObject("/Resources")] = res
    stream = DecodedStreamObject()
    stream.set_data(f"q BT /FADRedit 8 Tf 36 20 Td ({EDIT_SENTENCE}) Tj ET Q".encode("ascii"))
    contents = ArrayObject()
    if "/Contents" in page:
        old = page.raw_get("/Contents")
        if isinstance(old.get_object(), ArrayObject):
            contents.extend(old.get_object())
        else:
            contents.append(old)
    contents.append(w._add_object(stream))
    page[NameObject("/Contents")] = contents
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


_LAST_P_HTML = re.compile(rb"</p\s*>", re.IGNORECASE)


def edit_raw(raw: bytes, fmt: str) -> bytes:
    """The bytes of a document of format `fmt` with `EDIT_SENTENCE` appended to its last
    paragraph: the last `<P>` of eCFR XML, the last `<p>` of HTML, the abstract of a Federal
    Register document (else its action line), the last field of the last CSV record, the last
    non-blank line of markdown or text, a last line on the last page of a PDF. Deterministic;
    GraphError when the document has no such paragraph."""
    if fmt in ("md", "txt"):
        return _edit_text_end(raw.decode("utf-8")).encode("utf-8")
    if fmt == "csv":
        text = raw.decode("utf-8")
        body = text.rstrip("\r\n")
        if not body:
            raise GraphError("no paragraph to append to: the CSV file is empty")
        if body.endswith('"'):
            body = f'{body[:-1]} {EDIT_SENTENCE}"'
        else:
            body = f"{body} {EDIT_SENTENCE}"
        return (body + text[len(body):]).encode("utf-8")
    if fmt == "xml":
        at = raw.rfind(b"</P>")
        if at < 0:
            raise GraphError("no paragraph to append to: no <P> element")
        return raw[:at] + b" " + EDIT_SENTENCE.encode() + raw[at:]
    if fmt == "html":
        found = list(_LAST_P_HTML.finditer(raw))
        if not found:
            raise GraphError("no paragraph to append to: no <p> element")
        at = found[-1].start()
        return raw[:at] + b" " + EDIT_SENTENCE.encode() + raw[at:]
    if fmt == "json":
        obj = json.loads(raw)
        field = next((k for k in ("abstract", "action") if isinstance(obj, dict)
                      and isinstance(obj.get(k), str) and obj[k].strip()), None)
        if field is None:
            raise GraphError("no paragraph to append to: no abstract or action text")
        obj[field] = f"{obj[field].rstrip()} {EDIT_SENTENCE}"
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if fmt == "pdf":
        return _edit_pdf(raw)
    raise GraphError(f"no edit for format {fmt!r}")


def _model_docs(store_path: Path) -> list[str]:
    """The documents whose upstream rebuild a model pass would need: those carrying procedure
    units (IRM and bench; the procedure pass, spec §5.5), and any unit a model pass filled."""
    from adr_store.units import overlay as units_overlay

    units_id = units_overlay.read_units_head(store_path)
    if units_id is None:
        raise GraphError(f"NO_UNITS: {store_path} has no units/HEAD")
    m = units_overlay.load_units_manifest(store_path, units_id)
    return sorted({u.doc_id for u in units_overlay.load_units(store_path, m)
                   if u.type == "procedure" or u.lineage.prompt_version is not None
                   or u.lineage.cache_key_sha256 is not None})


def draw_edits(store_path: Path, seed: int) -> tuple[list[str], list[str]]:
    """(drawn, excluded): the documents a model pass would need excluded (`_model_docs`), and
    1% of the rest, rounded up, drawn uniformly with `seed` (both sorted)."""
    excluded = _model_docs(Path(store_path))
    eligible = sorted(set(Store.open(store_path).doc_ids()) - set(excluded))
    if not eligible:
        raise GraphError(f"{store_path}: no document can be edited without a model call")
    k = math.ceil(len(eligible) * DRAW_SHARE)
    return sorted(random.Random(seed).sample(eligible, k)), excluded


def _gov_config(gov_config: Path | dict | None) -> dict:
    if isinstance(gov_config, dict):
        return gov_config
    path = GOV_CONFIG if gov_config is None else Path(gov_config)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise GraphError(f"cannot read the gov config {path}: {e}") from e


def _snapshot_body(store_path: Path, snapshot: str) -> dict:
    return json.loads((Path(store_path) / "snapshots" / f"{snapshot}.json").read_text(
        encoding="utf-8"))


def edit_documents(store_copy: Path, doc_ids: list[str], *,
                   gov_config: Path | dict | None = None,
                   emb_cache: Path | None = None) -> list[str]:
    """Edit `doc_ids` in the store `store_copy` (a scratch copy: it is rewritten) and rebuild
    everything upstream of the graph there (module docstring); the new doc ids, in order.
    `gov_config` (default corpora/gov/config.json) must hash as the applicability overlay's."""
    store_copy = Path(store_copy)
    if len(set(doc_ids)) != len(doc_ids):
        raise GraphError("a document is listed twice")
    store = Store.open(store_copy)
    model = set(_model_docs(store_copy)) & set(doc_ids)
    if model:
        raise GraphError(f"{len(model)} document(s) carry procedure units or units a model "
                         f"pass made; their rebuild would need a model call (excluded from "
                         f"the draw): {', '.join(sorted(d[:12] for d in model))}")
    old_snapshot = store.snapshot_id
    body = _snapshot_body(store_copy, old_snapshot)
    records = {d["doc_id"]: d["record_sha256"] for d in body["documents"]}
    paths = body.get("paths")
    for d in doc_ids:
        if d not in records:
            raise GraphError(f"{d[:12]} is not in snapshot {old_snapshot[:12]}")
    edited = Store(store_copy, None, {d: h for d, h in records.items() if d not in doc_ids},
                   paths)
    new_ids = []
    for d in doc_ids:
        src = store.source(d)
        raw = (store_copy / "blobs" / d[:2] / d).read_bytes()
        try:
            same = extract_text(raw, src.format) == store.text(d)
        except Exception as e:  # whatever the extractor raised: the bytes are not re-ingestable
            raise GraphError(f"{d[:12]}: its bytes do not extract as {src.format}: "
                             f"{type(e).__name__}: {e}") from e
        if not same:
            raise GraphError(f"{d[:12]}: its stored text is not the extraction of its bytes; it "
                             f"cannot be re-ingested")
        new_raw = edit_raw(raw, src.format)
        new_id = hashlib.sha256(new_raw).hexdigest()
        version = (f"sha256:{new_id[:12]}" if src.source_version == f"sha256:{d[:12]}"
                   else src.source_version)
        edited.add(Document(new_id, extract_text(new_raw, src.format), src.format, version,
                            src.uri), new_raw, license=src.license)
        new_ids.append(new_id)
        if paths is not None:
            paths = {p: new_id if x == d else x for p, x in paths.items()}
    edited.commit(paths=paths)
    _rebuild_upstream(store_copy, old_snapshot, _gov_config(gov_config),
                      emb_cache if emb_cache is not None else store_copy / ".emb")
    return new_ids


def _rebuild_upstream(path: Path, old_snapshot: str, gov_config: dict, emb_cache: Path) -> None:
    """The overlays of the copy's new HEAD snapshot, in dependency order, with zero model
    calls; a step that would need one raises GraphError."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded
    from adr_eval.runner import RunError
    from adr_store import acl, dedup, tools
    from adr_store import applicability as ap
    from adr_store.tables import build as tables_build
    from adr_store.tables import gate as tables_gate
    from adr_store.tables import overlay as tables_overlay
    from adr_store.units import build as units_build
    from adr_store.units import overlay as units_overlay
    from adr_store.units.gate import units_gate

    if ap.load_overlay(path, old_snapshot) is not None:
        old = ap.ApplicabilityOverlay.model_validate_json(
            ap.overlay_path(path, old_snapshot).read_bytes())
        if old.config_sha256 is not None and ap.config_sha256(gov_config) != old.config_sha256:
            raise GraphError("the gov config given is not the one the applicability overlay "
                             "was derived under (config_sha256 differs); pass that config")
        overlay, report = ap.derive(Store.open(path), gov_config)
        ap.write_overlay(path, overlay)
        ap.write_report(path, report)
    if (path / "acl" / "HEAD").is_file():
        acl.sync(path)
    active = path / "index" / "active.json"
    if active.is_file():
        a = json.loads(active.read_text(encoding="utf-8"))
        t = tools.Tools(path, emb_cache=emb_cache)
        t.index(a["system"], lexical_only=True,
                w_bc=a["w_bc"] if a.get("w_bc_from") == "override" else None)
        if (path / "dedup").is_dir():
            idx = tools.Tools(path, emb_cache=emb_cache).active_index()
            dedup.write_overlay(path, dedup.build(list(idx.chunks.values()), idx.snapshot,
                                                  idx.chunker))
    try:
        tables_id = tables_overlay.read_head(path)
        if tables_id is not None:
            tm = tables_overlay.load_manifest(path, tables_id)
            res = tables_build.build_tables(path, tm.corpus,
                                            with_extraction=tm.extraction is not None,
                                            max_calls=0)
            if not tables_gate.gate(path, res.tables_id, [], 0).promoted:
                raise GraphError("the tables gate refused the rebuilt tables")
        um = units_overlay.load_units_manifest(path, units_overlay.read_units_head(path))
        res = units_build.build_units(path, um.corpus, passes=tuple(sorted(um.passes)))
    except (BudgetExceeded, ModelError, RunError) as e:
        raise GraphError(f"the upstream rebuild would need a model call: {e}") from e
    # the copy's units/HEAD names a build of the old snapshot: the rebuilt units enter as a
    # first promotion through the units gate (no cases), as a new store's units do
    (path / units_overlay.UNITS_DIR / "HEAD").unlink()

    def no_case(store_path, units_id, case):   # a first promotion evaluates no case
        raise GraphError("no case is evaluated in a first promotion")

    if not units_gate(path, res.units_id, [], 0, hit=no_case,
                      emb=tools.make_embedding_cache(emb_cache)).promoted:
        raise GraphError("the units gate refused the rebuilt units")


# -- T5 ------------------------------------------------------------------------------------------

def _affected(shards: Shards, changed: set[str], touched: set[str]) -> set[str]:
    """Unchanged documents whose shard holds a node in `touched`, or an edge whose evidence
    is in a changed document or whose endpoint is in `touched`."""
    out = set()
    for d, (ns, es) in shards.items():
        if d in changed:
            continue
        if any(n.node_id in touched for n in ns) or any(
                _ev_docs(e) & changed or e.src in touched or e.dst in touched for e in es):
            out.add(d)
    return out


def locality_set(store_path: Path, prev_id: str, new_id: str
                 ) -> tuple[set[str], set[str], frozenset[str]]:
    """(the shards, the cross shards an update from `prev_id` to `new_id` may rebuild under
    P22, the changed documents): the added documents' shards, the shards of the documents that
    hold a node whose evidence is (in part) in a changed document or an edge whose evidence or
    endpoint is, in either build, and the cross shards whose documents include a changed one.
    Computed from the two builds alone, independently of `build_incremental`."""
    pm, ps, _ = load_graph_shards(store_path, prev_id)
    nm, ns, nc = load_graph_shards(store_path, new_id)
    changed = set(pm.shards) ^ set(nm.shards)
    added = set(nm.shards) - set(pm.shards)
    touched = {n.node_id for s in (ps, ns) for xs, _ in s.values() for n in xs
               if _docs_of(n) & changed}
    shards = added | _affected(ps, changed, touched) | _affected(ns, changed, touched)
    cross = {k for k, es in nc.items() if _ev_docs(es[0]) & changed}
    return shards, cross, frozenset(changed)


def t5_run(store_path: Path, scratch: Path, draws: int = 10, base_seed: int = 20261108, *,
           gov_config: Path | dict | None = None) -> dict:
    """T5 over `draws` seeded draws (module docstring), in `scratch` (an empty or new
    directory; the draw copies are removed after each draw): per draw the documents drawn and
    their new ids, rows recomputed and in total, the ratio, the shards rebuilt, locality and
    identity, and the times; over the draws the median and maximum ratio and whether T5
    passed (locality and identity in every draw, median ≤ 3%)."""
    store_path, scratch = Path(store_path).resolve(), Path(scratch).resolve()
    if scratch == store_path or store_path in scratch.parents:
        raise GraphError(f"the scratch directory {scratch} is inside the store")
    scratch.mkdir(parents=True, exist_ok=True)
    if any(scratch.iterdir()):
        raise GraphError(f"the scratch directory {scratch} is not empty")
    base = scratch / "base"
    shutil.copytree(store_path, base,
                    ignore=lambda d, names: ["log"] if Path(d) == store_path else [])
    t = time.perf_counter()
    prev_id, prev_m = write_graph(base, build_graph(graph_inputs(base)), read_graph_head(base))
    base_seconds = time.perf_counter() - t
    rows: list[dict] = []
    excluded: list[str] = []
    for i in range(draws):
        seed = base_seed + i
        drawn, excluded = draw_edits(base, seed)
        copy = scratch / f"draw-{seed}"
        shutil.copytree(base, copy)
        new = edit_documents(copy, drawn, gov_config=gov_config, emb_cache=scratch / "emb")
        inputs = graph_inputs(copy)
        inc, cost = build_incremental(inputs, prev_id)
        t = time.perf_counter()
        full = build_graph(inputs)
        full_seconds = time.perf_counter() - t
        inc_id, _ = write_graph(copy, inc, prev_id)
        full_id, _ = write_graph(copy, full, prev_id)
        allowed, allowed_cross, _ = locality_set(copy, prev_id, full_id)
        outside = sorted(set(cost.shards_rebuilt) - allowed) + sorted(
            set(cost.cross_rebuilt) - allowed_cross)
        rows.append({"seed": seed, "drawn": drawn, "new": new, "ratio": cost.ratio,
                     "rows_recomputed": cost.rows_recomputed, "rows_total": cost.rows_total,
                     "shards_rebuilt": list(cost.shards_rebuilt),
                     "cross_rebuilt": list(cost.cross_rebuilt),
                     "docs_processed": len(cost.docs_processed),
                     "locality_ok": not outside, "outside": outside,
                     "identical": inc_id == full_id, "graph_id": inc_id,
                     "seconds": round(cost.seconds, 3), "full_seconds": round(full_seconds, 3)})
        shutil.rmtree(copy)
    ratios = [r["ratio"] for r in rows]
    median = statistics.median(ratios) if ratios else None
    locality = all(r["locality_ok"] for r in rows)
    identical = all(r["identical"] for r in rows)
    eligible = len(Store.open(base).doc_ids()) - len(excluded)
    return {"corpus": prev_m.corpus, "base_graph": prev_id, "base_seconds": round(base_seconds, 3),
            "excluded": excluded, "eligible": eligible,
            "per_draw": math.ceil(eligible * DRAW_SHARE), "draws": rows,
            "median_ratio": median, "max_ratio": max(ratios) if ratios else None,
            "threshold": T5_MEDIAN_MAX, "locality_ok": locality, "identical": identical,
            "passed": bool(rows) and locality and identical and median <= T5_MEDIAN_MAX}
