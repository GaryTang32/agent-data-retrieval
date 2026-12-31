"""The rows of a full export as the store they came from, byte for byte (Phase 6B spec §6.3).

`rebuild` writes into a staging directory of its own; whoever calls it moves that into place. **It
trusts no value because the export says so.** In order:
1. Each table's rows have the right columns and types and a key of their own, and are, by number and
   digest, the rows that `identity` counts; `identity` gives `exchange_id` itself. This finds
   damage and names the table. It does not find what the maker of an export changed: they can count
   again.
2. Each file is made from its rows by the store's own record models and has the hash that a
   manifest or an id states, and each manifest the id that `identity` and the HEAD file name. A path
   is worked out here, never taken from the export; a small file's is one of a closed list
   (`is_store_file`).
3. The staged store is read again as an export (`rows_of`), with every check of the loaders, and
   must give the same rows and hold nothing else. A column that no file is made from
   (`units.curated`, the document that a link goes to) is found wrong here.

What a store has no hash of stays unproven, as in the store itself: the text of the decision log and
of reported gaps, reports, the stewards, and the search settings.

After any failure the staging directory is gone, or empty when it was there before."""

from __future__ import annotations

import json
import re
import shutil
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from itertools import islice
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from adr_store import applicability as ap
from adr_store.acl import AclDenied
from adr_store.curation.model import Decision, DecisionSet, Proposal, canonical
from adr_store.dedup import OVERLAY_DIR as DEDUP_DIR
from adr_store.dedup import DedupOverlay
from adr_store.exchange import codec
from adr_store.exchange.codec import UNIT_LINKS, line, rows_list, sha256, stored
from adr_store.exchange.layout import (
    ACCESS_FILES,
    HEADER,
    check_graph_paths,
    document_files,
    files_of,
    is_store_file,
    parts,
)
from adr_store.exchange.model import (
    BASE,
    TABLES,
    Digests,
    ExchangeError,
    Row,
    Table,
    id_of,
    key_of,
    row_digest,
    table_digests,
)
from adr_store.exchange.rows import AccessFiles, rows_of
from adr_store.graph.model import Edge, Node
from adr_store.graph.overlay import GraphManifest
from adr_store.graph.pages import page_from_row
from adr_store.records import DocRecord
from adr_store.store import StoreError
from adr_store.tables.overlay import Manifest
from adr_store.tables.provenance import RowRecord
from adr_store.units.envelope import Unit
from adr_store.units.overlay import UnitsManifest

Source = Mapping[str, Callable[[], Iterable[Row]]]
_NEWER = ("which this version of adr does not know, so the store would lose it: the import needs a "
          "newer version of adr")
_ID = re.compile(r"[0-9a-f]{64}")
IDS = ("exchange_id", "snapshot", "acl_snapshot", "applicability", "tables_id", "units_id",
        "graph_id", "curation", "base_applicability", "base_units_id", "base_graph_id")


def rebuild(rows: Source, staging: Path) -> None:
    """Write the store of these rows into `staging`, a directory that is absent or empty, with the
    owner's access files under `access/` when the export has them. ExchangeError, with nothing left
    in `staging`, when the rows are not a whole and undamaged full export of format 1.x. The parent
    of `staging` must exist, so that a refused import leaves no directory behind."""
    staging = Path(staging)
    made = _fresh(staging)
    try:
        _Rebuild(rows, staging).run()
    except BaseException as e:
        _clear(staging, made)
        if isinstance(e, StoreError | AclDenied | ValidationError | ValueError | KeyError
                      | TypeError | AttributeError | IndexError | RecursionError
                      ) and not isinstance(e, ExchangeError):
            raise ExchangeError(f"the export is damaged: {type(e).__name__}: {str(e)[:500]}") from e
        raise


def refuse_version(export: Row) -> None:
    """ExchangeError for the `export` row of another major version."""
    version = export.get("format_version")
    if isinstance(version, str) and not re.fullmatch(r"1\.[0-9]+", version, re.ASCII):
        raise ExchangeError(f"export: is of version {version[:20]!r}, and this version of adr "
                            f"reads 1.x")


