"""A store as the rows of the exchange tables (Phase 6B spec §6).

`full_rows` gives a function per table; each call reads the store again and yields the table's rows.
Rows are made while they are read: of the documents one is in memory at a time, of the builds one
units build and one graph.

**Nothing leaves that would not come back.** What a file's records were split into is joined again
and must give the bytes of the file, by its hash; a store that holds something else is refused with
the record's name. The import asks more than that: that each joined record is in the form of its
model (`codec.stored`), and each row in that of its table, with a key of its own (`Digests.watch`).
The export asks the same, by the same code. So what the import would refuse stops the export, while
the store is still there.

**No hidden reference.** `no_foreign_ids` refuses a row whose `rest`, or other JSON column, holds
the id of a document or unit that is not the row's own (plan ruling M5), unless the row's document
says that id itself, so that its readers see it anyway. A row rule cannot hide a part of a column,
so any other reference needs a table. Tables that only the owner reads are left out.

The `identity` row holds the id of all the other rows. Its function reads the tables that were not
read to their end before it, so a writer gives it last.

**A view** (`scope.py`) is read with a `Cut`. No record of a document that it leaves out is made
into rows, so what such a record holds cannot stop the view; damage of a file that it shares with
others can. That each file comes back is not asked of a view, which has no way back."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from adr_store.acl import AclSnapshot
from adr_store.applicability import Applicability
from adr_store.curation.gaps import _records as read_gaps
from adr_store.curation.gaps import gaps_path
from adr_store.curation.model import proposal_id
from adr_store.curation.proposals import all_entries, log_path, read_log
from adr_store.curation.state import CURATION_DIR, load_set
from adr_store.dedup import DedupOverlay
from adr_store.exchange import codec
from adr_store.exchange.codec import SplitUnit, line, sha256
from adr_store.exchange.layout import (
    ACCESS_FILES,
    HEADER,
    Parts,
    document_files,
    mixed_files,
    parts,
    small_files,
)
from adr_store.exchange.model import (
    BASE,
    EXCHANGE_VERSION,
    TABLES,
    Digests,
    ExchangeError,
    Row,
    Table,
    canon,
    id_of,
    row_digest,
    table_digests,
)
from adr_store.graph.model import Edge, Node
from adr_store.graph.overlay import Graph, _json, load_graph
from adr_store.graph.pages import page_row
from adr_store.records import DocRecord, canonical_json
from adr_store.tables.overlay import _read_table
from adr_store.tables.provenance import RowRecord
from adr_store.units.envelope import Unit, unit_id
from adr_store.units.overlay import UnitsManifest, _read_unit_file

Rows = Callable[[], Iterator[Row]]
_DOC = re.compile(r"(?=([0-9a-f]{64}))")            # also inside a longer run of digits
_UNIT_END = re.compile(r"/[0-9a-f]{12}/([0-9a-f]{16})(?![0-9a-f])")
_HASH = re.compile(r"[0-9a-f]{64}")
# see `no_foreign_ids`; a test holds them to the contracts of the typed tables
_ENTITY_IDS = frozenset({"entity_id", "agency_id", "author_id", "cfr_part_id", "docket_id",
                         "licence_id", "venue_id"})


@dataclass(frozen=True)
class AccessFiles:
    """The owner's directory and policy, of which a store keeps only the hashes."""

    directory: bytes
    policy: bytes


class Cut(Protocol):
    """What a view leaves out (`scope.py` has the rules)."""

    @property
    def docs(self) -> frozenset[str]:
        """The documents whose records are read into rows."""

    def graph(self, g: Graph) -> Graph:
        """The graph with what the view has of it."""

    def keep(self, t: Table, row: Row) -> bool:
        """Whether the view has the row."""


# -- the check of M5 -------------------------------------------------------------------------------

def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _texts(v)
    elif isinstance(value, list):
        for v in value:
            yield from _texts(v)


