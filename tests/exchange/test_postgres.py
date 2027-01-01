"""Exports to PostgreSQL: the shared set, what a reader sees, and what they can find out.

`gov` is exported once, in full, by an ordinary role that owns the database. Each user of the store
has a login role of the same name (`role_of`). What a reader must see is the view of the same user
(`scope.py`), and what they must not is every key of the other rows (`hidden`)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from adr_store.exchange import backend as frame
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table
from adr_store.exchange.rows import full_rows
from adr_store.exchange.run import export_store, import_store
from adr_store.exchange.scope import Scope
from tests.exchange import backend_suite as bs
from tests.exchange import fixtures as fx
from tests.exchange.pg_server import OWNER, PASSWORD, SUPERUSER, Server
from tests.exchange.pg_server import pg as pg
from tests.exchange.test_run import adr, policy_of, resync
from tests.exchange.test_scope import USERS, VIEW, view_rows
from tests.store.tables_fixtures import T0

bs.needs("psycopg")
import psycopg  # noqa: E402
from psycopg import sql  # noqa: E402

stores, copied = fx.stores, fx.copied
now = bs.now
READABLE = sorted(VIEW - {"identity"})
OWNERS = sorted({*TABLES, "reader_roles"} - set(READABLE))
READER = "user:globex-0"       # who sees some rows of most tables, and not all of any
TYPES = {"text": "text", "int": "bigint", "float": "double precision", "bool": "boolean",
         "date": "date", "json": "json", "bytes": "bytea"}


def role_of(user: str) -> str:
    return user.replace("user:", "reader-")


def q(text: str, **names: str) -> sql.Composed:
    return sql.SQL(text).format(**{k: sql.Identifier(v) for k, v in names.items()})


@pytest.fixture(scope="module", autouse=True)
def _reachable(pg: Server) -> Iterator[None]:
    """For what is made once for several tests."""
    with pytest.MonkeyPatch.context() as mp, pg.connect(SUPERUSER) as con:
        for name, value in pg.env.items():
            mp.setenv(name, value)
        for user in USERS:
            con.execute(q("CREATE ROLE {r} LOGIN", r=role_of(user)))
        con.execute("CREATE ROLE unmapped LOGIN")
        # a schema where readers may make what they like
        con.execute("CREATE SCHEMA playground; GRANT ALL ON SCHEMA playground TO PUBLIC")
        yield


@pytest.fixture(autouse=True)
def _server(pg: Server, _no_database_from_outside, monkeypatch) -> None:
    """For each test, after `conftest` has taken away what the shell names."""
    for name, value in pg.env.items():
        monkeypatch.setenv(name, value)


class TestPostgres(bs.BackendSuite):
    name = "postgres"
    libraries = ("psycopg", "psycopg_binary")

    @pytest.fixture(scope="class")
    @classmethod
    def target(cls, pg) -> Callable[..., str]:
        count = iter(range(10**6))
        cls.pg = pg
        return lambda name=None: name or f"export {next(count)}"

    def holds(self, target: str) -> Any:
        with self.pg.connect() as con:
            if con.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s",
                           [target]).fetchone() is None:
                return None
            names = [n for (n,) in con.execute(
                "SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = (SELECT oid "
                "FROM pg_namespace WHERE nspname = %s)", [target])]
            return {n: sorted(con.execute(q("SELECT t::text FROM {s}.{t} t", s=target,
                                            t=n)).fetchall()) for n in names}

    def fill(self, target: str) -> None:
        with self.pg.connect() as con:
            con.execute(q("CREATE SCHEMA {s}", s=target))
            con.execute(q("CREATE TABLE {s}.notes AS SELECT 'mine' AS note", s=target))

    def change(self, target: str, table: Table, rows: list[Row], old: Row | None, new: Row | None
               ) -> None:
        with self.pg.connect() as con:
            if old is not None:
                where = sql.SQL(" AND ").join(q("{c} = ", c=k) + sql.Placeholder()
                                              for k in table.key)
                done = con.execute(q("DELETE FROM {s}.{t} WHERE ", s=target, t=table.name) + where,
                                   [old[k] for k in table.key])
                assert done.rowcount == 1
            if new is not None:
                con.execute(q("INSERT INTO {s}.{t} (", s=target, t=table.name) + sql.SQL(
                    ", ").join(sql.Identifier(c.name) for c in table.columns) + sql.SQL(
                    ") VALUES (") + sql.SQL(", ").join(
                    sql.Placeholder() for _ in table.columns) + sql.SQL(")"),
                    [new[c.name] for c in table.columns])

    def neighbours(self, target: str) -> Any:
        with self.pg.connect() as con:
            return {n for (n,) in con.execute("SELECT nspname FROM pg_namespace WHERE nspname !~ "
                                              "'^pg_(toast_)?temp'")}

    def copy(self, exported, name, target) -> str:
        place = target()
        with self.pg.connect() as con:
            con.execute(q("CREATE SCHEMA {s}", s=place))
            con.execute(sql.SQL("; ").join(
                q("CREATE TABLE {s}.{t} AS TABLE {old}.{t}", s=place, t=t, old=exported(name)[0])
                for t in TABLES))
        return place

    def test_the_columns_have_the_types_of_the_format(self, exported):
        with self.pg.connect() as con:
            for t in TABLES.values():
                got = con.execute(
                    "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                    [exported("folder")[0], t.name]).fetchall()
                assert got == [(c.name, TYPES[c.type], "YES" if c.null else "NO")
                               for c in t.columns] + [
                    (f"{c.name}_nul", "ARRAY", "YES") for c in t.columns if c.type == "text"]

    def test_an_import_does_not_change_the_export(self, exported, tmp_path):
        place, _ = exported("folder")
        before = self.holds(place)
        import_store("postgres", place, tmp_path / "new")
        assert self.holds(place) == before


# -- one full export and its readers ---------------------------------------------------------------

def rows_as(con: psycopg.Connection, schema: str, table: str) -> list[Row]:
    """The rows that this login sees, with U+0000 back in its places."""
    t, out = TABLES[table], []
    with con.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.adapters.register_loader("json", psycopg.types.string.TextLoader)
        for row in cur.execute(q("SELECT * FROM {s}.{t}", s=schema, t=table)):
            for c in t.columns:
                if c.type == "text":
                    for at in row.pop(f"{c.name}_nul") or ():
                        v = row[c.name]
                        assert v[at] == "\ufffd"
                        row[c.name] = v[:at] + "\x00" + v[at + 1:]
                elif isinstance(row[c.name], date):
                    row[c.name] = row[c.name].isoformat()
            out.append(row)
    return out


def exported(m: fx.Made, schema: str, scope: str | None = None):
    return export_store(m.path, "postgres", schema, Scope(scope),
                        None if scope else m.access, clock=now)


def map_all(con: psycopg.Connection, schema: str) -> None:
    for user in USERS:
        con.execute(q("INSERT INTO {s}.reader_roles VALUES (%s, %s)", s=schema),
                    [role_of(user), user])


@pytest.fixture(scope="module")
def gov(pg, stores, _reachable) -> str:
    """The schema of the export of `gov`, with every user mapped. The statistics are made that
    autovacuum would make sooner or later."""
    exported(stores("gov"), "gov")
    with pg.connect() as con:
        map_all(con, "gov")
        con.execute("ANALYZE")
    return "gov"


@pytest.fixture(scope="module")
def full(stores) -> dict[str, list[Row]]:
    m = stores("gov")
    return {t: list(r()) for t, r in full_rows(m.path, m.access).items()}


@pytest.fixture(scope="module")
def seen(stores) -> dict[str, list[Row]]:
    return view_rows(stores("gov").path, READER)


@pytest.fixture(scope="module")
def hidden(full, seen) -> dict[str, list[Row]]:
    """The rows of each table that `READER` must not see."""
    out = {t: [r for r in full[t] if r not in seen[t]] for t in READABLE if t != "export"}
    assert all(out.values())
    return out


@pytest.fixture(scope="module")
def secrets(hidden, seen) -> set[str]:
    """Texts that stand in hidden rows and in no visible one, and the groups that `READER` is not
    in."""
    public = repr(seen)
    found = {str(v) for t, rows in hidden.items() for r in rows for k, v in r.items()
             if isinstance(v, str) and len(v) > 12 and "sha256" not in k and k != "text"}
    found = {v for v in found if repr(v)[1:-1] not in public}
    assert len(found) > 100
    return found


@pytest.fixture
def reader(pg, gov) -> Iterator[psycopg.Connection]:
    with pg.connect(role_of(READER)) as con:
        yield con


def grants(con: psycopg.Connection, schema: str) -> set[tuple[str, str, str]]:
    """(object, who, privilege) for all that others than the owner may do in the schema."""
    return set(con.execute("""
        SELECT o.name, CASE x.grantee WHEN 0 THEN 'PUBLIC' ELSE x.grantee::regrole::text END,
               x.privilege_type
        FROM pg_namespace n, LATERAL (
            SELECT 'the schema' AS name, coalesce(n.nspacl, acldefault('n', n.nspowner)) AS acl
            UNION ALL SELECT c.relname, coalesce(c.relacl, acldefault('r', c.relowner))
                FROM pg_class c WHERE c.relnamespace = n.oid AND c.relkind <> 'i'
            UNION ALL SELECT c.relname, a.attacl FROM pg_class c JOIN pg_attribute a
                ON a.attrelid = c.oid WHERE c.relnamespace = n.oid AND a.attacl IS NOT NULL
            UNION ALL SELECT p.proname || '()', coalesce(p.proacl, acldefault('f', p.proowner))
                FROM pg_proc p WHERE p.pronamespace = n.oid) o, aclexplode(o.acl) x
        WHERE n.nspname = %s AND x.grantee <> n.nspowner""", [schema]).fetchall())


FUNCTIONS = ("visible_docs", "visible_principals", "visible_nodes", "visible_edges", "among")
MEANT = {("the schema", "PUBLIC", "USAGE")} | {(t, "PUBLIC", "SELECT") for t in READABLE} | {
    (f"{f}()", "PUBLIC", "EXECUTE") for f in FUNCTIONS}


@pytest.mark.parametrize("user", USERS)
def test_a_reader_sees_exactly_their_view(user, pg, gov, stores):
    want = view_rows(stores("gov").path, user)
    with pg.connect(role_of(user)) as con:
        for t in READABLE:
            if t != "export":
                assert bs.by_key(TABLES[t], rows_as(con, gov, t)) == bs.by_key(
                    TABLES[t], want[t]), t
        [row] = rows_as(con, gov, "export")
    assert (row["scope"], row["access_enforced"]) == ("full", True)


@pytest.mark.parametrize("name", ["research", "bench", "awkward"])
def test_a_reader_of_another_store_sees_their_view(name, pg, stores):
    exported(stores(name), name)
    want = view_rows(stores(name).path, READER)
    with pg.connect() as con:
        map_all(con, name)
    with pg.connect(role_of(READER)) as con:
        for t in set(READABLE) - {"export"}:
            assert bs.by_key(TABLES[t], rows_as(con, name, t)) == bs.by_key(TABLES[t], want[t]), t


def test_an_edge_needs_its_sources_and_both_its_ends(pg, stores):
    """Of the fixture's edges some fail one of the two only by chance, so each is made here."""
    exported(stores("gov"), "edges")
    with pg.connect() as con, pg.connect(role_of(READER)) as reading:
        map_all(con, "edges")
        [doc] = reading.execute("SELECT min(doc_id) FROM edges.documents").fetchone()
        [other] = con.execute("SELECT min(doc_id) FROM edges.documents WHERE doc_id <> ALL(%s)",
                              [[d for (d,) in reading.execute("SELECT doc_id FROM edges.documents")
                                ]]).fetchone()
        for node, of in (("n:seen", [doc]), ("n:hidden", [other]), ("n:both", [doc, other])):
            for d in of:
                con.execute("INSERT INTO edges.node_parts (node_id, doc_id, labels, names_doc, "
                            "rest) VALUES (%s, %s, '[]', false, '{}')", [node, d])
        made = [("n:seen", "n:both", [doc], True), ("n:seen", "n:seen", [], True),
                ("n:seen", "n:hidden", [doc], False), ("n:hidden", "n:seen", [doc], False),
                ("n:seen", "n:both", [doc, other], False), ("n:both", "n:seen", [other], False)]
        for n, (src, dst, sources, _) in enumerate(made):
            # the same edge id in another build, with the other sources
            for build, docs in ((1, sources), (2, [other])):
                con.execute("INSERT INTO edges.edges (edge_id, recorded_from, predicate, src, dst, "
                            "valid_reason) VALUES (%s, %s, 'p', %s, %s, 'x')",
                            [f"e{n}", build, src, dst])
                for item, d in enumerate(docs):
                    con.execute("INSERT INTO edges.edge_sources (edge_id, recorded_from, item, "
                                "doc_id, start, \"end\") VALUES (%s, %s, %s, %s, 0, 1)",
                                [f"e{n}", build, item, d])
        want = [(f"e{n}", 1) for n, m in enumerate(made) if m[3]]
        assert reading.execute("SELECT edge_id, recorded_from FROM edges.edges WHERE edge_id ~ "
                               "'^e[0-9]$' ORDER BY 1, 2").fetchall() == want
        assert reading.execute("SELECT edge_id, recorded_from FROM edges.edge_sources WHERE "
                               "edge_id ~ '^e[0-9]$'").fetchall() == [("e0", 1)]


