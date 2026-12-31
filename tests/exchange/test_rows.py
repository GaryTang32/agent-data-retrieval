"""A store as rows: what each table holds, what a row may not hold, and which stores are refused.
That no value is lost on the way is tested by the way back (`test_rebuild.py`)."""

import hashlib
import json
import os
import re
import shutil
from dataclasses import replace

import pytest

from adr_store import acl
from adr_store.applicability import Applicability, Provenance
from adr_store.curation.state import read_state
from adr_store.exchange import layout
from adr_store.exchange import rows as rows_module
from adr_store.exchange.codec import SplitUnit
from adr_store.exchange.layout import (
    full_files,
    is_store_file,
    parts,
    refuse_unsupported,
    store_state,
)
from adr_store.exchange.model import BASE, BASED, TABLES, ExchangeError, canon, check_row
from adr_store.exchange.rows import AccessFiles, full_rows, no_foreign_ids
from adr_store.graph.overlay import load_graph
from adr_store.records import canonical_json
from adr_store.store import Store, StoreError, snapshot_bytes
from adr_store.tables.contracts import load_contracts
from adr_store.tables.overlay import load_manifest, load_rows
from adr_store.units.overlay import _read_unit_file, load_units, load_units_manifest
from tests.exchange import fixtures as fx

stores, copied, STORES = fx.stores, fx.copied, fx.STORES


@pytest.fixture(scope="module")
def rows(stores):
    """`rows(name)`: every table of the store as a list."""
    made = {}

    def of(name: str) -> dict[str, list[dict]]:
        if name not in made:
            m = stores(name)
            made[name] = {t: list(r()) for t, r in full_rows(m.path, m.access).items()}
        return made[name]
    return of


def ids(rs: list[dict], column: str) -> list:
    return [r[column] for r in rs]


# -- what the tables hold --------------------------------------------------------------------------

@pytest.mark.parametrize("name", STORES)
def test_every_row_has_its_columns_and_its_own_key(name, rows):
    assert list(rows(name)) == list(TABLES)
    for t, rs in rows(name).items():
        for r in rs:
            check_row(TABLES[t], r)
        assert len({tuple(r[k] for k in TABLES[t].key) for r in rs}) == len(rs)


def test_the_fixture_fills_every_table(rows):
    """Else a test over all tables would pass on an empty one."""
    assert [t for t, rs in rows("gov").items() if not rs] == []


def test_a_plain_count_of_units_counts_each_once(stores, rows):
    path = stores("gov").path
    now, base = read_state(path)
    for prefix, units, graph in (("", now.units, now.graph), (BASE, base.units, base.graph)):
        want = [u.unit_id for u in load_units(path, load_units_manifest(path, units))]
        assert ids(rows("gov")[f"{prefix}units"], "unit_id") == want
        g = load_graph(path, graph, history=True)
        assert ids(rows("gov")[f"{prefix}nodes"], "node_id") == sorted(g.nodes)
        assert sorted(ids(rows("gov")[f"{prefix}edges"], "edge_id")) == sorted(
            e.edge_id for e in g.edges)
    assert now.units != base.units and len(rows("gov")["units"]) != len(rows("gov")["base_units"])


@pytest.mark.parametrize("name", [n for n in STORES if n != "gov"])
def test_base_tables_are_empty_without_repairs(name, rows):
    assert not any(rows(name)[BASE + t] for t in BASED)
    assert not rows(name)["proposals"] and not rows(name)["decision_log"]


def test_every_spec_id_and_position_is_in_a_column(stores, rows):
    path = stores("gov").path
    m = load_manifest(path, (path / "tables" / "HEAD").read_text().strip())
    want = {}
    for t in m.tables:
        for n, r in enumerate(load_rows(path, m, t.table)):
            for column, prov in r.prov.items():
                for item, p in enumerate(prov, 1) if isinstance(prov, list) else [(0, prov)]:
                    want[t.table, n, column, item] = {
                        **p.model_dump(mode="json"), "checks_failed": canon(p.checks_failed)}
    got = rows("gov")
    place = {(r["list"].removeprefix("table_rows/"), r["id"]): r["position"]
             for r in got["positions"] if r["list"].startswith("table_rows/")}
    assert {(r["table"], place[r["table"], r["row_id"]], r["column"], r["item"]):
            {k: v for k, v in r.items() if k not in ("table", "row_id", "column", "item")}
            for r in got["value_sources"]} == want
    assert {k[3] for k in want} >= {0, 1, 2}       # single values and lists