def no_foreign_ids(t: Table, row: Row, says: Callable[[str, str], bool]) -> None:
    """ExchangeError when a JSON column of `row` holds what has the form of the id of a document or
    unit, alone or inside a longer text, and is neither the row's own nor said by a document of the
    row (`says(doc_id, id)`, asked only when an id was found). Whether the store has what the id
    names is no part of the question: a view would tell it by a refusal.

    The id of an entity is the hash of a name and has the form of a document's id. It may stand in
    `data` of `table_rows`, as the whole value of the columns `entity_id`, `agency_id`,
    `author_id`, `cfr_part_id`, `docket_id`, `licence_id` and `venue_id`; no text of a document
    gets into them."""
    for c in t.columns:
        text = row[c.name] if c.type == "json" else None
        if text is None or not (_DOC.search(text) or _UNIT_END.search(text)):
            continue
        value = json.loads(text)
        if t.name == "table_rows":
            value = {k: v for k, v in value.items() if k not in _ENTITY_IDS
                     or not isinstance(v, str) or not _HASH.fullmatch(v)}
        docs = [row[d] for d in t.docs]
        for found in _ids(value, docs, row.get("unit_id")):
            if not any(says(d, found) for d in docs):
                what = ", ".join(f"{k} {str(row[k])[:80]!r}" for k in (
                    "table", "row_id", "unit_id", "node_id", "element_id", "doc_id") if row.get(k))
                raise ExchangeError(
                    f"{c.name} of the row with {what} holds {found[:80]!r}, which has the form of "
                    f"the id of another document or unit, and the document of the row does not say "
                    f"it: the exchange format needs a table for such a reference, so that it can "
                    f"be hidden with what it names")


def _ids(value: Any, own_docs: list[str], own_unit: str | None) -> Iterator[str]:
    """What looks like an id in the texts of `value`, but for the row's own. Of a unit's id that is
    the end, which names the text of the unit and its document."""
    for s in _texts(value):
        yield from (m[1] for m in _DOC.finditer(s) if m[1] not in own_docs)
        yield from (m[0] for m in _UNIT_END.finditer(s)
                    if own_unit is None or not s[:m.end()].endswith(own_unit))


# -- reading ---------------------------------------------------------------------------------------

def _whole(what: str, data: bytes) -> list[bytes]:
    """The lines of a log. A last line without its newline is what a stop left of a line that was
    never reported as made: it could not come back, so it is refused, not dropped."""
    *lines, torn = data.split(b"\n")
    if torn:
        raise ExchangeError(f"{what} ends in a line that was never finished; it says nothing: cut "
                            f"it off to export the store")
    return lines


@dataclass(frozen=True)
class _Units:
    """One units build: the rows of each unit, and the document of each."""

    split: list[SplitUnit]
    docs: Mapping[str, str]