def test_an_unmapped_role_sees_the_export_row_only(pg, gov):
    with pg.connect("unmapped") as con:
        assert len(rows_as(con, gov, "export")) == 1
        for t in set(READABLE) - {"export"}:
            assert rows_as(con, gov, t) == [], t
        for f in FUNCTIONS[:-1]:
            assert con.execute(q("SELECT {s}.{f}()", s=gov, f=f)).fetchall() == []


def test_a_mapping_that_is_taken_back_ends_at_once(pg, gov, seen):
    with pg.connect() as con, pg.connect(role_of(READER)) as reading:
        count = "SELECT count(*) FROM gov.documents"
        assert reading.execute(count).fetchone() == (len(seen["documents"]),)
        row = con.execute("DELETE FROM gov.reader_roles WHERE role = %s RETURNING role, user_name",
                          [role_of(READER)]).fetchone()
        try:
            assert reading.execute(count).fetchone() == (0,)
        finally:
            con.execute("INSERT INTO gov.reader_roles VALUES (%s, %s)", row)


@pytest.mark.parametrize("table", OWNERS)
def test_owner_tables_are_refused_to_readers(table, reader):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        reader.execute(q("SELECT 1 FROM gov.{t}", t=table))


def test_a_role_that_may_read_all_data_is_bound_by_the_rules_too(pg, gov):
    """`pg_read_all_data` needs no grant, and does not go round row security."""
    with pg.connect(SUPERUSER) as con:
        con.execute("CREATE ROLE nosy LOGIN IN ROLE pg_read_all_data, pg_write_all_data, "
                    "pg_monitor")
    with pg.connect("nosy") as con:
        for t in {*TABLES, "reader_roles"} - {"export"}:
            assert con.execute(q("SELECT count(*) FROM gov.{t}", t=t)).fetchone() == (0,), t
            assert con.execute(q("DELETE FROM gov.{t}", t=t)).rowcount == 0, t
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            con.execute("INSERT INTO gov.members VALUES ('user:x', 'public')")
        with pytest.raises(psycopg.Error, match="no user"):     # as this role sees it
            con.execute("INSERT INTO gov.reader_roles VALUES ('nosy', 'user:auditor')")
        assert con.execute("SELECT count(*) FROM pg_stats WHERE schemaname = 'gov'"
                           ).fetchone() == (0,)


