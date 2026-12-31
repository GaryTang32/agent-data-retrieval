"""Exports to PostgreSQL: one schema, whose name is the target, in the database that the `PG*`
variables of the environment name. An export is one transaction: a stopped one leaves nothing.

**The row rules** (Phase 6B spec §7). Others may log in to this database, so a full export makes a
rule for each table that readers may see, from the word in `Table.rule`, and grants SELECT on it to
everybody. Which documents a reader sees comes from `reader_roles`, which maps the login role
(`session_user`, so `SET ROLE` changes nothing) to a user of the store. All other tables are the
owner's: no grant, and row security without a rule, which stops `pg_read_all_data` too. A view
export has no rules and grants nothing.

**What a rule alone would not hide.** PostgreSQL evaluates a condition of the reader before the rule
when its operator is marked leakproof, as `=` and `<` for text are, and it is cheaper or an index
answers it. No row comes out, but `EXPLAIN ANALYZE` tells whether a hidden row met the condition,
and by halving that gives the hidden text. So:
- The rule is one function, `among`, whose declared cost is next to nothing: it always comes first.
  It must not be inlined, so it is in PL/pgSQL. What it compares with is worked out once per query.
- The tables that readers see have no index and no column statistics, from which the planner makes
  the estimates that everybody can read.
- Their rows are in random order: gaps between the places of visible rows tell only how many rows
  are hidden.

The number and size of rows are open to every login, and how many have an empty field or a yes/no
value. That cannot be closed (`hints` says so).

**The functions** run as the owner where they must read what a reader may not. Their bodies are
bound to the tables when they are made, and `among`, which runs as the reader, names its operators
with their schema: otherwise a reader's own operator would be called with the ids of all rows.

**U+0000** cannot be in a text here. It is written as U+FFFD, and `<column>_nul` has the positions,
counted from 0 as all positions of the format.

**An export to import can come from anybody.** The import reads with COPY, which runs neither rules
nor functions nor the planner, and takes ordinary tables with columns of the expected built-in types
only."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Iterator
from datetime import date
from typing import Any

from adr_store.exchange.backend import (
    OVERWRITES,
    Backend,
    batches,
    library,
    one_export_row,
    write_step,
)
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table

READER_ROLES = "reader_roles"
LOADING = "loading"         # where rows are before they get their order; gone at the end
OLDEST = 160000             # before 16 a role with CREATEROLE could make itself the owner
# The access guarantee (a reader cannot read a hidden row through EXPLAIN, estimates or the
# catalogue) rests on how PostgreSQL 16 orders a query's conditions, and was tried on 16 only. A
# later major is refused, unless ADR_PG_ALLOW_UNTESTED is set; raise this when a newer one is
# checked.
NEWEST_TESTED_MAJOR = 16
ALLOW_UNTESTED = "ADR_PG_ALLOW_UNTESTED"
_TYPES = {"text": "text", "json": "json", "int": "int8", "float": "float8", "bool": "bool",
          "date": "date", "bytes": "bytea"}
_NUL = "_nul"
_NUL_TYPE = "int4[]"
_PATH = "pg_catalog, pg_temp"
# as whom a role can read everything, whatever is mapped
_UNBOUND = ("a superuser, the owner of the export, or a role that has BYPASSRLS or REPLICATION or "
            "can use the server's files")


def _sql(text: str, **names: Any) -> Any:
    """The statement; `{name}` is a quoted name, or a part that is SQL already."""
    sql = library("psycopg.sql")
    return sql.SQL(text).format(**{
        k: v if isinstance(v, sql.Composable) else sql.Identifier(v) for k, v in names.items()})


def _list(parts: Iterable[Any], by: str = ", ") -> Any:
    return library("psycopg.sql").SQL(by).join(parts)


# -- the connection --------------------------------------------------------------------------------

def _schema(where: str) -> str:
    """The name of the schema. What looks like a connection string is refused and not repeated: it
    can hold a password."""
    library("psycopg")      # a missing library is told first, as by the other systems
    if "://" in where or re.search(r"\b(password|host|user|dbname)\s*=", where, re.IGNORECASE):
        raise ExchangeError("the target is the name of a schema, not a connection string: the "
                            "database comes from the environment (PGHOST, PGDATABASE, PGUSER, "
                            "PGPASSWORD or a password file)")
    try:
        size = len(where.encode("utf-8"))
    except UnicodeEncodeError:
        size = 0
    if not 0 < size <= 63 or "\x00" in where:
        raise ExchangeError("the target is the name of a schema: 1 to 63 bytes of UTF-8, without "
                            "U+0000")
    if where.startswith("pg_") or where == "information_schema":
        raise ExchangeError(f"the schema name {where!r} is kept for PostgreSQL itself")
    return where


def _connect() -> Any:
    psycopg = library("psycopg")
    try:
        con = psycopg.connect("", client_encoding="utf8", autocommit=True,
                              application_name="adr")
    except psycopg.Error as e:
        raise ExchangeError(f"no connection to PostgreSQL with the PG* variables of the "
                            f"environment: {_without_secrets(str(e))[:400]}") from None
    try:
        # the store is read between two statements, which can take minutes
        for setting in (f"search_path = {_PATH}", "statement_timeout = 0",
                        "idle_in_transaction_session_timeout = 0"):
            con.execute(f"SET {setting}")
        [encoding] = con.execute("SHOW server_encoding").fetchone()
        if encoding != "UTF8":
            raise ExchangeError(f"the database has the encoding {encoding}; an export needs UTF8")
    except BaseException:
        con.close()
        raise
    return con


def _without_secrets(text: str) -> str:
    """PostgreSQL repeats names in its messages, and somebody may have put a connection string or
    the password where a name belongs."""
    text = re.sub(r"\w+://[^\s\"]*|\bpassword\s*=\s*('([^'\\]|\\.)*'|\S+)", "(left out)",
                  " ".join(text.split()), flags=re.IGNORECASE)
    secret = os.environ.get("PGPASSWORD")
    return text.replace(secret, "(left out)") if secret else text


def _server_version(con: Any) -> int:
    return con.info.server_version


def _refuse_newer(con: Any, doing: str) -> None:
    """Refuse a major newer than the newest that the access rules were checked on; with
    ADR_PG_ALLOW_UNTESTED set, go on and print one warning instead. A `doing` names export or
    import, for the message."""
    major = _server_version(con) // 10000
    if major <= NEWEST_TESTED_MAJOR:
        return
    if os.environ.get(ALLOW_UNTESTED) != "1":
        raise ExchangeError(
            f"this server is PostgreSQL {major}; the row rules that keep hidden rows from a reader "
            f"were checked on {NEWEST_TESTED_MAJOR} only, and are not known to hold on a newer "
            f"major. Set {ALLOW_UNTESTED}=1 to go on, having checked it yourself.")
    print(f"warning: PostgreSQL {major} is newer than {NEWEST_TESTED_MAJOR}, the newest the row "
          f"rules were checked on; that a reader cannot read a hidden row through EXPLAIN is only "
          f"assumed here ({doing}).", file=sys.stderr)


def _columns(table: Table) -> list[tuple[str, str, bool]]:
    """(name, type, whether it can be null) of each column, those of the positions at the end."""
    return [(c.name, _TYPES[c.type], c.null) for c in table.columns] + [
        (c.name + _NUL, _NUL_TYPE, True) for c in table.columns if c.type == "text"]


# -- the row rules ---------------------------------------------------------------------------------

# Who sees what. An edge has a function too: under the rule of `edge_sources` a query as the reader
# would not find the sources that hide an edge.
_FUNCTIONS = """
CREATE FUNCTION {s}.visible_docs() RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp BEGIN ATOMIC
SELECT DISTINCT a.doc_id FROM {s}.access a JOIN {s}.members m USING (principal)
JOIN {s}.reader_roles r ON r.user_name = m."user" WHERE r.role = session_user;
END;
CREATE FUNCTION {s}.visible_principals() RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp BEGIN ATOMIC
SELECT DISTINCT a.principal FROM {s}.access a JOIN {s}.members m USING (principal)
JOIN {s}.reader_roles r ON r.user_name = m."user" WHERE r.role = session_user;
END;
CREATE FUNCTION {s}.visible_nodes() RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp BEGIN ATOMIC
SELECT DISTINCT p.node_id FROM {s}.node_parts p WHERE p.doc_id IN (SELECT {s}.visible_docs());
END;
CREATE FUNCTION {s}.visible_edges() RETURNS TABLE (edge_id text, recorded_from bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp BEGIN ATOMIC
WITH nodes AS MATERIALIZED (SELECT {s}.visible_nodes() AS node_id)
SELECT e.edge_id, e.recorded_from FROM {s}.edges e
WHERE e.src IN (SELECT n.node_id FROM nodes n) AND e.dst IN (SELECT n.node_id FROM nodes n)
AND NOT EXISTS (SELECT FROM {s}.edge_sources x WHERE x.edge_id = e.edge_id
AND x.recorded_from = e.recorded_from AND x.doc_id NOT IN (SELECT {s}.visible_docs()));
END;
CREATE FUNCTION {s}.among(mine jsonb, one text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT COST 1e-9 AS $$
BEGIN RETURN mine OPERATOR(pg_catalog.?) one; END $$;
CREATE FUNCTION {s}.among(mine jsonb, one text, build bigint) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT COST 1e-9 AS $$
BEGIN RETURN mine OPERATOR(pg_catalog.?) pg_catalog.concat(build, ' ', one); END $$;
"""
_FOR_READERS = {"visible_docs", "visible_principals", "visible_nodes", "visible_edges", "among"}
# A mapping that would not hold is refused. What becomes of the role later nobody can see here.
_CHECK = """
CREATE FUNCTION {s}.check_reader() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE known boolean; login boolean;
BEGIN
SELECT r.rolcanlogin INTO login FROM pg_roles r WHERE r.rolname = NEW.role;
IF login IS NOT TRUE THEN
RAISE EXCEPTION 'there is no role % that can log in', quote_ident(NEW.role);
END IF;
IF EXISTS (SELECT FROM pg_roles r WHERE pg_has_role(NEW.role, r.oid, 'MEMBER') AND (
r.rolsuper OR r.rolbypassrls OR r.rolreplication
OR r.oid = (SELECT c.relowner FROM pg_class c WHERE c.oid = TG_RELID)
OR r.rolname IN ('pg_read_server_files', 'pg_write_server_files', 'pg_execute_server_program')))
THEN RAISE EXCEPTION 'the row rules cannot hold for the role %: it is, or is a member of, %',
quote_ident(NEW.role), '{unbound}';
END IF;
EXECUTE format('SELECT EXISTS (SELECT FROM %I.members WHERE "user" = $1)', TG_TABLE_SCHEMA)
INTO known USING NEW.user_name;
IF NOT known THEN
RAISE EXCEPTION 'the store has no user %', quote_literal(NEW.user_name);
END IF;
RETURN NEW;
END $$;
CREATE TRIGGER check_reader BEFORE INSERT OR UPDATE ON {s}.reader_roles
FOR EACH ROW EXECUTE FUNCTION {s}.check_reader();
"""
_DOCS = "(SELECT jsonb_object_agg(v, true) FROM {s}.visible_docs() v)"
_PRINCIPALS = "(SELECT jsonb_object_agg(v, true) FROM {s}.visible_principals() v)"
_NODES = "(SELECT jsonb_object_agg(v, true) FROM {s}.visible_nodes() v)"
_EDGES = ("(SELECT jsonb_object_agg(concat(v.recorded_from, ' ', v.edge_id), true) "
          "FROM {s}.visible_edges() v)")


def _policy(t: Table) -> str | None:
    """The condition under which a reader sees a row; None for a table of the owner. Each part is a
    call of `among` with nothing but columns, so that all of it costs next to nothing."""
    docs = " AND ".join(f'{{s}}.among({_DOCS}, "{c}")' for c in t.docs)
    if t.rule == "owner":
        return None
    if t.rule == "all":
        return "true"
    if t.rule in ("doc", "docs") and docs:
        return docs
    if t.rule == "held" and docs:
        return f"{docs} AND {{s}}.among({_PRINCIPALS}, principal)"
    if t.rule == "node":
        return f"{{s}}.among({_NODES}, node_id)"
    if t.rule == "edge":
        return f"{{s}}.among({_EDGES}, edge_id, recorded_from)"
    raise ExchangeError(f"{t.name}: there is no row rule for {t.rule!r}, so it cannot be exported "
                        f"to PostgreSQL")


# all that others than the owner may do with what is in the schema, and with the schema
_GRANTS = """
SELECT 'schema', n.nspname, x.grantee, x.privilege_type FROM pg_namespace n,
aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) x
WHERE n.oid = %(s)s AND x.grantee <> n.nspowner
UNION ALL SELECT 'table', c.relname, x.grantee, x.privilege_type FROM pg_class c,
aclexplode(coalesce(c.relacl, acldefault(CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END::"char",
c.relowner))) x WHERE c.relnamespace = %(s)s AND x.grantee <> c.relowner
UNION ALL SELECT 'column', c.relname, x.grantee, x.privilege_type FROM pg_class c
JOIN pg_attribute a ON a.attrelid = c.oid, aclexplode(a.attacl) x
WHERE c.relnamespace = %(s)s AND x.grantee <> c.relowner
UNION ALL SELECT 'function', p.proname, x.grantee, x.privilege_type FROM pg_proc p,
aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x
WHERE p.pronamespace = %(s)s AND x.grantee <> p.proowner"""


class _Writer:
    def __init__(self, where: str):
        self.name = _schema(where)
        self.con = _connect()
        try:
            if self.con.info.server_version < OLDEST:
                raise ExchangeError("an export needs PostgreSQL 16 or later: in older versions a "
                                    "role that may create roles can make itself the owner")
            _refuse_newer(self.con, "export")
            # a check at the end must see what others did meanwhile
            self.con.autocommit = False
            self.con.read_only = False
            self.con.isolation_level = library("psycopg").IsolationLevel.READ_COMMITTED
            self.oid = self._place()
            self.made: list[Table] = []
        except BaseException:
            self.con.close()
            raise

    def _run(self, text: str, **names: Any) -> Any:
        return self.con.execute(_sql(text, s=self.name, **names))

    def _place(self) -> int:
        """The id of the schema, made now, or there and empty and ours alone."""
        def look() -> tuple | None:
            return self.con.execute(
                """SELECT n.oid, n.nspowner = (SELECT oid FROM pg_roles WHERE rolname =
                current_user), EXISTS (SELECT FROM pg_depend d WHERE d.refclassid =
                'pg_namespace'::regclass AND d.refobjid = n.oid AND d.classid <>
                'pg_default_acl'::regclass) OR EXISTS (SELECT FROM pg_class c WHERE c.relnamespace
                = n.oid) OR EXISTS (SELECT FROM pg_proc p WHERE p.pronamespace = n.oid) OR EXISTS
                (SELECT FROM pg_type t WHERE t.typnamespace = n.oid), EXISTS (SELECT FROM
                aclexplode(n.nspacl) x WHERE x.grantee <> n.nspowner AND x.privilege_type =
                'CREATE') FROM pg_namespace n WHERE n.nspname = %s""", [self.name]).fetchone()
        write_step("make the schema")
        if (found := look()) is None:
            self._run("CREATE SCHEMA {s}")
            return look()[0]
        oid, ours, holds, others = found
        if holds:
            raise ExchangeError(f"the schema {self.name!r} is not empty; {OVERWRITES}")
        if not ours:
            raise ExchangeError(f"the schema {self.name!r} belongs to another role, which could "
                                f"change the export; name a new one")
        if others:
            raise ExchangeError(f"others may create objects in the schema {self.name!r}; name a "
                                f"new one")
        return oid

    def write(self, table: Table, rows: Iterable[Row]) -> int:
        write_step(f"make the table {table.name}")
        shuffled = _policy(table) is not None
        columns = _columns(table)
        self._run("CREATE TABLE {s}.{t} ({c})", t=table.name, c=_list(
            _sql(f"{{n}} {type_}{'' if null else ' NOT NULL'}", n=n) for n, type_, null in columns))
        if shuffled:
            self._run("CREATE UNLOGGED TABLE {s}.{l} (LIKE {s}.{t})", l=LOADING, t=table.name)
        n = 0
        for batch in batches(rows):
            write_step(f"write rows of {table.name} from {n}")
            with self.con.cursor() as cur, cur.copy(_sql(
                    "COPY {s}.{t} FROM STDIN (FORMAT binary)", s=self.name,
                    t=LOADING if shuffled else table.name)) as copy:
                # json as text: the bytes on the way are the same, and it is not parsed here
                copy.set_types(["text" if t == "json" else t for _, t, _ in columns])
                for row in batch:
                    copy.write_row(_values(table, row))
            n += len(batch)
        if shuffled:
            write_step(f"mix the rows of {table.name}")
            self._run("INSERT INTO {s}.{t} SELECT * FROM {s}.{l} ORDER BY random()", l=LOADING,
                      t=table.name)
            self._run("DROP TABLE {s}.{l}", l=LOADING)
        self.made.append(table)
        return n

    def finish(self, export: Row) -> None:
        self.write(TABLES["export"], [export])
        write_step("set who may read")
        if export["scope"] == "full":
            self._protect()
        self._revoke()
        if export["scope"] == "full":
            self._grant()
        self._check(export["scope"] == "full")
        write_step("commit")
        psycopg = library("psycopg")
        try:
            self.con.commit()
        except psycopg.OperationalError as e:
            raise ExchangeError(f"the connection was lost at the end, and the export may be there "
                                f"or not: look for the schema {self.name!r} "
                                f"({_without_secrets(str(e))[:200]})") from e
        self.con.close()

    def _protect(self) -> None:
        if missing := TABLES.keys() - {t.name for t in self.made}:
            raise ExchangeError(f"a full export has all tables, and this one lacks "
                                f"{min(missing)}")
        self._run("CREATE TABLE {s}.{r} (role name PRIMARY KEY, user_name text NOT NULL)",
                  r=READER_ROLES)
        self._run(_FUNCTIONS)
        self._run(_CHECK.replace("{unbound}", _UNBOUND.replace("'", "''")))
        self._run("ALTER TABLE {s}.{r} ENABLE ROW LEVEL SECURITY", r=READER_ROLES)
        for t in self.made:
            self._run("ALTER TABLE {s}.{t} ENABLE ROW LEVEL SECURITY", t=t.name)
            if (condition := _policy(t)) is None:
                continue
            self._run(f"CREATE POLICY readers ON {{s}}.{{t}} FOR SELECT USING ({condition})",
                      t=t.name)
            self._run("ALTER TABLE {s}.{t} {c}", t=t.name, c=_list(
                _sql("ALTER {n} SET STATISTICS 0", n=n) for n, *_ in _columns(t)))

    def _granted(self) -> set[tuple[str, str, int, str]]:
        return set(self.con.execute(_GRANTS, {"s": self.oid}).fetchall())

    def _revoke(self) -> None:
        """Take away what the default privileges of this role gave to others."""
        names = dict(self.con.execute("SELECT oid, rolname FROM pg_roles").fetchall())
        for grantee in {g for _, _, g, _ in self._granted()}:
            who = _sql("PUBLIC") if grantee == 0 else _sql("{r}", r=names[grantee])
            for what in ("SCHEMA {s}", "ALL TABLES IN SCHEMA {s}", "ALL SEQUENCES IN SCHEMA {s}",
                         "ALL FUNCTIONS IN SCHEMA {s}"):
                self._run(f"REVOKE ALL ON {what} FROM {{who}}", who=who)

    def _grant(self) -> None:
        self._run("GRANT USAGE ON SCHEMA {s} TO PUBLIC")
        for t in self.made:
            if _policy(t) is not None:
                self._run("GRANT SELECT ON {s}.{t} TO PUBLIC", t=t.name)
        for signature in ("visible_docs()", "visible_principals()", "visible_nodes()",
                          "visible_edges()", "among(jsonb, text)", "among(jsonb, text, bigint)"):
            self._run(f"GRANT EXECUTE ON FUNCTION {{s}}.{signature} TO PUBLIC")

    def _check(self, full: bool) -> None:
        """What the catalogue says of the schema, whatever was asked for: nothing in it that is not
        of this export, row security on, and no grant but those that are meant."""
        def fail(what: str) -> None:
            raise ExchangeError(f"the export was not finished: in the schema {self.name!r} {what}")
        tables = {t.name for t in self.made} | ({READER_ROLES} if full else set())
        readable = {t.name for t in self.made if _policy(t) is not None} if full else set()
        [me] = self.con.execute("SELECT oid FROM pg_roles WHERE rolname = current_user").fetchone()
        found = self.con.execute(
            """SELECT c.relname, c.relkind::text, c.relowner, c.relrowsecurity,
            (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid),
            (SELECT count(*) FROM pg_trigger g WHERE g.tgrelid = c.oid),
            (SELECT count(*) FROM pg_index i WHERE i.indrelid = c.oid),
            (SELECT count(*) FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND
             a.attstattarget IS DISTINCT FROM 0)
            FROM pg_class c WHERE c.relnamespace = %s AND c.relkind <> 'i'""",
            [self.oid]).fetchall()
        if {n for n, *_ in found} != tables:
            fail(f"are other tables than those of the export: "
                 f"{min({n for n, *_ in found} ^ tables)!r}")
        for name, kind, owner, secured, policies, triggers, indexes, counted in found:
            roles = name == READER_ROLES
            if (kind, owner, secured, policies, triggers, indexes) != (
                    "r", me, full, int(name in readable), int(roles), int(roles)) or (
                    name in readable and counted):
                fail(f"the table {name!r} is not as it was made")
        functions = self.con.execute("SELECT proname, proowner FROM pg_proc WHERE pronamespace = "
                                     "%s", [self.oid]).fetchall()
        if sorted(functions) != sorted((n, me) for n in (
                [*_FOR_READERS, "among", "check_reader"] if full else [])):
            fail("are other functions than those of the export")
        meant = {("schema", self.name, 0, "USAGE")} if full else set()
        meant |= {("table", t, 0, "SELECT") for t in readable}
        meant |= {("function", f, 0, "EXECUTE") for f in _FOR_READERS if full}
        if wrong := self._granted() ^ meant:
            what, name, _, privilege = min(wrong)
            fail(f"{privilege} on the {what} {name!r} is not granted as it should be")

    def abort(self) -> None:
        self.con.close()        # without a commit nothing of it is there


def _values(table: Table, row: Row) -> list[Any]:
    values, positions = [], []
    for c in table.columns:
        v = row[c.name]
        if c.type == "text":
            at = None
            if v is not None and "\x00" in v:
                at = [i for i, x in enumerate(v) if x == "\x00"]
                v = v.replace("\x00", "\ufffd")
            positions.append(at)
        elif c.type == "date" and v is not None:
            v = date.fromisoformat(v)
        values.append(v)
    return values + positions


# -- the import ------------------------------------------------------------------------------------

_LOOK = """
SELECT c.relname, c.relkind = 'r' AND NOT c.relispartition AND NOT EXISTS (SELECT FROM pg_inherits i
WHERE c.oid IN (i.inhrelid, i.inhparent)) AND NOT EXISTS (SELECT FROM pg_rewrite r WHERE
r.ev_class = c.oid) AND NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND
a.attgenerated <> ''), ARRAY(SELECT ARRAY[a.attname::text, a.atttypid::text] FROM pg_attribute a
WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s AND c.relname = ANY(%s)"""


class _Reader:
    def __init__(self, where: str):
        self.name = _schema(where)
        self.con = _connect()
        try:
            _refuse_newer(self.con, "import")
            # a table that row rules cut for this role is an error, and not a smaller store
            self.con.execute("SET row_security = off")
            self.con.execute("SET lock_timeout = '60s'")
            found = self._look()
            if "export" not in found:
                raise ExchangeError(f"the schema {self.name!r} of this database holds no export: "
                                    f"there is no table `export` in it")
            self.con.autocommit = False
            self.con.read_only = True
            self.con.isolation_level = library("psycopg").IsolationLevel.REPEATABLE_READ
            # nobody can change a locked table; then it is looked at again
            self.con.execute(_sql("LOCK TABLE {t} IN ACCESS SHARE MODE", t=_list(
                _sql("ONLY {s}.{t}", s=self.name, t=t) for t in found)))
            self.columns = self._look()
        except BaseException:
            self.con.close()
            raise

    def _look(self) -> dict[str, list[tuple[str, str]]]:
        """The columns (name, type) of each table of the format that is there."""
        names = {self.con.adapters.types[t].oid: t for t in _TYPES.values()}
        names[self.con.adapters.types["int4"].array_oid] = _NUL_TYPE
        out = {}
        for table, plain, columns in self.con.execute(_LOOK, [self.name, list(TABLES)]):
            if not plain:
                raise ExchangeError(f"{table}: it is not an ordinary table in the schema "
                                    f"{self.name!r}, and an export has only those; it is not read")
            out[table] = [(n, names.get(int(oid), "")) for n, oid in columns]
            wanted = {n: t for n, t, _ in _columns(TABLES[table])}
            for n, type_ in out[table]:
                if type_ != wanted.get(n, type_) or not type_:
                    raise ExchangeError(f"{table}: the column {n[:80]!r} has another type than in "
                                        f"an export; it is not read")
        return out

    def export_row(self) -> Row:
        return one_export_row(f"the schema {self.name!r}", self.rows(TABLES["export"]))

    def rows(self, table: Table) -> Iterator[Row]:
        if table.name not in self.columns:
            raise ExchangeError(f"{table.name}: the export has no such table")
        columns = self.columns[table.name]
        texts = {n for n, t in columns if t == "text"}
        with self.con.cursor() as cur, cur.copy(_sql(
                "COPY {s}.{t} ({c}) TO STDOUT (FORMAT binary)", s=self.name, t=table.name,
                c=_list(_sql("{n}", n=n) for n, _ in columns))) as copy:
            copy.set_types(["text" if t == "json" else t for _, t in columns])
            for values in copy.rows():
                row, nul = {}, {}
                for (n, type_), v in zip(columns, values, strict=True):
                    if type_ == _NUL_TYPE and n.removesuffix(_NUL) in texts:
                        nul[n.removesuffix(_NUL)] = v
                    else:
                        row[n] = v.isoformat() if isinstance(v, date) else v
                for n, at in nul.items():
                    if at is not None:
                        row[n] = _with_nul(table, n, row[n], at)
                yield row

    def close(self) -> None:
        self.con.close()


def _with_nul(table: Table, column: str, text: str | None, at: list[Any]) -> str:
    """The text with U+0000 back at the positions `at`, which must all have U+FFFD."""
    chars = list(text or "")
    for i in at:
        if type(i) is not int or not 0 <= i < len(chars) or chars[i] != "\ufffd":
            raise ExchangeError(f"{table.name}: {column}{_NUL} names a position where {column} has "
                                f"no U+FFFD")
        chars[i] = "\x00"
    return "".join(chars)


# -- what the owner is told ------------------------------------------------------------------------

def _hints(where: str) -> tuple[str, ...]:
    name = '"' + where.replace('"', '""') + '"'
    return (
        "Nobody sees more than the row of `export` until you map their login role to a user of the "
        "store:",
        f"  INSERT INTO {name}.{READER_ROLES} VALUES ('<login role>', '<user of the store>');",
        f"The rules do not hold for {_UNBOUND}, nor for a member of such a role.",
        "Every login of the database can find out how many rows and bytes each table has, and how "
        "many rows have an empty field or a yes/no value, those that it does not see included.",
        "Make no index on the tables that readers see, and set no statistics for their columns: "
        "either tells readers what is in hidden rows. Readers can copy what they see into a table "
        "of their own.",
        "Do not give a mapped role's name to a different person later: a role dropped and remade "
        "keeps its line here. A reader sees their own documents through any function or view they "
        "run, so readers should not run one another's code.")


BACKEND = Backend("postgres", True, _Writer, _Reader, hints=_hints)
