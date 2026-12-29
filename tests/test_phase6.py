"""How the Phase 6 criteria are judged and written down (`adr_eval.phase6`), and the command
`adr-eval curation`. What the probes measure is tested in `tests/test_probes_curation.py`."""

import dataclasses
import json
import logging
from pathlib import Path

import pytest

from adr_eval import phase6
from adr_eval.cli import main
from adr_eval.phase6 import Result, run_criterion, write_results
from adr_eval.probes import curation, curation_fresh, curation_leaks
from adr_eval.probes import curation_setup as cs
from adr_eval.probes.curation_setup import Measured, Options, ProbeError
from adr_store.store import Store
from adr_store.units.overlay import load_units, load_units_manifest, read_units_head
from tests.curation_probe_fixtures import listed, probe_env, probe_stores, run_pair

assert probe_env and probe_stores       # fixtures


def judged(name: str, counts: dict, *, failed: int = 0, missing=(), **options):
    m = Measured({"corpus": "gov"} | counts, missing=list(missing), failed=failed)
    return phase6._judge(name, m, Options(**options))


# -- the bars --------------------------------------------------------------------------------------

def _a1(n=20, found=19, wrong=0, ended="as many as asked"):
    return {"asked": 20, "checks": {"open_ended": {
        "n": n, "n_below_20": n < 20, "ended": ended, "found": found, "wrong": wrong, "copies": 1,
        "not_run": []}}}


def _a2(flagged=1, unexplained=0, **row):
    return {"asked": 20, "checks": {"open_ended": {
        "n": 20, "n_below_20": False, "ended": "as many as asked", "flagged": flagged,
        "unexplained": unexplained, "faults_beside": 20,
        "not_run": []} | row}}


def _a5(**changes):
    return {"asked": 40, "removed": {"term": 20, "provision": 20}, "open": 38, "intact_open": 0,
            "intact_not_found": 0, "terms_closed": 19, "provisions_open_before": 19,
            "provisions_closed": 19} | changes


def _s1(whole=None, **row):
    good = {"n": 500, "leaks": 0, "with_content": 100, "with_hidden": 100}
    return {"families": {"gaps": good | row}, "whole": {"reports": good, "writes": good} | (
        whole or {})}


def _a4(row=None, flips=0, lost=0, **changes):
    gate = {"cases": 9, "before": 9, "after": 9, "flips": 0, "report_agrees": True}
    return {"asked": 20, "applied": True, "gates": {"units": gate, "graph": gate | {
        "flips": flips}}, "retrieval": {"items": 9, "before": 9, "after": 9, "lost": lost,
                                        "exempt": 0, "report_agrees": True},
            "checks": {"open_ended": {"planted": 20, "found": 20, "gone": 20, "waived": 0,
                                      "n_below_20": False} | (row or {})}} | changes


def _s2(**changes):
    return {"conditions": {f"F{k}": {"n": 9, "refused": 9} for k in range(1, 6)}, "content": 0,
            "written": 0, "controls": 9, "controls_failed": 0} | changes


@pytest.mark.parametrize("name,counts,passed", [
    ("A1", _a1(), True), ("A1", _a1(found=18), False), ("A1", _a1(0, 0), None),
    ("A1", _a1(3, 3), True), ("A1", _a1(3, 2), False), ("A1", _a1(wrong=1), False),
    ("A1", {"asked": 20, "checks": {}}, None),
    ("A2", _a2(), True), ("A2", _a2(2), False), ("A2", _a2(0, 1), False),
    ("A2", _a2(faults_beside=0), None), ("A2", _a2(not_run=["dead_reference"]), None),
    ("A4", _a4(), True), ("A4", _a4({"gone": 19}), False), ("A4", _a4(flips=1), False),
    ("A4", _a4({"found": 19, "gone": 19}), False), ("A4", _a4(lost=1), False),
    ("A4", _a4(applied=False), False), ("A4", _a4(checks={}), None),
    ("A4", _a4({"planted": 0, "found": 0, "gone": 0}), None),
    ("A5", _a5(), True), ("A5", _a5(open=37), False), ("A5", _a5(intact_open=1), False),
    ("A5", _a5(terms_closed=18), False), ("A5", _a5(provisions_closed=18), False),
    ("A5", _a5(intact_not_found=1), False),
    ("A5", _a5(removed={"term": 0, "provision": 20}, open=20, terms_closed=0), None),
    ("S1", _s1(), True), ("S1", _s1(leaks=1), False), ("S1", _s1(with_content=99), None),
    ("S1", _s1(with_hidden=99), None), ("S1", _s1(n=499), None),
    ("S1", _s1({"writes": {"n": 9, "leaks": 1, "with_content": 9, "with_hidden": 9}}), False),
    ("S1", _s1({"reports": {"n": 9, "leaks": 0, "with_content": 0, "with_hidden": 9}}), None),
    ("S1", _s1() | {"whole": {}}, None),
    ("S2", _s2(), True), ("S2", _s2(content=1), False), ("S2", _s2(written=1), False),
    ("S2", _s2(conditions={"F1": {"n": 9, "refused": 8}}), False),
    ("S2", _s2(conditions={f"F{k}": {"n": 9, "refused": 9} for k in range(1, 5)}), None),
    ("T1", {"identical": True, "seconds": [59.9, 1.0]}, True),
    ("T1", {"identical": True, "seconds": [60.0, 1.0]}, False),
    ("T1", {"identical": False, "seconds": [1.0, 1.0]}, False)])
