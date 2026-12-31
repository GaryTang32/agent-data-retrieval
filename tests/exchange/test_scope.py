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
    """What the rows call things: titles, labels, addresses, and ids of units, nodes and links."""
    out = {r[c] for t, c in (("documents", "uri"), ("elements", "title"), ("units", "title"),
                             ("units", "canonical_ref"), ("units", "unit_id"),
                             ("elements", "element_id"), ("nodes", "node_id"),
                             ("edges", "edge_id"), ("unit_links", "link_id"),
                             ("table_rows", "row_id")) for r in rs[t]}
    return {x for x in out | {x for r in rs["node_parts"] for x in json.loads(r["labels"])} if x}


@pytest.mark.parametrize("user", USERS)
def test_a_view_names_no_hidden_document_principal_title_or_label(user, full, view):
    every, got = full("gov"), view("gov", user)
    text, docs = _bytes(got), visible_docs(every, user)
    hidden = {r["doc_id"] for r in every["documents"]} - docs
    assert hidden
    assert not [d for d in hidden if d[:16] in text]
    mine = {r["principal"] for r in every["members"] if r["user"] == user}
    others = {r["principal"] for t in ("members", "access") for r in every[t]} - mine
    assert others and not [p for p in others if p in text]
    # a name that a visible document says itself, or that is of something visible, is not hidden:
    # an agency, a section number. What is left out so is worked out on the store's documents
    own = "\n".join(r["text"] + r["uri"] for r in every["documents"] if r["doc_id"] in docs)
    shown = _names(filtered(every, user))
    own, folded = own + "\n".join(shown), own.casefold()
    names = {n for n in _names(every) - shown if n not in own}
    names -= {n for n in names if n == n.casefold() and n in folded}    # an entity's plain form
    assert names or user == "user:auditor"
    assert not [n for n in names if n in text]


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
    for user in USERS:
        got = view("gov", user)
        assert got.keys() == VIEW
        (identity,), text = got["identity"], _bytes(got)
        assert {c for c, v in identity.items() if v is not None} == {"exchange_id"}
        assert not [i for i in ids if i in text or i[:16] in text]
        assert [r["scope"] for r in got["export"]] == ["view"]
        # `provenance` says whence the dates of a visible document are: for a repaired end that is
        # the id of its proposal, and nothing else of it
        for v in got["validity"]:
            text = text.replace(v["provenance"], "")
        assert not [i for i in proposals if i in text or i[:16] in text]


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


@pytest.mark.xfail(strict=True, reason="edges.recorded_from and recorded_to are numbers of builds "
                   "of the whole graph, as the tools show them")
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
    assert {e["recorded_from"] for e in a["edges"]} == {1, 2}
    assert {e["recorded_from"] for e in b["edges"]} == {1, 4}


def _research(path: Path, *more) -> Path:
    """The papers store, all of it for tenant acme, and `more` documents for tenant globex."""
    store = uf.make_units_store(path, [*gf.RESEARCH_DOCS, *more])
    assert gate(path, build_tables(path, "research").tables_id, [], 0).promoted
    gf._index_and_dedup(path)
    uf.promote_units(path, "research")
    gf.promote_graph(path)
    m = fx.Made(path, fx._sync(path))
    hidden = {d.doc_id for d, _ in more}
    _change_list(m, docs={d: ["tenant:globex" if d in hidden else "tenant:acme"]
                          for d in store.doc_ids()})
    return path


def catalogue(rows: list[bytes]):
    """Another papers manifest, as an older state of the first. Its id comes before that of the
    first, which decides whose row is kept where two have one key."""
    head = MANIFEST_BYTES.split(b"\n")[0]
    raw = next(raw for k in range(1000) if hashlib.sha256(raw := b"\n".join(
        [head, *rows, b"n,,,,Last %d,,,,,,,,,,," % k, b""])).hexdigest() < gf.DOC_MANIFEST)
    return gf._doc(raw, "csv", "sha256:other", "file://papers/manifest.csv")


SHARED_KEY = "a typed table keeps one row for each key, whichever document it is from"
CITED = "a citation quotes every catalogue that lists the paper, so it is hidden with any of them"
SAME_ROWS = MANIFEST_BYTES.rstrip(b"\n").split(b"\n")[1:]
OTHER_PAPERS = [b"n,,,,Paper %d,,,,,,,,,,," % k for k in range(20)]
ONE_PAPER = [*OTHER_PAPERS, b"n,,,,A Survey of Things,,,,,,2501.00001,,,,,"]


@pytest.mark.parametrize("rows", [
    pytest.param(OTHER_PAPERS, id="other papers"),
    pytest.param(SAME_ROWS, marks=pytest.mark.xfail(strict=True, reason=SHARED_KEY),
                 id="the same rows"),
    pytest.param(ONE_PAPER, marks=pytest.mark.xfail(strict=True, reason=CITED),
                 id="a paper of the visible one")])
def test_a_hidden_catalogue_beside_a_visible_one_leaves_the_view_the_same(rows, tmp_path):
    a, b = _research(tmp_path / "a"), _research(tmp_path / "b", catalogue(rows))
    assert view_rows(a, "user:acme-0") == view_rows(b, "user:acme-0")


@pytest.mark.parametrize("rows, gone", [(SAME_ROWS, {"papers", "paper_authors"}),
                                        (ONE_PAPER, {"cites_paper"})])
def test_a_hidden_catalogue_takes_rows_away_and_shows_nothing_of_itself(rows, gone, tmp_path):
    """What is known of it, and no more."""
    a, b = (view_rows(p, "user:acme-0") for p in (
        _research(tmp_path / "a"), _research(tmp_path / "b", catalogue(rows))))
    lost = {t: [r for r in a[t] if r not in b[t]] for t in VIEW - {"identity"}}
    assert not [r for t in lost for r in b[t] if r not in a[t]]
    if gone == {"cites_paper"}:
        assert {t for t, rs in lost.items() if rs} == {"edges", "edge_sources"}
        assert {r["predicate"] for r in lost["edges"]} == gone
    else:
        assert {r["table"] for r in lost["table_rows"]} == gone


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


def test_a_hidden_record_that_no_export_can_hold_does_not_refuse_the_view(tmp_path):
    """A heading that names another document stops the full export. Who does not see the heading
    must not learn of it by a refusal; who sees it is refused, without the id."""
    named = gf.DOC_FR1
    quoting = gf.md_doc(f"# About {named}\n\nA line.\n".encode(), "file://notes/about.md")
    plain, path = made(tmp_path / "a", DOCS), made(tmp_path / "b", [*DOCS, quoting])
    with pytest.raises(ExchangeError, match="holds the id"):
        list(full_rows(path, None)["elements"]())
    assert read(path, "user:acme-0") == read(plain, "user:acme-0")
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
