"""`adr curate suggest` (Phase 6 spec §7): the patterns, on made-up sentences only, and what the
command writes."""

import json
from datetime import date

import pytest

from adr_store.curation import suggest as cs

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
    ("Effective May 1, 2026 to June 3, 2026.", "Effective May 1, 2026 to June 3, 2026"),
    ("Effective 2026-05-01 through 2026-06-03.", "Effective 2026-05-01 through 2026-06-03"),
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
    ("This rule is effective on May 1, 2026. It expires on June 3, 2026.",
     "expires on June 3, 2026"),
    ("This temporary rule will expire on June 3, 2026.", "will expire on June 3, 2026"),
    ("The safety zone will expire at 6 p.m. on June 3, 2026.",
     "will expire at 6 p.m. on June 3, 2026"),
    # <date> through <date>
    ("May 1, 2026 through June 3, 2026.", "May 1, 2026 through June 3, 2026"),
    ("Dates: May 1, 2026, through June 3, 2026", "May 1, 2026, through June 3, 2026"),
    # from <time> on <date> to|until <time> on <date>
    ("The safety zone applies from 9 a.m. on June 1, 2026 to 4 p.m. on June 3, 2026.",
     "from 9 a.m. on June 1, 2026 to 4 p.m. on June 3, 2026"),
    ("From 9:30 p.m. on June 1, 2026, until 4:15 a.m. on June 3, 2026.",
     "From 9:30 p.m. on June 1, 2026, until 4:15 a.m. on June 3, 2026"),
    # other dates beside it
    ("This rule is effective from May 1, 2026 through June 3, 2026. Comments must be received by "
     "July 15, 2026.", "effective from May 1, 2026 through June 3, 2026"),
    ("This rule is effective without actual notice from May 4, 2026 through June 3, 2026. For "
     "enforcement, actual notice will be used from May 1, 2026 until May 4, 2026.",
     "effective without actual notice from May 4, 2026 through June 3, 2026"),
    ("This rule replaces the rule that is effective until April 30, 2026. This rule is effective "
     "from May 1, 2026 through June 3, 2026.",
     "effective from May 1, 2026 through June 3, 2026"),
    ("This rule is effective from May 1, 2026 until June 3, 2026. It expires on June 3, 2026.",
     "effective from May 1, 2026 until June 3, 2026"),
    ("This rule is effective until June 3, 2026, unless it is ended sooner.",
     "effective until June 3, 2026"),
    ("Section 165.T09 is effective from May 1, 2026 through June 3, 2026.",
     "effective from May 1, 2026 through June 3, 2026"),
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
    (text, None) for text in NOT_STATED + EXPIRED + NOT_EXPIRED]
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
    dates = 'The "pier" rule is effective from May 1,\n2026,\tuntil 5 p.m. on June\n3, 2026.'
    whole = json.dumps({"dates": dates}, ensure_ascii=False)
    start = whole.index('The \\"pier')
    end_, a, b = cs.end_date(whole, start, len(whole) - 2)
    assert end_ == date(2026, 6, 4)
    assert whole[a:b] == "effective from May 1,\\n2026,\\tuntil 5 p.m. on June\\n3, 2026"


@pytest.mark.parametrize("text,want", [(t, True) for t in EXPIRED] + [
    (t, False) for t in NOT_EXPIRED + [s for s, _ in STATED]])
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