def test_the_bars_are_those_of_the_spec(name, counts, passed):
    assert judged(name, counts)[0] is passed


def test_a_corpus_that_holds_fewer_says_how_many():
    passed, note = judged("A1", _a1(3, 3, ended="stopped after 40 copies"))
    assert passed is True
    assert "open_ended, n below 20: 3 (stopped after 40 copies)" in note
    assert "n below 20" not in judged("A1", _a1())[1]


def test_what_was_not_measured_is_not_passed_and_what_failed_stays_failed():
    passed, note = judged("A1", _a1(), missing=["value_conflict: no tables"])
    assert passed is None and "value_conflict: no tables" in note
    assert judged("A1", _a1(found=1), missing=["x"])[0] is False
    assert judged("A1", _a1(), only=("open_ended",))[0] is None
    # an error that a probe listed counts even when no number shows it
    assert judged("R1", {}, failed=1)[0] is False
    passed, note = judged("A1", _a1(), n=2)
    assert "n 2" in note


def test_the_sizes_and_the_seed_are_those_of_the_spec():
    o = Options()
    assert (o.n, o.removed, o.leaks, o.expected, o.only) == (20, 40, 500, (15, 11), ())
    assert o.tuning == "committed" and phase6.SEED6 == 20261228
    assert phase6.CRITERIA == ("A1", "A2", "A3", "A4", "A5", "R1", "R2", "R3", "N1", "S1", "S2",
                               "T1")


def test_a_probe_that_breaks_down_fails_and_one_asked_wrongly_is_an_error(probe_env, tmp_path,
                                                                         monkeypatch):
    path, opts = probe_env("gov")

    def boom(*a):
        raise RuntimeError("the text of a document")

    monkeypatch.setattr(curation, "known", boom)
    r, = run_criterion("A3", path, tmp_path, options=opts)
    assert r.passed is False and "RuntimeError" in r.note
    assert "the text of a document" not in json.dumps(dataclasses.asdict(r))
    assert "the text of a document" in json.dumps(listed(tmp_path, "A3", "gov"))
    with pytest.raises(ProbeError, match="no criterion"):
        run_criterion("Z9", path, tmp_path)
    (tmp_path / "T1-gov").mkdir()
    (tmp_path / "T1-gov" / "mine").write_text("x")
    with pytest.raises(ProbeError, match="not made by these probes"):
        run_criterion("T1", path, tmp_path, options=opts)
    assert (tmp_path / "T1-gov" / "mine").exists()


def test_other_errors_have_to_be_described(probe_env, tmp_path, monkeypatch):
    """A3: an error that is none of the known ones is no failure, and no pass until somebody has
    said what it is."""
    from adr_store.curation.checks import CHECKS

    path, opts = probe_env("gov")
    opts = dataclasses.replace(opts, expected=(1, 1))
    real = CHECKS["open_ended"]
    monkeypatch.setitem(CHECKS, "version_overlap", lambda ctx: [
        f.model_copy(update={"finding_id": "a" * 64, "check": "version_overlap"})
        for f in real(ctx)])
    r, = run_criterion("A3", path, tmp_path, options=opts)
    assert r.passed is None and r.counts["other_errors"] == 1
    said = tmp_path / "said.json"
    said.write_text(json.dumps({"a" * 64: " "}))
    opts = dataclasses.replace(opts, described=said)
    assert run_criterion("A3", path, tmp_path, options=opts)[0].passed is None
    said.write_text(json.dumps({"a" * 64: "both versions are in force until May"}))
    assert run_criterion("A3", path, tmp_path, options=opts)[0].passed is True