def _own_keys(value, at=()):
    if isinstance(value, dict):
        for k, v in value.items():
            yield (*at, k)
            yield from _own_keys(v, (*at, k))
    elif isinstance(value, list):
        for v in value:
            yield from _own_keys(v, (*at, "*"))


def test_no_field_twice(rows):
    """A field that a column holds is not in `rest` too. `text` and `status` of a part of a unit's
    body are fields of that part."""
    every = {name: rows(name) for name in STORES}
    for all_ in every.values():
        for t in ("elements", "node_parts", "units", "gaps"):
            columns = {c.name for c in TABLES[t].columns} - {"rest"}
            for r in all_[t]:
                assert not columns & json.loads(r["rest"]).keys(), t
        for u in all_["units"]:
            rest, keys = json.loads(u["rest"]), set(_own_keys(json.loads(u["rest"])))
            assert not {("cross_refs", "*", "target_unit"), ("cross_refs", "*", "resolution"),
                        ("pointer", "tables_id"),
                        ("pointer", "doc_id"), ("definition", "text")} & keys
            assert not any(rest.get(k) for k in ("closure", "broader", "narrower", "defined_terms"))


def test_the_text_of_a_unit_is_in_its_column(rows):
    got = rows("gov")["units"]
    assert {u["type"] for u in got if u["text"]} == {u["type"] for u in got} >= {
        "rule_card", "procedure", "concept", "table_record"}


def test_links_name_the_document_of_both_ends(stores, rows):
    docs = fx.held(Store.open(stores("gov").path))
    links = rows("gov")["unit_links"]
    assert {x["relation"].split(":")[0] for x in links} >= {
        "closure", "cross_ref", "defined_term", "supersedes", "superseded_by"}
    for x in links:
        assert x["from_doc"] == docs[x["from_unit"]]
        assert x["to_unit"] is None or x["to_doc"] == docs[x["to_unit"]]


def test_a_document_that_nobody_may_read_has_no_access_row(rows):
    got = rows("gov")
    assert len(set(ids(got["documents"], "doc_id")) - set(ids(got["access"], "doc_id"))) == 1


def test_the_identity_holds_every_id_and_no_path_of_this_machine(stores, rows):
    path, (one,) = stores("gov").path, rows("gov")["identity"]
    now, base = read_state(path)
    assert (one["units_id"], one["graph_id"], one["curation"]) == (
        now.units, now.graph, now.curation)
    assert (one["base_units_id"], one["base_graph_id"]) == (base.units, base.graph)
    assert one["snapshot"] == Store.open(path).snapshot_id
    assert one["acl_snapshot"] == acl.read_head(path)[0] and one["applicability"]
    settings = json.loads(one["search_settings"])
    assert settings["system"] and "path" not in settings
    assert str(path) not in canon(one)
    assert rows("folder")["identity"][0]["search_settings"] is None


def test_the_identity_is_the_same_whichever_table_is_read_first(stores, rows):
    m = stores("bench")
    alone, = full_rows(m.path, m.access)["identity"]()
    assert [alone] == rows("bench")["identity"]


def test_the_id_changes_with_the_state_only(copied, rows):
    m = copied("bench")
    of = lambda: next(full_rows(m.path, m.access)["identity"]())["exchange_id"]  # noqa: E731
    assert of() == rows("bench")["identity"][0]["exchange_id"]
    (m.path / "log" / "retrieval.jsonl").write_text("{}\n")
    assert of() == rows("bench")["identity"][0]["exchange_id"]
    (m.path / "curation").mkdir()
    (m.path / "curation" / "stewards.json").write_text('{"stewards": ["user:ann"]}')
    assert of() != rows("bench")["identity"][0]["exchange_id"]


# -- references ------------------------------------------------------------------------------------

