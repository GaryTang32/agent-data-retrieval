"""Facets of the navigation tree and their coherence (Phase 5 spec §9.2, §16.1 F1, ruling P16).

**Candidates** (`candidate_facets`): `config/graph/facets.json` lists each corpus's facets in the
order the tree tries them, and which are declared multi-valued.

**Values** come by code from metadata already stored, never from a model; each value carries the
documents it is stated in (its evidence):

- gov: `doc_type`, the applicability envelope's status (codified, final_rule, temporary_rule,
  proposed_rule, notice, guidance), else the Phase 3 `fr_documents.type`; `cfr_part`, the title
  and part of an eCFR document's URI ("33 CFR 117"), else `fr_documents.cfr_parts`; `subpart`,
  an eCFR document's section elements titled "Subpart X"; `agency`, the envelope's issuer;
  `year`, `fr_documents.year` (publication), else the year of the envelope's `valid_from`. Each
  from the document itself.
- research: for a document that is a manifest row's `local_file`, the rows' `topic` and
  `also_in_list` (`topic`), `venue`, `year` and `research` (`group`): stated in the document and
  the manifest; `group` also from the document's own URI, the folder under `research_notes/` or
  a report's file name under `reports/`.
- bench: `source_system`, the rendered document's "Source: <system>" line; `channel`, the title
  of a Slack document (the bench adapter renders a Slack row's channel as its title). From the
  document itself.

**Visibility** (P8). A caller's facet values (`view_facets`) are those of the documents of the
caller's view whose every evidence document is in the view too: a value stated only in a hidden
document (a paper's topic when the manifest is hidden) does not exist for the caller. Coherence is
computed per view, on the view's documents (P16); the committed report is `user:auditor`'s.

**Coherence** (`coherence`, P16), in a scope (a set of documents): non-null on at least
`NON_NULL_MIN` of them; between `VALUES_MIN` and `VALUES_MAX` values; no value on more than
`TOP_SHARE_MAX` of them; values mutually exclusive (at most one per document) unless the facet is
declared multi-valued. `FacetCheck.failed` names the tests failed, in that order. A check made for
the tree also carries the facet's values (`values`, document -> values, restricted to the view)
and whether it is multi-valued, so the tree can test it again in any narrower scope.
"""

from __future__ import annotations

import json
import re
import threading
from collections import Counter, OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from adr_eval.corpora import REPO_ROOT
from adr_store import applicability as ap
from adr_store import handles
from adr_store.curation.model import set_of
from adr_store.curation.state import Ids, serving
from adr_store.graph.model import GraphError
from adr_store.store import Store

FACETS_PATH = REPO_ROOT / "config" / "graph" / "facets.json"
NON_NULL_MIN = 0.90
VALUES_MIN = 2
VALUES_MAX = 50
TOP_SHARE_MAX = 0.80
TESTS = ("non_null", "n_values", "top_share", "exclusive")
ROWS_CACHE = 8
_SUBPART = re.compile(r"^Subpart\s+([A-Z]{1,4})\b")

Values = Mapping[str, tuple[str, ...]]       # doc id -> values
# facet -> doc id -> ((value, the documents stating it), ...)
Rows = dict[str, dict[str, tuple[tuple[str, frozenset[str]], ...]]]


@dataclass(frozen=True)
class FacetCheck:
    facet: str
    scope: str              # "<corpus>:<tree path>" of the scope judged
    non_null: float
    n_values: int
    top_share: float
    exclusive: bool
    ok: bool
    failed: tuple[str, ...]
    multi: bool = False     # declared multi-valued in facets.json
    values: Values = field(default_factory=dict, compare=False, repr=False, hash=False)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("facet", "scope", "non_null", "n_values",
                                              "top_share", "exclusive", "multi", "ok")} | {
            "failed": list(self.failed)}


# -- the candidates ---------------------------------------------------------------------------

