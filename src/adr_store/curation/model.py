"""Curation records (Phase 6 spec §5, §7, §8): what an audit finds, what people and agents
propose, what a steward decides, and the decision set a build applies.

Every record is stored as its canonical JSON (`canonical`). A proposal's id and a decision set's
id (the **curation id**) are the SHA-256 of those bytes. A finding's id is the hash of its check
and a stable key only, so the finding, and a waiver of it, survives a rebuild. `state.py`, and
through it the readers, `acl.py` and the builds, import this module, so it imports only
`adr_store.records` and `adr_store.store` at its top.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from adr_store.records import _HEX64, canonical_json
from adr_store.store import StoreError

Check = Literal["dead_reference", "open_ended", "version_overlap", "definition_conflict",
                "value_conflict", "stale_part", "unverified_field", "review_overdue",
                "stale_golden", "duplicate_unit"]
Kind = Literal["waive", "set_end", "resolve_ref", "add_alias", "retire", "confirm_field",
               "review", "add_unit"]
Severity = Literal["error", "warning", "info"]
SEVERITY: dict[Check, Severity] = {
    "dead_reference": "error",
    "open_ended": "error",
    "version_overlap": "error",
    "definition_conflict": "error",
    "value_conflict": "error",
    "stale_part": "error",
    "unverified_field": "warning",
    "review_overdue": "warning",
    "stale_golden": "warning",
    "duplicate_unit": "info",
}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CurationRef(Record):
    """What a curated build's manifest says of its origin: the decision set applied, and the
    uncurated build (of the same kind) it was applied to."""

    id: str = Field(pattern=_HEX64)
    base: str | None = Field(pattern=_HEX64)


def set_of(manifest: Any) -> str | None:
    """The decision set a units or graph manifest is a build of; None for an uncurated build, or
    no manifest."""
    return None if manifest is None or manifest.curation is None else manifest.curation.id


class Span(Record):
    """A quote and where it stands in a stored document's canonical text."""

    doc_id: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    quote: str

    @model_validator(mode="after")
    def _range_is_ordered(self) -> Span:
        if self.end < self.start:
            raise ValueError(f"end {self.end} < start {self.start}")
        return self


class Finding(Record):
    """One fault an audit check reports."""

    finding_id: str = Field(pattern=_HEX64)
    check: Check
    severity: Severity
    subject: dict[str, Any]
    evidence: list[Span]
    detail: str
    repair: list[Kind]  # the proposal kinds that could settle it


class Proposal(Record):
    """One proposed repair, write-once."""

    format_version: Literal["0.1"]
    kind: Kind
    target: dict[str, Any]
    change: dict[str, Any]
    evidence: list[Span]
    answers: str | None  # the finding or gap it answers
    proposer: str
    via: Literal["cli", "suggest", "mcp"]
    proposed_at: str
    reason: str | None


class Decision(Record):
    """One steward's decision on a proposal."""

    proposal_id: str = Field(pattern=_HEX64)
    action: Literal["approve", "reject", "withdraw"]
    steward: str
    note: str
    decided_at: str
    self_approved: bool


class DecisionSet(Record):
    """The approved, not withdrawn proposals. They are kept sorted by proposal id, whatever
    order they are given in, so the set's bytes and id depend only on its members."""

    format_version: Literal["0.1"]
    proposals: list[Proposal]

    @field_validator("proposals")
    @classmethod
    def _sorted(cls, proposals: list[Proposal]) -> list[Proposal]:
        by_id = {proposal_id(p): p for p in proposals}
        if len(by_id) != len(proposals):
            raise ValueError("a proposal is in the set twice")
        return [by_id[i] for i in sorted(by_id)]


class Stewards(Record):
    """`<store>/curation/stewards.json`: who decides on proposals and sees what only stewards do:
    the state of the store itself, and in `adr gaps` the lookups and reported gaps of every
    caller, with the text of their questions. The role shows no document.
    A steward is a person, named as the ACL names one (`user:<id>`): an agent, a system or a
    group never is."""

    stewards: list[str]
    allow_self_approval: bool = False

    @field_validator("stewards")
    @classmethod
    def _users(cls, stewards: list[str]) -> list[str]:
        from adr_store.acl import USER  # it imports this module, through applicability

        if bad := [s for s in stewards if USER.fullmatch(s) is None]:
            raise ValueError(f"not a user principal (user:<id>): {', '.join(map(repr, bad))}")
        return stewards


# where the stewards are named, and how: for refusals and help, so it names nobody
STEWARDS_FILE = "<store>/curation/stewards.json"
STEWARDS_FORM = '{"stewards": ["user:<id>"], "allow_self_approval": true}'


class StewardsError(StoreError):
    """The file of the stewards cannot be used. The message can hold what stands in it; `fault`
    does not, so that every caller may read it."""

    def __init__(self, message: str, fault: str):
        super().__init__(message)
        self.fault = fault


def read_stewards(store_path: Path) -> Stewards:
    """The stewards of the store, none when it names none; a file that is damaged or names
    anything but users is refused (StewardsError)."""
    path = Path(store_path) / "curation" / "stewards.json"
    try:
        return Stewards.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return Stewards(stewards=[])
    except ValidationError as e:
        first = e.errors()[0]
        fault = {"json_invalid": "it is not JSON",
                 "value_error": "a name in it is not of the form user:<id>"}.get(
                     first["type"], "it has another form")
        raise StewardsError(f"{path} is not a list of stewards: {first['msg']}", fault) from e
    except OSError as e:
        raise StewardsError(f"{path} is unreadable: {e}", "it cannot be read") from e


def json_bytes(obj: Any) -> bytes:
    """Canonical JSON, as `records.canonical_json` writes a model."""
    return (json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n").encode("utf-8")


def canonical(model: BaseModel) -> bytes:
    """The stored bytes of a record: sorted keys, no padding, UTF-8, one trailing newline."""
    return canonical_json(model)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def finding_id(check: Check, key: list) -> str:
    """The id of the finding of `check` with the stable `key` (spec §5: no build id in it)."""
    return sha256_hex(json_bytes([check, key]))


def proposal_id(p: Proposal) -> str:
    return sha256_hex(canonical(p))


def content_key(p: Proposal) -> str:
    """The hash of what `p` proposes (kind, target, change, evidence), whoever proposed it and
    when: two proposals with one key are the same proposal made twice."""
    return sha256_hex(json_bytes(p.model_dump(mode="json",
                                              include={"kind", "target", "change", "evidence"})))


def curation_id(s: DecisionSet) -> str:
    return sha256_hex(canonical(s))
