"""What one user's view of a store holds, and when an export is refused (Phase 6B spec §7).

The rules are applied here a second time, to the rows of the full export (`filtered`), so nothing
of `scope.py` is trusted. A hidden document is as one that does not exist: what is changed in one
changes no row of a view, and a refusal does not say that there is one."""

import hashlib
import json
import re
import shutil
from collections import defaultdict
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest

from adr_store import acl
from adr_store.curation import state as st
from adr_store.curation import transform as tr
from adr_store.exchange import codec
from adr_store.exchange import rows as rows_module
from adr_store.exchange import scope as scope_module
from adr_store.exchange.model import TABLES, ExchangeError, canon, exchange_id, row_digest
from adr_store.exchange.rows import AccessFiles, full_rows
from adr_store.exchange.scope import Scope, access_files, scoped
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.overlay import _set_graph_head, write_graph
from adr_store.records import canonical_json
from adr_store.store import Store
from adr_store.tables.build import build_tables
from adr_store.tables.gate import gate
from tests.exchange import fixtures as fx
from tests.exchange.test_rows import _split_chain
from tests.store import curation_fixtures as cx
from tests.store import graph_fixtures as gf
from tests.store import test_curation_transform as tt
from tests.store import units_fixtures as uf
from tests.store.tables_fixtures import MANIFEST_BYTES, T0, fr_doc

stores, copied = fx.stores, fx.copied
USERS = sorted(json.loads(fx.DIRECTORY.read_bytes())["users"])
VIEW = {"export", "documents", "elements", "validity", "access", "table_rows", "value_sources",
        "units", "unit_sources", "unit_links", "nodes", "node_parts", "node_sources", "edges",
        "edge_sources", "identity"}
Rows = dict[str, list[dict]]


def now():
    return T0 + timedelta(minutes=1)


def view_rows(path: Path, user: str) -> Rows:
    got = scoped(path, Scope(user), None, needs_fresh=True, clock=now)
    return {t: list(r()) for t, r in got.rows.items()}


def visible_docs(full: Rows, user: str) -> set[str]:
    mine = {r["principal"] for r in full["members"] if r["user"] == user}
    return {r["doc_id"] for r in full["access"] if r["principal"] in mine}


def filtered(full: Rows, user: str) -> Rows:
    """The full rows that the rules let this user see, in their order."""
    mine = {r["principal"] for r in full["members"] if r["user"] == user}
    docs = visible_docs(full, user)
    nodes = {r["node_id"] for r in full["node_parts"] if r["doc_id"] in docs}
    of_edge = defaultdict(set)
    for r in full["edge_sources"]:
        of_edge[r["edge_id"], r["recorded_from"]].add(r["doc_id"])
    edges = {k for r in full["edges"] if of_edge[k := (r["edge_id"], r["recorded_from"])] <= docs
             and {r["src"], r["dst"]} <= nodes}
    keep: dict[str, Callable[[dict], bool]] = {
        "all": lambda r: True,
        "doc": lambda r: r["doc_id"] in docs,
        "docs": lambda r: {r["from_doc"], r["to_doc"]} <= docs,
        "held": lambda r: r["doc_id"] in docs and r["principal"] in mine,
        "node": lambda r: r["node_id"] in nodes,
        "edge": lambda r: (r["edge_id"], r["recorded_from"]) in edges}
    out = {t: [r for r in full[t] if keep[TABLES[t].rule](r)] for t in TABLES
           if TABLES[t].rule != "owner"}
    out["export"] = [r | {"scope": "view"} for r in out["export"]]
    one = dict.fromkeys(c.name for c in TABLES["identity"].columns)
    id_ = exchange_id({t: [row_digest(TABLES[t], r) for r in rs]
                       for t, rs in (out | {"identity": [one]}).items()})
    return out | {"identity": [one | {"exchange_id": id_}]}


@pytest.fixture(scope="module")
def full(stores):
    made = {}

    def of(name: str) -> Rows:
        if name not in made:
            m = stores(name)
            made[name] = {t: list(r()) for t, r in full_rows(m.path, m.access).items()}
        return made[name]
    return of


@pytest.fixture(scope="module")
def view(stores):
    made = {}

    def of(name: str, user: str) -> Rows:
        if (name, user) not in made:
            made[name, user] = view_rows(stores(name).path, user)
        return made[name, user]
    return of


# -- what a view holds -----------------------------------------------------------------------------

@pytest.mark.parametrize("user", USERS)
def test_a_view_equals_a_plain_filter_of_the_full_rows(user, full, view):
    assert view("gov", user) == filtered(full("gov"), user)


@pytest.mark.parametrize("name", [n for n in fx.STORES if n != "gov"])
def test_a_view_of_each_other_store_equals_a_plain_filter(name, full, view):
    for user in ("user:acme-0", "user:globex-4", "user:outsider", "user:auditor"):
        assert view(name, user) == filtered(full(name), user), user


def test_the_users_of_the_fixture_see_different_documents(full):
    """Else the tests of this file would hold for a view that shows everything, or nothing."""
    seen = {u: len(visible_docs(full("gov"), u)) for u in USERS}
    every = len(full("gov")["documents"])
    assert seen["user:outsider"] == 0 < seen["user:globex-0"] < seen["user:acme-1"] < every
    assert seen["user:auditor"] == every - 1        # one document is readable by nobody


