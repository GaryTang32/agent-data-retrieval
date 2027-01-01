"""The six stores of the exchange tests, each made once per session; a test that changes one takes
a copy (`copied`).

- `gov`: tables with the drawbridge facts of a stub model, units with model-written procedure
  fields, a graph, and a decision set of every kind that changes units in force, with the builds
  that `adr curate apply` would write (its evaluation is left out). Beside the set in force it has
  an older set, an open and a rejected proposal, a reported gap and a saved audit report.
- `gov_plain`: the same documents, never curated. One document is readable by nobody.
- `research` and `bench`: the graph tests' stores.
- `folder`: loose files, one of them under two paths, with an access list and nothing else.
- `awkward`: what a target system could change on the way (Review Focus 2), in a document's text,
  a title and the values of a table."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from adr_eval.cache import Cache
from adr_eval.llm import CachedStubClient
from adr_store import acl, cli
from adr_store.curation import model as cm
from adr_store.curation import state as st
from adr_store.curation import transform as tr
from adr_store.curation.gaps import _Reported, _write
from adr_store.exchange.rows import AccessFiles
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.overlay import write_graph
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.tables import extract as ex
from adr_store.tables.build import build_tables
from adr_store.tables.gate import gate
from adr_store.tables.overlay import load_manifest
from adr_store.units.build import build_units
from adr_store.units.gate import units_gate
from tests.store import curation_fixtures as cx
from tests.store import graph_fixtures as gf
from tests.store import test_curation_transform as tt
from tests.store import units_fixtures as uf
from tests.store.tables_fixtures import REPO, T0, _doc, fr_doc

STORES = ("gov", "gov_plain", "research", "bench", "folder", "awkward")
DIRECTORY = REPO / "config" / "acl" / "directory.json"
# nobody may read the third Federal Register document: no bucket takes what no rule matches
RULES = [*gf.GOV_GRAPH_RULES[:2], {"match": {"uri_prefix": gf.FR_URI + "2025-20003."},
                                   "access": []}, *gf.GOV_GRAPH_RULES[2:]]
AWKWARD = ("nul \x00 beside \ufffd, line\u2028separator, \U0001f309 beyond the first plane, "
           "e\u0301 and \u00e9, tab\tend")
VALUES = {"empty": "", "null": None, "one": 1, "one_point": 1.0, "big": 2**63 - 1, "least": -2**63,
          "text": AWKWARD, "crlf": "a\r\nb", "list": ["", None, 1.0], "none": [], "false": False,
          "small": 5e-324, "tenth": 0.1}


@dataclass(frozen=True)
class Made:
    path: Path
    access: AccessFiles


def files_under(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes()
            for p in sorted(Path(path).rglob("*")) if p.is_file()}


def _sync(path: Path, rules: list[dict] | None = None) -> AccessFiles:
    """The access list of the store at `T0`, from files beside it."""
    policy = json.loads((REPO / "config/acl/policy.json").read_text(encoding="utf-8"))
    policy["rules"] = rules or policy["rules"]
    file = path.with_name(f"{path.name}-policy.json")
    file.write_text(json.dumps(policy), encoding="utf-8")
    acl.sync(path, DIRECTORY, file, clock=lambda: T0)
    return AccessFiles(DIRECTORY.read_bytes(), file.read_bytes())


def _gov(path: Path) -> AccessFiles:
    store = uf.make_units_store(path, [*uf.UNITS_DOCS, *gf.GRAPH_FR_DOCS])
    llm = CachedStubClient("stub-sonnet", Cache(path.with_name("gov-llm")), uf.units_fixture_reply)
    tables = build_tables(path, "gov", with_extraction=True, client=llm,
                          max_calls=len(ex.units(store))).tables_id
    assert gate(path, tables, [], 0).promoted
    gf._index_and_dedup(path)
    base = build_units(path, "gov", passes=("procedure",), client=CachedStubClient(
        "stub", Cache(path.with_name("gov-replies")), cx.procedure_reply)).units_id
    assert units_gate(path, base, [], 0, hit=None).promoted
    base_graph = gf.promote_graph(path)

    kinds = tt.one_of_each(store, tt.base_units(store))
    every = [*kinds.values(), tt.ends(store)]
    older, both = tt.set_(kinds["retire"]), tt.set_(*sorted(every, key=cm.proposal_id))
    cx.decided(path, older, "approve")
    cx.decided(path, both, "approve")
    cx.decided(path, tt.set_(tt.ends(store, on="2027-03-01")), "reject")
    log = path / "curation" / "decisions.jsonl"      # the last one by who proposed it
    first, last = log.read_bytes().rsplit(b'"self_approved":false', 1)
    log.write_bytes(first + b'"self_approved":true' + last)
    waived = tt.proposal("waive", {"finding_id": "0" * 64, "check": "dead_reference"},
                         {"reason": "source_fault"})
    cx.decided(path, tt.set_(waived))       # open: no line in the log
    st.write_set(path, older)
    units, _ = tr.write_curated_units(path, base, both)
    graph, _ = write_graph(path, build_graph(graph_inputs(path, units_id=units)), base_graph)
    st.move(path, st.Ids(st.write_set(path, both), units, graph),
            st.Base(store.snapshot_id, base, base_graph))
    (path / "curation" / "stewards.json").write_text('{"stewards": ["user:ann"]}\n')
    (path / "curation" / "audits").mkdir()
    (path / "curation" / "audits" / f"{'a' * 16}.json").write_text('{"findings": []}\n')
    _write(path, _Reported(kind="reported", caller="user:ann", question="Who opens the bridge?",
                           tried=["search"], at=cm_time()))
    return _sync(path, RULES)


def cm_time() -> str:
    from adr_store.curation.proposals import timestamp
    return timestamp(datetime(2026, 12, 28, 12, 0, tzinfo=UTC))


def _gov_plain(path: Path) -> AccessFiles:
    gf.make_gov_store(path)
    gf.promote_graph(path)
    return _sync(path, RULES)


def _research(path: Path) -> AccessFiles:
    gf.make_research_store(path)
    gf.promote_graph(path)
    return _sync(path)


def _bench(path: Path) -> AccessFiles:
    gf.make_bench_store(path)
    gf.promote_graph(path)
    return _sync(path)


def _folder(path: Path) -> AccessFiles:
    loose = path.with_name("loose")
    (loose / "notes").mkdir(parents=True)
    fixtures = REPO / "tests" / "fixtures" / "store"
    shutil.copyfile(fixtures / "guide.md", loose / "guide.md")
    shutil.copyfile(fixtures / "guide.md", loose / "notes" / "same.md")
    shutil.copyfile(fixtures / "nested.html", loose / "notes" / "nested.html")
    assert cli.main(["ingest", "--path", str(loose), "--store", str(path)]) == 0
    return _sync(path)


def _awkward(path: Path) -> AccessFiles:
    text = f"# Title {AWKWARD}\r\n\r\nFirst {AWKWARD}\r\n\r\n## \u2028Second\n\nLast line, no end"
    docs = [_doc(text.encode(), "md", "1", "file://awkward.md"),
            fr_doc("2025-30001", title=f"Bridges {AWKWARD}"),
            fr_doc("2025-30002", title="", action="")]
    uf.make_units_store(path, docs)
    tables = build_tables(path, "gov").tables_id
    assert gate(path, _with_values(path, tables), [], 0).promoted
    gf._index_and_dedup(path)
    return _sync(path)


def _with_values(path: Path, tables_id: str, *, twice: bool = False,
                 edit=lambda data: data) -> str:
    """The tables build with `VALUES` added to the first row of its first table that has one;
    with `twice` that row is there two times. `edit` changes the bytes of the table."""
    m = load_manifest(path, tables_id)
    folder = path / "tables" / m.snapshot
    t = next(t for t in m.tables if t.rows)
    first, *rest = (folder / t.file).read_bytes().splitlines(keepends=True)
    row = json.loads(first)
    prov = next(p for p in row["prov"].values() if isinstance(p, dict))
    row["row"] |= {f"x_{k}": v for k, v in VALUES.items()}
    row["prov"] |= {f"x_{k}": [prov] * len(v) if isinstance(v, list) else prov
                    for k, v in VALUES.items()}
    row["prov"]["x_one"] = prov | {"regex_agrees": False}
    data = edit(b"".join([cm.json_bytes(row)] * (1 + twice) + rest))
    sha = hashlib.sha256(data).hexdigest()
    file = t.file.replace(t.sha256[:16], sha[:16])
    assert file != t.file
    (folder / file).write_bytes(data)
    (folder / file.replace(".jsonl", ".report.json")).write_bytes(
        (folder / t.file.replace(".jsonl", ".report.json")).read_bytes())
    new = canonical_json(m.model_copy(update={"tables": [
        x.model_copy(update={"file": file, "sha256": sha, "rows": x.rows + twice})
        if x.table == t.table else x for x in m.tables]}))
    id_ = hashlib.sha256(new).hexdigest()
    (folder / f"tables-{id_[:16]}.json").write_bytes(new)
    return id_


_MAKE = {"gov": _gov, "gov_plain": _gov_plain, "research": _research, "bench": _bench,
         "folder": _folder, "awkward": _awkward}


@pytest.fixture(scope="session")
def stores(tmp_path_factory):
    """`stores(name)`: the store and its access files; not to be written to."""
    made: dict[str, Made] = {}

    def of(name: str) -> Made:
        if name not in made:
            path = tmp_path_factory.mktemp("exchange") / name
            made[name] = Made(path, _MAKE[name](path))
        return made[name]
    return of


@pytest.fixture
def copied(stores, tmp_path):
    """`copied(name)`: a copy that the test may change."""
    def of(name: str) -> Made:
        m = stores(name)
        shutil.copytree(m.path, tmp_path / name)
        return Made(tmp_path / name, m.access)
    return of


def held(store: Store) -> dict[str, str]:
    """The document of each unit of the store's current build."""
    return {u.unit_id: u.doc_id for u in tt.base_units(store)}