def _config(path: Path = FACETS_PATH) -> dict:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        corpora = raw["corpora"]
        out = {c: tuple((f["name"], bool(f["multi"])) for f in fs) for c, fs in corpora.items()}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ValueError(f"{path}: not a valid facet file: {e}") from e
    for c, fs in out.items():
        names = [n for n, _ in fs]
        if len(set(names)) != len(names) or set(names) - set(_EXTRACTORS.get(c, {})):
            raise ValueError(f"{path}: corpus {c!r} repeats a facet or names one without a "
                             f"source ({', '.join(names)})")
    return out


def candidate_facets(corpus: str) -> tuple[str, ...]:
    """The corpus's candidate facets, in `facets.json` order; ValueError for another corpus."""
    return tuple(n for n, _ in _declared(corpus))


def _declared(corpus: str) -> tuple[tuple[str, bool], ...]:
    cfg = _config()
    if corpus not in cfg:
        raise ValueError(f"no facets for corpus {corpus!r} in {FACETS_PATH}")
    return cfg[corpus]


# -- values -----------------------------------------------------------------------------------

def _add(rows: Rows, facet: str, doc: str, value: object, evidence: frozenset[str]) -> None:
    if value is None:
        return
    v = " ".join(str(value).split())
    if not v:
        return
    got = rows.setdefault(facet, {}).setdefault(doc, ())
    if all(v != x for x, _ in got):
        rows[facet][doc] = (*got, (v, evidence))


def _tables(store_path: Path, tables_id: str | None, *names: str) -> dict[str, list]:
    from adr_store.tables import overlay as tables_overlay

    if tables_id is None:
        return {n: [] for n in names}
    tm = tables_overlay.load_manifest(store_path, tables_id)
    have = {t.table for t in tm.tables}
    return {n: tables_overlay.load_rows(store_path, tm, n) if n in have else [] for n in names}


def _gov(store_path: Path, store: Store, tables_id: str | None, curation: str | None,
         dates: str | None) -> Rows:
    rows: Rows = {}
    overlay = ap.load_overlay(store_path, store.snapshot_id, dates, curation=curation)
    fr = {r.doc_id: r.row for r in _tables(store_path, tables_id, "fr_documents")["fr_documents"]}
    for d in store.doc_ids():
        own = frozenset((d,))
        uri = store.source(d).uri
        env = None if overlay is None else overlay.records.get(d)
        row = fr.get(d, {})
        _add(rows, "doc_type", d, (env.status if env is not None else None) or row.get("type"),
             own)
        if m := ap._ECFR_URI.match(uri):
            _add(rows, "cfr_part", d, f"{int(m.group(2))} CFR {m.group(3)}", own)
            for e in store.elements(d):
                if e.type == "section" and (s := _SUBPART.match(e.title or "")):
                    _add(rows, "subpart", d, f"Subpart {s.group(1)}", own)
        for part in row.get("cfr_parts") or ():
            _add(rows, "cfr_part", d, part, own)
        _add(rows, "agency", d, None if env is None else env.issuer, own)
        year = row.get("year")
        if year is None and env is not None and env.valid_from is not None:
            year = env.valid_from.year
        _add(rows, "year", d, year, own)
    return rows


def _research(store_path: Path, store: Store, tables_id: str | None, curation: str | None,
              dates: str | None) -> Rows:
    rows: Rows = {}
    by_file: dict[str, list] = {}
    for r in _tables(store_path, tables_id, "papers")["papers"]:
        if r.row.get("local_file"):
            by_file.setdefault(f"file://{r.row['local_file']}", []).append(r)
    for d in store.doc_ids():
        uri = store.source(d).uri
        own = frozenset((d,))
        for r in by_file.get(uri, ()):
            ev = frozenset((d, r.doc_id))
            row = r.row
            for topic in (row.get("topic"), *(row.get("also_in_list") or ())):
                _add(rows, "topic", d, topic, ev)
            _add(rows, "venue", d, row.get("venue"), ev)
            _add(rows, "year", d, row.get("year"), ev)
            _add(rows, "group", d, row.get("research"), ev)
        path = unquote(uri.removeprefix("file://")).split("/")
        if uri.startswith("file://research_notes/") and len(path) >= 3:
            _add(rows, "group", d, path[1], own)
        elif uri.startswith("file://reports/") and len(path) == 2:
            _add(rows, "group", d, path[1].rsplit(".", 1)[0], own)
    return rows


