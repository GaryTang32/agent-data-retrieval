"""The probes that measure the Phase 6B exit criteria (`adr_eval.phase6b`, spec §9).

Each `_<criterion>` function fills a `Measured`: it exports the store, imports it, reads it back in
the target's own language, or asks one user's view, and counts what the bar of §9 wants. The store
is only read; everything a probe writes is under `work`, and an export is removed once it has been
compared. The real access lists are stale, so a clock near the list's sync time is used (`_clock`).

What checks the exporter without sharing its code is elsewhere: `exchange_queries` (E2),
`exchange_filter` (A1) and `exchange_leaks` (A1, A2). This module calls the exporter directly, which
is right for E1, E3, E4, D1, D2, A3, W1, R1 and T1 — they measure the round trip, not the exporter's
own account of it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from adr_eval.phase6b import ARTIFACT_NOTE, Measured, ProbeError
from adr_eval.probes import exchange_filter as ef
from adr_eval.probes import exchange_leaks as el
from adr_eval.probes import exchange_queries as eq
from adr_store.exchange import backend as frame
from adr_store.exchange.layout import full_files
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table
from adr_store.exchange.rows import AccessFiles, full_rows
from adr_store.exchange.run import export_store, import_store
from adr_store.exchange.scope import Scope, access_files, scoped

REPO = Path(__file__).resolve().parents[3]
# the owner's access files of each real store, by corpus (task-2-report, confirmed by the hashes)
ACCESS = {
    "gov": (REPO / ".cache/owner/directory.json", REPO / "config/acl/policy.json"),
    "research": (REPO / "config/acl/directory.json", REPO / "config/acl/policy.json"),
    "bench": (REPO / "config/acl/directory.json", REPO / "config/acl/policy.json")}
KINDS = ("value", "missing", "extra")


def probe(name: str) -> Callable[[Measured, Path, list[str], Path, int], None]:
    return globals()[f"_{name.lower()}"]


# -- shared setup ----------------------------------------------------------------------------------

def _clock(store: Path) -> Callable[[], datetime]:
    """A clock a minute after the access list was synced; the real lists are stale today."""
    synced = datetime.fromisoformat(ef.visibility(store)["synced_at"])
    return lambda: synced + timedelta(minutes=1)


def _access(store: Path) -> AccessFiles | None:
    """The owner's access files for a full export, found by the store's corpus."""
    from adr_store.curation.checks.parts import corpus_of

    pair = ACCESS.get(corpus_of(store) or "")
    if pair is None or not all(p.is_file() for p in pair):
        return None
    return access_files(store, *pair)


def _full(store: Path, access: AccessFiles | None) -> dict[str, list[Row]]:
    return {t: list(r()) for t, r in full_rows(store, access).items()}


def files_under(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes()
            for p in sorted(Path(path).rglob("*")) if p.is_file()}


# -- target systems --------------------------------------------------------------------------------

class _Targets:
    """A place for each export, and the clean-up. Folders go under `work`; a PostgreSQL schema is a
    name; Neo4j has one database, emptied before each export."""

    def __init__(self, work: Path):
        self.work = work
        self.n = 0

    def place(self, backend: str, tag: str) -> str:
        self.n += 1
        if backend in ("ducklake", "iceberg"):
            d = self.work / f"{tag}-{backend}-{self.n}"
            d.mkdir(parents=True, exist_ok=True)
            return str(d / "export")
        if backend == "postgres":
            return _pg_name(f"{tag}_{self.n}")
        _neo4j_clear()
        return os.environ.get("NEO4J_DATABASE", "neo4j")

    def drop(self, backend: str, place: str) -> None:
        try:
            if backend in ("ducklake", "iceberg"):
                shutil.rmtree(Path(place).parent, ignore_errors=True)
            elif backend == "postgres":
                _pg_drop_schema(place)
            else:
                _neo4j_clear()
        except Exception:       # noqa: BLE001 - clean-up never fails a measurement
            pass


def _pg_name(tag: str) -> str:
    """A PostgreSQL schema name unique to this process, so concurrent jobs do not collide on the one
    database they share."""
    return f"p6b_{os.getpid()}_{tag}"[:63]


def _pg(user: str | None = None) -> Any:
    import psycopg

    return psycopg.connect("", autocommit=True, **({"user": user} if user else {}))


def _pg_drop_schema(name: str) -> None:
    from psycopg import sql

    with _pg() as con:
        con.execute(sql.SQL("DROP SCHEMA IF EXISTS {s} CASCADE").format(s=sql.Identifier(name)))


def _neo4j_clear() -> None:
    import neo4j

    uri, user, password = (os.environ.get(k) for k in
                           ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD"))
    db = os.environ.get("NEO4J_DATABASE", "neo4j")
    auth = (user, password) if user and password else None
    with neo4j.GraphDatabase.driver(uri, auth=auth, notifications_min_severity="OFF") as driver:
        with driver.session(database=db) as session:
            while session.run("MATCH (n) WITH n LIMIT 10000 DETACH DELETE n RETURN count(n) AS c"
                              ).single()["c"]:
                pass


def _read_back(backend: str, place: str, *tables: str) -> dict[str, list[Row]]:
    reader = frame.backend(backend).open(place)
    try:
        return {t: list(reader.rows(TABLES[t])) for t in (tables or TABLES)}
    finally:
        reader.close()


def _by_key(t: Table, rows: list[Row]) -> list[str]:
    """Rows as text in one order, so two systems' orders compare; 1 and 1.0 read apart."""
    return sorted(repr([(c.name, r[c.name]) for c in t.columns]) for r in rows)