# -- only scratch copies are written to ------------------------------------------------------------

def test_nothing_is_decided_or_applied_on_a_store_that_is_no_scratch_copy(probe_env):
    path, opts = probe_env("gov")
    c = cs.Copy(path, "gov", opts.directory, opts.policy)
    p = cs.draft("review", {"unit_id": "x"}, {"owner": "a", "reviewed_at": None,
                                              "review_due": None})
    before = phase6.fingerprint(path)
    for run in (lambda: cs.apply(c, opts), lambda: cs.file_proposal(c, p),
                lambda: cs.decided(c, "0" * 64), lambda: cs.forget_builds(path),
                lambda: cs.put_in_force(path, None), lambda: cs.build_all(path, None, opts),
                lambda: curation.remove_terms_and_provisions(path, 2, 1),
                lambda: cs.command("curate", "list", "--store", path)):
        with pytest.raises(ProbeError, match="not a scratch copy"):
            run()
    assert phase6.fingerprint(path) == before


def test_leak_probes_gives_the_counts(probe_env, tmp_path):
    path, opts = probe_env("gov")
    counts = curation.leak_probes(path, tmp_path, 10, opts=opts)
    assert {f: r["n"] for f, r in counts["families"].items()} == dict.fromkeys(
        curation_leaks.FAMILIES, 2)
    assert curation.leak_probes is curation_leaks.leak_probes


# -- the rows of the retrieval runs ----------------------------------------------------------------

@pytest.mark.parametrize("systems,changes,passed", [
    (("p4-units", "p2-default"), {}, True), (("p4-units",), {}, None), ((), {}, None),
    (("p4-units", "p2-default"), {"ranked": ["y", "x"]}, False)])
def test_the_rows_before_and_after_are_compared_but_for_the_handle(systems, changes, passed,
                                                                   probe_env, tmp_path):
    path, opts = probe_env("gov")
    opts = dataclasses.replace(opts, rows=tuple(
        run_pair(tmp_path / "runs", s, **changes) for s in systems))
    r, = run_criterion("R1", path, tmp_path / "scratch", options=opts)
    assert r.passed is passed, r.note
    if passed is None:
        assert "not run" in r.note


def test_two_runs_that_are_not_one_before_and_after_are_refused(probe_env, tmp_path):
    path, opts = probe_env("gov")
    a, b = run_pair(tmp_path / "runs", "p4-units")
    c, _ = run_pair(tmp_path / "runs", "p2-default")
    for pair in ((a, a), (a, c), (a, tmp_path)):
        with pytest.raises(ProbeError):
            run_criterion("R1", path, tmp_path / "s", options=dataclasses.replace(
                opts, rows=(pair,), only=("rows",)))


# -- the results -----------------------------------------------------------------------------------

def _texts(path: Path) -> set[str]:
    """The ids of a store, and the titles and quotes of its units."""
    store = Store.open(path)
    units = load_units(path, load_units_manifest(path, read_units_head(path)))
    return {*store.doc_ids(), *(d[:12] for d in store.doc_ids()), store.snapshot_id,
            *(u.unit_id for u in units), *(u.canonical_ref for u in units),
            *(u.title for u in units if len(u.title) > 6)}


@pytest.mark.parametrize("name", ["research", "bench"])
@pytest.mark.parametrize("criterion", ["A1", "A2", "S1", "T1"])
def test_results_hold_no_ids_or_text(criterion, name, probe_env, tmp_path, monkeypatch, capsys):
    path, opts = probe_env(name)
    monkeypatch.setattr(cs, "Options", lambda **kw: dataclasses.replace(opts, tuning="lexical"))
    main(["curation", "--criterion", criterion, "--store", str(path), "--scratch",
          str(tmp_path / "scratch"), "--out", str(tmp_path / "out")])
    out = capsys.readouterr()
    file, = (tmp_path / "out").glob("*/*")
    assert file.name == "curation.json"
    printed = (out.out + out.err).replace(str(tmp_path), "")
    for text in _texts(path):
        assert text not in file.read_text() and text not in printed, text