class _Reader:
    """The records of a store, with the last units build and the last graph kept."""

    def __init__(self, p: Parts, cut: Cut | None):
        self.p, self.cut = p, cut
        self._units: tuple[str, _Units] | None = None
        self._unit_docs: dict[str, Mapping[str, str]] = {}      # by base; small, so both are kept
        self._graph: tuple[str, Graph] | None = None
        self._said: tuple[str, str] | None = None

    @cached_property
    def docs(self) -> frozenset[str]:
        return frozenset(self.p.store.doc_ids())

    def says(self, doc_id: str, id_: str) -> bool:
        """Whether the id stands in the document: in its text, its address or, last, its bytes,
        which have what the text leaves out (the headings of an HTML page). In small letters, as
        some builders write what they take from it. The last text is kept: the rows of a document
        follow each other."""
        if self._said is None or self._said[0] != doc_id:
            store = self.p.store
            self._said = (doc_id, f"{store.text(doc_id)}\n{store.source(doc_id).uri}".lower())
        return id_ in self._said[1] or id_.encode() in (
            self.p.path / document_files(doc_id)[0]).read_bytes().lower()

    def has(self, doc_id: str) -> bool:
        """Whether the document's records become rows."""
        return self.cut is None or doc_id in self.cut.docs

    @cached_property
    def _by16(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for d in self.docs:
            out.setdefault(d[:16], []).append(d)
        return out

    def _build(self, base: str) -> tuple[str | None, UnitsManifest | None, str | None]:
        """The units id, the units manifest and the graph id of the main or the base build."""
        p = self.p
        if not base:
            return p.ids.units, p.units, p.ids.graph
        return (None, None, None) if p.base is None else (p.base.units, p.base_units, p.base.graph)

    def units(self, base: str = "") -> _Units:
        id_, m, _ = self._build(base)
        if m is None:
            return _Units([], {})
        if self._units is None or self._units[0] != id_:
            self._units = None      # before the next is read: two do not fit beside each other
            self._units = (id_, self._read_units(m))
        return self._units[1]

    def unit_docs(self, base: str = "") -> Mapping[str, str]:
        if base not in self._unit_docs:
            self._unit_docs[base] = self.units(base).docs
        return self._unit_docs[base]

    def _read_units(self, m: UnitsManifest) -> _Units:
        """The build as rows, each unit joined again and checked. This is done once for all tables:
        five are made of the units."""
        records, docs = {}, {}
        for f in m.units:
            records[f.type] = []
            for n, x in enumerate(_read_unit_file(self.p.path, self.p.snapshot, f).splitlines(), 1):
                try:
                    records[f.type].append(json.loads(x))
                except (ValueError, RecursionError) as e:
                    raise ExchangeError(f"units: line {n} of {f.file} cannot be read "
                                        f"({type(e).__name__}: {str(e)[:200]})") from e
            for u in records[f.type]:
                if u["type"] != f.type or u["doc_id"] not in self.docs or u["unit_id"] != unit_id(
                        u["type"], u["canonical_ref"], u["version"], u["doc_id"]):
                    raise ExchangeError(f"units: {u['unit_id']!r} is not the id of a {f.type} of a "
                                        f"document of the store")
                docs[u["unit_id"]] = u["doc_id"]
            if [u["unit_id"] for u in records[f.type]] != sorted(
                    {u["unit_id"] for u in records[f.type]}):
                raise ExchangeError(f"units: {f.file} is not sorted by unit id")
        doc_of, split = self._doc_of(docs), []

        def joined(records: list[dict], type_: str) -> Iterator[bytes]:
            for n, u in enumerate(records):
                records[n] = None       # the rows take its place in memory
                if not self.has(u["doc_id"]):
                    yield line(u)
                    continue
                x, data = _split_unit(type_, u, doc_of)
                split.append(x)
                yield data
        for f in m.units:
            _same_bytes(f"units: {f.file}", joined(records.pop(f.type), f.type), f.sha256)
        return _Units(split, docs)

    def doc_of(self, base: str) -> Callable[[str], str]:
        return self._doc_of(self.unit_docs(base))

    def _doc_of(self, known: Mapping[str, str]) -> Callable[[str], str]:
        """The document of a unit: of one that the build has not, the one whose id begins with the
        end of the unit's id."""
        def doc_of(unit: str) -> str:
            if (doc := known.get(unit)) is not None:
                return doc
            m = re.search(_UNIT_END.pattern + r"\Z", unit)
            found = self._by16.get(m[1], []) if m else []
            if len(found) != 1:
                raise ExchangeError(f"the reference to {unit[:120]!r} names no unit of a document "
                                    f"of the store, so no rule could hide it")
            return found[0]
        return doc_of

    def graph(self, base: str) -> Graph | None:
        id_ = self._build(base)[2]
        if id_ is None:
            return None
        if self._graph is None or self._graph[0] != id_:
            self._graph = None
            g = load_graph(self.p.path, id_, history=True)
            self._graph = (id_, g if self.cut is None else self.cut.graph(g))
        return self._graph[1]


def _split_unit(type_: str, u: dict, doc_of: Callable[[str], str]) -> tuple[SplitUnit, bytes]:
    """The rows of a unit, which is taken apart, and its line, which the rows give again."""
    name = u["unit_id"]
    try:
        data, x = line(u), SplitUnit(u, doc_of)
        place = {q["id"]: q["position"] for q in x.positions}
        joined = codec.stored(Unit, codec.join_unit(x.unit, x.sources, [
            (k, place.get(k["link_id"])) for k in x.links], x.private), "units")
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError) as e:
        raise ExchangeError(f"units: {name!r} is not in the form of a {type_} that the exchange "
                            f"format knows ({type(e).__name__}: {str(e)[:200]})") from e
    if joined != data:
        raise ExchangeError(f"units: {name!r} would not come back from its rows as it is stored")
    return x, data


