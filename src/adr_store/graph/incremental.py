"""Incremental graph builds and the T5 update measure (Phase 5 spec §5.4-§5.5, §16.1 T5, P22).

**Incremental builds** (`build_incremental`). Shards are keyed by document, a shard holds its
document's contributions to the nodes it names (`build.contributions`) and the edges whose
evidence lies in it, and ids depend on `doc_id` (content addressing, the Phase 1 invariant), so
an edited document is one removed and one added document (`changed_docs`). The build rebuilds:
- the shard of every added document;
- the shard of every other document holding a contribution whose evidence lies (in part) in a
  removed document, or a contribution of an added document's (a row whose evidence spans
  several documents is in the shard of the first);
- the shard of a document holding an edge to a node whose id the edit makes vanish (an id that
  embeds the document's id or text: a unit, a section, a provision version; a node with
  contributions left elsewhere, such as an agency named in other documents, does not vanish);
- every cross shard whose documents include an added document (the cross shards of removed
  documents disappear), and a cross shard holding an edge to a vanished node.
The builders run on exactly the documents of those shards (`SourceCtx.docs`), plus the
documents of the cross shards to redo; such a document's own shard, recomputed in passing, is
compared with the stored one and rebuilt if it differs. This repeats until nothing more is
rebuilt; every other shard is taken from the previous build as stored, and the merged graph
passes `check_graph`. The pages (`pages.py`: a candidate per concept with a claim; which a
caller sees is chosen per view, at serve time) are a global artifact recomputed on every build:
every build, full or incremental, computes all of them from the merged graph
(`build.graph_pages`), so an incremental build's pages are a full build's. T5 measures locality on
the graph's shard rows only: `UpdateCost.rows_recomputed` counts every row the builders emitted
over all rounds (node contributions plus edges) and `rows_total` the build's shard and cross-shard
rows; the pages are reported beside them, never in either (`pages_total`, all recomputed, and
`pages_changed`, the page ids new or different from the parent's). `seconds` is wall time,
reported only: it never enters an id or a build file. Locality (P22,
`locality_set`): nothing is rebuilt outside the added documents' shards, the shards holding a
contribution touching a changed document or an edge to a vanished node, and the cross shards
touching a changed document or holding an edge to a vanished node.

**T5** (`t5_run`). In a scratch copy of the store, the upstream overlays are rebuilt with no
edit (so upstream drift cannot pose as an incremental failure) and the full graph of that copy
is the base build. Each of `draws` seeded draws (`draw_edits`, seeds `base_seed + i`: 1% of
the eligible documents, rounded up, uniformly) is edited in its own copy (`edit_documents`:
`EDIT_SENTENCE` appended to the last paragraph, the document re-ingested and every upstream
overlay rebuilt with zero model calls), built incrementally from the base and in full, and
judged on identity (the same graph id: byte-identical), locality and the ratio of rows
recomputed to rows in a full build. A document is not eligible (`exclusions`, each with its
reason) when its upstream rebuild would need a model call (procedure units, spec §5.5, or units
a model pass filled) or when no deterministic edit exists for it (a PDF; a Federal Register
document with no abstract or action text; no paragraph element; a stored text that is not the
extraction of its bytes). The store itself is never written.

**Upstream rebuild** (`edit_documents`, in the copy only): a new snapshot with the edited
documents in place of the old (the CLI's `adr ingest`: bytes, `extract_text`, `Store.add`), the
applicability overlay derived again (`adr applicability derive`, under a gov config whose hash
is the old overlay's), one ACL sync cycle when the store has ACL state (`adr acl sync`), the
active index rebuilt for the new snapshot (same system and breadcrumb weight, lexical only: the
graph reads only its chunks, which a dense index of the same system shares) and its dedup
overlay (`adr dedup build`), the tables (`adr tables build`, `--max-calls 0`) and the units
(`adr units build` with HEAD's passes and a `metered_client(0)`) built and made HEAD of the copy
through their merge gates (the tables gate with no gold case; the units gate as a first
promotion, the copy's units/HEAD of the old snapshot removed, its unit-index pin embedded
through `emb_cache`, never the repository's `.cache`). Any failing step raises GraphError
naming it; a step that would need a model call says so; no model is ever called.
"""