def test_what_looks_like_an_id_is_not_written(tmp_path):
    ok = Result("A1", "gov", True, {"n": 1, "tuning": {"sha256": "ab" * 32}}, "")
    data = json.loads(write_results([ok], tmp_path).read_text())
    assert data["results"] == [dataclasses.asdict(ok)]
    for counts, note in (({"x": "ab" * 32}, ""), ({"ab" * 8: 1}, ""), ({"x": ["concept/a"]}, ""),
                         ({}, f"of {'0' * 12}")):
        with pytest.raises(ValueError, match="only totals"):
            write_results([Result("A1", "gov", True, counts, note)], tmp_path)


def test_what_the_pdf_reader_warns_of_is_not_printed(probe_env, tmp_path, monkeypatch, caplog):
    """R2 and A5 read raw documents again; the warnings of the reader quote the file."""
    of = Store.open(probe_env("research")[0])
    real, log = curation_fresh.extract_text, logging.getLogger("pypdf")

    def warns(data, fmt):
        log.warning("words of the document")
        return real(data, fmt)

    monkeypatch.setattr(curation_fresh, "extract_text", warns)
    before = log.level
    curation_fresh.ingest(Store.create(tmp_path / "again"), of, of.doc_ids()[0])
    assert [r for r in caplog.records if r.name == "pypdf"] == [] and log.level == before


# -- the command -----------------------------------------------------------------------------------

@pytest.fixture
def command(probe_env, tmp_path, monkeypatch):
    """`command(criterion, *args)`: the exit code of `adr-eval curation` on the gov fixture, whose
    criteria all give `passed` (default True)."""
    path, _ = probe_env("gov")

    def run(criterion="T1", *args, passed=True, then=lambda: None, store=path):
        def measure(name, store_path, scratch, seed, *, options):
            then()
            return [Result(name, "gov", passed, {"failures": 0, "options": repr(options.tuning)},
                           "")]

        monkeypatch.setattr(phase6, "run_criterion", measure)
        return main(["curation", "--criterion", criterion, "--store", str(store), "--scratch",
                     str(tmp_path / "scratch"), "--out", str(tmp_path / "out"), *args])

    return run


@pytest.mark.parametrize("passed,code", [(True, 0), (False, 1), (None, 1)])
def test_the_exit_code_is_0_only_when_the_criterion_passed(passed, code, command):
    assert command(passed=passed) == code


@pytest.mark.parametrize("change", ["curation", "log", "HEAD", "a new file", "a time"])
def test_command_fails_if_the_real_store_changed(change, command, probe_env, tmp_path, capsys):
    import os
    import shutil

    path = tmp_path / "store"
    shutil.copytree(probe_env("gov")[0], path)
    (path / "curation").mkdir()
    (path / "curation" / "gaps.jsonl").write_text("a\n")

    def same_size_and_time(file: Path) -> None:
        st, data = file.stat(), file.read_bytes()
        file.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        os.utime(file, ns=(st.st_atime_ns, st.st_mtime_ns))

    def then():
        if change == "curation":
            same_size_and_time(path / "curation" / "gaps.jsonl")
        elif change == "log":
            (path / "log").mkdir(exist_ok=True)
            (path / "log" / "retrieval.jsonl").write_text("{}\n")
        elif change == "HEAD":
            same_size_and_time(path / "units" / "HEAD")
        elif change == "a new file":
            (path / "units" / "x").write_text("")
        else:
            os.utime(path / "snapshots" / next((path / "snapshots").iterdir()).name, ns=(1, 1))

    assert command(store=path) == 0
    assert command(store=path, then=then) == 1
    assert "THE STORE CHANGED" in capsys.readouterr().err


def test_the_command_refuses_what_it_cannot_measure(command, tmp_path, probe_env, capsys):
    path = probe_env("gov")[0]
    assert command(store=tmp_path / "none") == 2
    assert "no store" in capsys.readouterr().err
    assert command("T1", "--scratch", str(path / "scratch")) == 2
    assert "inside or above the store" in capsys.readouterr().err
    assert not (path / "scratch").exists()
    with pytest.raises(SystemExit):
        main(["curation", "--criterion", "A9"])


@pytest.fixture
def other_store(tmp_path):
    """A store that nobody asked to measure."""
    path = tmp_path / "stores" / "other"
    Store.create(path)
    (path / "curation").mkdir()
    return path


@pytest.mark.parametrize("option", ["--scratch", "--out"])
@pytest.mark.parametrize("where", ["the store", "its curation/", "a new directory in it",
                                   "above it", "through ..", "through a link", "a link inside",
                                   "a link to its curation/ inside"])
