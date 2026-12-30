"""`adr curate suggest` (Phase 6 spec §7): the patterns, on made-up sentences only, and what the
command writes."""

import json
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from adr_store import cli
from adr_store.curation import audit as ca
from adr_store.curation import model as cm
from adr_store.curation import suggest as cs
from adr_store.curation.audit import Caller
from adr_store.curation.checks import CHECKS, load_audit_ctx
from adr_store.curation.decide import decide
from adr_store.curation.proposals import CurationError, all_entries, propose, validate
from adr_store.store import Store
from adr_store.units.ecfr import provisions
from tests.store import curation_fixtures as cx
from tests.store.tables_fixtures import _doc
from tests.store.test_curation_audit import STEWARD, put_in_force, set_stewards, waive

# -- the last day of a temporary rule ------------------------------------------------------------
# (the text, the last day it states or None, the quote). Every sentence is made up. The end is the
# day after the last day, whatever the time of day: `applicability.temporary_end` reads it so.
JUNE_3 = date(2026, 6, 3)
STATED = [
    # effective ... until|through|to
    ("This rule is effective from May 1, 2026, through June 3, 2026.",
     "effective from May 1, 2026, through June 3, 2026"),
    ("This rule is effective until June 3, 2026.", "effective until June 3, 2026"),
    ("This rule is effective on May 1, 2026 and remains in effect through June 3, 2026.",
     "in effect through June 3, 2026"),
    ("This rule is effective immediately and until June 3, 2026.",
     "effective immediately and until June 3, 2026"),
    ("This rule is effective May 1, 2026 to June 3, 2026.",
     "effective May 1, 2026 to June 3, 2026"),
    ("This rule is effective 2026-05-01 through 2026-06-03.",
     "effective 2026-05-01 through 2026-06-03"),
    ("This rule is in force through and including June 3, 2026.",
     "in force through and including June 3, 2026"),
    ("This rule is effective from May 1 through June 3, 2026.",
     "effective from May 1 through June 3, 2026"),
    # a time of day: the day counts as a whole
    ("This rule is effective from 8 a.m. on May 1, 2026, until 5 p.m. on June 3, 2026.",
     "effective from 8 a.m. on May 1, 2026, until 5 p.m. on June 3, 2026"),
    ("This rule is effective from 8 a.m. to 5 p.m. on June 3, 2026.",
     "effective from 8 a.m. to 5 p.m. on June 3, 2026"),
    ("This rule is effective until 12:01 a.m. on June 3, 2026.",
     "effective until 12:01 a.m. on June 3, 2026"),
    ("This rule is effective until 11:59 p.m. (local time) on Wednesday, June 3, 2026.",
     "effective until 11:59 p.m. (local time) on Wednesday, June 3, 2026"),
    ("This rule is effective until noon EDT June 3, 2026.",
     "effective until noon EDT June 3, 2026"),
    ("This rule is effective until June 3, 2026, at 5 p.m.", "effective until June 3, 2026"),
    # expires|will expire on
    ("This rule is effective on May 1, 2026, and expires on June 3, 2026.",
     "expires on June 3, 2026"),
    ("This temporary rule will expire on June 3, 2026.", "will expire on June 3, 2026"),
    ("This safety zone will expire at 6 p.m. on June 3, 2026.",
     "will expire at 6 p.m. on June 3, 2026"),
    # <date> through <date>
    ("Dates: This deviation applies May 1, 2026, through June 3, 2026",
     "May 1, 2026, through June 3, 2026"),
    # from <time> on <date> to|until <time> on <date>
    ("This safety zone applies from 9 a.m. on June 1, 2026 to 4 p.m. on June 3, 2026.",
     "from 9 a.m. on June 1, 2026 to 4 p.m. on June 3, 2026"),
    ("This rule will apply from 9:30 p.m. on June 1, 2026, until 4:15 a.m. on June 3, 2026.",
     "from 9:30 p.m. on June 1, 2026, until 4:15 a.m. on June 3, 2026"),
    # other dates beside it
    ("This rule is effective without actual notice from May 4, 2026 through June 3, 2026. Before "
     "that, actual notice will be used from May 1, 2026 until May 4, 2026.",
     "effective without actual notice from May 4, 2026 through June 3, 2026"),
    ("This rule replaces the rule that is effective until April 30, 2026. This rule is effective "
     "from May 1, 2026 through June 3, 2026.",
     "effective from May 1, 2026 through June 3, 2026"),
    ("This rule is effective from May 1, 2026 until June 3, 2026. It expires on June 3, 2026.",
     "effective from May 1, 2026 until June 3, 2026"),
    ("This rule is effective until June 3, 2026, unless it is ended sooner.",
     "effective until June 3, 2026"),
    ("This rule is effective near the St. Mary pier. This temporary final rule is effective from "
     "May 1, 2026 through June 3, 2026.", "effective from May 1, 2026 through June 3, 2026"),
]
_ENDS = "This rule is effective from May 1, 2026 through June 3, 2026"
# refused since ruling 34: in the first version nearly all of these gave June 3
REFUSED = [
    # enforcement in a sentence that holds an end
    f"{_ENDS}, and is subject to enforcement from June 1, 2026.",
    "This rule is effective and will be enforced from May 1, 2026 through June 3, 2026.",
    f"{_ENDS}. For enforcement, actual notice will be used from April 28, 2026 until May 1, 2026.",
    # words that tell of more than one plain period, anywhere in the text
    f"{_ENDS}. The Coast Guard may extend this period.",
    f"{_ENDS}. An extension is possible.",
    f"{_ENDS}. It amends the schedule of the bridge.",
    f"{_ENDS}. Compliance is not needed before May 9, 2026.",
    f"{_ENDS}. Owners must comply from May 9, 2026.",
    f"{_ENDS}. Comments must be received by May 15, 2026.",
    f"{_ENDS}. Documents are in the docket.",
    f"{_ENDS}. Keep the records of this period.",
    f"{_ENDS}. The vertical clearance is less in this time.",
    f"{_ENDS}. The information collection was approved on May 1, 2026.",
    f"{_ENDS}, or until the work ends, whichever is sooner.",
    f"{_ENDS}, every night.",
    f"{_ENDS}, from 8 a.m. to 5 p.m. each day.",
    f"{_ENDS}, daily.",
    f"{_ENDS}, on Mondays and Fridays.",
    f"{_ENDS}. The closure of the pier goes on indefinitely.",
    f"{_ENDS}. The start of the work was delayed.",
    f"{_ENDS}. Paragraph (b) is stayed.",
    f"{_ENDS}. The proposal of last year is withdrawn.",
    # two scopes
    f"{_ENDS}, for large vessels and for all other vessels from May 9, 2026.",
    f"{_ENDS}, for barges, but permanently for tugs.",
    f"{_ENDS}. Paragraph (c) is permanent.",
    # the rule is not the subject of what ends
    "Effective May 1, 2026 to June 3, 2026.",
    "May 1, 2026 through June 3, 2026.",
    "From 9:30 p.m. on June 1, 2026, until 4:15 a.m. on June 3, 2026.",
    "This rule is effective on May 1, 2026. It expires on June 3, 2026.",
    "Section 165.T09 is effective from May 1, 2026 through June 3, 2026.",
    "The safety zone applies from 9 a.m. on June 1, 2026 to 4 p.m. on June 3, 2026.",
    "The lease of the pier is effective until June 3, 2026.",
    "The waiver in this rule is effective until June 3, 2026.",
    "Under this rule, the detour is in effect until June 3, 2026.",
    "This rule takes up the permit that is effective until June 3, 2026.",
    "This rule sets a speed limit, which is in effect until June 3, 2026.",
    "This rule is effective on May 1, 2026, the speed limit through June 3, 2026.",
    "This rule is effective on May 1, 2026, with a closed draw until June 3, 2026.",
    "This rule on the zone that expires on June 3, 2026.",
    "A person who breaks this rule loses the permit, which expires on June 3, 2026.",
    # a later date in any form, also in a sentence that is passed over
    f"{_ENDS}. The meeting is on August 1, 2026.",
    f"{_ENDS}. The other zone was in effect until August 1, 2026.",
    f"{_ENDS}. The meeting is on Aug. 1, 2026.",
    f"{_ENDS}. The meeting is on Sept 1, 2026.",
    f"{_ENDS}. The work ends on 7/1/2026.",
    f"{_ENDS}. The work ends on 07/01/26.",
    f"{_ENDS}. The work ends on 1/7/2026.",
    f"{_ENDS}. The work ends on 7-1-2026.",
    f"{_ENDS}. The meeting is on 2026-07-01.",
    f"{_ENDS}. The work ends on July 1st, 2026.",
    f"{_ENDS}. The work ends on 1 July 2026.",
    f"{_ENDS}. The work ends in July 2026.",
    f"{_ENDS}. The work ends in 2027.",
    f"{_ENDS}. The meeting is on Aug. 1.",
    f"{_ENDS}. The meeting is on 13/45/2026.",
    # an abbreviation ends no sentence
    "The permit of St. Mary Bridge is effective until June 3, 2026.",
    "The permit of St. This rule is effective until June 3, 2026.",
    "A lease of the U.S. This rule is effective until June 3, 2026.",
    "Pier No. This rule is effective until June 3, 2026.",
    "A lease signed in Aug. This rule is effective until June 3, 2026.",
    "The old lease ends at 5 p.m. This rule is effective until June 3, 2026.",
]
NOT_STATED = [
    "",
    "This rule is effective on May 1, 2026.",
    "This rule is effective from May 1, 2026 until the pier is repaired.",
    "This rule is effective until June 3.",
    "This rule is effective until summer 2026.",
    # impossible dates
    "This rule is effective until June 31, 2026.",
    "This rule is effective until 2026-02-30.",
    "This rule is effective until June 3, 2026. It expires on February 30, 2026.",
    "This rule is effective until December 31, 9999.",
    # two different last dates, or a later day beside the last one
    "This rule is effective from May 1, 2026 through June 3, 2026. It expires on June 5, 2026.",
    "This rule is effective until June 3, 2026, in the north and until June 9, 2026, in the south.",
    "This rule is effective from 8 a.m. to 5 p.m. on June 3, 2026, and from 8 a.m. to 5 p.m. on "
    "June 5, 2026.",
    "This rule is effective from 8 a.m. to 5 p.m. on June 3, 2026, with a rain date of June 4, "
    "2026.",
    "This rule is effective from 8 a.m. to 5 p.m. on June 3, 2026, with a rain date of June 4.",
    "This rule is effective from July 3, 2026 through June 3, 2026.",
    "This rule is effective with actual notice from May 1, 2026 through May 4, 2026, and without "
    "actual notice from May 4, 2026 through June 3, 2026.",
    # comments, meetings
    "Comments must be received from May 1, 2026 through June 3, 2026.",
    "This rule is effective on May 1, 2026. Comments will be accepted until June 3, 2026.",
    "This rule is effective on May 1, 2026. The comment period expires on June 3, 2026.",
    "A public meeting on this rule runs from 9 a.m. on June 1, 2026 to 4 p.m. on June 3, 2026.",
    # publication, actual notice
    "This rule is effective from May 1, 2026 until publication on June 3, 2026.",
    "This rule is effective until June 3, 2026, the date of publication in the Federal Register.",
    "This rule is effective on May 1, 2026. Actual notice will be used from May 1, 2026 through "
    "June 3, 2026.",
    "This rule is effective with actual notice from May 1, 2026 until June 3, 2026.",
    "This rule is effective without actual notice on June 3, 2026, and with actual notice from "
    "May 1, 2026 until June 3, 2026.",
    # other rules
    "This rule replaces the temporary rule that is effective until June 3, 2026.",
    "The temporary rule published on May 1, 2026, is effective through June 3, 2026.",
    "The previous safety zone is effective until June 3, 2026.",
    "The rule at 91 FR 1234 is effective until June 3, 2026.",
    "The rule for the west pier was effective until June 3, 2026.",
    # the date begins something, bounds it from below, or depends on something
    "This rule is not effective until June 3, 2026.",
    "The effective date of this rule is delayed until June 3, 2026.",
    "The effective date of this rule is extended to June 3, 2026.",
    "This rule is effective at least until June 3, 2026.",
    "This rule is effective until June 3, 2026, or until the work ends, whichever is later.",
    "This rule is effective until June 3, 2026, if the work has ended.",
    "This rule is effective prior to June 3, 2026.",
    "This rule is effective on May 1, 2026, pursuant to June 3, 2026 orders.",
    "This rule is effective until approximately June 3, 2026.",
    # only a part of the document ends
    "This rule is effective on May 1, 2026, except for § 165.T09, which is effective until June 3, "
    "2026.",
    "The change to § 117.5 is effective on May 1, 2026. Section 117.T6 is effective until June 3, "
    "2026.",
    "The change to § 117.5 is effective on May 1, 2026, and § 117.T6 is effective until June 3, "
    "2026.",
    # hours of enforcement are not the end of the rule, but a different day is a doubt
    "This rule is effective on May 1, 2026. It will be enforced from 9 a.m. on June 1, 2026 to "
    "4 p.m. on June 3, 2026.",
    "This rule is effective from May 1, 2026 through June 3, 2026. It will be enforced from 9 a.m. "
    "on June 1, 2026 to 4 p.m. on June 2, 2026.",
    # not about the rule
    "This rule is effective on May 1, 2026. The bridge is closed from 9 a.m. on June 1, 2026 to 4 "
    "p.m. on June 3, 2026.",
    "This rule is effective on May 1, 2026, and permits of last year are good until June 3, 2026.",
    "This rule is effective on May 1, 2026, but boats may pass the closed draw through June 3, "
    "2026.",
    "This rule is effective on May 1, 2026. The approval of the forms expires on June 3, 2026.",
]
EXPIRED = [
    "This notice lists temporary rules that were in effect between January 1, 2026 and June 3, "
    "2026, and have already expired.",
    "This document lists safety zones that were effective until June 3, 2026, and were terminated "
    "before they could be published.",
    "The regulations listed here are no longer in effect. They were effective from May 1, 2026 "
    "through June 3, 2026.",
    "This document lists temporary rules of the last quarter. All of them have expired.",
]
STILL_ON = [        # refused since ruling 34
    f"{EXPIRED[3]} The rule for the west pier is effective.",
    f"{EXPIRED[3]} Two of the zones are in force.",
    f"{EXPIRED[3]} The zone at the west pier remains in effect.",
    f"{EXPIRED[3]} The zone at the west pier takes effect on May 1, 2026.",
    f"{EXPIRED[3]} The zone at the west pier is still enforced.",
    f"{EXPIRED[3]} This notice is effective on May 1, 2026.",
    f"{EXPIRED[3]} The last one will expire on June 3, 2026.",
    f"{EXPIRED[3]} Some have not expired.",
    f"{EXPIRED[3]} This document adds two zones to the list.",
    f"{EXPIRED[3]} The entry for the west pier is removed.",
    "This document lists temporary rules that have expired and one that is in effect until June 3, "
    "2026.",
    "This rule removes the listed safety zones that have expired.",
    "This rule corrects the list of safety zones that have expired.",
]
# such a list gives no end either, also where the rest of the text states one
LISTS_AND_ENDS = [f"{EXPIRED[3]} {more} This rule is effective until June 3, 2026." for more in (
    "The rule for the west pier is effective.", "The entry for the west pier is removed.")]
