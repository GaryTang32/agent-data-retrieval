"""A4 of the Phase 6 criteria (spec §11): planted faults are repaired by proposals and approvals of
a made-up steward, and the store is as good as before.

**What the audit says after the repairs is worked out here first.** It said one thing of the copy
before anything was planted, and another with the faults in it. Afterwards
- a planted fault that got no repair is still there: at least one of each check is left alone,
  where the store holds more than are repaired;
- a fault that was repaired is gone, and nothing new of the same check stands on its document, unit
  or provision, whatever its id;
- anything else that is new was there before the planting, which had hidden it;
- anything else that is gone came with the planting, or is about a unit that a repair retired or a
  document that one ended;
- what is waived is what a waiver of these repairs names.
Every other difference counts against the criterion.

**What was repaired is what its proposal says** (`_as_proposed`): the field as it was, and verified;
the reference as it was, resolved to the card of the provision that it was given, and its card
citing what the build would have it cite then; the review, the end and the units that are gone.

**The gates run inside `apply_set`.** Their report is compared with an evaluation made here on the
two builds, the one from before the repairs and the one now in use: each unit case by the hit rule
of its golden set, each graph item by its plan on a handle of the build, each dev item by its
search. The documents that ended are those of the `set_end` proposals made here."""

from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from adr_eval.models import GoldenItem, load_items
from adr_eval.probes import curation_faults as cf
from adr_eval.probes.curation import SIZE, holds_tables, up_to
from adr_eval.probes.curation_decisions import span
from adr_eval.probes.curation_setup import (
    AS_OF,
    GRAPH_GOLD,
    READER,
    SECOND,
    UNITS_GOLD,
    Copy,
    Measured,
    NoAnswer,
    Options,
    apply,
    decided,
    draft,
    file_proposal,
    gold_arguments,
    gold_files,
    golden_file,
    names,
    pin_units,
    prepare,
)
from adr_store import handles
from adr_store.curation import state
from adr_store.curation.apply import ApplyResult
from adr_store.curation.audit import AuditReport, audit
from adr_store.curation.checks import AuditCtx, load_audit_ctx
from adr_store.curation.gaps import QuietTools
from adr_store.curation.model import Check, Finding, Proposal
from adr_store.curation.shape import CurationError
from adr_store.curation.state import Ids
from adr_store.curation.view import View
from adr_store.store import Store, StoreError
from adr_store.tools import ToolError
from adr_store.tools_graph import UNKNOWN_NODE
from adr_store.units.closure import CITES_PER_REF
from adr_store.units.ecfr import provisions
from adr_store.units.envelope import Unit

QUOTE = 300
TOP = 10            # the hits of a search that count, as in the check of `phase6`
# `stale_golden` last: what it plants cites superseded documents, and others put these in force
REPAIRED: tuple[Check, ...] = (
    "dead_reference", "open_ended", "unverified_field", "review_overdue", "version_overlap",
    "definition_conflict", "duplicate_unit", "value_conflict", "stale_golden")


