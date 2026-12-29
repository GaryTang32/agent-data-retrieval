"""`adr gaps`: lookups that found nothing, reported gaps and source requests (Phase 6 spec §6, §9;
criteria S1 and S2)."""

import json
import os
import re
import subprocess
import sys
import threading
from collections import OrderedDict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from adr_eval.probes import curation_faults as cf
from adr_store import acl, cli, cli_curation
from adr_store import applicability as ap
from adr_store.curation import gaps as cg
from adr_store.curation import model as cm
from adr_store.curation.audit import caller_of
from adr_store.curation.checks import load_audit_ctx
from adr_store.curation.gaps import (
    KEY_MAX,
    GapReport,
    add_reported,
    add_request,
    gap_report,
    gaps_path,
    miss_key,
)
from adr_store.curation.shape import CurationError, escaped
from adr_store.curation.state import Base, Ids, move, serving
from adr_store.store import Store, StoreError
from adr_store.tools import UNKNOWN_PROCEDURE, UNKNOWN_RULE, ToolError, Tools
from adr_store.units import tools_units
from tests.store import curation_fixtures as cx
from tests.store import test_curation_audit as ta
from tests.store import units_fixtures as uf
from tests.store.test_curation_audit import ANN, FAULTS, STEWARD, put_in_force, set_stewards, sync
from tests.store.test_curation_checks_a import tree
from tests.store.test_curation_proposals import not_a_steward

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy
more_research, full_copy, references = ta.more_research, ta.full_copy, ta.references

BOB = "user:acme-1"
GONE, GONE_TOO = "user:gone", "user:gone-too"
NOW = datetime(2026, 12, 28, 12, 30, tzinfo=UTC)
HIDES = ta.hidden_docs("gov", "irm")        # the IRM chapter and both versions of 47 CFR 73
CARD, IRM = "33 CFR 117.5(p1)", "IRM 21.4.1.3.1"
IRM_TOO = "IRM 21.4.1.3.2"
CONTROL = "\x1b[31mred\x9b1m\u202egnp\nmissing: 0\r\u2028next"


@pytest.fixture
def path(gov_store_copy) -> Path:
    """A gov store that everyone sees whole, with one steward."""
    sync(gov_store_copy)
    set_stewards(gov_store_copy, STEWARD)
    return gov_store_copy


@pytest.fixture
def hiding(gov_store_copy) -> Path:
    """The same, where `ANN` and `BOB` do not see `HIDES`."""
    sync(gov_store_copy, HIDES)
    set_stewards(gov_store_copy, STEWARD)
    return gov_store_copy


def ask(path: Path, who: str | None, tool: str, *args, **kw) -> bool:
    """Make the lookup, which is logged; whether it was not refused."""
    try:
        getattr(Tools(path, acl=who is not None, caller=who), tool)(*args, **kw)
    except ToolError:
        return False
    return True


def report(path: Path, who: str | None = None, since=None, until=None) -> GapReport:
    return gap_report(path, caller_of(path, who), since=since, until=until)


def by_key(r: GapReport) -> dict[tuple[str, str], cg.Gap]:
    return {(g.tool, g.key): g for g in r.lookups}


def states(r: GapReport) -> dict[str, tuple[str, str]]:
    return {g.key: (g.state, g.section) for g in r.lookups}


