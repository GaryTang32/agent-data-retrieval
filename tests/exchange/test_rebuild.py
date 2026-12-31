"""Rows as the same store again: every file byte for byte, or an error and nothing on disk."""

import json
import random

import pytest

from adr_store import tools
from adr_store.curation.model import json_bytes
from adr_store.curation.state import write_set
from adr_store.exchange.layout import full_files
from adr_store.exchange.model import (
    BASE,
    TABLES,
    UNHASHED,
    ExchangeError,
    canon,
    id_of,
    row_digest,
    table_digests,
)
from adr_store.exchange.rebuild import rebuild
from adr_store.exchange.rows import full_rows
from adr_store.store import Store
from tests.exchange import fixtures as fx
from tests.exchange.test_rows import _split_chain
from tests.store import curation_fixtures as cx

stores, copied, STORES = fx.stores, fx.copied, fx.STORES
SEED6B = 20261231
ACCESS = {"access/directory.json", "access/policy.json"}
Rows = dict[str, list[dict]]


@pytest.fixture(scope="module")
def gov(stores) -> Rows:
    m = stores("gov")
    return {t: list(r()) for t, r in full_rows(m.path, m.access).items()}


def given(rows: Rows):
    return {t: (lambda rs=rs: iter(rs)) for t, rs in rows.items()}


def signed(rows: Rows) -> Rows:
    """The rows with the identity that their maker would give them: every digest fits."""
    one = rows["identity"][0]
    digests = table_digests({t: [row_digest(TABLES[t], r) for r in rs] for t, rs in rows.items()})
    return rows | {"identity": [one | {"tables": canon(digests), "exchange_id": id_of(digests)}]}


def refused(rows: Rows, tmp_path, match: str) -> None:
    """Refused, and no file and no directory is new."""
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(ExchangeError, match=match):
        rebuild(given(rows), tmp_path / "out")
    assert sorted(tmp_path.rglob("*")) == before


# -- the way back ----------------------------------------------------------------------------------

@pytest.mark.parametrize("name", STORES)
def test_rows_rebuild_every_file(name, stores, tmp_path):
    m, out = stores(name), tmp_path / "out"
    rebuild(full_rows(m.path, m.access), out)
    files, got = full_files(m.path), fx.files_under(out)
    assert {p: got.get(p) for p in files} == {p: (m.path / p).read_bytes() for p in files}
    assert set(got) == set(files) | ACCESS
    assert (got["access/directory.json"], got["access/policy.json"]) == (
        m.access.directory, m.access.policy)


def test_the_order_of_the_rows_does_not_matter(stores, gov, tmp_path):
    rng = random.Random(SEED6B)
    rebuild(given({t: rng.sample(rs, len(rs)) for t, rs in gov.items()}), tmp_path / "out")
    assert {p: v for p, v in fx.files_under(tmp_path / "out").items() if p not in ACCESS} == {
        p: (stores("gov").path / p).read_bytes() for p in full_files(stores("gov").path)}


def test_the_rebuilt_store_gives_the_same_rows_and_answers(stores, copied, gov, tmp_path):
    m, out = stores("gov"), tmp_path / "out"
    rebuild(given(gov), out)
    again = {t: list(r()) for t, r in full_rows(out, m.access).items()}
    assert again["identity"][0]["search_settings"] is None      # it has no index yet
    assert {t: rs for t, rs in again.items() if t != "identity"} == {
        t: rs for t, rs in gov.items() if t != "identity"}
    now, then = (tools.Tools(p).rule_lookup(rule_id="33 CFR 117.31").to_dict()["cards"]
                 for p in (out, copied("gov").path))    # a call writes to the store's log
    assert now == then != []


def test_an_export_without_the_access_files_has_none(stores, tmp_path):
    m = stores("bench")
    rebuild(full_rows(m.path, None), tmp_path / "out")
    assert set(fx.files_under(tmp_path / "out")) == set(full_files(m.path))


