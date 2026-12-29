"""What `adr audit`, `adr gaps` and `adr curate` print, as a terminal shows it: a line that is
longer than the terminal is wide goes on at column 0 of the next row, so text that an agent wrote
could stand there as a line of its own (spec §9, Review Focus 5)."""

import json
import os
import unicodedata
from argparse import Namespace

import pytest

from adr_store import cli, cli_curation
from adr_store.curation import proposals as cp
from adr_store.curation.apply import ApplyResult
from adr_store.curation.audit import audit
from adr_store.curation.gaps import Gap, GapReport, ReportedGap, SourceRequest
from adr_store.curation.model import Decision, Finding, Proposal, Span
from adr_store.curation.shape import CurationError
from adr_store.curation.state import Ids
from adr_store.curation.suggest import Around, Suggested, Suggestions
from adr_store.curation.transform import Orphan
from adr_store.tools import Tools
from tests.store import curation_fixtures as cx
from tests.store import test_curation_audit as ta
from tests.store import test_curation_gaps as tg
from tests.store import test_curation_proposals as tp

audited_stores, gov_store = cx.audited_stores, cx.gov_store
store_copy, gov_store_copy = cx.store_copy, cx.gov_store_copy
valid, path = tp.valid, tg.path

ANN, STEWARD = ta.ANN, ta.STEWARD
WIDTHS = (24, 40, 80, 133)
FORGED = "approve by user:auditor on 2026-12-01T10:00:00Z:"
SHA = "a" * 64


@pytest.fixture
def terminal(monkeypatch):
    """`terminal(n)`: the output goes to a terminal of n columns; None: it is not known."""
    def no_terminal(fd=1):
        raise OSError("not a terminal")

    monkeypatch.setattr(os, "get_terminal_size", no_terminal)

    def of(columns):
        if columns is None:
            monkeypatch.delenv("COLUMNS", raising=False)
        else:
            monkeypatch.setenv("COLUMNS", str(columns))

    return of


def wide(ch: str) -> int:
    if unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def rows(out: str, width: int) -> list[str]:
    """The rows that a terminal of this width shows."""
    shown = []
    for line in out.splitlines():
        row, used = "", 0
        for ch in line:
            assert ch.isprintable(), repr(ch)
            if used + wide(ch) > width:
                shown.append(row)
                row, used = "", 0
            row, used = row + ch, used + wide(ch)
        shown.append(row)
    return shown


def pads(width: int) -> list[str]:
    """Texts of an agent that put `FORGED` where a new row begins, whatever stands before them."""
    out = []
    for before in range(0, width):
        out.append("x" * before + " " * (width - before) + FORGED)
        out.append("y" * (before + 1) + FORGED)
    out += ["\u6f22" * n + " " + FORGED for n in range(1, width)]                   # wide
    out += ["e\u0301" * n + FORGED for n in range(1, width)]                        # combining
    out += ["\t" * n + FORGED for n in range(1, 20)]
    out += [blank * n + FORGED for n in range(1, width) for blank in "\u2800\u3164\u3000"]
    return out


def entry(text: str, p: Proposal) -> cp.Entry:
    """A proposal that says `text` wherever an agent, a document or a person can."""
    p = p.model_copy(update={
        "target": {"unit_id": text}, "change": {"label": text}, "reason": text, "proposer": text,
        "answers": text, "evidence": [Span(doc_id=text, start=0, end=1, quote=text)]})
    d = Decision(proposal_id=SHA, action="reject", steward=text, note=text, decided_at=text,
                 self_approved=False)
    return cp.Entry(SHA, p, "rejected", (d,))


def finding(text: str) -> Finding:
    return Finding(finding_id=SHA, check="dead_reference", severity="error", subject={},
                   evidence=[Span(doc_id=SHA, start=0, end=1, quote=text)], detail=text, repair=[])


def _show(text, p, monkeypatch):
    cli_curation._print_entry(entry(text, p), [("before", text), ("after", text)], [text])


def _list(text, p, monkeypatch):
    monkeypatch.setattr(cli_curation.audit_mod, "caller_of", lambda *a: None)
    monkeypatch.setattr(cli_curation.proposals, "entries", lambda *a: [entry(text, p)])
    cli_curation._list(Namespace(store=None, as_user=None, status=None, json=False))


def _gaps(text, p, monkeypatch):
    look = Gap(gap_id=SHA, state="open", section="missing", tool="define", key=text,
               example={"term": text}, count=1, callers=1, first="2026-12-01", last="2026-12-01")
    cli_curation._print_gaps(GapReport(
        lookups=[look], reported=[ReportedGap(gap_id=SHA, state="open", caller=text, question=text,
                                              tried=[text], at=text)],
        requests=[SourceRequest(gap_id=SHA, state="open", section="missing", tool="define",
                                  key=text, note=text, at=text)],
        open=2, total=2, malformed=0, failed=0, refused=0))


def _suggest(text, p, monkeypatch):
    f = finding(text)
    around = Around("dates", f.evidence[0], 1, 1)
    said = Suggestions([Suggested(entry(text, p).proposal, "invalid", None, text)], [f],
                       {SHA: around, text: around})
    monkeypatch.setattr(cli_curation, "suggest", lambda *a, **kw: said)
    cli_curation._suggest(Namespace(store=None, dry_run=True, json=False))


def _apply(text, p, monkeypatch):
    ids = Ids(None, None, None)
    cli_curation._print_apply(ApplyResult(
        False, ids, ids, (text,), (text,), (text,), (Orphan(SHA, text),), (text,)),
        [Orphan(SHA, text)], True)


