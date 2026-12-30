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
none. The whole report is of one state of the store: when a HEAD moves while it is read, it is read
again. An audit moves no HEAD itself, not even with `save_audit`, so it does not settle a stopped
move (`state.recover`)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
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
from adr_store.curation.checks.common import DAMAGED, UNREADABLE
from adr_store.curation.model import (
    STEWARDS_FILE,
    STEWARDS_FORM,
    Check,
    Finding,
    Proposal,
    StewardsError,
    canonical,
    read_stewards,
)
from adr_store.curation.state import (
    CURATION_DIR,
    CurationStateError,
    Ids,
    load_set,
    read_state,
    report_path,
    serving,
)
from adr_store.curation.waivers import documents
from adr_store.records import _HEX64
from adr_store.store import Store, StoreError, _write_once
from adr_store.tables import overlay as tables_overlay
from adr_store.units.overlay import load_units_manifest

REFUSED = ("this store cannot be audited for you now, or there is none here; a steward's or the "
           "operator's audit says why")
TRIES = 3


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
    set in force hides; `not_run` says why a check did not run, or why `orphaned` could not be
    read. An unknown `corpus`, `snapshot` or `view` is empty."""

    format_version: Literal["0.1"]
    corpus: str
    as_of: date
    include_superseded: bool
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
    """Who asks: `name` None is the operator, who reads every document (`docs` None). `snapshot`
    is the content snapshot that `docs` were worked out for (None for the operator)."""

    name: str | None
    docs: frozenset[str] | None
    steward: bool
    snapshot: str | None


def caller_of(store_path: Path, as_user: str | None) -> Caller:
    """The caller `as_user` with the documents the ACL gives them. AclDenied as for a tool call
    (F1-F5, and F1 when their documents split a version chain); AuditRefused when the store or its
    list of stewards cannot be read, since then no access, or no role, can be worked out."""
    if as_user is None:
        return Caller(None, None, True, None)
    try:
        store = Store.open(store_path)
        access = acl.resolve(store.path, as_user, store.snapshot_id)
        split = acl.split_chain(acl.chains(store), access.docs)
    except UNREADABLE as e:
        raise AuditRefused(REFUSED) from e
    if split is not None:
        raise acl.AclDenied("F1", f"the ACL snapshot {access.acl_snapshot[:12]} splits a chain "
                                  f"across access lists (all versions of a source share access); "
                                  f"fix the policy and run `adr acl sync`", access.acl_snapshot)
    try:
        stewards = read_stewards(store.path).stewards
    except StewardsError as e:
        raise AuditRefused(f"the list of stewards of this store is not valid: {e.fault}. The "
                           f"operator must correct {STEWARDS_FILE}, which has this form: "
                           f"{STEWARDS_FORM}") from e
    return Caller(as_user, access.docs, as_user in stewards, store.snapshot_id)


# -- the report ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Loaded:
    ctx: AuditCtx
    snapshot: str
    view: str
    ids: Ids
    tables: str | None
    waivers: list[Proposal]     # of the decision set in force


def audit(store_path: Path, *, docs: frozenset[str] | None, steward: bool, snapshot: str | None,
          as_of: date, checks: Sequence[Check] | None = None,
          include_superseded: bool = False) -> AuditReport:
    """The report of `checks` (default: all the caller may see) on `docs` (None: every document),
    as of `as_of`. `snapshot` is the content snapshot `docs` were worked out for, None only for
    the operator: AclDenied F2 when the store is at another by now, as for a tool call.
    AuditRefused for a check of `STEWARD_ONLY`, or a store that cannot be read (module docstring),
    unless `steward`; for anyone when the store changes during each of `TRIES` readings.
    StoreError for a path without a store."""
    # one spelling of the path: the reasons leave it out, and must not take "." for it
    store_path = Path(store_path).resolve()
    wanted = [c for c in get_args(Check) if (steward or c not in STEWARD_ONLY)
              and (checks is None or c in checks)]
    if checks is not None and (hidden := sorted(set(checks) - set(wanted))):
        raise AuditRefused(f"shown to stewards only: {', '.join(hidden)}")
    for _ in range(TRIES):
        state = state_of_store(store_path)
        stale = parts.stale_parts(store_path) if steward else []
        got: _Loaded | Exception
        try:
            got = _load(store_path, docs, steward, as_of, include_superseded,
                        "stale_golden" in wanted)
        except UNREADABLE as e:
            got = e
        if state_of_store(store_path) == state:
            break
    else:
        raise AuditRefused(f"the store changed during each of {TRIES} readings; run the audit "
                           f"again")
    if snapshot is not None and snapshot != (
            got.snapshot if isinstance(got, _Loaded) else state[0]):
        raise acl.AclDenied("F2", f"the store is no longer at content snapshot {snapshot[:12]}, "
                                  f"for which the caller's access was worked out; run the audit "
                                  f"again")
    if isinstance(got, Exception):
        if not steward:
            raise AuditRefused(REFUSED) from got
        return _unread(store_path, docs, as_of, include_superseded, stale, wanted,
                       _reason(got, store_path))
    findings: list[Finding] = []
    not_run: dict[str, str] = {}
    for c in wanted:
        if c == "stale_golden" and (why := _no_golden(got.ctx)) is not None:
            not_run[c] = why
            continue
        try:
            findings += stale if c == "stale_part" else CHECKS[c](got.ctx)
        except DAMAGED as e:
            if not steward:
                raise AuditRefused(REFUSED) from e
            not_run[c] = _reason(e, store_path)
    orphaned: list[str] = []
    if steward:
        try:
            orphaned = orphans_of(store_path, got.ids.units)
        except StoreError as e:
            not_run["orphaned"] = _reason(e, store_path)
    waived = _waived(findings, got.waivers, None if steward else docs)
    return AuditReport(
        format_version="0.1", corpus=got.ctx.corpus, as_of=as_of,
        include_superseded=include_superseded, snapshot=got.snapshot,
        ids=asdict(got.ids) | {"tables": got.tables} if steward else {}, view=got.view,
        checks=[c for c in wanted if c not in not_run], coverage=_coverage(got.ctx),
        findings=_sorted(f for f in findings if f.finding_id not in waived),
        waived=sorted(waived), orphaned=orphaned, not_run=not_run)


def state_of_store(store_path: Path) -> tuple:
    """What differs once a HEAD that an audit reads has moved. The token of the last move is in it:
    two moves can leave the HEADs as they were."""
    named = [parts.head_text(store_path / p) for p in ("HEAD", "tables/HEAD", "curation/MOVE")]
    try:
        return (*named, read_state(store_path))
    except CurationStateError:
        return (*named, None)


def _load(store_path: Path, docs: frozenset[str] | None, steward: bool, as_of: date,
          include_superseded: bool, read_golden: bool) -> _Loaded:
    store = Store.open(store_path)
    ids = serving(store_path, store.snapshot_id)
    ctx = load_audit_ctx(store_path, docs=docs, as_of=as_of, ids=ids,
                         include_superseded=include_superseded, read_golden=read_golden)
    if not steward and ctx.store.snapshot_id != store.snapshot_id:
        raise StoreError("the units in use are of another snapshot than the store's: no tool "
                         "reads them, and the caller's access is known for the store's only")
    if docs is not None and acl.split_chain(acl.chains(ctx.store), docs) is not None:
        raise StoreError("the caller sees some versions of a document and not the others, as the "
                         "snapshot of the units in use holds them")
    return _Loaded(
        ctx=ctx, snapshot=store.snapshot_id,
        view=acl.view_id(store.doc_ids() if docs is None else docs), ids=ids,
        tables=tables_overlay.read_head(store_path),
        waivers=[] if ids.curation is None else [
            p for p in load_set(store_path, ids.curation).proposals if p.kind == "waive"])


def _no_golden(ctx: AuditCtx) -> str | None:
    """Why there are no golden items to check, if so."""
    if ctx.golden_missing:
        return f"there is no golden file for {ctx.corpus} (config/curation.json)"
    return ctx.golden_error


def _unread(store_path: Path, docs: frozenset[str] | None, as_of: date, include_superseded: bool,
            stale: list[Finding], wanted: list[Check], reason: str) -> AuditReport:
    """The report of a store that does not load: its stale parts, whatever checks were asked for,
    since they say what is wrong."""
    try:
        store = Store.open(store_path)
        snapshot, view = store.snapshot_id, acl.view_id(store.doc_ids() if docs is None else docs)
    except UNREADABLE:
        snapshot, view = "", "" if docs is None else acl.view_id(docs)
    return AuditReport(
        format_version="0.1", corpus="", as_of=as_of, include_superseded=include_superseded,
        snapshot=snapshot, ids={}, view=view, checks=["stale_part"],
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


def _waived(findings: list[Finding], waivers: list[Proposal], docs: frozenset[str] | None
            ) -> set[str]:
    """The ids of the findings that a waiver hides. A waiver counts for a reader when it holds all
    the evidence that the finding has in their view, and a quote of every document it names there:
    a steward may have approved one on fewer documents, and that does not settle the wider finding.
    With `docs` (the reader is no steward) all its quotes must be from these: a waiver that they
    cannot see must not show by hiding a finding (§9).

    A waiver without evidence does not say what it was decided on. With `docs` it counts when its
    finding is about one document, which they see. For a finding of a group it does not, whether or
    not a member is hidden, so that this tells them nothing."""
    by_id = {f.finding_id: f for f in findings}
    out = set()
    for p in waivers:
        id_ = p.target.get("finding_id")
        f = by_id.get(id_) if isinstance(id_, str) else None
        if f is None:
            continue
        if p.evidence:
            counts = all(s in p.evidence for s in f.evidence) and (
                documents(f.subject, []) <= documents({}, p.evidence)) and (
                docs is None or all(s.doc_id in docs for s in p.evidence))
        else:
            counts = docs is None or f.subject.get("doc_id") in docs
        if counts:
            out.add(f.finding_id)
    return out


def orphans_of(store_path: Path, units_id: str) -> list[str]:
    """The proposals that the units build could not apply: the `pid`s of the list in
    `curation/reports/<units_id[:16]>.json`. An uncurated build has none; a curated one without
    the file is damaged (StoreError), since it would seem to have applied them all."""
    path = report_path(store_path, units_id)
    try:
        listed = json.loads(path.read_bytes())
        if not isinstance(listed, list) or not all(
                re.fullmatch(_HEX64, o["pid"]) for o in listed):
            raise ValueError("a proposal id is missing or is none")
        return sorted(o["pid"] for o in listed)
    except FileNotFoundError:
        if load_units_manifest(store_path, units_id).curation is None:
            return []
        raise StoreError(f"{path} is missing: the proposals that the units {units_id[:12]} could "
                         f"not apply; apply the decision set again") from None
    except UNREADABLE as e:
        raise StoreError(f"{path} is not a list of orphaned proposals "
                         f"({type(e).__name__}: {e})") from e


def _sorted(findings: Iterable[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: (f.check, f.finding_id))


def _reason(e: Exception, store_path: Path) -> str:
    text = parts.reason(e, store_path)
    return text if isinstance(e, StoreError) else f"{type(e).__name__}: {text}"


# -- saving ----------------------------------------------------------------------------------------

def save_audit(store_path: Path, r: AuditReport) -> Path:
    """Write the report once under the hash of its bytes; its path. StoreError when it cannot be
    written, or the file holds other bytes."""
    data = canonical(r)
    path = (Path(store_path) / CURATION_DIR / "audits"
            / f"{hashlib.sha256(data).hexdigest()[:16]}.json")
    try:
        _write_once(path, data)
    except OSError as e:
        raise StoreError(f"{path} could not be written: {e.strerror or e}") from e
    return path