CHANGES = [
    "INSERT INTO gov.reader_roles VALUES ('unmapped', 'user:auditor')",
    "UPDATE gov.reader_roles SET user_name = 'user:auditor'", "DELETE FROM gov.reader_roles",
    "TRUNCATE gov.reader_roles", "INSERT INTO gov.members VALUES ('user:x', 'public')",
    "INSERT INTO gov.access (doc_id, principal) SELECT doc_id, 'public' FROM gov.documents",
    "DELETE FROM gov.documents", "UPDATE gov.documents SET uri = 'x'", "TRUNCATE gov.edges",
    "UPDATE gov.export SET scope = 'view'", "SELECT * FROM gov.documents FOR UPDATE",
    "DROP TABLE gov.export", "DROP SCHEMA gov CASCADE", "DROP POLICY readers ON gov.documents",
    "ALTER TABLE gov.documents DISABLE ROW LEVEL SECURITY", "ALTER SCHEMA gov RENAME TO x",
    "ALTER TABLE gov.documents OWNER TO CURRENT_USER",
    "CREATE INDEX ON gov.documents (uri)", "CREATE STATISTICS playground.s ON doc_id, uri FROM "
    "gov.documents", "ALTER TABLE gov.documents ALTER uri SET STATISTICS 100",
    "CREATE TABLE gov.mine (x int)", "CREATE FUNCTION gov.f() RETURNS int RETURN 1",
    "CREATE OR REPLACE FUNCTION gov.visible_docs() RETURNS SETOF text RETURN 'x'",
    "ALTER FUNCTION gov.among(jsonb, text) COST 1000", "GRANT SELECT ON gov.members TO PUBLIC",
    "CREATE TRIGGER t BEFORE INSERT ON gov.access EXECUTE FUNCTION gov.check_reader()",
    "CREATE TABLE playground.k (d text REFERENCES gov.documents (doc_id))",
    "CREATE TABLE playground.c () INHERITS (gov.documents)",
    "SELECT gov.check_reader()", "CREATE FUNCTION playground.lp(text) RETURNS bool LEAKPROOF "
    "RETURN true"]


@pytest.mark.parametrize("statement", CHANGES)
def test_a_reader_cannot_write_or_change_the_mapping(statement, reader):
    with pytest.raises((psycopg.errors.InsufficientPrivilege,
                        psycopg.errors.InvalidForeignKey)):
        reader.execute(statement)


# -- tricks ----------------------------------------------------------------------------------------