class _Repairs:
    """A repair of each planted fault that rests on the store as it was before (`was`); a waiver
    where a proposal can do nothing else. A unit that planting read wrongly is retired, and not
    written anew: a label that only it had is lost to the search with it, which the gates see."""

    def __init__(self, was: AuditCtx, now: AuditCtx):
        self.was, self.now = was, now
        self.was_units = {u.unit_id: u for u in was.units}
        self.units = {u.unit_id: u for u in now.units}
        self.done: set[str] = set()         # units retired, and documents ended

    def of(self, f: Finding) -> list[Proposal]:
        """An answer is left out where the proposal does not name every document of the finding,
        which is refused."""
        docs = {s.doc_id for s in f.evidence} | {
            self.units[i].doc_id for i in f.subject.get("unit_ids", ()) if i in self.units}
        return [p.model_copy(update={
            "answers": None if p.kind == "retire" and len(docs) > 1 else f.finding_id})
            for p in getattr(self, f"_{f.check}")(f)]

    def _dead_reference(self, f: Finding) -> list[Proposal]:
        s, to = f.subject, f.subject["target_ref"]
        there = [p for p in provisions(self.now.store, s["doc_id"])
                 if p.provision_id == to or p.provision_id.startswith(f"{to}(")]
        return [draft("resolve_ref", {k: s[k] for k in (
            "doc_id", "canonical_ref", "target_ref", "k")}, {"resolved_ref": to}, [span(
                self.now, p.doc_id, p.start, min(p.end, p.start + QUOTE)) for p in there[:1]])]

    def _open_ended(self, f: Finding) -> list[Proposal]:
        was = self.was.envelopes[f.subject["doc_id"]]
        at = next((p for p in was.provenance if p.field == "valid_to"), None)
        quote = f.evidence if at is None or at.char_start is None else [
            span(self.now, was.doc_id, at.char_start, at.char_end)]
        return [draft("set_end", {"doc_id": was.doc_id}, {"valid_to": was.valid_to.isoformat()},
                      quote)]

    def _version_overlap(self, f: Finding) -> list[Proposal]:
        out = []
        for u in self._planted(f):
            was = self.was.envelopes[u.doc_id]
            if u.doc_id in self.done or was.superseded_by is None:
                continue
            self.done.add(u.doc_id)
            end = was.valid_to or self.was.envelopes[was.superseded_by].valid_from
            r = u.source_refs[0]
            out.append(draft("set_end", {"doc_id": u.doc_id}, {"valid_to": end.isoformat()}, [
                span(self.now, u.doc_id, r.start, min(r.end, r.start + QUOTE))]))
        return out

    def _planted(self, f: Finding) -> list[Unit]:
        """The units of the finding that planting put in force again or changed: all but one, when
        it is all of them."""
        units = [self.units[i] for i in f.subject["unit_ids"]]

        def rank(u: Unit) -> tuple:
            was = self.was_units.get(u.unit_id)
            return (self.was.envelopes[u.doc_id].superseded_by is None,
                    was is not None and was.hashes["text"] == u.hashes["text"], u.unit_id)

        units.sort(key=rank)
        return [u for u in units if not all(rank(u)[:2])][:len(units) - 1]

    def _definition_conflict(self, f: Finding) -> list[Proposal]:
        out = []
        for u in self._planted(f):
            if u.unit_id not in self.done and u.doc_id not in self.done:
                self.done.add(u.unit_id)
                out.append(draft("retire", {"unit_id": u.unit_id}, {}, reason="misread"))
        return out

    _duplicate_unit = _definition_conflict

    def _unverified_field(self, f: Finding) -> list[Proposal]:
        name = f.subject["field"]
        return [draft("confirm_field", {"unit_id": i, "field": name}, {"verdict": "verified"}, [
            span(self.now, self.units[i].doc_id, *q) for q in sorted(
                {tuple(q["span"]) for q in self.units[i].body[name]["quotes"]})])
            for i in f.subject["unit_ids"] if i not in self.done]

    def _review_overdue(self, f: Finding) -> list[Proposal]:
        return [draft("review", {"unit_id": i}, {
            "owner": None, "reviewed_at": AS_OF.isoformat(), "review_due": "2027-12-28"})
            for i in f.subject["unit_ids"] if i not in self.done]

    def _waived(self, f: Finding) -> list[Proposal]:
        # `stale_golden` is shown to stewards only, so another steward than the one who decides
        return [draft("waive", {"finding_id": f.finding_id, "check": f.check},
                      {"reason": "accepted"}, f.evidence,
                      by=SECOND if f.check == "stale_golden" else READER)]

    _stale_golden = _value_conflict = _waived


# -- what the audit should say afterwards ----------------------------------------------------------