def test_a_set_of_an_earlier_snapshot_is_carried_and_not_in_force(copied, tmp_path):
    """After an ingest the decisions wait to be applied again; an empty log says nothing."""
    m = copied("bench")
    s = cx.end_set(Store.open(m.path).doc_ids()[0])
    id_ = write_set(m.path, s)
    cx.decided(m.path, s, "approve")
    curation = m.path / "curation"
    (curation / "HEAD").write_text(id_ + "\n")
    (curation / "base.json").write_bytes(json_bytes(
        {"snapshot": "0" * 64, "units": "1" * 64, "graph": None}))
    (curation / "gaps.jsonl").write_bytes(b"")
    rows = {t: list(r()) for t, r in full_rows(m.path, m.access).items()}
    assert rows["identity"][0]["curation"] is None and not rows["base_units"]
    assert [(p["in_force"], json.loads(p["decision_sets"])) for p in rows["proposals"]] == [
        (False, [id_])]
    rebuild(given(rows), tmp_path / "out")
    got = fx.files_under(tmp_path / "out")
    assert set(got) == set(full_files(m.path)) | ACCESS
    assert {p: got[p] for p in got if p not in ACCESS} == {
        p: (m.path / p).read_bytes() for p in full_files(m.path)}


def test_an_existing_directory_is_kept_as_it_is(gov, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "mine").write_text("x")
    with pytest.raises(ExchangeError, match="not empty"):
        rebuild(given(gov), out)
    assert fx.files_under(out) == {"mine": b"x"}
    link = tmp_path / "link"
    (tmp_path / "empty").mkdir()
    link.symlink_to(tmp_path / "empty")
    with pytest.raises(ExchangeError, match="link"):
        rebuild(given(gov), link)
    rebuild(given(gov), tmp_path / "empty")


# -- damage --------------------------------------------------------------------------------------

OTHER = {"text": "zz", "int": 77, "float": 0.25, "bool": None, "date": "1999-01-01", "json": '[1]',
         "bytes": b"zz"}


def damaged(rows: Rows, table: str, damage: str, column: str | None = None) -> Rows:
    """One row of `table` changed in a column that is no key, left out, or added again under
    another key."""
    t, (first, *rest) = TABLES[table], rows[table]
    if damage == "missing":
        return rows | {table: rest}

    def other(c):
        return not first[c.name] if c.type == "bool" else OTHER[c.type]
    if damage == "value":
        c = next((c for c in t.columns if c.name == column or column is None
                  and c.name not in t.key), t.columns[0])
        return rows | {table: [first | {c.name: other(c)}, *rest]}
    key = next(c for c in t.columns if c.name == t.key[-1])
    return rows | {table: [first, *rest, first | {key.name: other(key)}]}


@pytest.mark.parametrize("damage", ["value", "missing", "extra"])
@pytest.mark.parametrize("table", sorted(TABLES))
def test_damage_is_found(table, damage, gov, tmp_path):
    refused(damaged(gov, table, damage), tmp_path, rf"^{table}: ")


# What no id or hash of the store covers. Whoever makes an export can change it, as whoever can
# write to a store can; `exchange_id` alone tells that it is not the export that was made.
FREE = {("decision_log", c) for c in ("action", "steward", "note", "decided_at", "self_approved")
        } | {("gaps", "at"), ("gaps", "rest"), ("identity", "search_settings")}


@pytest.mark.parametrize("table", sorted(TABLES))
def test_damage_is_found_when_the_export_says_that_it_fits(table, gov, tmp_path):
    """Each column in turn, with an identity made anew from the damaged rows. A `base_` table runs
    through the code of the main one, so every third column of it is enough."""
    for c in TABLES[table].columns[::3 if table.startswith(BASE) else 1]:
        if (table, c.name) not in FREE and c.name not in UNHASHED.get(table, ()):
            bad = signed(damaged(gov, table, "value", c.name))
            assert bad[table] != gov[table], c.name
            refused(bad, tmp_path, ".")
    for damage in ("missing", "extra"):
        if table != "identity" and (table, damage) != ("gaps", "missing"):
            refused(signed(damaged(gov, table, damage)), tmp_path, ".")


HALVES = {
    "no row": lambda v, p: (v, []),
    "a row for a document with a derived end": lambda v, p: (v, [*p, p[0] | {
        "doc_id": next(r["doc_id"] for r in v if r["doc_id"] != p[0]["doc_id"])}]),
    "a row for no document": lambda v, p: (v, [*p, p[0] | {"doc_id": "0" * 64}]),
    "no source": lambda v, p: ([r | {"provenance": r["provenance"].replace(
        '"source":"curation"', '"source":"fr.dates"')} for r in v], p),
    "the id in the source": lambda v, p: ([r | {"provenance": r["provenance"].replace(
        '"source":"curation"', f'"source":"curation:{p[0]["curated_by"]}"')} for r in v], []),
    "no id": lambda v, p: (v, [r | {"curated_by": "x"} for r in p])}


