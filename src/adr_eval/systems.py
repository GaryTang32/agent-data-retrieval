"""System registry: a name maps to a builder of one retrieval system over one corpus.

A built system has `retrieve(question) -> [(chunk_id, score)]` (the top 10, best first; a
system with `accepts_as_of` takes `retrieve(question, as_of)` and says with
`applied_as_of(as_of)` which date its search applied, None for none: what a run's row
records as `as_of`),
`chunks` (chunk id -> `Chunk`), `fingerprint`, `w` (the tuned linear weight, or None),
`source` ("loaded" or "built": where its index came from) and `run_config()` (the
"retrieval" block of a run's config).

- `baseline-rrf`, `baseline-linear`: the Phase 0 hybrid index (`HybridIndex`), unchanged.
- `p1-struct`, `p1-struct-bc`, `p1-struct-bc-rr`: the Phase 1 systems of spec §8.1 over the
  structure-led chunks of an evidence store (`adr_store`). The store is ingested into
  `<store_dir>/<corpus>` when it is missing or stale; the index over it is saved under
  `<index_dir>/<corpus>-store-<body|prefix>` and checked by fingerprint like the baseline's.

Tuning (dev split, nDCG@10 of metrics version 2 over evidence groups): `baseline-linear` and
`p1-struct` tune the fusion weight; `p1-struct-bc` tunes `w_bc` in {0, 1, 2, 3} with the
fusion weight; `p1-struct-bc-rr` is tuned exactly as `p1-struct-bc` (without the reranker) and
then reranks. Ties keep the smallest `w_bc`, then the smallest weight. Built with `items`
None (the corpus's golden items file is missing: Phase 4 ruling P56), a Phase 1 system tunes
nothing: it takes the `w_bc` and `w` recorded for it in `PHASE1_TUNING`
(config/phase1_tuning.json, copied from the corpus's committed Phase 1 dev run), its tuning
record says so (`source: "recorded"`, `recorded_run`), and its store snapshot and fingerprint
must equal the recorded run's. No entry is a `RunError`.

With `lexical_only=True` a system keeps only its BM25 channel (no embedding, no reranker; a
Phase 1 system still tunes `w_bc` on BM25 alone): a cheap diagnostic, recorded as such in the
run config; its fingerprint differs from the full system's.

- `p2-identity`, `p2-appl`, `p2-dedup`, `p2-default`: the Phase 2 configurations (Phase 2
  spec §10.1). Each builds `p1-struct-bc` through this registry (its dev tuning gives `w_bc`
  and `w`), requires every committed `p1-struct-bc` retrieval summary of the corpus
  (`PHASE1_SUMMARIES`) to show the same `w`, `w_bc`, store snapshot and fingerprint, copies
  the Phase 1 store to `<p2_store_dir>/<corpus>` (default `.cache/store-p2`) when missing,
  derives the applicability and dedup overlays there when missing, activates `p1-struct-bc`
  with those weights through `adr_store.tools.Tools` (its fingerprint must be the Phase 1
  system's) and searches through `Tools.search` with the configuration's filters and dedup.
  They take `retrieve(question, as_of)`: the configurations with `as_of` search a dated item
  with `Filters(as_of=...)`. They are registered apart (`P2_NAMES`); `NAMES` stays the Phase
  0/1 systems and `ALL_NAMES` is both. With `config["p2_caller"]` (config/eval.json: the
  measured caller `user:auditor`, Phase 2 Task 8) they search through the ACL layer
  (`Tools(acl=True, caller=...)`) as that caller; indexing and the index's chunks stay
  operator calls without it. The caller's access is resolved once at build (a store without
  a fresh ACL snapshot is refused: run `adr acl sync --store <p2 store>`) and recorded in
  the run config (`acl`); every search resolves it again. Without `p2_caller` (None, the
  2A runs and the tests' default) they search without the ACL layer. `p2-identity` never
  uses `p2_caller`: it is every Phase 2 layer off, the ACL layer included, so it keeps the
  Phase 1 matrix-product dense path (the ACL layer's row-exact kernel may differ in the last
  float32 bits) and criterion A5 holds bit for bit.

- `p3-typed` (Phase 3 spec §10.1): no retrieval. It answers a `count_filter` item from the
  typed tables of the p2 store (`<p2_store_dir>/<corpus>`, its promoted `tables/HEAD`): the
  item's generated query, compiled by `tables.engine.from_gold_query`, runs through
  `Tools.query_table` as `config["p2_caller"]` (required; the ACL layer resolves it at build,
  as for the Phase 2 configurations, and again on every call). It never answers from
  chunks; its fingerprint is the tables id. On the gov-tables set (tables mode) it answers the
  generated `TableQuery` with `query_table(**query.to_kwargs())` (`answer_table`). Registered
  apart (`P3_NAMES`); `ALL_NAMES` is every system.

This module is the harness's only entry to `adr_store` for the Phase 0/1 harness modules
(plan, shared rules).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adr_eval import runner
from adr_eval.corpora.base import LoadedCorpus
from adr_eval.golden.tables import TableQuery
from adr_eval.models import Evidence, GoldenItem, GoldQuery
from adr_eval.retrieval.chunker import Chunk
from adr_eval.retrieval.fusion import _GRID, linear
from adr_eval.retrieval.index import _CHANNEL_K, RRF_K, TOP_N, HybridIndex
from adr_eval.retrieval.lexical import BM25Index
from adr_eval.scoring.retrieval_metrics import ndcg_at_k
from adr_store.applicability import Filters

W_BC_GRID = (0, 1, 2, 3)
Groups = dict[str, list[list[Evidence]]]


def _lexical_only_print(fingerprint: str) -> str:
    blob = json.dumps({"index": fingerprint, "channels": ["bm25"]}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _dev_items(items: list[GoldenItem], name: str) -> list[GoldenItem]:
    dev = [i for i in items if i.split == "dev" and i.evidence and i.qtype != "insufficient"]
    if not dev:
        raise runner.RunError(f"{name} needs dev-split items with evidence to tune its weights")
    return sorted(dev, key=lambda i: i.id)


def _ndcg(item: GoldenItem, groups: Groups, chunks: dict[str, Chunk]):
    g = groups.get(item.id) or [[e] for e in item.evidence]
    return lambda ids: ndcg_at_k([chunks[c] for c in ids], g, 10)


# -- baselines --------------------------------------------------------------------------


@dataclass
class BaselineSystem:
    """`baseline-rrf` or `baseline-linear` over the saved Phase 0 index."""

    name: str
    chunks: dict[str, Chunk]
    fingerprint: str
    source: str
    w: float | None = None
    index: HybridIndex | None = None
    bm25: BM25Index | None = None  # lexical-only

    def retrieve(self, question: str) -> list[tuple[str, float]]:
        if self.bm25 is not None:
            return self.bm25.search(question, k=TOP_N)
        return self.index.retrieve(question, self.name, w=self.w)

    def run_config(self) -> dict:
        rrf_ = self.name == "baseline-rrf"
        if self.bm25 is not None:
            return {"fusion": None, "rrf_k": None, "channel_k": _CHANNEL_K, "top_n": TOP_N,
                    "linear_w": None, "lexical_only": True}
        return {"fusion": "rrf" if rrf_ else "linear", "rrf_k": RRF_K if rrf_ else None,
                "channel_k": _CHANNEL_K, "top_n": TOP_N, "linear_w": self.w}


def _baseline(name: str):
    def build(corpus: str, loaded: LoadedCorpus, items: list[GoldenItem], groups: Groups,
              config: dict, *, rebuild: bool = False,
              lexical_only: bool = False) -> BaselineSystem:
        if lexical_only:
            chunk_list = sorted(runner._all_chunks(loaded), key=lambda c: c.chunk_id)
            bm25 = BM25Index()
            bm25.build(chunk_list)
            return BaselineSystem(name, {c.chunk_id: c for c in chunk_list},
                                  _lexical_only_print(runner.expected_fingerprint(loaded)),
                                  "built", bm25=bm25)
        index, source = runner.ensure_index(corpus, loaded, config, rebuild)
        w = runner.tune_w(index, items, groups) if name == "baseline-linear" else None
        return BaselineSystem(name, index.chunks, index.fingerprint, source, w=w, index=index)

    return build


# -- Phase 1 systems --------------------------------------------------------------------


def make_embedding_cache(config: dict):
    """The embedding cache the Phase 1 systems use (tests replace this function)."""
    from adr_store.embedding import EmbeddingCache

    return EmbeddingCache(runner.REPO_ROOT / config.get("embedding_cache_dir", ".cache/emb"))


def make_reranker(config: dict):
    """The cross-encoder of `p1-struct-bc-rr` (tests replace this function)."""
    from adr_store.retrieval.rerank import CrossEncoderReranker

    return CrossEncoderReranker()


def _loaded_reranker(config: dict, name: str):
    """`make_reranker(config)` with its model loaded and hashed; a model that cannot be
    loaded is a `RunError` naming the fix."""
    from adr_store.retrieval.rerank import RerankerUnavailable

    reranker = make_reranker(config)
    try:
        reranker.load()
        reranker.model_hash  # noqa: B018 (hashes the model file now)
    except (RerankerUnavailable, FileNotFoundError) as e:
        raise runner.RunError(f"{e}\nfix: run once online or drop the reranked system "
                              f"({name})") from e
    return reranker


def store_dir(config: dict, corpus: str) -> Path:
    return runner.REPO_ROOT / config.get("store_dir", ".cache/store") / corpus


def _checked_store(path: Path, loaded: LoadedCorpus, again: str):
    """The store at `path` (None without HEAD), refused when another parser or extractor made
    it or a document's stored text differs from the corpus's (`again`: how the fix makes it
    anew, "ingested" or "copied")."""
    from adr_store.records import sha256_text
    from adr_store.store import EXTRACTOR, Store
    from adr_store.structure import PARSER

    if not (path / "HEAD").is_file():
        return None
    store = Store.open(path)
    snap = json.loads((path / "snapshots" / f"{store.snapshot_id}.json").read_bytes())
    if (snap["parser"], snap["extractor"]) != (PARSER, EXTRACTOR):
        raise runner.RunError(
            f"{path}: store made by {snap['parser']} / {snap['extractor']}, the code is "
            f"{PARSER} / {EXTRACTOR}\nfix: remove {path} so that it is {again} again")
    held = set(store.doc_ids())
    differ = [d for d in sorted(d.doc_id for d in loaded.manifest.documents) if d in held
              and store.source(d).text_sha256 != sha256_text(loaded.docs[d].text)]
    if differ:
        raise runner.RunError(
            f"{path}: the stored text of {len(differ)} document(s) differs from the "
            f"corpus's (e.g. {differ[0]}); the corpus's text extraction changed\nfix: "
            f"remove {path} so that it is {again} again")
    return store


def ensure_store(corpus: str, loaded: LoadedCorpus, config: dict):
    """The corpus's evidence store, ingested (through the `adr_store` API) when it is missing
    or its snapshot does not hold exactly the corpus's documents; returns (store, how).

    A store made by another parser or extractor, or holding a document whose text differs
    from the text the corpus gives it (text SHA-256; the store's files are addressed by doc
    id, so it cannot take the new text in place), is refused with the fix: remove it."""
    from adr_store.cli import UNKNOWN_LICENSES, compile_figures
    from adr_store.store import ConformanceError, Store, write_atomic

    path = store_dir(config, corpus)
    want = sorted(d.doc_id for d in loaded.manifest.documents)
    store = _checked_store(path, loaded, "ingested")
    if store is not None and store.doc_ids() == want:
        return store, "loaded"
    store = Store.create(path)
    added, failures = [], []
    for d in sorted(loaded.manifest.documents, key=lambda d: d.doc_id):
        raw = (loaded.root / d.path).read_bytes()
        license = None if d.license.strip().lower() in UNKNOWN_LICENSES else d.license
        try:
            added.append(store.add(loaded.docs[d.doc_id], raw, license=license))
        except ConformanceError as e:
            failures.append(f"{d.path}: {e}")
    if failures:
        raise runner.RunError(f"{path}: {len(failures)} document(s) fail conformance; no "
                              f"snapshot written: {'; '.join(failures[:3])}")
    snapshot = store.commit()
    figures = compile_figures(corpus, snapshot, added, len(want), 0)
    write_atomic(path / "compile" / f"{snapshot}.json",
                 (json.dumps(figures, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return Store.open(path), "ingested"


@dataclass(frozen=True)
class StoreSpec:
    """How a Phase 1 system is set up: the breadcrumb prefix, whether `w_bc` is tuned (else
    0), and the reranker."""

    prefix: bool
    tune_w_bc: bool
    rerank: bool


SPECS = {
    "p1-struct": StoreSpec(prefix=False, tune_w_bc=False, rerank=False),
    "p1-struct-bc": StoreSpec(prefix=True, tune_w_bc=True, rerank=False),
    "p1-struct-bc-rr": StoreSpec(prefix=True, tune_w_bc=True, rerank=True),
}


@dataclass
class StoreSystem:
    name: str
    index: object  # adr_store.retrieval.StoreIndex
    w: float | None
    source: str
    store_path: Path
    tuning: dict = field(default_factory=dict)

    @property
    def chunks(self) -> dict[str, Chunk]:
        return self.index.chunks

    @property
    def fingerprint(self) -> str:
        return self.index.fingerprint

    def retrieve(self, question: str) -> list[tuple[str, float]]:
        return self.index.retrieve(question, fusion="linear", w=self.w)

    def run_config(self) -> dict:
        from adr_store.retrieval.rerank import RERANK_TOP

        s = self.index.settings
        lexical_only = self.index.dense is None
        return {"fusion": None if lexical_only else "linear", "rrf_k": None,
                "channel_k": _CHANNEL_K, "top_n": TOP_N, "linear_w": self.w,
                "w_bc": s.w_bc, "prefix": s.prefix, "rerank": s.rerank,
                "rerank_top": RERANK_TOP if s.rerank else None, "lexical_only": lexical_only,
                "chunker": self.index.chunker, "store": runner._display_path(self.store_path),
                "store_snapshot": self.index.snapshot, "tuning": self.tuning}


def tune_store(index, items: list[GoldenItem], groups: Groups, name: str,
               w_bcs: tuple[int, ...]) -> tuple[int, float | None, dict]:
    """(w_bc, w, record): the grid point maximising mean nDCG@10 (metrics version 2, evidence
    groups) over the dev items; ties keep the smallest `w_bc`, then the smallest `w`. A
    lexical-only index tunes `w_bc` alone (w is None)."""
    dev = _dev_items(items, name)
    ndcgs = [_ndcg(i, groups, index.chunks) for i in dev]
    dense = None if index.dense is None else [index.dense_hits(i.question) for i in dev]
    weights = [None] if dense is None else _GRID
    best = (w_bcs[0], weights[0], float("-inf"))
    for w_bc in w_bcs:
        variant = index.with_settings(w_bc=w_bc) if w_bc != index.settings.w_bc else index
        lex = [variant.lexical_hits(i.question) for i in dev]
        for w in weights:
            if dense is None:
                ranked = [[c for c, _ in hits[:TOP_N]] for hits in lex]
            else:
                ranked = [[c for c, _ in linear(lx, dn, w, top=TOP_N)]
                          for lx, dn in zip(lex, dense, strict=True)]
            mean = sum(f(r) for f, r in zip(ndcgs, ranked, strict=True)) / len(dev)
            if mean > best[2] + 1e-12:
                best = (w_bc, w, mean)
    record = {"split": "dev", "n_items": len(dev), "metric": "ndcg@10", "metrics_version": 2,
              "grid_w_bc": list(w_bcs),
              "grid_w": None if dense is None else {"from": _GRID[0], "to": _GRID[-1],
                                                    "step": 0.05},
              "best_w_bc": best[0], "best_w": best[1], "best_ndcg@10": best[2]}
    return best[0], best[1], record


def _saved_fingerprint(d: Path) -> str | None:
    """The fingerprint in `d/meta.json`, None when there is none (a save of `d` by another
    run can briefly leave no index there)."""
    try:
        return json.loads((d / "meta.json").read_text(encoding="utf-8"))["fingerprint"]
    except FileNotFoundError:
        return None


def _store_system(name: str):
    spec = SPECS[name]

    def build(corpus: str, loaded: LoadedCorpus, items: list[GoldenItem], groups: Groups,
              config: dict, *, rebuild: bool = False, lexical_only: bool = False) -> StoreSystem:
        from adr_store.retrieval import Settings, StoreIndex

        # no golden items: the recorded Phase 1 tuning (Phase 4 P56), looked up before any
        # index work so that a corpus with no entry is refused at once
        entry = recorded_tuning(corpus, name, lexical_only) if items is None else None
        store, _ = ensure_store(corpus, loaded, config)
        base_settings = Settings(w_bc=0, prefix=spec.prefix)
        if lexical_only:
            index, source = StoreIndex.build(store, base_settings, dense=False), "built"
        else:
            cache = make_embedding_cache(config)
            d = runner.REPO_ROOT / config.get("index_dir", ".cache/index") / (
                f"{corpus}-store-{'prefix' if spec.prefix else 'body'}")
            saved = None if rebuild else _saved_fingerprint(d)
            if saved is not None:
                expected = StoreIndex.expected_fingerprint(store, base_settings, cache)
                if saved != expected:
                    raise runner.RunError(
                        f"{d}: saved index fingerprint {saved[:12]} differs from the current "
                        f"store and configuration ({expected[:12]})\nfix: rerun with --rebuild")
                try:
                    index, source = StoreIndex.load(d, cache=cache), "loaded"
                except ValueError as e:
                    raise runner.RunError(f"{e}\nfix: rerun with --rebuild") from e
                if index.fingerprint != expected:  # replaced by another run since the check
                    raise runner.RunError(
                        f"{d}: loaded index fingerprint {index.fingerprint[:12]} differs from "
                        f"the current store and configuration ({expected[:12]})\nfix: rerun "
                        f"with --rebuild")
            else:
                index, source = StoreIndex.build(store, base_settings, cache), "built"
                index.save(d)
        if entry is not None:
            w_bc, w = entry["w_bc"], entry["w"]
            tuning = {**entry["tuning"], "source": "recorded", "ruling": "P56",
                      "recorded_in": runner._display_path(PHASE1_TUNING),
                      "recorded_run": entry["run"]}
        else:
            w_bc, w, tuning = tune_store(index, items, groups, name,
                                         W_BC_GRID if spec.tune_w_bc else (0,))
        reranker = _loaded_reranker(config, name) if spec.rerank and not lexical_only else None
        index = index.with_settings(w_bc=w_bc, rerank=reranker is not None, reranker=reranker)
        if entry is not None:
            _check_recorded_index(entry, index, name, corpus)
        return StoreSystem(name, index, w, source, store.path, tuning)

    return build


PHASE1_TUNING = runner.REPO_ROOT / "config" / "phase1_tuning.json"


def recorded_tuning(corpus: str, name: str, lexical_only: bool = False) -> dict:
    """The entry of `PHASE1_TUNING` for system `name` on `corpus` (Phase 4 ruling P56): the
    `w_bc` and `w` its Phase 1 tuning gave, the run they were copied from (`run`), that run's
    store snapshot, fingerprint and tuning record. Used only when the corpus's golden items
    file is missing; no entry (or no file) is a `RunError`, and so is a lexical-only build
    (the recorded runs are full ones)."""
    golden = runner._display_path(runner.golden_items_path(corpus))
    if lexical_only:
        raise runner.RunError(
            f"{golden}: golden set not found, and a lexical-only {name} has no recorded tuning "
            f"(the recorded Phase 1 runs are full ones; ruling P56)\nfix: restore the golden "
            f"set, or build the full system")
    try:
        recorded = json.loads(PHASE1_TUNING.read_text(encoding="utf-8"))
    except FileNotFoundError:
        recorded = {}
    except ValueError as e:
        raise runner.RunError(f"{runner._display_path(PHASE1_TUNING)}: not valid JSON ({e})"
                              f"\nfix: restore the file from git") from e
    try:
        entry = recorded.get("systems", {}).get(name, {}).get(corpus)
    except AttributeError as e:
        raise runner.RunError(f"{runner._display_path(PHASE1_TUNING)}: malformed ({e})\nfix: "
                              f"restore the file from git") from e
    if entry is None:
        raise runner.RunError(
            f"{golden}: golden set not found, and {runner._display_path(PHASE1_TUNING)} "
            f"records no {name} tuning of {corpus} to use instead (ruling P56)\nfix: restore "
            f"the golden set (`adr-eval golden {corpus} --gen`)")
    missing = [k for k in ("w_bc", "w", "run", "tuning", "store_snapshot", "fingerprint")
               if k not in entry]
    if missing:
        raise runner.RunError(
            f"{runner._display_path(PHASE1_TUNING)}: the {name} entry of {corpus} lacks "
            f"{', '.join(missing)}\nfix: restore the file from git")
    return entry


def _check_recorded_index(entry: dict, index, name: str, corpus: str) -> None:
    """The recorded weights reproduce the measured reference only on the index it was
    measured on: a store snapshot or fingerprint other than the recorded run's is refused."""
    got = {"store_snapshot": index.snapshot, "fingerprint": index.fingerprint}
    differ = [f"{k} {str(entry.get(k))[:12]} recorded, {got[k][:12]} built" for k in got
              if entry.get(k) != got[k]]
    if differ:
        raise runner.RunError(
            f"{entry['run']}: the recorded {name} tuning of {corpus} is of another index: "
            f"{'; '.join(differ)}\nfix: restore the Phase 1 store and index the run was made "
            f"with, or the golden set")