def _about(f: Finding) -> set[tuple]:
    """What the finding is about, in the words of its check: a provision of a document or of all, a
    label in a scope, units, an item, a table row, or a whole document."""
    s = f.subject
    out = {("unit", i) for i in (*s.get("unit_ids", ()), *([s["unit_id"]] if "unit_id" in s
                                                           else []))}
    if "canonical_ref" in s:
        out.add(("provision", s.get("doc_id"), s["canonical_ref"]))
    elif "doc_id" in s:
        out.add(("document", s["doc_id"]))
    for keys in (("label", "scope_kind", "scope_ref"), ("type", "text_sha256"), ("item_id",),
                 ("table", "key")):
        if all(k in s for k in keys):
            out.add((keys[0], *(str(s[k]) for k in keys)))
    return out


def _compare(sound: AuditReport, faulty: AuditReport, after: AuditReport,
             repaired: dict[str, Finding], left: set[str], made: list[Proposal], m: Measured
             ) -> None:
    """The report after the repairs against what it should be (module docstring)."""
    was, had = ({f.finding_id: f for f in r.findings} for r in (sound, faulty))
    now = {f.finding_id: f for f in after.findings}
    waivers = {p.target["finding_id"] for p in made if p.kind == "waive"}
    done = {p.target[k] for p in made if p.kind in ("retire", "set_end")
            for k in ("unit_id", "doc_id") if k in p.target}
    places = {(f.check, x) for f in repaired.values() for x in _about(f)}
    n = Counter()
    for i, f in now.items():
        if i in repaired or i in had:
            continue            # a repaired one is counted by its check
        if i in was:
            n["back_from_before"] += 1
        elif any((f.check, x) in places for x in _about(f)):
            n["same_place"] += 1
            m.fail("another finding of the same check where a fault was repaired", check=f.check,
                   subject=f.subject)
        else:
            n["unexplained"] += 1
            m.fail("a new finding that nothing explains", check=f.check, subject=f.subject)
    for i, f in had.items():
        if i in now or i in repaired:
            continue
        docs = {s.doc_id for s in f.evidence} | {x[1] for x in _about(f) if x[0] in (
            "document", "provision")}
        units = {x[1] for x in _about(f) if x[0] == "unit"}
        if (i in was or i in left) and not (docs | units) & done:
            n["lost"] += 1
            m.fail("a finding that no repair was about is gone", check=f.check, subject=f.subject)
        else:
            n["gone_with_them"] += 1
    for i in set(after.waived) ^ {i for i in waivers if i in had and i not in now}:
        n["waived_otherwise"] += 1
        m.fail("what is waived is not what was asked for", id=i)
    if (after.not_run, after.checks) != (faulty.not_run, faulty.checks):
        n["not_run"] += 1
        m.fail("other checks ran after the repairs", before=faulty.not_run, after=after.not_run)
    m.counts["findings_after"] = {k: n[k] for k in (
        "same_place", "unexplained", "lost", "waived_otherwise", "not_run", "back_from_before",
        "gone_with_them")}


# -- what the repairs did --------------------------------------------------------------------------

def _reference(was: AuditCtx, target: dict) -> tuple[Unit, int]:
    """The card and the place in it of the reference that a proposal names: number `k` of those from
    one provision to one target, in the order of the text."""
    cards = sorted((u for u in was.units if u.type == "rule_card" and (
        u.doc_id, u.canonical_ref) == (target["doc_id"], target["canonical_ref"])),
        key=lambda u: (u.source_refs[0].start, u.unit_id))
    return [(u, i) for u in cards for i, x in enumerate(u.body["cross_refs"])
            if x["target_ref"] == target["target_ref"]][target["k"]]