NOT_EXPIRED = [
    "This document lists temporary rules that will have expired by June 3, 2026.",
    "This document lists temporary rules, some of which have expired.",
    "This document lists temporary rules that have not expired.",
    "This rule is effective on May 1, 2026. The earlier rule has expired.",
    "This document lists temporary rules. The comment period has expired.",
    "The safety zones listed in the table are in force on May 1, 2026. The rules of last year have "
    "expired.",
    "This rule lists the zones and replaces the rules that have expired.",
    "",
]
DATE_CASES = [(text, (JUNE_3, quote)) for text, quote in STATED] + [
    (text, None) for text in NOT_STATED + REFUSED + EXPIRED + STILL_ON + LISTS_AND_ENDS
    + NOT_EXPIRED]
AROUND = ("effective until July 9, 2025. ", " It expires on August 8, 2030.")


@pytest.mark.parametrize("text,want", DATE_CASES)
def test_end_date(text, want):
    whole = text.join(AROUND)       # what is around the given range is not read
    start = len(AROUND[0])
    found = cs.end_date(whole, start, start + len(text))
    if want is None:
        assert found is None
    else:
        assert found is not None
        assert (found[0], whole[found[1]:found[2]]) == (date(2026, 6, 4), want[1])
        assert want[0] == JUNE_3


