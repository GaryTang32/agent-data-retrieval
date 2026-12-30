"""Checks of what the store says twice (Phase 6 spec §5): `definition_conflict`, one term of one
scope defined in two ways; `duplicate_unit`, one text in two documents; and `value_conflict`, two
values for one draw. Each speaks of what is in force together: two members conflict only when the
validity of their documents overlaps, so with `include_superseded` the versions of one text, of
which each ends where the next begins, do not. A finding lists every member the audit sees, and
its id names what they share, never a member."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

from adr_store.curation.checks.common import (
    CHECKS,
    QUOTE_MAX,
    AuditCtx,
    audited,
    by_id,
    finding,
    overlap,
    reslice,
)
from adr_store.curation.config import curation_config
from adr_store.curation.model import Finding, Span
from adr_store.tables.contracts import load_contracts
from adr_store.tables.parse import base_key
from adr_store.tables.provenance import RowRecord
from adr_store.units.envelope import Unit, text_sha256


def _in_conflict[T: (Unit, RowRecord)](ctx: AuditCtx, members: Iterable[T],
                                       differ: Callable[[T, T], bool]) -> list[T]:
    """The members that `differ` from another one that is in force on a day they are."""
    members = list(members)
    return [a for a in members if any(
        differ(a, b) and overlap(ctx, a.doc_id, b.doc_id) for b in members)]


def _groups(ctx: AuditCtx, key: Callable[[Unit], tuple | None]) -> dict[tuple, list[Unit]]:
    """The audited units by `key`, each group in the order of text, then unit id."""
    out: dict[tuple, list[Unit]] = {}
    for u in sorted(ctx.units, key=lambda u: (u.hashes["text"], u.unit_id)):
        if audited(ctx, u.doc_id) and (k := key(u)) is not None:
            out.setdefault(k, []).append(u)
    return {k: us for k, us in out.items() if len(us) > 1}


def definition_conflict(ctx: AuditCtx) -> list[Finding]:
    """One finding per term and scope with different definitions; it names every one."""
    def term(u: Unit) -> tuple | None:
        return None if u.type != "concept" else (
            base_key(u.body["pref_label"]), u.body["scope"]["kind"], u.body["scope"]["ref"])

    def text(u: Unit) -> str:
        return text_sha256(u.body["definition"]["text"])

    out = []
    for (label, kind, ref), units in _groups(ctx, term).items():
        if hit := _in_conflict(ctx, units, lambda a, b: text(a) != text(b)):
            out.append(finding(
                "definition_conflict", {"label": label, "scope_kind": kind, "scope_ref": ref},
                also={"unit_ids": [u.unit_id for u in hit]},
                evidence=[reslice(ctx, u.doc_id, *u.body["definition"]["span"]) for u in hit],
                detail=f"{label!r} has {len({text(u) for u in hit})} different definitions for "
                       f"{ref} in force at once",
                repair=["retire", "waive"]))
    return by_id(out)


def duplicate_unit(ctx: AuditCtx) -> list[Finding]:
    """One finding per text that units of one type in different documents have."""
    out = []
    for (type_, text), units in _groups(ctx, lambda u: (u.type, u.hashes["text"])).items():
        if hit := _in_conflict(ctx, units, lambda a, b: a.doc_id != b.doc_id):
            out.append(finding(
                "duplicate_unit", {"type": type_, "text_sha256": text},
                also={"unit_ids": [u.unit_id for u in hit]},
                evidence=[reslice(ctx, u.doc_id, r.start, min(r.end, r.start + QUOTE_MAX))
                          for u in hit for r in u.source_refs[:1]],
                detail=f"{len({u.doc_id for u in hit})} documents in force have a {type_} of "
                       f"this text", repair=["retire", "waive"]))
    return by_id(out)


# -- value_conflict ------------------------------------------------------------------------------

def _spans(ctx: AuditCtx, r: RowRecord, column: str) -> list[Span]:
    """Where the row's value stands in the text; the row's first located value for one that has
    no place (a null)."""
    for c in (column, *r.prov):
        prov = r.prov.get(c)
        found = [reslice(ctx, p.doc_id, p.start, p.end)
                 for p in (prov if isinstance(prov, list) else [prov])
                 if p is not None and p.span is not None]
        if found:
            return found
    return []


def value_conflict(ctx: AuditCtx) -> list[Finding]:
    """One finding per draw (or section) and column with different values in force at once, and
    one, without a column, per draw of which the table writer rejected a second row. Only the
    tables and columns of `value_columns` are read (P21). The values of a rejected row are not in
    the store, so its finding has no quote."""
    out = []
    contracts = None
    for table, columns in curation_config().value_columns.items():
        rows = [r for r in ctx.tables.get(table, []) if audited(ctx, r.doc_id)]
        again = [r for r in ctx.duplicate_keys.get(table, []) if audited(ctx, r["doc_id"])]
        if not rows and not again:
            continue
        contracts = contracts or load_contracts()
        key = [k for k in contracts[table].key if k != "version"]

        def add(values: list, column: str | None, *, also: dict[str, Any], evidence: list[Span],
                detail: str, table: str = table, key: list[str] = key) -> None:
            what = ", ".join(f"{k} {v}" for k, v in zip(key, values, strict=True))
            out.append(finding("value_conflict", {"table": table, "key": values,
                                                  "column": column}, also=also,
                               evidence=evidence, detail=f"{table}, {what}: {detail}",
                               repair=["waive"]))

        groups: dict[str, list[RowRecord]] = {}
        for r in rows:
            groups.setdefault(json.dumps([r.row[k] for k in key]), []).append(r)
        for values, members in groups.items():
            members.sort(key=lambda r: (str(r.row["version"]), r.doc_id))
            for c in columns:
                hit = _in_conflict(ctx, [r for r in members if c in r.row],
                                   lambda a, b, c=c: a.row[c] != b.row[c])
                if hit:
                    said = ", ".join(f"{json.dumps(r.row[c], ensure_ascii=False)} "
                                     f"({r.row['version']})" for r in hit)
                    add(json.loads(values), c,
                        also={"values": [{"doc_id": r.doc_id, "version": r.row["version"],
                                          "value": r.row[c]} for r in hit]},
                        evidence=[s for r in hit for s in _spans(ctx, r, c)],
                        detail=f"different values of {c} in force at once: {said}")

        # Which of the rows of a key was kept is not said, and a rejected one counts only beside
        # another that the audit sees: a store of only these documents would have kept it.
        repeated: dict[str, list[dict]] = {}
        for r in again:
            repeated.setdefault(json.dumps(r["key"], sort_keys=True), []).append(r)
        found: dict[str, list[dict]] = {}
        for members in repeated.values():
            full = members[0]["key"]
            members = [r["doc_id"] for r in members] + [
                r.doc_id for r in rows if all(r.row[k] == v for k, v in full.items())]
            if len(members) > 1:
                found.setdefault(json.dumps([full[k] for k in key]), []).extend(
                    {"doc_id": d, "version": full["version"]} for d in members)
        for values, members in found.items():
            add(json.loads(values), None, also={"rows": sorted(
                members, key=lambda r: (str(r["version"]), r["doc_id"]))}, evidence=[],
                detail="the tables build found more than one row of this key and rejected all but "
                       "one")
    return by_id(out)


CHECKS["definition_conflict"] = definition_conflict
CHECKS["duplicate_unit"] = duplicate_unit
CHECKS["value_conflict"] = value_conflict