def _as_proposed(was: AuditCtx, now: AuditCtx, made: list[Proposal], m: Measured) -> None:
    """Each thing that a repair was about, in the store `now`, against what the proposal makes of
    how it `was` just before."""
    old, new = ({u.unit_id: u for u in ctx.units} for ctx in (was, now))
    retired = {p.target["unit_id"] for p in made if p.kind == "retire"}
    row = m.counts["repaired"] = {}
    resolved: dict[str, dict[int, str]] = {}    # by card and place in it, to what
    for p in made:
        if p.kind == "resolve_ref":
            u, i = _reference(was, p.target)
            resolved.setdefault(u.unit_id, {})[i] = p.change["resolved_ref"]
    card_at = {(x.doc_id, x.source_refs[0].start, x.source_refs[0].end): x.unit_id
               for x in old.values() if x.type == "rule_card"}
    provs = {d: sorted(provisions(was.store, d), key=lambda x: x.start)
             for d in {old[i].doc_id for i in resolved}}

    def cited(u: Unit, refs: list[str | None]) -> list[tuple]:
        """What a card cites that refers to `refs`, by the rule of `adr_store.units.closure`: of
        each, the first `CITES_PER_REF` provisions at or under it but the card's own, each once,
        with its card if it has one. A retired card is not cited, nor is another in its place."""
        own, out = (u.source_refs[0].start, u.source_refs[0].end), {}
        for to in refs:
            if to is None or " CFR part " in to:
                continue
            under = [x for x in provs[u.doc_id] if (x.start, x.end) != own and (
                x.provision_id == to or x.provision_id.startswith(f"{to}("))]
            for x in under[:CITES_PER_REF]:
                at = x.start, x.end
                out.setdefault(at, (x.provision_id, u.doc_id, at, card_at.get((u.doc_id, *at))))
        return [x for x in out.values() if x[3] not in retired]

    def want(p: Proposal) -> tuple[object, object]:
        """What should be there, and what is."""
        if p.kind == "retire":
            return None, new.get(p.target["unit_id"])
        if p.kind == "set_end":
            doc, end = p.target["doc_id"], date.fromisoformat(p.change["valid_to"])
            return {end}, {now.envelopes[doc].valid_to} | {
                u.applicability.effective_to for u in now.units if u.doc_id == doc}
        if p.kind == "resolve_ref":
            u, i = _reference(was, p.target)
            to = min((x for x in old.values() if x.type == "rule_card" and (
                x.doc_id, x.canonical_ref) == (u.doc_id, p.change["resolved_ref"])),
                key=lambda x: (x.source_refs[0].start, x.unit_id), default=None)
            card = None if to is None or to.unit_id in retired else to.unit_id
            is_ = new.get(u.unit_id)
            return (u.body["cross_refs"][i] | {"resolution": "resolved", "target_unit": card},
                    cited(u, [resolved[u.unit_id].get(k) or (
                        x["target_ref"] if x["resolution"] == "resolved" else None)
                        for k, x in enumerate(u.body["cross_refs"])])), is_ and (
                    is_.body["cross_refs"][i], [
                        (e["ref"], e["doc_id"], tuple(e["span"]), e["unit_id"])
                        for e in is_.body["closure"] if e["relation"] == "cites"])
        u, is_ = old[p.target["unit_id"]], new.get(p.target["unit_id"])
        if p.kind == "confirm_field":
            name = p.target["field"]
            return u.body[name] | {"status": "verified"}, is_ and is_.body[name]
        given = {"owner": p.change["owner"], **{k: p.change[c] and date.fromisoformat(
            p.change[c]) for k, c in (("last_verified_at", "reviewed_at"),
                                      ("review_due", "review_due"))}}
        return u.governance.model_copy(update={
            k: v for k, v in given.items() if v is not None}), is_ and is_.governance

    for p in made:
        if p.kind == "waive":           # `_compare` reads what is waived
            continue
        n = row.setdefault(p.kind, {"n": 0, "as_proposed": 0})
        n["n"] += 1
        should, does = want(p)
        n["as_proposed"] += should == does
        if p.kind == "resolve_ref":     # what it was resolved to gives a card to cite
            u, _ = _reference(was, p.target)
            n["with_a_card"] = n.get("with_a_card", 0) + any(
                x[3] is not None for x in cited(u, [p.change["resolved_ref"]]))
        if should != does:
            m.fail("what was repaired is not what the proposal says", kind=p.kind, target=p.target,
                   should=str(should), does=str(does))


# -- the gates, evaluated again --------------------------------------------------------------------