def test_end_date_in_the_stored_form_of_a_text():
    """A document's dates are a JSON string in its text: line breaks and quotes are escaped."""
    dates = ('The "pier" is old.\nThis rule is effective from May 1,\n2026,\tuntil 5 p.m. on '
             'June\n3, 2026.')
    whole = json.dumps({"dates": dates}, ensure_ascii=False)
    start = whole.index('The \\"pier')
    end_, a, b = cs.end_date(whole, start, len(whole) - 2)
    assert end_ == date(2026, 6, 4)
    assert whole[a:b] == "effective from May 1,\\n2026,\\tuntil 5 p.m. on June\\n3, 2026"


def test_a_long_text_is_read_in_a_moment():
    for part in ("on May 1, 2026 ", "from 8 a.m. ", " , ", "and ", "May 1 ", "for x and ",
                 "This rule is effective "):
        text = f"This rule is effective {part * 3000}until x until June 3, 2026."
        start = time.perf_counter()
        cs.end_date(text, 0, len(text))
        cs.lists_expired(text, 0, len(text))
        assert time.perf_counter() - start < 5, part


@pytest.mark.parametrize("text,want", [(t, True) for t in EXPIRED] + [
    (t, False) for t in NOT_EXPIRED + STILL_ON + [s for s, _ in STATED]])