def _same_bytes(what: str, joined: Iterable[bytes], stored: str) -> None:
    """Refuse a file whose records, split and joined, are not its bytes."""
    h = hashlib.sha256()
    for data in joined:
        h.update(data)
    if h.hexdigest() != stored:
        raise ExchangeError(f"{what} would not come back from its rows as it is stored: it is not "
                            f"in the form that this version writes")


# -- the tables ------------------------------------------------------------------------------------

class _Tables:
    """A generator per table; `base` is `base_` for the build before the decisions."""

    def __init__(self, p: Parts, access: AccessFiles | None, settings: str | None,
                 cut: Cut | None):
        self.p, self.r, self.files, self.settings = p, _Reader(p, cut), access, settings
        self.cut = cut

    # -- documents

    def _doc_ids(self) -> list[str]:
        return [d for d in self.p.store.doc_ids() if self.r.has(d)]

    def documents(self) -> Iterator[Row]:
        for doc_id in self._doc_ids():
            blob, text, _ = (self.p.path / f for f in document_files(doc_id))
            raw = blob.read_bytes()
            if sha256(raw) != doc_id:
                raise ExchangeError(f"documents: the bytes of {doc_id[:12]} in {blob} are not "
                                    f"those of its id")
            record = self._record(doc_id)
            row = codec.split_document(record, self.p.store.text(doc_id), raw)
            if (row["byte_length"], row["text_length"]) != (len(raw), len(row["text"])):
                raise ExchangeError(f"documents: {doc_id[:12]} has another length than its record "
                                    f"says ({text})")
            yield row

    def _record(self, doc_id: str) -> dict:
        self.p.store.source(doc_id)         # checks the file against the snapshot
        return json.loads((self.p.path / document_files(doc_id)[2]).read_bytes())

    def elements(self) -> Iterator[Row]:
        for doc_id in self._doc_ids():
            data = (self.p.path / document_files(doc_id)[2]).read_bytes()
            record = self._record(doc_id)
            elements = [codec.split_element(e) for e in record["elements"]]
            source = codec.split_document(record, "", b"")
            joined = [codec.join_element(e) for e in sorted(elements, key=lambda e: e["order"])]
            _same_bytes(f"elements: the record of {doc_id[:12]}",
                        [codec.stored(DocRecord, codec.join_document(source, joined), "elements")],
                        sha256(data))
            if any(e["doc_id"] != doc_id for e in elements):
                raise ExchangeError(f"elements: the record of {doc_id[:12]} holds an element of "
                                    f"another document")
            yield from elements

    def _split_dates(self, base: str = "") -> Iterator[tuple[Row, Row | None]]:
        o: Applicability | None = self.p.base_overlay if base else self.p.overlay
        for doc_id, e in sorted(o.records.items()) if o is not None else ():
            if self.r.has(doc_id):
                yield codec.split_envelope(e.model_dump(mode="json"))

    def validity(self, base: str = "") -> Iterator[Row]:
        for row, private in self._split_dates(base):
            if base and private is not None:
                raise ExchangeError(f"{base}validity: the dates of {row['doc_id'][:12]} before the "
                                    f"decisions name a decision, which has no place here")
            yield row

    def validity_private(self) -> Iterator[Row]:
        yield from (private for _, private in self._split_dates() if private is not None)

    # -- access

    def access(self) -> Iterator[Row]:
        for doc_id, principals in sorted(self.p.acl.docs.items()):
            yield from ({"doc_id": doc_id, "principal": x} for x in principals)

    def members(self) -> Iterator[Row]:
        for user, principals in sorted(self.p.acl.directory.items()):
            yield from ({"user": user, "principal": x} for x in principals)

    # -- typed tables

    def _table_rows(self) -> Iterator[tuple[str, int, dict]]:
        """(table, place, record) of every row of the typed tables."""
        for t in self.p.tables.tables if self.p.tables is not None else ():
            for n, x in enumerate(_read_table(self.p.path, self.p.snapshot, t).splitlines()):
                record = json.loads(x)
                if self.r.has(record["doc_id"]):
                    yield t.table, n, record

    def _split_rows(self, check: bool = False) -> Iterator[tuple[int, Row, list[Row]]]:
        """`check`: that each row comes back; once is enough, and `table_rows` asks it."""
        for table, n, record in self._table_rows():
            stored = line(record) if check else None
            row, sources = codec.split_table_row(table, record)
            if check and codec.stored(RowRecord, codec.join_table_row(row, sources),
                                      "table_rows") != stored:
                raise ExchangeError(f"table_rows: row {n + 1} of {table} would not come back from "
                                    f"its rows as it is stored")
            yield n, row, sources

    def table_rows(self) -> Iterator[Row]:
        yield from (row for _, row, _ in self._split_rows(check=True))

    def value_sources(self) -> Iterator[Row]:
        for _, _, sources in self._split_rows():
            yield from sources

    # -- units

    def _split_units(self, base: str) -> list[SplitUnit]:
        return self.r.units(base).split

    def units(self, base: str = "") -> Iterator[Row]:
        yield from (x.unit for x in self._split_units(base))

    def unit_sources(self, base: str = "") -> Iterator[Row]:
        for x in self._split_units(base):
            yield from x.sources

    def unit_links(self, base: str = "") -> Iterator[Row]:
        for x in self._split_units(base):
            yield from x.links

    def unit_private(self, base: str = "") -> Iterator[Row]:
        yield from (x.private for x in self._split_units(base))

    def positions(self, base: str = "") -> Iterator[Row]:
        if not base:
            for n, row, _ in self._split_rows():
                yield {"list": codec.rows_list(row["table"]), "id": row["row_id"], "position": n}
        for x in self._split_units(base):
            yield from x.positions

    # -- the graph

    def nodes(self, base: str = "") -> Iterator[Row]:
        if (g := self.r.graph(base)) is not None:
            if self.cut is None:
                self._check_graph(g, base)
            yield from ({"node_id": i, "kind": n.kind} for i, n in sorted(g.nodes.items()))

    def _split_nodes(self, base: str) -> Iterator[tuple[Row, list[Row]]]:
        if (g := self.r.graph(base)) is None:
            return
        doc_of = self.r.doc_of(base)
        for _, contributions in sorted(g.contributions.items()):
            for doc_id, n in contributions:
                yield codec.split_node(doc_id, n.model_dump(mode="json"), doc_of)

    def _split_edges(self, base: str) -> Iterator[tuple[Row, list[Row]]]:
        g = self.r.graph(base)
        for e in g.edges if g is not None else ():
            yield codec.split_edge(e.model_dump(mode="json"))

    def _check_graph(self, g: Graph, base: str) -> None:
        """Every file of the build but its header comes back from its rows."""
        def of(model: type[BaseModel], record: dict, table: str) -> dict:
            codec.stored(model, record, base + table)
            return record

        files = codec.graph_files(
            ((part["doc_id"], of(Node, codec.join_node(
                g.nodes[part["node_id"]].kind, part, sources), "node_parts"))
             for part, sources in self._split_nodes(base)),
            (of(Edge, codec.join_edge(row, sources), "edges")
             for row, sources in self._split_edges(base)))
        m = g.manifest
        listed = [*m.shards.values(), *m.cross.values(), *([m.history] if m.history else [])]
        if files.keys() - {f.path for f in listed}:
            raise ExchangeError(f"edges: graph {g.graph_id[:12]} holds an edge in another file "
                                f"than its sources say")
        for f in listed:
            _same_bytes(f"graph {g.graph_id[:12]}: {f.path}", [files.get(f.path, b"")], f.sha256)
        if m.pages is not None:
            _same_bytes(f"pages: {m.pages.path} of graph {g.graph_id[:12]}", (
                line(codec.join_page(codec.split_page(page_row(p))))
                for p in sorted(g.pages, key=lambda p: p.page_id)),
                m.pages.sha256)
        _same_bytes(f"names: {m.lexicon.path} of graph {g.graph_id[:12]}",
                    [_json({k: list(v) for k, v in g.lexicon.items()})], m.lexicon.sha256)

    def node_parts(self, base: str = "") -> Iterator[Row]:
        yield from (part for part, _ in self._split_nodes(base))

    def node_sources(self, base: str = "") -> Iterator[Row]:
        for _, sources in self._split_nodes(base):
            yield from sources

    def edges(self, base: str = "") -> Iterator[Row]:
        yield from (row for row, _ in self._split_edges(base))

    def edge_sources(self, base: str = "") -> Iterator[Row]:
        for _, sources in self._split_edges(base):
            yield from sources

    def pages(self, base: str = "") -> Iterator[Row]:
        g = self.r.graph(base)
        for p in g.pages if g is not None else ():
            yield from codec.split_page(page_row(p))

    def names(self, base: str = "") -> Iterator[Row]:
        g = self.r.graph(base)
        for name, ids in sorted(g.lexicon.items()) if g is not None else ():
            yield {"name": name, "node_ids": canon(list(ids))}

    # -- what only the owner reads

    def duplicates(self) -> Iterator[Row]:
        for path in self.p.duplicates:
            data = path.read_bytes()
            overlay = json.loads(data)
            rows = [codec.split_cluster(path.stem, c) for c in overlay.pop("clusters")]
            _same_bytes(f"duplicates: {path.name}", [codec.stored(DedupOverlay, overlay | {
                "clusters": [codec.join_cluster(r) for r in rows]}, "duplicates")], sha256(data))
            for r in rows:
                yield from r

    def proposals(self) -> Iterator[Row]:
        held: dict[str, list[str]] = {}
        for id_ in self.decision_sets:
            s = load_set(self.p.path, id_)
            for p in s.proposals:
                held.setdefault(proposal_id(p), []).append(id_)
        entries = sorted(all_entries(self.p.path), key=lambda e: e.pid)
        if missing := held.keys() - {e.pid for e in entries}:
            raise ExchangeError(f"proposals: the file of {min(missing)[:12]}, which a decision set "
                                f"holds, is missing")
        for e in entries:
            yield codec.split_proposal(e.pid, e.proposal.model_dump(mode="json"),
                                       held.get(e.pid, []), self.p.ids.curation)

    @cached_property
    def decision_sets(self) -> list[str]:
        return sorted(f.stem for f in (self.p.path / CURATION_DIR / "sets").glob("*.json"))

    def decision_log(self) -> Iterator[Row]:
        path = log_path(self.p.path)
        if path.exists():
            _whole(str(path), path.read_bytes())
            for n, d in enumerate(read_log(self.p.path), 1):
                yield codec.split_decision(n, d.model_dump(mode="json"))

    def gaps(self) -> Iterator[Row]:
        path = gaps_path(self.p.path)
        if path.exists():
            _whole(str(path), path.read_bytes())
            for n, g in enumerate(read_gaps(self.p.path), 1):
                yield codec.split_gap(n, g.model_dump(mode="json"))

    def store_files(self) -> Iterator[Row]:
        for f in small_files(self.p):
            yield {"path": f, "bytes": (self.p.path / f).read_bytes()}
        for f in mixed_files(self.p):
            yield {"path": f + HEADER, "bytes": self._header(f)}
        if self.files is not None:
            for f, data in zip(ACCESS_FILES, (self.files.directory, self.files.policy),
                               strict=True):
                yield {"path": f, "bytes": data}

    def _header(self, file: str) -> bytes:
        """The file without its rows. An access list without a principal has no row, so the header
        keeps it, empty."""
        data = (self.p.path / file).read_bytes()
        header = json.loads(data)
        if file.startswith("acl/"):
            if canonical_json(self.p.acl) != data or any(
                    x != sorted(set(x)) for part in ("docs", "directory")
                    for x in header[part].values()):
                raise ExchangeError(f"access: {file} is not in the form that `adr acl sync` writes")
            for part in ("docs", "directory"):
                header[part] = {k: [] for k, v in header[part].items() if not v}
        else:
            del header["clusters" if file.startswith("dedup/") else "records"]
        return line(header)

    # -- the export itself

    def export(self) -> Iterator[Row]:
        """The backend that writes it says whether it enforces access, and that it is complete."""
        yield {"format_version": EXCHANGE_VERSION,
               "scope": "full" if self.cut is None else "view", "corpus": self.p.corpus,
               "acl_synced_at": self.p.acl.model_dump(mode="json")["synced_at"],
               "access_enforced": False, "complete": False}

    def identity(self) -> Row:
        """The row without what is made from all rows. A view has nothing else: each of the others
        names a state of the whole store."""
        if self.cut is not None:
            return dict.fromkeys(c.name for c in TABLES["identity"].columns)
        p = self.p
        base = p.base
        return {
            "exchange_id": None, "tables": None, "snapshot": p.snapshot, "acl_snapshot": p.acl_id,
            "applicability": None if p.overlay is None else p.overlay.overlay_id,
            "duplicates": canon([sha256(d.read_bytes()) for d in p.duplicates]),
            "tables_id": p.tables_id, "units_id": p.ids.units, "graph_id": p.ids.graph,
            "curation": p.ids.curation, "decision_sets": canon(self.decision_sets),
            "base_applicability": None if p.base_overlay is None else p.base_overlay.overlay_id,
            "base_units_id": None if base is None else base.units,
            "base_graph_id": None if base is None else base.graph,
            "search_settings": self.settings}