def _bench(store_path: Path, store: Store, tables_id: str | None, curation: str | None,
           dates: str | None) -> Rows:
    rows: Rows = {}
    for d in store.doc_ids():
        own = frozenset((d,))
        lines = store.text(d).split("\n", 3)
        system = (lines[2].removeprefix("Source: ").strip() or None
                  if len(lines) > 2 and lines[2].startswith("Source: ") else None)
        _add(rows, "source_system", d, system, own)
        if system == "slack" and lines[0].startswith("# "):
            _add(rows, "channel", d, lines[0][2:], own)
    return rows


_READERS = {"gov": _gov, "research": _research, "bench": _bench}
_EXTRACTORS = {"gov": dict.fromkeys(("doc_type", "cfr_part", "subpart", "agency", "year")),
               "research": dict.fromkeys(("topic", "venue", "year", "group")),
               "bench": dict.fromkeys(("source_system", "channel"))}

_LOCK = threading.Lock()
_ROWS: OrderedDict[tuple, Rows] = OrderedDict()


def facet_rows(store_path: Path, corpus: str, snapshot: str, tables_id: str | None,
               *, curation: str | None, dates: str | None = None) -> Rows:
    """Every facet value of every document of `snapshot` with its evidence documents (module
    docstring), the envelopes read from the overlay `dates` of decision set `curation`; cached by
    (store, snapshot, tables id, corpus, curation id, overlay id): what they name never changes."""
    if corpus not in _READERS:
        raise ValueError(f"no facets for corpus {corpus!r}")
    key = (str(Path(store_path).resolve()), snapshot, tables_id, corpus, curation, dates)
    with _LOCK:
        if key in _ROWS:
            _ROWS.move_to_end(key)
            return _ROWS[key]
    rows = _READERS[corpus](Path(store_path), Store.open(store_path, snapshot), tables_id,
                            curation, dates)
    with _LOCK:
        _ROWS[key] = rows
        while len(_ROWS) > ROWS_CACHE:
            _ROWS.popitem(last=False)
    return rows


def _dates(store_path: Path, m) -> dict[str, str | None]:
    """The decision set of the graph manifest `m`, and its overlay, which the graph's units name."""
    curation = set_of(m)
    return {"curation": curation,
            "dates": handles.dates_of(store_path, Ids(curation, m.units_id, None))}


def _head(store_path: Path) -> tuple[str, str | None, dict[str, str | None]]:
    """(the snapshot, the tables id, the decision set with its overlay) the graph in force
    (`curation.state.serving`) was built from, else the store's HEAD and tables/HEAD when none
    loads."""
    from adr_store.graph.overlay import load_graph_manifest
    from adr_store.tables import overlay as tables_overlay

    head = serving(store_path).graph
    if head is not None:
        try:
            m = load_graph_manifest(store_path, head)
            return m.snapshot, m.tables_id, _dates(store_path, m)
        except GraphError:
            pass
    return Store.open(store_path).snapshot_id, tables_overlay.read_head(store_path), {
        "curation": None}


def facet_values(store_path: Path, corpus: str, facet: str) -> dict[str, tuple[str, ...]]:
    """doc id -> the values of `facet` (every document of the snapshot graph/HEAD was built
    from, whoever may see them); ValueError for a facet the corpus does not have."""
    if facet not in candidate_facets(corpus):
        raise ValueError(f"corpus {corpus!r} has no facet {facet!r}; its facets: "
                         f"{', '.join(candidate_facets(corpus))}")
    snapshot, tables_id, dates = _head(store_path)
    rows = facet_rows(store_path, corpus, snapshot, tables_id, **dates).get(facet, {})
    return {d: tuple(v for v, _ in vs) for d, vs in sorted(rows.items())}