# -- Phase 2 configurations (Phase 2 spec §10.1) ------------------------------------------

P2_REFERENCE = "p1-struct-bc"  # the Phase 1 system whose index and weights they reuse
PHASE1_SUMMARIES = runner.REPO_ROOT / "results" / "phase1" / "run-summaries"
REPINNED_IDS = runner.REPO_ROOT / "config" / "repinned_ids.json"   # Phase 4 ruling P57
RECORDED_CORPORA = ("gov", "research", "bench")  # Phase 1 recorded these; mini is a fixture


@dataclass(frozen=True)
class P2Spec:
    """A Phase 2 configuration: the applicability filters of every search, whether a
    `policy_asof` item's own date replaces them (`Filters(as_of=item.as_of)`), and dedup."""

    filters: Filters
    as_of: bool
    dedup: bool


P2_SPECS = {
    "p2-identity": P2Spec(Filters(include_superseded=True), as_of=False, dedup=False),
    "p2-appl": P2Spec(Filters(), as_of=True, dedup=False),
    "p2-dedup": P2Spec(Filters(include_superseded=True), as_of=False, dedup=True),
    "p2-default": P2Spec(Filters(), as_of=True, dedup=True),
}


def p2_store_dir(config: dict, corpus: str) -> Path:
    """The scratch copy of the corpus's store the Phase 2 systems use (never the Phase 1
    store itself)."""
    return runner.REPO_ROOT / config.get("p2_store_dir", ".cache/store-p2") / corpus