def _card(rows) -> tuple[dict, str, str]:
    """A unit, the id of a unit of another document, and that of another document."""
    got = rows("gov")
    u = next(u for u in got["units"] if u["type"] == "rule_card")
    foreign = next(x for x in ids(got["units"], "unit_id") if x[-16:] != u["doc_id"][:16])
    return u, foreign, next(d for d in ids(got["documents"], "doc_id") if d != u["doc_id"])


UNITS = TABLES["units"]


def _bad(foreign: str, other: str) -> list:
    gone = foreign.replace(foreign.split("/")[-2], "0" * 12)      # of another build
    return [foreign, other, f"see {foreign} there", f"0{other}", gone, {foreign: 1},
            {"deep": [[other]]}, "caf\u00e9 " + foreign, "\x00" + other]


def test_a_reference_in_rest_is_refused(rows):
    u, foreign, other = _card(rows)
    rest = json.loads(u["rest"])

    def unasked(doc_id, id_):
        raise AssertionError("a document is read only when an id was found")
    no_foreign_ids(UNITS, u, unasked)
    own = {"own": [u["unit_id"], u["doc_id"], f"see {u['doc_id']}", "\x00" + "1" * 60]}
    no_foreign_ids(UNITS, u | {"rest": canon(rest | own)}, unasked)
    asked = []
    for bad in _bad(foreign, other):
        with pytest.raises(ExchangeError, match="^rest of the row .*another document or unit"):
            no_foreign_ids(UNITS, u | {"rest": canon(rest | {"more": bad})},
                           lambda d, _: asked.append(d))
    assert set(asked) == {u["doc_id"]}
    with pytest.raises(ExchangeError, match="^heading_path of the row"):
        no_foreign_ids(UNITS, u | {"heading_path": canon([foreign])}, lambda *_: False)


def test_an_id_that_the_document_quotes_may_stand_in_rest(rows):
    u, foreign, other = _card(rows)
    for bad in _bad(foreign, other):
        text = " ".join(rows_module._texts({"more": bad})).lower()
        row = u | {"rest": canon({"more": bad})}
        no_foreign_ids(UNITS, row, lambda d, id_, text=text: d == u["doc_id"] and id_ in text)
        with pytest.raises(ExchangeError, match="does not say it"):
            no_foreign_ids(UNITS, row, lambda d, id_, text=text: id_ not in text)


def test_an_id_is_refused_whether_or_not_the_store_has_it(rows):
    """Else a view would tell which documents are hidden."""
    u, *_ = _card(rows)
    for bad in ("7" * 64, f"rule_card/33 CFR 1.1/{'7' * 12}/{'8' * 16}"):
        with pytest.raises(ExchangeError, match="does not say it"):
            no_foreign_ids(UNITS, u | {"rest": canon({"more": bad})}, lambda *_: False)


def test_the_id_of_an_entity_is_not_one_of_a_document(rows):
    """It is the hash of a name. A contract with another column of hashes fails here: list the
    column in `_ENTITY_IDS` if no text of a document can get into it, or give it a table."""
    contracts = load_contracts().values()
    linked = {c for t in contracts for c in t.entities}
    hashes = {c.name for t in contracts for c in t.columns if "SHA-256" in c.description}
    assert rows_module._ENTITY_IDS == {"entity_id"} | linked == hashes
    named = re.findall(r"`(\w+_id)`", no_foreign_ids.__doc__)
    assert set(named) == rows_module._ENTITY_IDS
    table = TABLES["table_rows"]
    row = {"table": "t", "row_id": "r", "doc_id": "d" * 64}
    no_foreign_ids(table, row | {"data": canon({"agency_id": "7" * 64, "n": 1})}, lambda *_: False)
    for data in ({"agency_id": "see " + "7" * 64}, {"agency": "7" * 64}, {"agency_id": ["7" * 64]}):
        with pytest.raises(ExchangeError, match="^data of the row"):
            no_foreign_ids(table, row | {"data": canon(data)}, lambda *_: False)
    with pytest.raises(ExchangeError, match="^rest of the row"):
        no_foreign_ids(TABLES["node_parts"], {
            "node_id": "n", "doc_id": "d" * 64, "labels": "[]", "unit_id": None, "names_doc": False,
            "rest": canon({"agency_id": "7" * 64})}, lambda *_: False)


