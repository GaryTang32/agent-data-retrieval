"""Queries that read an export in the target's own language, for criterion E2 (Phase 6B spec §9).

Each backend has one query set here, written by hand in that system's own language, that reads the
lineage of every value and unit source (document, start, end, `spec_id`), the access pairs, and
cuts the quoted span from the exported text. It imports nothing from `adr_store.exchange`:
if the exporter had a bug the toolkit shares, this would not share it. The probe (`exchange.py`)
compares what these return with the store's own records.

**Offsets.** The store counts characters from 0. DuckDB and PostgreSQL `substr`/`substring` count
from 1 by characters, so the start is `start + 1` and the length is `end - start`. Neo4j
`substring` counts from 0. Iceberg has no query language of its own for a join or a substring,
so its rows are read with `pyiceberg` and the span is cut in Python; that shares no exporter code.

**U+0000 in PostgreSQL** is held as U+FFFD, so a span cut there has U+FFFD where the store has
U+0000; the probe compares after folding the store's U+0000 to U+FFFD."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any


def read(backend: str, target: str) -> dict[str, Any]:
    """The lineage of `target`: `value_sources` and `unit_sources` rows with their cut span, and the
    `access` pairs. Keys name the rows so the probe can line them up with the store."""
    return {"ducklake": _ducklake, "iceberg": _iceberg, "postgres": _postgres,
            "neo4j": _neo4j}[backend](target)


# -- DuckLake ------------------------------------------------------------------------------------

_VALUE_SQL = ('SELECT v."table", v.row_id, v."column", v.item, v.doc_id, v."start", v."end", '
              'v.spec_id, CASE WHEN v."start" IS NOT NULL AND d.text IS NOT NULL THEN '
              'substr(d.text, v."start" + 1, v."end" - v."start") END AS span '
              'FROM {q}value_sources v LEFT JOIN {q}documents d ON d.doc_id = v.doc_id')
_UNIT_SQL = ('SELECT u.unit_id, u.item, u.doc_id, u."start", u."end", u.spec_id, '
             'CASE WHEN u."start" IS NOT NULL AND d.text IS NOT NULL THEN '
             'substr(d.text, u."start" + 1, u."end" - u."start") END AS span '
             'FROM {q}unit_sources u LEFT JOIN {q}documents d ON d.doc_id = u.doc_id')
_ACCESS_SQL = "SELECT doc_id, principal FROM {q}access"


def _ducklake(target: str) -> dict[str, Any]:
    import duckdb

    data = str(Path(target) / "data")
    con = duckdb.connect()
    try:
        con.execute("LOAD ducklake")
        con.execute(f"ATTACH 'ducklake:{target}/catalog.ducklake' AS lake (DATA_PATH '{data}', "
                    "READ_ONLY)")
        q = "lake."
        value = _rows(con.execute(_VALUE_SQL.format(q=q)))
        unit = _rows(con.execute(_UNIT_SQL.format(q=q)))
        access = {(r[0], r[1]) for r in con.execute(_ACCESS_SQL.format(q=q)).fetchall()}
    finally:
        con.close()
    return {"value_sources": value, "unit_sources": unit, "access": access}


def _rows(result: Any) -> list[dict]:
    cols = [d[0] for d in result.description]
    return [dict(zip(cols, row, strict=True)) for row in result.fetchall()]


# -- PostgreSQL ----------------------------------------------------------------------------------

_PG_VALUE = ('SELECT v."table", v.row_id, v."column", v.item, v.doc_id, v."start", v."end", '
             'v.spec_id, CASE WHEN v."start" IS NOT NULL AND d.text IS NOT NULL THEN '
             'substring(d.text FROM (v."start" + 1)::int '
             'FOR (v."end" - v."start")::int) END AS span '
             'FROM {s}.value_sources v LEFT JOIN {s}.documents d ON d.doc_id = v.doc_id')
_PG_UNIT = ('SELECT u.unit_id, u.item, u.doc_id, u."start", u."end", u.spec_id, '
            'CASE WHEN u."start" IS NOT NULL AND d.text IS NOT NULL THEN '
            'substring(d.text FROM (u."start" + 1)::int '
            'FOR (u."end" - u."start")::int) END AS span '
            'FROM {s}.unit_sources u LEFT JOIN {s}.documents d ON d.doc_id = u.doc_id')


def _postgres(target: str) -> dict[str, Any]:
    import psycopg
    from psycopg import sql

    s = sql.Identifier(target)
    con = psycopg.connect("", autocommit=True)
    try:
        con.execute("SET search_path = pg_catalog")
        with con.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.adapters.register_loader("json", psycopg.types.string.TextLoader)
            value = list(cur.execute(sql.SQL(_PG_VALUE).format(s=s)))
            unit = list(cur.execute(sql.SQL(_PG_UNIT).format(s=s)))
        access = {(r[0], r[1]) for r in con.execute(
            sql.SQL("SELECT doc_id, principal FROM {s}.access").format(s=s)).fetchall()}
    finally:
        con.close()
    return {"value_sources": value, "unit_sources": unit, "access": access, "pg_nul": True}


# -- Neo4j ---------------------------------------------------------------------------------------

_CY_VALUE = ('MATCH (v:ValueSource) OPTIONAL MATCH (d:Document {doc_id: v.doc_id}) '
             'RETURN v.`table` AS `table`, v.row_id AS row_id, v.`column` AS `column`, '
             'v.item AS item, v.doc_id AS doc_id, v.`start` AS `start`, v.`end` AS `end`, '
             'v.spec_id AS spec_id, CASE WHEN v.`start` IS NOT NULL AND d.text IS NOT NULL '
             'THEN substring(d.text, v.`start`, v.`end` - v.`start`) END AS span')
_CY_UNIT = ('MATCH (u:UnitSource) OPTIONAL MATCH (d:Document {doc_id: u.doc_id}) '
            'RETURN u.unit_id AS unit_id, u.item AS item, u.doc_id AS doc_id, '
            'u.`start` AS `start`, u.`end` AS `end`, u.spec_id AS spec_id, '
            'CASE WHEN u.`start` IS NOT NULL AND d.text IS NOT NULL '
            'THEN substring(d.text, u.`start`, u.`end` - u.`start`) END AS span')


def _neo4j(target: str) -> dict[str, Any]:
    import os

    import neo4j

    uri, user, password = (os.environ.get(k) for k in
                           ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD"))
    auth = (user, password) if user and password else None
    with neo4j.GraphDatabase.driver(uri, auth=auth, notifications_min_severity="OFF") as driver:
        with driver.session(database=target) as session:
            value = [dict(r) for r in session.run(_CY_VALUE)]
            unit = [dict(r) for r in session.run(_CY_UNIT)]
            access = {(r["doc_id"], r["principal"]) for r in
                      session.run("MATCH (a:Access) RETURN a.doc_id AS doc_id, "
                                  "a.principal AS principal")}
    return {"value_sources": value, "unit_sources": unit, "access": access}


# -- Iceberg -------------------------------------------------------------------------------------

def _iceberg(target: str) -> dict[str, Any]:
    from pyiceberg.catalog.sql import SqlCatalog

    cat = SqlCatalog("adr", uri=f"sqlite:///{target}/catalog.db",
                     **{"py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO"})
    text = {r["doc_id"]: r["text"] for r in _scan(cat, "documents", ("doc_id", "text"))}

    def span(doc: str, start: Any, end: Any) -> Any:
        if start is None or doc not in text or text[doc] is None:
            return None
        return text[doc][start:end]

    value = [{**r, "span": span(r["doc_id"], r["start"], r["end"])} for r in _scan(
        cat, "value_sources",
        ("table", "row_id", "column", "item", "doc_id", "start", "end", "spec_id"))]
    unit = [{**r, "span": span(r["doc_id"], r["start"], r["end"])} for r in _scan(
        cat, "unit_sources", ("unit_id", "item", "doc_id", "start", "end", "spec_id"))]
    access = {(r["doc_id"], r["principal"]) for r in _scan(cat, "access", ("doc_id", "principal"))}
    return {"value_sources": value, "unit_sources": unit, "access": access}


def _scan(cat: Any, table: str, fields: tuple[str, ...]) -> Iterator[dict]:
    scan = cat.load_table(f"adr.{table}").scan(selected_fields=fields)
    for batch in scan.to_arrow_batch_reader():
        yield from batch.to_pylist()
