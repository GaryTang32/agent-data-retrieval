"""One stored record as rows, and its rows as the same record (Phase 6B spec §6.1).

`split_x` takes a record's parsed stored JSON apart; `join_x` puts it together again. What has a
column is taken out of the record, so it is in one place only: a wrong column gives a wrong record.
A field that no column and no `rest` takes is an error, so that a field added to a record later
cannot get lost in silence. The exporter joins what it split and compares it with the file it read
(`rows.py`); the import joins what it was given (`rebuild.py`).

Both work on plain JSON values, not on the record models: a model may accept a value in another form
(`1` for `1.0`) and write it back in its own. `stored` is the check that it did not; the export and
the import both ask it."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from pydantic import BaseModel, ValidationError

from adr_store.exchange.model import ExchangeError, Row, canon
from adr_store.records import canonical_json

Path_ = tuple[str, ...]
UNIT_LINKS = "unit_links"       # `positions.list` of the links; a typed table's is `rows_list`


def line(value: Any) -> bytes:
    """A record's stored bytes: canonical JSON and a newline."""
    return (canon(value) + "\n").encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stored(model: type[BaseModel], record: dict, table: str) -> bytes:
    """The bytes that the store writes for this record. ExchangeError when it is no valid `model`,
    or when the model reads a value in another form than the record has it."""
    try:
        data = canonical_json(model.model_validate(record))
    except ValidationError as e:
        first = e.errors(include_input=False, include_url=False)[0]
        raise ExchangeError(f"{table}: no valid {model.__name__}: "
                            f"{'.'.join(map(str, first['loc']))}: {first['msg']}") from e
    if data != line(record):
        raise ExchangeError(f"{table}: a {model.__name__} is not in the form in which it is stored")
    return data


def rows_list(table: str) -> str:
    return f"table_rows/{table}"


def _empty(left: dict, what: str) -> None:
    if left:
        raise ExchangeError(f"{what}: this version of the format has no place for the field "
                            f"{min(left)}")


def _take(record: dict, columns: Mapping[str, Path_]) -> Row:
    """The values at the paths, taken out of `record`; an object left empty goes too."""
    row = {}
    for name, (*above, last) in columns.items():
        at = record
        for k in above:
            at = at[k]
        row[name] = at.pop(last)
    for head in {path[0] for path in columns.values() if len(path) > 1}:
        if record.get(head) == {}:
            del record[head]
    return row


def _give(record: dict, columns: Mapping[str, Path_], row: Row) -> dict:
    for name, (*above, last) in columns.items():
        at = record
        for k in above:
            at = at.setdefault(k, {})
        at[last] = row[name]
    return record


def _same(names: Iterable[str]) -> dict[str, Path_]:
    return {n: (n,) for n in names}


# -- documents -----------------------------------------------------------------------------------

_SOURCE = _same(("doc_id", "uri", "format", "source_version", "license", "text_length",
                 "byte_length", "text_sha256", "extractor", "parser"))
_ELEMENT = {**_same(("element_id", "doc_id", "parent_id", "order", "type", "level", "title", "page",
                     "confidence", "text_sha256")), "start": ("char_start",), "end": ("char_end",)}


def split_document(record: dict, text: str, raw: bytes) -> Row:
    """The row of a document; the record keeps its elements only."""
    row = _take(record["source"], _SOURCE) | {"text": text, "raw": raw}
    _empty(record.pop("source"), f"document {row['doc_id'][:12]}")
    if (version := record.pop("format_version")) != "0.1":
        raise ExchangeError(f"document {row['doc_id'][:12]}: a record of version {version!r}")
    return row


def split_element(e: dict) -> Row:
    return _take(e, _ELEMENT) | {"rest": canon(e)}


def join_document(row: Row, elements: Iterable[dict]) -> dict:
    return {"format_version": "0.1", "source": _give({}, _SOURCE, row),
            "elements": list(elements)}


def join_element(row: Row) -> dict:
    return _give(json.loads(row["rest"]), _ELEMENT, row)


_ENVELOPE = _same(("doc_id", "chain_id", "version_label", "status", "valid_from", "valid_to",
                   "validity_basis", "supersedes", "superseded_by", "jurisdiction", "issuer",
                   "authority_tier"))
_DECIDED = "curation"      # `Provenance.source` is this, a colon and the proposal's id
_PROPOSAL_ID = re.compile("[0-9a-f]{64}")


