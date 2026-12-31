"""Each column holds the value that its name says: every row of every table against the same record
as the store's own loaders give it.

The way back cannot show this. `codec.py` takes a record apart and puts it together with one map
of columns, so a wrong map is wrong both ways and the files still come out right; and what no file
is made from (`curated`, `in_force`) is worked out by the same code when the import checks it. So
the pairs of column and value are written out here once more, and nothing of its maps is used.

Each test says with `compares` which tables it compares; together they must be all of `TABLES`."""

import functools
import hashlib
import json
import re
from collections import Counter
from itertools import combinations

import pytest

from adr_store import acl
from adr_store import applicability as ap
from adr_store.curation.model import proposal_id
from adr_store.curation.proposals import all_entries, read_log
from adr_store.curation.state import load_set, read_state
from adr_store.dedup import DedupOverlay
from adr_store.exchange.codec import SplitUnit
from adr_store.exchange.model import BASE, BASED, TABLES, canon
from adr_store.exchange.rows import full_rows
from adr_store.graph.overlay import load_graph
from adr_store.store import Store
from adr_store.tables.overlay import load_manifest, load_rows
from adr_store.units.envelope import Unit
from adr_store.units.overlay import load_units, load_units_manifest
from tests.exchange import fixtures as fx
from tests.store import units_fixtures as uf

stores, STORES = fx.stores, fx.STORES


@pytest.fixture(scope="module")
def rows(stores):
    made = {}

    def of(name: str) -> dict[str, list[dict]]:
        if name not in made:
            m = stores(name)
            made[name] = {t: list(r()) for t, r in full_rows(m.path, m.access).items()}
        return made[name]
    return of


def iso(d) -> str | None:
    return None if d is None else d.isoformat()


def head(path, part: str) -> str | None:
    file = path / part / "HEAD"
    return file.read_text().strip() if file.exists() else None