def _bytes(rows: Rows) -> str:
    """All rows as one text; the bytes of a document too."""
    return "\n".join(v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
                     for rs in rows.values() for r in rs for v in r.values() if v is not None)


def _names(rs: Rows) -> set[str]:
    """What the rows call things: addresses, titles, references and labels."""
    out = {r[c] for t, c in (("documents", "uri"), ("elements", "title"), ("units", "title"),
                             ("units", "canonical_ref")) for r in rs[t]}
    return {x for x in out | {x for r in rs["node_parts"] for x in json.loads(r["labels"])} if x}


def _ids(rs: Rows) -> set[str]:
    return {r[c] for t, c in (("units", "unit_id"), ("elements", "element_id"),
                              ("nodes", "node_id"), ("edges", "edge_id"), ("unit_links", "link_id"),
                              ("table_rows", "row_id")) for r in rs[t]}


# The names that the builders put together, each from parts that the document must say itself.
DERIVED = [re.compile(x) for x in (
    r"(\d+ CFR) (?:part )?(\d+(?:\.\w+)?)(?:\(\w+\))*",      # a section, and a paragraph of it
    r"concept:\d+ CFR (?:part )?(\d+(?:\.\w+)?):(.+)",         # a term, where it is defined
    r"concept:IRM ([\d.]+):(.+)",
    r"IRM ([\d.]+)(?: table \d+)?(?: (.+))?",                    # a section with its heading
    r"(.+) step s\d+",                                         # a step of a procedure
    r"(?:drawbridge|fr)_[a-z_]+ ([\d.-]+)(?: ([\d-]+))?",         # a card of a typed table's rows
    r'tables:(?:drawbridge|fr)_[a-z_]+:\{"(?:section|id)":"([^"]+)"(?:,"version":"([^"]+)")?\}')]


def _plain(text: str) -> str:
    return " ".join(text.casefold().split())


def _says(own: str, name: str) -> bool:
    """Whether what documents say (`own`, as `_plain` gives it) has the name, or all its parts."""
    if _plain(name) in own:
        return True
    return any(all(_says(own, part) for part in m.groups() if part)
               for form in DERIVED if (m := form.fullmatch(name)))


def _hidden_names(path: Path, every: Rows, docs: set[str]) -> set[str]:
    """The names in the store that none of `docs` says. What they say is read from their files, so
    a name is not taken for theirs because an export has it in a row of theirs. Their bytes count
    too: the headings of the IRM are in its HTML only."""
    store, own, names = Store.open(path), [], _names(every)
    for d in store.doc_ids():
        names |= {store.source(d).uri} | {e.title for e in store.elements(d) if e.title}
        if d in docs:
            record = json.loads((path / "docs" / d[:2] / f"{d}.json").read_bytes())
            raw = (path / "blobs" / d[:2] / d).read_bytes().decode("utf-8")
            own += [store.text(d), canon(record), raw]
    said = _plain("\n".join(own))
    return {n for n in names if not _says(said, n)}


@pytest.mark.parametrize("user", USERS)
def test_a_view_names_no_hidden_document_principal_title_or_label(user, stores, full, view):
    every, got = full("gov"), view("gov", user)
    text, docs = _bytes(got), visible_docs(every, user)
    hidden = {r["doc_id"] for r in every["documents"]} - docs
    assert hidden
    assert not [d for d in hidden if d[:16] in text]
    mine = {r["principal"] for r in every["members"] if r["user"] == user}
    others = {r["principal"] for t in ("members", "access") for r in every[t]} - mine
    assert others and not [p for p in others if p in text]
    names = _hidden_names(stores("gov").path, every, docs)
    assert names or user == "user:auditor"
    assert not [n for n in names if n in text]
    # an id says nothing of itself: hidden is one that no row of the user's has for its key
    ids = _ids(every) - _ids(filtered(every, user))
    assert ids and not [i for i in ids if i in text]


PLACES = [("node_parts", "labels"), ("elements", "title"), ("units", "title"),
          ("units", "canonical_ref"), ("table_rows", "data")]


@pytest.mark.parametrize("table, column", PLACES)
def test_a_hidden_title_in_a_visible_row_is_found(table, column, stores, full):
    """The test above on an exporter that puts one there: in the full rows and in the view."""
    every = full("gov")
    docs = visible_docs(every, "user:acme-0")
    title = next(r["title"] for r in every["elements"]
                 if r["doc_id"] not in docs and r["title"]
                 and r["title"] in _hidden_names(stores("gov").path, every, docs))
    bad = [r | {column: canon([title]) if column == "labels" else canon({"title": title})
                if column == "data" else title} if r["doc_id"] in docs else r
           for r in every[table]]
    every = every | {table: bad}
    assert title in _hidden_names(stores("gov").path, every, docs)
    assert title in _bytes(filtered(every, "user:acme-0"))


def test_a_view_has_no_owner_table_and_no_whole_store_id(full, view):
    every = full("gov")
    one = every["identity"][0]
    ids = {i for c, v in one.items() if c not in ("tables", "search_settings") and v
           for i in re.findall("[0-9a-f]{64}", v)}
    ids |= {t["sha256"] for t in json.loads(one["tables"]).values()}
    for r in every["unit_private"]:
        ids |= {r[c] for c in ("tables_id", "pointer_tables_id", "meta_sha256",
                               "cache_key_sha256") if r[c]}
    proposals = {r["proposal_id"] for r in every["proposals"]}
    assert len(ids) > 50 and proposals
    ids |= proposals
    repaired = {r["doc_id"] for r in every["validity_private"]}
    assert any(repaired & visible_docs(every, u) for u in USERS)
    for user in USERS:
        got = view("gov", user)
        assert got.keys() == VIEW
        (identity,), text = got["identity"], _bytes(got)
        assert {c for c, v in identity.items() if v is not None} == {"exchange_id"}
        assert not [i for i in ids if i in text or i[:16] in text]
        assert [r["scope"] for r in got["export"]] == ["view"]