def _decided(provenance: list[dict]) -> list[dict]:
    """The entries that say a decision gave the value, with or without its proposal."""
    return [p for p in provenance if p["source"].partition(":")[0] == _DECIDED]


def split_envelope(e: dict) -> tuple[Row, Row | None]:
    """The row of a document's dates, and the owner's row for an end that a decision gave: the
    first says so, the second says which proposal, as `units.curated` and `unit_private` do."""
    doc_id, private = e["doc_id"], None
    if found := _decided(e["provenance"]):
        source, _, proposal = found[0]["source"].partition(":")
        if len(found) > 1 or not _PROPOSAL_ID.fullmatch(proposal):
            raise ExchangeError(f"validity: the dates of {doc_id[:12]} name a decision in a form "
                                f"that the exchange format does not know")
        found[0]["source"] = source
        private = {"doc_id": doc_id, "curated_by": proposal}
    row = _take(e, _ENVELOPE) | {"provenance": canon(e.pop("provenance"))}
    _empty(e, f"validity of {doc_id[:12]}")
    return row, private


def join_envelope(row: Row, private: Row | None, table: str) -> dict:
    """ExchangeError, which names `table`, when the two rows do not say the same."""
    provenance = json.loads(row["provenance"])
    found = _decided(provenance)
    if [p["source"] for p in found] != ([] if private is None else [_DECIDED]) or (
            private is not None and not _PROPOSAL_ID.fullmatch(private["curated_by"])):
        raise ExchangeError(f"{table}: the dates of {row['doc_id'][:12]} do not come back: an end "
                            f"that a decision gave needs its proposal in validity_private, and no "
                            f"other may have one")
    if private is not None:
        found[0]["source"] = f"{_DECIDED}:{private['curated_by']}"
    return _give({"provenance": provenance}, _ENVELOPE, row)


# -- typed tables --------------------------------------------------------------------------------

_PROV = _same(("doc_id", "start", "end", "spec_id", "status", "null_reason", "quote",
               "regex_agrees"))


def split_table_row(table: str, record: dict) -> tuple[Row, list[Row]]:
    """A row of a typed table and one source per value. `item` is 0 for the source of a column with
    one value and counts from 1 in a list. An empty list has no source."""
    row_id = sha256(line(record))
    key = {"table": table, "row_id": row_id}
    sources = []
    for column, prov in record["prov"].items():
        for item, p in enumerate(prov, 1) if isinstance(prov, list) else [(0, prov)]:
            failed = canon(p.pop("checks_failed"))
            sources.append(key | {"column": column, "item": item} | _take(p, _PROV)
                           | {"checks_failed": failed})
            _empty(p, f"{table}: a value's source")
    row = key | {"doc_id": record["doc_id"], "data": canon(record["row"])}
    _empty({k: v for k, v in record.items() if k not in ("doc_id", "row", "prov")}, table)
    if any(s["doc_id"] != row["doc_id"] for s in sources):
        raise ExchangeError(f"table_rows: a value of the row {row_id[:12]} of {table} comes from "
                            f"another document than the row")
    return row, sources


def join_table_row(row: Row, sources: Iterable[Row]) -> dict:
    data = json.loads(row["data"])
    prov: dict[str, Any] = {}
    for s in sorted(sources, key=lambda s: (s["column"], s["item"])):
        p = _give({"checks_failed": json.loads(s["checks_failed"])}, _PROV, s)
        if s["item"] == 0 and s["column"] not in prov:
            prov[s["column"]] = p
        elif s["item"] == len(prov.setdefault(s["column"], [])) + 1:
            prov[s["column"]].append(p)
        else:
            raise ExchangeError(f"value_sources: the sources of {s['column']!r} in the row "
                                f"{row['row_id'][:12]} of {row['table']} do not count up")
    for column, value in data.items():
        if value == [] and column not in prov:
            prov[column] = []
    return {"doc_id": row["doc_id"], "row": data, "prov": prov}


# -- units ---------------------------------------------------------------------------------------

_UNIT = {
    **_same(("unit_id", "type", "doc_id", "title", "canonical_ref", "version", "contract")),
    **{n: ("applicability", n) for n in ("status", "effective_from", "effective_to", "chain",
                                         "jurisdiction")},
    **{n: ("governance", n) for n in ("owner", "verifier", "authority_tier", "review_due",
                                      "last_verified_at")},
    **{n: ("lineage", n) for n in ("compiler", "prompt_version", "served_model")},
    "text_sha256": ("hashes", "text")}
