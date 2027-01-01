"""Exports to Neo4j: a node for each row, with the table as its label and the columns as its
properties; the rows of `unit_links` and `edges` are relations between the nodes of units and graph
nodes. A null is a missing property, and an empty text is a property.

**Where.** WHERE is the name of a database of the server at `NEO4J_URI`, with the login of
`NEO4J_USERNAME` and `NEO4J_PASSWORD`; the community edition has one database, `neo4j`. A database
that holds any node is refused. While an export is written it holds a node `ExportClaim`, which a
constraint allows once, so that two exports cannot both write there. After a kill the claim stays,
and the owner empties the database before the next export.

**Relations.** A relation's ends stand for the columns that name them, which it does not have as
properties: `from_unit` and `to_unit` of a link, `src` and `dst` of an edge. A link to what is no
unit of the export goes to the node of the document `to_doc`. The tables of the build before repairs
have labels and types of their own, so that a query over `EDGE` counts nothing twice.

**Nothing of a query is taken from outside.** Labels and types are those below; the database name
goes to the driver as a setting, and every value as a parameter."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from typing import Any

from adr_store.exchange.backend import (
    OVERWRITES,
    Backend,
    batches,
    library,
    one_export_row,
    write_step,
)
from adr_store.exchange.model import BASE, BASED, TABLES, ExchangeError, Row, Table

# the nodes and relations of one transaction
ROWS = 5_000
CLAIM = "ExportClaim"


def _both(names: dict[str, str]) -> dict[str, str]:
    """With the tables of the build before repairs."""
    return names | {BASE + t: f"{BASE.rstrip('_').title()}{v}" for t, v in names.items()
                    if t in BASED}


LABELS = _both({
    "export": "Export", "identity": "Identity", "documents": "Document", "elements": "Element",
    "validity": "Validity", "validity_private": "ValidityPrivate", "access": "Access",
    "members": "Member", "table_rows": "TableRow", "value_sources": "ValueSource",
    "units": "Unit", "unit_sources": "UnitSource", "unit_private": "UnitPrivate", "nodes": "Node",
    "node_parts": "NodePart", "node_sources": "NodeSource", "edge_sources": "EdgeSource",
    "pages": "Page", "names": "Name", "duplicates": "Duplicate", "proposals": "Proposal",
    "decision_log": "DecisionLog", "gaps": "Gap", "positions": "Position",
    "store_files": "StoreFile"})
RELATIONS = {"unit_links": "LINKS", "edges": "EDGE", "base_unit_links": "BASE_LINKS",
             "base_edges": "BASE_EDGE"}
# table of relations -> (table of their ends, its key, the two columns that name the ends)
ENDS = {"unit_links": ("units", "unit_id", "from_unit", "to_unit"),
        "edges": ("nodes", "node_id", "src", "dst")}
# the nodes that a relation is matched to, and the index of each
INDEXED = {**{LABELS[p + t]: k for p in ("", BASE) for t, k, _, _ in ENDS.values()},
           LABELS["documents"]: "doc_id"}


def _ends(table: str) -> tuple[str, str, str, str]:
    """(label of both ends, their key, the column of the start, that of the end)."""
    base = BASE if table.startswith(BASE) else ""
    ends, key, start, end = ENDS[table.removeprefix(base)]
    return LABELS[base + ends], key, start, end


def _shapes() -> set[tuple[str, str, str]]:
    """(type, label of the start, label of the end) of every relation that is written."""
    out = set()
    for table, type_ in RELATIONS.items():
        label = _ends(table)[0]
        out.add((type_, label, label))
        if "unit_links" in table:
            out.add((type_, label, LABELS["documents"]))
    return out


def _driver() -> Any:
    neo4j = library("neo4j")
    uri = os.environ.get("NEO4J_URI")
    if not uri:
        raise ExchangeError("set NEO4J_URI to the address of the Neo4j server, e.g. "
                            "bolt://localhost:7687, and NEO4J_USERNAME and NEO4J_PASSWORD if it "
                            "asks for a login")
    if "@" in uri:      # an error of the driver could show it
        raise ExchangeError("NEO4J_URI holds a login; give it in NEO4J_USERNAME and "
                            "NEO4J_PASSWORD")
    user, password = os.environ.get("NEO4J_USERNAME"), os.environ.get("NEO4J_PASSWORD")
    auth = None if user is None and password is None else (user or "neo4j", password or "")
    return neo4j.GraphDatabase.driver(uri, auth=auth, notifications_min_severity="OFF")


class _Database:
    """One database of a server. Each query is a transaction of its own."""

    def __init__(self, where: str):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{2,62}", where) or where.lower() == "system":
            raise ExchangeError(f"{where[:80]!r} is no name of a database for an export; the "
                                f"community edition of Neo4j has one database, neo4j")
        self.name, self.driver = where, _driver()
        try:
            self.run("MATCH (n) RETURN n LIMIT 0")
        except BaseException as e:
            self.driver.close()
            if getattr(e, "code", None) == "Neo.ClientError.Database.DatabaseNotFound":
                raise ExchangeError(f"the server has no database {where}; the community edition "
                                    f"of Neo4j has one database, neo4j") from e
            raise

    def session(self) -> Any:
        return self.driver.session(database=self.name, fetch_size=200)

    def run(self, query: str, **values: Any) -> tuple[list[Any], Any]:
        """The records and the counters of what changed."""
        with self.session() as session:
            result = session.run(query, **values)
            records = list(result)
            return records, result.consume().counters

    def holds_more_than_the_claim(self) -> bool:
        return bool(self.run(f"MATCH (n) WHERE NOT n:{CLAIM} RETURN 1 LIMIT 1")[0])


class _Writer:
    def __init__(self, where: str):
        self.db = _Database(where)
        self.claimed = False
        self.made: list[str] = []       # the statements that drop what was made for it
        try:
            refused = ExchangeError(f"the database {where} is not empty; {OVERWRITES}. An export "
                                    f"goes to a database without any node")
            if self.db.run("MATCH (n) RETURN 1 LIMIT 1")[0]:
                raise refused
            write_step("claim the database")
            self._schema("CONSTRAINT", "adr_claim",
                         f"FOR (n:{CLAIM}) REQUIRE n.claim IS UNIQUE")
            try:
                self.db.run(f"CREATE (:{CLAIM} {{claim: 1}})")
            except Exception as e:
                if getattr(e, "code", "").endswith("ConstraintValidationFailed"):
                    raise refused from e
                raise
            # something made while we claimed: it is not ours, so that `abort` must not remove it
            if self.db.holds_more_than_the_claim():
                self.db.run(f"MATCH (c:{CLAIM}) DELETE c")
                raise refused
            self.claimed = True
            write_step("make the indexes")
            for label, key in INDEXED.items():
                self._schema("INDEX", f"adr_{label}", f"FOR (n:{label}) ON (n.{key})")
            self.db.run("CALL db.awaitIndexes(300)")
        except BaseException:
            self.abort()
            raise

    def _schema(self, kind: str, name: str, of: str) -> None:
        counters = self.db.run(f"CREATE {kind} {name} IF NOT EXISTS {of}")[1]
        if counters.indexes_added or counters.constraints_added:
            self.made.append(f"DROP {kind} {name}")

    def write(self, table: Table, rows: Iterable[Row]) -> int:
        write_step(f"make the table {table.name}")
        n = 0
        for batch in batches(rows):
            for start in range(0, len(batch), ROWS):
                part = batch[start:start + ROWS]
                write_step(f"write rows of {table.name} from {n}")
                made = self._relations(table, part) if table.name in RELATIONS else self.db.run(
                    f"UNWIND $rows AS r CREATE (n:{LABELS[table.name]}) SET n = r "
                    f"RETURN count(n) AS n", rows=part)[0][0]["n"]
                if made != len(part):
                    raise ExchangeError(f"{table.name}: a row names an end that no table of the "
                                        f"export has, or that two rows have")
                n += len(part)
        return n

    def _relations(self, table: Table, rows: list[Row]) -> int:
        label, key, start, end = _ends(table.name)
        links = "to_doc" in {c.name for c in table.columns}
        given = [{"start": r[start], "end": r[end], "doc": r.get("to_doc"),
                  "props": {k: v for k, v in r.items() if k not in (start, end)},
                  "dangling": {k: v for k, v in r.items() if k != start}} for r in rows]
        match = f"MATCH (a:{label} {{{key}: r.start}}) "
        if links:       # a link to what is no unit of the export goes to its document
            match += (f"OPTIONAL MATCH (u:{label} {{{key}: r.end}}) "
                      f"OPTIONAL MATCH (d:{LABELS['documents']} {{doc_id: r.doc}}) "
                      f"WHERE u IS NULL WITH r, a, coalesce(u, d) AS b, u IS NULL AS dangling "
                      f"WHERE b IS NOT NULL")
            props = "CASE WHEN dangling THEN r.dangling ELSE r.props END"
        else:
            match += f"MATCH (b:{label} {{{key}: r.end}})"
            props = "r.props"
        return self.db.run(f"UNWIND $rows AS r {match} CREATE (a)-[x:{RELATIONS[table.name]}]->(b) "
                           f"SET x = {props} RETURN count(x) AS n", rows=given)[0][0]["n"]

    def finish(self, export: Row) -> None:
        write_step("write rows of export from 0")
        # one transaction: the export is there and the claim is gone, or neither
        self.db.run(f"CREATE (e:{LABELS['export']}) SET e = $row WITH count(e) AS made "
                    f"MATCH (c:{CLAIM}) DELETE c", row=export)
        self.db.driver.close()

    def abort(self) -> None:
        """The database was empty and is claimed, so the nodes with our labels are ours."""
        try:
            if self.claimed:
                for label in (*LABELS.values(), CLAIM):
                    self.db.run(f"MATCH (n:{label}) CALL (n) {{ DETACH DELETE n }} IN "
                                f"TRANSACTIONS OF {ROWS} ROWS")
            for drop in self.made:
                self.db.run(drop)
        finally:
            self.db.driver.close()


class _Reader:
    def __init__(self, where: str):
        self.db = _Database(where)
        self.checked = False

    def export_row(self) -> Row:
        rows = list(self._nodes(TABLES["export"]))
        if not rows:
            raise ExchangeError(f"export: the database {self.db.name} holds no finished export: it "
                                f"has no node Export, which is written last")
        return one_export_row(f"the database {self.db.name}", rows)

    def rows(self, table: Table) -> Iterator[Row]:
        if table.name != "export":
            self._check_shape()
        if table.name in RELATIONS:
            yield from self._relations(table)
        else:
            yield from self._nodes(table)

    def _check_shape(self) -> None:
        """Every node and relation is read as a row of some table, or the database is refused."""
        if self.checked:
            return
        known = set(LABELS.values())
        for r in self.db.run("MATCH (n) RETURN DISTINCT labels(n) AS labels")[0]:
            if len(r["labels"]) != 1 or r["labels"][0] not in known:
                raise ExchangeError(f"export: a node with the labels {str(r['labels'])[:80]} is "
                                    f"none that adr writes")
        shapes = _shapes()
        for r in self.db.run("MATCH (a)-[x]->(b) RETURN DISTINCT type(x) AS type, "
                             "labels(a) AS a, labels(b) AS b")[0]:
            if (r["type"], r["a"][0], r["b"][0]) not in shapes:
                raise ExchangeError(f"export: a relation {r['type'][:80]!r} from {r['a'][0]} to "
                                    f"{r['b'][0]} is none that adr writes")
        self.checked = True

    def _records(self, query: str) -> Iterator[Any]:
        with self.db.session() as session:
            yield from session.run(query)

    def _nodes(self, table: Table) -> Iterator[Row]:
        empty = dict.fromkeys(c.name for c in table.columns)
        for r in self._records(f"MATCH (n:{LABELS[table.name]}) RETURN properties(n) AS p"):
            yield empty | {k: _value(v) for k, v in r["p"].items()}

    def _relations(self, table: Table) -> Iterator[Row]:
        label, key, start, end = _ends(table.name)
        links = "to_doc" in {c.name for c in table.columns}
        empty = dict.fromkeys(c.name for c in table.columns)
        for r in self._records(
                f"MATCH (a:{label})-[x:{RELATIONS[table.name]}]->(b) RETURN properties(x) AS p, "
                f"a.{key} AS start, b:{label} AS same, b.{key} AS end, b.doc_id AS doc"):
            p = {k: _value(v) for k, v in r["p"].items()}
            # what the ends say is not said a second time
            twice = p.keys() & ({start, end} if r["same"] else {start})
            if twice:
                raise ExchangeError(f"{table.name}: a relation has a property {min(twice)}, which "
                                    f"its ends say")
            row = empty | p | {start: r["start"]}
            if r["same"]:
                row[end] = r["end"]
            elif links and p.get("to_doc") != r["doc"]:
                raise ExchangeError(f"{table.name}: a relation goes to another document than it "
                                    f"names")
            yield row

    def close(self) -> None:
        self.db.driver.close()


def _value(v: Any) -> Any:
    return bytes(v) if isinstance(v, bytearray) else v


BACKEND = Backend("neo4j", False, _Writer, _Reader)