def test_an_edge_needs_all_its_documents_and_a_node_one(full, view):
    """Said on rows picked for it, so that `filtered` is not the only one to say it."""
    every, got = full("gov"), view("gov", "user:acme-0")
    docs = visible_docs(every, "user:acme-0")
    of_edge, of_node = defaultdict(set), defaultdict(set)
    for r in every["edge_sources"]:
        of_edge[r["edge_id"]].add(r["doc_id"])
    for r in every["node_parts"]:
        of_node[r["node_id"]].add(r["doc_id"])
    edges, nodes = ({r[k] for r in got[t]} for t, k in (("edges", "edge_id"), ("nodes", "node_id")))
    both = {e for e, ds in of_edge.items() if ds & docs and ds - docs}
    across = {e for e, ds in of_edge.items() if len(ds) > 1 and ds <= docs}
    shared = {n for n, ds in of_node.items() if ds & docs and ds - docs}
    assert across and across <= edges
    assert not both & edges
    assert shared and shared <= nodes
    assert {r["doc_id"] for r in got["node_parts"] if r["node_id"] in shared} <= docs
    assert not {n for n, ds in of_node.items() if not ds & docs} & nodes


def test_an_edge_between_two_documents_is_for_who_sees_both(tmp_path):
    """Two near-equal documents. A user who sees one of them must not learn that it has a copy."""
    path = made(tmp_path / "s", **CHANGES["it is nearly the same"])
    every = {t: list(r()) for t, r in full_rows(path, None).items()}
    ends = {r["doc_id"] for r in every["documents"] if r["uri"].startswith("file://")}
    of_edge = defaultdict(set)
    for r in every["edge_sources"]:
        of_edge[r["edge_id"]].add(r["doc_id"])
    pair = {e for e, ds in of_edge.items() if ds == ends}
    assert pair
    for user, sees in (("user:acme-0", False), ("user:acme-1", True), ("user:outsider", False)):
        assert bool(pair & {r["edge_id"] for r in view_rows(path, user)["edges"]}) is sees


def test_a_view_of_a_user_who_sees_nothing_is_empty(view):
    """As the tools answer: with nothing found, not with a refusal."""
    got = view("gov", "user:outsider")
    assert {t for t, rs in got.items() if rs} == {"export", "identity"}


# -- hidden documents, changed ---------------------------------------------------------------------

NOTE = (b"# Bridge notes\n\nThe operator keeps a log of every opening of the draw.\n\n## Winter\n\n"
        + b"".join(b"Ice at pier %d is reported to office %d before noon on each day. " % (k, k * 7)
                   for k in range(20)) + b"\n")
SHARED = gf.md_doc(NOTE, "file://shared/notes.md")
DOCS = [gf.ecfr_117_graph_doc(gf.ECFR_OLD), gf.ecfr_117_graph_doc(gf.ECFR_NEW), uf.irm_doc(),
        *gf.GRAPH_FR_DOCS, SHARED]
RULES = [{"match": {"uri_prefix": "file://shared/"}, "access": ["tenant:acme"]},
         {"match": {"uri_prefix": gf.FR_URI + "2025-2001"}, "access": ["group:acme/1"]},
         {"match": {"uri_prefix": "file://notes/"}, "access": ["group:acme/1"]}, *fx.RULES]
FR1, FR2 = gf.GRAPH_FR_DOCS[0], gf.GRAPH_FR_DOCS[1]


def _build(path: Path, parent: str | None) -> str:
    """Tables, index, near-duplicates, units and graph of the store as it is now."""
    assert gate(path, build_tables(path, "gov").tables_id, [], 0).promoted
    gf._index_and_dedup(path)
    uf.promote_units(path, "gov")
    graph, _ = write_graph(path, build_graph(graph_inputs(path)), parent)
    _set_graph_head(path, graph)
    return graph


def made(path: Path, docs, *, before=(), repair=None) -> Path:
    """A store of `docs`. With `before` it held each of those sets of documents first, and all was
    built each time; with `repair` the proposals that it gives are in force."""
    graph = None
    for ds in (*before, docs):
        for part in ("tables", "units"):        # a first promotion asks for no cases
            (path / part / "HEAD").unlink(missing_ok=True)
        store = uf.make_units_store(path, ds)
        graph = _build(path, graph)
    if repair is not None:
        base = (path / "units" / "HEAD").read_text().strip()
        set_ = tt.set_(*repair(store, tt.base_units(store)))
        cx.decided(path, set_, "approve")
        units, _ = tr.write_curated_units(path, base, set_)
        curated, _ = write_graph(path, build_graph(graph_inputs(path, units_id=units)), graph)
        st.move(path, st.Ids(st.write_set(path, set_), units, curated),
                st.Base(store.snapshot_id, base, graph))
    fx._sync(path, RULES)
    return path