_PRIVATE = {"tables_id": ("tables_id",), "meta_sha256": ("hashes", "meta"),
            "cache_key_sha256": ("lineage", "cache_key_sha256")}
_VERSIONS = ("supersedes", "superseded_by")
# where a unit of a type has the text that says most of what it is; it stays in `rest` when the
# value there is not a text
_TEXT: dict[str, Path_] = {
    "rule_card": ("text",), "concept": ("definition", "text"), "table_record": ("description",),
    "procedure": ("when_to_use", "value"), "faq": ("answer", "text")}
_UNIT_LISTS = {"defined_terms": "defined_term", "broader": "broader", "narrower": "narrower"}
_CLOSURE = "closure:"
_LINKED = frozenset({"relation", "ref", "unit_id", "doc_id", "span"})


def _at(body: dict, path: Path_) -> dict | None:
    """The object of `body` that holds the last name of `path`."""
    for k in path[:-1]:
        body = body.get(k)
        if not isinstance(body, dict):
            return None
    return body


class SplitUnit:
    """A unit's rows: `unit`, `sources`, `links`, `private` and `positions`."""

    def __init__(self, record: dict, doc_of: Callable[[str], str]):
        """`doc_of` gives the document of a unit. A link names it, so that a rule can hide the link
        with the document."""
        self._doc_of = doc_of
        self._seen: Counter[str] = Counter()
        self.links: list[Row] = []
        self.positions: list[Row] = []
        row = _take(record, _UNIT)
        self._id, self._doc = row["unit_id"], row["doc_id"]
        curated_by = record.get("lineage", {}).pop("curated_by", [])
        private = _take(record, _PRIVATE) | {
            "curated_by": canon(curated_by), "aids": canon(record.pop("aids"))}
        row["heading_path"] = canon(record.pop("heading_path"))
        self.sources = [self._source(i, s) for i, s in enumerate(record.pop("source_refs"))]
        applicability = record.pop("applicability")
        for relation in _VERSIONS:
            if (to := applicability.pop(relation)) is not None:
                self._link(relation, to)
        if applicability.pop("audience") is not None:
            raise self._error("names an audience")
        _empty(applicability, f"units: applicability of {self._id!r}")
        body = record.pop("body")
        _empty({k: v for k, v in record.items() if v != {}}, f"units: {self._id!r}")
        self._links_of(body)
        refs = body.get("cross_refs")
        # beside a link that is left out, "resolved" would tell of a document that is hidden
        private["resolutions"] = None if refs is None else canon(
            [x.pop("resolution") for x in refs])
        row["pointer_in_doc"], private["pointer_tables_id"] = self._pointer(body)
        row["text"] = None
        at = _at(body, path := _TEXT.get(row["type"], ("",)))
        if at is not None and isinstance(at.get(path[-1]), str):
            row["text"] = at.pop(path[-1])
        self.unit = row | {"curated": bool(curated_by), "rest": canon(body)}
        self.private = {"unit_id": self._id} | private
        del self._doc_of, self._seen        # the rows are kept, these are not

    def _error(self, what: str) -> ExchangeError:
        return ExchangeError(f"units: {self._id!r} {what}")

    def _source(self, item: int, s: dict) -> Row:
        if s["doc_id"] != self._doc:
            raise self._error("quotes another document than its own")
        return {"unit_id": self._id, "item": item} | _take(
            s, _same(("doc_id", "start", "end", "spec_id")))

    def _link(self, relation: str, unit: str | None, *, doc: str | None = None,
              ref: str | None = None, span: tuple[int | None, int | None] = (None, None),
              position: int | None = None) -> None:
        to_doc = doc if unit is None else self._doc_of(unit)
        if to_doc is None or doc is not None and doc != to_doc:
            raise self._error(f"links to {unit!r} as if it were of another document")
        what = canon([self._id, relation, ref, unit, to_doc, *span])
        link_id = sha256(canon([what, self._seen[what]]).encode("utf-8"))
        self._seen[what] += 1
        self.links.append({
            "link_id": link_id, "from_unit": self._id, "from_doc": self._doc, "relation": relation,
            "ref": ref, "to_unit": unit, "to_doc": to_doc, "start": span[0], "end": span[1]})
        if position is not None:
            self.positions.append({"list": UNIT_LINKS, "id": link_id, "position": position})

    def _links_of(self, body: dict) -> None:
        """Take the references to units and documents out of `body`. The lists stay, empty; a
        cross-reference keeps its own words."""
        for i, c in enumerate(body.get("closure") or ()):
            if c.keys() != _LINKED:
                raise self._error("has a closure entry of another form")
            self._link(_CLOSURE + c["relation"], c["unit_id"], doc=c["doc_id"], ref=c["ref"],
                       span=(c["span"][0], c["span"][1]), position=i)
        for i, x in enumerate(body.get("cross_refs") or ()):
            if (to := x.pop("target_unit")) is not None:
                self._link("cross_ref", to, position=i)
        for name, relation in _UNIT_LISTS.items():
            for i, to in enumerate(body.get(name) or ()):
                self._link(relation, to, position=i)
        for name in ("closure", *_UNIT_LISTS):
            if body.get(name):
                body[name] = []

    def _pointer(self, body: dict) -> tuple[bool | None, str | None]:
        if (pointer := body.get("pointer")) is None:
            return None, None
        if (doc := pointer.pop("doc_id")) not in (None, self._doc):
            raise self._error("points into another document than its own")
        return doc is not None, pointer.pop("tables_id")


