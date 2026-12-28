"""What a proposal of each kind must hold (Phase 6 spec §7).

A decision set is always applied to the base, the uncurated units (spec §8), so a target is looked
up there and not among the units in use, where an applied decision has already changed it. A
finding is one of the units in use, as `adr audit` reports it, with or without
`--include-superseded`; one that is waived already is still a finding here."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

from adr_store.applicability import chain_of
from adr_store.curation.checks import CHECKS
from adr_store.curation.checks.references import references
from adr_store.curation.model import Kind, Proposal, Span
from adr_store.curation.shape import CurationError, day, is_line, misshapen
from adr_store.curation.view import View, about
from adr_store.units.ecfr import provisions
from adr_store.units.overlay import _model_fields

LABEL_MAX = 120


def _sliced(view: View, evidence: list[Span]) -> None:
    for s in evidence:
        view.document(s.doc_id)
        if not s.quote:
            raise CurationError("a quote of the evidence is empty")
        if view.store.text(s.doc_id)[s.start:s.end] != s.quote:
            raise CurationError(f"document {s.doc_id} does not hold the quote at {s.start}-"
                                f"{s.end}")


def _quotes_from(view: View, p: Proposal, doc_id: str, *, versions: bool = False,
                 needed: bool = True) -> None:
    """The evidence is quotes of `doc_id` or, with `versions`, of a version of it."""
    if needed and not p.evidence:
        raise CurationError(f"{p.kind} needs a quote as evidence")
    _sliced(view, p.evidence)
    chain = chain_of(view.store.source(doc_id)) if versions else None
    for s in p.evidence:
        if s.doc_id != doc_id and (
                chain is None or chain_of(view.store.source(s.doc_id)) != chain):
            raise CurationError(f"{p.kind} takes quotes from the document itself"
                                f"{' or another version of it' if versions else ''} only, not "
                                f"from {s.doc_id}")


def _one_label(what: str, text: str) -> None:
    if not (is_line(text) and len(text) <= LABEL_MAX and any(ch.isalnum() for ch in text)):
        raise CurationError(f"the {what} must be one line of 1 to {LABEL_MAX} characters with a "
                            f"letter or digit")


def _waive(view: View, p: Proposal, as_of: date, deciding: bool) -> None:
    id_, check = p.target["finding_id"], p.target["check"]
    f = view.finding(id_, as_of, [check])
    if f is None:
        raise CurationError(f"there is no finding {id_} of {check}")
    if "waive" not in f.repair:
        raise CurationError(f"waive does not settle a finding of {check}")
    _sliced(view, p.evidence)
    lacks = [s for s in f.evidence if s not in p.evidence]
    if deciding and lacks:
        # the steward sees more documents than the proposer did
        raise CurationError(
            f"the waiver does not hold all the evidence that finding {id_} has for you; it lacks "
            + ", ".join(f"{s.doc_id[:12]} {s.start}-{s.end}" for s in lacks)
            + "; reject it and propose one that does")
    if not deciding and (lacks or any(s not in f.evidence for s in p.evidence)):
        raise CurationError("the evidence of a waiver must be exactly the evidence of its "
                            "finding, as `adr audit --json` gives it")


def _set_end(view: View, p: Proposal) -> None:
    doc_id = view.document(p.target["doc_id"])
    env = view.base.envelopes.get(doc_id)
    if env is None:
        raise CurationError(f"there are no validity dates of document {doc_id}; run `adr "
                            f"applicability derive` first")
    if env.superseded_by is not None:
        raise CurationError(f"document {doc_id} has a newer version, with which it ends")
    if env.valid_from is not None and date.fromisoformat(p.change["valid_to"]) <= env.valid_from:
        raise CurationError(f"valid_to must be later than {env.valid_from}, the first day of the "
                            f"document")
    _quotes_from(view, p, doc_id)


def _resolve_ref(view: View, p: Proposal) -> None:
    doc_id = view.document(p.target["doc_id"])
    ref, target, k = (p.target[key] for key in ("canonical_ref", "target_ref", "k"))
    if not any((u.canonical_ref, x["target_ref"], n, x["resolution"]) == (
            ref, target, k, "dangling")
            for u, x, n in references(u for u in view.base.units if u.doc_id == doc_id)):
        raise CurationError(f"there is no such dead reference: {ref} to {target}, number {k}, in "
                            f"document {doc_id}")
    # as the units build resolves one: a section is there when a paragraph of it is
    to = p.change["resolved_ref"]
    found = [x for x in provisions(view.store, doc_id)
             if x.provision_id == to or x.provision_id.startswith(f"{to}(")]
    if not found:
        raise CurationError(f"document {doc_id} holds no provision {to}")
    _quotes_from(view, p, doc_id)
    start, end = min(x.start for x in found), max(x.end for x in found)
    if not all(start <= s.start and s.end <= end for s in p.evidence):
        raise CurationError(f"the evidence must be quoted from {to}")


def _add_alias(view: View, p: Proposal) -> None:
    unit, label = view.unit(p.target["unit_id"]), p.change["label"]
    if unit.type != "concept":
        raise CurationError(f"unit {unit.unit_id} is not a concept")
    _one_label("label", label)
    _quotes_from(view, p, unit.doc_id, versions=True)
    if not any(label.casefold() in s.quote.casefold() for s in p.evidence):
        raise CurationError("no quote of the evidence holds the label")


def _retire(view: View, p: Proposal) -> None:
    unit = view.unit(p.target["unit_id"])
    if p.reason is None or not p.reason.strip():
        raise CurationError("retire needs a reason")
    _quotes_from(view, p, unit.doc_id, versions=True, needed=False)


def _confirm_field(view: View, p: Proposal) -> None:
    unit, name = view.unit(p.target["unit_id"]), p.target["field"]
    field = _model_fields(unit).get(name)
    if field is None or field["value"] is None:
        raise CurationError(f"unit {unit.unit_id} has no model-written value {name}")
    _sliced(view, p.evidence)
    if {(s.doc_id, s.start, s.end) for s in p.evidence} != {
            (unit.doc_id, *q["span"]) for q in field["quotes"]}:
        raise CurationError(f"the evidence must be exactly the quotes of {name}")


def _review(view: View, p: Proposal) -> None:
    _quotes_from(view, p, view.unit(p.target["unit_id"]).doc_id, versions=True, needed=False)


def _add_unit(view: View, p: Proposal) -> None:
    doc_id = view.document(p.target["doc_id"])
    if p.change["type"] == "faq" and view.base.corpus != "bench":
        raise CurationError("an FAQ can be added to the bench corpus only")
    if p.change["type"] == "concept":
        _one_label("title", p.change["title"])
    elif not is_line(p.change["title"]):
        raise CurationError("the title must be one line of text")
    _quotes_from(view, p, doc_id)


_RULES: dict[Kind, Callable[[View, Proposal], None]] = {
    "set_end": _set_end, "resolve_ref": _resolve_ref, "add_alias": _add_alias, "retire": _retire,
    "confirm_field": _confirm_field, "review": _review, "add_unit": _add_unit}


def check(view: View, p: Proposal, as_of: date, *, deciding: bool = False) -> None:
    """CurationError unless `p` holds on what `view` shows, on `as_of`. When a steward is
    `deciding`, a waiver must hold all the evidence they see, and may hold more."""
    if (problem := misshapen(p)) is not None:
        raise CurationError(problem)
    if p.kind == "waive":
        _waive(view, p, as_of, deciding)
    else:
        _RULES[p.kind](view, p)


def answers(view: View, p: Proposal) -> None:
    """A finding's id is the hash of what its documents share, so it tells who can work it out
    that the finding exists."""
    if p.answers is None or p.answers == p.target.get("finding_id"):
        return
    f = view.finding(p.answers, day(p), CHECKS)
    if f is None:
        return      # a gap, or nothing the proposer can see: which of them is not said
    if p.kind not in f.repair:
        raise CurationError(f"{p.kind} does not settle a finding of {f.check}: leave out what it "
                            f"answers")
    if not about(f.subject, f.evidence) <= about(p.target, p.evidence):
        raise CurationError("the finding is about documents that this proposal does not name, and "
                            "who sees the proposal need not see them: leave out what it answers")
