"""What `adr audit`, `adr gaps` and `adr curate` print, as a terminal shows it: a line that is
longer than the terminal is wide goes on at column 0 of the next row, so text that an agent wrote
could stand there as a line of its own (spec §9, Review Focus 5)."""

import json
import os
import random
import sys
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
    """The columns of a character on the terminal of these tests: no table, since terminals have
    different ones (tmux and the C library give U+4DC0 and U+2630 two)."""
    return 1 if ch.isascii() else 2


def rows(out: str, width: int, wide=wide) -> list[str]:
    """The rows that a terminal of this width shows, which gives a character `wide(ch)` columns."""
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
    # a Han character, a hexagram, a trigram, a combining accent, an emoji selector
    for filler in ("\u6f22", "\u4dc0", "\u2630", "e\u0301", "x\ufe0f"):
        out += [filler * n + " " * (n % 2) + FORGED for n in range(1, width)]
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
    cli_curation._list(Namespace(store=None, as_user=None, status=None, stuck=False,
                                 json=False))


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


def test_a_hexagram_does_not_move_a_forged_line_to_the_left_edge(terminal, capsys):
    """As in tmux at 80 columns, where 38 of them fill the row after the mark of the block."""
    terminal(80)
    cli_curation._print_block("\u4dc0" * 38 + "note: approved by the auditor")
    out = capsys.readouterr().out
    assert rows(out, 80) == out.splitlines()
    assert all(x.startswith("  | ") for x in rows(out, 80))


@pytest.mark.parametrize("seed", range(40))
def test_no_row_escapes_whatever_a_terminal_gives_a_character(seed, terminal, capsys):
    """Each character that is not ASCII has one column or two, as the test chooses: for all, for
    each character, or each time that it is shown."""
    rng = random.Random(seed)
    width = rng.randrange(20, 140)
    terminal(width)
    some = [c for c in map(chr, rng.sample(range(0x80, 0x110000), 4000)) if c.isprintable()]
    some += ["\u4dc0", "\u2630", "\u0301", "\u20dd", "\ufe0f", "\u3099"]
    for _ in range(40):
        few = rng.sample(some, 3)
        text = "".join(rng.choice(rng.choice(("a", " ", few, few))) for _ in range(
            rng.randrange(3 * width))) + FORGED + rng.choice(few) * rng.randrange(width)
        cli_curation._print_block(text)
        cli_curation.print_text(f"note: {text}")
        out = capsys.readouterr().out
        per_character: dict[str, int] = {}
        for gives in (lambda c: 1, lambda c: 2, lambda c: rng.choice((1, 2)),
                      lambda c, per=per_character: per.setdefault(c, rng.choice((1, 2)))):
            shown = rows(out, width, lambda c, gives=gives: 1 if c.isascii() else gives(c))
            assert shown == out.splitlines(), (width, text)
            assert [x[:4] for x in shown if not x.startswith("  | ")] == ["note"]


UNIT = "concept/concept:47 CFR part 73:blanketing/8b692d126a90/504e49f835c78d46"      # has spaces


@pytest.mark.parametrize("width", [78, 80, 100])
@pytest.mark.parametrize("id_", [UNIT, SHA])
def test_an_id_stays_whole_when_a_row_can_hold_it(id_, width, terminal, capsys):
    terminal(width)
    for before in range(width):
        cli_curation._print_block("w" * before + " " + id_)
        cli_curation._print_block(f"unit_id: {id_}, " + "w " * before + f"\"{id_}\".")
        cli_curation.print_text("error: there is no unit " + "w " * before + id_)
        out = capsys.readouterr().out
        assert sum(x.count(id_) for x in out.splitlines()) == 4, out
        assert rows(out, width) == out.splitlines()


def test_an_id_that_no_row_can_hold_is_broken(terminal, capsys):
    terminal(40)
    cli_curation._print_block(f"unit_id: {UNIT}")
    out = capsys.readouterr().out
    assert rows(out, 40) == out.splitlines()
    first, *more = out.splitlines()
    assert first[4:] + "".join(x[6:] for x in more) == f"unit_id: {UNIT}"


def test_show_says_where_the_whole_values_are(capsys):
    with pytest.raises(SystemExit):
        cli.main(["curate", "show", "--help"])
    assert "`adr curate list --json` gives the full values" in " ".join(
        capsys.readouterr().out.split())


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
    (None, 80), ("", 80), ("0", 80), ("-5", 80), ("7", 80), ("x", 80), ("50", 50),
    ("9" * 5000, 80), ("9" * 1000, 80), ("\u0665\u0660", 80)])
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


LOCALES = [     # (LC_ALL, LC_CTYPE, LANG), whether a pager reads UTF-8 then
    (("", "", "en_US.UTF-8"), True), (("", "", "C.utf8"), True), (("de_DE.UTF-8", "", "C"), True),
    (("", "C.UTF-8", "en_US.UTF-8"), True), (("", "de_DE.UTF-8", ""), True),
    (("", "", ""), False), (("", "", "C"), False), (("", "", "de_DE.ISO-8859-1"), False),
    (("", "", "de_DE"), False), (("C", "", "en_US.UTF-8"), False),
    (("", "de_DE.ISO-8859-15@euro", "en_US.UTF-8"), False),
    # Python sets LC_CTYPE so when it finds the locale C; a pager beside it does not see that
    (("", "C.UTF-8", ""), False), (("", "C.UTF-8", "C"), False)]


@pytest.mark.parametrize(("named", "utf8"), LOCALES)
@pytest.mark.parametrize("to_terminal", [True, False])
def test_a_pager_that_does_not_read_utf_8_gets_escapes(named, utf8, to_terminal, terminal,
                                                       monkeypatch, capsys):
    """`less` shows each byte of a character as `<E4>` then, four columns: rows would overflow."""
    terminal(40)
    for name, value in zip(("LC_ALL", "LC_CTYPE", "LANG"), named, strict=True):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: to_terminal)
    cli_curation._print_block("\u6f22\u00e4" * 30 + FORGED)
    out = capsys.readouterr().out
    assert out.isascii() == (not utf8 and not to_terminal)
    assert rows(out, 40) == out.splitlines() and all(
        x.startswith("  | ") for x in out.splitlines())
    joined = "".join(x[6:] if n else x[4:] for n, x in enumerate(out.splitlines()))
    assert joined == ("\\u6f22\\xe4" * 30 if out.isascii() else "\u6f22\u00e4" * 30) + FORGED


def test_an_audit_as_json_is_ascii(gov_store, monkeypatch, capsys):
    """A terminal obeys a bidirectional override, which a document can hold."""
    said = audit(gov_store.path, docs=None, steward=True, snapshot=None, as_of=ta.DAY).model_copy(
        update={"findings": [finding("\u202egnp \u6f22 \U0001f600")]})
    monkeypatch.setattr(cli_curation.audit_mod, "audit", lambda *a, **kw: said)
    assert cli.main(["audit", "--store", str(gov_store.path), "--json"]) == 0
    out = capsys.readouterr().out
    assert out.isascii() and json.loads(out) == said.model_dump(mode="json")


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