def test_a_list_of_rules_that_have_expired(text, want):
    start = len(AROUND[0])
    assert cs.lists_expired(text.join(AROUND), start, start + len(text)) is want


# -- the target of a mistyped reference ----------------------------------------------------------

S = "33 CFR 117.31"
REF_CASES = [
    # a letter's case
    (f"{S}(B)", [f"{S}(a)", f"{S}(b)"], f"{S}(b)"),
    (f"{S}(a)(1)(I)", [f"{S}(a)(1)(i)"], f"{S}(a)(1)(i)"),
    ("33 CFR 165.t01-0149", ["33 CFR 165.T01-0149(a)"], "33 CFR 165.T01-0149"),
    # a doubled or a missing bracket
    (f"{S}((a)", [f"{S}(a)"], f"{S}(a)"),
    (f"{S}(a))(1)", [f"{S}(a)(1)"], f"{S}(a)(1)"),
    (f"{S}(a", [f"{S}(a)"], f"{S}(a)"),
    (f"{S}a)", [f"{S}(a)"], f"{S}(a)"),
    (f"{S}(a)1)", [f"{S}(a)(1)"], f"{S}(a)(1)"),
    # 1 and l, 0 and O
    (f"{S}(l)", [f"{S}(1)", f"{S}(2)"], f"{S}(1)"),
    (f"{S}(a)(1O)", [f"{S}(a)(10)"], f"{S}(a)(10)"),
    ("33 CFR 117.3l(a)", [f"{S}(a)"], f"{S}(a)"),
    # two markers that follow each other
    (f"{S}(1)(a)", [f"{S}(a)(1)"], f"{S}(a)(1)"),
    (f"{S}(a)(i)(2)", [f"{S}(a)(2)(i)"], f"{S}(a)(2)(i)"),
    (f"{S}(2)(b)", [f"{S}(1)", f"{S}(b)(2)"], f"{S}(b)(2)"),
    # not swapped when the place it is under is there: its paragraph is what is missing
    (f"{S}(1)(a)", [f"{S}(1)", f"{S}(a)(1)"], None),
    (f"{S}(1)(a)", [f"{S}(1)(b)", f"{S}(a)(1)"], None),
    (f"{S}(a)(i)(2)", [f"{S}(a)(i)", f"{S}(a)(2)(i)"], None),
    (f"{S}(1)(A)", [f"{S}(1)(a)", f"{S}(1)"], f"{S}(1)(a)"),      # another typing error may be
    # a place is there when a paragraph under it is, and has no name when it has no marker
    (f"{S}(B)", [f"{S}(b)(1)", f"{S}(b)(2)(i)"], f"{S}(b)"),
    (f"{S}(B)", [f"{S}(b)(p1)"], f"{S}(b)"),
    (f"{S}(P1)", [f"{S}(p1)"], None),
    # nothing one change away
    (f"{S}(c)", [f"{S}(a)", f"{S}(b)"], None),
    (f"{S}(B)(l)", [f"{S}(b)(1)"], None),
    (f"{S}(a)(2)", [f"{S}(a)", f"{S}(a)(1)"], None),
    (f"{S}(1)(i)(a)", [f"{S}(a)(i)(1)"], None),
    ("33 CFR 117.32", [f"{S}(a)"], None),
    (f"{S}(a)", [], None),
    # several
    (f"{S}(l)", [f"{S}(1)", f"{S}(L)"], None),
    (f"{S}(l)(L)", [f"{S}(1)(L)", f"{S}(l)(l)"], None),
    (f"{S}(1)(A)", [f"{S}(A)(1)", f"{S}(1)(a)"], None),
    # it is there as it stands
    (f"{S}(a)", [f"{S}(a)", f"{S}(A)"], None),
]