def _fresh(staging: Path) -> bool:
    """Whether `staging` was made here."""
    if staging.is_symlink():
        raise ExchangeError(f"{staging} is a link; give a directory of its own")
    if not staging.parent.is_dir():
        raise ExchangeError(f"{staging.parent} is no directory; make it first")
    if not staging.exists():
        staging.mkdir()
        return True
    if not staging.is_dir() or any(staging.iterdir()):
        raise ExchangeError(f"{staging} is not empty; nothing that exists is overwritten")
    return False


def _clear(staging: Path, made: bool) -> None:
    if made:
        shutil.rmtree(staging)
        return
    for p in staging.iterdir():
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()


def _group(rows: Iterable[Row], *key: str) -> dict[Any, list[Row]]:
    out: dict[Any, list[Row]] = defaultdict(list)
    for r in rows:
        out[r[key[0]] if len(key) == 1 else tuple(r[k] for k in key)].append(r)
    return out


class _Rebuild:
    def __init__(self, source: Source, out: Path):
        self.source, self.out = source, out
        self.digests = Digests()
        self.stated: dict[str, dict] = {}
        self.written: dict[str, str] = {}

    # -- reading

    def rows(self, table: str, keep: Callable[[Row], Row] | None = None) -> list[Row]:
        """The rows of a table, checked (step 1 of the module docstring). `keep` gives what is to
        be kept of a row in memory."""
        t = TABLES[table]
        out = [keep(row) if keep else row
               for row in self.digests.watch(t, self.known(t))]
        self._as_stated(table)
        return out

    def known(self, t: Table) -> Iterator[Row]:
        """The rows of a table without the columns that this version does not know. Of a later 1.x
        only such a column may be there, and only while it is null: no digest counts a null."""
        columns = {c.name for c in t.columns}
        for row in self.source[t.name]():
            for name in row.keys() - columns:
                if row[name] is not None:
                    raise ExchangeError(f"{t.name}: the row {key_of(t, row)} has a value in the "
                                        f"column {str(name)[:80]!r}, {_NEWER}")
            yield {k: v for k, v in row.items() if k in columns}

    def _as_stated(self, table: str) -> None:
        if not self.stated:
            return      # `identity` is read first and compared once it is known
        found = table_digests({table: self.digests.done[table]}).get(table)
        want = self.stated.get(table)
        if found != want:
            n, m = (0 if x is None else x["rows"] for x in (found, want))
            raise ExchangeError(f"{table}: the {n} rows are not the {m} rows of the export that "
                                f"`identity` describes: a row is missing, was added or has another "
                                f"value")

    def version(self) -> None:
        """Refuse another major version before anything else is read: its tables may be others."""
        if "export" not in self.source:
            raise ExchangeError("export: the export has no such table")
        rows = list(islice(self.source["export"](), 2))
        self.source = {**self.source, "export": lambda: rows}       # a source may be read once
        for row in rows:
            refuse_version(row)

    def identity(self) -> None:
        for name in sorted(TABLES.keys() - self.source.keys()):
            raise ExchangeError(f"{name}: the export has no such table")
        for name in sorted(self.source.keys() - TABLES.keys()):
            for _ in self.source[name]():
                raise ExchangeError(f"{str(name)[:80]}: the export has rows of this table, "
                                    f"{_NEWER}")
        found = self.rows("identity")
        if len(found) != 1:
            raise ExchangeError(f"identity: {len(found)} rows; an export has one")
        one = self.id = found[0]
        for name in IDS:
            if one[name] is not None and not _ID.fullmatch(one[name]):
                raise ExchangeError(f"identity: {name} is no id")
        if one["snapshot"] is None or one["acl_snapshot"] is None or one["tables"] is None:
            raise ExchangeError("identity: names no snapshot, no access list or no tables: only a "
                                "full export can be read back")
        stated = json.loads(one["tables"])
        if not isinstance(stated, dict) or not stated or not all(
                isinstance(v, dict) and v.keys() == {"rows", "sha256"} for v in stated.values()):
            raise ExchangeError("identity: `tables` does not count the rows of each table")
        if id_of(stated) != one["exchange_id"]:
            raise ExchangeError(f"identity: the tables do not give the exchange id "
                                f"{one['exchange_id'][:12]}")
        for name in stated.keys() - TABLES.keys():
            raise ExchangeError(f"{str(name)[:80]}: `identity` counts rows of this table, {_NEWER}")
        self.stated = stated
        self._as_stated("identity")

    # -- writing

    def write(self, path: str, data: bytes, want: str | None, table: str) -> None:
        """Write a file of the store. `want`: the hash that its manifest or id states."""
        found = sha256(data)
        if want is not None and found != want:
            raise ExchangeError(f"{table}: the rows give {path} with the hash {found[:12]}, and "
                                f"the store has it with {want[:12]}")
        if path in self.written:    # the builds before and after the decisions can share a file
            if self.written[path] != found:
                raise ExchangeError(f"{table}: {path} is given twice, with different content")
            return
        file = self.out / path
        file.parent.mkdir(parents=True, exist_ok=True)
        with open(file, "xb") as f:
            f.write(data)
        self.written[path] = found

    def run(self) -> None:
        self.version()
        self.identity()
        self.export()
        self.small_files()
        self.documents()
        self.validity()
        self.access()
        self.typed_tables()
        for base in ("", BASE):
            self.units(base)
            self.graph(base)
        self.duplicates()
        self.decisions()
        if self.headers:
            raise ExchangeError(f"store_files: {min(self.headers)}{HEADER} belongs to no file that "
                                f"the store uses")
        self.read_again()

    def export(self) -> None:
        found = self.rows("export")
        if len(found) != 1:
            raise ExchangeError(f"export: {len(found)} rows; an export has one")
        self.given_version = found[0]["format_version"]
        if found[0]["scope"] != "full":
            raise ExchangeError(f"export: is a {found[0]['scope'][:20]}, which holds what one user "
                                f"may see; only a full export can be read back")

    def small_files(self) -> None:
        self.headers: dict[str, dict] = {}
        self.small: dict[str, bytes] = {}
        rows = self.rows("store_files")
        for r in rows:      # all before the first is written
            if not is_store_file(r["path"]):
                raise ExchangeError(f"store_files: {r['path'][:200]!r} is not a kind of file that "
                                    f"an export may carry")
        for r in rows:
            path, data = r["path"], r["bytes"]
            if path.endswith(HEADER):
                header = json.loads(data)
                if not isinstance(header, dict) or line(header) != data:
                    raise ExchangeError(f"store_files: {path} is no header")
                self.headers[path.removesuffix(HEADER)] = header
            else:
                self.small[path] = data
                self.write(path, data, None, "store_files")
        if len(self.small.keys() & set(ACCESS_FILES)) == 1:
            raise ExchangeError("store_files: has one of the two access files")
        for head, id_ in (("HEAD", "snapshot"), ("acl/HEAD", "acl_snapshot"),
                          ("tables/HEAD", "tables_id"), ("units/HEAD", "units_id"),
                          ("graph/HEAD", "graph_id")):
            data = self.small.get(head)
            if (None if data is None else data.decode("utf-8").strip()) != self.id[id_]:
                raise ExchangeError(f"store_files: {head} is not the {id_} of `identity`")

    def named(self, path: str, id_: str) -> bytes:
        """The small file that must have the hash `id_`."""
        if (data := self.small.get(path)) is None or sha256(data) != id_:
            raise ExchangeError(f"store_files: {path} is missing or has not the id {id_[:12]}")
        return data

    def header(self, path: str, table: str) -> dict:
        if (header := self.headers.pop(path, None)) is None:
            raise ExchangeError(f"{table}: the header of {path} is missing in store_files")
        return header

    # -- the parts of a store

    def documents(self) -> None:
        snapshot = self.id["snapshot"]
        listed = json.loads(self.named(f"snapshots/{snapshot}.json", snapshot))["documents"]
        want = {d["doc_id"]: d["record_sha256"] for d in listed}

        def store(row: Row) -> Row:
            """Write a document's bytes and text, and keep neither."""
            doc_id, data = row["doc_id"], row["text"].encode("utf-8")
            if not _ID.fullmatch(doc_id) or sha256(row["raw"]) != doc_id:
                raise ExchangeError(f"documents: {doc_id[:12]!r} is not the hash of the bytes")
            if doc_id not in want:
                raise ExchangeError(f"documents: {doc_id[:12]} is not in the snapshot")
            if sha256(data) != row["text_sha256"] or (len(row["text"]), len(row["raw"])) != (
                    row["text_length"], row["byte_length"]):
                raise ExchangeError(f"documents: the text of {doc_id[:12]} has not the hash and "
                                    f"length that the row states")
            blob, text, _ = document_files(doc_id)
            self.write(blob, row["raw"], doc_id, "documents")
            self.write(text, data, row["text_sha256"], "documents")
            return {k: v for k, v in row.items() if k not in ("text", "raw")}

        docs = self.rows("documents", store)
        if missing := want.keys() - {d["doc_id"] for d in docs}:
            raise ExchangeError(f"documents: {min(missing)[:12]} of the snapshot is missing")
        elements = _group(self.rows("elements"), "doc_id")
        for d in docs:
            of = sorted(elements.pop(d["doc_id"], []), key=lambda e: e["order"])
            record = codec.join_document(d, map(codec.join_element, of))
            self.write(document_files(d["doc_id"])[2], stored(DocRecord, record, "elements"),
                       want[d["doc_id"]], "elements")
        self.none_left(elements, "elements", "document")

    def none_left(self, left: Mapping, table: str, of: str) -> None:
        for key in left:
            raise ExchangeError(f"{table}: a row belongs to the {of} {str(key)[:100]!r}, which the "
                                f"export does not have")

    def validity(self) -> None:
        folder = f"applicability/{self.id['snapshot']}"
        for base in ("", BASE):
            rows, id_ = self.rows(f"{base}validity"), self.id[f"{base}applicability"]
            private = {} if base else {r["doc_id"]: r for r in self.rows("validity_private")}
            if id_ is None:
                self.none_left({r["doc_id"]: r for r in rows}, f"{base}validity", "document")
                self.none_left(private, "validity_private", "document")
                continue
            curated = f"{folder}/curated-{(self.id['curation'] or '')[:16]}-{id_[:16]}.json"
            path = curated if not base and curated in self.headers else (
                f"{folder}/{ap.DERIVER_NAME}.json")
            # one file for both when no decision ends a document
            header = dict(self.headers[path]) if not base and path != curated and (
                self.id["base_applicability"] is not None) and path in self.headers else (
                self.header(path, f"{base}validity"))
            record = header | {"records": {
                r["doc_id"]: codec.join_envelope(r, private.pop(r["doc_id"], None),
                                                 "base_validity" if base else "validity_private")
                for r in rows}}
            self.none_left(private, "validity_private", "document")
            self.write(path, stored(ap.ApplicabilityOverlay, record, f"{base}validity"), id_,
                       f"{base}validity")

    def access(self) -> None:
        path = f"acl/snapshots/{self.id['acl_snapshot']}.json"
        header = self.header(path, "access")
        for part, table, key in (("docs", "access", "doc_id"), ("directory", "members", "user")):
            for name, rows in _group(self.rows(table), key).items():
                if name in header[part]:
                    raise ExchangeError(f"{table}: {name[:80]!r} has a principal, and the header "
                                        f"says that it has none")
                header[part][name] = sorted(r["principal"] for r in rows)
        # the model is not asked: the loader checks the file when the store is read again
        self.write(path, line(header), self.id["acl_snapshot"], "access")

    def _manifest[M: BaseModel](self, model: type[M], path: str, id_: str) -> M:
        return model.model_validate_json(self.named(path, id_))

    def typed_tables(self) -> None:
        positions = _group(self.rows("positions"), "list")
        self.positions = {name: {r["id"]: r["position"] for r in rows}
                          for name, rows in positions.items()}
        rows = _group(self.rows("table_rows"), "table")
        sources = _group(self.rows("value_sources"), "table", "row_id")
        snapshot, id_ = self.id["snapshot"], self.id["tables_id"]
        if id_ is not None:
            m = self._manifest(Manifest, f"tables/{snapshot}/tables-{id_[:16]}.json", id_)
            for t in m.tables:
                place = self.positions.pop(rows_list(t.table), {})
                mine = rows.pop(t.table, [])
                self.placed(place, [r["row_id"] for r in mine], f"the table {t.table}")
                mine.sort(key=lambda r: place[r["row_id"]])
                self.write(f"tables/{snapshot}/{t.file}", b"".join(stored(
                    RowRecord, codec.join_table_row(r, sources.pop((t.table, r["row_id"]), [])),
                    "table_rows") for r in mine), t.sha256, "table_rows")
        self.none_left(rows, "table_rows", "table")
        self.none_left(sources, "value_sources", "row")
        self.none_left({k: v for k, v in self.positions.items() if k != UNIT_LINKS}, "positions",
                       "list")

    def placed(self, place: dict[str, int], ids: list[str], of: str) -> None:
        """Every id has a place, and the places count up from 0."""
        if place.keys() != set(ids) or sorted(place.values()) != list(range(len(ids))):
            raise ExchangeError(f"positions: the rows of {of} do not each have a place of their "
                                f"own")

    def units(self, base: str) -> None:
        units = _group(self.rows(f"{base}units"), "type")
        sources = _group(self.rows(f"{base}unit_sources"), "unit_id")
        links = _group(self.rows(f"{base}unit_links"), "from_unit")
        private = {r["unit_id"]: r for r in self.rows(f"{base}unit_private")}
        if base:
            self.positions = {n: {r["id"]: r["position"] for r in rows} for n, rows in _group(
                self.rows("base_positions"), "list").items()}
        place = self.positions.pop(UNIT_LINKS, {})
        self.none_left(self.positions, f"{base}positions", "list")
        snapshot, id_ = self.id["snapshot"], self.id[f"{base}units_id"]
        if id_ is not None:
            m = self._manifest(UnitsManifest, f"units/{snapshot}/units-{id_[:16]}.json", id_)
            for f in m.units:
                data = []
                for u in sorted(units.pop(f.type, []), key=lambda u: u["unit_id"]):
                    name = u["unit_id"]
                    if name not in private:
                        raise ExchangeError(f"{base}unit_private: has no row for {name!r}")
                    data.append(stored(Unit, codec.join_unit(u, sources.pop(name, []), [
                        (x, place.pop(x["link_id"], None)) for x in links.pop(name, [])],
                        private.pop(name)), f"{base}units"))
                self.write(f"units/{snapshot}/{f.file}", b"".join(data), f.sha256, f"{base}units")
        for table, left in (("units", units), ("unit_sources", sources), ("unit_links", links),
                            ("unit_private", private), ("positions", place)):
            self.none_left(left, base + table, "unit")

    def graph(self, base: str) -> None:
        nodes = {r["node_id"]: r["kind"] for r in self.rows(f"{base}nodes")}
        node_parts = self.rows(f"{base}node_parts")
        node_sources = _group(self.rows(f"{base}node_sources"), "node_id", "doc_id")
        edges = self.rows(f"{base}edges")
        edge_sources = _group(self.rows(f"{base}edge_sources"), "edge_id", "recorded_from")
        pages = _group(self.rows(f"{base}pages"), "page_id")
        names = {r["name"]: json.loads(r["node_ids"]) for r in self.rows(f"{base}names")}
        id_ = self.id[f"{base}graph_id"]
        if id_ is None:
            for table, left in (("nodes", nodes), ("node_parts", {r["node_id"]: r for r in
                                                                  node_parts}),
                                ("node_sources", node_sources),
                                ("edges", {r["edge_id"]: r for r in edges}),
                                ("edge_sources", edge_sources), ("pages", pages),
                                ("names", names)):
                self.none_left(left, base + table, "graph")
            return
        folder = f"graph/builds/{id_}"
        m = self._manifest(GraphManifest, f"{folder}/manifest.json", id_)
        check_graph_paths(id_, m)
        if lonely := nodes.keys() ^ {p["node_id"] for p in node_parts}:
            raise ExchangeError(f"{base}node_parts: the node {min(lonely)[:100]!r} is only in one "
                                f"of nodes and node_parts")

        def node(part: Row) -> dict:
            record = codec.join_node(nodes[part["node_id"]], part, node_sources.pop(
                (part["node_id"], part["doc_id"]), []))
            stored(Node, record, f"{base}node_parts")
            return record

        def edge(row: Row) -> dict:
            record = codec.join_edge(row, edge_sources.pop((row["edge_id"], row["recorded_from"]),
                                                           []))
            stored(Edge, record, f"{base}edges")
            return record

        files = codec.graph_files(((p["doc_id"], node(p)) for p in node_parts), map(edge, edges))
        self.none_left(node_sources, f"{base}node_sources", "node")
        self.none_left(edge_sources, f"{base}edge_sources", "edge")
        for f in (*m.shards.values(), *m.cross.values(), *([m.history] if m.history else [])):
            self.write(f"{folder}/{f.path}", files.pop(f.path, b""), f.sha256, f"{base}edges")
        self.none_left(files, f"{base}edges", "file")
        self.write(f"{folder}/{m.lexicon.path}", line(names), m.lexicon.sha256, f"{base}names")
        if m.pages is not None:
            made = [codec.join_page(pages.pop(p)) for p in sorted(pages)]
            for p in made:
                page_from_row(p)
            self.write(f"{folder}/{m.pages.path}", b"".join(map(line, made)), m.pages.sha256,
                       f"{base}pages")
        self.none_left(pages, f"{base}pages", "graph")

    def duplicates(self) -> None:
        rows = _group(self.rows("duplicates"), "overlay")
        folder = f"{DEDUP_DIR}/{self.id['snapshot']}"
        hashes = json.loads(self.id["duplicates"] or "[]")
        paths = sorted(p for p in self.headers if p.startswith(f"{DEDUP_DIR}/"))
        if len(paths) != len(hashes):
            raise ExchangeError(f"duplicates: {len(paths)} headers for {len(hashes)} files")
        for path, want in zip(paths, hashes, strict=True):
            name = Path(path).stem
            if path != f"{folder}/{name}.json":
                raise ExchangeError(f"duplicates: {path} is of another snapshot")
            clusters = _group(rows.pop(name, []), "cluster_id")
            record = self.header(path, "duplicates") | {
                "clusters": [codec.join_cluster(clusters[c]) for c in sorted(clusters)]}
            self.write(path, stored(DedupOverlay, record, "duplicates"), want, "duplicates")
        self.none_left(rows, "duplicates", "file")

    def decisions(self) -> None:
        sets: dict[str, list[dict]] = {i: [] for i in json.loads(self.id["decision_sets"] or "[]")}
        for r in self.rows("proposals"):
            pid, record = r["proposal_id"], codec.join_proposal(r)
            if not _ID.fullmatch(pid):
                raise ExchangeError(f"proposals: {pid[:80]!r} is no id")
            self.write(f"curation/proposals/{pid}.json", stored(Proposal, record, "proposals"),
                       pid, "proposals")
            for i in json.loads(r["decision_sets"]):
                if i not in sets:
                    raise ExchangeError(f"proposals: {pid[:12]} is in a set that `identity` does "
                                        f"not name")
                sets[i].append(record)
        for i, proposals in sets.items():
            if not _ID.fullmatch(i):
                raise ExchangeError("identity: decision_sets holds what is no id")
            s = DecisionSet.model_validate({"format_version": "0.1", "proposals": proposals})
            self.write(f"curation/sets/{i}.json", canonical(s), i, "proposals")
        log = [(r["line"], stored(Decision, codec.join_decision(r), "decision_log"))
               for r in self.rows("decision_log")]
        gaps = [(r["line"], line(codec.join_gap(r))) for r in self.rows("gaps")]
        for table, file, lines in (("decision_log", "decisions", log), ("gaps", "gaps", gaps)):
            lines.sort()
            if [n for n, _ in lines] != list(range(1, len(lines) + 1)):
                raise ExchangeError(f"{table}: the lines do not count up from 1")
            if lines:
                self.write(f"curation/{file}.jsonl", b"".join(x for _, x in lines), None, table)

    # -- the last check

    def read_again(self) -> None:
        """The staged store, read as an export, gives the rows that were read (step 3)."""
        p = parts(self.out)
        listed = {*files_of(p), *(self.small.keys() & set(ACCESS_FILES))}
        if odd := listed ^ self.written.keys():
            raise ExchangeError(f"store_files: {min(odd)} does not belong to the store that the "
                                f"export describes")
        access = None
        if ACCESS_FILES[0] in self.small:
            access = AccessFiles(*(self.small[f] for f in ACCESS_FILES))
        self.digests = Digests()
        for name, make in rows_of(p, access, self.id["search_settings"], self.digests).items():
            for row in make():
                if name == "export":    # this version wrote it: the version is not compared
                    given = row_digest(TABLES[name], row | {"format_version": self.given_version})
            if name == "export":
                self.digests.done[name] = [given]
            self._as_stated(name)