@pytest.mark.parametrize("change", HALVES)
def test_a_repaired_end_and_its_proposal_must_match(change, gov, tmp_path):
    """The reader's row says that a decision gave the end, the owner's row says which."""
    v, p = HALVES[change](gov["validity"], gov["validity_private"])
    assert (v, p) != (gov["validity"], gov["validity_private"])
    refused(signed(gov | {"validity": v, "validity_private": p}), tmp_path, "^validity_private: ")


def test_the_dates_before_the_decisions_come_from_no_decision(gov, tmp_path):
    bad = [r | {"provenance": canon([{"field": "valid_to", "source": "curation",
                                     "char_start": None, "char_end": None}])}
           for r in gov["base_validity"]]
    refused(signed(gov | {"base_validity": bad}), tmp_path, "^base_validity: .*decision")


def test_a_row_given_twice_is_refused(gov, tmp_path):
    for table in ("documents", "units", "edges", "store_files", "export", "identity"):
        refused(signed(gov | {table: [*gov[table], gov[table][0]]}), tmp_path, f"^{table}: ")


def test_a_wrong_type_is_refused(gov, tmp_path):
    first, *rest = gov["elements"]
    refused(signed(gov) | {"elements": [first | {"start": "0"}, *rest]}, tmp_path,
            "^elements: .*start is no 64-bit integer")


def test_a_missing_table_is_refused(gov, tmp_path):
    refused({t: rs for t, rs in gov.items() if t != "gaps"}, tmp_path, "^gaps: ")


# -- later versions --------------------------------------------------------------------------------

def later(rows: Rows, version: str = "1.1") -> Rows:
    return signed(rows | {"export": [rows["export"][0] | {"format_version": version}]})


@pytest.mark.parametrize("version", ["1.1", "1.27"])
def test_a_later_minor_version_that_adds_nothing_is_read(version, stores, gov, tmp_path):
    rows = later(gov, version) | {"later": []}      # a table without rows
    rows["edges"] = [r | {"later": None} for r in rows["edges"]]        # a column without values
    rows["identity"] = [r | {"later": None} for r in rows["identity"]]
    assert rows["identity"][0]["exchange_id"] != gov["identity"][0]["exchange_id"]
    rebuild(given(rows), tmp_path / "out")
    assert {p: v for p, v in fx.files_under(tmp_path / "out").items() if p not in ACCESS} == {
        p: (stores("gov").path / p).read_bytes() for p in full_files(stores("gov").path)}


def test_what_this_version_does_not_know_is_not_lost_in_silence(gov, tmp_path):
    newer = "needs a newer version of adr"
    refused(later(gov) | {"later": [{"x": 1}]}, tmp_path, f"^later: .*{newer}")
    for table in ("edges", "documents", "export", "identity"):
        *rest, last = later(gov)[table]
        refused(later(gov) | {table: [*rest, last | {"later": 0}]}, tmp_path,
                f"^{table}: .*later.*{newer}")
    # the table was given without its rows, and `identity` counts them
    one, = later(gov)["identity"]
    counts = json.loads(one["tables"]) | {"later": {"rows": 1, "sha256": "0" * 64}}
    refused(later(gov) | {"later": [], "identity": [one | {
        "tables": canon(counts), "exchange_id": id_of(counts)}]}, tmp_path, f"^later: .*{newer}")


def test_another_major_version_is_refused_whatever_it_holds(gov, tmp_path):
    """The first thing that is said of it: its tables may be others."""
    rows = later(gov, "2.0")
    refused(rows, tmp_path, "^export: .*version '2.0'")
    refused({"export": [{"format_version": "2.0", "other": 1}], "more": [{}]}, tmp_path,
            "^export: .*version '2.0'")
    refused(gov | {"export": rows["export"]}, tmp_path, "^export: .*version '2.0'")


@pytest.mark.parametrize("changes, what", [
    ({"format_version": "1"}, "version '1'"), ({"format_version": "1.0 "}, "version '1.0 '"),
    ({"scope": "view"}, "view")])