def join_unit(row: Row, sources: Iterable[Row], links: Iterable[tuple[Row, int | None]],
              private: Row) -> dict:
    """The unit of these rows; `links` are pairs of a link and its position."""
    def error(table: str, what: str) -> ExchangeError:
        return ExchangeError(f"{table}: {what} {row['unit_id']!r}")

    body = json.loads(row["rest"])
    if row["text"] is not None:
        at = _at(body, path := _TEXT.get(row["type"], ("",)))
        if at is None or path[-1] in at:
            raise error("units", "there is no place for the text of")
        at[path[-1]] = row["text"]
    record = _give(_give({}, _UNIT, row), _PRIVATE, private)
    record["heading_path"] = json.loads(row["heading_path"])
    record["aids"] = json.loads(private["aids"])
    if curated_by := json.loads(private["curated_by"]):
        record["lineage"]["curated_by"] = curated_by
    record["applicability"] |= dict.fromkeys((*_VERSIONS, "audience"))
    ordered = sorted(sources, key=lambda s: s["item"])
    if [s["item"] for s in ordered] != list(range(len(ordered))):
        raise error("unit_sources", "the sources do not count up in")
    record["source_refs"] = [_give({}, _same(("doc_id", "start", "end", "spec_id")), s)
                             for s in ordered]
    if (pointer := body.get("pointer")) is not None:
        pointer["doc_id"] = row["doc_id"] if row["pointer_in_doc"] else None
        pointer["tables_id"] = private["pointer_tables_id"]
    refs = body.get("cross_refs")
    resolutions = json.loads(private["resolutions"] or "null")
    if (refs is None) != (resolutions is None) or len(refs or ()) != len(resolutions or ()):
        raise error("unit_private", "not one resolution for each cross-reference of")
    for x, resolution in zip(refs or (), resolutions or (), strict=True):
        x |= {"target_unit": None, "resolution": resolution}
    lists = {relation: name for name, relation in _UNIT_LISTS.items()}
    for link, position in sorted(links, key=lambda p: -1 if p[1] is None else p[1]):
        relation, to = link["relation"], link["to_unit"]
        if relation in _VERSIONS:
            if record["applicability"][relation] is not None or position is not None:
                raise error(UNIT_LINKS, f"{relation} is given twice, or has a position, in")
            record["applicability"][relation] = to
        elif relation == "cross_ref":
            if position is None or not 0 <= position < len(refs or ()) or (
                    refs[position]["target_unit"]):
                raise error(UNIT_LINKS, "a target belongs to no cross-reference of")
            refs[position]["target_unit"] = to
        else:
            closure = relation.startswith(_CLOSURE)
            into = body.get("closure" if closure else lists.get(relation, ""))
            if not isinstance(into, list) or position != len(into):
                raise error(UNIT_LINKS, f"the links {relation!r} do not count up in")
            into.append({"relation": relation.removeprefix(_CLOSURE), "ref": link["ref"],
                         "unit_id": to, "doc_id": link["to_doc"],
                         "span": [link["start"], link["end"]]} if closure else to)
    record["body"] = body
    return record


# -- the graph -----------------------------------------------------------------------------------

_SPAN = _same(("doc_id", "start", "end"))
_EDGE = _same(("edge_id", "predicate", "src", "dst", "valid_from", "valid_to", "valid_reason",
               "recorded_from", "recorded_to"))