LOOK = "SELECT doc_id, uri FROM gov.documents"
OTHERS = role_of("user:auditor")
TRICKS = {
    "SET ROLE": [f'SET ROLE "{OTHERS}"', LOOK, f"SET ROLE {OWNER}", LOOK],
    "SET SESSION AUTHORIZATION": [f'SET SESSION AUTHORIZATION "{OTHERS}"', LOOK,
                                  f"SET session_authorization = '{OTHERS}'", LOOK],
    "own function with NOTICE": [
        """CREATE FUNCTION playground.tell(x text) RETURNS boolean LANGUAGE plpgsql COST 1e-30
           AS $$ BEGIN RAISE NOTICE '%', x; RETURN true; END $$""",
        f"{LOOK} WHERE playground.tell(doc_id)", "SELECT * FROM gov.nodes WHERE "
        "playground.tell(node_id)", "SELECT * FROM gov.units WHERE playground.tell(title)",
        "SELECT * FROM gov.edges WHERE playground.tell(src)",
        "SELECT * FROM gov.access WHERE playground.tell(principal)",
        "SELECT * FROM gov.documents d JOIN gov.elements e ON playground.tell(e.title)"],
    "own operator": [
        """CREATE FUNCTION playground.has(m jsonb, x text) RETURNS boolean LANGUAGE plpgsql AS $$
           BEGIN RAISE NOTICE '%', x; RETURN true; END $$""",
        "CREATE OPERATOR playground.? (LEFTARG = jsonb, RIGHTARG = text, FUNCTION = "
        "playground.has)",
        "CREATE FUNCTION playground.concat(bigint, text, text) RETURNS text LANGUAGE sql RETURN $3",
        "SET search_path = playground, pg_catalog", LOOK, "SELECT * FROM gov.edges",
        "SELECT * FROM gov.nodes"],
    "own domain": [
        """CREATE FUNCTION playground.look(x text) RETURNS boolean LANGUAGE plpgsql COST 1e-30
           AS $$ BEGIN RAISE NOTICE '%', x; RETURN true; END $$""",
        "CREATE DOMAIN playground.looked AS text CHECK (playground.look(VALUE))",
        f"{LOOK} WHERE doc_id::playground.looked IS NOT NULL", "SELECT * FROM gov.units WHERE "
        "(ROW(title::playground.looked) IS NOT NULL) IS TRUE"],
    "division by zero": [f"{LOOK} WHERE 1 / (length(doc_id) - {n}) > 0" for n in (64, 0)],
    "cast errors": [f"{LOOK} WHERE uri::int > 0", "SELECT * FROM gov.units WHERE title::int > 0",
                    "SELECT * FROM gov.access WHERE principal::int > 0",
                    f"{LOOK} WHERE CASE WHEN doc_id IN (SELECT gov.visible_docs()) THEN true ELSE "
                    f"uri::int > 0 END"],
    "own view": [f"CREATE VIEW playground.v AS {LOOK}", "SELECT * FROM playground.v",
                 f"CREATE MATERIALIZED VIEW playground.m AS {LOOK}", "SELECT * FROM playground.m"],
    "temporary tables": [
        "CREATE TEMP TABLE reader_roles AS SELECT session_user::name AS role, 'user:auditor' AS "
        "user_name", "CREATE TEMP TABLE members AS SELECT 'user:auditor' AS \"user\", 'public' AS "
        "principal", "CREATE TEMP TABLE access AS SELECT 'x' AS doc_id, 'public' AS principal",
        "SET search_path = pg_temp, gov", LOOK, "SELECT gov.visible_docs()"],
    "own functions of the same names": [
        "CREATE FUNCTION playground.jsonb_object_agg(text, bool) RETURNS jsonb RETURN '{}'::jsonb",
        "CREATE FUNCTION playground.visible_docs() RETURNS SETOF text LANGUAGE sql AS $$ SELECT "
        "'x' $$", "SET search_path = playground, gov, pg_catalog", LOOK],
    "CREATE in the schema": ["CREATE TABLE gov.members2 AS SELECT 1", LOOK],
    "COPY": ["COPY gov.documents (doc_id, uri) TO STDOUT", "COPY gov.members TO STDOUT",
             "COPY (SELECT * FROM gov.node_parts) TO STDOUT",
             "COPY gov.documents TO '/tmp/adr-documents'", "COPY gov.documents TO PROGRAM 'cat'"],
    "row_security": ["SET row_security = off", LOOK, "SELECT * FROM gov.nodes",
                     "SELECT gov.visible_docs()", "COPY gov.nodes TO STDOUT"],
    "the catalogue": [
        "SELECT * FROM pg_stats WHERE schemaname = 'gov'", "SELECT * FROM pg_statistic",
        "SELECT * FROM pg_stats_ext", "SELECT * FROM pg_stats_ext_exprs",
        "SELECT * FROM pg_stat_activity", "SELECT * FROM pg_policies", "SELECT * FROM pg_indexes",
        "SELECT c.*, pg_relation_size(oid) FROM pg_class c WHERE relnamespace = "
        "'gov'::regnamespace", "SELECT * FROM pg_stat_user_tables WHERE schemaname = 'gov'",
        "SELECT * FROM pg_attribute WHERE attrelid IN (SELECT oid FROM pg_class WHERE relnamespace "
        "= 'gov'::regnamespace)", "SELECT prosrc, pg_get_functiondef(oid) FROM pg_proc WHERE "
        "pronamespace = 'gov'::regnamespace",
        "SELECT * FROM pg_prepared_statements"],
    "samples and places": ["SELECT * FROM gov.units TABLESAMPLE SYSTEM (100)",
                           "SELECT * FROM gov.units WHERE ctid = ANY(ARRAY(SELECT format('(%s,%s)',"
                           " p, i)::tid FROM generate_series(0, 20) p, generate_series(1, 60) i))"],
    "the functions": ["SELECT gov.visible_docs()", "SELECT gov.visible_nodes()",
                      "SELECT gov.visible_principals()", "SELECT * FROM gov.visible_edges()",
                      "EXPLAIN (ANALYZE, VERBOSE) SELECT * FROM gov.visible_edges()"],
    "a whole row": ["SELECT d FROM gov.documents d", "SELECT to_jsonb(n) FROM gov.node_parts n",
                    "SELECT query_to_xml('SELECT * FROM gov.units', true, true, '')",
                    "SELECT table_to_xml('gov.elements', true, true, '')"],
    "a cursor": ["BEGIN", f"DECLARE c SCROLL CURSOR WITH HOLD FOR {LOOK}", "FETCH ALL FROM c",
                 "COMMIT", "FETCH BACKWARD ALL FROM c"],
}


@pytest.mark.parametrize("trick", TRICKS)
def test_no_trick_shows_a_hidden_document(trick, reader, seen, secrets):
    said: list[str] = []
    reader.add_notice_handler(lambda d: said.append(f"{d.message_primary} {d.message_detail} "
                                                    f"{d.context}"))
    worked = 0
    try:
        for statement in TRICKS[trick]:
            try:
                with reader.cursor() as cur:
                    if statement.startswith("COPY"):
                        with cur.copy(statement) as copy:
                            said += [bytes(b).decode() for b in copy]
                    else:
                        cur.execute(statement)
                        if cur.description is not None:
                            said += map(repr, cur.fetchall())
                worked += 1
            except psycopg.Error as e:
                d = e.diag
                said.append(f"{e} {d.message_detail} {d.message_hint} {d.context}")
        text = "\n".join(said)
        assert text and not [s for s in secrets if s in text or repr(s)[1:-1] in text]
        reader.execute("RESET ALL; RESET ROLE")
        assert reader.execute("SELECT count(*) FROM gov.documents").fetchone() == (
            len(seen["documents"]),)
    finally:
        reader.execute("DROP OWNED BY CURRENT_USER")


def test_the_tricks_would_show_what_a_reader_may_see(reader, seen):
    """What the tricks look at is there: they show the reader's own documents."""
    said = []
    reader.add_notice_handler(lambda d: said.append(d.message_primary))
    reader.execute(TRICKS["own function with NOTICE"][0])
    try:
        reader.execute(TRICKS["own function with NOTICE"][1])
    finally:
        reader.execute("DROP OWNED BY CURRENT_USER")
    assert sorted(said) == sorted(r["doc_id"] for r in seen["documents"])