def test_no_row_that_a_rule_shows_holds_a_foreign_id(rows):
    """The same over whole rows, not by the code that is tested: each text column too, but for
    those that name the other end."""
    ends = {"unit_links": {"to_unit", "to_doc"}, "validity": {"supersedes", "superseded_by"}}
    got = rows("gov")
    docs = set(ids(got["documents"], "doc_id"))
    for t, table in TABLES.items():
        if table.rule == "doc":
            for r in got[t]:
                text = json.dumps({k: v for k, v in r.items()
                                   if not isinstance(v, bytes) and k not in ends.get(t, ())})
                assert {d for d in re.findall(r"[0-9a-f]{64}", text) if d in docs} <= {
                    r["doc_id"]}, t
                tails = re.findall(r"/[0-9a-f]{12}/([0-9a-f]{16})\b", text)
                assert set(tails) <= {r["doc_id"][:16]}, t


def test_a_field_that_the_format_does_not_know_is_refused(stores):
    path = stores("gov").path
    m = load_units_manifest(path, read_state(path)[0].units)
    card = load_units(path, m, "rule_card")[0].model_dump(mode="json")

    def split(**changes):
        return SplitUnit(json.loads(json.dumps(card | changes)), lambda u: card["doc_id"])
    assert split().unit["unit_id"] == card["unit_id"]
    with pytest.raises(ExchangeError, match="no place for the field later"):
        split(later=1)
    with pytest.raises(ExchangeError, match="no place for the field later"):
        split(applicability=card["applicability"] | {"later": 1})
    with pytest.raises(ExchangeError, match="names an audience"):
        split(applicability=card["applicability"] | {"audience": "all"})


# -- the small files -------------------------------------------------------------------------------

@pytest.mark.parametrize("name", STORES)
def test_store_files_hold_no_record(name, stores, rows):
    listed = set(full_files(stores(name).path))
    whole = [p for p in ids(rows(name)["store_files"], "path") if not p.endswith("#header")]
    for p in ids(rows(name)["store_files"], "path"):
        assert is_store_file(p)
        assert p.startswith("access/") or p.removesuffix("#header") in listed
    assert [p for p in whole if re.search(
        r"^(docs|text|blobs|dedup)/|\.jsonl|shards/|cross/|proposals/|sets/|acl/snapshots", p)
    ] == []
    for p in listed - set(whole):
        assert not is_store_file(p), p
    for r in rows(name)["store_files"]:
        if r["path"].endswith("#header"):
            header = json.loads(r["bytes"])
            assert "records" not in header and "clusters" not in header
            assert not any(v for k in ("docs", "directory") for v in header.get(k, {}).values())


@pytest.mark.parametrize("path", [
    "", "HEAD\n", "HEAD\x00", "/HEAD", "./HEAD", "../HEAD", "x/HEAD", "tools/HEAD",
    "docs/aa/x.json", "acl/../HEAD", "units\\HEAD", "head", "curation/decisions.jsonl",
    "curation/gaps.jsonl", f"curation/proposals/{'a' * 64}.json", f"curation/sets/{'a' * 64}.json",
    f"docs/aa/{'a' * 64}.json", f"text/aa/{'a' * 64}.txt", f"blobs/aa/{'a' * 64}",
    f"graph/builds/{'a' * 64}/shards/{'a' * 16}.jsonl", f"graph/builds/{'a' * 64}/pages.jsonl",
    f"graph/builds/{'a' * 64}/lexicon.json", f"acl/snapshots/{'a' * 64}.json",
    f"units/{'a' * 64}/rule_card-v1-{'a' * 16}.jsonl", f"snapshots/{'A' * 64}.json",
    f"snapshots/{'a' * 64}.json#header", f"applicability/{'a' * 64}/envelope-1.json",
    f"snapshots/{'\u0661' * 64}.json", "log/retrieval.jsonl", "index/active.json",
    "acl/sync.jsonl", "access/x.json", "curation/lock", "curation/journal.json"])
def test_any_other_path_is_no_store_file(path):
    assert not is_store_file(path)


@pytest.mark.parametrize("name", STORES)
def test_what_is_left_out_is_logs_locks_indexes_and_older_builds(name, stores):
    path = stores(name).path
    left = set(fx.files_under(path)) - set(full_files(path))
    assert full_files(path) == sorted(full_files(path))
    current = {x for x in left if not re.match(
        r"index/|units-index/|log/|acl/sync\.|curation/(lock|decisions\.lock)$", x)}
    # the tables build that the fixture replaced
    assert all(x.startswith("tables/") for x in current) and (not current or name == "awkward")