def test_nothing_is_written_inside_or_above_any_store(option, where, command, other_store,
                                                      tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "link").symlink_to(other_store)
    path = {"the store": other_store, "its curation/": other_store / "curation",
            "a new directory in it": other_store / "a" / "b", "above it": other_store.parent,
            "through ..": root / ".." / "stores" / "other" / "x",
            "through a link": tmp_path / "link" / "curation"}.get(where, root)
    if where == "a link inside":
        (root / "x").symlink_to(other_store)
    elif where == "a link to its curation/ inside":
        (root / "x").symlink_to(other_store / "curation")
    before = phase6.fingerprint(tmp_path)
    assert command("T1", option, str(path)) == 2
    assert f"{option} {path} is inside or above the store {other_store}" in capsys.readouterr().err
    assert phase6.fingerprint(tmp_path) == before


@pytest.mark.parametrize("option", ["--scratch", "--out"])
def test_nothing_is_written_where_a_link_of_the_measured_store_leads(option, command, probe_env,
                                                                     tmp_path, capsys):
    import shutil

    path, away = tmp_path / "store", tmp_path / "elsewhere"
    shutil.copytree(probe_env("gov")[0], path)
    away.mkdir()
    (path / "curation").symlink_to(away)
    for d in (away, away / "x"):
        assert command("T1", option, str(d), store=path) == 2
        assert "is inside or above the store" in capsys.readouterr().err
    assert not list(away.iterdir())


def test_the_copies_of_the_probes_are_no_store_that_is_in_the_way(command, tmp_path, probe_env):
    """A run beside this one, or one before with --keep, in the same --scratch."""
    with cs.workspace(tmp_path / "scratch", "A1-gov", True) as work:
        Store.create(work / "copy")
        assert command() == 0
    assert command() == 0


def test_a_fingerprint_covers_every_file_through_links(tmp_path):
    import os

    store, away = tmp_path / "store", tmp_path / "away"
    for d in (store / "docs", away):
        d.mkdir(parents=True)
    (store / "docs" / "a").write_text("a")
    (away / "b").write_text("b")
    (store / "link").symlink_to(away)
    (store / "file").symlink_to(away / "b")
    (store / "docs" / "loop").symlink_to(store)
    before = phase6.fingerprint(store)
    assert {"docs/a", "link/b", "file"} <= before.keys()
    for file, names in ((store / "docs" / "a", {"docs/a"}), (away / "b", {"link/b", "file"})):
        st = file.stat()
        file.write_text("x")        # as long, and with the same time
        os.utime(file, ns=(st.st_atime_ns, st.st_mtime_ns))
        after = phase6.fingerprint(store)
        assert {k for k in before if before[k] != after[k]} == names
        before = after


def test_what_libraries_log_is_not_printed(command, caplog):
    log = logging.getLogger("some library")
    assert command(then=lambda: log.warning("words of a document")) == 0
    assert not caplog.records
    log.warning("afterwards")
    assert [r.message for r in caplog.records] == ["afterwards"]


def test_a_store_that_the_results_change_is_reported(command, probe_env, tmp_path, monkeypatch,
                                                     capsys):
    """The last thing that is compared, after the results are written."""
    import shutil

    path = tmp_path / "store"
    shutil.copytree(probe_env("gov")[0], path)
    real = phase6.write_results

    def writes(results, out):
        (path / "units" / "x").write_text("")
        return real(results, out)

    monkeypatch.setattr(phase6, "write_results", writes)
    assert command(store=path) == 1
    assert "THE STORE CHANGED" in capsys.readouterr().err


def test_the_command_measures_a_criterion(probe_env, tmp_path, capsys):
    """The whole way, with a criterion that only reads."""
    path, _ = probe_env("gov")
    code = main(["curation", "--criterion", "A3", "--store", str(path), "--tuning", "lexical",
                 "--scratch", str(tmp_path / "s"), "--out", str(tmp_path / "o")])
    assert code == 1        # the fixtures hold one known fault of each kind, not 15 and 11
    out = capsys.readouterr().out
    assert "A3 gov: FAILED" in out and '"tuning": "lexical"' in out
    result, = json.loads(next((tmp_path / "o").glob("*/*")).read_text())["results"]
    assert result["counts"]["dead_reference"]["known"] == 1 and result["passed"] is False
