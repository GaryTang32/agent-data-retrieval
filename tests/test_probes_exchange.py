"""The probes that measure the Phase 6B exit criteria (`adr_eval.phase6b`, `probes.exchange*`):
each criterion passes on the fixture stores, and a planted fault makes its criterion fail. The
independent probes (E2's queries, A1's filter) import no code they would share with the exporter.
No model is called.

DuckLake and Iceberg need no server; PostgreSQL uses the private server of `pg_server`; Neo4j is not
exercised here (its criteria are measured by hand, like the backend's own tests)."""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from adr_eval import phase6b
from adr_eval.probes import exchange as px
from adr_eval.probes import exchange_filter as ef
from adr_eval.probes import exchange_leaks as el
from adr_eval.probes import exchange_queries as eq
from adr_store.exchange.rows import full_rows
from adr_store.exchange.scope import access_files
from tests.exchange import backend_suite as bs
from tests.exchange import fixtures as fx

bs.needs("duckdb", "pyiceberg")


@pytest.fixture(scope="module")
def gov(stores, tmp_path_factory):
    """The gov fixture store, with its owner access files on disk and registered so the probe finds
    them by the store's corpus."""
    m = stores("gov")
    d = tmp_path_factory.mktemp("access")
    (d / "directory.json").write_bytes(m.access.directory)
    (d / "policy.json").write_bytes(m.access.policy)
    px.ACCESS["gov"] = (d / "directory.json", d / "policy.json")
    return m.path


stores = fx.stores


def run(criterion, store, backends, tmp_path, seed=phase6b.SEED6B):
    (r,) = phase6b.run_criterion(criterion, store, backends, tmp_path / "scratch", seed)
    return r


# -- the criteria pass on the fixtures -------------------------------------------------------------

FOLDER = ("E1", "E2", "E4", "A1", "A3", "D1", "D2", "T1")


@pytest.mark.parametrize("criterion", FOLDER)
def test_criterion_passes_on_the_fixture(criterion, gov, tmp_path):
    before = phase6b.fingerprint(gov)
    r = run(criterion, gov, ["ducklake"], tmp_path)
    assert r.passed is True, (r.criterion, r.passed, r.note, r.counts)
    assert r.counts["failures"] == 0
    assert phase6b.fingerprint(gov) == before       # the store is only read


def test_iceberg_round_trip_and_lineage(gov, tmp_path):
    for c in ("E1", "E2"):
        assert run(c, gov, ["iceberg"], tmp_path).passed is True


# W1 builds many curation stores; a connection the shared store-build fixtures leave open is
# collected at an arbitrary point and warns, which `-W error` would raise. The warning is not from
# the probe under test, so it is filtered here alone.
@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_w1_builds_and_withdraws_stuck_repairs(gov, tmp_path):
    r = run("W1", gov, [], tmp_path)
    # the document-gone kind is cited from Task 1's test, so the standalone result is "partly"
    assert r.passed is not False, (r.note, r.counts)
    assert r.counts["stuck_withdrawn"] == r.counts["stuck"] >= 10
    assert r.counts["others_refused"] == r.counts["hidden_not_stuck"] >= 10
    assert r.counts["content_shown"] == 0


# -- the planted faults make the criterion fail ----------------------------------------------------

def test_e2_a_dropped_spec_id_fails(gov, tmp_path, monkeypatch):
    real = eq.read

    def drop(backend, target):
        got = real(backend, target)
        got["value_sources"][0] = got["value_sources"][0] | {"spec_id": "dropped"}
        return got

    monkeypatch.setattr(eq, "read", drop)
    r = run("E2", gov, ["ducklake"], tmp_path)
    assert r.passed is False and r.counts["systems"]["ducklake"]["lineage_differ"] >= 1


def test_e2_a_swapped_offset_fails(gov, tmp_path, monkeypatch):
    real = eq.read

    def swap(backend, target):
        got = real(backend, target)
        row = next(r for r in got["value_sources"] if r["start"] is not None
                   and r["end"] != r["start"])
        row["start"], row["end"] = row["end"], row["start"]
        return got

    monkeypatch.setattr(eq, "read", swap)
    r = run("E2", gov, ["ducklake"], tmp_path)
    assert r.passed is False
    sys = r.counts["systems"]["ducklake"]
    assert sys["lineage_differ"] >= 1 or sys["span_differ"] >= 1