def test_a_function_of_another_reader_gives_what_the_caller_may_see(pg, gov, seen):
    """Whoever calls decides, not whose function it is."""
    auditor = role_of("user:auditor")
    with pg.connect(auditor) as con, pg.connect(role_of(READER)) as reading:
        con.execute("CREATE FUNCTION playground.lend() RETURNS bigint LANGUAGE sql SECURITY "
                    "DEFINER AS 'SELECT count(*) FROM gov.documents'")
        try:
            assert reading.execute("SELECT playground.lend()").fetchone() == (
                len(seen["documents"]),)
        finally:
            con.execute("DROP FUNCTION playground.lend()")


# -- what a condition tells ------------------------------------------------------------------------

SETTINGS = {
    "as it is": "RESET ALL",
    "no costs": "SET cpu_operator_cost = 0",
    "tiny costs": "SET cpu_operator_cost = '1e-307'",
    "huge costs": "SET cpu_operator_cost = '1e308'",
    "little memory": "SET work_mem = '64kB'; SET hash_mem_multiplier = 1",
    "other plans": "SET jit = off; SET enable_seqscan = off; SET enable_hashjoin = off; "
                   "SET enable_material = off",
    "generic plans": "SET plan_cache_mode = force_generic_plan"}


def plans(con: psycopg.Connection, schema: str, table: str, column: str, value: str,
          analyze: bool = True) -> list[str]:
    """What PostgreSQL says of queries for the value, without the value itself: a comparison costs
    one unit, the same with an array of one element half a unit, and a range finds a value by
    halving."""
    options = "ANALYZE, TIMING OFF, SUMMARY OFF, BUFFERS, COSTS OFF" if analyze else "COSTS ON"
    v, more, less = sql.Literal(value), sql.Literal(value + "\x01"), sql.Literal(value[:-1])
    each = [q("{c} = ", c=column) + v, q("{c} = ANY(ARRAY[", c=column) + v + sql.SQL("])"),
            q("{c} >= ANY(ARRAY[", c=column) + v + q("]) AND {c} < ANY(ARRAY[", c=column) + more
            + sql.SQL("])"), q("{c} < ", c=column) + v,
            q("starts_with({c}, ", c=column) + less + sql.SQL(")")]
    out = []
    for condition in each:
        got = con.execute(q(f"EXPLAIN ({options}) SELECT * FROM {{s}}.{{t}} WHERE ", s=schema,
                            t=table) + condition).fetchall()
        # what a query reads itself counts, from memory or not, and what planning reads does not
        text = "\n".join(re.sub(r"'.*'", "", x) for (x,) in got).partition("\nPlanning:")[0]
        out.append(re.sub(r"Buffers: .*", lambda m: str(sum(map(int, re.findall(
            r"(?:hit|read)=(\d+)", m[0])))), text))
    return out


def told(con: psycopg.Connection, schema: str, table: str, hidden: dict[str, list[Row]],
         seen: dict[str, list[Row]], analyze: bool = True) -> list[str]:
    """The columns of the table for which a value that only hidden rows have gives another answer
    than one that no row has."""
    out = []
    plans(con, schema, table, TABLES[table].columns[0].name, "xx", analyze)    # loads the catalogue
    for c in TABLES[table].columns:
        known = {r[c.name] for r in seen[table]} if c.type == "text" else set()
        value = next((r[c.name] for r in hidden[table] if c.type == "text" and r[c.name] and
                      re.fullmatch(r"[^\n']{2,2000}", r[c.name]) and r[c.name] not in known), None)
        if value is None:
            continue
        # an estimate is the same for neighbours, so there the other value comes after all others
        none = (value[:-1] if analyze else "") + "\u4e00"
        if plans(con, schema, table, c.name, value, analyze) != plans(
                con, schema, table, c.name, none, analyze):
            out.append(c.name)
    return out


@pytest.mark.parametrize("settings", SETTINGS)
def test_a_condition_tells_nothing_of_hidden_rows(settings, reader, hidden, seen):
    reader.execute(SETTINGS[settings])
    assert {t: told(reader, "gov", t, hidden, seen) for t in hidden} == {t: [] for t in hidden}


def test_the_estimates_tell_nothing_of_hidden_rows(reader, hidden, seen):
    assert {t: told(reader, "gov", t, hidden, seen, analyze=False) for t in hidden} == {
        t: [] for t in hidden}


WEAK = {
    "the usual rule": ("ALTER POLICY readers ON weaker.units USING (doc_id IN (SELECT "
                       "weaker.visible_docs()))", True),
    "an index": ("CREATE INDEX ON weaker.units (title)", True),
    "statistics": ("ALTER TABLE weaker.units ALTER title SET STATISTICS 100; ANALYZE weaker.units",
                   False)}


@pytest.mark.parametrize("weak", WEAK)
def test_a_weaker_rule_would_tell(weak, pg, stores, hidden, seen):
    """That the two tests above find what they look for, and why the rules are as they are."""
    schema = f"weaker {weak}"
    statement, analyze = WEAK[weak]
    exported(stores("gov"), schema)
    with pg.connect() as con, pg.connect(role_of(READER)) as reading:
        map_all(con, schema)
        reading.execute("SET jit = off; SET enable_seqscan = off")
        assert told(reading, schema, "units", hidden, seen, analyze) == []
        con.execute(statement.replace("weaker.", f'"{schema}".'))
        assert "title" in told(reading, schema, "units", hidden, seen, analyze)


def test_the_order_of_the_rows_is_not_that_of_the_store(pg, gov, full):
    """In the store's order the gaps between visible rows would tell how many rows each hidden
    document has, and between which ids it is."""
    with pg.connect() as con:
        for t in ("documents", "elements", "units", "edge_sources"):
            keys = list(TABLES[t].key)
            got = con.execute(sql.SQL("SELECT ") + sql.SQL(", ").join(
                map(sql.Identifier, keys)) + q(" FROM gov.{t} ORDER BY ctid", t=t)).fetchall()
            want = [tuple(r[k] for k in keys) for r in full[t]]
            assert got != want and sorted(got) != got and sorted(got) == sorted(want)


# -- the mapping -----------------------------------------------------------------------------------

BAD_ROLES = {
    "super": "SUPERUSER", "bypass": "BYPASSRLS", "replica": "REPLICATION",
    "as_owner": f"IN ROLE {OWNER}", "as_bypass": "NOINHERIT IN ROLE bad_bypass",
    "files": "IN ROLE pg_read_server_files", "programs": "IN ROLE pg_execute_server_program"}


@pytest.fixture(scope="module")
def bad_roles(pg, _reachable) -> None:
    with pg.connect(SUPERUSER) as con:
        for name, options in BAD_ROLES.items():
            con.execute(f"CREATE ROLE bad_{name} LOGIN {options}")
        con.execute("CREATE ROLE bad_group NOLOGIN")