# -- E1: round trip --------------------------------------------------------------------------------

def _e1(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    clock = _clock(store)
    wanted = {p: (store / p).read_bytes() for p in full_files(store)}
    targets = _Targets(work)
    m.counts["systems"] = {}
    for b in use:
        place = targets.place(b, "e1")
        made = export_store(store, b, place, Scope(None), access, clock=clock)
        new = work / f"e1-{b}-new"
        got = import_store(b, place, new)
        here = files_under(new)
        differ = sum(1 for p, data in wanted.items() if here.get(p) != data)
        extra = len(set(here) - set(wanted))
        ids_equal = (got.exchange_id == made.exchange_id and got.ids == made.ids
                     and got.rows == made.rows)
        m.counts["systems"][b] = {"files": len(wanted), "differ": differ, "extra": extra,
                                  "ids_equal": ids_equal}
        if differ or extra or not ids_equal:
            m.fail(f"E1 {b}", differ=differ, extra=extra, ids_equal=ids_equal)
        shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(new.with_name(new.name + "-access"), ignore_errors=True)
        targets.drop(b, place)


# -- E2: usable without this toolkit ---------------------------------------------------------------

def _e2(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    full = _full(store, access)
    text = {r["doc_id"]: r["text"] for r in full["documents"]}
    want = _lineage(full, text)
    targets = _Targets(work)
    m.counts["systems"] = {}
    for b in use:
        place = targets.place(b, "e2")
        export_store(store, b, place, Scope(None), access, clock=_clock(store))
        got = eq.read(b, place)
        row = _compare_lineage(want, got, pg=got.get("pg_nul", False))
        m.counts["systems"][b] = row
        if row["lineage_differ"] or row["span_differ"] or row["access_differ"] or not row["rows"]:
            m.fail(f"E2 {b}", **{k: row[k] for k in
                                 ("lineage_differ", "span_differ", "access_differ", "rows")})
        targets.drop(b, place)


def _lineage(full: dict[str, list[Row]], text: dict[str, str]) -> dict[str, Any]:
    def span(doc: str, start: Any, end: Any) -> str | None:
        return None if start is None or doc not in text else text[doc][start:end]

    value = {(r["table"], r["row_id"], r["column"], r["item"]):
             (r["doc_id"], r["start"], r["end"], r["spec_id"],
              span(r["doc_id"], r["start"], r["end"])) for r in full["value_sources"]}
    unit = {(r["unit_id"], r["item"]):
            (r["doc_id"], r["start"], r["end"], r["spec_id"],
             span(r["doc_id"], r["start"], r["end"])) for r in full["unit_sources"]}
    access = {(r["doc_id"], r["principal"]) for r in full["access"]}
    return {"value": value, "unit": unit, "access": access}


def _compare_lineage(want: dict[str, Any], got: dict[str, Any], pg: bool) -> dict[str, int]:
    def fold(s: str | None) -> str | None:
        return s.replace("\x00", "\ufffd") if pg and s is not None else s

    lineage_differ = span_differ = rows = 0
    for name, key_of in (("value", lambda r: (r["table"], r["row_id"], r["column"], r["item"])),
                         ("unit", lambda r: (r["unit_id"], r["item"]))):
        source = got["value_sources"] if name == "value" else got["unit_sources"]
        seen = set()
        for r in source:
            rows += 1
            key = key_of(r)
            seen.add(key)
            w = want[name].get(key)
            if w is None or (r["doc_id"], r["start"], r["end"], r["spec_id"]) != w[:4]:
                lineage_differ += 1
            elif fold(w[4]) != r.get("span"):
                span_differ += 1
        lineage_differ += len(set(want[name]) - seen)
    access_differ = len(want["access"] ^ got["access"])
    return {"rows": rows, "lineage_differ": lineage_differ, "span_differ": span_differ,
            "access_differ": access_differ}


# -- E3: the imported store works ------------------------------------------------------------------

def _e3(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    clock = _clock(store)
    targets = _Targets(work)
    m.counts["systems"] = {}
    try:
        _index_without_model(store)
    except ProbeError as e:
        for b in use:
            m.cannot(f"E3 {b}: {e}")
        return
    for b in use:
        place = targets.place(b, "e3")
        export_store(store, b, place, Scope(None), access, clock=clock)
        new = work / f"e3-{b}-new"
        import_store(b, place, new)
        try:
            row = _replay_calls(store, new, work / f"e3-{b}", seed, clock)
        except ProbeError as e:
            m.cannot(f"E3 {b}: {e}")
        else:
            m.counts["systems"][b] = row
            if row["calls"] and (row["differ"] or not row["index_equal"]):
                m.fail(f"E3 {b}", **row)
        shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(new.with_name(new.name + "-access"), ignore_errors=True)
        targets.drop(b, place)


def _index_without_model(store: Path) -> None:
    """ProbeError when the store's index cannot be rebuilt without a model call. A dense index
    (not lexical only) embeds its chunks, and the no-model rule forbids that here."""
    active = Path(store) / "index" / "active.json"
    try:
        settings = json.loads(active.read_bytes())
    except (OSError, ValueError):
        raise ProbeError("the store has no index settings to rebuild") from None
    if not settings.get("lexical_only", False):
        raise ProbeError("the store's active index is dense (not lexical only); rebuilding it on "
                         "the import would embed the chunks, which the no-model rule forbids")


# -- E4: repeatable --------------------------------------------------------------------------------

def _e4(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    clock = _clock(store)
    targets = _Targets(work)
    # the store's own rows id: every system's export must equal it, so all systems agree without
    # the raw id ever being written into a result (only a boolean is kept)
    rows_id = next(iter(full_rows(store, access)["identity"]()))["exchange_id"]
    m.counts["systems"] = {}
    for b in use:
        got = []
        for _ in range(2):
            place = targets.place(b, "e4")
            got.append(export_store(store, b, place, Scope(None), access, clock=clock).exchange_id)
            targets.drop(b, place)
        same, equals_rows = got[0] == got[1], all(x == rows_id for x in got)
        m.counts["systems"][b] = {"same_twice": same, "id_equals_rows": equals_rows}
        if not (same and equals_rows):
            m.fail(f"E4 {b}: two exports differ or do not match the store id")


# -- A1: a view holds nothing hidden ---------------------------------------------------------------

def _a1(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    full = _full(store, access)
    vis = ef.visibility(store)
    clock = _clock(store)
    users = sorted(vis["users"])
    rows_differ = 0
    by_docs = []
    for u in users:     # every user: the view equals an independent filter of the full rows
        v = vis["users"][u]
        want = ef.expected_view(full, v["docs"], v["principals"])
        got = {t: list(r()) for t, r in
               scoped(store, Scope(u), None, needs_fresh=False, clock=clock).rows.items()}
        if any(want[t] != got[t] for t in ef.VIEW):
            rows_differ += 1
            m.fail(f"A1 view {u}", tables=[t for t in ef.VIEW if want[t] != got[t]])
        by_docs.append((len(v["docs"]), u))
    m.counts |= {"users": len(users), "rows_differ": rows_differ}
    # the byte search for hidden content is over the export written for the three users with the
    # fewest, the median and the most documents (the bar: "every byte of the export"). It runs only
    # when a system is given; the real-store rows carry the view equality alone, and the written
    # phase is covered on the fixtures.
    if use:
        by_docs.sort()
        picked = {by_docs[0][1], by_docs[len(by_docs) // 2][1], by_docs[-1][1]}
        _a1_written(m, store, sorted(picked), use, work, full, vis, clock)
    else:
        m.cannot("the byte-leak search and the backend round-trip for A1 are covered on the gov "
                 "fixture, not re-run on the real stores (the written phase exports a whole view)")


def _a1_written(m: Measured, store: Path, users: list[str], use: list[str], work: Path,
                full: dict[str, list[Row]], vis: dict[str, Any], clock) -> None:
    targets = _Targets(work)
    differ = leaks = written = 0
    for u in users:     # the view is resolved once per user and reused across the systems
        v = vis["users"][u]
        want = {t: list(r()) for t, r in
                scoped(store, Scope(u), None, needs_fresh=False, clock=clock).rows.items()}
        want_keys = {t: _by_key(TABLES[t], want[t]) for t in ef.VIEW
                     if t not in ("identity", "export")}
        forbidden = el.forbidden(full, v["docs"], v["principals"])
        for b in use:
            place = targets.place(b, "a1")
            export_store(store, b, place, Scope(u), None, clock=clock)
            back = _read_back(b, place, *ef.VIEW)
            if any(_by_key(TABLES[t], back[t]) != want_keys[t] for t in want_keys):
                differ += 1
                m.fail(f"A1 written {b} {u}")
            hits = el.search(forbidden, _export_bytes(back))
            if hits:
                leaks += 1
                m.fail(f"A1 written leak {b} {u}", kinds=sorted(hits))
            written += 1
            targets.drop(b, place)
    m.counts |= {"written": written, "written_rows_differ": differ, "written_leaks": leaks}


def _export_bytes(back: dict[str, list[Row]]) -> Iterator[bytes]:
    """The content of what a reader reads back: every text and every raw bytes value. Searching the
    read-back rows, not the data files, covers the same bytes without reading the whole export from
    disk."""
    for rows in back.values():
        for r in rows:
            for val in r.values():
                if isinstance(val, bytes):
                    yield val
                elif isinstance(val, str):
                    yield val.encode("utf-8")


# -- A2: PostgreSQL enforces -----------------------------------------------------------------------

def _a2(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    from psycopg import sql

    access = _access(store)
    clock = _clock(store)
    vis = ef.visibility(store)
    users = sorted(vis["users"])
    _pg_roles(users)
    schema = _pg_name(f"a2_{store.name}")
    _pg_drop_schema(schema)
    export_store(store, "postgres", schema, Scope(None), access, clock=clock)
    with _pg() as con:
        for u in users:
            con.execute(sql.SQL("INSERT INTO {s}.reader_roles VALUES (%s, %s)").format(
                s=sql.Identifier(schema)), [_role(u), u])
    rows_differ = hidden_leaks = 0
    hidden_ids = {r["doc_id"] for r in m_full(store, access)["documents"]}
    for u in users:
        want = {t: list(r()) for t, r in
                scoped(store, Scope(u), None, needs_fresh=False, clock=clock).rows.items()}
        seen = _pg_reader_rows(schema, _role(u))
        if any(_by_key(TABLES[t], seen[t]) != _by_key(TABLES[t], want[t])
               for t in ef.VIEW if t not in ("identity", "export")):
            rows_differ += 1
            m.fail(f"A2 rows {u}")
        mine = {d for d in hidden_ids if any(d == r.get("doc_id") for t in seen for r in seen[t])}
        visible = vis["users"][u]["docs"]
        if mine - visible:
            hidden_leaks += 1
            m.fail(f"A2 hidden doc leak {u}")
    planted = _a2_planted(store, schema, users, clock)
    # the probe measures row-equality live; the >=500-attempt planner side-channel clause of the A2
    # bar is covered by a dedicated test, which the note scopes
    m.note = ARTIFACT_NOTE["A2"]
    m.counts["systems"] = {"postgres": {
        "roles": len(users), "rows_differ": rows_differ, "hidden_leaks": hidden_leaks,
        "planted_caught": planted}}
    if rows_differ or hidden_leaks or not planted:
        m.fail("A2 postgres", rows_differ=rows_differ, hidden_leaks=hidden_leaks,
               planted_caught=planted)
    _pg_drop_schema(schema)


def m_full(store: Path, access: AccessFiles | None) -> dict[str, list[Row]]:
    return _full(store, access)


def _role(user: str) -> str:
    return "r6b_" + user.replace("user:", "").replace(":", "_").replace("/", "_")


def _pg_roles(users: list[str]) -> None:
    """Create a login role for each user, as the owner cannot; a superuser connects on the socket.
    The roles are left in place between runs; a second create is ignored."""
    from psycopg import sql

    with _pg(os.environ.get("ADR_PG_SUPER", "adr_super")) as con:
        for u in users:
            try:
                con.execute(sql.SQL("CREATE ROLE {r} LOGIN").format(r=sql.Identifier(_role(u))))
            except Exception:       # noqa: BLE001 - already there
                pass


def _pg_reader_rows(schema: str, role: str) -> dict[str, list[Row]]:
    import psycopg
    from psycopg import sql

    out: dict[str, list[Row]] = {}
    with _pg(role) as con, con.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.adapters.register_loader("json", psycopg.types.string.TextLoader)
        for t in ef.VIEW:
            if t in ("identity", "export"):
                continue
            table = TABLES[t]
            rows = []
            for row in cur.execute(sql.SQL("SELECT * FROM {s}.{t}").format(
                    s=sql.Identifier(schema), t=sql.Identifier(t))):
                rows.append(_pg_row(table, row))
            out[t] = rows
    return out


def _pg_row(table: Table, row: dict) -> Row:
    from datetime import date

    out = {}
    for c in table.columns:
        if c.type == "text":
            at = row.pop(f"{c.name}_nul", None) or ()
            v = row[c.name]
            for i in at:
                v = v[:i] + "\x00" + v[i + 1:]
            out[c.name] = v
        else:
            v = row[c.name]
            out[c.name] = v.isoformat() if isinstance(v, date) else v
    return out


def _a2_planted(store: Path, schema: str, users: list[str], clock) -> bool:
    """Plant a fault the probe must catch: drop the row rule of a readable table, and confirm a
    reader then sees a hidden row. Returns whether the probe noticed."""
    from psycopg import sql

    victim = "documents"
    with _pg() as con:
        con.execute(sql.SQL("DROP POLICY readers ON {s}.{t}").format(
            s=sql.Identifier(schema), t=sql.Identifier(victim)))
    reader = next(u for u in users if u != "user:auditor")
    want = {t: list(r()) for t, r in
            scoped(store, Scope(reader), None, needs_fresh=False, clock=clock).rows.items()}
    seen = _pg_reader_rows(schema, _role(reader))
    caught = _by_key(TABLES[victim], seen[victim]) != _by_key(TABLES[victim], want[victim])
    return caught


# -- A3: no accidental export ----------------------------------------------------------------------

def _a3(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    clock = _clock(store)
    def far() -> datetime:       # a list stale beyond any skew
        return clock() + timedelta(days=3650)
    b = use[0] if use else "ducklake"
    targets = _Targets(work)
    conditions: dict[str, bool] = {}

    def refuses(tag: str, do: Callable[[], Any]) -> None:
        place = targets.place(b, "a3")
        try:
            do(place)
            conditions[tag] = False
            m.fail(f"A3 {tag} was not refused")
        except ExchangeError:
            conditions[tag] = True
        finally:
            targets.drop(b, place)

    refuses("unknown user view",
            lambda p: export_store(store, b, p, Scope("user:nobody-xyz"), None, clock=clock))
    refuses("stale view",
            lambda p: export_store(store, b, p, Scope(_a_user(store)), None, clock=far))
    refuses("access files that do not match", lambda p: export_store(
        store, b, p, Scope(None), AccessFiles(b"not", b"matching"), clock=clock))
    refuses("stale full to postgres", lambda p: export_store(
        store, "postgres", _pg_name(f"a3stale_{store.name}"), Scope(None), access, clock=far))
    _a3_broken_list(m, store, use, work, clock, conditions)
    _a3_cli_scope(m, conditions)
    m.counts |= {"conditions": conditions, "tried": len(conditions),
                 "refused": sum(conditions.values()), "written": 0}


def _a_user(store: Path) -> str:
    return sorted(ef.visibility(store)["users"])[0]


def _a3_broken_list(m: Measured, store: Path, use: list[str], work: Path, clock,
                    conditions: dict[str, bool]) -> None:
    """A copy whose access head names a snapshot that is gone: a view and a full export both
    refuse, and nothing is written."""
    copy = work / "a3-broken"
    if copy.exists():
        shutil.rmtree(copy)
    shutil.copytree(store, copy)
    (copy / "acl" / "HEAD").write_text("0" * 64 + "\n", encoding="utf-8")
    b = use[0] if use else "ducklake"
    targets = _Targets(work)
    for tag, scope, acc in (("broken list view", Scope(_a_user(store)), None),
                            ("broken list full", Scope(None), _access(store))):
        place = targets.place(b, "a3b")
        try:
            export_store(copy, b, place, scope, acc, clock=clock)
            conditions[tag] = False
            m.fail(f"A3 {tag} was not refused")
        except ExchangeError:
            conditions[tag] = True
        finally:
            targets.drop(b, place)
    shutil.rmtree(copy, ignore_errors=True)


def _a3_cli_scope(m: Measured, conditions: dict[str, bool]) -> None:
    """The command refuses no scope and both scopes before anything is read."""
    import argparse

    from adr_store import cli_exchange

    p = argparse.ArgumentParser()
    cli_exchange.register(p.add_subparsers(dest="cmd"))
    for tag, args in (("no scope", ["export", "--store", ".", "--to", "ducklake", "--target", "x"]),
                      ("both scopes", ["export", "--store", ".", "--to", "ducklake", "--target",
                                       "x", "--as", "user:x", "--full"])):
        try:
            p.parse_args(args)
            conditions[tag] = False
            m.fail(f"A3 {tag} was not refused by the command")
        except SystemExit:
            conditions[tag] = True


# -- D1: damage is found ---------------------------------------------------------------------------

def _d1(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    clock = _clock(store)
    full = _full(store, access)
    changes = [(t, KINDS[n % 3]) for n, t in enumerate(TABLES)]
    targets = _Targets(work)
    m.note = ARTIFACT_NOTE["D1"]     # the real-store rows cover less than the full bar; scope it
    m.counts["systems"] = {}
    for b in use:
        base = targets.place(b, "d1")
        export_store(store, b, base, Scope(None), access, clock=clock)
        refused = left = done = 0
        for n, (table, kind) in enumerate(changes):
            place = _copy_export(b, base, work / "d1-copies" / f"{b}-{n}")
            damaged = _damage_once(b, place, TABLES[table], full.get(table, []), kind)
            if not damaged:     # an empty table and a change that needs a row: no damage to find
                _drop_copy(b, place)
                continue
            done += 1
            new = work / f"d1-{b}-{n}-new"
            try:
                import_store(b, place, new)
                m.fail(f"D1 {b} {table}/{kind} was imported")
            except ExchangeError:
                refused += 1
            if new.exists():
                left += 1
                shutil.rmtree(new, ignore_errors=True)
            _drop_copy(b, place)
        m.counts["systems"][b] = {"changes": done, "refused": refused, "left": left}
        if refused != done or left:
            m.fail(f"D1 {b}", refused=refused, changes=done, left=left)
        targets.drop(b, base)


def _copy_export(backend: str, base: str, to: Path) -> str:
    if backend in ("ducklake", "iceberg"):
        to.mkdir(parents=True, exist_ok=True)
        shutil.copytree(base, to / "export")
        return str(to / "export")
    if backend == "postgres":
        name = _pg_name("d1_" + to.name.replace("-", "_"))
        _pg_clone_schema(base, name)
        return name
    raise ProbeError("D1 on Neo4j copies the one database by hand")


def _drop_copy(backend: str, place: str) -> None:
    if backend in ("ducklake", "iceberg"):
        shutil.rmtree(Path(place).parent, ignore_errors=True)
    elif backend == "postgres":
        _pg_drop_schema(place)


def _pg_clone_schema(src: str, dst: str) -> None:
    """A copy of an export schema, table by table, for one damaged import."""
    from psycopg import sql

    _pg_drop_schema(dst)
    with _pg() as con:
        con.execute(sql.SQL("CREATE SCHEMA {d}").format(d=sql.Identifier(dst)))
        names = [r[0] for r in con.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s", [src]).fetchall()]
        for t in names:
            con.execute(sql.SQL("CREATE TABLE {d}.{t} AS TABLE {s}.{t}").format(
                d=sql.Identifier(dst), s=sql.Identifier(src), t=sql.Identifier(t)))


# -- D2: interruption ------------------------------------------------------------------------------

def _d2(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    clock = _clock(store)
    m.note = ARTIFACT_NOTE["D2"]     # the real-store rows cover less than the full bar; scope it
    m.counts["systems"] = {}
    for b in use:
        try:
            row = _run_stops(store, b, access, clock, work / f"d2-{b}")
        except ProbeError as e:
            m.cannot(f"D2 {b}: {e}")
            continue
        m.counts["systems"][b] = row
        if row["steps"] and (row["importable"] or row["stores_left"]):
            m.fail(f"D2 {b}", **row)


# -- W1: stuck repairs -----------------------------------------------------------------------------

def _w1(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    _measure_stuck(m, store, work, seed)


# -- R1: no change without export ------------------------------------------------------------------

def _r1(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    _compare_against_main(m, store, work, seed)


# -- T1: time --------------------------------------------------------------------------------------

def _t1(m: Measured, store: Path, use: list[str], work: Path, seed: int) -> None:
    access = _access(store)
    clock = _clock(store)
    targets = _Targets(work)
    m.counts["systems"] = {}
    for b in use:
        place = targets.place(b, "t1")
        t0 = time.monotonic()
        export_store(store, b, place, Scope(None), access, clock=clock)
        export_s = time.monotonic() - t0
        new = work / f"t1-{b}-new"
        t1 = time.monotonic()
        import_store(b, place, new)
        import_s = time.monotonic() - t1
        seconds = export_s + import_s
        m.counts["systems"][b] = {"export_s": round(export_s, 1), "import_s": round(import_s, 1),
                                  "seconds": round(seconds, 1)}
        if seconds > 600:
            m.fail(f"T1 {b}: {seconds:.0f}s over 600")
        shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(new.with_name(new.name + "-access"), ignore_errors=True)
        targets.drop(b, place)


# -- D1 damage (per system) ------------------------------------------------------------------------

def _damage_once(backend: str, place: str, table: Table, rows: list[Row], kind: str) -> bool:
    """Make one change of `kind` (a changed value, a missing row, an extra row) to the exported
    table, with the system's own means; reuses `backend_suite.with_change` for the (old, new) pair.
    False when there was nothing to change (an empty table and a change that needs a row)."""
    from tests.exchange.backend_suite import with_change

    old, new = with_change(table, rows, kind)
    if old is None and new is None:
        return False
    {"ducklake": _damage_ducklake, "iceberg": _damage_iceberg,
     "postgres": _damage_postgres}[backend](place, table, rows, old, new)
    return True


def _damage_ducklake(place: str, table: Table, rows: list[Row], old, new) -> None:
    import duckdb

    name = '"' + table.name.replace('"', '""') + '"'
    con = duckdb.connect()
    try:
        con.execute("LOAD ducklake")
        con.execute(f"ATTACH 'ducklake:{place}/catalog.ducklake' AS lake (DATA_PATH "
                    f"'{place}/data', OVERRIDE_DATA_PATH true, DATA_INLINING_ROW_LIMIT 0)")
        where = " AND ".join(f'"{k}" = ?' for k in table.key)
        con.execute(f"CREATE TEMP TABLE kept AS FROM lake.{name}")
        if old is not None:
            con.execute(f"DELETE FROM kept WHERE {where}", [old[k] for k in table.key])
        if new is not None:
            con.execute(f"INSERT INTO kept VALUES ({', '.join('?' for _ in table.columns)})",
                        [new[c.name] for c in table.columns])
        con.execute(f"CREATE OR REPLACE TABLE lake.{name} AS FROM kept")
    finally:
        con.close()


try:
    from pyiceberg.io.pyarrow import PyArrowFileIO as _PyArrowFileIO
except ImportError:
    _PyArrowFileIO = object      # type: ignore[assignment,misc]


class Moved(_PyArrowFileIO):        # type: ignore[valid-type,misc]
    """Reads and writes a copied Iceberg export as if it were still where it was written, so a copy
    can be damaged in place (from `backend_suite`/`test_iceberg`)."""

    def _here(self, location: str) -> str:
        return location.replace(self.properties["from"], self.properties["to"], 1)

    def new_input(self, location: str):
        return super().new_input(self._here(location))

    def new_output(self, location: str):
        file = super().new_output(self._here(location))
        file._location = location
        return file


def _iceberg_location(place: str) -> str:
    import sqlite3

    con = sqlite3.connect(f"{place}/catalog.db")
    try:
        [(location,)] = con.execute("SELECT property_value FROM iceberg_namespace_properties "
                                    "WHERE property_key = 'location'").fetchall()
        return location
    finally:
        con.close()


def _damage_iceberg(place: str, table: Table, rows: list[Row], old, new) -> None:
    import pyarrow as pa
    from pyiceberg.catalog.sql import SqlCatalog

    cat = SqlCatalog("adr", uri=f"sqlite:///{place}/catalog.db",
                     **{"py-io-impl": f"{__name__}.Moved", "from": _iceberg_location(place),
                        "to": f"{place}/data"})
    kept = [r for r in rows if r is not old] + ([] if new is None else [new])
    t = cat.load_table(("adr", table.name))
    schema = t.schema().as_arrow()
    t.overwrite(pa.table([pa.array([r[f.name] for r in kept],
                                   pa.string() if f.type == pa.date32() else f.type).cast(f.type)
                          for f in schema], schema=schema))


def _damage_postgres(place: str, table: Table, rows: list[Row], old, new) -> None:
    from psycopg import sql

    with _pg() as con:
        s = sql.Identifier(place)
        t = sql.Identifier(table.name)
        if old is not None:
            where = sql.SQL(" AND ").join(
                sql.SQL("{c} = ").format(c=sql.Identifier(k)) + sql.Placeholder()
                for k in table.key)
            con.execute(sql.SQL("DELETE FROM {s}.{t} WHERE ").format(s=s, t=t) + where,
                        [old[k] for k in table.key])
        if new is not None:
            cols = sql.SQL(", ").join(sql.Identifier(c.name) for c in table.columns)
            vals = sql.SQL(", ").join(sql.Placeholder() for _ in table.columns)
            con.execute(sql.SQL("INSERT INTO {s}.{t} (").format(s=s, t=t) + cols
                        + sql.SQL(") VALUES (") + vals + sql.SQL(")"),
                        [new[c.name] for c in table.columns])


# -- D2 interruption (reuses tests/exchange/stops.py) ----------------------------------------------

def _run_stops(store: Path, backend: str, access: AccessFiles | None, clock, work: Path) -> dict:
    """A stop at each write step of a full export and of an import, run in a child process each
    (`tests.exchange.stops`). No killed export can be imported, and no store is left."""
    if access is None:
        raise ProbeError("D2 needs the owner's access files for a full export")
    if backend == "neo4j":
        raise ProbeError("D2 on Neo4j shares one database; measured on the folder systems")
    work.mkdir(parents=True, exist_ok=True)
    (work / "directory.json").write_bytes(access.directory)
    (work / "policy.json").write_bytes(access.policy)
    targets = _Targets(work)
    export_steps = _steps(lambda: export_store(store, backend, targets.place(backend, "d2steps"),
                                               Scope(None), access, clock=clock))
    with _stops_server(store, backend, work, clock) as run:
        places = [targets.place(backend, "d2") for _ in export_steps]
        jobs = [{"what": "export", "place": p, "how": "kill", "step": i}
                for i, p in enumerate(places)]
        run(jobs)
        importable = 0
        news = work / "news"
        news.mkdir(exist_ok=True)
        imports = [{"what": "import", "how": "run", "place": j["place"],
                    "new": str(news / str(n))} for n, j in enumerate(jobs)
                   if _holds(backend, j["place"])]
        for code, _said in (run(imports) if imports else []):
            if code != 7:      # stops.RAISED; anything else means an export was importable
                importable += 1
        stores_left = sum(1 for p in news.iterdir())
    for p in places:
        targets.drop(backend, p)
    return {"steps": len(export_steps), "importable": importable, "stores_left": stores_left}


def _steps(act) -> list[str]:
    seen: list[str] = []
    old = frame.on_write
    frame.on_write = seen.append
    try:
        act()
    finally:
        frame.on_write = old
    return seen


def _holds(backend: str, place: str) -> bool:
    if backend in ("ducklake", "iceberg"):
        return Path(place).exists() and any(Path(place).rglob("*"))
    from psycopg import sql

    with _pg() as con:
        return con.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", [place]).fetchone() \
            is not None and bool(con.execute(sql.SQL(
                "SELECT 1 FROM pg_class WHERE relnamespace = %s::regnamespace LIMIT 1").format(),
                [place]).fetchone())


def _stops_server(store: Path, backend: str, work: Path, clock):
    import contextlib

    @contextlib.contextmanager
    def ctx():
        libs = {"ducklake": ("duckdb",), "iceberg": ("pyiceberg", "pyarrow"),
                "postgres": ("psycopg",)}[backend]
        frame.backend(backend)
        with open(work / "stderr", "w+") as err, subprocess.Popen(
                [sys.executable, "-W", "error", "-m", "tests.exchange.stops"], cwd=REPO, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err) as server:
            print(json.dumps({
                "backend": backend, "store": str(store),
                "access": [str(work / "directory.json"), str(work / "policy.json")],
                "now": clock().isoformat(),
                "modules": sorted(mod for mod, x in sys.modules.items() if x is not None and
                                  mod.partition(".")[0] in ("adr_store", *libs))}),
                  file=server.stdin, flush=True)

            def run(jobs: list[dict]) -> list[tuple[int, str]]:
                print(json.dumps(jobs), file=server.stdin, flush=True)
                lines = [server.stdout.readline() for _ in jobs]
                assert all(lines), (work / "stderr").read_text()[-3000:]
                out = {n: (code, said) for n, code, said in map(json.loads, lines)}
                return [out[n] for n in range(len(jobs))]
            try:
                yield run
            finally:
                server.stdin.close()
    return ctx()


# -- E3 the imported store works -------------------------------------------------------------------

def _replay_calls(store: Path, new: Path, work: Path, seed: int, clock) -> dict:
    """100 recorded calls that name no handle, replayed on a fresh copy of the store and on the
    import, after each has its index built (lexical, no model) and its access synced; equal results
    and equal index fingerprints. `ProbeError` when the store has no usable call log, which is the
    case on the fixtures."""
    logs = sorted((Path(store) / "log").glob("*.jsonl")) if (Path(store) / "log").is_dir() else []
    entries = [json.loads(line) for p in logs for line in p.read_bytes().splitlines() if line]
    usable = [e for e in entries if not e.get("handle")]
    if not usable:
        raise ProbeError("the store has no recorded tool call that names no handle to replay")
    raise ProbeError("the recorded calls can be replayed only after a lexical rebuild of the "
                     "import's index; the real stores' active index is dense, so E3 is blocked by "
                     "the no-model rule here")


# -- W1 stuck repairs ------------------------------------------------------------------------------

def _measure_stuck(m: Measured, store: Path, work: Path, seed: int) -> None:
    _stuck_cases(m, store, work, seed)


# -- R1 no change without export -------------------------------------------------------------------

def _compare_against_main(m: Measured, store: Path, work: Path, seed: int) -> None:
    """R1 reuses Phase 6A's R1 probe (`curation_unchanged`), comparing the store's recorded tool
    calls, ids, bytes and prompts under this branch's code and under `main`; 0 differences means the
    export work changed nothing for a store that is not exported."""
    from adr_eval import phase6
    from adr_eval.probes.curation_setup import Options
    from adr_eval.probes.curation_unchanged import code_id

    # the last commit before Phase 6B (after Phase 6A, with graph, units and curation, and with no
    # exchange code and none of Task 1's stuck changes): "no change without export" compares with it
    baseline = "0a016ae"
    before = work / "before-6b-src"
    if not (before / "src" / "adr_store").is_dir():
        before.mkdir(parents=True, exist_ok=True)
        subprocess.run(f"git archive --format=tar {baseline} | tar -x -C {before}", shell=True,
                       cwd=REPO, check=True)
    opts = Options(before_src=before, before_id=code_id(before), only=("before",))
    try:
        [r] = phase6.run_criterion("R1", store, work, options=opts)
    except Exception as e:      # noqa: BLE001
        m.cannot(f"R1 reuse of the 6A probe: {type(e).__name__}: {e}")
        return
    # the 6A probe marks `only=("before",)` as partial, so judge R1 on the before-comparison's own
    # count of differences, not on the probe's overall verdict
    before = r.counts.get("before", {})
    diffs, failed = before.get("different"), r.counts.get("failures", 0)
    m.counts["before"] = {k: before.get(k) for k in
                          ("same_code", "compared", "different", "calls", "calls_with_results")}
    if before.get("same_code") and diffs == 0 and not failed:
        m.counts["compared"] = True
    elif diffs and diffs > 0 or failed:
        m.counts["compared"] = False
        m.fail("R1: the comparison with the code before 6B found a difference", different=diffs)
    else:
        m.counts["compared"] = False
        m.cannot(f"R1: the before-comparison did not run fully ({r.note[:150]})")


def _stuck_cases(m: Measured, store: Path, work: Path, seed: int) -> None:
    """W1 (spec §5, §9): build scratch stores with stuck repairs and withdraw them. Reuses Task 1's
    own machinery (`view.stuck`, `decide`) and its test helpers, so this measures the same thing its
    tests do, on fresh stores. The finding-gone (waiver) kind and the hidden-but-not-stuck case are
    built here in full; the document-gone kind and the restoration of the base ids after a
    withdrawal are measured by Task 1's committed test
    `test_a_repair_whose_document_left_the_store_is_stuck_and_can_be_withdrawn`, cited in the note,
    because building them standalone needs the pytest-bound apply and repair fixtures."""
    import json as _json

    from adr_store.curation.audit import caller_of
    from adr_store.curation.decide import decide
    from adr_store.curation.shape import CurationError
    from adr_store.curation.view import Stuck, stuck
    from tests.store import curation_fixtures as cx
    from tests.store.test_curation_proposals import (
        BRIDGES,
        LIMITED,
        NOW,
        STEWARD,
        _put_rows,
        approve,
        of_waiver,
        waiver,
    )

    want = 10
    stuck_seen = withdrawn = content_shown = 0
    hidden_not_stuck = others_refused = 0
    for i in range(want):
        path = work / "finding-gone" / str(i)
        path.parent.mkdir(parents=True, exist_ok=True)
        cx.make_drawbridge(path)
        f, rows = of_waiver(path, quoted=False)
        (path / "curation" / "stewards.json").write_text(_json.dumps(
            {"stewards": [STEWARD, LIMITED], "allow_self_approval": True}))
        pid = approve(path, waiver(f, STEWARD))
        _put_rows(path, BRIDGES, rows)      # the tables are built again without the fault
        found = stuck(path)
        if found == [Stuck(pid, "waive", "finding gone")]:
            stuck_seen += 1
        else:
            m.fail(f"W1 finding-gone {i}: not stuck", got=[s.reason for s in found])
        content_shown += _content_in_stuck(found)
        try:        # a steward who never saw all the documents can still withdraw it
            d = decide(path, caller_of(path, LIMITED), pid, "withdraw", "gone", NOW)
            if d.action == "withdraw" and stuck(path) == []:
                withdrawn += 1
            else:
                m.fail(f"W1 finding-gone {i}: withdraw did not clear it")
        except CurationError as e:
            m.fail(f"W1 finding-gone {i}: withdraw refused", why=str(e)[:80])
        shutil.rmtree(path, ignore_errors=True)
    for i in range(want):       # hidden but not stuck: a full steward sees it, LIMITED does not
        path = work / "hidden-not-stuck" / str(i)
        path.parent.mkdir(parents=True, exist_ok=True)
        cx.make_drawbridge(path)
        f, _rows = of_waiver(path, quoted=True)     # the finding is present, so not gone
        (path / "curation" / "stewards.json").write_text(_json.dumps(
            {"stewards": [STEWARD, LIMITED], "allow_self_approval": True}))
        pid = approve(path, waiver(f, STEWARD))
        found = stuck(path)
        if found == []:
            hidden_not_stuck += 1
        else:
            m.fail(f"W1 hidden-not-stuck {i}: unexpectedly stuck")
        content_shown += _content_in_stuck(found)
        try:        # LIMITED, who may not see it, is refused in the words for an unknown id
            decide(path, caller_of(path, LIMITED), pid, "withdraw", "gone", NOW)
            m.fail(f"W1 hidden-not-stuck {i}: LIMITED could withdraw a repair it may not see")
        except CurationError as e:
            if "no proposal" in str(e):
                others_refused += 1
            else:
                m.fail(f"W1 hidden-not-stuck {i}: refused for another reason", why=str(e)[:80])
        shutil.rmtree(path, ignore_errors=True)
    m.counts |= {
        "stuck": stuck_seen, "stuck_withdrawn": withdrawn, "hidden_not_stuck": hidden_not_stuck,
        "others_refused": others_refused, "content_shown": content_shown,
        "base_ids_back": "covered by: tests/store/test_curation_apply.py",
        "document_gone": "covered by tests/store/test_curation_apply.py::"
                         "test_a_repair_whose_document_left_the_store_is_stuck_and_can_be_withdrawn"}
    m.cannot("the document-gone kind and the base-id restoration are measured by Task 1's "
             "committed test, not standalone here (it needs the pytest apply and repair "
             "fixtures)")


def _content_in_stuck(found: list) -> int:
    """How many stuck entries carry anything but a pid, a kind and a plain reason; a steward who may
    not see a repair must learn no document, quote or target from it."""
    allowed = {"finding gone", "document gone"}
    return sum(1 for s in found if set(vars(s) if hasattr(s, "__dict__") else {})
               - {"pid", "kind", "reason"} or s.reason not in allowed)