def gaps(capsys, path: Path, *args: str) -> tuple[int, str, str]:
    code = cli.main(["gaps", "--store", str(path), *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def log_of(path: Path) -> Path:
    return path / "log" / "retrieval.jsonl"


def line(term: str = "nothing", who: str | None = ANN, at: str = "2026-12-01T10:00:00+00:00",
         **more) -> bytes:
    """A log line of a `define` that found nothing."""
    return (json.dumps({"time": at, "tool": "define", "caller": who, "results": [],
                        "args": {"term": term, "context": None, "as_of": None,
                                 "include_superseded": False}} | more) + "\n").encode()


def put_log(path: Path, *lines: bytes) -> None:
    log_of(path).write_bytes(b"".join(lines))


def without(path: Path, *terms: str) -> list:
    """Take the concepts of these labels out of the scratch copy's units; the units as they
    were."""
    units = load_audit_ctx(path, docs=None, as_of=ta.DAY).units
    left = [u for u in units if u.type != "concept" or u.body["pref_label"] not in terms]
    assert len(left) < len(units)
    cf.copies.repoint(path, units=left)
    return units


def proposal(kind: str, target: dict, change: dict, gap: str) -> cm.Proposal:
    return cm.Proposal(format_version="0.1", kind=kind, target=target, change=change, evidence=[],
                       answers=gap, proposer=ANN, via="cli", proposed_at="2026-12-28T10:00:00Z",
                       reason="x")


# -- lookups that found nothing --------------------------------------------------------------------

def test_misses_of_each_tool_are_grouped_by_normalised_key(path):
    put_log(path)
    assert ask(path, ANN, "define", "  Tide   GATE. ")
    assert ask(path, BOB, "define", "tide gate", context="33 CFR 117.5")
    assert ask(path, None, "define", "tide-gate")
    assert ask(path, ANN, "define", "Blanketing")               # found: no gap
    for who, rule in ((ANN, "§ 117.7777 (a)"), (ANN, "33 CFR 117.7777(a)"), (BOB, "no  rule")):
        assert not ask(path, who, "rule_lookup", rule_id=rule)
    assert ask(path, ANN, "rule_lookup", rule_id=CARD)
    assert not ask(path, ANN, "procedure_lookup", id="IRM 99.9")
    assert not ask(path, ANN, "query_table", "no_table")
    assert not ask(path, ANN, "query_table", "fr_documents", {"colour__in": ["red"]})
    assert not ask(path, BOB, "query_table", "fr_documents", op="lookup", fields=["colour"])
    assert not ask(path, BOB, "query_table", "fr_documents", {"title__is": "x"})    # an operator
    r = report(path)
    found = by_key(r)
    assert {k: (g.count, g.callers) for k, g in found.items()} == {
        ("define", "tide gate"): (2, 2), ("define", "tide-gate"): (1, 1),
        ("rule_lookup", "33 CFR 117.7777(a)"): (2, 1), ("rule_lookup", "no rule"): (1, 1),
        ("procedure_lookup", "IRM 99.9"): (1, 1), ("query_table", "no_table"): (1, 1),
        ("query_table", "fr_documents.colour"): (2, 2)}
    assert {(g.state, g.section) for g in r.lookups} == {("open", "missing")}
    assert (r.open, r.total, r.malformed, r.failed, r.refused) == (7, 7, 0, 0, 0)
    times = [json.loads(x)["time"] for x in log_of(path).read_bytes().splitlines()]
    tide = found["define", "tide gate"]
    assert [datetime.fromisoformat(t) for t in (tide.first, tide.last)] == [
        datetime.fromisoformat(t) for t in times[:2]]
    assert tide.example == {"term": "tide gate", "context": "33 CFR 117.5", "as_of": None,
                            "include_superseded": False}
    assert len({g.gap_id for g in r.lookups}) == 7
    assert all(re.fullmatch("[0-9a-f]{64}", g.gap_id) for g in r.lookups)


_RULE, _TABLE = {"rule_id": "117.9"}, {"table": "papers"}
MISSES = {
    "a term": ({"args": {"term": "Tide Gate"}}, ("define", "tide gate")),
    "a term of punctuation": ({"args": {"term": " §§ "}}, ("define", "§§")),
    "a term that folds to nothing": ({"args": {"term": "?!"}}, ("define", "?!")),
    "a blank term": ({"args": {"term": " \n"}}, None),
    "a term that was found": ({"args": {"term": "x"}, "results": ["concept/x"]}, None),
    "a refused term": ({"args": {"term": "x"}, "error": "access denied (F4): no"}, None),
    "a term of another type": ({"args": {"term": 5}}, None),
    "no term": ({"args": {}}, None),
    "no results field": ({"args": {"term": "x"}, "results": None}, None),
    "args of another type": ({"args": ["term"]}, None),
    "half a surrogate pair": ({"args": {"term": "\ud800"}}, None),
    "a rule": ({"tool": "rule_lookup", "args": _RULE, "error": UNKNOWN_RULE},
               ("rule_lookup", "33 CFR 117.9")),
    "a malformed rule id": ({"tool": "rule_lookup", "args": {"rule_id": " rule  A "},
                             "error": UNKNOWN_RULE}, ("rule_lookup", "rule A")),
    "a rule that was found": ({"tool": "rule_lookup", "args": _RULE, "results": ["x"]}, None),
    "a rule refused for its part": ({"tool": "rule_lookup", "args": _RULE, "error": "bad part"},
                                    None),
    "a question about rules": ({"tool": "rule_lookup", "args": {"query": "x", "rule_id": None}},
                               None),
    "a procedure": ({"tool": "procedure_lookup", "args": {"id": "IRM 9.9"},
                     "error": UNKNOWN_PROCEDURE}, ("procedure_lookup", "IRM 9.9")),
    "a task": ({"tool": "procedure_lookup", "args": {"task": "x", "id": None}}, None),
    "a table": ({"tool": "query_table", "args": {"table": "none"},
                 "error": "unknown table 'none'"}, ("query_table", "none")),
    "a field": ({"tool": "query_table", "args": _TABLE, "error":
                 "unknown column 'x' in table papers"}, ("query_table", "papers.x")),
    "a field with a quote in it": (
        {"tool": "query_table", "args": _TABLE, "error":
         f"unknown column {chr(39) + ' in table papers'!r} in table papers"},
        ("query_table", "papers.' in table papers")),
    "a field that is no text": ({"tool": "query_table", "args": _TABLE, "error":
                                 "unknown column 5 in table papers"}, None),
    "a field that is code": ({"tool": "query_table", "args": _TABLE, "error":
                              "unknown column exit() in table papers"}, None),
    "a table that is no text": ({"tool": "query_table", "args": {"table": 5},
                                 "error": "unknown table 5"}, None),
    "an operator": ({"tool": "query_table", "args": _TABLE, "error":
                     "unknown operator 'is' in 'title__is'"}, None),
    "an error of another type": ({"tool": "query_table", "args": _TABLE, "error": ["x"]}, None),
    "another tool": ({"tool": "search", "args": {"query": "x"}}, None),
    "no tool": ({"tool": None, "args": {}}, None),
}


@pytest.mark.parametrize("case", MISSES)
def test_what_is_a_miss(case):
    fields, key = MISSES[case]
    assert miss_key({"tool": "define", "results": []} | fields) == key


def test_a_long_key_is_cut_and_stays_its_own():
    one, two = (miss_key({"tool": "define", "results": [], "args": {"term": "a" * 10**5 + x}})
                for x in "bc")
    assert one[1] != two[1] and one[1][:KEY_MAX] == two[1][:KEY_MAX] == "a" * KEY_MAX
    assert len(one[1]) < KEY_MAX + 100
    whole = "a" * KEY_MAX
    assert miss_key({"tool": "define", "results": [], "args": {"term": whole}})[1] == whole


def test_free_text_questions_are_not_gaps(path):
    put_log(path)
    for tool, args in (("rule_lookup", {"query": "zzqx"}), ("procedure_lookup", {"task": "zzqx"}),
                       ("unit_search", {"query": "zzqx"}), ("grep", {"pattern": "zzqx"}),
                       ("search", {"query": "zzqx"})):
        assert ask(path, ANN, tool, **args), tool
    assert ask(path, ANN, "define", "zzqx")
    assert set(by_key(report(path))) == {("define", "zzqx")}


def test_gap_closes_when_the_term_is_added_and_the_log_only_grew(path):
    units = without(path, "Blanketing", "Daytime")
    put_log(path)
    for term in ("Blanketing", "blanketing", "Daytime", "Tide gate"):
        ask(path, ANN, "define", term)
    log = log_of(path).read_bytes()
    before = report(path, STEWARD)
    assert states(before) == {k: ("open", "missing") for k in ("blanketing", "daytime",
                                                               "tide gate")}
    assert (before.open, before.total) == (3, 3)
    cf.copies.repoint(path, units=[u for u in units if u.type != "concept"
                                   or u.body["pref_label"] != "Daytime"])
    ask(path, ANN, "define", "Blanketing")
    after = report(path, STEWARD)
    assert states(after) == states(before) | {"blanketing": ("closed", "missing")}
    assert (after.open, after.total) == (2, 3)
    assert by_key(after)["define", "blanketing"].count == 2
    assert log_of(path).read_bytes().startswith(log)


def listing(path: Path) -> dict[str, tuple]:
    """Every file and directory of the store with its size, times and content."""
    return {str(p.relative_to(path)): (p.stat().st_mtime_ns, p.stat().st_ctime_ns, p.stat().st_ino,
                                       p.stat().st_size, p.read_bytes() if p.is_file() else None)
            for p in [path, *path.rglob("*")]}


def test_running_the_report_appends_no_log_line(hiding, capsys):
    path = hiding
    for who in (ANN, None):
        ask(path, who, "define", "Blanketing")
        ask(path, who, "define", "tide gate")
        ask(path, who, "rule_lookup", rule_id="117.7777")
        ask(path, who, "procedure_lookup", id=IRM)
        ask(path, who, "query_table", "fr_documents", {"colour": 1})
    before = listing(path)
    for who in ((), ("--as", ANN), ("--as", STEWARD)):
        for args in ((), ("--json",), ("--since", "2026-01-01", "--until", "2099-01-01")):
            code, out, err = gaps(capsys, path, *who, *args)
            assert (code, err) == (0, "") and "tide gate" in out
    assert listing(path) == before


def test_the_lookup_is_run_without_its_handle_and_what_the_tool_does_not_know(path):
    handle = {"snapshot": "0" * 64}
    put_log(path, line("Blanketing", None, handle=handle, args={
        "term": "Blanketing", "handle": handle, "unknown": 1}))
    r = report(path)
    assert states(r) == {"blanketing": ("closed", "missing")}
    assert r.lookups[0].example == {"term": "Blanketing"}


DATED = {"as_of": "1999-01-01"}         # before anything was in force
FILTERED = {
    "define": (("Blanketing",), DATED, "blanketing"),
    "rule_lookup": ((), {"rule_id": CARD, "part": "33 CFR 118"}, CARD),
    "procedure_lookup": ((), {"id": IRM} | DATED, IRM)}


@pytest.mark.parametrize("tool", FILTERED)
@pytest.mark.parametrize("who", [None, ANN])
def test_a_miss_for_its_date_or_part_alone_is_no_gap_of_the_store(who, tool, path, capsys):
    put_log(path)
    args, kw, key = FILTERED[tool]
    ask(path, who, tool, *args, **kw)
    ask(path, who, "define", "weir", **DATED)       # not there at any date
    ask(path, who, "rule_lookup", rule_id="33 CFR 117.7777", part="33 CFR 118")
    want = {key: ("open", "filtered"), "weir": ("open", "missing"),
            "33 CFR 117.7777": ("open", "missing")}
    gap = by_key(report(path))[tool, key].gap_id
    add_request(path, caller_of(path, STEWARD), gap, "an older one", datetime.now(UTC))
    for reader in {None, STEWARD, who}:
        r = report(path, reader)
        assert states(r) == want and (r.open, r.total) == (2, 2)
        assert [(q.state, q.section) for q in r.requests] == [("open", "filtered")]
        as_ = () if reader is None else ("--as", reader)
        out = gaps(capsys, path, *as_)[1]
        head, rest = out.split("\nfiltered: 1 (in the store, but not for the date or part asked "
                               "for; not in the rate)\n")
        assert key not in head and key in rest and "2 of 2" in head
        assert "open: in the store, but not for the date or part asked for" in rest.split(
            "source requests: 1")[1]
        data = json.loads(gaps(capsys, path, *as_, "--json")[1])
        assert {g["key"]: g["section"] for g in data["lookups"]} == {
            k: section for k, (_, section) in want.items()}
        assert [q["section"] for q in data["requests"]] == ["filtered"]


@pytest.mark.parametrize("tool", FILTERED)
def test_a_dated_miss_of_a_hidden_document_is_access_for_who_sees_all_gaps(
        tool, gov_store_copy, capsys):
    """For the caller it is an ordinary miss: a filtered one would tell that it is there."""
    path = gov_store_copy
    args, kw, key = FILTERED[tool]
    sync(path, HIDES | {u.doc_id for u in load_audit_ctx(path, docs=None, as_of=ta.DAY).units
                        if u.canonical_ref == CARD})
    set_stewards(path, STEWARD)
    put_log(path)
    ask(path, ANN, tool, *args, **kw)
    ask(path, ANN, "define", "weir", **DATED)
    for reader in (STEWARD, None):
        r = report(path, reader)
        assert states(r) == {key: ("open", "access"), "weir": ("open", "missing")}
        assert (r.open, r.total) == (1, 1)
    r = report(path, ANN)
    assert states(r) == {key: ("open", "missing"), "weir": ("open", "missing")}
    assert (r.open, r.total) == (2, 2)
    for more in ((), ("--json",)):
        assert not re.search("access|filtered|not for the date",
                             gaps(capsys, path, "--as", ANN, *more)[1])


def test_a_dated_miss_of_callers_who_are_gone_is_access_too(path):
    put_log(path, line("x", GONE, args={"term": "Blanketing"} | DATED))
    assert states(report(path, STEWARD)) == {"blanketing": ("open", "access")}


def test_a_lookup_that_cannot_be_run_outweighs_the_date_of_another(path, monkeypatch):
    dated = {"args": {"term": "Blanketing"} | DATED}
    put_log(path, line(who=STEWARD, **dated), line(who=BOB, **dated))
    assert states(report(path)) == {"blanketing": ("open", "filtered")}
    _refuse_to(monkeypatch, BOB)
    r = report(path)
    assert states(r) == {"blanketing": ("open", "missing")} and (r.failed, r.open) == (1, 1)


def _refuse_to(monkeypatch, *names: str) -> None:
    """Make `define` fail for these callers, as an unexpected error."""
    real = Tools._units
    monkeypatch.setattr(Tools, "_units", lambda self, fields: 1 / 0 if self.caller in names
                        else real(self, fields))


MANY = {        # who made the lookup, in which order; the state, the section and `failed`
    "all find it": ([STEWARD, None], "closed", "missing", 0),
    "the last finds it": ([ANN, STEWARD], "open", "access", 0),
    "the first finds it": ([STEWARD, ANN], "open", "access", 0),
    "the operator finds it": ([ANN, None], "open", "access", 0),
    "the last is gone": ([STEWARD, GONE], "closed", "missing", 0),
    "the first is gone": ([GONE, STEWARD], "closed", "missing", 0),
    "one is gone, one misses": ([GONE, ANN], "open", "access", 0),
    "all are gone": ([GONE, GONE_TOO], "open", "access", 0),
    "one cannot be run": ([BOB, STEWARD], "open", "missing", 1),
    "one cannot be run, one misses": ([BOB, ANN], "open", "access", 1),
    "one cannot be run, one is gone": ([GONE, BOB], "open", "missing", 1)}


@pytest.mark.parametrize("case", MANY)
def test_a_gap_closes_when_each_caller_who_resolves_finds_it(case, hiding, monkeypatch):
    callers, state, section, failed = MANY[case]
    put_log(hiding, *(line(f"Blanketing{'.' * k}", who, at=f"2026-12-0{k}T10:00:00+00:00")
                      for k, who in enumerate(callers, 1)))
    _refuse_to(monkeypatch, BOB)
    r = report(hiding, STEWARD)
    assert states(r) == {"blanketing": (state, section)} and r.failed == failed
    assert (r.lookups[0].count, r.lookups[0].callers) == (2, 2)
    assert r.lookups[0].example["term"] == "Blanketing.."
    assert (r.open, r.total) == ((0 if state == "closed" else 1, 1) if section == "missing"
                                 else (0, 0))


def test_the_last_lookup_of_each_caller_counts(path):
    old = {"args": {"term": "Blanketing"} | DATED}
    first, last = "2026-12-01T10:00:00+00:00", "2026-12-02T10:00:00+00:00"
    put_log(path, line(at=first, **old), line("Blanketing", at=last), line("Blanketing", BOB))
    assert states(report(path)) == {"blanketing": ("closed", "missing")}
    # found by one, and by the other but for the date
    put_log(path, line("Blanketing", at=first), line(at=last, **old), line("Blanketing", BOB))
    assert states(report(path)) == {"blanketing": ("open", "filtered")}


def test_one_lookup_of_many_callers_is_run_once_over_all_documents(hiding, monkeypatch):
    put_log(hiding, *(line("Blanketing", who) for who in (ANN, BOB) for _ in range(5)))
    real, calls = Tools.define, []
    monkeypatch.setattr(Tools, "define", lambda self, *a, **kw: (
        calls.append(self.caller), real(self, *a, **kw))[1])
    assert states(report(hiding, STEWARD)) == {"blanketing": ("open", "access")}
    assert calls == [ANN, BOB, None]


def test_running_a_lookup_again_looks_for_no_label_like_it(path, monkeypatch):
    """It would take minutes for one term of a million characters."""
    put_log(path, line("tide gate"))
    monkeypatch.setattr(tools_units, "edit_distance", lambda a, b: 1 / 0)
    r = report(path)
    assert states(r) == {"tide gate": ("open", "missing")} and r.failed == 0


# -- who sees what (S1) ----------------------------------------------------------------------------

def test_caller_sees_only_their_own_and_a_hidden_hit_as_an_ordinary_miss(hiding, capsys):
    path = hiding
    put_log(path)
    for who, term in ((ANN, "Blanketing"), (ANN, "tide gate"), (BOB, "tide gate"),
                      (BOB, "lock gate"), (None, "weir")):
        ask(path, who, "define", term)
    assert not ask(path, ANN, "procedure_lookup", id=IRM)
    r = report(path, ANN)
    assert {k: (g.state, g.section, g.count, g.callers) for k, g in by_key(r).items()} == {
        k: ("open", "missing", 1, 1) for k in (
            ("define", "blanketing"), ("define", "tide gate"), ("procedure_lookup", IRM))}
    assert (r.open, r.total, r.malformed, r.failed, r.refused) == (3, 3, None, None, None)
    for args in ((), ("--json",)):
        code, out, err = gaps(capsys, path, "--as", ANN, *args)
        assert (code, err) == (0, "") and "blanketing" in out
        assert not re.search("access|hidden|malformed|failed|refused|lock gate|weir", out)


def _stamp(path: Path) -> None:
    """Give the lines of the log fixed times: the k-th of a caller k minutes after ten."""
    seen: dict = {}
    lines = []
    for x in log_of(path).read_bytes().splitlines():
        entry = json.loads(x)
        k = seen[entry["caller"]] = seen.get(entry["caller"], 0) + 1
        lines.append(json.dumps(entry | {"time": f"2026-12-01T10:{k:02}:00+00:00"}) + "\n")
    log_of(path).write_text("".join(lines))


def _made_by_ann(path: Path) -> str:
    """The lookups and the reported gap of `ANN`, in a store of all documents or of hers; the id
    of the reported gap."""
    for term in ("Blanketing", "Daytime", "tide gate", "Blanketing", "Waterway"):
        ask(path, ANN, "define", term)
    for rule in (CARD, "47 CFR 73.14", "33 CFR 117.7777"):
        ask(path, ANN, "rule_lookup", rule_id=rule)
    assert not ask(path, ANN, "rule_lookup", rule_id="33 CFR 117.5", **DATED)
    assert not ask(path, ANN, "procedure_lookup", id=IRM_TOO, **DATED)      # hidden from her
    for id_ in (IRM, "IRM 99.9"):
        assert not ask(path, ANN, "procedure_lookup", id=id_)
    ask(path, ANN, "query_table", "fr_documents", {"colour": 1})
    with log_of(path).open("ab") as f:      # one that is there by now
        f.write(line(tool="rule_lookup", args={"rule_id": CARD}, error=UNKNOWN_RULE))
    return add_reported(path, ANN, "What is blanketing?", ["define"], NOW)


@pytest.mark.parametrize("stewards", ["none ask", "a steward asks"])
def test_callers_report_equals_that_of_a_store_of_only_their_documents(
        stewards, full_copy, references, tmp_path, capsys):
    path, ref = full_copy("gov"), cf.scratch_copy(references("gov", "irm"), tmp_path / "ref")
    for p in (path, ref):
        sync(p, HIDES)
        set_stewards(p, STEWARD)
        put_log(p)
    mine = _made_by_ann(path)
    # what others do in the store that holds everything
    for term in ("tide gate", "Tide gate", "weir"):
        ask(path, BOB, "define", term)
    add_reported(path, BOB, "Where is the weir?", [], NOW)
    concept = next(u for u in load_audit_ctx(path, docs=None, as_of=ta.DAY).units
                   if u.type == "concept" and u.doc_id in HIDES)
    put_in_force(path, [proposal("review", {"unit_id": concept.unit_id}, {
        "owner": "Desk", "reviewed_at": None, "review_due": None}, mine)])
    assert _made_by_ann(ref) == mine
    for p in (path, ref):
        _stamp(p)
    if stewards == "a steward asks":
        for p in (path, ref):       # the gaps are both stores', the weir is not
            for g in by_key(report(p, ANN)).values():
                add_request(p, caller_of(p, STEWARD), g.gap_id, f"find {g.key}", NOW)
        weir = by_key(report(path, STEWARD))["define", "weir"]
        add_request(path, caller_of(path, STEWARD), weir.gap_id, "find the weir", NOW)
    with log_of(path).open("ab") as f:
        f.write(b"{not json\n")
    told = states(report(path, STEWARD))
    assert told["blanketing"] == told[IRM_TOO] == ("open", "access")
    for args in ((), ("--json",), ("--since", "2026-12-28"), ("--until", "2026-12-01", "--json")):
        got = [gaps(capsys, p, "--as", ANN, *args) for p in (path, ref)]
        assert got[0] == got[1] and got[0][0] == 0 and got[0][1]
    r = report(path, ANN)
    assert r == report(ref, ANN)
    assert (r.open, r.total) == (11, 12) and len(r.lookups) == 12
    assert [g.key for g in r.lookups if g.section == "filtered"] == ["33 CFR 117.5"]
    assert [g.state for g in r.reported] == ["open"]
    assert len(r.requests) == (12 if stewards == "a steward asks" else 0)
    assert [g.state for g in report(path, STEWARD).reported if g.gap_id == mine] == ["closed"]


@pytest.mark.parametrize("limited", [False, True])
def test_steward_sees_the_hidden_hit_under_access(limited, hiding, capsys):
    """Also a steward who does not see the document: that it is there is all they are told."""
    path = hiding
    set_stewards(path, STEWARD, BOB)
    who = BOB if limited else STEWARD
    put_log(path)
    for term in ("Blanketing", "tide gate"):
        ask(path, ANN, "define", term)
    ask(path, ANN, "procedure_lookup", id=IRM)
    r = report(path, who)
    assert states(r) == {"blanketing": ("open", "access"), IRM: ("open", "access"),
                         "tide gate": ("open", "missing")}
    assert (r.open, r.total) == (1, 1)
    code, out, err = gaps(capsys, path, "--as", who)
    assert (code, err) == (0, "")
    head, access = out.split("\naccess: 2")
    assert "tide gate" in head and "blanketing" not in head and "blanketing" in access
    whole = out + gaps(capsys, path, "--as", who, "--json")[1]
    store = Store.open(path)
    units = [u for u in load_audit_ctx(path, docs=None, as_of=ta.DAY).units if u.doc_id in HIDES]
    assert units and "interference" not in whole        # the definition
    for told in ({d[:8] for d in HIDES} | {u.title for u in units if u.type == "procedure"}
                 | {store.source(d).uri for d in HIDES}):
        assert told not in whole


def test_the_operators_own_miss_is_not_a_matter_of_access(hiding):
    without(hiding, "Blanketing")
    put_log(hiding, line("Blanketing", None), line("tide gate", None))
    assert states(report(hiding)) == {"blanketing": ("open", "missing"),
                                      "tide gate": ("open", "missing")}


# -- the lookups that cannot be run again ----------------------------------------------------------

def test_a_caller_that_is_gone_or_never_was_is_a_miss(path):
    put_log(path, line("Blanketing", "user:gone"), line("Tide gate", "user:gone"),
            line("Daytime", "agent:bot"), line("Nighttime", "\x1b[2J"))
    r = report(path, STEWARD)
    assert states(r) == {"blanketing": ("open", "access"), "tide gate": ("open", "missing"),
                         "daytime": ("open", "access"), "nighttime": ("open", "access")}
    assert (r.open, r.total, r.failed) == (1, 1, 0)


@pytest.mark.parametrize("fault", ["no units", "damaged units", "damaged curation", "a bug",
                                   "stale access"])
def test_a_lookup_that_cannot_be_run_again_stays_open(fault, path, monkeypatch, capsys):
    put_log(path, line("Blanketing"), line("tide gate"))
    gap = add_reported(path, ANN, "What is it?", [], NOW)
    assert states(report(path))["blanketing"] == ("closed", "missing")
    if fault == "no units":
        (path / "units" / "HEAD").unlink()
    elif fault == "damaged units":
        for f in (path / "units").glob("*/concept-*.jsonl"):
            f.write_bytes(b"{}\n")
        monkeypatch.setattr(tools_units, "UNIT_SETS", OrderedDict())
    elif fault == "damaged curation":
        (path / "curation" / "HEAD").write_text("nothing\n")
    elif fault == "a bug":
        monkeypatch.setattr(Tools, "_units", lambda *a: 1 / 0)
    else:
        FAULTS["stale"][1](path)
    r = report(path)
    assert set(states(r).values()) == {("open", "missing")} and len(r.lookups) == 2
    assert [(g.gap_id, g.state) for g in r.reported] == [(gap, "open")]
    failed = 3 if fault == "damaged curation" else 2
    assert (r.open, r.total, r.failed, r.refused) == (3, 3, failed, 0)
    assert f"{failed} could not be checked" in gaps(capsys, path)[1]
    if fault != "stale access":
        mine = report(path, ANN)
        assert (mine.open, mine.total, mine.failed) == (3, 3, None)
        assert "could not" not in gaps(capsys, path, "--as", ANN)[1]


@pytest.mark.parametrize("fault", ["no applicability", "a damaged document"])
def test_a_part_of_the_store_that_fails_later_is_no_fault_of_the_query(fault, path, monkeypatch):
    dated = DATED if fault == "no applicability" else {}
    put_log(path, line(tool="rule_lookup", args={"rule_id": CARD} | dated, error=UNKNOWN_RULE))
    if dated:
        monkeypatch.setattr(Tools, "_applicability", lambda self: None)
    else:
        def damaged(*args):
            raise StoreError("damaged")
        monkeypatch.setattr(Tools, "_rule_cards", damaged)
    r = report(path)
    assert (r.open, r.total, r.failed, r.refused) == (1, 1, 1, 0)


FAULTY = {      # what is unknown in the line's error, and the arguments: it is there by now
    "another field is unknown": ("title", {"filters": {"title": "x", "shade": 1}}),
    "an operator": ("title", {"filters": {"title__is": "x"}}),
    "a bad date": ("title", {"filters": {"title": "x"}, "applicability": {"as_of": "soon"}}),
    "the limit": (None, {"rule_id": CARD, "limit": 0}),
    "the part": (None, {"rule_id": CARD, "part": "x"})}


@pytest.mark.parametrize("case", FAULTY)
def test_a_lookup_whose_query_is_now_refused_for_another_reason(case, path, capsys):
    """Nothing is wrong with the store, and the field or the rule may be there: not said."""
    column, args = FAULTY[case]
    if column is None:
        put_log(path, line(tool="rule_lookup", args=args, error=UNKNOWN_RULE))
    else:
        put_log(path, line(tool="query_table", args={"table": "fr_documents"} | args,
                           error=f"unknown column {column!r} in table fr_documents"))
    r = report(path, STEWARD)
    assert set(states(r).values()) == {("open", "missing")}
    assert (r.open, r.total, r.failed, r.refused) == (1, 1, 0, 1)
    out = gaps(capsys, path, "--as", STEWARD)[1]
    assert "1 could not be checked by the old query" in out
    assert not re.search("damaged|out of date|adr acl sync", out)
    mine = report(path, ANN)
    assert (mine.open, mine.failed, mine.refused) == (1, None, None)
    assert not re.search("could not|refused", gaps(capsys, path, "--as", ANN)[1])


# -- the log ---------------------------------------------------------------------------------------

def test_malformed_and_truncated_lines_are_skipped_and_counted(path, capsys):
    good = line("weir")
    bad = [b"\n", b"{not json\n", b"[]\n", b"5\n", b"\xff\xfe\n", b"\x00\n",
           b"[" * 10**5 + b"\n", line(at="yesterday"), line(at="2026-12-01T10:00:00"),
           line(at=None), line(at=5), line(args=None), line(tool=["define"]), line(who=5),
           line("\ud800"), line("@").replace(b"@", b"\\uD800"),
           line("@").replace(b"@", b"\\uDBFF x")]
    put_log(path, good, *bad, good, good[:-1])
    r = report(path, STEWARD)
    assert r.malformed == len(bad) + 1
    assert [(g.key, g.count) for g in r.lookups] == [("weir", 2)]
    assert f"{len(bad) + 1} malformed" in gaps(capsys, path, "--as", STEWARD)[1]
    assert json.loads(gaps(capsys, path, "--json")[1])["malformed"] == len(bad) + 1
    assert report(path, ANN).malformed is None
    # a line of an earlier version names no caller: the operator's
    old = json.loads(good)
    del old["caller"]
    put_log(path, (json.dumps(old) + "\n").encode())
    assert report(path).malformed == 0 and states(report(path)) == {"weir": ("open", "missing")}
    assert report(path, ANN).lookups == []


def test_the_json_is_valid_whatever_numbers_a_line_holds(path, capsys):
    put_log(path, line("weir").replace(b'"context": null', b'"context": [NaN, {"a": -1e999}]')
            .replace(b'"as_of": null', b'"as_of": Infinity'))

    def refuse(name: str):
        raise ValueError(name)

    example = json.loads(gaps(capsys, path, "--json")[1], parse_constant=refuse)[
        "lookups"][0]["example"]
    assert (example["context"], example["as_of"]) == (["NaN", {"a": "-Infinity"}], "Infinity")
    assert report(path) == report(path)
    assert '["NaN"' in gaps(capsys, path)[1]


def test_a_line_as_deep_as_can_be_read_is_reported(path, capsys):
    for depth in (100, 900, 5000, 50000):
        put_log(path, line("weir").replace(b'"context": null',
                                           b'"context": ' + b"[" * depth + b"]" * depth))
        for args in ((), ("--json",)):
            assert gaps(capsys, path, *args)[0] == 0


@pytest.mark.parametrize("make", ["missing", "empty"])
def test_a_store_without_a_log_has_no_gaps(make, path, capsys):
    put_log(path)
    if make == "missing":
        log_of(path).unlink()
    assert report(path) == GapReport([], [], [], 0, 0, 0, 0, 0)
    assert "0 of 0" in gaps(capsys, path)[1]


def test_lines_written_during_the_reading_are_left_for_the_next(path, monkeypatch):
    put_log(path, line("weir"), line("weir"))
    real, more = cg.miss_key, [line("sluice")] * 9

    def key(entry):
        if more:
            with log_of(path).open("ab") as f:
                f.write(more.pop())
        return real(entry)

    monkeypatch.setattr(cg, "miss_key", key)
    assert [(g.key, g.count) for g in report(path).lookups] == [("weir", 2)]


def test_since_and_until_are_whole_days_in_utc(path, capsys):
    put_log(path, line("a", at="2026-11-30T23:59:59.999999+00:00"),
            line("b", at="2026-12-01T00:00:00+00:00"), line("b", at="2026-12-02T23:59:59+00:00"),
            line("c", at="2026-12-03T00:00:00+00:00"), line("b", at="2026-12-03T00:00:00+00:00"))
    whole = by_key(report(path))
    ids = [add_reported(path, ANN, f"on day {d}", [], datetime(2026, 12, d, h, tzinfo=UTC))
           for d, h in ((1, 0), (2, 23), (3, 0))]
    for d, h in ((1, 0), (2, 23), (3, 0)):
        add_request(path, caller_of(path, STEWARD), whole["define", "a"].gap_id, f"day {d}",
                    datetime(2026, 12, d, h, tzinfo=UTC))

    def shown(since, until) -> tuple:
        r = report(path, None, since, until)
        return ("".join(sorted(g.key for g in r.lookups)), [g.gap_id for g in r.reported],
                [g.note for g in r.requests])

    one, two, three = (date(2026, 12, d) for d in (1, 2, 3))
    assert shown(None, None) == ("abc", ids, ["day 1", "day 2", "day 3"])
    assert shown(one, two) == ("b", ids[:2], ["day 1", "day 2"])
    assert shown(three, None) == ("bc", ids[2:], ["day 3"])
    assert shown(None, one) == ("ab", ids[:1], ["day 1"])
    assert shown(two, one) == ("", [], [])
    g = by_key(report(path, None, one, two))["define", "b"]
    assert (g.count, g.first, g.last) == (2, "2026-12-01T00:00:00Z", "2026-12-02T23:59:59Z")
    assert "day 2" in gaps(capsys, path, "--until", "2026-12-02")[1]
    with pytest.raises(SystemExit) as e:
        cli.main(["gaps", "--help"])
    help_ = " ".join(capsys.readouterr().out.split())
    assert e.value.code == 0 and "UTC" in help_ and "that day included" in help_


# -- while the store moves -------------------------------------------------------------------------

def test_access_to_another_snapshot_is_refused(path):
    put_log(path, line())
    gap = report(path).lookups[:1]
    caller = caller_of(path, STEWARD)
    ta._ingest(path)
    before = tree(path)
    for call in (lambda: gap_report(path, caller, since=None, until=None),
                 lambda: add_request(path, caller, gap[0].gap_id, "x", NOW)):
        with pytest.raises(acl.AclDenied) as e:
            call()
        assert e.value.code == "F2" and tree(path) == before


@pytest.mark.parametrize("who", [None, ANN])
def test_a_report_is_of_one_state_of_the_store(who, path, monkeypatch):
    put_log(path, line("Blanketing", who), line("tide gate", who))
    caller, real, ids = caller_of(path, who), Tools.define, serving(path)
    calls = []

    def define(self, *args, **kw):
        calls.append(1)
        if len(calls) == 1 or endless:      # another units build in the middle of the reading
            move(path, Ids(None, ids.units, ids.graph), None)
        return real(self, *args, **kw)

    monkeypatch.setattr(Tools, "define", define)
    endless = False
    r = gap_report(path, caller, since=None, until=None)
    assert states(r) == {"blanketing": ("closed", "missing"), "tide gate": ("open", "missing")}
    assert len(calls) > 3
    endless = True
    with pytest.raises(CurationError, match="changed"):
        gap_report(path, caller, since=None, until=None)


def test_an_ingest_during_the_reading_is_refused(path, monkeypatch):
    put_log(path, line("Blanketing"), line("tide gate"))
    caller, real = caller_of(path, ANN), Tools.define
    after = []

    def define(self, *args, **kw):
        if not after:
            ta._ingest(path)
            after.append(tree(path))
        return real(self, *args, **kw)

    monkeypatch.setattr(Tools, "define", define)
    with pytest.raises(acl.AclDenied) as e:
        gap_report(path, caller, since=None, until=None)
    assert e.value.code == "F2" and tree(path) == after[0]


def test_two_processes_give_identical_bytes(hiding):
    path = hiding
    for who in (ANN, BOB, None):
        for term in ("weir", "Blanketing", "sluice", "tide gate"):
            ask(path, who, "define", term)
        ask(path, who, "procedure_lookup", id="IRM 99.9")
    add_reported(path, ANN, "Why?", ["define"], NOW)

    def run(*args: str) -> bytes:
        return subprocess.run(
            [sys.executable, "-m", "adr_store.cli", "gaps", "--store", str(path), *args],
            capture_output=True, check=True,
            env={**os.environ, "PYTHONHASHSEED": "random"}).stdout

    for args in (("--json",), ("--as", STEWARD)):
        first = run(*args)
        assert b"tide gate" in first and run(*args) == first


# -- reported gaps ---------------------------------------------------------------------------------

def test_reported_gap_closes_when_a_proposal_answering_it_is_in_force(path):
    """For a caller, one that they can see: another would tell them that it is there."""
    sync(path, {cx.DOC_OPEN})
    gap = add_reported(path, ANN, "When does the rule end?", ["search", "read"], NOW)
    other = add_reported(path, BOB, "When does the rule end?", [], NOW)

    def told() -> list:
        return [{g.gap_id: g.state for g in report(path, who).reported} for who in (
            ANN, BOB, STEWARD, None)]

    both = {gap: "open", other: "open"}
    assert told() == [{gap: "open"}, {other: "open"}, both, both]
    r = report(path, ANN)
    assert r.reported == [cg.ReportedGap(gap, ANN, "When does the rule end?", ["search", "read"],
                                         "2026-12-28T12:30:00Z", "open")]
    assert (r.open, r.total) == (1, 1)
    base = serving(path)
    end = {"valid_to": "2026-06-01"}
    put_in_force(path, [proposal("set_end", {"doc_id": cx.DOC_OPEN}, end, gap)])
    assert told() == [{gap: "open"}, {other: "open"}, both | {gap: "closed"},
                      both | {gap: "closed"}]
    move(path, base, None)
    put_in_force(path, [proposal("set_end", {"doc_id": cx.TEMPORARY[0][0].doc_id}, end, gap)])
    assert told() == [{gap: "closed"}, {other: "open"}, both | {gap: "closed"},
                      both | {gap: "closed"}]
    r = report(path)
    assert (r.open, r.total) == (1, 2)
    # a set of another snapshot is not in force
    move(path, serving(path), Base("0" * 64, base.units, base.graph))
    assert told()[0] == {gap: "open"}


def test_a_reported_gap_is_written_once_and_says_who_and_when(path):
    before = tree(path)
    gap = add_reported(path, ANN, "Why?", ["define weir"], NOW)
    assert {n for n, h in tree(path).items() if before.get(n) != h} == {
        "curation/gaps.jsonl", "curation/gaps.lock"}
    assert re.fullmatch("[0-9a-f]{64}", gap)
    after = tree(path)
    assert add_reported(path, ANN, "Why?", ["define weir"], NOW) == gap and tree(path) == after
    others = {add_reported(path, who, q, tried, at) for who, q, tried, at in (
        (BOB, "Why?", ["define weir"], NOW), (ANN, "Why", ["define weir"], NOW),
        (ANN, "Why?", [], NOW), (ANN, "Why?", ["define weir"], NOW + timedelta(seconds=1)))}
    assert len(others | {gap}) == 5
    assert len(gaps_path(path).read_bytes().splitlines()) == 5


@pytest.mark.parametrize("bad,said", [
    ({"question": " \n"}, "question"), ({"question": "\ud800"}, "question"),
    ({"question": 5}, "question"), ({"tried": ["x", " "]}, "tried"), ({"tried": "x"}, "tried"),
    ({"tried": ["\ud800"]}, "tried"), ({"question": "a" * 4001}, "4000 characters"),
    ({"question": "a" * 3999, "tried": ["bb"]}, "4000 characters"),
    ({"caller_name": ""}, "caller"), ({"caller_name": "user:a\nuser:b"}, "caller"),
    ({"caller_name": "u" * 201}, "caller"), ({"caller_name": None}, "caller")])
def test_a_reported_gap_that_does_not_hold_writes_nothing(bad, said, path):
    before = tree(path)
    args = {"caller_name": ANN, "question": "Why?", "tried": ["x"], "now": NOW} | bad
    with pytest.raises(CurationError, match=said):
        add_reported(path, **args)
    assert tree(path) == before


def test_a_reported_gap_may_take_all_the_room_there_is(path):
    gap = add_reported(path, ANN, "a" * 3999, ["b"], NOW)
    assert [g.gap_id for g in report(path).reported] == [gap]


def test_nothing_is_made_where_there_is_no_store(tmp_path, capsys):
    none = tmp_path / "none"
    with pytest.raises(CurationError):
        add_reported(none, ANN, "Why?", [], NOW)
    for args in ((), ("--as", ANN)):
        code, out, err = gaps(capsys, none, *args)
        assert (code, out) == (2, "") and err.startswith("error: ")
    assert not none.exists()


def test_writers_at_once_lose_nothing(path):
    ids: list[str] = []

    def write(k: int) -> None:
        for n in range(10):
            ids.append(add_reported(path, ANN, f"{k}: {n}?", [], NOW))

    threads = [threading.Thread(target=write, args=(k,)) for k in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(ids)) == 60 and {g.gap_id for g in report(path).reported} == set(ids)


def test_a_torn_last_line_is_passed_over_and_cut_off(path):
    first = add_reported(path, ANN, "One?", [], NOW)
    whole = gaps_path(path).read_bytes()
    gaps_path(path).write_bytes(whole + whole[:40])
    assert [g.gap_id for g in report(path).reported] == [first]
    second = add_reported(path, ANN, "Two?", [], NOW)
    assert {g.gap_id for g in report(path).reported} == {first, second}
    assert gaps_path(path).read_bytes().startswith(whole + b'{"at"')


@pytest.mark.parametrize("damage", [b"{}\n", b"\n", b"secret\n", b"\xff\n", b'{"kind":"x"}\n',
                                    "a time", "a time of another form", "a time on two lines",
                                    "a space", "a directory"])
def test_a_damaged_file_of_gaps_is_refused_in_fixed_words(damage, path, capsys):
    put_log(path, line("weir"))
    add_reported(path, ANN, "One?", [], NOW)
    gap = report(path).lookups[0].gap_id
    whole = gaps_path(path).read_bytes()
    if damage == "a directory":
        gaps_path(path).unlink()
        gaps_path(path).mkdir()
    else:
        gaps_path(path).write_bytes(whole + {
            "a time": whole.replace(b"2026-12-28T12:30:00Z", b"today"),
            "a time of another form": whole.replace(b"12:30:00Z", b"12:30:00+00:00"),
            "a time on two lines": whole.replace(b"T12:30:00Z", b"\\n12:30:00Z"),
            "a space": whole.replace(b'{"at":', b'{"at": ')}.get(damage, damage))
    before = tree(path)
    for who in (None, STEWARD):
        code, out, err = gaps(capsys, path, *(() if who is None else ("--as", who)))
        assert (code, out) == (2, "") and "gaps.jsonl" in err and "secret" not in err
        assert damage == "a directory" or "gaps.jsonl:2:" in err
    code, out, err = gaps(capsys, path, "--as", ANN)
    assert (code, out, err) == (2, "", f"error: {cg.REFUSED}\n") and "/" not in err
    with pytest.raises(CurationError) as e:
        add_reported(path, ANN, "Two?", [], NOW)
    assert str(e.value) == cg.REFUSED
    with pytest.raises(CurationError, match="gaps.jsonl"):
        add_request(path, caller_of(path, STEWARD), gap, "x", NOW)
    assert {n: h for n, h in tree(path).items() if n != "curation/gaps.lock"} == {
        n: h for n, h in before.items() if n != "curation/gaps.lock"}


# -- source requests -------------------------------------------------------------------------------

def test_source_request_closes_when_the_document_is_ingested(tmp_path, capsys):
    path = tmp_path / "small"
    uf.make_units_store(path, [cx.DEFINITIONS[1]])
    uf.promote_units(path)
    sync(path)
    set_stewards(path, STEWARD)
    for rule in (CARD, "33 CFR 117.7777"):
        assert not ask(path, ANN, "rule_lookup", rule_id=rule)
    gap, other = (by_key(report(path))["rule_lookup", k].gap_id for k in (CARD, "33 CFR 117.7777"))
    code, out, err = gaps(capsys, path, "request", gap[:12], "--as", STEWARD, "--note",
                          "33 CFR 117 is not here")
    assert (code, err) == (0, "") and gap in out
    assert add_request(path, caller_of(path, STEWARD), other, "nor this",
                       datetime.now(UTC)) == other
    assert {(q.gap_id, q.tool, q.key, q.note, q.state) for q in report(path).requests} == {
        (gap, "rule_lookup", CARD, "33 CFR 117 is not here", "open"),
        (other, "rule_lookup", "33 CFR 117.7777", "nor this", "open")}
    store = Store.open(path)
    store.add(*cx.ecfr_117_version(uf.ECFR_NEW))
    store.commit()
    ap.write_overlay(path, ap.derive(Store.open(path), uf.UNITS_GOV_CONFIG)[0])
    (path / "units" / "HEAD").unlink()      # units of two snapshots are not compared
    uf.promote_units(path)
    sync(path)
    for who in (None, STEWARD, ANN):
        assert {q.gap_id: q.state for q in report(path, who).requests} == {
            gap: "closed", other: "open"}
        assert {g.gap_id: g.state for g in report(path, who).lookups} == {
            gap: "closed", other: "open"}


def test_a_request_and_its_gap_have_one_state_whatever_the_days(path):
    """The lookup that is run is the caller's last of the log, also when the days leave it out."""
    without(path, "Daytime")
    put_log(path, line("Blanketing", None, args={"term": "Blanketing", "as_of": "1999-01-01"}),
            line("Blanketing", None, at="2026-12-05T10:00:00+00:00"))
    gap, = report(path).lookups
    assert gap.state == "closed"
    add_request(path, caller_of(path, STEWARD), gap.gap_id, "x", datetime(2026, 12, 1, tzinfo=UTC))
    r = report(path, None, None, date(2026, 12, 1))
    assert [g.state for g in r.lookups] == [q.state for q in r.requests] == ["closed"]
    add_request(path, caller_of(path, STEWARD), gap.gap_id, "y", NOW)
    r = report(path, None, date(2026, 12, 20))
    assert r.lookups == [] and [(q.note, q.state) for q in r.requests] == [("y", "closed")]
    # and a request outlives its log
    put_log(path)
    assert [(q.key, q.state) for q in report(path).requests] == [("blanketing", "open")] * 2


def test_only_a_steward_requests_a_source_and_others_learn_nothing(path):
    put_log(path, line("weir", BOB))
    gap = report(path).lookups[0].gap_id
    before = tree(path)
    said = set()
    for who in (ANN, BOB):
        for id_ in (gap, "0" * 64, "x", ""):
            with pytest.raises(CurationError) as e:
                add_request(path, caller_of(path, who), id_, "x", NOW)
            said.add(str(e.value).replace(who, "<who>"))
    assert said == {not_a_steward("<who>")}
    with pytest.raises(CurationError, match="--as"):
        add_request(path, caller_of(path, None), gap, "x", NOW)
    assert tree(path) == before


@pytest.mark.parametrize("id_,note,said", [
    ("0" * 64, "x", "no lookup .* 0{64}"), ("reported", "x", "no lookup"), ("", "x", "at least 8"),
    ("weir", "x", "at least 8"), ("gap", " ", "note"), ("gap", "\ud800", "note"),
    ("gap", "a" * 4001, "4000 characters")])
def test_a_request_that_does_not_hold_writes_nothing(id_, note, said, path):
    put_log(path, line("weir"))
    reported = add_reported(path, ANN, "Why?", [], NOW)
    id_ = {"gap": report(path).lookups[0].gap_id, "reported": reported}.get(id_, id_)
    before = tree(path)
    with pytest.raises(CurationError, match=said):
        add_request(path, caller_of(path, STEWARD), id_, note, NOW)
    assert tree(path) == before


def test_a_caller_sees_a_request_only_on_a_gap_that_was_theirs_before_it(path, capsys):
    """One older than their own lookup would tell that someone else had looked."""
    put_log(path, line("weir", BOB), line("sluice", ANN), line("lock", BOB))
    steward = caller_of(path, STEWARD)
    for g in report(path).lookups:
        add_request(path, steward, g.gap_id, f"note on {g.key}", NOW)
    assert [q.key for q in report(path, ANN).requests] == ["sluice"]
    late = NOW + timedelta(minutes=5)
    put_log(path, log_of(path).read_bytes(), line("weir", ANN, at=late.isoformat()))
    assert [q.key for q in report(path, ANN).requests] == ["sluice"]
    assert "note on weir" not in gaps(capsys, path, "--as", ANN)[1]
    weir = by_key(report(path))["define", "weir"].gap_id
    add_request(path, steward, weir, "again", late + timedelta(minutes=5))
    assert [q.note for q in report(path, ANN).requests] == ["note on sluice", "again"]
    assert len(report(path, STEWARD).requests) == 4


# -- the command -----------------------------------------------------------------------------------

def test_the_report_shows_the_rate_and_each_section(hiding, capsys):
    path = hiding
    put_log(path, line("weir"), line("Waterway", None), line("Blanketing", None),
            line("Blanketing"), line("Daytime", None))
    ask(path, ANN, "query_table", "fr_documents", {"colour": 1})
    ask(path, BOB, "query_table", "no_table")
    add_reported(path, ANN, "Why?", ["define weir"], NOW)
    r = report(path, STEWARD)
    weir = by_key(r)["define", "weir"].gap_id
    add_request(path, caller_of(path, STEWARD), weir, "ask the desk", NOW)
    closed = sum(s == ("closed", "missing") for s in states(r).values())
    assert closed == 1 and r.total == 6 and r.open == 5
    code, out, err = gaps(capsys, path, "--as", STEWARD)
    assert (code, err) == (0, "") and "5 of 6 (83.3%)" in out.splitlines()[0]
    heads = [x for x in out.splitlines() if not x.startswith(" ")][1:]
    assert [re.match(r"[a-z ]+: \d+", x)[0] for x in heads] == [
        "missing: 3", "schema suggestions: 2", "access: 1", "reported gaps: 1",
        "source requests: 1"]
    schema = out.split("schema suggestions")[1].split("access:")[0]
    assert "fr_documents.colour" in schema and "no_table" in schema
    assert "ask the desk" in out.split("source requests")[1] and weir[:12] in out
    data = json.loads(gaps(capsys, path, "--as", STEWARD, "--json")[1])
    assert set(data) == {"lookups", "reported", "requests", "open", "total", "malformed", "failed",
                         "refused"}
    assert {g["section"] for g in data["lookups"]} == {"missing", "access"}
    mine = json.loads(gaps(capsys, path, "--as", ANN, "--json")[1])
    assert set(mine) == {"lookups", "reported", "requests", "open", "total"}
    assert {g["section"] for g in mine["lookups"]} == {"missing"}


def test_untrusted_text_is_shown_escaped_and_forges_no_line(path, capsys):
    """No text of a caller or a steward ends its line, colours a terminal or passes for another
    entry."""
    put_log(path, line(CONTROL), line("x", args={"term": "y", "context": CONTROL}),
            line("z", tool="query_table", args={"table": CONTROL},
                 error=f"unknown table {CONTROL!r}"),
            line("z", tool="procedure_lookup", args={"id": CONTROL}, error=UNKNOWN_PROCEDURE),
            line("a" * 10**6))
    add_reported(path, ANN, CONTROL, [CONTROL, "x"], NOW)
    for g in report(path).lookups:
        add_request(path, caller_of(path, STEWARD), g.gap_id, CONTROL, NOW)
    for who in ((), ("--as", ANN), ("--as", STEWARD)):
        code, out, err = gaps(capsys, path, *who)
        assert (code, err) == (0, "")
        assert all(ch.isprintable() or ch == "\n" for ch in out)
        for x in out.splitlines():
            assert x.startswith("  | ") or not re.search("red|next|missing: 0", x), x
            assert len(x) < 6000
        assert sum(x.startswith("missing: ") for x in out.splitlines()) == 1
        code, out, err = gaps(capsys, path, *who, "--json")
        assert out.isascii() and len(out) < 10**5 and json.loads(out)["reported"][0][
            "question"] == CONTROL
    with pytest.raises(CurationError) as e:
        add_request(path, caller_of(path, STEWARD), CONTROL, "x", NOW)
    assert str(e.value) == escaped(str(e.value))


def test_times_are_printed_escaped(capsys):
    id_ = "0" * 64
    cli_curation._print_gaps(GapReport(
        [], [cg.ReportedGap(id_, ANN, "Why?", [], CONTROL, "open")],
        [cg.SourceRequest(id_, "define", "weir", "x", CONTROL, "open", "missing")], 1, 1))
    out = capsys.readouterr().out
    assert all(ch.isprintable() or ch == "\n" for ch in out) and "\nmissing: 0" not in out


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("args", [(), ("--json",), ("request",)])
def test_acl_faults_refuse_both_commands(args, fault, path, capsys):
    put_log(path, line("weir"))
    if args == ("request",):
        args = ("request", report(path).lookups[0].gap_id, "--note", "x")
    code_, make = FAULTS[fault]
    who = {"unknown caller": "user:nobody", "not a user": "agent:bot"}.get(fault, STEWARD)
    if make is not None:
        make(path)
    before = tree(path)
    code, out, err = gaps(capsys, path, *args, "--as", who)
    assert (code, out) == (2, "") and err.startswith(f"error: access denied ({code_})")
    assert err.count("\n") == 1 and tree(path) == before


@pytest.mark.parametrize("args", [("gaps",), ("gaps", "request", "0" * 64, "--note", "x"),
                                  ("gaps", "--store", "x", "--since", "20261201"),
                                  ("gaps", "--store", "x", "request", "0" * 64)])
def test_usage_errors_exit_2(args, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(list(args))
    out = capsys.readouterr()
    assert e.value.code == 2 and out.out == "" and "usage: adr gaps" in out.err