def fr(number: str, title: str, docket: str, agency: str = "Coast Guard", **kw):
    return fr_doc(number, title=title, dockets=(f"Docket No. {docket}",),
                  agencies=[gf.DHS, gf.COAST_GUARD | {"name": agency}], **kw)


def irm(old: bytes, new: bytes):
    raw = uf.IRM_HTML.replace(old, new)
    assert raw != uf.IRM_HTML
    return gf._doc(raw, "html", uf.IRM_VERSION, uf.IRM_URI)


def of_irm(store: Store, units) -> list:
    """A repair of three kinds on the IRM chapter, which changes its dates, units and graph."""
    procedure, *_ = found = sorted((u for u in units if u.type == "procedure"),
                                   key=lambda u: u.unit_id)
    quote = store.text(procedure.doc_id)[procedure.source_refs[0].start:][:40]
    return [tt.retires(found[-1]), tt.reviews(procedure),
            tt.ends(store, procedure.doc_id, "2027-02-01", quote)]


TITLE = "Drawbridge Operation Regulation; Smith River, NC"
# what changes, and who sees nothing of it
CHANGES = {
    "other text": dict(docs=[fr("2025-20002", "Safety Zone; Another Harbor, MA", "USCG-2025-0999")
                             if d is FR2 else d for d in DOCS]),
    "one more": dict(docs=[*DOCS, fr("2025-20011", "Safety Zone; Far Bay, ME", "USCG-2025-0777")]),
    "one fewer": dict(docs=[d for d in DOCS if d is not FR2]),
    "it shares nodes": dict(docs=[*DOCS, fr(
        "2025-20012", "Drawbridge Operation Regulation; SMITH RIVER, NC", "USCG-2025-0101",
        agency="COAST GUARD")]),
    "it is nearly the same": dict(docs=[*DOCS, gf.md_doc(
        NOTE.replace(b"# Bridge", b"# Other").replace(b"pier 7", b"the pier"),
        "file://notes/copy.md")]),
    "another chapter": dict(docs=[irm(b"refund", b"payment") if d is DOCS[2] else d for d in DOCS]),
    "no chapter": dict(docs=[d for d in DOCS if d is not DOCS[2]]),
    "a repair": dict(docs=DOCS, repair=of_irm),
    "it was another before": dict(docs=DOCS, before=[
        [d for d in DOCS if d is not FR2],
        [fr("2025-20002", "Safety Zone; Another Harbor, MA", "USCG-2025-0999")
         if d is FR2 else d for d in DOCS]]),
}


@pytest.fixture(scope="module")
def unchanged(tmp_path_factory):
    path = made(tmp_path_factory.mktemp("scope") / "s", DOCS)
    return path, {t: list(r()) for t, r in full_rows(path, None).items()}


@pytest.mark.parametrize("change", CHANGES)
def test_hidden_documents_changed_and_rebuilt_leave_the_view_the_same(change, unchanged, tmp_path):
    """For each user who sees none of the documents that differ: the same rows in the same order,
    and so the same `exchange_id`. For somebody who sees one, the view is another."""
    path, before = unchanged
    other = made(tmp_path / "s", **CHANGES[change])
    after = {t: list(r()) for t, r in full_rows(other, None).items()}
    here, there = ({r["doc_id"] for r in rs["documents"]} for rs in (before, after))
    differ = here ^ there
    if change == "a repair":
        assert not differ and after["proposals"]
        differ = {DOCS[2][0].doc_id}
    if change == "it was another before":
        assert not differ and {e["recorded_from"] for e in after["edges"]} == {1, 2, 3}
        differ = {FR2[0].doc_id}
    blind = [u for u in USERS if not differ & (visible_docs(before, u) | visible_docs(after, u))]
    assert "user:acme-0" in blind       # who sees most of the others
    for user in blind:
        a, b = view_rows(path, user), view_rows(other, user)
        for t in VIEW:
            assert a[t] == b[t], (user, t)
    assert any(view_rows(path, u) != view_rows(other, u) for u in USERS if u not in blind)


def test_the_changes_are_what_they_are_called(tmp_path):
    """The hidden document does share nodes with a visible one, or does have a passage like it."""
    rs = {t: list(r()) for t, r in full_rows(
        made(tmp_path / "s", **CHANGES["it shares nodes"]), None).items()}
    new, = {r["doc_id"] for r in rs["documents"]} - {d.doc_id for d, _ in DOCS}
    seen = visible_docs(rs, "user:acme-0")
    assert new not in seen
    parts = defaultdict(set)
    for r in rs["node_parts"]:
        parts[r["node_id"]].add(r["doc_id"])
    shared = {n.split(":")[0] for n, ds in parts.items() if new in ds and ds & seen}
    assert shared >= {"agency", "docket", "waterway"}


EARLY = [d for d in DOCS if d is not SHARED]


@pytest.fixture(scope="module")
def built_again(tmp_path_factory):
    """Two stores of the same documents, whose last build adds a visible document. In the second
    there was one build more before it, for a hidden document."""
    path = tmp_path_factory.mktemp("again")
    hidden = [d for d in EARLY if d is not FR2]
    return [view_rows(made(path / n, DOCS, before=before), "user:acme-0")
            for n, before in (("a", [EARLY]), ("b", [EARLY, hidden, EARLY]))]


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="a user can notice from the build numbers of an edge that the "
                   "graph was built in between, as the graph tools show the same numbers")
def test_a_build_for_a_hidden_document_leaves_the_view_the_same(built_again):
    a, b = built_again
    assert a == b