def _spans(key: Row, evidence: Iterable[dict]) -> list[Row]:
    out = []
    for item, e in enumerate(evidence):
        out.append(key | {"item": item} | _take(e, _SPAN))
        _empty(e, "graph: a span")
    return out


def _evidence(table: str, sources: Iterable[Row]) -> list[dict]:
    ordered = sorted(sources, key=lambda s: s["item"])
    if [s["item"] for s in ordered] != list(range(len(ordered))):
        raise ExchangeError(f"{table}: the sources {ordered[0]} and following do not count up")
    return [_give({}, _SPAN, s) for s in ordered]


def split_node(doc_id: str, n: dict, doc_of: Callable[[str], str]) -> tuple[Row, list[Row]]:
    """What document `doc_id` says of a node, without the node's kind, and its spans there. The
    document and the unit that the attributes name have columns; both must be the document's own."""
    key = {"node_id": n.pop("node_id"), "doc_id": doc_id}
    where = f"node_parts: {key['node_id']!r} in document {doc_id[:12]}"
    n.pop("kind")
    attrs = n.pop("attrs")
    named = attrs.pop("doc_id") if attrs.get("doc_id") is not None else None
    unit = attrs.pop("unit_id") if isinstance(attrs.get("unit_id"), str) else None
    sources = _spans(key, n.pop("evidence"))
    if (named not in (None, doc_id) or any(s["doc_id"] != doc_id for s in sources)
            or unit is not None and doc_of(unit) != doc_id):
        raise ExchangeError(f"{where} names another document")
    part = key | {"labels": canon(n.pop("labels")), "unit_id": unit,
                  "names_doc": named is not None, "rest": canon(attrs)}
    _empty(n, where)
    return part, sources


def join_node(kind: str, part: Row, sources: Iterable[Row]) -> dict:
    attrs = json.loads(part["rest"])
    if part["names_doc"]:
        attrs["doc_id"] = part["doc_id"]
    if part["unit_id"] is not None:
        attrs["unit_id"] = part["unit_id"]
    return {"node_id": part["node_id"], "kind": kind, "labels": json.loads(part["labels"]),
            "attrs": attrs, "evidence": _evidence("node_sources", sources)}


def split_edge(e: dict) -> tuple[Row, list[Row]]:
    row = _take(e, _EDGE)
    sources = _spans({k: row[k] for k in ("edge_id", "recorded_from")}, e.pop("evidence"))
    _empty(e, f"edges: {row['edge_id']}")
    return row, sources


def join_edge(row: Row, sources: Iterable[Row]) -> dict:
    return _give({"evidence": _evidence("edge_sources", sources)}, _EDGE, row)


def shard_path(doc_id: str) -> str:
    return f"shards/{sha256(doc_id.encode('utf-8'))[:16]}.jsonl"


def edge_path(e: dict) -> str:
    """The file of a build that holds the edge: the history once it is invalidated, else the shard
    of its one source document, or that of its several ones."""
    if e["recorded_to"] is not None:
        return "history.jsonl"
    docs = sorted({x["doc_id"] for x in e["evidence"]})
    if not docs:
        raise ExchangeError(f"edges: {e['edge_id']} has no source")
    return shard_path(docs[0]) if len(docs) == 1 else (
        f"cross/{sha256(chr(10).join(docs).encode('utf-8'))[:16]}.jsonl")


def graph_files(nodes: Iterable[tuple[str, dict]], edges: Iterable[dict]) -> dict[str, bytes]:
    """The shards, cross shards and history of a build from its (document, node) pairs and edges:
    path -> bytes. A file without a line is not among them."""
    of: dict[str, tuple[list[dict], list[dict]]] = {}
    for doc_id, n in nodes:
        of.setdefault(shard_path(doc_id), ([], []))[0].append(n)
    for e in edges:
        of.setdefault(edge_path(e), ([], []))[1].append(e)
    return {path: b"".join(
        [line({"node": n}) for n in sorted(ns, key=lambda n: n["node_id"])]
        + [line({"edge": e}) for e in sorted(es, key=lambda e: (e["edge_id"], e["recorded_from"]))])
        for path, (ns, es) in of.items()}


_PAGE = ("page_id", "concept_id", "title")
_CLAIM = _same(("kind", "text", "via", "cite", "other"))