# -- stores that are refused -----------------------------------------------------------------------

@pytest.mark.parametrize("file, what", [
    ("tools/HEAD", "tool catalog"), ("bindings/HEAD", "rule bindings"),
    ("curation/journal.json", "adr curate apply"),
    (f"curation/sets/{'a' * 64}.json.damaged-1", "no place for this file"),
    ("curation/notes.txt", "no place for this file")])
def test_a_store_with_bindings_a_tool_catalog_or_a_journal_is_refused(file, what, copied):
    m = copied("gov")
    refuse_unsupported(m.path)
    (m.path / file).parent.mkdir(exist_ok=True)
    (m.path / file).write_text("{}\n")
    for run in (lambda: refuse_unsupported(m.path), lambda: full_files(m.path),
                lambda: full_rows(m.path, m.access)):
        with pytest.raises(ExchangeError, match=what):
            run()


def test_damage_of_any_file_stops_the_export(copied):
    """A byte changed in any file with an id or a hash. The others carry no proof of their own:
    reports, stewards, the token of the last move."""
    m = copied("gov")
    free = re.compile(r".*report\.json|curation/(MOVE|stewards\.json|audits/.*|reports/.*"
                      r"|decisions\.jsonl|gaps\.jsonl)|compile/.*")
    for file in full_files(m.path):
        if free.fullmatch(file):
            continue
        whole = (m.path / file).read_bytes()
        data = bytearray(whole)
        data[len(data) // 2] ^= 1
        (m.path / file).write_bytes(bytes(data))
        with pytest.raises(StoreError):
            for r in full_rows(m.path, m.access).values():
                for _ in r():
                    pass
        (m.path / file).write_bytes(whole)
    assert full_rows(m.path, m.access)


def test_a_log_with_an_unfinished_line_is_refused(copied):
    for log in ("decisions", "gaps"):
        m = copied("gov")
        with open(m.path / "curation" / f"{log}.jsonl", "ab") as f:
            f.write(b'{"torn')
        with pytest.raises(ExchangeError, match="never finished"):
            next(full_rows(m.path, m.access)["identity"]())
        shutil.rmtree(m.path)


def test_a_value_that_no_target_can_hold_is_refused_by_its_table(copied, monkeypatch):
    m = copied("awkward")
    monkeypatch.setitem(fx.VALUES, "one_point", float("nan"))
    head = m.path / "tables" / "HEAD"
    head.write_text(fx._with_values(m.path, head.read_text().strip()) + "\n")
    with pytest.raises(ExchangeError, match="^table_rows: "):
        list(full_rows(m.path, m.access)["table_rows"]())


def test_two_rows_of_one_content_are_refused_at_the_export(copied):
    """They have one row id, so a target would hold one of them, or refuse the second."""
    m = copied("awkward")
    head = m.path / "tables" / "HEAD"
    head.write_text(fx._with_values(m.path, head.read_text().strip(), twice=True) + "\n")
    with pytest.raises(ExchangeError, match="^table_rows: .*is given twice"):
        list(full_rows(m.path, m.access)["table_rows"]())


# -- what the import would refuse ------------------------------------------------------------------

def _with_record(m, edit) -> AccessFiles:
    """Change the record of the first document, and the snapshot and access list to fit: a store
    that says of itself that it is whole."""
    s = Store.open(m.path)
    d = s.doc_ids()[0]
    file = m.path / "docs" / d[:2] / f"{d}.json"
    record = json.loads(file.read_bytes())
    edit(record["elements"])
    file.write_bytes((canon(record) + "\n").encode())
    records = {x: hashlib.sha256((m.path / "docs" / x[:2] / f"{x}.json").read_bytes()).hexdigest()
               for x in s.doc_ids()}
    data = snapshot_bytes(records, json.loads((m.path / "snapshots" / f"{s.snapshot_id}.json")
                                              .read_bytes())["paths"])
    id_ = hashlib.sha256(data).hexdigest()
    (m.path / "snapshots" / f"{id_}.json").write_bytes(data)
    (m.path / "HEAD").write_text(id_ + "\n")
    return fx._sync(m.path)


def _whole_confidence(elements: list[dict]) -> None:
    for e in elements:
        e["confidence"] = int(e["confidence"])


def _one_id_twice(elements: list[dict]) -> None:
    elements[-1]["element_id"] = elements[-2]["element_id"]


def _default_left_out(elements: list[dict]) -> None:
    for e in elements:
        del e["section_path"]


@pytest.mark.parametrize("edit, what", [
    (_whole_confidence, "confidence is no finite number|not in the form in which it is stored"),
    (_one_id_twice, "is given twice"),
    (_default_left_out, "not in the form in which it is stored")])
def test_a_record_that_the_import_would_refuse_is_refused_at_the_export(edit, what, copied):
    """The owner must not learn of it when the store is gone. `Store` reads each of them."""
    m = copied("folder")
    access = _with_record(m, edit)
    s = Store.open(m.path)
    assert all(s.elements(d) for d in s.doc_ids())
    with pytest.raises(ExchangeError, match=f"^elements: .*({what})"):
        list(full_rows(m.path, access)["identity"]())


@pytest.mark.parametrize("depth", [400, 100_000])
def test_a_value_nested_too_deep_is_refused_at_the_export(depth, copied, monkeypatch):
    m = copied("awkward")
    head = m.path / "tables" / "HEAD"
    monkeypatch.setitem(fx.VALUES, "text", "DEEP")
    deep = b"[" * depth + b"]" * depth
    head.write_text(fx._with_values(m.path, head.read_text().strip(),
                                    edit=lambda b: b.replace(b'"DEEP"', deep)) + "\n")
    with pytest.raises(ExchangeError, match="^table_rows: "):
        list(full_rows(m.path, m.access)["identity"]())


@pytest.mark.parametrize("depth, what", [(400, "{id!r} "), (100_000, "line 1 of {file} ")])
def test_a_unit_that_cannot_be_read_is_named(depth, what, stores, monkeypatch):
    """The units are read for the first table that is made of them."""
    named = []

    def deep(path, snapshot, f):
        data = _read_unit_file(path, snapshot, f)
        if named or not data:
            return data
        named.append(what.format(id=json.loads(data.split(b"\n")[0])["unit_id"], file=f.file))
        return data.replace(b'"body":{', b'"body":{"x":' + b"[" * depth + b"]" * depth + b",", 1)
    monkeypatch.setattr(rows_module, "_read_unit_file", deep)
    m = stores("gov_plain")
    with pytest.raises(ExchangeError) as e:
        list(full_rows(m.path, m.access)["units"]())
    assert str(e.value).startswith(f"units: {named[0]}")


def _split_chain(m) -> str:
    """Give the newer version of a chain no reader, in a list that is otherwise whole; the id of
    the older one."""
    v = next(v for v in full_rows(m.path, m.access)["validity"]() if v["superseded_by"])
    id_, access = acl.read_head(m.path)
    docs = access.docs | {v["superseded_by"]: []}
    assert access.docs[v["doc_id"]]
    data = canonical_json(access.model_copy(update={
        "docs": docs, "entries_sha256": acl.entries_sha256(access.directory, docs, access.tools)}))
    new = hashlib.sha256(data).hexdigest()
    (m.path / "acl" / "snapshots" / f"{new}.json").write_bytes(data)
    (m.path / "acl" / "HEAD").write_text(new + "\n")
    return new


def test_an_access_list_that_splits_a_chain_is_refused(copied):
    """`validity` names the other versions of a source, so whoever sees one must see all."""
    m = copied("gov")
    new = _split_chain(m)
    assert acl.read_head(m.path)[0] == new
    for run in (lambda: full_files(m.path), lambda: full_rows(m.path, m.access)):
        with pytest.raises(ExchangeError, match="the versions of chain ecfr:33:117 different access"
                                                " lists.*all versions of a source share access"):
            run()


def test_access_files_that_are_not_those_in_use_are_refused(stores):
    m = stores("bench")
    for other in (AccessFiles(m.access.directory + b" ", m.access.policy),
                  AccessFiles(m.access.directory, m.access.policy + b" ")):
        with pytest.raises(ExchangeError, match="not the file that the access list"):
            full_rows(m.path, other)
    assert not [r for r in full_rows(m.path, None)["store_files"]()
                if r["path"].startswith("access/")]


def test_a_store_whose_parts_are_of_different_states_is_refused(copied):
    m = copied("bench")
    (m.path / "acl" / "HEAD").unlink()
    with pytest.raises(ExchangeError, match="access list"):
        full_files(m.path)
    m = copied("research")
    (m.path / "units" / "HEAD").write_text("gone\n")
    with pytest.raises(ExchangeError, match="names no build"):
        full_files(m.path)
    m = copied("folder")
    s = Store.open(m.path)
    s.commit({"other.md": s.doc_ids()[0]})
    with pytest.raises(ExchangeError, match="adr acl sync"):
        full_files(m.path)


def test_heads_of_two_states_are_refused(copied):
    """A head that names another set, or none: read as it stands, the repairs in force would be
    exported as if they were not."""
    m = copied("gov")
    head = m.path / "curation" / "HEAD"
    now = head.read_text().strip()
    older = next(f.stem for f in (m.path / "curation" / "sets").iterdir() if f.stem != now)
    for other in (older, "a" * 64):
        head.write_text(other + "\n")
        with pytest.raises(StoreError, match="decisions|missing"):
            full_files(m.path)
    head.write_text(now + "\n")
    _, base = read_state(m.path)
    for part, id_ in (("units", base.units), ("graph", base.graph)):
        file = m.path / part / "HEAD"
        whole = file.read_text()
        file.write_text(id_ + "\n")
        with pytest.raises(StoreError, match="decisions"):
            full_files(m.path)
        file.write_text(whole)
    assert full_files(m.path)


def test_the_state_tells_that_a_store_moved(copied):
    m = copied("gov")
    seen = {store_state(m.path)}
    (m.path / "log" / "retrieval.jsonl").write_text("{}\n")
    assert store_state(m.path) in seen
    for file in (*layout.HEADS, "curation/MOVE", "curation/base.json", "curation/decisions.jsonl",
                 "curation/gaps.jsonl", "curation/stewards.json", "index/active.json"):
        with open(m.path / file, "a") as f:
            f.write("x")
        seen.add(store_state(m.path))
    (m.path / "curation" / "proposals" / f"{'a' * 64}.json").write_text("{}")
    seen.add(store_state(m.path))
    os.remove(m.path / "curation" / "MOVE")
    seen.add(store_state(m.path))
    assert len(seen) == 15


# -- the ends that a decision gave -----------------------------------------------------------------

def test_a_repaired_end_does_not_name_its_proposal(rows):
    got = rows("gov")
    named = {r["doc_id"] for r in got["validity"] if '"source":"curation"' in r["provenance"]}
    assert named and named == {r["doc_id"] for r in got["validity_private"]}
    every = {r["proposal_id"] for r in got["proposals"]}
    assert {r["curated_by"] for r in got["validity_private"]} <= every
    assert not [i for i in every for r in got["validity"] if i in str(r)]


def test_derived_dates_that_name_a_decision_stop_the_export(stores):
    p = parts(stores("gov").path)
    made = rows_module.rows_of(replace(p, base_overlay=p.overlay), None, None)
    with pytest.raises(ExchangeError, match="^base_validity: .*decision"):
        list(made["base_validity"]())


@pytest.mark.parametrize("sources", [["curation"], ["curation:"], ["curation:" + "a" * 63],
                                     ["curation:" + "a" * 64, "curation:" + "b" * 64]])
def test_a_source_that_would_not_come_back_stops_the_export(sources, stores):
    p = parts(stores("gov").path)
    doc, e = next(iter(sorted(p.overlay.records.items())))
    bad = e.model_copy(update={"provenance": [Provenance(field="valid_to", source=s)
                                              for s in sources]})
    o = Applicability(p.overlay.overlay_id, p.overlay.snapshot, p.overlay.records | {doc: bad})
    for table in ("validity", "validity_private"):
        with pytest.raises(ExchangeError, match=f"^validity: .*{doc[:12]}"):
            list(rows_module.rows_of(replace(p, overlay=o), None, None)[table]())
