"""Which files a full export is made of (Phase 6B spec §6.3): what the store's current ids name, and
nothing else.

`parts` reads the ids once, checks every build they name by its hashes, and refuses a store whose
parts are damaged or do not belong together: an export of it could not be read back, or would be an
export of something else than what the store serves. `full_files` lists the files. Logs, indexes,
caches and builds that no current id names are not among them.

**`store_files`** may hold only the kinds of `is_store_file`: heads, manifests, reports, the state
of the curation, the stewards and the owner's access files. The rest is records, and records are
rows. A file that mixes a header and rows (validity, duplicates, the access list) keeps its header
there, under its path with `#header`."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from adr_store import acl
from adr_store import applicability as ap
from adr_store.curation.model import CurationRef, read_stewards
from adr_store.curation.state import CURATION_DIR, Base, Ids, load_set, read_state, serving_base
from adr_store.dedup import OVERLAY_DIR as DEDUP_DIR
from adr_store.exchange.codec import shard_path
from adr_store.exchange.model import ExchangeError
from adr_store.graph import overlay as graph_overlay
from adr_store.graph.overlay import GraphManifest
from adr_store.store import Store
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.overlay import Manifest
from adr_store.tool_catalog import tools_dir
from adr_store.units import overlay as units_overlay
from adr_store.units.overlay import UnitsManifest

BINDINGS_DIR = "bindings"     # `bindings.manifest` has it too, but loads the rule compiler
HEADER = "#header"
ACCESS_FILES = ("access/directory.json", "access/policy.json")
HEADS = ("HEAD", "acl/HEAD", "tables/HEAD", "units/HEAD", "graph/HEAD", "curation/HEAD")
PASS_REPORT = "procedure-pass-report.json"
_ID, _ID16 = "[0-9a-f]{64}", "[0-9a-f]{16}"
_NAMED = rf"[a-z][a-z0-9_]*-v[0-9]+-{_ID16}"
_STORE_FILE = re.compile("|".join((
    *map(re.escape, (*HEADS, *ACCESS_FILES)),
    rf"snapshots/{_ID}\.json",
    rf"compile/{_ID}\.json",
    rf"applicability/{_ID}/{ap.DERIVER_NAME}\.report\.json",
    rf"tables/{_ID}/(tables-{_ID16}|{_NAMED}\.report)\.json",
    rf"units/{_ID}/(units-{_ID16}|{_NAMED}\.report|{PASS_REPORT.removesuffix('.json')})\.json",
    rf"graph/builds/{_ID}/manifest\.json",
    rf"curation/(MOVE|base\.json|stewards\.json|(reports|audits)/{_ID16}\.json)",
    rf"(applicability/{_ID}/({ap.DERIVER_NAME}|curated-{_ID16}-{_ID16})|dedup/{_ID}/{_ID16}-{_ID16}"
    rf"|acl/snapshots/{_ID})\.json{HEADER}")))
_CURATION_FILE = re.compile(
    rf"HEAD|MOVE|base\.json|stewards\.json|decisions\.jsonl|gaps\.jsonl|(sets|proposals)/{_ID}\.json"
    rf"|(reports|audits)/{_ID16}\.json")
_DEDUP_FILE = re.compile(rf"{_ID16}-{_ID16}\.json")
# locks, and what a stop left of a file that never got its name
_NO_CURATION_FILE = re.compile(r"lock|[a-z]+\.lock|journal\.json\.part|(.*/)?\.[^/]*\.tmp")


def is_store_file(path: str) -> bool:
    """Whether a row of `store_files` may have this path: the closed list. Each kind is spelled in
    full, so no other path passes, whatever it holds."""
    return _STORE_FILE.fullmatch(path) is not None


# -- the state -------------------------------------------------------------------------------------

def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return None


def _hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def store_state(store_path: Path) -> tuple[str | None, ...]:
    """What tells that a store moved while it was read: the id in each of `HEADS` and the token of
    the last move; then hashes of what is exported and changes without a HEAD (the decisions, the
    proposals' names, the stewards, the search settings)."""
    s, c = Path(store_path), Path(store_path) / CURATION_DIR
    names = "\n".join(sorted(p.relative_to(c).as_posix() for p in c.rglob("*.json")))
    return (*(_text(s / h) for h in HEADS), _text(c / "MOVE"), _hash(c / "base.json"),
            _hash(c / "decisions.jsonl"), _hash(c / "gaps.jsonl"), _hash(c / "stewards.json"),
            hashlib.sha256(names.encode()).hexdigest(), _hash(s / "index" / "active.json"))


def _holds_a_file(directory: Path) -> bool:
    return any(p.is_file() for p in directory.rglob("*"))


def refuse_unsupported(store_path: Path) -> None:
    """ExchangeError for a store that has what this version has no table for (a tool catalog, rule
    bindings), whose last move was stopped, or whose curation state is damaged."""
    s = Path(store_path)
    c = s / CURATION_DIR
    if _holds_a_file(tools_dir(s)):
        raise ExchangeError(f"{s}: a store with a tool catalog (tools/) cannot be exported yet: "
                            f"the exchange format has no table for tools, and leaving them out "
                            f"would lose them")
    if _holds_a_file(s / BINDINGS_DIR):
        raise ExchangeError(f"{s}: a store with rule bindings (bindings/) cannot be exported yet: "
                            f"the exchange format has no table for them, and leaving them out "
                            f"would lose them")
    if (c / "journal.json").exists():
        raise ExchangeError(f"{s}: a move of the decisions in force was stopped half-way or is "
                            f"running; `adr curate apply --store {s}` settles it")
    for p in sorted(c.rglob("*")):
        name = p.relative_to(c).as_posix()
        if (p.is_file() or p.is_symlink()) and not (
                _CURATION_FILE.fullmatch(name) or _NO_CURATION_FILE.fullmatch(name)):
            raise ExchangeError(f"{p}: the exchange format has no place for this file; move it out "
                                f"of the store to export it")


@dataclass(frozen=True)
class Parts:
    """The parts of a store that its current ids name, each checked."""

    store: Store
    snapshot: str
    acl_id: str
    acl: acl.AclSnapshot
    ids: Ids                            # `curation`: only when it is of this snapshot
    base: Base | None                   # of the decision set in force
    tables_id: str | None
    tables: Manifest | None
    units: UnitsManifest | None
    base_units: UnitsManifest | None
    graph: GraphManifest | None
    base_graph: GraphManifest | None
    overlay: ap.Applicability | None    # the validity dates that the tools serve
    base_overlay: ap.Applicability | None
    overlay_path: Path | None
    duplicates: tuple[Path, ...]

    @property
    def path(self) -> Path:
        return self.store.path

    @property
    def corpus(self) -> str | None:
        return next((m.corpus for m in (self.units, self.tables, self.graph) if m is not None),
                    None)


def _head(s: Path, part: str) -> str | None:
    """The id in a part's HEAD; None without the file. One that names nothing is damage, for the
    build that it named would be left out in silence."""
    if (id_ := _text(s / part / "HEAD")) is None:
        return None
    if re.fullmatch(_ID, id_) is None:
        raise ExchangeError(f"{s / part / 'HEAD'} is damaged: it names no build")
    return id_


def _of_snapshot(what: str, id_: str, found: str, snapshot: str, remedy: str) -> None:
    if found != snapshot:
        raise ExchangeError(f"the {what} {id_[:12]} are of snapshot {found[:12]}, and the store is "
                            f"at {snapshot[:12]}: an export holds one state; {remedy}")


def _with_dates(what: str, m: Manifest | UnitsManifest | None, dates: ap.Applicability | None
                ) -> None:
    """A build names the validity dates it was made with; the import has no other proof of them."""
    if m is None or m.applicability is None:
        return
    if (found := None if dates is None else dates.overlay_id) != m.applicability:
        raise ExchangeError(f"the {what} were built with the validity dates "
                            f"{m.applicability[:12]}, and the store has {(found or 'none')[:12]}: "
                            f"build them again")


def _same_decisions(s: Path, ids: Ids, base: Base | None, units: UnitsManifest | None,
                    graph: GraphManifest | None) -> None:
    """The heads name one state: the builds in use were made with the decision set in force, from
    the base that `curation/base.json` names. The tools find a mix of them only when they need it;
    an export would say of repairs that are in force that they are not."""
    if (head := read_state(s)[0].curation) is not None:
        load_set(s, head)
    for what, m, of in (("units", units, base and base.units), ("graph", graph,
                                                               base and base.graph)):
        want = None if ids.curation is None else CurationRef(id=ids.curation, base=of or "")
        if m is not None and m.curation != want:
            raise ExchangeError(f"the {what} in use were not made with the decisions that "
                                f"{s / CURATION_DIR / 'HEAD'} and base.json name; `adr curate "
                                f"apply --store {s}` puts them right")


def check_graph_paths(graph_id: str, m: GraphManifest) -> None:
    """ExchangeError unless each file of the build is where its content says. The manifest gives
    paths as free text (those of tables and units bind a file's name to its hash), and the import
    writes to them."""
    want = {**{shard_path(d): f for d, f in m.shards.items()},
            **{f"cross/{k}.jsonl": f for k, f in m.cross.items()}, "lexicon.json": m.lexicon,
            **({"history.jsonl": m.history} if m.history else {}),
            **({"pages.jsonl": m.pages} if m.pages else {})}
    if any(f.path != path for path, f in want.items()) or not all(
            re.fullmatch(_ID16, k) for k in m.cross):
        raise ExchangeError(f"the manifest of graph {graph_id[:12]} gives a file a path that is "
                            f"not that of its content")


def parts(store_path: Path) -> Parts:
    """The parts of the store (`Parts`); StoreError when one is missing, damaged, or of another
    state than the others."""
    s = Path(store_path)
    refuse_unsupported(s)
    store = Store.open(s)
    snapshot = store.snapshot_id
    try:
        acl_id, access = acl.read_head(s)
        acl.check_principals(access)
    except acl.AclDenied as e:
        raise ExchangeError(f"{s}: {e.reason}; an export says who may read what, so it needs the "
                            f"access list") from e
    if access.content_snapshot != snapshot or access.docs.keys() - set(store.doc_ids()):
        raise ExchangeError(f"the access list {acl_id[:12]} is not of the store's snapshot "
                            f"{snapshot[:12]}; run `adr acl sync --store {s}`")
    try:    # as `sync` does: `validity` and `unit_links` name the other versions of a source
        acl._check_chains(acl.chains(store), {d: access.docs.get(d, []) for d in store.doc_ids()})
    except acl.SyncError as e:
        raise ExchangeError(f"the access list {acl_id[:12]} splits a source: {e}") from e
    if access.tool_snapshot is not None or access.tools:
        raise ExchangeError(f"the access list {acl_id[:12]} covers a tool catalog, which cannot be "
                            f"exported yet")
    for part in ("units", "graph"):
        _head(s, part)
    ids, base = serving_base(s, snapshot)
    read_stewards(s)
    tables_id = _head(s, "tables")
    tables = None if tables_id is None else tables_overlay.load_manifest(s, tables_id)
    if tables is not None:
        _of_snapshot("tables", tables_id, tables.snapshot, snapshot, "run `adr tables build`")

    def units_of(id_: str | None) -> UnitsManifest | None:
        if id_ is None:
            return None
        m = units_overlay.load_units_manifest(s, id_)
        _of_snapshot("units", id_, m.snapshot, snapshot, "run `adr units build`")
        return m

    def graph_of(id_: str | None) -> GraphManifest | None:
        if id_ is None:
            return None
        m = graph_overlay.load_graph_manifest(s, id_)
        check_graph_paths(id_, m)
        _of_snapshot("statements of graph", id_, m.snapshot, snapshot, "run `adr graph build`")
        return m

    units, base_units = units_of(ids.units), units_of(None if base is None else base.units)
    graph, base_graph = graph_of(ids.graph), graph_of(None if base is None else base.graph)
    _same_decisions(s, ids, base, units, graph)
    overlay_id = None if ids.curation is None or units is None else units.applicability
    derived = ap.load_overlay(s, snapshot, curation=None)
    overlay = ap.load_overlay(s, snapshot, overlay_id, curation=ids.curation)
    file = ap.overlay_file(s, snapshot, ids.curation, overlay_id)
    _with_dates("tables", tables, derived)
    _with_dates("units", units, overlay)
    _with_dates("units without the decisions", base_units, derived)
    duplicates = tuple(sorted(p for p in (s / DEDUP_DIR / snapshot).glob("*.json")
                              if _DEDUP_FILE.fullmatch(p.name)))
    held = {_hash(p) for p in duplicates}
    for m in (graph, base_graph):
        if m is not None and m.dedup_id is not None and m.dedup_id not in held:
            raise ExchangeError(f"the graph was built with the duplicates {m.dedup_id[:12]}, and "
                                f"the store has them no more; run `adr dedup build`")
    return Parts(store=store, snapshot=snapshot, acl_id=acl_id, acl=access, ids=ids, base=base,
                 tables_id=tables_id, tables=tables, units=units, base_units=base_units,
                 graph=graph, base_graph=base_graph, overlay=overlay,
                 base_overlay=None if base is None else derived,
                 overlay_path=file if overlay is not None else None, duplicates=duplicates)


# -- the files -------------------------------------------------------------------------------------

def report_of(file: str) -> str:
    return file.removesuffix(".jsonl") + ".report.json"


def small_files(p: Parts) -> list[str]:
    """The files of a full export that `store_files` carries as they are."""
    s, snap = p.path, p.snapshot
    found = [h for h in HEADS if (s / h).exists()]
    found.append(f"snapshots/{snap}.json")
    beside = [f"compile/{snap}.json"]
    if p.overlay is not None or p.base_overlay is not None:
        beside.append(f"applicability/{snap}/{ap.DERIVER_NAME}.report.json")
    if p.tables is not None:
        found.append(f"tables/{snap}/tables-{p.tables_id[:16]}.json")
        beside += [f"tables/{snap}/{report_of(t.file)}" for t in p.tables.tables]
    for id_, m in _builds(p.ids.units, p.units, p.base and p.base.units, p.base_units):
        found.append(f"units/{snap}/units-{id_[:16]}.json")
        beside += [f"units/{snap}/{report_of(f.file)}" for f in m.units]
        beside.append(f"units/{snap}/{PASS_REPORT}")
    found += [f"graph/builds/{id_}/manifest.json" for id_, _ in _builds(
        p.ids.graph, p.graph, p.base and p.base.graph, p.base_graph)]
    beside += [f"curation/{n}" for n in ("MOVE", "base.json", "stewards.json")]
    beside += [f.relative_to(s).as_posix() for d in ("reports", "audits")
               for f in (s / CURATION_DIR / d).glob("*.json")]
    return sorted({*found, *(f for f in beside if (s / f).is_file())})


def _builds(id_, m, base_id, base) -> list[tuple]:
    return [(i, x) for i, x in ((id_, m), (base_id, base)) if x is not None]


def mixed_files(p: Parts) -> list[str]:
    """The files that are a header with rows."""
    snap, out = p.snapshot, [f"acl/snapshots/{p.acl_id}.json"]
    if p.overlay_path is not None:
        out.append(f"applicability/{snap}/{p.overlay_path.name}")
    if p.base_overlay is not None:
        out.append(f"applicability/{snap}/{ap.DERIVER_NAME}.json")
    return sorted({*out, *(f"{DEDUP_DIR}/{snap}/{d.name}" for d in p.duplicates)})


def document_files(doc_id: str) -> tuple[str, str, str]:
    d = doc_id[:2]
    return f"blobs/{d}/{doc_id}", f"text/{d}/{doc_id}.txt", f"docs/{d}/{doc_id}.json"


def files_of(p: Parts) -> list[str]:
    out = {*small_files(p), *mixed_files(p)}
    for doc_id in p.store.doc_ids():
        out.update(document_files(doc_id))
    if p.tables is not None:
        out.update(f"tables/{p.snapshot}/{t.file}" for t in p.tables.tables)
    for _, m in _builds(1, p.units, 2, p.base_units):
        out.update(f"units/{p.snapshot}/{f.file}" for f in m.units)
    for id_, m in _builds(p.ids.graph, p.graph, p.base and p.base.graph, p.base_graph):
        out.update(f"graph/builds/{id_}/{f.path}" for f in graph_overlay.files_of(m))
    c = p.path / CURATION_DIR
    out.update(f.relative_to(p.path).as_posix() for d in ("sets", "proposals")
               for f in (c / d).glob("*.json"))
    out.update(f"curation/{n}" for n in ("decisions.jsonl", "gaps.jsonl")
               if (c / n).is_file() and (c / n).stat().st_size)      # an empty log is none
    return sorted(out)


def full_files(store_path: Path) -> list[str]:
    """The files that a full export of the store carries, sorted, as paths in the store."""
    return files_of(parts(store_path))