class _At(QuietTools):
    """Tools of the operator whose graph calls and reads are on one handle, and log nothing."""

    def __init__(self, path: Path, handle: dict):
        super().__init__(path)
        self.at = handle

    def graph_find(self, *a, **kw):
        return super().graph_find(*a, handle=self.at, **kw)

    def graph_neighbors(self, *a, **kw):
        return super().graph_neighbors(*a, handle=self.at, **kw)

    def graph_paths(self, *a, **kw):
        return super().graph_paths(*a, handle=self.at, **kw)

    def read(self, *a, **kw):
        return super().read(*a, handle=self.at, **kw)


def _exact(tools: _At, item: Any, *, repaired: bool) -> bool:
    """Whether the plan of the item gives its answer. An error on the repaired build is a miss. On
    the one from before, asked before the apply and after it, it would hide such a miss; that a
    planted fault took a node away is none."""
    from adr_eval.golden import graph_plans
    from adr_eval.golden.graph import answer_key

    try:
        got = set(graph_plans.execute_plan(tools, item))
    except (ToolError, StoreError) as e:
        if repaired or str(e) == UNKNOWN_NODE:
            return False
        raise NoAnswer(f"the graph from before the repairs cannot be asked: {e}") from e
    return got == {answer_key(item.answer_type, g) for g in item.gold_ids}


def _exact_items(path: Path, at: tuple[Ids, dict], gold: dict, *, repaired: bool) -> set[str]:
    """The dev items of the graph that a build answers, by its ids and its handle."""
    if at[0].graph is None:
        return set()
    tools = _At(path, at[1])
    return {case.item_id for case in gold["graph_cases"]
            if case.item.split == "dev" and _exact(tools, case.item, repaired=repaired)}


def _evidence_found(tools: QuietTools, item: GoldenItem, handle: dict, day: date | None
                    ) -> set[int]:
    """The numbers of the evidence spans of the item that one search returns."""
    r = tools.search(item.question, TOP, filters=None if day is None else {
        "as_of": day.isoformat()}, handle=handle)
    places = [(h.doc_id, h.char_start, h.char_end) for h in r.hits]
    if any(h.alternates for h in r.hits):
        chunks = tools.active_index().chunks
        places += [(a.doc_id, chunks[a.chunk_id].char_start, chunks[a.chunk_id].char_end)
                   for h in r.hits for a in h.alternates]
    return {n for n, e in enumerate(item.evidence) if any(
        doc == e.doc_id and start < e.char_end and end > e.char_start
        for doc, start, end in places)}


def _row(name: str, before: set[str], after: set[str], cases: int, said: tuple | None,
         flips: set[str], m: Measured, **more) -> None:
    """One gate: what is found on each build here, and whether the product's report says so."""
    lost = before - after
    same = said == (cases, len(before), len(after)) and flips == lost
    m.counts["gates"][name] = {"cases": cases, "before": len(before), "after": len(after),
                               "flips": len(lost), "report_agrees": same} | more
    for i in sorted(lost):
        m.fail("a flip", gate=name, id=i)
    if not same:
        m.fail("the report of a gate is not what its two builds give", gate=name, reported=said,
               reported_flips=sorted(flips), flips=sorted(lost))