def test_a1_one_hidden_row_in_a_view_fails(gov, tmp_path, monkeypatch):
    """A hidden document's row made to appear in a view: the independent filter does not have it."""
    real = px.scoped

    def leak(store_path, scope, access, *, needs_fresh, clock):
        got = real(store_path, scope, access, needs_fresh=needs_fresh, clock=clock)
        if scope.user is None:
            return got
        full = {t: list(r()) for t, r in full_rows(store_path, None).items()}
        mine = {r["doc_id"] for r in got.rows["documents"]()}
        hidden = next(r for r in full["elements"] if r["doc_id"] not in mine)
        rows = dict(got.rows)
        base = rows["elements"]
        rows["elements"] = lambda *, _b=base, _h=hidden: iter([*list(_b()), _h])
        object.__setattr__(got, "rows", rows)
        return got

    monkeypatch.setattr(px, "scoped", leak)
    r = run("A1", gov, ["ducklake"], tmp_path)
    assert r.passed is False and (r.counts["rows_differ"] >= 1 or r.counts["leaks"] >= 1)


def test_a1_a_hidden_title_in_a_view_leaks(gov, tmp_path):
    """The leak search finds a hidden title planted in a visible row (A1's byte search)."""
    full = {t: list(r()) for t, r in full_rows(gov, _af(gov)).items()}
    vis = ef.visibility(gov)
    u = sorted(vis["users"])[0]
    v = vis["users"][u]
    forb = el.forbidden(full, v["docs"], v["principals"])
    assert forb["names"]
    title = sorted(forb["names"])[0]
    assert el.search(forb, [title.encode("utf-8")]) == {"names": [title]}


def test_a2_a_disabled_row_rule_is_caught(gov, tmp_path, pg_env):
    """A2 drops a readable table's row rule and confirms a reader then sees hidden rows."""
    r = run("A2", gov, ["postgres"], tmp_path)
    assert r.passed is True
    assert r.counts["systems"]["postgres"]["planted_caught"] is True


def test_d1_an_import_that_skips_a_hash_is_a_miss(gov, tmp_path, monkeypatch):
    """If the import stopped checking a table's rows against the digest `identity` states, a damaged
    export would pass; D1 must then fail."""
    from adr_store.exchange import rebuild

    monkeypatch.setattr(rebuild._Rebuild, "_as_stated", lambda self, table: None)
    r = run("D1", gov, ["ducklake"], tmp_path)
    assert r.passed is False


# -- the independent probes share no exporter code -------------------------------------------------

def _imports(module) -> set[str]:
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_the_filter_imports_nothing_from_adr_store():
    assert not [n for n in _imports(ef) if n == "adr_store" or n.startswith("adr_store.")]


def test_the_queries_import_nothing_from_the_exporter():
    assert not [n for n in _imports(eq) if n.startswith("adr_store.exchange")]


# -- the command -----------------------------------------------------------------------------------

def test_the_export_command_runs_a_criterion(gov, tmp_path):
    from adr_eval import cli

    code = cli.main(["export", "--criterion", "E4", "--store", str(gov), "--to", "ducklake",
                     "--scratch", str(tmp_path / "s"), "--out", str(tmp_path / "o")])
    assert code == 0
    data = (tmp_path / "o" / "exchange.json").read_text(encoding="utf-8")
    assert '"E4"' in data and '"passed": true' in data


def test_the_command_refuses_an_unknown_criterion(tmp_path):
    from adr_eval import cli

    assert cli.main(["export", "--criterion", "E9", "--store", str(tmp_path), "--to", "ducklake",
                     "--scratch", str(tmp_path / "s"), "--out", str(tmp_path / "o")]) == 2


# -- the stages merge, they do not overwrite -------------------------------------------------------

from adr_eval.phase6 import Result  # noqa: E402


def _e1_row(corpus, backend, ok=True):
    return Result("E1", corpus, ok, {"systems": {backend: {
        "differ": 0 if ok else 1, "extra": 0, "ids_equal": True}}, "files": 1,
        "failures": 0 if ok else 1, "seed": 0, "not_measured": []}, "")