def split_page(page: dict) -> list[Row]:
    """A row per claim, each with what the page says of itself."""
    head = _take(page, _same(_PAGE))
    if not (claims := page.pop("claims")):
        raise ExchangeError(f"pages: {head['page_id']!r} has no claim")
    _empty(page, f"pages: {head['page_id']!r}")
    out = []
    for item, c in enumerate(claims):
        out.append(head | {"item": item, "keys": canon(c.pop("keys"))}
                   | _take(c.pop("evidence"), _SPAN) | _take(c, _CLAIM))
        _empty(c, f"pages: a claim of {head['page_id']!r}")
    return out


def join_page(rows: Iterable[Row]) -> dict:
    rows = sorted(rows, key=lambda r: r["item"])
    first = rows[0]
    if [r["item"] for r in rows] != list(range(len(rows))) or any(
            r[k] != first[k] for r in rows for k in _PAGE):
        raise ExchangeError(f"pages: the claims of {first['page_id']!r} do not count up, or do not "
                            f"agree on the page")
    return {k: first[k] for k in _PAGE} | {"claims": [
        _give({"evidence": _give({}, _SPAN, r), "keys": json.loads(r["keys"])}, _CLAIM, r)
        for r in rows]}


# -- near-duplicates -----------------------------------------------------------------------------

_CLUSTER = ("cluster_id", "kind", "min_jaccard")


def split_cluster(overlay: str, c: dict) -> list[Row]:
    """A row per passage of a cluster; `edges` are the passages before it that it is like, with how
    much (the Jaccard value)."""
    head = {"overlay": overlay} | _take(c, _same(_CLUSTER))
    members = c.pop("members")
    like: list[list] = [[] for _ in members]
    for i, j, jaccard in c.pop("edges"):
        like[j].append([members[i], jaccard])
    _empty(c, f"duplicates: {head['cluster_id'][:12]}")
    return [head | {"chunk_id": m, "edges": canon(e)} for m, e in zip(members, like, strict=True)]


def join_cluster(rows: Iterable[Row]) -> dict:
    rows = sorted(rows, key=lambda r: r["chunk_id"])
    first = rows[0]
    if any(r[k] != first[k] for r in rows for k in _CLUSTER):
        raise ExchangeError(f"duplicates: the passages of {first['cluster_id'][:12]} do not agree "
                            f"on it")
    at = {r["chunk_id"]: i for i, r in enumerate(rows)}
    try:
        edges = sorted([at[other], j, jaccard] for j, r in enumerate(rows)
                       for other, jaccard in json.loads(r["edges"]))
    except (KeyError, TypeError, ValueError) as e:
        raise ExchangeError(f"duplicates: a passage of {first['cluster_id'][:12]} is like one that "
                            f"is not of it") from e
    return {k: first[k] for k in _CLUSTER} | {"members": list(at), "edges": edges}


# -- decisions -----------------------------------------------------------------------------------

_PROPOSAL = _same(("kind", "answers", "proposer", "via", "proposed_at", "reason"))
_PROPOSAL_JSON = ("target", "change", "evidence")


def split_proposal(proposal_id: str, p: dict, sets: list[str], in_force: str | None) -> Row:
    """`sets` are the decision sets that hold it."""
    row = {"proposal_id": proposal_id, "in_force": in_force in sets, "decision_sets": canon(sets)}
    row |= _take(p, _PROPOSAL) | {k: canon(p.pop(k)) for k in _PROPOSAL_JSON}
    if p.pop("format_version") != "0.1":
        raise ExchangeError(f"proposals: {proposal_id[:12]} is a record of another version")
    _empty(p, f"proposals: {proposal_id[:12]}")
    return row


def join_proposal(row: Row) -> dict:
    return _give({"format_version": "0.1"} | {k: json.loads(row[k]) for k in _PROPOSAL_JSON},
                 _PROPOSAL, row)


_DECISION = _same(("proposal_id", "action", "steward", "note", "decided_at", "self_approved"))
_GAP = _same(("kind", "at"))


def split_decision(number: int, d: dict) -> Row:
    row = {"line": number} | _take(d, _DECISION)
    _empty(d, f"decision_log: line {number}")
    return row


def join_decision(row: Row) -> dict:
    return _give({}, _DECISION, row)


def split_gap(number: int, g: dict) -> Row:
    return {"line": number} | _take(g, _GAP) | {"rest": canon(g)}


def join_gap(row: Row) -> dict:
    return _give(json.loads(row["rest"]), _GAP, row)