def visible_values(rows: Rows, facet: str, docs: frozenset[str]) -> dict[str, tuple[str, ...]]:
    """The values of `facet` of the documents of `docs` whose every evidence document is in
    `docs` (P8)."""
    out = {}
    for d, vs in rows.get(facet, {}).items():
        if d in docs:
            shown = tuple(v for v, ev in vs if ev <= docs)
            if shown:
                out[d] = shown
    return out


# -- coherence --------------------------------------------------------------------------------

def coherence(values: Mapping[str, tuple[str, ...]], docs: frozenset[str], *, multi: bool,
              facet: str = "", scope: str = "") -> FacetCheck:
    """The P16 tests of a facet's `values` over the documents `docs` (module docstring)."""
    n = len(docs)
    held = {d: values[d] for d in docs if values.get(d)}
    counts: Counter = Counter(v for vs in held.values() for v in set(vs))
    non_null = len(held) / n if n else 0.0
    top = max(counts.values(), default=0) / n if n else 0.0
    exclusive = all(len(set(vs)) <= 1 for vs in held.values())
    failed = tuple(t for t, bad in zip(TESTS, (
        non_null < NON_NULL_MIN, not VALUES_MIN <= len(counts) <= VALUES_MAX,
        top > TOP_SHARE_MAX, not (exclusive or multi)), strict=True) if bad)
    return FacetCheck(facet, scope, round(non_null, 6), len(counts), round(top, 6), exclusive,
                      not failed, failed, multi, held)


def view_docs(view) -> frozenset[str]:
    """The documents of a `GraphView`: those whose document node it holds."""
    return frozenset(n.attrs["doc_id"] for n in view.nodes.values() if n.kind == "document")


def checks(rows: Rows, corpus: str, docs: frozenset[str]) -> list[FacetCheck]:
    """Each candidate facet of `corpus`, in order, judged over `docs` at the tree's root with
    the values `docs` may see (`visible_values`)."""
    return [coherence(visible_values(rows, name, docs), docs, multi=multi, facet=name,
                      scope=f"{corpus}:/") for name, multi in _declared(corpus)]


_VIEW_FACETS: OrderedDict[tuple, list[FacetCheck]] = OrderedDict()


def view_facets(store_path: Path, graph, view) -> list[FacetCheck]:
    """The root checks of every candidate facet of the graph's corpus for the caller whose view
    of `graph` is `view` (module docstring), with their values; cached by (store, snapshot,
    tables id, the graph's decision set and its overlay, the view's documents)."""
    m = graph.manifest
    docs = view_docs(view)
    dates = _dates(store_path, m)
    key = (str(Path(store_path).resolve()), m.snapshot, m.tables_id, m.corpus, *dates.values(),
           docs)
    with _LOCK:
        if key in _VIEW_FACETS:
            _VIEW_FACETS.move_to_end(key)
            return _VIEW_FACETS[key]
    out = checks(facet_rows(store_path, m.corpus, m.snapshot, m.tables_id, **dates),
                 m.corpus, docs)
    with _LOCK:
        _VIEW_FACETS[key] = out
        while len(_VIEW_FACETS) > ROWS_CACHE * 2:
            _VIEW_FACETS.popitem(last=False)
    return out


def coherence_report(store_path: Path, corpus: str, *,
                     docs: frozenset[str] | None = None) -> list[FacetCheck]:
    """Each candidate facet judged at the root over `docs` (default: every document of the
    snapshot graph/HEAD was built from that no later version supersedes), passing or not."""
    snapshot, tables_id, dates = _head(store_path)
    if docs is None:
        store = Store.open(store_path, snapshot)
        overlay = ap.load_overlay(store_path, snapshot, dates.get("dates"),
                                  curation=dates["curation"])
        docs = frozenset(d for d in store.doc_ids() if overlay is None or (
            (env := overlay.records.get(d)) is None or env.superseded_by is None))
    return checks(facet_rows(store_path, corpus, snapshot, tables_id, **dates),
                  corpus, docs)