def test_another_version_or_a_view_is_refused(changes, what, gov, tmp_path):
    refused(signed(gov | {"export": [gov["export"][0] | changes]}), tmp_path, f"^export: .*{what}")


# -- hostile exports -------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/etc/x", "../x", "a/../../x", "HEAD\x00", "docs/aa/x.json"])
def test_a_hostile_path_is_refused_and_nothing_is_written(path, gov, tmp_path):
    rows = signed(gov | {"store_files": [*gov["store_files"], {"path": path, "bytes": b"x"}]})
    refused(rows, tmp_path, "^store_files: .*not a kind of file")


def _edited(gov: Rows, part: str, edit) -> Rows:
    """The export with the manifest of a build changed by `edit`, and its id wherever the export
    names it: what is left is a path that the manifest gives."""
    from adr_store.exchange.codec import line, sha256
    one = gov["identity"][0]
    old = one[f"{part}_id"]
    files = {r["path"]: r["bytes"] for r in gov["store_files"]}
    path = next(p for p, b in files.items() if sha256(b) == old)
    manifest = json.loads(files.pop(path))
    edit(manifest)
    data = line(manifest)
    new = sha256(data)
    files[path.replace(old, new).replace(old[:16], new[:16])] = data
    files = {p: b.replace(old.encode(), new.encode()) for p, b in files.items()}
    return signed(gov | {
        "identity": [one | {f"{part}_id": new}],
        "store_files": [{"path": p, "bytes": b} for p, b in files.items()]})


@pytest.mark.parametrize("part", ["tables", "units", "graph"])
@pytest.mark.parametrize("path", ["../../../../out-of-it", "/tmp/adr-out-of-it", "HEAD", "a\x00b"])
def test_a_manifest_cannot_name_a_file_elsewhere(part, path, gov, tmp_path):
    def edit(m: dict) -> None:
        if part == "graph":
            next(iter(m["shards"].values()))["path"] = path
        else:
            m[part][0]["file"] = path
    refused(_edited(gov, part, edit), tmp_path, ".")


def test_an_id_that_is_a_path_is_refused(gov, tmp_path):
    one = gov["identity"][0]
    for column, v in one.items():
        if isinstance(v, str) and len(v) == 64 and column != "exchange_id":
            for bad in ("../" * 21 + "x", v.upper(), v + "\n"):
                refused(signed(gov | {"identity": [one | {column: bad}]}), tmp_path,
                        f"^identity: .*{column}")
    first, *rest = gov["documents"]
    refused(signed(gov | {"documents": [first | {"doc_id": "../x"}, *rest]}), tmp_path,
            "^documents: ")


def test_an_import_that_splits_a_chain_is_refused(copied, tmp_path):
    """The rows of an access list that `adr acl sync` would not write, whole in all else."""
    m = copied("gov")
    rows = {t: list(r()) for t, r in full_rows(m.path, m.access).items()}
    _split_chain(m)
    id_ = (m.path / "acl" / "HEAD").read_text().strip()
    header = json.loads((m.path / "acl" / "snapshots" / f"{id_}.json").read_bytes())
    old = rows["identity"][0]["acl_snapshot"]
    docs = header["docs"]
    for part in ("docs", "directory"):
        header[part] = {k: v for k, v in header[part].items() if not v}
    files = [r for r in rows["store_files"] if old not in r["path"] and r["path"] != "acl/HEAD"]
    refused(signed(rows | {
        "access": [r for r in rows["access"] if docs[r["doc_id"]]],
        "identity": [rows["identity"][0] | {"acl_snapshot": id_}],
        "store_files": [*files, {"path": "acl/HEAD", "bytes": f"{id_}\n".encode()},
                        {"path": f"acl/snapshots/{id_}.json#header",
                         "bytes": (canon(header) + "\n").encode()}]}),
        tmp_path, "the versions of chain ecfr:33:117 different access lists")


def test_the_parent_of_the_target_must_exist(gov, tmp_path):
    with pytest.raises(ExchangeError, match="no directory"):
        rebuild(given(gov), tmp_path / "a" / "b" / "out")
    assert list(tmp_path.iterdir()) == []


def test_a_failing_source_leaves_nothing(gov, tmp_path):
    def broken():
        yield gov["units"][0]
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        rebuild(given(gov) | {"units": broken}, tmp_path / "out")
    assert not (tmp_path / "out").exists()
