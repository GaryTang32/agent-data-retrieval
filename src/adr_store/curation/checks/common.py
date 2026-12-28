"""What the audit's checks share: the data an audit reads, once (`load_audit_ctx`), the rule of
what is in force, and evidence re-sliced from the stored text (Phase 6 spec §5)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from adr_store import applicability as ap
from adr_store.applicability import Applicability, Envelope
from adr_store.curation.model import (
    SEVERITY,
    Check,
    Finding,
    Kind,
    Span,
    finding_id,
    set_of,
)
from adr_store.curation.state import Ids, curated_overlay_path, load_set, serving
from adr_store.store import Store, StoreError
from adr_store.tables import overlay as tables_overlay
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit
from adr_store.units.overlay import UnitsManifest


@dataclass
class AuditCtx:
    """What an audit reads: the store at the units' snapshot, the units of one build, the
    applicability envelope of each document (none when the snapshot has no overlay) and the rows
    of the tables in force; with `docs`, only those of these documents."""

    store: Store
    corpus: str
    units: list[Unit]
    envelopes: Mapping[str, Envelope]
    docs: frozenset[str] | None
    as_of: date
    include_superseded: bool
    tables: dict[str, list]
    _texts: dict[str, str] = field(default_factory=dict, repr=False)


CheckFn = Callable[[AuditCtx], list[Finding]]
CHECKS: dict[Check, CheckFn] = {}      # filled by each check module


def load_audit_ctx(store_path: Path, *, docs: frozenset[str] | None, as_of: date,
                   include_superseded: bool = False, ids: Ids | None = None) -> AuditCtx:
    """The data of an audit of `ids` (default: what the store serves), as of `as_of`. Validity is
    the overlay the units build names, which was the derived one or that of its decision set.
    `docs` None means every document. Refuses (StoreError) a store without units, a units build
    that does not load, and one whose overlay is missing or another: the dates of the units and of
    the documents would then disagree, and most findings would be false.

    A version's envelope names its neighbours in the chain whether or not `docs` holds them;
    access is given by chain (`acl.assign`), so a caller's documents hold a chain's versions all
    or none."""
    ids = serving(store_path) if ids is None else ids
    if ids.units is None:
        raise StoreError(f"{store_path} has no units/HEAD; build and promote units first (`adr "
                         f"units build`, `adr units gate`)")
    m = units_overlay.load_units_manifest(store_path, ids.units)
    overlay = _overlay_of(Path(store_path), m)
    tables: dict[str, list] = {}
    if (tables_id := tables_overlay.read_head(store_path)) is not None:
        tm = tables_overlay.load_manifest(store_path, tables_id)
        tables = {t.table: [r for r in tables_overlay.load_rows(store_path, tm, t.table)
                            if docs is None or r.doc_id in docs] for t in tm.tables}
    return AuditCtx(
        store=Store.open(store_path, m.snapshot), corpus=m.corpus,
        units=[u for u in units_overlay.load_units(store_path, m)
               if docs is None or u.doc_id in docs],
        envelopes={d: e for d, e in ({} if overlay is None else overlay.records).items()
                   if docs is None or d in docs},
        docs=docs, as_of=as_of, include_superseded=include_superseded, tables=tables)


def _overlay_of(store_path: Path, m: UnitsManifest) -> Applicability | None:
    """The applicability overlay the units manifest names (for one that names none, the one there
    is)."""
    curation = set_of(m)
    try:
        overlay = ap.load_overlay(store_path, m.snapshot, m.applicability, curation=curation)
        if overlay is not None or m.applicability is None:
            return overlay
        problem = "it is missing"
    except StoreError as e:
        problem = str(e)
    # only a set that ends a document has an overlay of its own
    if curation is not None and any(p.kind == "set_end"
                                    for p in load_set(store_path, curation).proposals):
        path = curated_overlay_path(store_path, m.snapshot, curation)
        command = "adr curate apply"
    else:
        path = ap.overlay_path(store_path, m.snapshot)
        command = f"adr applicability derive --store {store_path}"
    raise StoreError(f"{path} is not the applicability overlay {m.applicability[:12]} that the "
                     f"units in use were built with ({problem}); move the file away if it is "
                     f"there and restore it with `{command}`")


def in_force(env: Envelope | None, as_of: date) -> bool:
    """Not superseded, not a proposed rule, and not outside its known dates on `as_of` (P15:
    unknown dates, or no envelope, count as in force). `valid_to` is exclusive."""
    if env is None:
        return True
    return (env.superseded_by is None and env.status != "proposed_rule"
            and (env.valid_from is None or env.valid_from <= as_of)
            and (env.valid_to is None or as_of < env.valid_to))


def audited(ctx: AuditCtx, doc_id: str) -> bool:
    """Whether the checks of in-force units cover the units of `doc_id`: it is in force, or it is
    superseded and the audit includes superseded units."""
    env = ctx.envelopes.get(doc_id)
    return in_force(env, ctx.as_of) or (
        ctx.include_superseded and env is not None and env.superseded_by is not None)


def reslice(ctx: AuditCtx, doc_id: str, start: int, end: int) -> Span:
    """The span as evidence, its quote read from the stored text."""
    if doc_id not in ctx._texts:
        ctx._texts[doc_id] = ctx.store.text(doc_id)
    return Span(doc_id=doc_id, start=start, end=end, quote=ctx._texts[doc_id][start:end])


def finding(check: Check, key: dict[str, Any], *, also: dict[str, Any], evidence: list[Span],
            detail: str, repair: list[Kind]) -> Finding:
    """A finding whose id is the hash of the values of `key`, in order; its subject is `key` and
    `also` (what a reader needs beside the key and what a rebuild may change)."""
    return Finding(finding_id=finding_id(check, list(key.values())), check=check,
                   severity=SEVERITY[check], subject=key | also, evidence=evidence,
                   detail=detail, repair=repair)


def by_id(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: f.finding_id)