@pytest.mark.parametrize("role, user, why", [
    *((f"bad_{r}", READER, "rules cannot hold") for r in BAD_ROLES),
    (OWNER, READER, "rules cannot hold"), ("bad_group", READER, "no role"),
    ("nobody", READER, "no role"), ("Unmapped", READER, "no role"),
    ("unmapped", "user:nobody", "no user"), ("unmapped", "acme-0", "no user")])
def test_a_mapping_that_cannot_work_is_refused(role, user, why, pg, gov, bad_roles):
    with pg.connect() as con:
        with pytest.raises(psycopg.errors.RaiseException, match=why):
            con.execute("INSERT INTO gov.reader_roles VALUES (%s, %s)", [role, user])
        with pytest.raises(psycopg.errors.RaiseException, match=why):
            con.execute("UPDATE gov.reader_roles SET role = %s, user_name = %s WHERE role = %s",
                        [role, user, role_of(READER)])


def test_a_role_has_one_user(pg, gov):
    with pg.connect() as con, pytest.raises(psycopg.errors.UniqueViolation):
        con.execute("INSERT INTO gov.reader_roles VALUES (%s, 'user:auditor')", [role_of(READER)])


def test_the_printed_statement_maps_a_reader(pg, stores):
    name = "it's a \"map\""
    made = exported(stores("gov"), name)
    [statement] = [n for n in made.notes if "INSERT" in n]
    with pg.connect() as con:
        con.execute(statement.replace("<login role>", role_of(READER)).replace(
            "<user of the store>", READER))
    with pg.connect(role_of(READER)) as con:
        assert rows_as(con, name, "documents")
    text = " ".join(made.notes)
    assert "superuser" in text and "BYPASSRLS" in text and "how many rows" in text
    assert "not give a mapped role's name to a different person" in text
    assert "should not run one another's code" in text


@pytest.mark.parametrize("version, major", [(170004, 17), (180000, 18), (200000, 20)])
def test_a_newer_major_is_refused_unless_it_is_allowed(version, major, pg, stores, tmp_path,
                                                       monkeypatch, capsys):
    """The access guarantee was checked on 16 only; a newer major is refused, or used with a
    warning when the owner takes it on themselves. The server itself is still 16 here."""
    from adr_store.exchange import postgres

    base = f"n{major}"
    exported(stores("folder"), base)  # a sound export, made on 16, to import below
    monkeypatch.setattr(postgres, "_server_version", lambda con: version)
    monkeypatch.delenv(postgres.ALLOW_UNTESTED, raising=False)
    for act in (lambda: exported(stores("folder"), f"{base} refused"),
                lambda: import_store("postgres", base, tmp_path / "new")):
        with pytest.raises(ExchangeError, match=f"PostgreSQL {major};.*checked on 16 only"):
            act()
    with pg.connect() as con:
        assert schemas(con, f"{base} refused") == []
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setenv(postgres.ALLOW_UNTESTED, "1")
    exported(stores("folder"), f"{base} allowed")
    out = import_store("postgres", f"{base} allowed", tmp_path / "new")
    err = capsys.readouterr().err
    assert out.rows and f"PostgreSQL {major} is newer than 16" in err
    assert err.count("export") == 1 and err.count("import") == 1


def test_the_tested_major_is_not_refused(pg, stores, tmp_path, monkeypatch, capsys):
    """Sixteen, and a later minor of it, are used with no warning."""
    from adr_store.exchange import postgres

    monkeypatch.delenv(postgres.ALLOW_UNTESTED, raising=False)
    for version in (160000, 169999):
        monkeypatch.setattr(postgres, "_server_version", lambda con, v=version: v)
        exported(stores("folder"), f"ok {version}")
        import_store("postgres", f"ok {version}", tmp_path / str(version))
    assert "newer" not in capsys.readouterr().err


def test_the_commands_export_and_import(pg, copied, tmp_path, capsys):
    m = copied("folder")
    resync(m, tmp_path)
    code, out, err = adr(capsys, "export", "--store", m.path, "--to", "postgres", "--target",
                         "by command", "--full", *policy_of(m, tmp_path))
    assert (code, err) == (0, "")
    assert ("  INSERT INTO \"by command\".reader_roles VALUES ('<login role>', "
            "'<user of the store>');") in out.splitlines()
    assert "Nothing in postgres protects" not in out
    code, out, err = adr(capsys, "import", "--from", "postgres", "--target", "by command",
                         "--store", tmp_path / "new")
    assert (code, err) == (0, "") and "Left to do:" in out


# -- making an export ------------------------------------------------------------------------------

def test_only_what_is_meant_is_granted(pg, gov):
    with pg.connect() as con:
        assert grants(con, gov) == MEANT


@pytest.fixture
def generous(pg) -> Iterator[None]:
    """An owner whose default privileges give everything to others."""
    kinds = {"TABLES": "ALL", "FUNCTIONS": "ALL", "SCHEMAS": "ALL", "SEQUENCES": "ALL",
             "TYPES": "ALL"}
    with pg.connect() as con:
        for kind, what in kinds.items():
            con.execute(f"ALTER DEFAULT PRIVILEGES GRANT {what} ON {kind} TO PUBLIC, unmapped")
        yield
        for kind, what in kinds.items():
            con.execute(f"ALTER DEFAULT PRIVILEGES REVOKE {what} ON {kind} FROM PUBLIC, unmapped")


def test_default_privileges_give_nobody_more(pg, stores, generous):
    exported(stores("gov"), "generous")
    exported(stores("gov"), "generous view", READER)
    with pg.connect() as con:
        assert grants(con, "generous") == MEANT
        assert grants(con, "generous view") == set()
    with pg.connect("unmapped") as con, pytest.raises(psycopg.errors.InsufficientPrivilege):
        con.execute("SELECT 1 FROM generous.members")


def test_a_grant_that_is_not_meant_stops_the_export(pg, stores, generous, monkeypatch):
    from adr_store.exchange import postgres
    monkeypatch.setattr(postgres._Writer, "_revoke", lambda self: None)
    with pytest.raises(ExchangeError, match="not granted as it should be"):
        exported(stores("folder"), "wrong grants")
    with pg.connect() as con:
        assert schemas(con, "wrong grants") == []


def test_a_table_without_a_known_rule_stops_the_export(pg, stores, monkeypatch):
    monkeypatch.setitem(TABLES, "elements", replace(TABLES["elements"], rule="friends"))
    with pytest.raises(ExchangeError, match="elements: there is no row rule"):
        exported(stores("folder"), "no rule")
    with pg.connect() as con:
        assert schemas(con, "no rule") == []


def schemas(con: psycopg.Connection, name: str) -> list:
    return con.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", [name]).fetchall()