@pytest.mark.parametrize("ref,known,want", REF_CASES)
def test_corrected_target_needs_exactly_one_candidate(ref, known, want):
    assert cs.corrected_target(ref, known) == want
    assert cs.corrected_target(ref, frozenset(known)) == want


# -- what is suggested on a store ------------------------------------------------------------------

audited_stores, store_copy = cx.audited_stores, cx.store_copy
NOW = datetime(2026, 12, 28, 12, 30, tzinfo=UTC)
ME = Caller("system:suggest", None, False, None)
BOSS = Caller(STEWARD, None, True, None)
TYPOS = ", \u00a7 117.31(B), \u00a7 117.40(z) and \u00a7 117.1081(1)(a)"


def _mistyped(entry):
    """The document with three more dead references beside the one to \u00a7 117.999."""
    doc, raw = entry
    assert raw.count(b"117.999") == 1
    return _doc(raw.replace(b"117.999", b"117.999" + TYPOS.encode()), "xml", doc.source_version,
                doc.uri)


ENDS = cx.temporary_rule("2026-04001", "The \"pier\" is \u202ered\u202c. This rule is effective "
                                       "until June 3, 2026.")
TOO_EARLY = cx.temporary_rule("2026-04002", "This rule is effective until February 3, 2026.")
A_LIST = cx.temporary_rule("2026-04003", EXPIRED[0].replace("lists", "lists \u202eold\u202c"))
DOCS = [*cx.AUDIT_DOCS[:2], _mistyped(cx.AUDIT_DOCS[2]), *cx.AUDIT_DOCS[3:], ENDS, TOO_EARLY,
        A_LIST]
DOC_CITES, DOC_ENDS, DOC_EARLY, DOC_LIST = (d.doc_id for d, _ in (
    DOCS[2], ENDS, TOO_EARLY, A_LIST))


@pytest.fixture(scope="module")
def faulty(tmp_path_factory) -> Path:
    """The audited gov store with faults that a suggestion can settle; not to be written to."""
    return cx.make_audited(tmp_path_factory.mktemp("suggest") / "gov", docs=DOCS).path


@pytest.fixture
def gov_store_copy(faulty, tmp_path) -> Path:
    return cx.scratch_copy(faulty, tmp_path / "gov")


def listing(path: Path) -> dict[str, tuple]:
    """Every file and directory of the store, with what a write would change of it."""
    return {str(p.relative_to(path)): (p.is_dir(), p.stat().st_mtime_ns, p.stat().st_size,
                                       b"" if p.is_dir() else p.read_bytes())
            for p in [path, *path.rglob("*")]}