from __future__ import annotations

import hashlib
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
    graph_pages,
    load_ctx,
    merged,
    predicates_sha256,
    run_sources,
    shard_key,
)
from adr_store.graph.model import Edge, GraphError, Node, check_graph, load_predicates
from adr_store.graph.overlay import (
    CODE_VERSION,
    BuiltGraph,
    GraphManifest,
    load_graph_pages,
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
    """What an incremental build recomputed: every row (node contribution or edge) the builders
    emitted, over all its rounds, against the shard rows of the whole graph; the shards and
    cross shards it rebuilt; the wall time (reported only); the documents handed to the builders
    (`SourceCtx.docs`; a builder also reads a document an edge's evidence shares with them,
    such as a citing paper's); and, apart from the rows (T5 is on shard rows only), the pages:
    all recomputed globally on every build (`pages_total`), and those new or changed."""

    rows_recomputed: int                  # shard rows: node contributions and edges
    rows_total: int                       # the build's shard and cross-shard rows
    shards_rebuilt: tuple[str, ...]
    cross_rebuilt: tuple[str, ...]
    seconds: float
    docs_processed: tuple[str, ...] = ()
    pages_changed: tuple[str, ...] = ()   # page ids new or changed in this build
    pages_total: int = 0                  # pages in the build: every one recomputed

    @property
    def ratio(self) -> float:
        return self.rows_recomputed / self.rows_total if self.rows_total else 0.0


# -- incremental builds ------------------------------------------------------------------------

def _docs_of(n: Node) -> set[str]:
    """The documents a node row depends on: its evidence's, and a document or section's own."""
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


def _same(nodes: Iterable[Node], edges: Iterable[Edge], stored: tuple[list[Node], list[Edge]]
          ) -> bool:
    return (sorted(map(_canon, nodes)) == sorted(map(_canon, stored[0]))
            and sorted(map(_canon, edges)) == sorted(map(_canon, stored[1])))


def build_incremental(inputs: Inputs, prev_id: str) -> tuple[BuiltGraph, UpdateCost]:
    """The graph of `inputs` built from the build `prev_id` by rebuilding only the shards the
    changed documents reach (module docstring); equal to `build_graph(inputs)`."""
    t0 = time.perf_counter()
    prev_m, prev_shards, prev_cross = load_graph_shards(inputs.store_path, prev_id)
    _compatible(prev_m, inputs)
    changed = changed_docs(prev_m, inputs)
    removed = changed & set(prev_m.shards)
    added = changed - removed
    holders: dict[str, set[str]] = {}          # node id -> shards holding a contribution
    pointing: dict[str, set[str]] = {}         # node id -> shards holding an edge to it
    for d, (ns, es) in prev_shards.items():
        for n in ns:
            holders.setdefault(n.node_id, set()).add(d)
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
    rebuild = set(added) | {d for d, (ns, _) in prev_shards.items() if d not in removed
                            and any(_docs_of(n) & removed for n in ns)}
    redo: set[str] = set()
    emitted_rows = 0
    ctx = load_ctx(inputs)
    while True:
        docs = set(rebuild).union(*(cross_docs[k] for k in redo))
        ctx.docs = frozenset(docs)
        contribs, edges = run_sources(ctx)
        emitted_rows += sum(len(cs) for cs in contribs.values()) + len(edges)
        own: dict[str, list[Edge]] = {}
        for e in edges.values():
            if (d := shard_key(e)) is not None:
                own.setdefault(d, []).append(e)
        grow: set[str] = set()
        for d, cs in contribs.items():  # a contribution of an added document's lands elsewhere
            if d not in docs and any(_docs_of(n) & added for n in cs.values()):
                grow.add(d)
        for d in docs - rebuild:        # a document processed for a cross shard: compare
            if not _same(contribs.get(d, {}).values(), own.get(d, []), prev_shards[d]):
                grow.add(d)
        out = rebuild | removed
        candidates = {n.node_id for d in out if d in prev_shards for n in prev_shards[d][0]}
        present = {i for d in rebuild for i in contribs.get(d, {})}
        vanished = {i for i in candidates - present if not holders[i] - out}
        for i in vanished:
            grow |= pointing.get(i, set()) - removed
        new_redo = redo.union(*(cross_pointing.get(i, set()) for i in vanished))
        if grow <= rebuild and new_redo == redo:
            break
        rebuild |= grow
        redo = new_redo
    shards: Shards = {d: (list(contribs.get(d, {}).values()), own.get(d, [])) for d in rebuild}
    emitted: dict[str, list[Edge]] = {}
    for e in edges.values():
        if shard_key(e) is None:
            emitted.setdefault(cross_key(e), []).append(e)
    cross: dict[str, list[Edge]] = {}
    for k, es in emitted.items():
        if _ev_docs(es[0]) & added or k in redo or k not in prev_cross or not _same(
                [], es, ([], prev_cross[k])):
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
    all_edges = [e for _, es in shards.values() for e in es] + [e for es in cross.values()
                                                                for e in es]
    nodes = merged({d: {n.node_id: n for n in ns} for d, (ns, _) in shards.items()})
    check_graph(nodes, all_edges, load_predicates())
    pages = graph_pages(ctx, nodes, all_edges)        # global: from the merged graph, always
    old = {p.page_id: p for p in load_graph_pages(inputs.store_path, prev_id)}
    pages_changed = tuple(p.page_id for p in sorted(pages, key=lambda p: p.page_id)
                          if old.get(p.page_id) != p)
    built = built_graph(inputs, shards, cross, pages)
    rows_total = sum(len(ns) + len(es) for ns, es in built.shards.values()) + sum(
        len(es) for es in built.cross.values())
    cost = UpdateCost(rows_recomputed=emitted_rows, rows_total=rows_total,
                      shards_rebuilt=tuple(sorted(d for d in rebuild if d in built.shards)),
                      cross_rebuilt=tuple(sorted(rebuilt_cross)),
                      seconds=time.perf_counter() - t0, docs_processed=tuple(sorted(docs)),
                      pages_changed=pages_changed, pages_total=len(pages))
    return built, cost


# -- edits ---------------------------------------------------------------------------------------

_LAST_P_HTML = re.compile(rb"</p\s*>", re.IGNORECASE)


def edit_raw(raw: bytes, fmt: str) -> bytes:
    """The bytes of a document of format `fmt` with `EDIT_SENTENCE` appended to its last
    paragraph: the last `<P>` of eCFR XML, the last `<p>` of HTML, the abstract of a Federal
    Register document (else its action line), the last field of the last CSV record, the last
    non-blank line of markdown or text. Deterministic. GraphError, its message the reason,
    when there is no such paragraph or no deterministic edit (a PDF)."""
    if fmt in ("md", "txt", "csv"):
        text = raw.decode("utf-8")
        body = text.rstrip() if fmt != "csv" else text.rstrip("\r\n")
        if not body.strip():
            raise GraphError(f"{fmt}: empty")
        if fmt == "csv" and body.endswith('"'):
            body = f'{body[:-1]} {EDIT_SENTENCE}"'
        else:
            body = f"{body} {EDIT_SENTENCE}"
        tail = text[len(text.rstrip() if fmt != "csv" else text.rstrip("\r\n")):]
        return (body + tail).encode("utf-8")
    if fmt == "xml":
        at = raw.rfind(b"</P>")
        if at < 0:
            raise GraphError("xml: no <P>")
        return raw[:at] + b" " + EDIT_SENTENCE.encode() + raw[at:]
    if fmt == "html":
        found = list(_LAST_P_HTML.finditer(raw))
        if not found:
            raise GraphError("html: no <p>")
        at = found[-1].start()
        return raw[:at] + b" " + EDIT_SENTENCE.encode() + raw[at:]
    if fmt == "json":
        obj = json.loads(raw)
        field = next((k for k in ("abstract", "action") if isinstance(obj, dict)
                      and isinstance(obj.get(k), str) and obj[k].strip()), None)
        if field is None:
            raise GraphError("json: no abstract or action")
        obj[field] = f"{obj[field].rstrip()} {EDIT_SENTENCE}"
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if fmt == "pdf":
        raise GraphError("format pdf: no deterministic edit")
    raise GraphError(f"format {fmt}: no deterministic edit")


def _model_reasons(store_path: Path) -> dict[str, str]:
    """Documents whose upstream rebuild a model pass would need, with the reason: those
    carrying procedure units (IRM and bench; the procedure pass, spec §5.5), and any carrying
    a unit a model pass filled."""
    from adr_store.units import overlay as units_overlay

    units_id = units_overlay.read_units_head(store_path)
    if units_id is None:
        raise GraphError(f"NO_UNITS: {store_path} has no units/HEAD")
    m = units_overlay.load_units_manifest(store_path, units_id)
    out: dict[str, str] = {}
    for u in units_overlay.load_units(store_path, m):
        if u.type == "procedure":
            out[u.doc_id] = "procedure units"
        elif u.lineage.prompt_version is not None or u.lineage.cache_key_sha256 is not None:
            out.setdefault(u.doc_id, "model-pass units")
    return out


def _edit_refusal(store: Store, doc_id: str) -> str | None:
    """Why `doc_id` has no deterministic edit, or None (`edit_raw`, and its stored text must
    be the extraction of its bytes so the edited bytes re-ingest the same way)."""
    src = store.source(doc_id)
    raw = (store.path / "blobs" / doc_id[:2] / doc_id).read_bytes()
    try:
        edit_raw(raw, src.format)
    except GraphError as e:
        return str(e)
    except ValueError:      # bytes that do not decode or parse as their format
        return f"{src.format}: does not parse"
    try:
        same = extract_text(raw, src.format) == store.text(doc_id)
    except Exception:       # whatever the extractor raised: the bytes are not re-ingestable
        same = False
    return None if same else "stored text is not its extraction"


def exclusions(store_path: Path) -> dict[str, str]:
    """Every document an edit would refuse, with the reason (module docstring)."""
    out = _model_reasons(Path(store_path))
    store = Store.open(store_path)
    for d in store.doc_ids():
        if d not in out and (why := _edit_refusal(store, d)) is not None:
            out[d] = why
    return dict(sorted(out.items()))


def _draw(eligible: list[str], seed: int) -> list[str]:
    if not eligible:
        raise GraphError("no document can be edited deterministically without a model call")
    return sorted(random.Random(seed).sample(eligible, math.ceil(len(eligible) * DRAW_SHARE)))


def draw_edits(store_path: Path, seed: int) -> tuple[list[str], list[tuple[str, str]]]:
    """(drawn, excluded): every document an edit would refuse, as (doc_id, reason) sorted
    (`exclusions`), and 1% of the rest, rounded up, drawn uniformly with `seed` (sorted)."""
    excluded = exclusions(store_path)
    eligible = sorted(set(Store.open(store_path).doc_ids()) - set(excluded))
    return _draw(eligible, seed), list(excluded.items())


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
    Refuses (GraphError, nothing written) a document an edit would refuse (`exclusions`).
    `gov_config` (default corpora/gov/config.json) must hash as the applicability overlay's."""
    store_copy = Path(store_copy)
    if len(set(doc_ids)) != len(doc_ids):
        raise GraphError("a document is listed twice")
    store = Store.open(store_copy)
    old_snapshot = store.snapshot_id
    body = _snapshot_body(store_copy, old_snapshot)
    records = {d["doc_id"]: d["record_sha256"] for d in body["documents"]}
    for d in doc_ids:
        if d not in records:
            raise GraphError(f"{d[:12]} is not in snapshot {old_snapshot[:12]}")
    model = _model_reasons(store_copy)
    for d in doc_ids:
        if (why := model.get(d) or _edit_refusal(store, d)) is not None:
            raise GraphError(f"{d[:12]} cannot be edited ({why}); it is excluded from the draw")
    paths = body.get("paths")
    edited = Store(store_copy, None, {d: h for d, h in records.items() if d not in doc_ids},
                   paths)
    new_ids = []
    for d in doc_ids:
        src = store.source(d)
        new_raw = edit_raw((store_copy / "blobs" / d[:2] / d).read_bytes(), src.format)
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
    """The overlays of the copy's HEAD snapshot, in dependency order, with zero model calls
    (module docstring). Any failing step raises GraphError naming it."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded
    from adr_eval.runner import RunError
    from adr_store import acl, dedup, tools
    from adr_store import applicability as ap
    from adr_store.tables import build as tables_build
    from adr_store.tables import extract as tables_extract
    from adr_store.tables import gate as tables_gate
    from adr_store.tables import overlay as tables_overlay
    from adr_store.units import build as units_build
    from adr_store.units import overlay as units_overlay
    from adr_store.units.gate import units_gate

    def applicability() -> None:
        if ap.load_overlay(path, old_snapshot, curation=None) is None:     # to derive it again
            return
        old = ap.ApplicabilityOverlay.model_validate_json(
            ap.overlay_path(path, old_snapshot).read_bytes())
        if old.config_sha256 is not None and ap.config_sha256(gov_config) != old.config_sha256:
            raise GraphError("the gov config given is not the one the applicability overlay "
                             "was derived under (config_sha256 differs); pass that config")
        overlay, report = ap.derive(Store.open(path), gov_config)
        ap.write_overlay(path, overlay)
        ap.write_report(path, report)

    def acl_sync() -> None:
        if (path / "acl" / "HEAD").is_file():
            acl.sync(path)

    def index_and_dedup() -> None:
        active = path / "index" / "active.json"
        if not active.is_file():
            return
        a = json.loads(active.read_text(encoding="utf-8"))
        # the active index's w_bc is kept whether it came from a tuning record or an
        # override (the copy has no tuning record to read it from); a "system" w_bc is the
        # system's own and is not passed
        tools.Tools(path, emb_cache=emb_cache).index(
            a["system"], lexical_only=True,
            w_bc=a["w_bc"] if a.get("w_bc_from") != "system" else None)
        if (path / "dedup").is_dir():
            idx = tools.Tools(path, emb_cache=emb_cache).active_index()
            dedup.write_overlay(path, dedup.build(list(idx.chunks.values()), idx.snapshot,
                                                  idx.chunker))

    def tables() -> None:
        tables_id = tables_overlay.read_head(path)
        if tables_id is None:
            return
        tm = tables_overlay.load_manifest(path, tables_id)
        res = tables_build.build_tables(path, tm.corpus,
                                        with_extraction=tm.extraction is not None, max_calls=0)
        if not tables_gate.gate(path, res.tables_id, [], 0).promoted:
            raise GraphError("the tables gate refused the rebuilt tables")

    def units() -> None:
        um = units_overlay.load_units_manifest(path, units_overlay.read_units_head(path))
        passes = tuple(sorted(um.passes))
        res = units_build.build_units(path, um.corpus, passes=passes,
                                      client=tables_extract.metered_client(0) if passes
                                      else None)
        # the copy's units/HEAD names a build of the old snapshot: the rebuilt units enter as a
        # first promotion through the units gate (no cases), as a new store's units do
        (path / units_overlay.UNITS_DIR / "HEAD").unlink()

        def no_case(store_path, units_id, case):   # a first promotion evaluates no case
            raise GraphError("no case is evaluated in a first promotion")

        if not units_gate(path, res.units_id, [], 0, hit=no_case,
                          emb=tools.make_embedding_cache(emb_cache)).promoted:
            raise GraphError("the units gate refused the rebuilt units")

    for name, step in (("applicability", applicability), ("acl sync", acl_sync),
                       ("index and dedup", index_and_dedup), ("tables", tables),
                       ("units", units)):
        try:
            step()
        except (BudgetExceeded, ModelError, RunError) as e:
            raise GraphError(f"upstream rebuild, {name}: it would need a model call: "
                             f"{e}") from e
        except GraphError:
            raise
        except Exception as e:  # a failure of any kind: name the step, keep the cause
            raise GraphError(f"upstream rebuild, {name}: {type(e).__name__}: {e}") from e


# -- T5 ------------------------------------------------------------------------------------------

def locality_set(store_path: Path, prev_id: str, new_id: str
                 ) -> tuple[set[str], set[str], frozenset[str]]:
    """(the shards, the cross shards an update from `prev_id` to `new_id` may rebuild under
    P22, the changed documents), from the two builds alone, independently of
    `build_incremental`: the added documents' shards; the shards holding, in either build, a
    contribution whose documents include a changed one, or an edge to a node that vanished
    (in `prev_id`, not in `new_id`); the cross shards whose documents include a changed one or
    that held an edge to a vanished node."""
    pm, ps, pc = load_graph_shards(store_path, prev_id)
    nm, ns, nc = load_graph_shards(store_path, new_id)
    changed = set(pm.shards) ^ set(nm.shards)
    added = set(nm.shards) - set(pm.shards)
    ids = [{n.node_id for xs, _ in s.values() for n in xs} for s in (ps, ns)]
    vanished = ids[0] - ids[1]

    def affected(shards: Shards) -> set[str]:
        return {d for d, (xs, es) in shards.items() if d not in changed and (
            any(_docs_of(n) & changed for n in xs)
            or any(e.src in vanished or e.dst in vanished for e in es))}

    shards = added | affected(ps) | affected(ns)
    cross = {k for k, es in nc.items() if _ev_docs(es[0]) & changed or (
        k in pc and any(e.src in vanished or e.dst in vanished for e in pc[k]))}
    return shards, cross, frozenset(changed)


def t5_run(store_path: Path, scratch: Path, draws: int = 10, base_seed: int = 20261108, *,
           gov_config: Path | dict | None = None) -> dict:
    """T5 over `draws` seeded draws (module docstring), in `scratch` (an empty or new
    directory; the draw copies are removed after each draw): the eligible count and the
    excluded documents with their reasons; per draw the documents drawn and their new ids, rows
    recomputed and in total (shard rows only), the ratio, the shards rebuilt, the pages
    (all recomputed globally: their number, and how many changed), locality and identity, and
    the times; over the draws the median and maximum ratio and whether T5 passed (locality and
    identity in every draw, median ≤ 3%)."""
    store_path, scratch = Path(store_path).resolve(), Path(scratch).resolve()
    if scratch == store_path or store_path in scratch.parents:
        raise GraphError(f"the scratch directory {scratch} is inside the store")
    scratch.mkdir(parents=True, exist_ok=True)
    if any(scratch.iterdir()):
        raise GraphError(f"the scratch directory {scratch} is not empty")
    base = scratch / "base"
    shutil.copytree(store_path, base,
                    ignore=lambda d, names: ["log"] if Path(d) == store_path else [])
    emb = scratch / "emb"
    _rebuild_upstream(base, Store.open(base).snapshot_id, _gov_config(gov_config), emb)
    t = time.perf_counter()
    prev_id, prev_m = write_graph(base, build_graph(graph_inputs(base)), read_graph_head(base))
    base_seconds = time.perf_counter() - t
    excluded = exclusions(base)
    eligible = sorted(set(Store.open(base).doc_ids()) - set(excluded))
    rows: list[dict] = []
    for i in range(draws):
        seed = base_seed + i
        drawn = _draw(eligible, seed)
        copy = scratch / f"draw-{seed}"
        shutil.copytree(base, copy)
        new = edit_documents(copy, drawn, gov_config=gov_config, emb_cache=emb)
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
                     "pages_total": cost.pages_total,
                     "pages_changed": len(cost.pages_changed),
                     "locality_ok": not outside, "outside": outside,
                     "identical": inc_id == full_id, "graph_id": inc_id,
                     "seconds": round(cost.seconds, 3), "full_seconds": round(full_seconds, 3)})
        shutil.rmtree(copy)
    ratios = [r["ratio"] for r in rows]
    median = statistics.median(ratios) if ratios else None
    locality = all(r["locality_ok"] for r in rows)
    identical = all(r["identical"] for r in rows)
    return {"corpus": prev_m.corpus, "base_graph": prev_id, "base_seconds": round(base_seconds, 3),
            "excluded": [{"doc_id": d, "reason": why} for d, why in excluded.items()],
            "eligible": len(eligible), "per_draw": math.ceil(len(eligible) * DRAW_SHARE),
            "draws": rows, "median_ratio": median, "max_ratio": max(ratios) if ratios else None,
            "threshold": T5_MEDIAN_MAX, "locality_ok": locality, "identical": identical,
            "passed": bool(rows) and locality and identical and median <= T5_MEDIAN_MAX}