@dataclass
class P2System:
    """A Phase 2 configuration over the p2 store: `p1-struct-bc`'s index and weights, searched
    through `adr_store.tools.Tools` with the configuration's filters and dedup."""

    name: str
    spec: P2Spec
    tools: object  # adr_store.tools.Tools over the p2 store, its active index p1-struct-bc's
    phase1: StoreSystem
    source: str
    applicability: str | None
    dedup: str | None
    recorded: list[str]
    caller: str | None = None
    searcher: object = None  # the Tools that searches: `tools`, or with a caller the ACL layer's
    acl: dict | None = None  # the caller's access at build (ACL snapshot, sequence, view)
    repinned: dict = field(default_factory=dict)  # P57 id pairs applied to `recorded`
    accepts_as_of = True

    def __post_init__(self):
        if self.searcher is None:
            self.searcher = self.tools

    @property
    def w(self) -> float | None:
        return self.phase1.w

    @property
    def chunks(self) -> dict[str, Chunk]:
        return self.tools.active_index().chunks

    @property
    def fingerprint(self) -> str:
        return self.tools.active_index().fingerprint

    def filters_for(self, as_of=None) -> Filters:
        if self.spec.as_of and as_of is not None:
            return Filters(as_of=as_of)
        return self.spec.filters

    def applied_as_of(self, as_of=None):
        """The date the search of `retrieve(question, as_of)` applies (None: the
        configuration's own filters, which name none)."""
        return self.filters_for(as_of).as_of

    def retrieve(self, question: str, as_of=None) -> list[tuple[str, float]]:
        res = self.searcher.search(question, top=TOP_N, filters=self.filters_for(as_of),
                                   dedup=self.spec.dedup)
        return [(h.chunk_id, h.score) for h in res.hits]

    def run_config(self) -> dict:
        return {**self.phase1.run_config(),
                "store": runner._display_path(self.tools.store_path),
                "store_snapshot": self.tools.snapshot,
                "phase1_system": P2_REFERENCE,
                "phase1_store": runner._display_path(self.phase1.store_path),
                "phase1_recorded": self.recorded,
                **({"phase1_repinned": self.repinned} if self.repinned else {}),
                "caller": self.caller, "acl": self.acl,
                "filters": self.spec.filters.to_dict(), "as_of_from_item": self.spec.as_of,
                "applicability": self.applicability,
                "dedup": self.dedup if self.spec.dedup else None,
                "dedup_overlay": self.dedup}