def adr(capsys, path: Path, *args: str) -> tuple[int, str, str]:
    code = cli.main(["curate", "suggest", "--store", str(path), *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def content(p: cm.Proposal) -> dict:
    return p.model_dump(mode="json", exclude={"proposed_at"})


def findings(path: Path) -> dict[str, cm.Finding]:
    r = ca.audit(path, docs=None, steward=True, snapshot=None, as_of=date(2026, 12, 28))
    return {f.finding_id: f for f in r.findings}


def test_what_is_suggested(gov_store_copy):
    path, found = gov_store_copy, findings(gov_store_copy)
    r = cs.suggest(path, NOW)
    got = {(p.kind, found[p.answers].subject["target_ref"] if "ref" in found[p.answers].check
            else p.target.get("doc_id") or found[p.answers].subject["doc_id"],
            *p.change.values()): s.status for s in r.suggested for p in [s.proposal]}
    assert got == {
        ("resolve_ref", "33 CFR 117.31(B)", "33 CFR 117.31(b)"): "new",
        ("resolve_ref", "33 CFR 117.1081(1)(a)", "33 CFR 117.1081(a)(1)"): "new",
        ("waive", "33 CFR 117.40(z)", "source_fault"): "new",
        ("set_end", DOC_ENDS, "2026-06-04"): "new",
        ("set_end", DOC_EARLY, "2026-02-04"): "invalid",
        ("waive", DOC_LIST, "not_a_fault"): "new"}
    # the section is not there; the dates name no day
    assert {(f.check, f.subject.get("target_ref"), f.subject["doc_id"]) for f in r.without} == {
        ("dead_reference", "33 CFR 117.999", DOC_CITES), ("open_ended", None, cx.DOC_OPEN)}


def test_every_suggestion_passes_validation(gov_store_copy):
    path, found = gov_store_copy, findings(gov_store_copy)
    store = Store.open(path)
    new = [s for s in cs.suggest(path, NOW).suggested if s.status == "new"]
    assert len(new) == 5 and {e.pid for e in all_entries(path)} == {s.pid for s in new}
    for s in new:
        p = s.proposal
        validate(path, ME, p)
        assert cm.proposal_id(p) == s.pid and (p.proposer, p.via) == ("system:suggest", "suggest")
        assert p.evidence and all(store.text(q.doc_id)[q.start:q.end] == q.quote
                                  for q in p.evidence)
        f = found[p.answers]
        if p.kind == "waive":
            assert p.evidence == f.evidence and p.target["finding_id"] == f.finding_id
        if p.kind == "resolve_ref":
            to = next(x for x in provisions(store, DOC_CITES)
                      if x.provision_id == p.change["resolved_ref"])
            assert [q.quote for q in p.evidence] == [to.text]
        if p.kind == "set_end":
            assert p.evidence[0].quote == "effective until June 3, 2026"


def test_one_that_does_not_hold_is_reported_and_not_written(gov_store_copy, capsys):
    path = gov_store_copy
    code, out, err = adr(capsys, path)
    assert (code, err) == (0, "")
    assert "valid_to must be later than 2026-03-01" in out
    assert not [e for e in all_entries(path) if e.proposal.target.get("doc_id") == DOC_EARLY]


def test_running_twice_writes_nothing_new(gov_store_copy, capsys):
    path = gov_store_copy
    first = cs.suggest(path, NOW)
    before = listing(path)
    again = cs.suggest(path, NOW + timedelta(days=400, seconds=1))
    assert [s.status for s in first.suggested].count("new") == 5
    assert [(s.status, s.pid) for s in again.suggested] == [
        ("open" if s.status == "new" else s.status, s.pid) for s in first.suggested]
    assert listing(path) == before
    code, out, _ = adr(capsys, path)
    assert code == 0 and "5 already open" in out and listing(path) == before


@pytest.mark.parametrize("actions,status", [
    (("reject",), "rejected"), (("approve", "withdraw"), "withdrawn"), (("approve",), "approved")])
def test_what_a_person_decided_is_not_suggested_again(actions, status, gov_store_copy, capsys):
    path = gov_store_copy
    set_stewards(path, STEWARD)
    cs.suggest(path, NOW)
    decided = next(e for e in all_entries(path) if e.proposal.kind == "set_end")
    for action in actions:
        decide(path, BOSS, decided.pid, action, "no", NOW)
    before = listing(path)
    r = cs.suggest(path, NOW + timedelta(days=1))
    assert [(s.status, s.pid) for s in r.suggested if s.proposal.kind == "set_end"
            and s.status != "invalid"] == [(status, decided.pid)]
    code, out, _ = adr(capsys, path)
    assert code == 0 and f"1 already {status}" in out and listing(path) == before
    counts = json.loads(adr(capsys, path, "--json")[1])["counts"]
    assert counts == {"new": 0, "open": 4, "approved": 0, "rejected": 0, "withdrawn": 0,
                      "invalid": 1, "without": 2, "left_out": 0} | {status: 1}


def test_a_proposal_that_was_rejected_and_made_again_by_a_person_is_open(gov_store_copy):
    path = gov_store_copy
    set_stewards(path, STEWARD)
    cs.suggest(path, NOW)
    e = next(e for e in all_entries(path) if e.proposal.kind == "set_end")
    decide(path, BOSS, e.pid, "reject", "no", NOW)
    again = propose(path, Caller("user:ann", None, False, None), e.proposal.model_copy(
        update={"proposer": "user:ann", "via": "cli"}))
    s, = (s for s in cs.suggest(path, NOW).suggested if s.proposal.target.get("doc_id") == DOC_ENDS)
    assert (s.status, s.pid) == ("open", again)


def test_suggest_never_decides(gov_store_copy, capsys):
    path = gov_store_copy
    heads = {p: p.read_bytes() for p in path.rglob("HEAD")}
    assert cs.suggest(path, NOW).suggested
    assert {p: p.read_bytes() for p in path.rglob("HEAD")} == heads
    assert {p.name for p in (path / "curation").iterdir()} == {"proposals", "decisions.lock"}
    assert {e.status for e in all_entries(path)} == {"open"}
    pid = all_entries(path)[0].pid
    # nor when the list of stewards or the caller says that it may
    set_stewards(path, "system:suggest")
    for action in ("approve", "reject"):
        for caller in (ME, Caller(ME.name, None, True, None)):
            with pytest.raises(Exception, match="steward"):
                decide(path, caller, pid, action, "yes", NOW)
        assert cli.main(["curate", action, "--store", str(path), "--as", "system:suggest", "--note",
                         "yes", pid]) == 2
    capsys.readouterr()
    assert {e.status for e in all_entries(path)} == {"open"}
    with pytest.raises(SystemExit):     # the operator's command: it takes no caller
        adr(capsys, path, "--as", STEWARD)


@pytest.mark.parametrize("args", [("--dry-run",), ("--dry-run", "--json")])
@pytest.mark.parametrize("curated", [False, True])
def test_a_dry_run_writes_nothing_at_all(args, curated, gov_store_copy, capsys):
    path = gov_store_copy
    if curated:
        cs.suggest(path, NOW)
        (path / "curation" / "decisions.lock").unlink()
        for e in all_entries(path)[:2]:
            (path / "curation" / "proposals" / f"{e.pid}.json").unlink()
    before = listing(path)
    code, out, err = adr(capsys, path, *args)
    assert (code, err) == (0, "") and "2026-06-04" in out
    assert listing(path) == before
    dry = cs.suggest(path, NOW, dry_run=True)
    assert listing(path) == before
    wet = cs.suggest(path, NOW)
    assert [(s.status, content(s.proposal)) for s in dry.suggested] == [
        (s.status, content(s.proposal)) for s in wet.suggested]
    assert all(s.pid is None for s in dry.suggested if s.status == "new")


def test_neither_the_time_nor_the_order_of_findings_changes_a_suggestion(gov_store_copy, capsys):
    path = gov_store_copy
    found = list(findings(path).values())
    first = cs.suggestions(path, found, NOW)
    assert len(first) == 6
    later = cs.suggestions(path, found[::-1], datetime(1999, 1, 1, tzinfo=UTC))
    assert [content(p) for p in later] == [content(p) for p in first]
    assert {p.proposed_at for p in later} == {"1999-01-01T00:00:00Z"}
    keys = [(next(f.check for f in found if f.finding_id == p.answers), p.answers) for p in first]
    assert keys == sorted(keys)
    outs = [adr(capsys, path, "--dry-run", "--json")[1] for _ in range(2)]
    assert outs[0] == outs[1] and "proposed_at" not in outs[0]


def test_only_dead_references_and_missing_ends_have_suggestions(gov_store_copy):
    path = gov_store_copy
    ctx = load_audit_ctx(path, docs=None, as_of=date(2026, 12, 28), include_superseded=True)
    others = [f for check, fn in CHECKS.items() if check not in ("dead_reference", "open_ended")
              for f in fn(ctx)]
    assert others and cs.suggestions(path, others, NOW) == []


def test_text_of_documents_is_escaped(gov_store_copy, capsys):
    path = gov_store_copy
    for args in (("--dry-run",), ("--dry-run", "--json"), ()):
        out = adr(capsys, path, *args)[1]
        assert "June 3, 2026" in out and "\\u202e" in out
        assert all(ch.isprintable() or ch == "\n" for ch in out)


def test_a_waived_finding_gets_no_suggestion(gov_store_copy):
    path = gov_store_copy
    f, = (f for f in findings(path).values() if f.subject.get("target_ref") == "33 CFR 117.40(z)")
    r = cs.suggest(path, NOW, dry_run=True)
    assert len(r.suggested) == 6 and f.finding_id in {s.proposal.answers for s in r.suggested}
    put_in_force(path, [waive(f)])
    r = cs.suggest(path, NOW, dry_run=True)
    assert len(r.suggested) == 5
    assert f.finding_id not in {s.proposal.answers for s in r.suggested} | {
        w.finding_id for w in r.without}


def test_a_store_with_nothing_to_suggest_stays_as_it_is(store_copy, capsys):
    path = store_copy("research")
    before = listing(path)
    code, out, err = adr(capsys, path)
    assert (code, err) == (0, "") and "0 finding(s)" in out
    assert listing(path) == before


@pytest.mark.parametrize("damage", ["units", "log", "no-units"])
def test_a_store_that_cannot_be_read_is_refused_with_the_reason(damage, gov_store_copy, capsys):
    path = gov_store_copy
    if damage == "units":
        for f in (path / "units").rglob("*rule_card*.jsonl"):
            f.write_bytes(b"{}\n")
    elif damage == "no-units":
        (path / "units" / "HEAD").unlink()
    else:
        (path / "curation").mkdir()
        (path / "curation" / "decisions.jsonl").write_bytes(b"{}\n")
    before = listing(path)
    code, out, err = adr(capsys, path)
    assert (code, out) == (2, "")
    assert {"units": "rule_card", "no-units": "units/HEAD", "log": "decisions.jsonl:1"}[
        damage] in err
    assert "Traceback" not in err and listing(path) == before


def test_a_proposal_that_cannot_be_written_is_an_error_not_a_verdict(gov_store_copy, monkeypatch):
    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("adr_store.curation.proposals._write_once", full)
    with pytest.raises(CurationError, match="No space left"):
        cs.suggest(gov_store_copy, NOW)


# -- what a person reads beside a suggestion -------------------------------------------------------

def _around(path: Path, f: cm.Finding, text: str) -> str:
    """The dates or the citing paragraph of a finding, found without the code under test."""
    q, = f.evidence
    if f.check == "open_ended":
        return q.quote
    return next(p.text for p in provisions(Store.open(path), q.doc_id)
                if p.start <= q.start and q.end <= p.end)


def test_the_whole_dates_or_the_citing_paragraph_are_beside_each_finding(gov_store_copy, capsys):
    path, found = gov_store_copy, findings(gov_store_copy)
    store = Store.open(path)
    r = cs.suggest(path, NOW, dry_run=True)
    ids = [s.proposal.answers for s in r.suggested] + [f.finding_id for f in r.without]
    assert set(r.around) == set(ids) and len(ids) == 8
    for i in ids:
        a, f = r.around[i], found[i]
        text = store.text(a.span.doc_id)
        assert a.span.quote == text[a.span.start:a.span.end] == _around(path, f, text)
        assert (a.before, a.after) == (0, 0)
    # the first sentence of these dates is no part of the quote
    s, = (s for s in r.suggested if s.proposal.target.get("doc_id") == DOC_ENDS)
    assert "The \\\"pier\\\"" in r.around[s.proposal.answers].span.quote
    out = adr(capsys, path, "--dry-run")[1]
    assert out.count("  dates in ") == 4 and out.count("  citing paragraph in ") == 4
    assert "\\u202ered\\u202c. This rule is effective until June 3, 2026." in out
    assert "\u202e" not in out and "characters are left out" not in out
    got = json.loads(adr(capsys, path, "--dry-run", "--json")[1])
    assert [s["around"] for s in got["suggestions"]] == [
        {"what": r.around[i].what, "span": r.around[i].span.model_dump(), "before": 0, "after": 0}
        for i in ids[:6]]
    assert set(got["around_without"]) == set(ids[6:])


def test_a_long_text_is_cut_with_a_mark_and_keeps_the_citation(tmp_path, capsys):
    filler = "The pier is old. " * 200
    ends = cx.temporary_rule("2026-04011", f"This rule is effective until June 3, 2026. {filler}")
    doc, raw = cx.AUDIT_DOCS[2]
    long = _doc(raw.replace(
        b"117.999", f"117.40. {filler}See \u00a7 117.999. {filler}".encode()), "xml",
                doc.source_version, doc.uri)
    path = cx.make_audited(tmp_path / "gov", docs=[
        *cx.AUDIT_DOCS[:2], long, *cx.AUDIT_DOCS[3:], ends]).path
    r = cs.suggest(path, NOW, dry_run=True)
    s, = (s for s in r.suggested if s.proposal.target.get("doc_id") == ends[0].doc_id)
    a = r.around[s.proposal.answers]
    assert a.span.quote.startswith("This rule is effective until") and a.before == 0
    assert len(a.span.quote) == 1500 and a.after > 1500
    f, = (f for f in r.without if f.check == "dead_reference")
    b = r.around[f.finding_id]
    assert len(b.span.quote) == 1500 and "117.999" in b.span.quote and min(b.before, b.after) > 1500
    out = adr(capsys, path, "--dry-run")[1]
    assert f"{a.after} characters are left out after this" in out
    assert f"{b.before} characters are left out before this and {b.after} after it" in out


def test_a_source_fault_says_what_the_store_reads(gov_store_copy):
    p, = (s.proposal for s in cs.suggest(gov_store_copy, NOW, dry_run=True).suggested
          if s.proposal.change == {"reason": "source_fault"})
    assert p.reason == ("33 CFR 117.40, as this store reads it, has no paragraph (z); look at the "
                        "source first, since a heading may hold it")


@pytest.mark.parametrize("end,left_out", [("2031-01-01", 4), ("2026-06-01", 0)])
def test_dead_references_of_documents_that_will_end_are_counted(end, left_out, gov_store_copy,
                                                                capsys):
    path = gov_store_copy
    assert cs.suggest(path, NOW, dry_run=True).left_out == 0
    put_in_force(path, cx.end_set(DOC_CITES, end).proposals)
    r = cs.suggest(path, NOW, dry_run=True)
    assert r.left_out == left_out
    assert not [f for f in r.without if f.subject["doc_id"] == DOC_CITES]
    out = adr(capsys, path, "--dry-run")[1]
    assert f"{left_out} dead reference(s) left out" in out
    assert json.loads(adr(capsys, path, "--dry-run", "--json")[1])["counts"]["left_out"] == left_out


def test_the_help_says_which_documents_are_left_out(capsys):
    with pytest.raises(SystemExit):
        cli.main(["curate", "suggest", "--help"])
    assert "known end in the future are left out" in " ".join(capsys.readouterr().out.split())


def test_what_is_decided_while_it_runs_is_not_proposed_again(gov_store_copy, monkeypatch):
    path = gov_store_copy
    set_stewards(path, STEWARD)
    done = []

    def late(store_path, caller, p, view=None):
        validate(store_path, caller, p, view)
        if p.kind == "set_end" and not done:
            done.append(propose(path, Caller("user:ann", None, False, None), p.model_copy(
                update={"proposer": "user:ann", "via": "cli"})))
            decide(path, BOSS, done[0], "reject", "no", NOW)

    monkeypatch.setattr(cs, "validate", late)
    r = cs.suggest(path, NOW)
    assert [(s.status, s.pid) for s in r.suggested if s.proposal.target.get("doc_id") == DOC_ENDS
            ] == [("rejected", done[0])]
    assert [e.pid for e in all_entries(path) if e.proposal.kind == "set_end"] == done