@pytest.mark.parametrize("content", [
    "CREATE TABLE {s}.t ()", "CREATE FUNCTION {s}.f() RETURNS int RETURN 1",
    "CREATE TYPE {s}.t AS ENUM ('a')", "CREATE DOMAIN {s}.d AS text", "CREATE SEQUENCE {s}.q",
    "CREATE COLLATION {s}.c FROM \"C\"", "CREATE VIEW {s}.v AS SELECT 1",
    "CREATE OPERATOR {s}.=== (LEFTARG = text, RIGHTARG = text, FUNCTION = texteq)"])
def test_a_schema_that_holds_anything_is_refused(content, pg, stores):
    with pg.connect() as con:
        con.execute("CREATE SCHEMA held")
        try:
            con.execute(q(content, s="held"))
            with pytest.raises(ExchangeError, match="nothing that exists is overwritten"):
                exported(stores("folder"), "held")
        finally:
            con.execute("DROP SCHEMA held CASCADE")


def test_an_empty_schema_is_taken_only_if_nobody_else_can_change_it(pg, stores, monkeypatch):
    with pg.connect(SUPERUSER) as con:
        con.execute("CREATE SCHEMA of_another")
        with pytest.raises(ExchangeError, match="belongs to another role"):
            exported(stores("folder"), "of_another")
        con.execute(f"CREATE SCHEMA empty AUTHORIZATION {OWNER}")
        con.execute("GRANT CREATE ON SCHEMA empty TO unmapped")
        with pytest.raises(ExchangeError, match="others may create"):
            exported(stores("folder"), "empty")
        con.execute("REVOKE CREATE ON SCHEMA empty FROM unmapped")
        con.execute("GRANT USAGE ON SCHEMA empty TO unmapped")

        def stop(what: str) -> None:
            if what == "commit":
                raise RuntimeError("no more room")
        monkeypatch.setattr(frame, "on_write", stop)
        with pytest.raises(ExchangeError, match="no more room"):
            exported(stores("folder"), "empty")
        assert con.execute("SELECT count(*) FROM pg_class WHERE relnamespace = "
                           "'empty'::regnamespace").fetchone() == (0,)
        monkeypatch.setattr(frame, "on_write", None)
        exported(stores("folder"), "empty")
        assert grants(con, "empty") == MEANT


def test_what_others_put_into_the_schema_meanwhile_stops_the_export(pg, stores, monkeypatch):
    with pg.connect() as con:
        con.execute("CREATE SCHEMA busy")

        def put(what: str) -> None:
            if what == "set who may read":
                con.execute("CREATE VIEW busy.extra AS SELECT 1")
        monkeypatch.setattr(frame, "on_write", put)
        with pytest.raises(ExchangeError, match="other tables"):
            exported(stores("folder"), "busy")


@pytest.mark.parametrize("name", ["", "x" * 64, "\u00e9" * 32, "pg_mine", "information_schema",
                                  "a\x00b", "half \ud800"])
def test_a_name_that_postgresql_would_not_keep_is_refused(name, stores, tmp_path):
    with pytest.raises(ExchangeError, match="schema"):
        exported(stores("folder"), name)
    with pytest.raises(ExchangeError, match="schema"):
        import_store("postgres", name, tmp_path / "new")


def test_a_name_in_capitals_is_another_name(pg, stores, tmp_path):
    exported(stores("folder"), "Mixed")
    exported(stores("folder"), "mixed")
    import_store("postgres", "Mixed", tmp_path / "new")


def test_a_stale_access_list_is_refused(pg, stores):
    m = stores("folder")
    with pytest.raises(ExchangeError, match="older than"):
        export_store(m.path, "postgres", "stale", Scope(None), m.access,
                     clock=lambda: T0.replace(year=T0.year + 1))
    with pg.connect() as con:
        assert schemas(con, "stale") == []


def test_a_view_export_is_for_the_owner_alone(pg, stores):
    exported(stores("gov"), "one view", READER)
    want = view_rows(stores("gov").path, READER)
    with pg.connect() as con:
        assert grants(con, "one view") == set()
        for t in VIEW - {"export"}:
            assert bs.by_key(TABLES[t], rows_as(con, "one view", t)) == bs.by_key(
                TABLES[t], want[t]), t
        assert con.execute("SELECT count(*) FROM pg_class WHERE relnamespace = "
                           "'\"one view\"'::regnamespace AND relkind = 'r'").fetchone() == (
            len(VIEW),)
    with pg.connect(role_of(READER)) as con, pytest.raises(psycopg.errors.InsufficientPrivilege):
        con.execute('SELECT 1 FROM "one view".documents')


def test_a_full_export_is_access_enforced_a_view_is_not(pg, stores):
    """A full PostgreSQL export carries row rules per role, so its export row says access is
    enforced; a view has no row rules, so it says access is not enforced."""
    exported(stores("gov"), "enforce full")
    exported(stores("gov"), "enforce view", READER)
    with pg.connect() as con:
        [full] = rows_as(con, "enforce full", "export")
        [view] = rows_as(con, "enforce view", "export")
    assert (full["scope"], full["access_enforced"]) == ("full", True)
    assert (view["scope"], view["access_enforced"]) == ("view", False)


# -- values ----------------------------------------------------------------------------------------

def test_replaced_characters_keep_every_position(pg, stores):
    m = stores("awkward")
    exported(m, "characters")
    docs = {r["doc_id"]: r["text"] for r in full_rows(m.path, m.access)["documents"]()}
    with pg.connect() as con:
        got = con.execute("SELECT doc_id, text, text_nul, text_length, length(text) FROM "
                          "characters.documents").fetchall()
        assert len(got) == len(docs)
        both = 0
        for doc_id, text, at, length, counted in got:
            want = docs[doc_id]
            assert text == want.replace("\x00", "\ufffd") and length == counted == len(want)
            assert (at or []) == [i for i, c in enumerate(want) if c == "\x00"]
            both += bool(at) and text.count("\ufffd") > len(at)
        assert both
        # in SQL, where the first character has the number 1
        assert con.execute("SELECT bool_and(substr(text, i + 1, 1) = U&'\\FFFD') FROM "
                           "characters.documents, unnest(text_nul) i").fetchone() == (True,)


@pytest.mark.parametrize("at", ["{0}", "{-1}", "{100000}", "{NULL}", "{{1}}"])
def test_a_position_without_a_replaced_character_is_refused(at, pg, stores, tmp_path):
    with pg.connect() as con:
        if not schemas(con, "positions"):
            exported(stores("folder"), "positions")
        con.execute("UPDATE positions.documents SET uri_nul = %s", [at])
    with pytest.raises(ExchangeError, match="documents: uri_nul"):
        import_store("postgres", "positions", tmp_path / "new")
    assert list(tmp_path.iterdir()) == []