def repinned_ids(corpus: str) -> dict[str, str]:
    """{recorded id: rebuilt id} of `corpus` from `REPINNED_IDS` (Phase 4 ruling P57): the
    Phase 1 store snapshot and `p1-struct-bc` index fingerprint a re-pin of the corpus changed,
    each pair backed by committed retrieval runs that the rebuilt index reproduced. {} for a
    corpus with no entry (or no file)."""
    shown = runner._display_path(REPINNED_IDS)
    try:
        data = json.loads(REPINNED_IDS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise runner.RunError(f"{shown}: not valid JSON ({e})\nfix: restore the file from "
                              f"git") from e
    try:
        ids = data.get("corpora", {}).get(corpus, {}).get("ids", [])
        out = {e["recorded"]: e["rebuilt"] for e in ids}
    except (AttributeError, KeyError, TypeError) as e:
        raise runner.RunError(f"{shown}: malformed entry of {corpus} ({e!r})\nfix: restore "
                              f"the file from git") from e
    if not all(isinstance(x, str) for kv in out.items() for x in kv):
        raise runner.RunError(f"{shown}: malformed entry of {corpus} (ids must be strings)"
                              f"\nfix: restore the file from git")
    return out


def _recorded_ids(corpus: str, cfg: dict) -> tuple[dict, dict[str, str]]:
    """The ids a committed `p1-struct-bc` summary config records (`w`, `w_bc`, store snapshot,
    fingerprint), with the snapshot and fingerprint mapped through `repinned_ids` (P57); and
    the {recorded: rebuilt} pairs that were applied."""
    m = repinned_ids(corpus)
    want = {"w": cfg["w"], "w_bc": cfg["settings"]["w_bc"],
            "store_snapshot": cfg["settings"]["store_snapshot"],
            "fingerprint": cfg["fingerprint"]}
    used = {want[k]: m[want[k]] for k in ("store_snapshot", "fingerprint") if want[k] in m}
    return {k: used.get(v, v) if k in ("store_snapshot", "fingerprint") else v
            for k, v in want.items()}, used


def phase1_summaries(corpus: str) -> list[Path]:
    """The committed `p1-struct-bc` retrieval summaries of `corpus` (dev, then test)."""
    return [path for split in ("dev", "test") for path in sorted(PHASE1_SUMMARIES.glob(
        f"{corpus}-{P2_REFERENCE}-{split}-retrieval-*/retrieval.json"))]


def phase1_fingerprints(corpus: str) -> set[str]:
    """The index fingerprints of the committed `p1-struct-bc` retrieval summaries of
    `corpus` (the Phase 1 index the Phase 2 configurations and probes must search), a
    fingerprint a re-pin changed given as its rebuilt one (`repinned_ids`, P57)."""
    m = repinned_ids(corpus)
    fps = {json.loads(p.read_text(encoding="utf-8"))["config"]["fingerprint"]
           for p in phase1_summaries(corpus)}
    return {m.get(f, f) for f in fps}


def phase1_repinned(corpus: str) -> dict[str, str]:
    """The {recorded: rebuilt} pairs (12-character prefixes) that `_check_recorded` applies to
    the committed summaries of `corpus` (P57); {} when none is applied."""
    used: dict[str, str] = {}
    for path in phase1_summaries(corpus):
        used |= _recorded_ids(corpus, json.loads(path.read_text(encoding="utf-8"))["config"])[1]
    return {a[:12]: b[:12] for a, b in sorted(used.items())}


def index_repinned(corpus: str, fingerprint: str) -> dict[str, str]:
    """`phase1_repinned(corpus)` when `fingerprint` is a rebuilt id of `repinned_ids` (a
    probed index taken as the Phase 1 one through the map, P57), else {}."""
    return phase1_repinned(corpus) if fingerprint in repinned_ids(corpus).values() else {}


def _shown_recorded(value, orig: dict) -> str:
    """A recorded value for a refusal message: a re-pinned id as the id the summary records
    and the one it was re-pinned to (P57)."""
    if value in orig:
        return f"{orig[value]!r} recorded (re-pinned to {value!r}, P57)"
    return f"{value!r} recorded"


def _check_recorded(corpus: str, p1: StoreSystem, lexical_only: bool) -> list[str]:
    """The committed `p1-struct-bc` retrieval summaries of `corpus` that the rebuilt system
    reproduces (`w`, `w_bc`, store snapshot, fingerprint); any other is a `RunError`, and so
    is a corpus of `RECORDED_CORPORA` with none (mini and other fixtures have none). A
    lexical-only build is compared with none (the recorded runs are full ones). A store
    snapshot or fingerprint that a re-pin of the corpus changed is compared as its rebuilt id
    (`repinned_ids`, P57)."""
    if lexical_only:
        return []
    got = {"w": p1.w, "w_bc": p1.index.settings.w_bc, "store_snapshot": p1.index.snapshot,
           "fingerprint": p1.fingerprint}
    checked = []
    paths = phase1_summaries(corpus)
    if not paths and corpus in RECORDED_CORPORA:
        raise runner.RunError(
            f"no committed {P2_REFERENCE} retrieval summary of {corpus} under "
            f"{PHASE1_SUMMARIES} ({corpus}-{P2_REFERENCE}-<split>-retrieval-*/retrieval.json):"
            f" the Phase 2 configurations must reproduce a recorded Phase 1 run\nfix: restore "
            f"results/phase1/run-summaries from git")
    for path in paths:
        cfg = json.loads(path.read_text(encoding="utf-8"))["config"]
        want, used = _recorded_ids(corpus, cfg)
        orig = {v: k for k, v in used.items()}   # rebuilt id -> the id the summary records
        differ = [f"{k} {_shown_recorded(want[k], orig)}, {got[k]!r} rebuilt" for k in want
                  if want[k] != got[k]]
        if differ:
            raise runner.RunError(
                f"{path.parent.name}: the rebuilt {P2_REFERENCE} does not reproduce the "
                f"recorded run: {'; '.join(differ)}\nfix: restore the Phase 1 store and "
                f"index the run was made with")
        checked.append(path.parent.name)
    return checked


def _copy_store(src: Path, path: Path) -> None:
    """Copy the store at `src` to `path` atomically: into `.<name>.part-<pid>` beside it,
    then one rename, so `path` is either missing or a whole copy. A builder whose rename
    finds `path` already there (another one copied it meanwhile) uses that copy; the part
    directory is removed in every case."""
    import os
    import shutil

    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.parent / f".{path.name}.part-{os.getpid()}"
    shutil.rmtree(part, ignore_errors=True)  # left by a killed process of this pid
    try:
        try:
            shutil.copytree(src, part, symlinks=True)
        except OSError as e:
            raise runner.RunError(f"{path}: copying the Phase 1 store {src} failed: {e}") \
                from e
        try:
            os.rename(part, path)
        except OSError as e:
            if not (path / "HEAD").is_file():
                raise runner.RunError(f"{path}: could not move the copy {part} into place: "
                                      f"{e}\nfix: remove {path} so that it is copied again") \
                    from e
            # another builder's whole copy won the race: use it (checked by the caller)
    finally:
        shutil.rmtree(part, ignore_errors=True)


def _p2_store(corpus: str, loaded: LoadedCorpus, config: dict, p1: StoreSystem):
    """The p2 store, copied from the Phase 1 store when missing (`_copy_store`) and checked
    as `ensure_store` checks a store; it must hold the corpus's documents at the snapshot of
    the Phase 1 index."""
    path = p2_store_dir(config, corpus)
    if not (path / "HEAD").is_file():
        if path.exists():
            raise runner.RunError(f"{path}: exists but holds no store (no HEAD)\nfix: remove "
                                  f"{path} so that it is copied again")
        _copy_store(p1.store_path, path)
    store = _checked_store(path, loaded, "copied")
    want = sorted(d.doc_id for d in loaded.manifest.documents)
    if store.doc_ids() != want or store.snapshot_id != p1.index.snapshot:
        raise runner.RunError(
            f"{path}: holds other documents or another snapshot ({store.snapshot_id[:12]}) "
            f"than the Phase 1 store ({p1.index.snapshot[:12]})\nfix: remove {path} so "
            f"that it is copied again")
    return store


def _ensure_overlays(store, idx) -> tuple[str, str]:
    """(applicability overlay id, dedup overlay id) of the p2 store, derived and written
    when missing (write-once, as `adr applicability derive` and `adr dedup build`). While a
    decision set is in force the first is the overlay it reads, which searches filter by."""
    from adr_store import applicability, dedup, handles
    from adr_store.cli import GOV_CONFIG
    from adr_store.retrieval.index import chunk_content_sha256

    app = handles.served_overlay(store.path, store.snapshot_id)
    if app is None:
        overlay, report = applicability.derive(
            store, json.loads(GOV_CONFIG.read_text(encoding="utf-8")))
        applicability.write_overlay(store.path, overlay)
        applicability.write_report(store.path, report)
        app = handles.served_overlay(store.path, store.snapshot_id)
    content = chunk_content_sha256(idx.chunks.values())
    dd = dedup.load_overlay(store.path, store.snapshot_id, idx.chunker, content)
    if dd is None:
        dedup.write_overlay(store.path, dedup.build(list(idx.chunks.values()), idx.snapshot,
                                                    idx.chunker))
        dd = dedup.load_overlay(store.path, store.snapshot_id, idx.chunker, content)
    return app.overlay_id, dd.overlay_id


def _acl_searcher(path: Path, emb: Path, caller: str | None) -> tuple[object, dict | None]:
    """(the Tools that searches as `caller` through the ACL layer, the caller's access now
    as recorded in the run config), or (None, None) without a caller. A denial (no or a
    stale ACL snapshot, an unknown caller) is a RunError before any item is searched."""
    if caller is None:
        return None, None
    from adr_store import acl
    from adr_store.tools import ToolError, Tools

    searcher = Tools(path, emb_cache=emb, acl=True, caller=caller)
    try:
        access = searcher._access()
    except ToolError as e:
        raise runner.RunError(f"{path}: searching as {caller}: {e}\nfix: run `adr acl sync "
                              f"--store {path}` (the ACL snapshot must be for the store's "
                              f"HEAD and at most max_sync_age_s old)") from e
    snap = acl.read_head(path)[1]
    return searcher, {"acl_snapshot": access.acl_snapshot, "sequence": snap.sequence,
                      "synced_at": snap.synced_at.isoformat(), "view": access.view,
                      "principals": list(access.principals),
                      "visible_docs": len(access.docs),
                      "store_docs": len(searcher.store.doc_ids())}


def _p2_system(name: str):
    spec = P2_SPECS[name]

    def build(corpus: str, loaded: LoadedCorpus, items: list[GoldenItem], groups: Groups,
              config: dict, *, rebuild: bool = False, lexical_only: bool = False) -> P2System:
        from adr_store.tools import ToolError, Tools

        p1 = REGISTRY[P2_REFERENCE](corpus, loaded, items, groups, config, rebuild=rebuild,
                                    lexical_only=lexical_only)
        recorded = _check_recorded(corpus, p1, lexical_only)
        store = _p2_store(corpus, loaded, config, p1)
        emb = runner.REPO_ROOT / config.get("embedding_cache_dir", ".cache/emb")
        try:
            tools = Tools(store.path, emb_cache=emb)
            info = tools.index(P2_REFERENCE, lexical_only=lexical_only,
                               w_bc=p1.index.settings.w_bc,
                               weight=None if lexical_only else p1.w)
        except ToolError as e:
            raise runner.RunError(f"{store.path}: {e}") from e
        if info.fingerprint != p1.fingerprint:
            raise runner.RunError(
                f"{store.path}: the index of {P2_REFERENCE} there has fingerprint "
                f"{info.fingerprint[:12]}, the Phase 1 system's is {p1.fingerprint[:12]}\n"
                f"fix: remove {store.path} so that it is copied again")
        app_id, dedup_id = _ensure_overlays(store, tools.active_index())
        # p2-identity is every Phase 2 layer off, the ACL layer included (ruling, Task 8 fix
        # round): it keeps the Phase 1 matrix-product path, so A5 holds bit for bit
        caller = None if name == "p2-identity" else config.get("p2_caller")
        searcher, access = _acl_searcher(store.path, emb, caller)
        return P2System(name, spec, tools, p1, info.source, app_id, dedup_id, recorded,
                        caller=caller, searcher=searcher, acl=access,
                        repinned=phase1_repinned(corpus) if recorded else {})

    return build


# -- Phase 3 ------------------------------------------------------------------------------


@dataclass
class TypedSystem:
    """`p3-typed`: answers a generated query from the typed tables of the p2 store through
    `Tools.query_table` as the configured caller (`tools`: an ACL-layer `Tools`), never from
    chunks; `tables` is the promoted tables id the system was built on."""

    name: str
    corpus: str
    tools: object  # adr_store.tools.Tools(p2_store_dir(config, corpus), acl=True, caller=...)
    tables: str
    acl: dict | None = None  # the caller's access at build (ACL snapshot, sequence, view)
    answers_typed = True
    source = "tables"
    w = None
    chunks: dict = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        return self.tables

    def retrieve(self, question: str) -> list:
        return []

    def answer(self, gq: GoldQuery | None) -> tuple[Any, str | None]:
        """(value, tool error) of the generated query `gq`: its op over the corpus's default
        table with its filters, whatever its `store` says (as `pipeline.exec_match` runs it)
        and ignoring its `as_of`; `count` gives the count, `list` the sorted unique ids,
        `lookup` the one field of the one matching row. A refused query (or none) gives
        value None; so does an answer from another tables build than `tables`. A fail-closed
        denial (`AccessDenied`: a stale ACL, an unknown caller) is no answer to score: it
        propagates and fails the run, as an ACL failure fails a chunk-path run."""
        from adr_store.tables.engine import from_gold_query

        if gq is None:
            return None, None
        return self._query(from_gold_query(gq, self.corpus))

    def answer_table(self, q: TableQuery | None) -> tuple[Any, str | None]:
        """(value, tool error) of a gov-tables query `q` (Phase 3 spec §10.3):
        `query_table(**q.to_kwargs())`, read as `answer` reads a v0.1 query (a bool lookup
        gives true or false, which the exact scorer matches to the gold "yes" or "no")."""
        if q is None:
            return None, None
        return self._query(q.to_kwargs())

    def _query(self, kwargs: dict) -> tuple[Any, str | None]:
        from adr_store.tools import AccessDenied, ToolError

        try:
            res = self.tools.query_table(**kwargs)
        except AccessDenied:
            raise
        except ToolError as e:
            return None, str(e)
        if res.tables != self.tables:
            return None, f"answered from tables {res.tables[:12]}, not {self.tables[:12]}"
        value = {"count": res.count, "list": res.ids}.get(kwargs["op"], res.value)
        return value, ("truncated" if res.truncated else None)

    def manifest(self) -> dict:
        """The manifest of the tables build `tables` (its JSON content)."""
        from adr_store.handles import tables_manifest

        return tables_manifest(self.tools.store_path, self.tables).model_dump(mode="json")

    def run_config(self) -> dict:
        return {"store": runner._display_path(self.tools.store_path),
                "snapshot": self.tools.snapshot, "tables": self.tables,
                "caller": self.tools.caller, "acl": self.acl}


def _typed_system(name: str):
    def build(corpus: str, loaded: LoadedCorpus, items: list[GoldenItem], groups: Groups,
              config: dict, *, rebuild: bool = False, lexical_only: bool = False) -> TypedSystem:
        from adr_store.handles import tables_head
        from adr_store.tables.engine import DEFAULT_TABLE

        if lexical_only:
            raise runner.RunError(f"{name} retrieves nothing: it has no lexical-only form")
        if corpus not in DEFAULT_TABLE:
            raise runner.RunError(f"{name} has no typed tables for {corpus}; expected one of "
                                  f"{', '.join(DEFAULT_TABLE)}")
        caller = config.get("p2_caller")
        if caller is None:
            raise runner.RunError(f"{name} queries the tables as a caller and none is set\nfix: "
                                  f"set p2_caller in config/eval.json (user:auditor)")
        path = p2_store_dir(config, corpus)
        store = _checked_store(path, loaded, "copied")
        if store is None:
            raise runner.RunError(f"{path}: no store\nfix: run a Phase 2 configuration of "
                                  f"{corpus} (it copies the Phase 1 store), then build and "
                                  f"promote its tables")
        if store.doc_ids() != sorted(d.doc_id for d in loaded.manifest.documents):
            raise runner.RunError(f"{path}: holds other documents than the {corpus} corpus\n"
                                  f"fix: remove {path} so that it is copied again")
        emb = runner.REPO_ROOT / config.get("embedding_cache_dir", ".cache/emb")
        tools, access = _acl_searcher(path, emb, caller)
        tables_id = tables_head(path, tools.snapshot)
        if tables_id is None:
            raise runner.RunError(
                f"{path}: no promoted tables for snapshot {tools.snapshot[:12]}\nfix: `adr "
                f"tables build --store {path}` and `adr tables gate --store {path} "
                f"--candidate <tables id>`")
        return TypedSystem(name, corpus, tools, tables_id, acl=access)

    return build


Builder = Callable[..., object]
REGISTRY: dict[str, Builder] = {
    "baseline-rrf": _baseline("baseline-rrf"),
    "baseline-linear": _baseline("baseline-linear"),
    **{name: _store_system(name) for name in SPECS},
}
NAMES = tuple(REGISTRY)  # the Phase 0 and Phase 1 systems
P2_REGISTRY: dict[str, Builder] = {name: _p2_system(name) for name in P2_SPECS}
P2_NAMES = tuple(P2_REGISTRY)
P3_REGISTRY: dict[str, Builder] = {"p3-typed": _typed_system("p3-typed")}
P3_NAMES = tuple(P3_REGISTRY)
ALL_NAMES = (*NAMES, *P2_NAMES, *P3_NAMES)


def build(name: str, corpus: str, loaded: LoadedCorpus, items: list[GoldenItem],
          groups: Groups, config: dict, *, rebuild: bool = False, lexical_only: bool = False):
    """Build the system `name` for `corpus`; `items` are all golden items (dev ones tune;
    None: a Phase 1 system takes its recorded tuning, P56)."""
    builder = REGISTRY.get(name) or P2_REGISTRY.get(name) or P3_REGISTRY.get(name)
    if builder is None:
        raise runner.RunError(f"unknown system {name!r}; expected one of "
                              f"{', '.join(ALL_NAMES)}")
    return builder(corpus, loaded, items, groups, config, rebuild=rebuild,
                   lexical_only=lexical_only)
