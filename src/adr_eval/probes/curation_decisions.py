"""Decisions to measure with (Phase 6 criteria R2, R3, N1 and S1): proposals of every kind, made
from what a store itself holds, with a fixed seed. They are not good advice: a unit is retired
because the draw fell on it. Each holds under the rules of its kind (spec §7), and no two change
one thing, so that all can be approved."""

from __future__ import annotations

import json
import random
import re
from collections.abc import Iterator
from datetime import date, timedelta
from typing import get_args

from adr_eval.probes.curation_setup import AS_OF, draft
from adr_store.curation.checks import AuditCtx
from adr_store.curation.model import Finding, Kind, Proposal, Span
from adr_store.units.ecfr import provisions
from adr_store.units.envelope import Unit
from adr_store.units.overlay import _model_fields

KINDS: tuple[Kind, ...] = get_args(Kind)
END = date(2026, 6, 1)
QUOTE = 80
_PHRASE = re.compile(r"(?<!\w)[A-Za-z]{4,} [a-z]{4,}(?!\w)")
# a waiver of these checks names every document of its finding in its quotes
_WAIVED = ("dead_reference", "open_ended", "version_overlap", "definition_conflict",
           "unverified_field", "duplicate_unit")


def span(ctx: AuditCtx, doc_id: str, start: int, end: int) -> Span:
    return Span(doc_id=doc_id, start=start, end=end, quote=ctx.store.text(doc_id)[start:end])


def _live(ctx: AuditCtx, doc_id: str) -> bool:
    e = ctx.envelopes.get(doc_id)
    return e is not None and e.superseded_by is None and e.status != "proposed_rule" and (
        e.valid_to is None or e.valid_to > AS_OF)


def _first(ctx: AuditCtx, u: Unit) -> Span:
    r = u.source_refs[0]
    return span(ctx, r.doc_id, r.start, min(r.end, r.start + QUOTE))


def _definition(ctx: AuditCtx, u: Unit) -> tuple[Span, str] | None:
    """The definition of a concept as a quote, and two words of it that are none of its labels."""
    q = span(ctx, u.doc_id, *u.body["definition"]["span"])
    have = {x.casefold() for x in (u.body["pref_label"], *u.body["alt_labels"],
                                   *u.body["hidden_labels"])}
    words = next((m[0] for m in _PHRASE.finditer(q.quote) if m[0].casefold() not in have), None)
    return None if words is None or q.quote != u.body["definition"]["text"] else (q, words)


def _plain(ctx: AuditCtx) -> set[str]:
    """The documents that hold no rule and no procedure, which the golden sets ask for."""
    return {u.doc_id for u in ctx.units} - {
        u.doc_id for u in ctx.units if u.type in ("rule_card", "procedure")}


def _of(kind: Kind, ctx: AuditCtx, findings: list[Finding], units: list[Unit],
        rng: random.Random) -> Iterator[Proposal]:
    """Proposals of `kind`, in the order of the draw."""
    concepts = [u for u in units if u.type == "concept"]
    if kind == "waive":
        for f in rng.sample(findings, len(findings)):
            if f.check in _WAIVED and "waive" in f.repair and f.evidence:
                yield draft(kind, {"finding_id": f.finding_id, "check": f.check},
                            {"reason": "accepted"}, f.evidence, answers=f.finding_id)
    elif kind == "set_end":
        docs = sorted({u.doc_id: u for u in units}.items())
        for doc_id, u in rng.sample(docs, len(docs)):
            begins = ctx.envelopes[doc_id].valid_from
            end = END if begins is None or begins < END else begins + timedelta(days=1)
            yield draft(kind, {"doc_id": doc_id}, {"valid_to": end.isoformat()}, [_first(ctx, u)])
    elif kind == "resolve_ref":
        dead = [f for f in findings if f.check == "dead_reference"]
        for f in rng.sample(dead, len(dead)):
            to = next((p for p in provisions(ctx.store, f.subject["doc_id"]) if p.text), None)
            if to is not None:
                yield draft(kind, {k: f.subject[k] for k in (
                    "doc_id", "canonical_ref", "target_ref", "k")},
                    {"resolved_ref": to.provision_id}, [span(
                        ctx, to.doc_id, to.start, min(to.end, to.start + QUOTE))])
    elif kind in ("add_alias", "add_unit"):
        for u in rng.sample(concepts, len(concepts)):
            if (found := _definition(ctx, u)) is None:
                continue
            q, words = found
            if kind == "add_alias":
                yield draft(kind, {"unit_id": u.unit_id}, {"label": words}, [q])
            else:
                yield draft(kind, {"doc_id": u.doc_id}, {
                    "type": "concept", "title": words, "body": q.quote}, [q])
    elif kind == "confirm_field":
        for u in rng.sample(units, len(units)):
            for name, x in sorted(_model_fields(u).items()):
                if x["value"] is not None and x["quotes"]:
                    yield draft(kind, {"unit_id": u.unit_id, "field": name},
                                {"verdict": "verified"}, [span(ctx, u.doc_id, *q) for q in sorted(
                                    {tuple(q["span"]) for q in x["quotes"]})])
                    break
    else:
        for u in rng.sample(units, len(units)):
            if kind == "retire":
                yield draft(kind, {"unit_id": u.unit_id}, {}, [_first(ctx, u)],
                            reason="drawn by a probe")
            else:
                yield draft(kind, {"unit_id": u.unit_id}, {
                    "owner": "Records desk", "reviewed_at": "2026-12-01", "review_due": None})


def drafts(ctx: AuditCtx, findings: list[Finding], n: int, seed: int,
           kinds: tuple[Kind, ...] = KINDS, *, gentle: bool = False) -> list[Proposal]:
    """At most `n` proposals of each kind that the store of `ctx` can hold, by nobody in particular
    (`curation_setup.by`). A unit is in one of them at most, and so is a document that one ends.
    `gentle`: only what holds no rule and no procedure is ended or retired, and no concept, since a
    gate should let the set pass."""
    units = sorted((u for u in ctx.units if _live(ctx, u.doc_id)), key=lambda u: u.unit_id)
    plain = _plain(ctx)
    out: list[Proposal] = []
    used: set[str] = set()
    for kind in kinds:
        rng, got = random.Random(f"{seed}:decision:{kind}"), 0
        for p in _of(kind, ctx, findings, [u for u in units if u.doc_id in plain and (
                kind == "set_end" or u.type != "concept")] if gentle and kind in (
                "set_end", "retire") else units, rng):
            if got == n:
                break
            key = str(p.target.get("unit_id") or json.dumps([p.target, p.change]))
            if key not in used:
                used.add(key)
                out.append(p)
                got += 1
    return out