def test_a_build_for_a_hidden_document_shows_in_the_build_numbers_only(built_again):
    """What is known of it, and no more."""
    a, b = built_again

    def without(rows: Rows) -> Rows:
        return {t: [{c: v for c, v in r.items() if not c.startswith("recorded_")} for r in rs]
                for t, rs in rows.items() if t != "identity"}
    assert without(a) == without(b)
    assert {e["recorded_to"] for rs in (a, b) for e in rs["edges"]} == {None}
    assert {e["recorded_from"] for e in a["edges"]} == {1, 2}
    assert {e["recorded_from"] for e in b["edges"]} == {1, 4}


def _research(path: Path, *builds) -> Path:
    """The papers store, all of it for tenant acme, built once for each of `builds`: the documents
    beside it at that time, which are for tenant globex."""
    graph = None
    for more in builds:
        for part in ("tables", "units"):
            (path / part / "HEAD").unlink(missing_ok=True)
        store = uf.make_units_store(path, [*gf.RESEARCH_DOCS, *more])
        assert gate(path, build_tables(path, "research").tables_id, [], 0).promoted
        gf._index_and_dedup(path)
        uf.promote_units(path, "research")
        graph, _ = write_graph(path, build_graph(graph_inputs(path)), graph)
        _set_graph_head(path, graph)
    ours = {d.doc_id for d, _ in gf.RESEARCH_DOCS}
    _change_list(fx.Made(path, fx._sync(path)), docs={
        d: ["tenant:acme" if d in ours else "tenant:globex"] for d in store.doc_ids()})
    return path


def catalogue(rows: list[bytes]):
    """Another papers manifest, as an older state of the first. Its id comes before that of the
    first, which decides whose row is kept where two have one key."""
    head = MANIFEST_BYTES.split(b"\n")[0]
    raw = next(raw for k in range(1000) if hashlib.sha256(raw := b"\n".join(
        [head, *rows, b"n,,,,Last %d,,,,,,,,,,," % k, b""])).hexdigest() < gf.DOC_MANIFEST)
    return gf._doc(raw, "csv", "sha256:other", "file://papers/manifest.csv")


SHARED_KEY = ("a user can miss rows of a catalogue they may read when a hidden one has the same "
              "keys, as the table tools miss them too")
CITED = ("a user can miss a citation from a catalogue they may read when a hidden one lists the "
         "paper too, as the graph tools leave it out too")
SAME_ROWS = MANIFEST_BYTES.rstrip(b"\n").split(b"\n")[1:]
OTHER_PAPERS = [b"n,,,,Paper %d,,,,,,,,,,," % k for k in range(20)]
ONE_PAPER = [*OTHER_PAPERS, b"n,,,,A Survey of Things,,,,,,2501.00001,,,,,"]


@pytest.mark.parametrize("rows", [
    pytest.param(OTHER_PAPERS, id="other papers"),
    pytest.param(SAME_ROWS, id="the same rows", marks=pytest.mark.xfail(
        strict=True, raises=AssertionError, reason=SHARED_KEY)),
    pytest.param(ONE_PAPER, id="a paper of the visible one", marks=pytest.mark.xfail(
        strict=True, raises=AssertionError, reason=CITED))])
def test_a_hidden_catalogue_beside_a_visible_one_leaves_the_view_the_same(rows, tmp_path):
    a, b = _research(tmp_path / "a", []), _research(tmp_path / "b", [catalogue(rows)])
    assert view_rows(a, "user:acme-0") == view_rows(b, "user:acme-0")


@pytest.mark.parametrize("rows, gone", [(SAME_ROWS, {"papers", "paper_authors"}),
                                        (ONE_PAPER, {"cites_paper"})])
def test_a_hidden_catalogue_takes_rows_away_and_shows_nothing_of_itself(rows, gone, tmp_path):
    """What is known of it, and no more."""
    a, b = (view_rows(p, "user:acme-0") for p in (
        _research(tmp_path / "a", []), _research(tmp_path / "b", [catalogue(rows)])))
    lost = {t: [r for r in a[t] if r not in b[t]] for t in VIEW - {"identity"}}
    assert not [r for t in lost for r in b[t] if r not in a[t]]
    if gone == {"cites_paper"}:
        assert {t for t, rs in lost.items() if rs} == {"edges", "edge_sources"}
        assert {r["predicate"] for r in lost["edges"]} == gone
    else:
        assert {r["table"] for r in lost["table_rows"]} == gone
        # and what is made of these rows
        assert {t for t, rs in lost.items() if rs} == {
            "table_rows", "value_sources", "units", "unit_sources", "nodes", "node_parts",
            "node_sources", "edges", "edge_sources"}


@pytest.fixture(scope="module")
def came_and_went(tmp_path_factory):
    """Two stores of the same documents. In the second a hidden catalogue that lists a paper of the
    visible one was there for one build, and is gone."""
    path = tmp_path_factory.mktemp("went")
    return [view_rows(_research(path / n, *builds), "user:acme-0") for n, builds in (
        ("a", [[]]), ("b", [[], [catalogue(ONE_PAPER)], []]))]


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="a user can notice that a citation they see was withdrawn and came back "
                   "while a hidden catalogue listed the paper, as the graph tools show in the "
                   "history too")
def test_a_hidden_catalogue_that_came_and_went_leaves_the_view_the_same(came_and_went):
    a, b = came_and_went
    assert a == b


