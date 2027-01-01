"""Exports to Neo4j: the shared set, a walk over the graph, and what the database could hold that
was not written.

The community edition has one database, and the shared set needs many places at once. So here a
place is a name for what the database held when another place was last used (`Places`): the one
database is emptied and filled again in between. `adr` sees the database `neo4j` only, and the
processes of a stop or an import run one after another."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest

from adr_store.exchange import backend as frame
from adr_store.exchange import neo4j as target_module
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table
from adr_store.exchange.run import export_store, import_store
from adr_store.exchange.scope import Scope
from adr_store.graph.overlay import load_graph
from tests.exchange import backend_suite as bs
from tests.exchange import fixtures as fx
from tests.exchange.neo4j_server import neo4j_uri as neo4j_uri
from tests.exchange.test_run import adr

pytestmark = pytest.mark.neo4j
bs.needs("neo4j")
import neo4j  # noqa: E402

stores, copied = fx.stores, fx.copied
now = bs.now
REAL = target_module.BACKEND
DATABASE = "neo4j"


class Places:
    def __init__(self, driver: neo4j.Driver):
        self.driver, self.active, self.parked = driver, None, {}
        self.lock = threading.RLock()

    def run(self, query: str, **values) -> list[neo4j.Record]:
        with self.driver.session(database=DATABASE) as session:
            return list(session.run(query, **values))

    def dump(self) -> tuple[list, list] | None:
        nodes = [(r["id"], r["labels"], r["p"]) for r in self.run(
            "MATCH (n) RETURN elementId(n) AS id, labels(n) AS labels, properties(n) AS p")]
        edges = [(r["a"], r["b"], r["t"], r["p"]) for r in self.run(
            "MATCH (a)-[x]->(b) RETURN elementId(a) AS a, elementId(b) AS b, type(x) AS t, "
            "properties(x) AS p")]
        return (nodes, edges) if nodes else None

    def load(self, held: tuple[list, list] | None) -> None:
        self.run("MATCH (n) DETACH DELETE n")
        if held is None:
            return
        nodes, edges = held
        new: dict[str, str] = {}
        for start in range(0, len(nodes), 500):
            part = nodes[start:start + 500]
            made = self.run("UNWIND $rows AS r CREATE (n:$(r.labels)) SET n = r.p "
                            "RETURN r.id AS old, elementId(n) AS new",
                            rows=[{"id": i, "labels": x, "p": p} for i, x, p in part])
            new |= {r["old"]: r["new"] for r in made}
        for start in range(0, len(edges), 500):
            self.run("UNWIND $rows AS r MATCH (a), (b) WHERE elementId(a) = r.a AND "
                     "elementId(b) = r.b CREATE (a)-[x:$(r.t)]->(b) SET x = r.p",
                     rows=[{"a": new[a], "b": new[b], "t": t, "p": p}
                           for a, b, t, p in edges[start:start + 500]])

    def use(self, place: str) -> None:
        with self.lock:
            if place != self.active:
                if self.active is not None:
                    self.parked[self.active] = self.dump()
                self.load(self.parked.pop(place, None))
                self.active = place

    def copy(self, old: str, new: str) -> None:
        with self.lock:
            self.use(old)
            self.parked[new] = self.dump()


@pytest.fixture(scope="module")
def places(neo4j_uri) -> Iterator[Places]:
    with pytest.MonkeyPatch.context() as mp, neo4j.GraphDatabase.driver(
            neo4j_uri, notifications_min_severity="OFF") as driver:
        mp.setenv("NEO4J_URI", neo4j_uri)
        at = Places(driver)

        def create(place: str):
            at.use(place)
            return REAL.create(DATABASE)

        def open_(place: str):
            at.use(place)
            return REAL.open(DATABASE)
        mp.setattr(target_module, "BACKEND", replace(REAL, create=create, open=open_))
        yield at


@pytest.fixture(autouse=True)
def _server(neo4j_uri, _no_database_from_outside, monkeypatch) -> None:
    """For each test, after `conftest` has taken away what the shell names."""
    monkeypatch.setenv("NEO4J_URI", neo4j_uri)


@pytest.fixture
def database(places) -> Places:
    """The one database, empty, for a test of the backend itself."""
    places.use("own")
    places.load(None)
    return places


class TestNeo4j(bs.BackendSuite):
    name = "neo4j"
    libraries = ("neo4j",)

    @classmethod
    def jobs_runner(cls, run):
        """One job after another, each with its place in the database."""
        def one_by_one(jobs: list[dict]) -> list[tuple[int, str]]:
            out = []
            for job in jobs:
                cls.places.use(job["place"])
                out += run([job | {"place": DATABASE}])
            return out
        return one_by_one

    @pytest.fixture(scope="class")
    @classmethod
    def target(cls, places) -> Callable[..., str]:
        count = iter(range(10**6))
        cls.places = places
        return lambda name=None: name or f"export {next(count)}"

    def holds(self, target: str) -> Any:
        with self.places.lock:
            self.places.use(target)
            held = self.places.dump()
        if held is None:
            return None
        nodes, edges = held
        text = {i: repr((labels, sorted(p.items()))) for i, labels, p in nodes}
        return sorted(text.values()), sorted(
            repr((text[a], t, sorted(p.items()), text[b])) for a, b, t, p in edges)

    def fill(self, target: str) -> None:
        self.places.use(target)
        self.places.run("CREATE (:Note {note: 'mine'})")

    def change(self, target: str, table: Table, rows: list[Row], old: Row | None, new: Row | None
               ) -> None:
        with self.places.lock:
            self.places.use(target)
            if table.name in target_module.RELATIONS:
                self._change_relation(table, old, new)
            else:
                self._change_node(table, old, new)

    def _change_node(self, table: Table, old: Row | None, new: Row | None) -> None:
        label = target_module.LABELS[table.name]
        if old is None:
            self.places.run(f"CREATE (n:{label}) SET n = $new", new=new)
            return
        where = " AND ".join(f"n.{k} = $old.{k}" for k in table.key)
        then = "DETACH DELETE n" if new is None else "SET n = $new"
        [done] = self.places.run(f"MATCH (n:{label}) WHERE {where} {then} RETURN count(*) AS n",
                                 old=old, new=new)
        assert done["n"] == 1

    def _change_relation(self, table: Table, old: Row | None, new: Row | None) -> None:
        type_ = target_module.RELATIONS[table.name]
        unit = "Base" * table.name.startswith("base_")
        label, key, ends = ((f"{unit}Unit", "unit_id", ("from_unit", "to_unit"))
                            if "links" in table.name else
                            (f"{unit}Node", "node_id", ("src", "dst")))
        if old is not None and new is not None and old[ends[0]] != new[ends[0]]:
            # no relation starts at a unit that the export has not: change what it says instead
            new = old | {"from_doc": f"{old['from_doc']}x"}
        where = " AND ".join(f"x.{k} = $old.{k}" for k in table.key)
        if old is not None:
            [done] = self.places.run(
                f"MATCH ()-[x:{type_}]->() WHERE {where} DELETE x RETURN count(*) AS n", old=old)
            assert done["n"] == 1
        if new is not None:
            end = new[ends[1]]
            [done] = self.places.run(
                f"MATCH (a:{label} {{{key}: $start}}) "
                f"OPTIONAL MATCH (u:{label} {{{key}: $end}}) "
                f"OPTIONAL MATCH (d:Document {{doc_id: $doc}}) WHERE u IS NULL "
                f"WITH a, coalesce(u, d) AS b CREATE (a)-[x:{type_}]->(b) SET x = $props "
                f"RETURN count(*) AS n", start=new[ends[0]], end=end, doc=new.get("to_doc"),
                props={k: v for k, v in new.items() if k not in ends})
            assert done["n"] == 1

    def neighbours(self, target: str) -> Any:
        raise NotImplementedError      # a name is not made here; see the test below

    def copy(self, exported, name, target) -> str:
        place = target()
        self.places.copy(exported(name)[0], place)
        return place

    @pytest.mark.parametrize("name", bs.NAMES)
    def test_a_name_with_quotes_and_sql_is_a_name_or_refused(self, name, database):
        database.run("CREATE (:Note)")
        before = database.dump()
        with pytest.raises(ExchangeError, match="no name of a database"):
            REAL.create(name)
        with pytest.raises(ExchangeError, match="no name of a database"):
            REAL.open(name)
        assert database.dump() == before

    def test_the_graph_can_be_walked(self, stores, exported):
        """With Cypher only, from a document to the edges of its nodes and on."""
        m, (place, made) = stores("gov"), exported("gov")
        graph = load_graph(m.path, made.ids[5], history=True)
        self.places.use(place)
        seen = set()
        for r in self.places.run("MATCH (d:Document) RETURN d.doc_id AS d"):
            found = {(x["id"], x["since"], x["predicate"], x["src"], x["dst"])
                     for x in self.places.run(
                "MATCH (p:NodePart {doc_id: $doc}), (n:Node {node_id: p.node_id})-[e:EDGE]-() "
                "RETURN e.edge_id AS id, e.recorded_from AS since, e.predicate AS predicate, "
                "startNode(e).node_id AS src, endNode(e).node_id AS dst", doc=r["d"])}
            mine = {n for n, parts in graph.contributions.items()
                    if any(doc == r["d"] for doc, _ in parts)}
            assert found == {(e.edge_id, e.recorded_from, e.predicate, e.src, e.dst)
                             for e in graph.edges if e.src in mine or e.dst in mine}
            seen |= found
        assert len(seen) == len(graph.edges) > 0

        got = self.places.run(
            "MATCH (u:Unit), (s:UnitSource {unit_id: u.unit_id}), (d:Document {doc_id: s.doc_id}) "
            "RETURN u.unit_id AS u, s.item AS item, d.doc_id AS d, s.spec_id AS spec_id")
        rows = self.read(place, "unit_sources", "unit_links")
        assert sorted((r["u"], r["item"], r["d"], r["spec_id"]) for r in got) == sorted(
            (r["unit_id"], r["item"], r["doc_id"], r["spec_id"]) for r in rows["unit_sources"])
        assert any(r["spec_id"] for r in got)
        self.places.use(place)
        links = self.places.run("MATCH (:Unit)-[x:LINKS]->(b) RETURN count(x) AS n")
        assert links[0]["n"] == len(rows["unit_links"]) > 0

    def test_the_labels_and_relations_are_the_tables(self):
        names = [*target_module.LABELS, *target_module.RELATIONS]
        assert sorted(names) == sorted(TABLES)
        assert len(set(target_module.LABELS.values())) == len(target_module.LABELS)


# -- the database that the export finds or leaves --------------------------------------------------

def finished(database: Places, stores) -> None:
    m = stores("gov")
    export_store(m.path, "neo4j", "own", Scope(None), m.access, clock=now)


@pytest.mark.parametrize("statement, why", [
    ("CREATE (:Other)", "labels"),
    ("MATCH (n:Unit) WITH n LIMIT 1 SET n:Other", "labels"),
    ("CREATE (:UnitLink {link_id: 'x'})", "labels"),
    ("CREATE (:ExportClaim {claim: 2})", "labels"),
    ("MATCH (n:Unit) WITH n LIMIT 1 REMOVE n.unit_id", "units: |unit_links: "),
    ("MATCH (n:Element) WITH n LIMIT 1 REMOVE n.element_id", "elements: .* is null"),
    ("MATCH (n:Element) WITH n LIMIT 1 SET n.note = 'x'", "elements: .*note"),
    ("MATCH (n:Element) WITH n LIMIT 1 SET n.type = ['x']", "elements: .*type"),
    ("MATCH (n:Unit) WITH n LIMIT 1 CREATE (n)-[:KNOWS]->(n)", "relation"),
    ("MATCH (n:Node) WITH n LIMIT 1 CREATE (n)-[:LINKS]->(n)", "relation"),
    ("MATCH (n:Unit), (d:Document) WITH n, d LIMIT 1 CREATE (d)-[:LINKS]->(n)", "relation"),
    ("MATCH ()-[x:LINKS]->() WITH x LIMIT 1 SET x.from_unit = 'x'", "unit_links: .*from_unit"),
    ("MATCH ()-[x:EDGE]->() WITH x LIMIT 1 SET x.src = 'x'", "edges: .*src"),
    ("MATCH (a)-[x:LINKS]->(d:Document) WITH x LIMIT 1 SET x.to_doc = 'x'", "unit_links: "),
])
def test_what_was_not_written_is_refused(statement, why, database, stores, tmp_path):
    finished(database, stores)
    with database.driver.session(database=DATABASE) as session:
        assert session.run(statement).consume().counters.contains_updates
    with pytest.raises(ExchangeError, match=why):
        import_store("neo4j", "own", tmp_path / "new")
    assert list(tmp_path.iterdir()) == []


def test_a_stopped_export_leaves_nodes_that_refuse_the_next(database, stores):
    """What a kill leaves; an error is cleaned up after."""
    m, writer = stores("folder"), REAL.create(DATABASE)
    writer.write(TABLES["documents"], [])
    assert database.dump() is not None        # the claim, before any row
    with pytest.raises(ExchangeError, match="nothing that exists is overwritten"):
        export_store(m.path, "neo4j", "own", Scope(None), m.access, clock=now)
    writer.abort()
    assert database.dump() is None


def test_what_others_put_into_the_database_stays_after_a_failure(database, stores, monkeypatch):
    def stop(what: str) -> None:
        if "units" in what:
            database.run("CREATE (:Note {note: 'mine'})")
            raise KeyboardInterrupt
    monkeypatch.setattr(frame, "on_write", stop)
    m = stores("folder")
    with pytest.raises(KeyboardInterrupt):
        export_store(m.path, "neo4j", "own", Scope(None), m.access, clock=now)
    nodes, edges = database.dump()
    assert [(labels, p) for _, labels, p in nodes] == [(["Note"], {"note": "mine"})] and not edges


def test_a_database_that_is_not_there_is_refused(database):
    with pytest.raises(ExchangeError, match="one database, neo4j"):
        REAL.create("other")


@pytest.mark.parametrize("uri, why", [
    (None, "NEO4J_URI"), ("bolt://me:s3cret@127.0.0.1:1", "NEO4J_PASSWORD"),
    ("bolt://127.0.0.1:1", "connect")])
def test_the_password_is_in_no_message(uri, why, monkeypatch):
    monkeypatch.setenv("NEO4J_PASSWORD", "s3cret")
    if uri is None:
        monkeypatch.delenv("NEO4J_URI")
    else:
        monkeypatch.setenv("NEO4J_URI", uri)
    with pytest.raises(Exception, match=why) as e:
        REAL.create(DATABASE)
    assert "s3cret" not in str(e.value)


def test_the_commands(database, stores, tmp_path, capsys):
    m = stores("folder")
    (tmp_path / "directory.json").write_bytes(m.access.directory)
    (tmp_path / "policy.json").write_bytes(m.access.policy)
    code, out, err = adr(capsys, "export", "--store", m.path, "--to", "neo4j", "--target",
                         DATABASE, "--full", "--directory", tmp_path / "directory.json",
                         "--policy", tmp_path / "policy.json")
    assert (code, err) == (0, "") and "Nothing in neo4j protects this export" in out
    code, out, err = adr(capsys, "import", "--from", "neo4j", "--target", DATABASE, "--store",
                         tmp_path / "new")
    assert (code, err) == (0, ""), err
    assert json.loads((tmp_path / "new-access" / "policy.json").read_bytes())


def test_what_appears_while_the_database_is_claimed_is_not_removed(database, stores, monkeypatch):
    """Another export that began and ended between the two looks at the database."""
    def meanwhile(what: str) -> None:
        if what == "claim the database":
            database.run("CREATE (:Unit {unit_id: 'theirs'})")
    monkeypatch.setattr(frame, "on_write", meanwhile)
    m = stores("folder")
    with pytest.raises(ExchangeError, match="nothing that exists is overwritten"):
        export_store(m.path, "neo4j", "own", Scope(None), m.access, clock=now)
    nodes, _ = database.dump()
    assert [(labels, p) for _, labels, p in nodes] == [(["Unit"], {"unit_id": "theirs"})]