def search_settings(store_path: Path) -> str | None:
    """The settings of the active index, as `identity.search_settings` has them; None without one.
    Its path on this machine is left out."""
    path = Path(store_path) / "index" / "active.json"
    try:
        settings = json.loads(path.read_bytes())
        del settings["path"]
        return canon(settings)
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, RecursionError) as e:
        raise ExchangeError(f"{path} is damaged, so the search settings are not known; run `adr "
                            f"index` again") from e


def full_rows(store_path: Path, access: AccessFiles | None) -> dict[str, Rows]:
    """For each table of the format, a function that yields its rows for a full export of the store.
    `access` are the owner's access files, checked against the hashes in the access list in use;
    None leaves them out. StoreError for a store that is damaged, or holds what the format has no
    place for; some of it only while the rows are read."""
    return rows_of(parts(store_path), access, search_settings(store_path))


def check_access(files: AccessFiles, access: AclSnapshot,
                 names: tuple[str, str] = ("directory", "policy")) -> None:
    """ExchangeError unless the access list was made from these files. `names` are for the
    message."""
    for name, data, want in ((names[0], files.directory, access.directory_sha256),
                             (names[1], files.policy, access.policy_sha256)):
        if sha256(data) != want:
            raise ExchangeError(f"the access {name} given is not the file that the access list in "
                                f"use was made from")