def test_a_hidden_catalogue_that_came_and_went_shows_in_one_citation_only(came_and_went):
    """What is known of it, and no more: the same citation twice, up to that build and after it."""
    a, b = came_and_went
    assert {t for t in VIEW - {"identity"} if a[t] != b[t]} == {"edges", "edge_sources"}
    new = {t: [r for r in b[t] if r not in a[t]] for t in ("edges", "edge_sources")}
    (old,), (ended, again) = [r for r in a["edges"] if r not in b["edges"]], sorted(
        new["edges"], key=lambda r: r["recorded_from"])
    assert old["predicate"] == "cites_paper" and old["recorded_to"] is None
    assert ended == old | {"recorded_to": 2} and again == old | {"recorded_from": 3}
    assert new["edge_sources"] == [r | {"recorded_from": 3} for r in a["edge_sources"]
                                   if r["edge_id"] == old["edge_id"]]
    assert len(b["edges"]) == len(a["edges"]) + 1
    assert [r for r in a["edge_sources"] if r not in b["edge_sources"]] == []


# -- refusals --------------------------------------------------------------------------------------

def _change_list(m: fx.Made, **changes) -> None:
    """Put another access list in use, whole and with its own id."""
    _, access = acl.read_head(m.path)
    access = access.model_copy(update=changes)
    data = canonical_json(access.model_copy(update={"entries_sha256": acl.entries_sha256(
        access.directory, access.docs, access.tools)}))
    id_ = hashlib.sha256(data).hexdigest()
    (m.path / "acl" / "snapshots" / f"{id_}.json").write_bytes(data)
    (m.path / "acl" / "HEAD").write_text(id_ + "\n")


def _snapshot_file(m: fx.Made) -> Path:
    return m.path / "acl" / "snapshots" / f"{acl.read_head(m.path)[0]}.json"


def _move_on(m: fx.Made) -> None:
    s = Store.open(m.path)
    s.commit({"other.md": s.doc_ids()[0]})


# what is done to the store, and the words of the refusal
FAULTS = {
    "missing": (lambda m: (m.path / "acl" / "HEAD").unlink(), "missing or damaged"),
    "damaged": (lambda m: _snapshot_file(m).write_bytes(b"{}"), "missing or damaged"),
    "stale": (lambda m: None, "older than"),
    "unknown user": (lambda m: None, "user:nobody is not in"),
    "other snapshot": (_move_on, "is for content snapshot")}


@pytest.mark.parametrize("fault", FAULTS)
def test_a_view_is_refused(fault, copied):
    m = copied("folder")
    spoil, words = FAULTS[fault]
    spoil(m)
    user = "user:nobody" if fault == "unknown user" else "user:acme-0"
    late = T0 + timedelta(hours=2) if fault == "stale" else now()
    for fresh in (True, False):         # a view is refused whatever the caller asks
        with pytest.raises(ExchangeError, match=words):
            scoped(m.path, Scope(user), None, needs_fresh=fresh, clock=lambda: late)


def test_a_name_that_is_no_user_is_refused(stores):
    """An empty name must not be taken for no name, which asks for everything."""
    m = stores("folder")
    for name in ("", "acme-0", "group:acme/0", "public", "user:acme-0 "):
        with pytest.raises(ExchangeError, match="is not a user principal"):
            scoped(m.path, Scope(name), None, needs_fresh=True, clock=now)


def test_a_view_takes_no_access_files(stores):
    m = stores("folder")
    with pytest.raises(ExchangeError, match="full export"):
        scoped(m.path, Scope("user:auditor"), m.access, needs_fresh=True, clock=now)


def read(path: Path, user: str) -> Rows | str:
    """The view, or the words with which it is refused."""
    try:
        return view_rows(path, user)
    except ExchangeError as e:
        return str(e)


def _spoil(path: Path, *names: str) -> None:
    for n in names:
        (path / n).write_bytes(b"spoiled")


def test_damage_of_a_hidden_document_is_refused_in_the_words_for_a_visible_one(stores, copied):
    """The record of each document is read for the versions of its source, as by the tools."""
    words = set()
    for doc in (gf.DOC_FR1, DOCS[2][0].doc_id):     # acme-0 sees the first
        m = copied("gov_plain")
        _spoil(m.path, f"docs/{doc[:2]}/{doc}.json")
        words.add(read(m.path, "user:acme-0"))
        _remove(m.path)
    m = copied("gov_plain")
    _split_chain(m)
    words |= {read(m.path, u) for u in ("user:acme-0", "user:globex-0", "user:outsider")}
    assert words == {scope_module.REFUSED}


def test_a_version_that_is_hidden_is_refused_and_not_cut_out():
    """`parts` refuses such an access list. This is for a store whose dates or units link documents
    that are no versions of one source by their address."""
    rules = scope_module._View(frozenset({"a", "b"}), frozenset({"public"}))
    versions = {"doc_id": "a", "supersedes": "b", "superseded_by": None}
    link = {"from_doc": "a", "to_doc": "b", "relation": "supersedes"}
    assert rules.keep(TABLES["validity"], versions) and rules.keep(TABLES["unit_links"], link)
    for change in ("supersedes", "superseded_by"):
        with pytest.raises(ExchangeError, match="same readers"):
            rules.keep(TABLES["validity"], versions | {change: "hidden"})
        with pytest.raises(ExchangeError, match="same readers"):
            rules.keep(TABLES["unit_links"], link | {"relation": change, "to_doc": "hidden"})
    assert not rules.keep(TABLES["unit_links"], link | {"relation": "cross_ref", "to_doc": "c"})
    assert not rules.keep(TABLES["validity"], {**versions, "doc_id": "hidden"})