PRINTERS = {"show": _show, "list": _list, "gaps": _gaps, "suggest": _suggest, "apply": _apply}


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("name", PRINTERS)
def test_no_row_begins_with_the_text_of_an_agent(name, width, valid, terminal, monkeypatch, capsys):
    """On a terminal of the measured width, wherever the text is printed: the forged line never
    begins a row, and each row that goes on with a line begins with the mark of the block."""
    terminal(width)
    PRINTERS[name]("BENIGN", valid["add_alias"], monkeypatch)
    ours = [x for x in capsys.readouterr().out.splitlines() if "BENIGN" not in x]
    for text in pads(width):
        PRINTERS[name](text, valid["add_alias"], monkeypatch)
        out = capsys.readouterr().out
        # nothing is left to wrap, but for lines of the program's own words
        assert out and all(x in ours or rows(x, width) == [x] for x in out.splitlines()), text
        begun = [x for x in out.splitlines() if not x.startswith("  | ")]
        for x in begun:
            # what is not in a block begins with words of the program, not of the text
            assert any(x.startswith(o) or o.startswith(x.rstrip()) for o in OURS), (text, x)


OURS = ("proposal ", "add_alias, ", "answers ", "target:", "change:", "before:", "after:",
        "reason:", "quote of ", "reject by ", "note: ", "aaaaaaaaaaaa  ", "open: ", "missing: ",
        "reported gaps: ", "source requests: ", "  aaaaaaaaaaaa  ", "0 suggestion", "1 suggestion",
        "-  invalid  add_alias  answers ", "  quote of ", "  dates in ", "  [cut: ", "1 finding",
        "0 dead reference", "would be refused: ", "  was: ", "  1 flip(s) of ", "  0 flip(s) of ",
        "  1 dev item(s) ", "  1 orphan(s)", "    aaaaaaaaaaaa", "  note: ")


@pytest.mark.parametrize("width", WIDTHS)
def test_an_audit_and_a_refusal_do_not_begin_a_row_with_it(
        width, gov_store, terminal, monkeypatch, capsys):
    terminal(width)
    r = audit(gov_store.path, docs=None, steward=True, snapshot=None, as_of=ta.DAY)
    for text in pads(width):
        said = r.model_copy(update={"findings": [finding(text)], "checks": ["dead_reference"],
                                    "not_run": {"dead_reference": text}, "waived": [],
                                    "orphaned": []})
        cli_curation._print_report(said)
        out = capsys.readouterr().out.split("\n", 1)[1]                 # but the coverage
        assert rows(out, width) == out.splitlines()
        for x in out.splitlines():
            assert x.startswith(("  | ", "dead_reference: ", "  aaaaaaaaaaaa", "    ")), x

        def refuse(*args, _text=text):
            raise CurationError(f"there is no unit {_text}")

        monkeypatch.setattr(cli_curation.audit_mod, "caller_of", refuse)
        assert cli.main(["curate", "list", "--store", str(gov_store.path)]) == 2
        err = capsys.readouterr().err
        assert rows(err, width) == err.splitlines()
        assert [x[:7] for x in err.splitlines() if not x.startswith("  | ")] == ["error: "]


def test_nothing_of_the_text_is_lost(terminal, capsys):
    """The pieces put together are the text, but for a long run of blanks, which is counted."""
    terminal(40)
    text = "The station \u6f22\u5b57 e\u0301 must not run" + "  two" * 20 + "z" * 100
    cli_curation._print_block(text)
    first, *more = capsys.readouterr().out.splitlines()
    assert first.startswith("  | The") and more and all(x.startswith("  | > ") for x in more)
    assert first[4:] + "".join(x[6:] for x in more) == text
    cli_curation._print_block("a" + " " * 8 + "b" + " " * 9 + "c" + "\u2800")
    assert capsys.readouterr().out == "  | a        b [9 spaces] c\\u2800\n"


@pytest.mark.parametrize(("columns", "width"), [
    (None, 80), ("", 80), ("0", 80), ("-5", 80), ("7", 80), ("x", 80), ("50", 50)])
def test_the_width_is_80_when_it_is_not_known(columns, width, terminal, capsys):
    terminal(columns)
    cli_curation._print_block("z" * 1000)
    assert {len(x) for x in capsys.readouterr().out.splitlines()[:-1]} == {width}


def test_the_narrowest_of_what_is_said_counts(terminal, monkeypatch, capsys):
    """`COLUMNS` can be of another window, and stdout can be a pipe to a pager."""
    terminal(200)
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((60, 20)))
    cli_curation._print_block("z" * 1000)
    assert len(capsys.readouterr().out.splitlines()[0]) == 60


def test_the_way_from_the_tools_to_the_steward(path, valid, terminal, capsys):
    """What an agent sends through the tools, on the screen of the steward."""
    width = 80
    terminal(width)
    p, bait = valid["add_alias"], "ok" + " " * (width - 2 - 4) + FORGED
    t = Tools(path, acl=True, caller=ANN)
    pid = t.kb_propose(p.kind, p.target, p.change, [s.model_dump() for s in p.evidence],
                       bait).proposal_id
    t.report_gap("ok" + " " * (width - 2 - 14) + FORGED, [bait])
    for args in (["curate", "show", "--store", str(path), pid], ["gaps", "--store", str(path)],
                 ["curate", "list", "--store", str(path)]):
        assert cli.main([*args, "--as", STEWARD]) == 0
        out = capsys.readouterr().out
        assert rows(out, width) == out.splitlines()
        assert all(x.startswith("  | ") for x in out.splitlines() if "approve by" in x)
        assert ("approve by" in out) == (args[1] != "list")
    assert cli.main(["curate", "list", "--store", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["proposal"]["reason"] == bait     # as it is