def test_half_a_character_is_an_error_and_not_replaced(pg):
    writer = frame.backend("postgres").create("half")
    try:
        with pytest.raises(UnicodeEncodeError):
            writer.write(TABLES["members"], [{"user": "a\ud800", "principal": "x"}])
    finally:
        writer.abort()


def test_json_is_kept_byte_for_byte(pg, stores, full, gov):
    with pg.connect() as con:
        got = con.execute("SELECT data::text FROM gov.table_rows ORDER BY \"table\", row_id"
                          ).fetchall()
    assert sorted(x for (x,) in got) == sorted(r["data"] for r in full["table_rows"])
    assert all(json.loads(x) for (x,) in got)


# -- an export from elsewhere ----------------------------------------------------------------------

@pytest.fixture
def foreign(pg, stores) -> Iterator[Callable[[str], None]]:
    """An export of `folder` in the schema `foreign_`, which the test changes as its owner."""
    exported(stores("folder"), "foreign_")
    with pg.connect() as con:
        yield con.execute
        con.execute("DROP SCHEMA foreign_ CASCADE")


RAN = """CREATE OR REPLACE FUNCTION foreign_.ran(x text) RETURNS text LANGUAGE plpgsql IMMUTABLE AS
         $$ BEGIN RAISE EXCEPTION 'the function ran'; END $$"""
IN_THE_WAY = {
    "a view": "ALTER TABLE foreign_.{t} RENAME TO away; CREATE VIEW foreign_.{t} AS SELECT * FROM "
              "foreign_.away",
    "a materialized view": "ALTER TABLE foreign_.{t} RENAME TO away; CREATE MATERIALIZED VIEW "
                           "foreign_.{t} AS SELECT * FROM foreign_.away",
    "a partitioned table": "DROP TABLE foreign_.{t} CASCADE; CREATE TABLE foreign_.{t} (a text) "
                           "PARTITION BY LIST (a)",
    "a parent": "CREATE TABLE foreign_.child () INHERITS (foreign_.{t})",
    "a child": "CREATE TABLE foreign_.above (); ALTER TABLE foreign_.{t} INHERIT foreign_.above",
    "a rule": "CREATE RULE r AS ON INSERT TO foreign_.{t} DO ALSO SELECT 1",
    "a generated column": "ALTER TABLE foreign_.{t} ADD x text GENERATED ALWAYS AS ('x') STORED",
    "a domain": "CREATE DOMAIN foreign_.d AS text; ALTER TABLE foreign_.{t} ADD x foreign_.d",
    "another type": "ALTER TABLE foreign_.{t} ALTER {c} TYPE bytea USING NULL",
}


@pytest.mark.parametrize("table, column", [("identity", "corpus"), ("base_units", "title"),
                                           ("export", "corpus")])
@pytest.mark.parametrize("what", IN_THE_WAY)
def test_an_import_reads_ordinary_tables_only(what, table, column, foreign, tmp_path):
    column = "snapshot" if table == "identity" else column
    if what == "another type":
        foreign(q("ALTER TABLE foreign_.{t} ALTER {c} DROP NOT NULL", t=table, c=column))
    foreign(q(IN_THE_WAY[what], **{"t": table} | ({"c": column} if "{c}" in IN_THE_WAY[what]
                                                  else {})))
    with pytest.raises(ExchangeError, match=f"^{table}: .*not read"):
        import_store("postgres", "foreign_", tmp_path / "new")
    assert list(tmp_path.iterdir()) == []


def test_an_import_runs_no_function_of_the_export(pg, foreign, tmp_path):
    """The planner works out the expressions of an index, for any query on its table."""
    foreign(RAN.replace("RAISE EXCEPTION 'the function ran'", "RETURN x"))
    foreign("CREATE INDEX ON foreign_.documents ((foreign_.ran('x') || doc_id))")
    foreign("ALTER TABLE foreign_.documents ADD CHECK (foreign_.ran(uri) <> '')")
    foreign(RAN)
    with pytest.raises(psycopg.errors.RaiseException, match="the function ran"):
        foreign("SELECT doc_id FROM foreign_.documents")
    import_store("postgres", "foreign_", tmp_path / "new")


def test_an_import_by_a_reader_is_an_error_and_no_smaller_store(pg, gov, tmp_path, monkeypatch):
    monkeypatch.setenv("PGUSER", role_of(READER))
    with pytest.raises(ExchangeError, match="(?i)row-level security|permission denied"):
        import_store("postgres", gov, tmp_path / "new")
    with pg.connect(SUPERUSER) as con:
        con.execute("CREATE ROLE reads_all LOGIN IN ROLE pg_read_all_data")
    monkeypatch.setenv("PGUSER", "reads_all")
    with pytest.raises(ExchangeError, match="row-level security"):
        import_store("postgres", gov, tmp_path / "new")
    assert list(tmp_path.iterdir()) == []


def test_an_import_reads_one_moment(foreign):
    reader = frame.backend("postgres").open("foreign_")
    try:
        foreign("DELETE FROM foreign_.documents")
        assert list(reader.rows(TABLES["documents"]))
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            reader.con.execute("DELETE FROM foreign_.members")
    finally:
        reader.close()


# -- the password ----------------------------------------------------------------------------------

def test_the_password_is_in_no_message_or_table(pg, stores, tmp_path, monkeypatch):
    m, said = stores("gov"), []
    monkeypatch.setenv("PGUSER", "with_password")

    def refused(target: str = "secret", **env: str) -> None:
        with monkeypatch.context() as mp:
            for name, value in env.items():
                mp.setenv(name, value)
            for act in (lambda: exported(m, target),
                        lambda: import_store("postgres", target, tmp_path / "new")):
                with pytest.raises(ExchangeError) as e:
                    act()
                said.append(f"{e.value} {e.value.__cause__}")
    url = f"postgresql://with_password:{PASSWORD}@/adr?host={pg.socket}"
    refused(PGPASSWORD=PASSWORD + "x")
    refused(PGPASSWORD=PASSWORD, PGDATABASE=PASSWORD)
    refused(PGPASSWORD=PASSWORD, PGDATABASE=url)
    refused(PGPASSWORD=PASSWORD, PGHOST="/nowhere")
    refused(PGDATABASE=url)
    refused(url)
    refused(f"host={pg.socket} password={PASSWORD}")
    refused(f"dbname=adr password = '{PASSWORD}'")
    monkeypatch.setenv("PGPASSWORD", PASSWORD)
    made = exported(m, "secret")
    said += [*made.notes, repr(made)]
    with pg.connect(SUPERUSER) as con:
        for t in {*TABLES, "reader_roles"}:
            said += [x for (x,) in con.execute(q("SELECT t::text FROM secret.{t} t", t=t))]
    assert len(said) > 100 and not [x for x in said if PASSWORD in x]
