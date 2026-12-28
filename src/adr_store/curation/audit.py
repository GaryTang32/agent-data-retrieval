"""The audit (Phase 6 spec §5, §9): the checks run on one view of the store, and their report.

    <store>/curation/audits/<sha256[:16]>.json   a saved report (canonical JSON, write-once)

The report is computed on the caller's documents, never computed once and filtered, so for anyone
but a steward it is what a store holding only their documents would give, but for the `snapshot`:
that id covers every document, and every tool result already shows it to each caller. What tells of
the store itself is for its stewards and the operator only: `ids`, `orphaned`, the checks of
`STEWARD_ONLY` and why a check did not run.

A store that cannot be read is what an audit is for: a steward or the operator then gets the
`stale_part` findings, which need only the store's files, and `not_run` names every other check
with the reason. Anyone else gets one refusal for every such fault (`AuditRefused`), which names
none. An audit reads the ids in force once (`state.serving`) and changes no HEAD, not even with
`save_audit`, so it does not settle a stopped move (`state.recover`)."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict

from adr_store import acl
from adr_store.applicability import Filters, admits
from adr_store.curation.checks import (
    CHECKS,
    STEWARD_ONLY,
    AuditCtx,
    in_force,
    load_audit_ctx,
    parts,
)
from adr_store.curation.model import Check, Finding, canonical, read_stewards
from adr_store.curation.state import CURATION_DIR, Ids, load_set, serving
from adr_store.store import Store, StoreError, _write_once
from adr_store.tables import overlay as tables_overlay

REFUSED = ("this store cannot be audited for you now, or there is none here; a steward's or the "
           "operator's audit says why")
_NO_GOLDEN = Path(os.devnull)       # read in place of the golden file when no one asks for it
_UNREADABLE = (StoreError, OSError, ValueError, KeyError)     # what reading a damaged store raises


class AuditRefused(StoreError):
    """The caller gets no report. The message holds no id, path or name; `__cause__` has them."""


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Coverage(_Part):
    """What is recorded of the units in force, whatever checks ran; and `expired_served`, the
    documents whose end is known and past and that default search still returns."""

    units: int
    with_owner: int
    with_tier: int
    with_review_due: int
    reviewed: int
    expired_served: int


class AuditReport(_Part):
    """`checks` are those that ran; `waived` the findings they gave that a waiver of the decision
    set in force hides. An unknown `corpus`, `snapshot` or `view` is empty."""

    format_version: Literal["0.1"]
    corpus: str
    as_of: date
    snapshot: str
    ids: dict[str, str | None]
    view: str
    checks: list[Check]
    coverage: Coverage
    findings: list[Finding]
    waived: list[str]
    orphaned: list[str]
    not_run: dict[str, str]


# -- the caller ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Caller:
    """Who asks: `name` None is the operator, who reads every document (`docs` None)."""

    name: str | None
    docs: frozenset[str] | None
    steward: bool


def caller_of(store_path: Path, as_user: str | None) -> Caller:
    """The caller `as_user` with the documents the ACL gives them. AclDenied as for a tool call
    (F1-F5, and F1 when their documents split a version chain); AuditRefused when the store or its
    list of stewards cannot be read, since then no access, or no role, can be worked out."""
    if as_user is None:
        return Caller(None, None, True)
    try:
        store = Store.open(store_path)
        access = acl.resolve(store.path, as_user, store.snapshot_id)
        split = acl.split_chain(acl.chains(store), access.docs)
    except _UNREADABLE as e:
        raise AuditRefused(REFUSED) from e
    if split is not None:
        raise acl.AclDenied("F1", f"the ACL snapshot {access.acl_snapshot[:12]} splits a chain "
                                  f"across access lists (all versions of a source share access); "
                                  f"fix the policy and run `adr acl sync`", access.acl_snapshot)
    try:
        stewards = read_stewards(store.path).stewards
    except StoreError as e:
        raise AuditRefused("the list of stewards of this store is not valid; its operator must "
                           "correct it") from e
    return Caller(as_user, access.docs, as_user in stewards)


# -- the report ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Loaded:
    ctx: AuditCtx
    snapshot: str
    view: str
    ids: dict[str, str | None]
    waivers: frozenset[str]     # the findings that waivers in force name
    orphaned: list[str]


def audit(store_path: Path, *, docs: frozenset[str] | None, steward: bool, as_of: date,
          checks: Sequence[Check] | None = None, include_superseded: bool = False) -> AuditReport:
    """The report of `checks` (default: all the caller may see) on `docs` (None: every document),
    as of `as_of`. AuditRefused for a check of `STEWARD_ONLY`, or a store that cannot be read
    (module docstring), unless `steward`; StoreError for a path without a store."""
    store_path = Path(store_path)
    wanted = [c for c in get_args(Check) if (steward or c not in STEWARD_ONLY)
              and (checks is None or c in checks)]
    if checks is not None and (hidden := sorted(set(checks) - set(wanted))):
        raise AuditRefused(f"shown to stewards only: {', '.join(hidden)}")
    stale = parts.stale_parts(store_path) if steward else []
    try:
        got = _load(store_path, docs, steward, as_of, include_superseded, wanted)
    except _UNREADABLE as e:
        if not steward:
            raise AuditRefused(REFUSED) from e
        return _unread(store_path, docs, as_of, stale, wanted, _reason(e, store_path))
    findings: list[Finding] = []
    not_run: dict[str, str] = {}
    for c in wanted:
        if c == "stale_golden" and got.ctx.golden_missing:
            not_run[c] = f"there is no golden file for {got.ctx.corpus} (config/curation.json)"
            continue
        try:
            findings += stale if c == "stale_part" else CHECKS[c](got.ctx)
        except _UNREADABLE as e:        # a text that no manifest names is damaged
            if not steward:
                raise AuditRefused(REFUSED) from e
            not_run[c] = _reason(e, store_path)
    return AuditReport(
        format_version="0.1", corpus=got.ctx.corpus, as_of=as_of, snapshot=got.snapshot,
        ids=got.ids, view=got.view, checks=[c for c in wanted if c not in not_run],
        coverage=_coverage(got.ctx),
        findings=_sorted(f for f in findings if f.finding_id not in got.waivers),
        waived=sorted({f.finding_id for f in findings} & got.waivers), orphaned=got.orphaned,
        not_run=not_run)


def _load(store_path: Path, docs: frozenset[str] | None, steward: bool, as_of: date,
          include_superseded: bool, wanted: list[Check]) -> _Loaded:
    store = Store.open(store_path)
    ids = serving(store_path, store.snapshot_id)
    ctx = load_audit_ctx(store_path, docs=docs, as_of=as_of, ids=ids,
                         include_superseded=include_superseded,
                         golden=None if "stale_golden" in wanted else _NO_GOLDEN)
    if not steward and ctx.store.snapshot_id != store.snapshot_id:
        raise StoreError("the units in use are of another snapshot than the store's: no tool "
                         "reads them, and the caller's access is known for the store's only")
    if docs is not None and acl.split_chain(acl.chains(ctx.store), docs) is not None:
        raise StoreError("the caller sees some versions of a document and not the others, as the "
                         "snapshot of the units in use holds them")
    return _Loaded(
        ctx=ctx, snapshot=store.snapshot_id,
        view=acl.view_id(store.doc_ids() if docs is None else docs),
        ids=asdict(ids) | {"tables": tables_overlay.read_head(store_path)} if steward else {},
        waivers=_waivers(store_path, ids, None if steward else docs),
        orphaned=_orphaned(store_path, ids) if steward else [])


def _unread(store_path: Path, docs: frozenset[str] | None, as_of: date, stale: list[Finding],
            wanted: list[Check], reason: str) -> AuditReport:
    """The report of a store that does not load: its stale parts, whatever checks were asked for,
    since they say what is wrong."""
    try:
        store = Store.open(store_path)
        snapshot, held = store.snapshot_id, store.doc_ids()
    except _UNREADABLE:
        snapshot, held = "", None
    seen = docs if docs is not None else held
    return AuditReport(
        format_version="0.1", corpus="", as_of=as_of, snapshot=snapshot, ids={},
        view="" if seen is None else acl.view_id(seen), checks=["stale_part"],
        coverage=Coverage(units=0, with_owner=0, with_tier=0, with_review_due=0, reviewed=0,
                          expired_served=0),
        findings=_sorted(stale), waived=[], orphaned=[],
        not_run={c: reason for c in wanted if c != "stale_part"})


def _coverage(ctx: AuditCtx) -> Coverage:
    governance = [u.governance for u in ctx.units
                  if in_force(ctx.envelopes.get(u.doc_id), ctx.as_of)]
    default = Filters()
    return Coverage(
        units=len(governance),
        with_owner=sum(g.owner is not None for g in governance),
        with_tier=sum(g.authority_tier is not None for g in governance),
        with_review_due=sum(g.review_due is not None for g in governance),
        reviewed=sum(g.last_verified_at is not None for g in governance),
        expired_served=sum(e.valid_to is not None and e.valid_to <= ctx.as_of
                           and admits(e, default) for e in ctx.envelopes.values()))


def _waivers(store_path: Path, ids: Ids, docs: frozenset[str] | None) -> frozenset[str]:
    """The findings waived by the set in force. With `docs`, only by the waivers whose evidence
    lies in them: a proposal is visible to who sees all its evidence (§9), and one that is not
    must not show by hiding a finding."""
    if ids.curation is None:
        return frozenset()
    return frozenset(p.target["finding_id"] for p in load_set(store_path, ids.curation).proposals
                     if p.kind == "waive"
                     and (docs is None or all(s.doc_id in docs for s in p.evidence)))


def _orphaned(store_path: Path, ids: Ids) -> list[str]:
    """The proposals that the build of the units in use could not apply: the `pid`s of the list
    in `curation/reports/<units_id[:16]>.json`; none when there is no such file."""
    path = store_path / CURATION_DIR / "reports" / f"{ids.units[:16]}.json"
    try:
        return sorted(o["pid"] for o in json.loads(path.read_bytes()))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise StoreError(f"{path} is not a list of orphaned proposals "
                         f"({type(e).__name__}: {e})") from e


def _sorted(findings) -> list[Finding]:
    return sorted(findings, key=lambda f: (f.check, f.finding_id))


def _reason(e: Exception, store_path: Path) -> str:
    text = parts._reason(e, store_path)
    return text if isinstance(e, StoreError) else f"{type(e).__name__}: {text}"


# -- saving ----------------------------------------------------------------------------------------

def save_audit(store_path: Path, r: AuditReport) -> Path:
    """Write the report once under the hash of its bytes; its path."""
    data = canonical(r)
    path = (Path(store_path) / CURATION_DIR / "audits"
            / f"{hashlib.sha256(data).hexdigest()[:16]}.json")
    _write_once(path, data)
    return path
