"""Curation records (Phase 6 spec §5, §7, §8): findings, proposals, decisions and decision sets,
their ids and canonical bytes, and `config/curation.json`."""

import hashlib
import json
from typing import get_args

import pytest
from pydantic import ValidationError

from adr_store.curation import model as cm
from adr_store.curation.config import CONFIG_PATH, curation_config
from adr_store.tables.contracts import load_contracts

DOC = "d" * 64


def span(start=0, end=5, quote="hello") -> cm.Span:
    return cm.Span(doc_id=DOC, start=start, end=end, quote=quote)


def proposal(**over) -> cm.Proposal:
    return cm.Proposal(**{
        "format_version": "0.1", "kind": "add_alias", "target": {"unit_id": "u1"},
        "change": {"label": "café"}, "evidence": [span()], "answers": None,
        "proposer": "user:ann", "via": "cli", "proposed_at": "2026-12-28T10:00:00Z",
        "reason": None, **over})


def test_finding_id_is_the_hash_of_check_and_key():
    want = hashlib.sha256('["dead_reference",["doc","§ 1",2]]\n'.encode()).hexdigest()
    assert cm.finding_id("dead_reference", ["doc", "§ 1", 2]) == want


def test_finding_id_ignores_everything_but_check_and_key():
    key = [DOC, "117.5", "117.9(z)", 0]
    fid = cm.finding_id("dead_reference", key)
    a = cm.Finding(finding_id=fid, check="dead_reference", severity="error",
                   subject={"unit_id": "u1"}, evidence=[span()], detail="one",
                   repair=["resolve_ref", "waive"])
    b = a.model_copy(update={"subject": {"unit_id": "u2"}, "evidence": [], "detail": "two"})
    assert a.finding_id == b.finding_id == cm.finding_id("dead_reference", list(key))
    assert cm.finding_id("open_ended", key) != fid
    assert cm.finding_id("dead_reference", [*key[:3], 1]) != fid


def test_every_check_has_the_severity_of_the_spec():
    assert set(cm.SEVERITY) == set(get_args(cm.Check))
    assert {c for c, s in cm.SEVERITY.items() if s == "warning"} == {
        "unverified_field", "review_overdue", "stale_golden"}
    assert {c for c, s in cm.SEVERITY.items() if s == "info"} == {"duplicate_unit"}


def test_canonical_bytes_are_sorted_utf8_with_one_newline():
    data = cm.canonical(proposal())
    assert data.endswith(b"}\n") and data.count(b"\n") == 1 and "café".encode() in data
    keys = list(json.loads(data))
    assert keys == sorted(keys)
    assert cm.canonical(cm.Proposal.model_validate_json(data)) == data


def test_both_canonical_writers_give_equal_bytes():
    p = proposal(target={"z": [1, 2.5, None, True], "a": {"é": "\u2028\n\"", "B": ""}})
    assert cm.json_bytes(p.model_dump(mode="json")) == cm.canonical(p)


def test_proposal_id_is_the_hash_of_its_bytes_and_covers_every_field():
    p = proposal()
    assert cm.proposal_id(p) == hashlib.sha256(cm.canonical(p)).hexdigest()
    others = [proposal(proposer="user:bob"), proposal(proposed_at="2026-12-29T10:00:00Z"),
              proposal(via="mcp"), proposal(reason="r"), proposal(answers="f"),
              proposal(change={"label": "x"})]
    assert len({cm.proposal_id(q) for q in [p, *others]}) == 7


def test_content_key_ignores_proposer_and_time():
    p = proposal()
    same = proposal(proposer="user:bob", proposed_at="2027-01-01T00:00:00Z", via="mcp",
                    reason="because", answers="f" * 64)
    assert cm.content_key(p) == cm.content_key(same)
    for other in (proposal(kind="retire"), proposal(target={"unit_id": "u2"}),
                  proposal(change={"label": "x"}), proposal(evidence=[span(1, 5, "ello")])):
        assert cm.content_key(other) != cm.content_key(p)


def test_curation_id_is_independent_of_the_order_given():
    ps = [proposal(change={"label": x}) for x in "abcd"]
    a = cm.DecisionSet(format_version="0.1", proposals=ps)
    b = cm.DecisionSet(format_version="0.1", proposals=ps[::-1])
    assert cm.curation_id(a) == cm.curation_id(b)
    assert cm.curation_id(a) == hashlib.sha256(cm.canonical(a)).hexdigest()
    ids = [cm.proposal_id(p) for p in b.proposals]
    assert ids == sorted(ids)
    fewer = cm.DecisionSet(format_version="0.1", proposals=ps[:3])
    assert cm.curation_id(fewer) != cm.curation_id(a)


def test_a_set_holds_a_proposal_once():
    with pytest.raises(ValidationError, match="twice"):
        cm.DecisionSet(format_version="0.1", proposals=[proposal(), proposal()])


def test_records_are_frozen_and_refuse_unknown_fields_and_values():
    p = proposal()
    with pytest.raises(ValidationError):
        p.proposer = "user:bob"
    for bad in ({"kind": "delete"}, {"via": "email"}, {"extra": 1}, {"format_version": "0.2"}):
        with pytest.raises(ValidationError):
            proposal(**bad)
    with pytest.raises(ValidationError, match="end"):
        span(5, 4, "")
    with pytest.raises(ValidationError):
        cm.Decision(proposal_id="a" * 64, action="undo", steward="user:ann", note="",
                    decided_at="2026-12-28T10:00:00Z", self_approved=False)


def test_shipped_config_is_off_and_names_every_value_column():
    c = curation_config()
    assert (c.report_gap, c.kb_propose, c.max_text, c.max_open_per_caller) == (
        False, False, 4000, 100)
    tables = {t.table: t for t in load_contracts().values()}
    want = {name: [x.name for x in tables[name].columns if x.name not in tables[name].key]
            for name in ("drawbridge_bridges", "drawbridge_sections")}
    assert c.value_columns == want
    assert c.golden == {"gov": "golden/gov/v0.2/items.jsonl",
                        "research": "golden/research/v0.1/items.jsonl",
                        "bench": "golden/bench/v0.1/items.jsonl"}


def test_config_with_an_unknown_key_is_refused(tmp_path):
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "curation.json"
    path.write_text(json.dumps({**raw, "auto_approve": True}), encoding="utf-8")
    with pytest.raises(ValidationError):
        curation_config(path)