def test_the_bytes_of_a_hidden_document_are_not_read(copied, view):
    m = copied("gov_plain")
    want, doc = view("gov_plain", "user:acme-0"), DOCS[2][0].doc_id
    _spoil(m.path, f"blobs/{doc[:2]}/{doc}", f"text/{doc[:2]}/{doc}.txt")
    assert read(m.path, "user:acme-0") == want
    assert read(m.path, "user:globex-0") == scope_module.REFUSED


def test_an_access_list_that_is_off_the_grammar_is_refused_without_its_words(copied):
    m = copied("folder")
    _, access = acl.read_head(m.path)
    hidden = sorted(access.docs)[0]
    _change_list(m, docs=access.docs | {hidden: ["team:secret"]})
    text = read(m.path, "user:acme-0")
    assert "missing or damaged" in text and "secret" not in text and hidden[:12] not in text


def test_a_list_that_does_not_fit_its_form_is_refused_without_its_words(copied):
    m = copied("folder")
    file = _snapshot_file(m)
    body = json.loads(file.read_bytes())
    hidden = sorted(body["docs"])[0]
    data = canon(body | {"docs": body["docs"] | {hidden: [7]}}).encode()
    id_ = hashlib.sha256(data).hexdigest()
    file.with_name(f"{id_}.json").write_bytes(data)
    (m.path / "acl" / "HEAD").write_text(id_)
    text = read(m.path, "user:acme-0")
    assert "missing or damaged" in text and hidden[:12] not in text


@pytest.mark.parametrize("user", ["user:acme-0", "user:nobody"])
@pytest.mark.parametrize("file, data", [("HEAD", b"\xff\xfe"), ("HEAD", b"x"), ("snapshot", b"{}"),
                                        ("snapshot", None)])
def test_a_damaged_snapshot_is_refused_in_the_same_words_for_all(user, file, data, copied):
    m = copied("folder")
    path = m.path / "HEAD"
    if file == "snapshot":
        path = m.path / "snapshots" / f"{path.read_text().strip()}.json"
    path.unlink() if data is None else path.write_bytes(data)
    with pytest.raises(ExchangeError) as e:
        scoped(m.path, Scope(user), None, needs_fresh=True, clock=now)
    assert str(e.value) == scope_module.REFUSED


# -- ids that a document quotes --------------------------------------------------------------------

def _without(doc) -> list:
    return [d for d in DOCS if d is not doc]


@pytest.fixture(scope="module")
def quoted(unchanged) -> dict[str, tuple]:
    """A document that acme-0 does not see, with an id of it: its own, and that of a unit."""
    _, every = unchanged
    unit = next(r["unit_id"] for r in every["units"] if r["doc_id"] == DOCS[2][0].doc_id
                and r["type"] == "procedure")
    return {"document": (FR2, FR2[0].doc_id), "unit": (DOCS[2], unit)}


@pytest.mark.parametrize("what, heading, uri", [
    ("document", "About {}", "about.md"), ("document", "About the other", "{}.md"),
    ("document", "About {} and 0{}", "about.md"), ("unit", "About {}", "about.md"),
    ("unit", "About ({}): more", "about.md")])
def test_a_quoted_id_tells_nothing_of_the_document_it_names(what, heading, uri, quoted, tmp_path):
    """The reader sees the id in the document. Whether the store has what it names, they must not
    learn: neither by a refusal nor by a row."""
    hidden, id_ = quoted[what]
    note = gf.md_doc(f"# {heading.format(id_, id_)}\n\nA line.\n".encode(),
                     f"file://shared/{uri.format(id_)}")
    there = made(tmp_path / "a", [*DOCS, note])
    gone = made(tmp_path / "b", [*_without(hidden), note])
    a, b = view_rows(there, "user:acme-0"), view_rows(gone, "user:acme-0")
    assert hidden[0].doc_id not in ids_of(a) and note[0].doc_id in ids_of(a)
    assert any(id_ in r[c] for t, c in (("elements", "title"), ("documents", "uri"))
               for r in a[t] if r[c])
    assert a == b
    for path in (there, gone):
        assert note[0].doc_id in ids_of({t: list(r()) for t, r in full_rows(path, None).items()})


def test_a_quoted_id_in_capitals_tells_nothing_either(tmp_path):
    """The key of an agency is its name in small letters, and so has the form of an id."""
    id_ = FR2[0].doc_id
    office = fr("2025-20004", "Notice", "USCG-2025-0888", agency=f"Office {id_.upper()}")
    a, b = (view_rows(made(tmp_path / n, [*docs, office]), "user:acme-0")
            for n, docs in (("a", DOCS), ("b", _without(FR2))))
    assert a == b and any(id_ in r["data"] for r in a["table_rows"])