def file_id(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


COMPARED: set[str] = set()      # by the tests of this file, whichever of them run
_now: set[str] = set()          # by the test that runs


def compares(*tables: str):
    """The test compares all rows of these tables, in each store. It is held to that, so the names
    can be counted without running it."""
    COMPARED.update(tables)

    def of(test):
        @functools.wraps(test)
        def run(*args, **kwargs):
            _now.clear()
            test(*args, **kwargs)
            assert _now == set(tables)
        return run
    return of


def based(*tables: str) -> tuple[str, ...]:
    return (*tables, *(BASE + t for t in tables))


def test_every_table_is_compared():
    assert COMPARED == TABLES.keys()


def same(got: list[dict], want: list[dict], table: str) -> None:
    """The same rows in any order; a row that differs is shown beside what it should be."""
    _now.add(table)
    key = TABLES[table].key

    def by_key(rs):
        return {tuple(r[k] for k in key): r for r in rs}
    found, wanted = by_key(got), by_key(want)
    assert found.keys() == wanted.keys() and len(got) == len(want), table
    for k, w in wanted.items():
        assert found[k] == w, table


def builds(path) -> list[tuple[str, str | None, str | None]]:
    """(prefix, units id, graph id) of the build in use and of the one before the decisions."""
    now, base = read_state(path)
    return [("", now.units, now.graph), (BASE, base and base.units, base and base.graph)]


# -- documents and access --------------------------------------------------------------------------

@pytest.mark.parametrize("name", STORES)
@compares("documents", "elements", "access", "members")
def test_documents_elements_and_access(name, stores, rows):
    path, got = stores(name).path, rows(name)
    store = Store.open(path)
    documents, elements = [], []
    for d in store.doc_ids():
        s = store.source(d)
        documents.append({
            "doc_id": d, "uri": s.uri, "format": s.format, "source_version": s.source_version,
            "license": s.license, "text": store.text(d),
            "raw": (path / "blobs" / d[:2] / d).read_bytes(), "text_length": s.text_length,
            "byte_length": s.byte_length, "text_sha256": s.text_sha256, "extractor": s.extractor,
            "parser": s.parser})
        elements += [{
            "element_id": e.element_id, "doc_id": d, "parent_id": e.parent_id, "order": e.order,
            "type": e.type, "level": e.level, "title": e.title, "start": e.char_start,
            "end": e.char_end, "page": e.page, "confidence": e.confidence,
            "text_sha256": e.text_sha256, "rest": canon({"section_path": e.section_path})}
            for e in store.elements(d)]
    same(got["documents"], documents, "documents")
    same(got["elements"], elements, "elements")
    _, access = acl.read_head(path)
    same(got["access"], [{"doc_id": d, "principal": p} for d, ps in access.docs.items()
                         for p in ps], "access")
    same(got["members"], [{"user": u, "principal": p} for u, ps in access.directory.items()
                          for p in ps], "members")


def validity(path, id_: str | None, curation: str | None) -> list[dict]:
    o = ap.load_overlay(path, Store.open(path).snapshot_id, id_, curation=curation)
    return [] if o is None else [{
        "doc_id": d, "chain_id": e.chain_id, "version_label": e.version_label, "status": e.status,
        "valid_from": iso(e.valid_from), "valid_to": iso(e.valid_to),
        "validity_basis": e.validity_basis, "supersedes": e.supersedes,
        "superseded_by": e.superseded_by, "jurisdiction": e.jurisdiction, "issuer": e.issuer,
        "authority_tier": e.authority_tier,
        "provenance": canon([p.model_dump(mode="json") | (
            {"source": "curation"} if p.source.startswith("curation:") else {})
            for p in e.provenance])}
        for d, e in o.records.items()]


@pytest.mark.parametrize("name", STORES)
@compares(*based("validity"), "validity_private")
def test_validity_is_that_of_the_build_in_use(name, stores, rows):
    path, got = stores(name).path, rows(name)
    now, base = read_state(path)
    served = load_units_manifest(path, now.units).applicability if now.curation else None
    same(got["validity"], validity(path, served, now.curation), "validity")
    same(got["base_validity"], validity(path, None, None) if base else [], "base_validity")
    # the ends that the decisions in force gave to a document
    ends = {} if now.curation is None else {
        p.target["doc_id"]: proposal_id(p) for p in load_set(path, now.curation).proposals
        if p.kind == "set_end"}
    same(got["validity_private"], [{"doc_id": d, "curated_by": p} for d, p in ends.items()],
         "validity_private")


# -- typed tables ----------------------------------------------------------------------------------

@pytest.mark.parametrize("name", STORES)
@compares("table_rows", "value_sources", "positions")
def test_typed_tables(name, stores, rows):
    path, got = stores(name).path, rows(name)
    table_rows, sources, places = [], [], []
    m = load_manifest(path, head(path, "tables")) if head(path, "tables") else None
    for t in m.tables if m else ():
        stored = (path / "tables" / m.snapshot / t.file).read_bytes().splitlines(keepends=True)
        for n, r in enumerate(load_rows(path, m, t.table)):
            row_id = hashlib.sha256(stored[n]).hexdigest()
            table_rows.append({"table": t.table, "row_id": row_id, "doc_id": r.doc_id,
                               "data": canon(r.row)})
            places.append({"list": f"table_rows/{t.table}", "id": row_id, "position": n})
            for column, prov in r.prov.items():
                for item, p in enumerate(prov, 1) if isinstance(prov, list) else [(0, prov)]:
                    sources.append({
                        "table": t.table, "row_id": row_id, "column": column, "item": item,
                        "doc_id": p.doc_id, "start": p.start, "end": p.end, "spec_id": p.spec_id,
                        "status": p.status, "null_reason": p.null_reason, "quote": p.quote,
                        "regex_agrees": p.regex_agrees, "checks_failed": canon(p.checks_failed)})
    same(got["table_rows"], table_rows, "table_rows")
    same(got["value_sources"], sources, "value_sources")
    same([p for p in got["positions"] if p["list"] != "unit_links"], places, "positions")


# -- units -----------------------------------------------------------------------------------------

TEXT = {"rule_card": (None, "text"), "concept": ("definition", "text"),
        "table_record": (None, "description"), "procedure": ("when_to_use", "value"),
        "faq": ("answer", "text")}      # the part of the body, and the name in it
LISTS = {"defined_terms": "defined_term", "broader": "broader", "narrower": "narrower"}


def text_of(u) -> str | None:
    part, name = TEXT[u.type]
    at = u.body if part is None else u.body.get(part)
    return at[name] if at and isinstance(at.get(name), str) else None


def rest_of(u) -> dict:
    """The body without what has a column or a row of its own."""
    b = json.loads(canon(u.body))
    for name in ("closure", *LISTS):
        if name in b:
            b[name] = []
    for x in b.get("cross_refs", ()):
        del x["target_unit"], x["resolution"]
    if b.get("pointer"):
        del b["pointer"]["doc_id"], b["pointer"]["tables_id"]
    if text_of(u) is not None:
        part, name = TEXT[u.type]
        del (b if part is None else b[part])[name]
    return b


def links_of(u, docs: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """The rows of the links that the unit's record gives, and of the place of each in the list that
    holds it."""
    links, places, before = [], [], Counter()

    def add(relation, to, place=None, *, ref=None, doc=None, span=(None, None)):
        to_doc, (start, end) = doc or docs[to], span
        # equal links differ by how many came before; the place itself is for the owner only
        what = canon([u.unit_id, relation, ref, to, to_doc, start, end])
        id_ = hashlib.sha256(canon([what, before[what]]).encode()).hexdigest()
        before[what] += 1
        links.append({"link_id": id_, "from_unit": u.unit_id, "from_doc": u.doc_id,
                      "relation": relation, "ref": ref, "to_unit": to, "to_doc": to_doc,
                      "start": start, "end": end})
        if place is not None:
            places.append({"list": "unit_links", "id": id_, "position": place})

    a, b = u.applicability, u.body
    for relation, to in (("supersedes", a.supersedes), ("superseded_by", a.superseded_by)):
        if to:
            add(relation, to)
    for n, c in enumerate(b.get("closure", ())):
        add(f"closure:{c['relation']}", c["unit_id"], n, ref=c["ref"], doc=c["doc_id"],
            span=c["span"])
    for n, x in enumerate(b.get("cross_refs", ())):
        if x["target_unit"]:
            add("cross_ref", x["target_unit"], n)
    for name, relation in LISTS.items():
        for n, to in enumerate(b.get(name, ())):
            add(relation, to, n)
    return links, places


def unit_row(u) -> dict:
    a, g, by, pointer = u.applicability, u.governance, u.lineage, u.body.get("pointer")
    return {
        "unit_id": u.unit_id, "type": u.type, "doc_id": u.doc_id, "title": u.title,
        "canonical_ref": u.canonical_ref, "text": text_of(u), "status": a.status,
        "effective_from": iso(a.effective_from), "effective_to": iso(a.effective_to),
        "chain": a.chain, "jurisdiction": a.jurisdiction, "owner": g.owner,
        "verifier": g.verifier, "authority_tier": g.authority_tier,
        "review_due": iso(g.review_due), "last_verified_at": iso(g.last_verified_at),
        "curated": by.curated_by != [], "version": u.version, "contract": u.contract,
        "text_sha256": u.hashes["text"], "compiler": by.compiler,
        "prompt_version": by.prompt_version, "served_model": by.served_model,
        "pointer_in_doc": None if pointer is None else pointer["doc_id"] == u.doc_id,
        "heading_path": canon(u.heading_path), "rest": canon(rest_of(u))}


def private_row(u) -> dict:
    pointer, refs = u.body.get("pointer"), u.body.get("cross_refs")
    return {
        "unit_id": u.unit_id, "tables_id": u.tables_id,
        "pointer_tables_id": pointer and pointer["tables_id"],
        "meta_sha256": u.hashes["meta"], "cache_key_sha256": u.lineage.cache_key_sha256,
        "curated_by": canon(u.lineage.curated_by), "aids": canon(u.aids.model_dump(mode="json")),
        "resolutions": None if refs is None else canon([x["resolution"] for x in refs])}


@pytest.mark.parametrize("type_", ["rule_card", "table_record"])
def test_a_unit_with_a_value_in_each_field(type_):
    """No build of adr fills all of them, or tells the two tables ids apart, so these are made by
    hand."""
    u = Unit.model_validate(uf.sample_unit(type_).model_dump() | {
        "tables_id": "1" * 64,
        "lineage": {"compiler": "c", "prompt_version": "p", "served_model": "m",
                    "cache_key_sha256": "2" * 64, "curated_by": ["3" * 64]},
        "applicability": {"status": "validated", "effective_from": "2026-01-01",
                          "effective_to": "2026-02-02", "supersedes": None, "superseded_by": None,
                          "chain": "c1", "jurisdiction": "j"},
        "governance": {"owner": "o", "verifier": "v", "authority_tier": 2,
                       "review_due": "2026-03-03", "last_verified_at": "2026-04-04"},
        "aids": {"labels": ["l"]}})
    split = SplitUnit(u.model_dump(mode="json"), lambda to: uf.D1)
    assert (split.unit, split.private) == (unit_row(u), private_row(u))
    pointer = type_ == "table_record"
    assert [k for k, v in split.unit.items() if v is None] == ["pointer_in_doc"] * (not pointer)
    assert (split.private["pointer_tables_id"] is not None) == pointer


def test_links_that_are_equal_have_an_id_each():
    """A card may cite one unit twice. No fixture store has such a card."""
    body, to = uf.rule_body(), uf.sample_unit().unit_id
    ref = body["cross_refs"][0] | {"target_unit": to}
    u = uf.sample_unit(body=body | {"cross_refs": [ref, ref | {"target_unit": None}, ref]})
    split = SplitUnit(u.model_dump(mode="json"), lambda to: uf.D1)
    links, places = links_of(u, {to: uf.D1})
    assert (split.links, split.positions) == (links, places)
    assert [p["position"] for p in places[-2:]] == [0, 2] and len({
        x["link_id"] for x in links}) == len(links)
    assert links[-1] == links[-2] | {"link_id": links[-1]["link_id"]}


@pytest.mark.parametrize("name", STORES)
@compares(*based("units", "unit_sources", "unit_private", "unit_links", "positions"))
def test_units(name, stores, rows):
    path, got = stores(name).path, rows(name)
    for prefix, id_, _ in builds(path):
        found = load_units(path, load_units_manifest(path, id_)) if id_ else []
        docs = {u.unit_id: u.doc_id for u in found}
        want = {t: [] for t in ("units", "unit_sources", "unit_private", "unit_links",
                                "positions")}
        for u in found:
            want["units"].append(unit_row(u))
            want["unit_private"].append(private_row(u))
            want["unit_sources"] += [{
                "unit_id": u.unit_id, "item": n, "doc_id": s.doc_id, "start": s.start,
                "end": s.end, "spec_id": s.spec_id} for n, s in enumerate(u.source_refs)]
            links, places = links_of(u, docs)
            want["unit_links"] += links
            want["positions"] += places
        for table, w in want.items():       # `test_typed_tables` has the other lists
            same([r for r in got[prefix + table] if prefix or table != "positions"
                  or r["list"] == "unit_links"], w, prefix + table)


# -- the graph -------------------------------------------------------------------------------------

def spans(key: dict, evidence) -> list[dict]:
    return [key | {"item": n, "doc_id": e.doc_id, "start": e.start, "end": e.end}
            for n, e in enumerate(evidence)]


@pytest.mark.parametrize("name", STORES)
@compares(*based("nodes", "node_parts", "node_sources", "edges", "edge_sources", "pages",
                 "names"))
def test_graph(name, stores, rows):
    path, got = stores(name).path, rows(name)
    for prefix, _, id_ in builds(path):
        want = {t: [] for t in ("nodes", "node_parts", "node_sources", "edges", "edge_sources",
                                "pages", "names")}
        g = load_graph(path, id_, history=True) if id_ else None
        for i, node in g.nodes.items() if g else ():
            want["nodes"].append({"node_id": i, "kind": node.kind})
            for d, n in g.contributions[i]:
                unit = n.attrs.get("unit_id")
                want["node_parts"].append({
                    "node_id": i, "doc_id": d, "labels": canon(list(n.labels)),
                    "unit_id": unit if isinstance(unit, str) else None,
                    "names_doc": n.attrs.get("doc_id") == d,
                    "rest": canon({k: v for k, v in n.attrs.items()
                                   if not (k == "doc_id" and v == d
                                           or k == "unit_id" and isinstance(v, str))})})
                want["node_sources"] += spans({"node_id": i}, n.evidence)
        for e in g.edges if g else ():
            key = {"edge_id": e.edge_id, "recorded_from": e.recorded_from}
            want["edges"].append(key | {
                "recorded_to": e.recorded_to, "predicate": e.predicate, "src": e.src,
                "dst": e.dst, "valid_from": iso(e.valid_from), "valid_to": iso(e.valid_to),
                "valid_reason": e.valid_reason})
            want["edge_sources"] += spans(key, e.evidence)
        for p in g.pages if g else ():
            want["pages"] += [{
                "page_id": p.page_id, "item": n, "concept_id": p.concept_id, "title": p.title,
                "kind": c.kind, "text": c.text, "doc_id": c.evidence.doc_id,
                "start": c.evidence.start, "end": c.evidence.end, "via": c.via, "cite": c.cite,
                "other": c.other, "keys": canon(list(c.keys))} for n, c in enumerate(p.claims)]
        want["names"] = [{"name": k, "node_ids": canon(list(v))}
                         for k, v in (g.lexicon.items() if g else ())]
        for table, w in want.items():
            same(got[prefix + table], w, prefix + table)


# -- what only the owner reads ---------------------------------------------------------------------

@pytest.mark.parametrize("name", STORES)
@compares("duplicates")
def test_duplicates(name, stores, rows):
    want = []
    for file in (stores(name).path / "dedup").glob("*/*.json"):
        for c in DedupOverlay.model_validate_json(file.read_bytes()).clusters:
            for n, chunk in enumerate(c.members):
                want.append({
                    "overlay": file.stem, "chunk_id": chunk, "cluster_id": c.cluster_id,
                    "kind": c.kind, "min_jaccard": c.min_jaccard,
                    "edges": canon([[c.members[i], x] for i, j, x in c.edges if j == n])})
    same(rows(name)["duplicates"], want, "duplicates")


@pytest.mark.parametrize("name", STORES)
@compares("proposals", "decision_log", "gaps")
def test_decisions_and_gaps(name, stores, rows):
    path, got = stores(name).path, rows(name)
    sets = {f.stem: {proposal_id(p) for p in load_set(path, f.stem).proposals}
            for f in (path / "curation" / "sets").glob("*.json")}
    now = read_state(path)[0].curation
    same(got["proposals"], [{
        "proposal_id": e.pid, "kind": e.proposal.kind, "target": canon(e.proposal.target),
        "change": canon(e.proposal.change),
        "evidence": canon([s.model_dump(mode="json") for s in e.proposal.evidence]),
        "answers": e.proposal.answers, "proposer": e.proposal.proposer, "via": e.proposal.via,
        "proposed_at": e.proposal.proposed_at, "reason": e.proposal.reason,
        "in_force": now is not None and e.pid in sets[now],
        "decision_sets": canon(sorted(i for i, held in sets.items() if e.pid in held))}
        for e in all_entries(path)], "proposals")
    same(got["decision_log"], [{
        "line": n, "proposal_id": d.proposal_id, "action": d.action, "steward": d.steward,
        "note": d.note, "decided_at": d.decided_at, "self_approved": d.self_approved}
        for n, d in enumerate(read_log(path), 1)], "decision_log")
    file = path / "curation" / "gaps.jsonl"
    gaps = [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []
    same(got["gaps"], [{
        "line": n, "kind": g["kind"], "at": g["at"],
        "rest": canon({k: v for k, v in g.items() if k not in ("kind", "at")})}
        for n, g in enumerate(gaps, 1)], "gaps")


# -- the export itself -----------------------------------------------------------------------------

@pytest.mark.parametrize("name, corpus", [
    ("gov", "gov"), ("gov_plain", "gov"), ("research", "research"), ("bench", "bench"),
    ("folder", None), ("awkward", "gov")])
@compares("export", "identity")
def test_export_and_identity(name, corpus, stores, rows):
    path, got = stores(name).path, rows(name)
    same(got["export"], [{
        "format_version": "1.0", "scope": "full", "corpus": corpus,
        "acl_synced_at": "2026-11-16T12:00:00Z", "access_enforced": False, "complete": False}],
        "export")
    snapshot = head(path, ".")
    dates = path / "applicability" / snapshot
    derived = file_id(dates / "envelope-1.json") if dates.exists() else None
    curated = [file_id(f) for f in dates.glob("curated-*.json")]
    base = path / "curation" / "base.json"
    before = json.loads(base.read_text()) if base.exists() else None
    one, = got["identity"]
    settings = path / "index" / "active.json"
    active = json.loads(settings.read_text()) if settings.exists() else None
    counts = json.loads(one["tables"])
    same([one], [{
        "tables": canon(counts), "exchange_id": hashlib.sha256(canon(counts).encode()).hexdigest(),
        "snapshot": snapshot, "acl_snapshot": head(path, "acl"),
        "applicability": curated[0] if curated else derived,
        "duplicates": canon([file_id(f) for f in sorted((path / "dedup").glob("*/*.json"))]),
        "tables_id": head(path, "tables"), "units_id": head(path, "units"),
        "graph_id": head(path, "graph"), "curation": head(path, "curation"),
        "decision_sets": canon(sorted(f.stem for f in (path / "curation").glob("sets/*.json"))),
        "base_applicability": derived if before else None,
        "base_units_id": before and before["units"], "base_graph_id": before and before["graph"],
        "search_settings": active and canon({k: v for k, v in active.items() if k != "path"})}],
        "identity")
    assert {t: c["rows"] for t, c in counts.items()} == {
        t: len(rs) for t, rs in got.items() if rs}


# what other tables carry, what can be built again, and what is of one machine: logs and locks
NOT_A_FILE = re.compile(
    r"(blobs|text|docs|index|units-index|log)/.*|(tables|units)/.*\.jsonl|acl/sync\.jsonl|(.*/)?lock"
    r"|.*\.lock|curation/(proposals|sets)/.*|curation/(decisions|gaps)\.jsonl"
    r"|graph/builds/[^/]*/(?!manifest\.json).*")
IN_PART = re.compile(
    r"acl/snapshots/.*|dedup/.*|applicability/[^/]*/(envelope-1|curated-[^.]*)\.json")


@pytest.mark.parametrize("name", STORES)
@compares("store_files")
def test_store_files(name, stores, rows):
    """Every file of the store that is of no other kind: a new kind is not left out in silence."""
    m = stores(name)
    want = [{"path": "access/directory.json", "bytes": m.access.directory},
            {"path": "access/policy.json", "bytes": m.access.policy}]
    id_ = head(m.path, "tables")
    tables = {f"tables-{id_[:16]}.json", *(t.file.replace(".jsonl", ".report.json") for t in
                                           load_manifest(m.path, id_).tables)} if id_ else set()
    for file, data in fx.files_under(m.path).items():
        if NOT_A_FILE.fullmatch(file) or (      # an older build of the tables, which nothing uses
                re.match("tables/.*/", file) and file.rpartition("/")[2] not in tables):
            continue
        if IN_PART.fullmatch(file):
            whole = {k: v for k, v in json.loads(data).items() if k not in ("records", "clusters")}
            for part in ("docs", "directory") if file.startswith("acl/") else ():
                whole[part] = {k: v for k, v in whole[part].items() if not v}
            file, data = f"{file}#header", (canon(whole) + "\n").encode()
        want.append({"path": file, "bytes": data})
    same(rows(name)["store_files"], want, "store_files")


# -- the fixtures ----------------------------------------------------------------------------------

# alike in every unit that adr builds; `test_a_unit_with_a_value_in_each_field` tells them apart
ALIKE = {("units", "verifier", "served_model"),
         ("unit_private", "tables_id", "pointer_tables_id")}


def test_the_fixtures_tell_the_columns_of_a_table_apart(rows):
    """Else the tests above could pass with two columns swapped: each two of one type differ in some
    row, and a yes or no column has both."""
    every = {t: [r for name in STORES for r in rows(name)[t]] for t in TABLES}
    assert [t for t in TABLES if not every[t]] == []
    odd = []
    for t in TABLES.values():
        if t.name in {"export", "identity", *(BASE + b for b in BASED)}:
            continue        # one row, compared as a whole above; the code of the main table
        for a, b in combinations(t.columns, 2):
            if a.type == b.type and (t.name, a.name, b.name) not in ALIKE:
                odd += [(t.name, a.name, b.name)] * all(r[a.name] == r[b.name]
                                                        for r in every[t.name])
        for c in t.columns:
            if c.type == "bool":
                odd += [(t.name, c.name)] * (not {True, False} <= {r[c.name]
                                                                   for r in every[t.name]})
    assert odd == []