def _gates(c: Copy, opts: Options, gold: dict, old: tuple[Ids, dict], r: ApplyResult,
           ended: set[str], answered: set[str], m: Measured) -> None:
    """`answered`: the dev items of the graph that the build `old` answered before the apply."""
    path, corpus = c.fresh(), c.corpus
    new = state.serving(path), handles.current(path, Store.open(path).snapshot_id).model_dump()
    said = {x.name: (x.cases, x.base_hits, x.candidate_hits) for x in r.checks}
    m.counts["gates"] = {}

    sets: dict[str, list] = {}
    for case in gold["unit_cases"]:
        sets.setdefault(str(case.payload.get("corpus")), []).append(case)
    wanted = [Path(d).parent.name for d in UNITS_GOLD.get(corpus, ())]
    if not wanted:
        m.missing.append(f"the units gate: there is no golden set of units for {corpus}")
    m.missing += [f"the units gate: no cases of {name}" for name in wanted if not sets.get(name)]
    hits = {u: {case.case_id for case in gold["unit_cases"] if gold["unit_hit"](path, u, case)}
            for u in (old[0].units, new[0].units)}
    for name, cases in sorted(sets.items()):
        ids = {case.case_id for case in cases}
        _row(f"units {name}", hits[old[0].units] & ids, hits[new[0].units] & ids, len(ids),
             said.get(f"units {name}"), set(r.unit_flips) & ids, m)

    dev = [case for case in gold["graph_cases"] if case.item.split == "dev"]
    if None in (old[0].graph, new[0].graph):
        m.missing.append("the graph gate: the store has no graph")
        if old[0].graph != new[0].graph:
            m.fail("the graph is gone with the repairs")
    elif not dev:
        m.missing.append("the graph gate: no cases" if corpus in GRAPH_GOLD else
                         f"the graph gate: there is no golden set of the graph for {corpus}")
    else:
        exact = [_exact_items(path, at, gold, repaired=at is new) for at in (old, new)]
        if exact[0] != answered:
            m.fail("the graph from before the repairs gives other answers after them",
                   before=sorted(answered), after=sorted(exact[0]))
        _row("graph", *exact, len(dev), said.get("graph"),
             set(r.graph_flips) | set(r.base_graph_flips), m)

    golden = gold_files(corpus, opts)[2]
    if golden is None:
        if corpus == "gov":
            m.missing.append("the dev items of gov: no golden file")
        return
    items = [i for i in load_items(golden) if i.split == "dev" and i.status != "rejected"]
    tools = QuietTools(path)
    found = {(i.id, k, day): _evidence_found(tools, i, h, day)
             for i in items for k, h in enumerate((old[1], new[1])) for day in (None, AS_OF)}
    kept = [{i.id for i in items if any(found[i.id, k, day] for day in (None, AS_OF))}
            for k in (0, 1)]
    gone = {i.id: {i.evidence[n].doc_id for day in (None, AS_OF)
                   for n in found[i.id, 0, day] - found[i.id, 1, day]} for i in items}
    lost = {i for i, docs in gone.items() if docs - ended}
    exempt = sum(1 for docs in gone.values() if docs and docs <= ended)
    report = next((x for x in r.checks if x.name == "retrieval"), None)
    same = report is not None and (len(items), *map(len, kept), exempt) == (
        report.cases, report.base_hits, report.candidate_hits, report.exempt) and (
        set(r.retrieval_lost) == lost)
    m.counts["retrieval"] = {"items": len(items), "before": len(kept[0]), "after": len(kept[1]),
                             "lost": len(lost), "exempt": exempt, "report_agrees": same}
    for i in sorted(lost):
        m.fail("a dev item lost its evidence, in a document that no repair ended", id=i)
    if not same:
        m.fail("the report on the dev items is not what the two builds give", reported=None if
               report is None else vars(report), lost=sorted(lost), exempt=exempt)


# -- the measurement -------------------------------------------------------------------------------