def test_an_id_in_the_bytes_of_a_document_only_tells_nothing_either(tmp_path):
    """The headings of the IRM are in its HTML and not in its text. A reader gets the bytes."""
    id_, title = FR2[0].doc_id, b"Missing Refund Research"
    chapter = irm(title, title + b" " + id_.encode())
    assert id_ not in chapter[0].text and id_.encode() in chapter[1]
    docs = [chapter if d is DOCS[2] else d for d in DOCS]
    there = made(tmp_path / "a", docs)
    gone = made(tmp_path / "b", [d for d in docs if d is not FR2])
    a, b = view_rows(there, "user:globex-0"), view_rows(gone, "user:globex-0")
    assert chapter[0].doc_id in ids_of(a) and FR2[0].doc_id not in ids_of(a)
    assert any(id_ in r["heading_path"] for r in a["units"])
    assert a == b
    for path in (there, gone):
        assert len(list(full_rows(path, None)["identity"]())) == 1


def ids_of(rows: Rows) -> set[str]:
    return {r["doc_id"] for r in rows["documents"]}


def _refer(monkeypatch, doc_id: str, to: str) -> None:
    """A builder that puts `to` into the attributes of what `doc_id` says of a node."""
    real = codec.split_node

    def split(d, n, doc_of):
        part, sources = real(d, n, doc_of)
        rest = json.loads(part["rest"]) | ({"see": to} if d == doc_id else {})
        return part | {"rest": canon(rest)}, sources
    monkeypatch.setattr(codec, "split_node", split)
    monkeypatch.setattr(rows_module._Tables, "_check_graph", lambda *a: None)


@pytest.mark.parametrize("what", ["document", "unit"])
def test_a_reference_that_no_document_quotes_is_refused_there_or_not(what, quoted, unchanged,
                                                                     tmp_path, monkeypatch):
    hidden, id_ = quoted[what]
    gone = made(tmp_path / "s", _without(hidden))
    _refer(monkeypatch, FR1[0].doc_id, id_)
    for path in (unchanged[0], gone):
        assert read(path, "user:acme-0") == scope_module.REFUSED
        with pytest.raises(ExchangeError, match="^rest of the row .*does not say it"):
            list(full_rows(path, None)["node_parts"]())


def test_a_hidden_record_that_no_export_can_hold_does_not_refuse_the_view(unchanged, monkeypatch):
    """Who does not see the record must not learn of it by a refusal; who sees it is refused."""
    path, _ = unchanged
    want = read(path, "user:acme-0")
    _refer(monkeypatch, FR2[0].doc_id, FR1[0].doc_id)
    with pytest.raises(ExchangeError, match="does not say it"):
        list(full_rows(path, None)["node_parts"]())
    assert read(path, "user:acme-0") == want != scope_module.REFUSED
    assert read(path, "user:acme-1") == scope_module.REFUSED


# -- a full export ---------------------------------------------------------------------------------

def test_a_full_export_holds_everything_and_counts_what_is_not_public(stores, full):
    m = stores("gov_plain")
    got = scoped(m.path, Scope(None), m.access, needs_fresh=True, clock=now)
    rows = {t: list(r()) for t, r in got.rows.items()}
    assert rows == full("gov_plain")
    public = {r["doc_id"] for r in rows["access"] if r["principal"] == "public"}
    assert got.not_public == len(rows["documents"]) - len(public) > 0
    assert got.access_synced_at == T0
    folder = scoped(stores("folder").path, Scope(None), None, needs_fresh=False)
    assert folder.not_public == sum(
        "public" not in x for x in acl.read_head(stores("folder").path)[1].docs.values())


def test_a_view_counts_nothing_that_is_hidden(stores):
    got = scoped(stores("gov_plain").path, Scope("user:acme-0"), None, needs_fresh=True, clock=now)
    assert got.not_public == 0 and got.access_synced_at == T0


def test_a_full_export_takes_a_stale_list_unless_it_must_be_fresh(stores):
    m = stores("folder")

    def late():
        return T0 + timedelta(days=9)
    assert scoped(m.path, Scope(None), m.access, needs_fresh=False, clock=late).rows
    with pytest.raises(ExchangeError, match="older than"):
        scoped(m.path, Scope(None), m.access, needs_fresh=True, clock=late)


def test_a_full_export_is_refused_without_an_access_list(copied):
    for fault in ("missing", "damaged"):
        m = copied("folder")
        FAULTS[fault][0](m)
        for fresh in (True, False):
            with pytest.raises(ExchangeError, match="access list"):
                scoped(m.path, Scope(None), None, needs_fresh=fresh, clock=now)
        _remove(m.path)


def test_the_access_files_in_use_are_read(stores):
    m = stores("folder")
    policy = m.path.with_name("folder-policy.json")
    assert access_files(m.path, fx.DIRECTORY, policy) == m.access


def test_access_files_of_another_sync_are_refused(stores, tmp_path):
    """The message names the file, and holds nothing of what is in it."""
    m = stores("folder")
    policy = m.path.with_name("folder-policy.json")
    other = tmp_path / "other.json"
    for good in (fx.DIRECTORY, policy):
        other.write_bytes(good.read_bytes() + b"\n")
        files = [other if f == good else f for f in (fx.DIRECTORY, policy)]
        with pytest.raises(ExchangeError, match=re.escape(str(other))) as e:
            access_files(m.path, *files)
        assert not re.search("[0-9a-f]{12}|user:|group:|tenant:",
                             str(e.value).replace(str(other), ""))
    with pytest.raises(ExchangeError, match="gone.json"):
        access_files(m.path, tmp_path / "gone.json", policy)
    assert AccessFiles(fx.DIRECTORY.read_bytes(), policy.read_bytes()) == m.access


def _remove(path: Path) -> None:
    shutil.rmtree(path)