def rows_of(p: Parts, access: AccessFiles | None, settings: str | None,
            seen: Digests | None = None, cut: Cut | None = None) -> dict[str, Rows]:
    """`full_rows` of a store whose parts are known. `seen` gets the digests of the rows read. With
    `cut` the rows of a view, without the tables that only the owner reads but `identity`."""
    if access is not None:
        check_access(access, p.acl)
    t, seen = _Tables(p, access, settings, cut), seen or Digests()
    names = [n for n, table in TABLES.items()
             if n != "identity" and (cut is None or table.rule != "owner")]

    def checked(name: str) -> Iterator[Row]:
        table = TABLES[name]
        base = BASE if name.startswith(BASE) else ""
        make = getattr(t, name.removeprefix(BASE))
        try:
            rows = make(base) if base else make()
            if cut is not None:
                rows = filter(partial(cut.keep, table), rows)
            yield from seen.watch(table, rows if table.rule == "owner" else _without_ids(
                table, rows, t.r.says))
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError) as e:
            raise ExchangeError(f"{name}: the store holds a record that the exchange format cannot "
                                f"hold ({type(e).__name__}: {str(e)[:200]})") from e

    out: dict[str, Rows] = {name: partial(checked, name) for name in names}

    def identity() -> Iterator[Row]:
        for name in names:
            if name not in seen.done:
                for _ in out[name]():
                    pass
        table, row = TABLES["identity"], t.identity()
        # its digest leaves out the two values that are made from the digests
        tables = table_digests(seen.done | {"identity": [row_digest(table, row)]})
        yield from seen.watch(table, [row | {
            "exchange_id": id_of(tables), "tables": canon(tables) if cut is None else None}])

    return out | {"identity": identity}


def _without_ids(t: Table, rows: Iterable[Row], says: Callable[[str, str], bool]
                 ) -> Iterator[Row]:
    for row in rows:
        no_foreign_ids(t, row, says)
        yield row