def applied_repairs(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """A4: faults of every check that a proposal can settle, planted in one copy, and repaired by
    proposals, a made-up steward's approvals and one `apply_set` with the golden sets."""
    m = Measured({"asked": opts.n, "checks": {}, "proposals": {}, "refused_proposals": 0})
    with m.asking():
        _applied_repairs(m, store, work, opts, seed)
    return m


def _applied_repairs(m: Measured, store: Path, work: Path, opts: Options, seed: int) -> None:
    c = prepare(store, work, "repaired", opts)
    path, corpus = c.path, c.corpus
    golden = path / cf.GOLDEN
    golden.write_bytes(b"")

    def report() -> AuditReport:
        return audit(path, docs=None, steward=True, snapshot=None, as_of=AS_OF)

    with golden_file(corpus, golden):
        sound = report()
        was = load_audit_ctx(path, docs=None, as_of=AS_OF, read_golden=False)
        planted: list[cf.Planted] = []
        alone: list[cf.Planted] = []
        for check in REPAIRED:
            if cf.can_hold(corpus, check) and opts.wants(check) and (
                    check != "value_conflict" or holds_tables(path)):
                drawn = up_to(cf.plant, path, check, opts.n + 1, seed)[0]
                planted += drawn[:opts.n]
                alone += drawn[opts.n:]
        pin_units(path)
        faulty = report()
        faults: dict[str, tuple[Finding, str]] = {}
        for p in planted:
            hit = next((f for f in faulty.findings if names(f, p.check, p.key)), None)
            row = m.counts["checks"].setdefault(p.check, {
                "planted": 0, "found": 0, "gone": 0, "waived": 0})
            row["planted"] += 1
            if hit is None:
                m.fail("a planted fault is not found, so its repair says nothing", check=p.check,
                       key=p.key)
            else:
                row["found"] += 1
                faults[hit.finding_id] = hit, p.check
        left = {f.finding_id for p in alone for f in faulty.findings if names(f, p.check, p.key)}
        m.counts["left_alone"] = len(left - faults.keys())
        for row in m.counts["checks"].values():
            row["n_below_20"] = row["planted"] < SIZE
        made = _propose_repairs(c, was, [f for f, _ in faults.values()], m)
        unrepaired = load_audit_ctx(path, docs=None, as_of=AS_OF, read_golden=False)
        gold = gold_arguments(c, opts)
        old = state.serving(path), handles.current(path, Store.open(path).snapshot_id).model_dump()
        answered = _exact_items(path, old, gold, repaired=False)
        m.changed = True
        try:
            r = apply(c, opts, gold)
        except StoreError as e:
            m.counts["applied"] = False
            m.fail("the repairs could not be applied", why=str(e))
            return
        m.counts |= {"applied": r.moved, "orphans": len(r.orphans)}
        for what, ids in (("a flip of the units", r.unit_flips), (
                "a flip of the graph", r.graph_flips), (
                "a flip of the base graph", r.base_graph_flips), (
                "a dev item lost its evidence", r.retrieval_lost), (
                "a decision could not be applied", [o.pid for o in r.orphans])):
            for i in ids:
                m.fail(f"{what}, as reported", id=i)
        if not r.moved:
            m.counts["reported_flips"] = {"units": len(r.unit_flips), "graph": len(
                r.graph_flips) + len(r.base_graph_flips), "retrieval": len(r.retrieval_lost)}
            m.fail("the repairs were not applied")
            return
        after = report()
    _as_proposed(unrepaired, load_audit_ctx(path, docs=None, as_of=AS_OF, read_golden=False), made,
                 m)
    now = {f.finding_id for f in after.findings}
    for id_, (f, check) in faults.items():
        m.counts["checks"][check]["gone"] += id_ not in now
        m.counts["checks"][check]["waived"] += id_ in after.waived
        if id_ in now:
            m.fail("a repaired fault is still found", check=check, subject=f.subject)
    _compare(sound, faulty, after, {i: f for i, (f, _) in faults.items()}, left, made, m)
    _gates(c, opts, gold, old, r, {p.target["doc_id"] for p in made if p.kind == "set_end"},
           answered, m)


def _propose_repairs(c: Copy, was: AuditCtx, faults: list[Finding], m: Measured) -> list[Proposal]:
    """Propose and approve the repairs; those that were."""
    now = load_audit_ctx(c.path, docs=None, as_of=AS_OF, read_golden=False)
    repairs = _Repairs(was, now)
    order = {check: k for k, check in enumerate((
        "version_overlap", "definition_conflict", "duplicate_unit"))}      # they end and retire
    views = {who: View(c.path, c.caller(who)) for who in (READER, SECOND)}
    made: list[Proposal] = []
    for f in sorted(faults, key=lambda f: (order.get(f.check, len(order)), f.check, f.finding_id)):
        for p in repairs.of(f):
            try:
                decided(c, file_proposal(c, p, views[p.proposer]))
                made.append(p)
            except CurationError as e:
                m.counts["refused_proposals"] += 1
                m.fail("a repair was refused", check=f.check, kind=p.kind, why=str(e))
    m.counts["proposals"] = dict(sorted(Counter(p.kind for p in made).items()))
    return made