def test_merge_unions_the_systems_of_each_stage():
    s1 = _e1_row("gov", "ducklake")
    s2 = _e1_row("gov", "neo4j")
    [m] = phase6b.merge_results([s1, s2])
    assert sorted(m.counts["systems"]) == ["ducklake", "neo4j"] and m.passed is True


def test_write_results_merges_a_later_stage_in_place_of_overwriting(tmp_path):
    """The folder stage then the Neo4j stage write the same file; both systems must survive."""
    phase6b.write_results([_e1_row("gov", "ducklake")], tmp_path)
    phase6b.write_results([_e1_row("gov", "neo4j")], tmp_path)
    import json
    (r,) = json.loads((tmp_path / "exchange.json").read_text(encoding="utf-8"))["results"]
    assert sorted(r["counts"]["systems"]) == ["ducklake", "neo4j"]
    assert r["passed"] is True


def test_merge_rejudges_a_miss_on_the_union():
    """A system that fails in one stage makes the merged criterion a miss, not a pass."""
    [m] = phase6b.merge_results([_e1_row("gov", "ducklake"), _e1_row("gov", "neo4j", ok=False)])
    assert m.passed is False


def test_merge_unions_non_system_keys_across_stages():
    """A1 split into a view-only stage and a written-phase stage: the merge keeps both key sets, so
    a leak key a later stage records is not dropped (nor is a failure from either stage), and the
    judge then sees the leak and the merged criterion is a miss, not a pass."""
    view = Result("A1", "gov", None,
                  {"users": 20, "rows_differ": 0, "failures": 0, "seed": 0,
                   "not_measured": ["written phase fixture-covered"]}, "")
    written = Result("A1", "gov", False,
                     {"written": 3, "written_rows_differ": 0, "written_leaks": 1, "failures": 1,
                      "seed": 0, "not_measured": []}, "")
    merged = phase6b._merge_counts([view.counts, written.counts])
    assert merged["users"] == 20 and merged["rows_differ"] == 0          # view-stage keys kept
    assert merged["written"] == 3 and merged["written_leaks"] == 1       # written-stage keys kept
    assert merged["failures"] == 1                                       # a failure survives
    [m] = phase6b.merge_results([view, written])
    assert m.passed is False


def test_a_recorded_leak_stays_a_miss_even_if_a_later_stage_clobbers_its_count():
    """The clash the union cannot avoid: a clean stage after a leaking one overwrites
    `written_leaks` to 0 (last writer wins). The summed `failures` still carries the leak, and the
    judge treats any recorded failure as a miss, so the criterion never reads as a pass."""
    leaking = Result("A1", "gov", False,
                     {"written": 3, "written_leaks": 1, "failures": 1, "seed": 0,
                      "not_measured": []}, "")
    clean = Result("A1", "gov", True,
                   {"written": 3, "written_leaks": 0, "failures": 0, "seed": 0,
                    "not_measured": []}, "")
    merged = phase6b._merge_counts([leaking.counts, clean.counts])
    assert merged["written_leaks"] == 0          # count clobbered by the clean later stage
    assert merged["failures"] == 1               # but the failure survives the sum
    [m] = phase6b.merge_results([leaking, clean])
    assert m.passed is False


def test_a_not_measured_stage_carries_to_none_on_merge():
    """A1 with no system: view equality passes, the written phase is noted, so the merge is None."""
    view = Result("A1", "gov", None, {"users": 20, "rows_differ": 0, "failures": 0, "seed": 0,
                                      "not_measured": ["written phase fixture-covered"]}, "")
    [m] = phase6b.merge_results([view])
    assert m.passed is None and "written phase" in m.note


# -- helpers ---------------------------------------------------------------------------------------

def _af(store):
    return access_files(store, *px.ACCESS["gov"])


@pytest.fixture
def pg_env(monkeypatch):
    """A private PostgreSQL server with the login roles the probe maps, or a skip."""
    from tests.exchange import pg_server

    if not (pg_server.BIN / "postgres").is_file():
        pytest.skip("no PostgreSQL server")
    for name in [k for k in os.environ if k.startswith("PG")]:
        monkeypatch.delenv(name)
    with pg_server.server() as s:
        for k, v in s.env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setenv("ADR_PG_SUPER", pg_server.SUPERUSER)
        yield s
