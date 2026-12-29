"""The measurements of the Phase 6 criteria on faults, repairs and gaps (spec §11, A1 to A5). Those
on builds and reports (R1 to R3, T1) are in `probes.curation_builds`, those on what callers may do
and see (N1, S1, S2) in `probes.curation_access`, and what counts as passed is said in `phase6`. No
model is called.

Each measurement takes the store, a directory of its own to work in, the options and the seed, and
gives a `Measured`: totals, and what failed. It writes to scratch copies only
(`probes.curation_setup`); A3 and T1 make none, and only read.

**What is known is worked out without the audit.** The faults of A1, A2 and A4 are planted by code
that imports no check. A3 reads the store's files itself (`known_faults`). A5 takes things away and
asks the tools for them."""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import get_args

from adr_eval.probes import curation_faults as cf
from adr_eval.probes.curation_access import leak_probes
from adr_eval.probes.curation_builds import ingest
from adr_eval.probes.curation_decisions import span
from adr_eval.probes.curation_faults.validity import _without
from adr_eval.probes.curation_setup import (
    AS_OF,
    READER,
    SECOND,
    STEWARD,
    Copy,
    Measured,
    Options,
    apply,
    audited,
    build_all,
    build_graph_again,
    decided,
    draft,
    drop,
    file_proposal,
    forget_builds,
    golden_file,
    names,
    prepare,
    recipe,
    scratch_only,
)
from adr_store import acl
from adr_store.curation import state
from adr_store.curation.audit import audit
from adr_store.curation.checks import AuditCtx, load_audit_ctx
from adr_store.curation.config import curation_config
from adr_store.curation.gaps import gap_report
from adr_store.curation.model import Check, Finding, Proposal, Span
from adr_store.curation.shape import CurationError
from adr_store.curation.view import View
from adr_store.store import Store, StoreError
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.parse import base_key
from adr_store.tools import ToolError, Tools
from adr_store.units.ecfr import provisions
from adr_store.units.envelope import Unit

__all__ = ["applied_repairs", "known", "leak_probes", "planted_faults",
           "remove_terms_and_provisions", "removed_and_found"]

CHECKS: tuple[Check, ...] = get_args(Check)
COPIES = 12         # at most, for the faults of one check
QUOTE = 300


# -- A1 and A2: planted faults ---------------------------------------------------------------------

def _up_to(make: Callable, copy: Path, check: Check, n: int, seed: int) -> list[cf.Planted]:
    """`n` faults or near misses, or as many as the copy holds."""
    while n > 0:
        try:
            return make(copy, check, n, seed)
        except ValueError as e:
            holds = re.search(r"\bholds (\d+)\b", str(e))
            if holds is None or int(holds[1]) >= n:
                raise
            n = int(holds[1])
    return []


def _holds_tables(path: Path) -> bool:
    """Whether the store has the tables whose values `value_conflict` compares."""
    head = tables_overlay.read_head(path)
    return head is not None and bool(set(curation_config().value_columns) & {
        t.table for t in tables_overlay.load_manifest(path, head).tables})


def _key(p: cf.Planted) -> str:
    return json.dumps(p.key, sort_keys=True)


def planted_faults(store: Path, work: Path, opts: Options, seed: int, *, near: bool) -> Measured:
    """A1, and with `near` A2: per check that the corpus can hold, faults planted in fresh copies
    until there are `opts.n` different ones, or a copy adds none. With `near` as many near misses on
    copies that hold faults too, and every finding there that the copy did not have before planting
    and no planted fault explains."""
    m = Measured({"asked": opts.n, "checks": {}})
    first = prepare(store, work, "plain", opts, stewards=False)
    before = {f.finding_id for f in audited(first.path)[0]}
    corpus, tables = first.corpus, _holds_tables(first.path)
    drop(first.path, opts)
    for check in CHECKS:
        if not cf.can_hold(corpus, check) or not opts.wants(check):
            continue
        source, known = store, before
        if check == "value_conflict" and not tables:
            if opts.tables_store is None:
                m.missing.append("value_conflict: the store has no drawbridge tables, and no store "
                                 "that has them is given (--tables-store)")
                continue
            source, plain = opts.tables_store, prepare(opts.tables_store, work, "tables", opts,
                                                       stewards=False)
            known = {f.finding_id for f in audited(plain.path)[0]}
            drop(plain.path, opts)
        _measure_check(source, work, opts, seed, check, near, known, m)
    return m


def _measure_check(store: Path, work: Path, opts: Options, seed: int, check: Check, near: bool,
                   before: set[str], m: Measured) -> None:
    seen: set[str] = set()
    n = copies = hits = unexplained = faults = 0
    not_run: set[str] = set()
    while len(seen) < opts.n and copies < COPIES:
        c = prepare(store, work, f"{check}-{copies}", opts, stewards=False)
        planted = _up_to(cf.plant, c.path, check, opts.n if near else opts.n - len(seen),
                         seed + copies)
        drawn = _up_to(cf.near_misses, c.path, check, opts.n - len(seen), seed + copies
                       ) if near else planted
        new = [p for p in drawn if _key(p) not in seen]
        found, why = audited(c.path)
        drop(c.path, opts)
        copies += 1
        faults += len(planted)
        not_run |= set(why)
        for p in new:
            seen.add(_key(p))
            n += 1
            hit = any(names(f, check, p.key) for f in found)
            hits += hit
            if hit is near:
                m.fail("a near miss is flagged" if near else "a planted fault is not found",
                       check=check, key=p.key, copy=copies)
        if near:
            for f in found:
                if f.finding_id not in before and not any(
                        names(f, p.check, p.key) for p in planted):
                    unexplained += 1
                    m.fail("a finding that no planted fault explains", planted=check,
                           check=f.check, subject=f.subject, copy=copies)
        if not new:
            break
    m.counts["checks"][check] = {"n": n, "copies": copies, "not_run": sorted(not_run)} | (
        {"flagged": hits, "faults_beside": faults, "unexplained": unexplained} if near
        else {"found": hits})


# -- A3: the known faults of the real store --------------------------------------------------------

def _json_lines(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8") as f:
        for line in f:
            yield json.loads(line)


def known_faults(path: Path) -> tuple[Counter, set[str]]:
    """The references of the rules in force that lead nowhere (document, provision, target), and the
    temporary rules in force without an end, read from the store's own files."""
    path = Path(path)
    snapshot = (path / "HEAD").read_text().strip()
    units = (path / "units" / "HEAD").read_text().strip()
    manifest = json.loads((path / "units" / snapshot / f"units-{units[:16]}.json").read_bytes())
    dates = json.loads((path / "applicability" / snapshot / "envelope-1.json").read_bytes()
                       )["records"]
    day = AS_OF.isoformat()

    def in_force(e: dict) -> bool:
        return e["superseded_by"] is None and e["status"] != "proposed_rule" and (
            e["valid_from"] is None or e["valid_from"] <= day) and (
            e["valid_to"] is None or e["valid_to"] > day)

    cards = next((u["file"] for u in manifest["units"] if u["type"] == "rule_card"), None)
    dead = Counter(
        (u["doc_id"], u["canonical_ref"], x["target_ref"])
        for u in (() if cards is None else _json_lines(path / "units" / snapshot / cards))
        if in_force(dates[u["doc_id"]])
        for x in u["body"]["cross_refs"] if x["resolution"] == "dangling")
    endless = {d for d, e in dates.items() if e["status"] == "temporary_rule"
               and e["valid_to"] is None and e["superseded_by"] is None}
    return dead, endless


def known(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """A3: the audit of the store itself against `known_faults`, and its other errors."""
    r = audit(store, docs=None, steward=True, snapshot=None, as_of=AS_OF)
    m = Measured({"expected": {"dead_reference": opts.expected[0], "open_ended": opts.expected[1]}})
    if r.corpus != "gov":
        m.missing.append("the known faults are those of the gov store")
        return m
    dead, endless = known_faults(store)
    listed = Counter((f.subject["doc_id"], f.subject["canonical_ref"], f.subject["target_ref"])
                     for f in r.findings if f.check == "dead_reference")
    open_ = Counter(f.subject["doc_id"] for f in r.findings if f.check == "open_ended")
    ours = Counter(endless)
    m.counts |= {
        "dead_reference": {"known": dead.total(), "listed": (dead & listed).total(),
                           "listed_only": (listed - dead).total()},
        "open_ended": {"known": len(endless), "listed": (ours & open_).total(),
                       "listed_only": (open_ - ours).total()}}
    for x in ((dead - listed) + (listed - dead)).elements():
        m.fail("the audit and the store's files differ on a dead reference", reference=x)
    for x in ((ours - open_) + (open_ - ours)).elements():
        m.fail("the audit and the store's files differ on a missing end", document=x)
    others = [f for f in r.findings if f.severity == "error"
              and f.check not in ("dead_reference", "open_ended")]
    said = {} if opts.described is None else json.loads(Path(opts.described).read_bytes())
    lacks = [f for f in others if not str(said.get(f.finding_id, "")).strip()]
    m.counts |= {"other_errors": len(others), "other_errors_described": len(others) - len(lacks),
                 "not_run": sorted(r.not_run)}
    for f in lacks:
        m.tell("an error to examine and describe", id=f.finding_id, check=f.check, detail=f.detail)
    if lacks:
        m.missing.append(f"{len(lacks)} other error finding(s) are not described yet (--described)")
    m.missing += [f"{c} did not run" for c in sorted(r.not_run)]
    return m


# -- A4: repairs -----------------------------------------------------------------------------------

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


def applied_repairs(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """A4: faults of every check that a proposal can settle, planted in one copy, and repaired by
    proposals, a made-up steward's approvals and one `apply_set` with the golden sets."""
    m = Measured({"asked": opts.n, "checks": {}, "proposals": {}, "refused_proposals": 0})
    c = prepare(store, work, "repaired", opts)
    path, corpus = c.path, c.corpus
    was = load_audit_ctx(path, docs=None, as_of=AS_OF, read_golden=False)
    planted: list[cf.Planted] = []
    for check in REPAIRED:
        if cf.can_hold(corpus, check) and opts.wants(check) and (
                check != "value_conflict" or _holds_tables(path)):
            planted += _up_to(cf.plant, path, check, opts.n, seed)
    found, _ = audited(path)
    faults: dict[str, tuple[Finding, str]] = {}
    for p in planted:
        hit = next((f for f in found if names(f, p.check, p.key)), None)
        row = m.counts["checks"].setdefault(p.check, {"planted": 0, "found": 0, "gone": 0,
                                                      "waived": 0})
        row["planted"] += 1
        if hit is not None:
            row["found"] += 1
            faults[hit.finding_id] = hit, p.check
    golden = path / cf.GOLDEN
    if not golden.is_file():
        golden.write_bytes(b"")
    with golden_file(corpus, golden):
        _propose_repairs(c, was, [f for f, _ in faults.values()], m)
        try:
            r = apply(c, opts)
        except StoreError as e:
            m.counts["applied"] = False
            m.fail("the repairs could not be applied", why=str(e))
            return m
        after = audit(path, docs=None, steward=True, snapshot=None, as_of=AS_OF)
    left = {f.finding_id for f in after.findings}
    for id_, (f, check) in faults.items():
        m.counts["checks"][check]["gone"] += id_ not in left
        m.counts["checks"][check]["waived"] += id_ in after.waived
        if id_ in left:
            m.fail("a repaired fault is still found", check=check, subject=f.subject)
    had = {f.finding_id for f in found}
    new = [f for f in after.findings if f.finding_id not in had]
    gates = [x for x in r.checks if x.name != "retrieval"]
    m.counts |= {
        "applied": r.moved, "unit_flips": len(r.unit_flips), "graph_flips": len(
            r.graph_flips) + len(r.base_graph_flips),
        "gate_exemptions": sum(x.exempt for x in gates), "retrieval_lost": len(r.retrieval_lost),
        "retrieval_exempt": sum(x.exempt for x in r.checks if x.name == "retrieval"),
        "orphans": len(r.orphans), "new_findings": len(new),
        "gold": {x.name: {"cases": x.cases, "before": x.base_hits, "after": x.candidate_hits}
                 for x in r.checks}}
    for what, ids in (("a flip of the units", r.unit_flips), (
            "a flip of the graph", r.graph_flips), ("a flip of the base graph", r.base_graph_flips),
                      ("a dev item lost its evidence", r.retrieval_lost),
                      ("a decision could not be applied", [o.pid for o in r.orphans])):
        for i in ids:
            m.fail(what, id=i)
    for f in new:       # not a bar of the criterion: reported
        m.tell("a finding that was not there before the repairs", check=f.check, subject=f.subject)
    return m


def _propose_repairs(c: Copy, was: AuditCtx, faults: list[Finding], m: Measured) -> None:
    now = load_audit_ctx(c.path, docs=None, as_of=AS_OF, read_golden=False)
    repairs = _Repairs(was, now)
    order = {check: k for k, check in enumerate((
        "version_overlap", "definition_conflict", "duplicate_unit"))}      # they end and retire
    views = {who: View(c.path, c.caller(who)) for who in (READER, SECOND)}
    kinds: Counter = Counter()
    for f in sorted(faults, key=lambda f: (order.get(f.check, len(order)), f.check, f.finding_id)):
        for p in repairs.of(f):
            try:
                decided(c, file_proposal(c, p, views[p.proposer]))
                kinds[p.kind] += 1
            except CurationError as e:
                m.counts["refused_proposals"] += 1
                m.fail("a repair was refused", check=f.check, kind=p.kind, why=str(e))
    m.counts["proposals"] = dict(sorted(kinds.items()))


# -- A5: gaps --------------------------------------------------------------------------------------

def _labels(u: Unit) -> set[str]:
    b = u.body
    return {base_key(x) for x in (b["pref_label"], *b["alt_labels"])} | set(b["hidden_labels"])


def _whole_words(label: str, text: str) -> re.Match | None:
    words = r"\s+".join(map(re.escape, label.split()))
    return re.search(rf"(?<!\w){words}(?!\w)", text, re.IGNORECASE)


def remove_terms_and_provisions(store_copy: Path, n: int, seed: int, *,
                                opts: Options | None = None, sync: Callable[[], object]
                                = lambda: None) -> list[dict]:
    """Take `n` things that a caller can look up out of the scratch copy, half of them provisions
    and half terms, or terms only where there are no rules. For the provisions whole documents go,
    with all their versions, and every part is built again without them; the units that hold a term
    then go from the units in use. Each is given with its lookup (`tool`, `args`), without a date,
    and what it takes to bring it back. `sync` renews the access lists of the new snapshot."""
    path, opts = scratch_only(store_copy), opts or Options()
    out = _remove_provisions(path, n // 2, seed, opts, sync)
    return out + _remove_terms(path, n - len(out), seed)


def _live(ctx: AuditCtx, type_: str) -> list[Unit]:
    return sorted((u for u in ctx.units if u.type == type_ and (
        e := ctx.envelopes.get(u.doc_id)) is not None and e.superseded_by is None
        and e.status != "proposed_rule"), key=lambda u: u.unit_id)


def _remove_provisions(path: Path, n: int, seed: int, opts: Options, sync: Callable) -> list[dict]:
    ctx, like, store = (load_audit_ctx(path, docs=None, as_of=AS_OF, read_golden=False),
                        recipe(path), Store.open(path))
    cards: dict[str, list[Unit]] = {}
    chain = {d: members for members in acl.chains(store).values() for d in members}
    for u in _live(ctx, "rule_card"):
        cards.setdefault(json.dumps(chain.get(u.doc_id, (u.doc_id,))), []).append(u)
    if not cards or not n:
        return []
    rng = random.Random(f"{seed}:provisions")
    gone: list[str] = []
    pool: list[Unit] = []
    for group in rng.sample(sorted(cards), len(cards))[:max(1, len(cards) - 1)]:
        gone += json.loads(group)
        pool += cards[group]
        if len({u.canonical_ref for u in pool}) >= n:
            break
    refs = {u.canonical_ref: u for u in pool}
    Store(path, None, {d: r for d, r in store._records.items() if d not in gone},
          store.paths).commit()
    sync()
    forget_builds(path)
    build_all(path, like, opts)
    return [{"kind": "provision", "tool": "rule_lookup", "args": {"rule_id": ref},
             "docs": sorted(gone)} for ref in rng.sample(sorted(refs), min(n, len(refs)))]


def _remove_terms(path: Path, n: int, seed: int) -> list[dict]:
    ctx = load_audit_ctx(path, docs=None, as_of=AS_OF, read_golden=False)
    pool: dict[str, dict] = {}
    for u in _live(ctx, "concept"):
        label, d, text = u.body["pref_label"], u.body["definition"], ctx.store.text(u.doc_id)
        at = _whole_words(label, d["text"])
        quotes = [tuple(d["span"])]
        if at is None and (at := _whole_words(label, text)) is not None:
            quotes.append(at.span())
        if at is not None and base_key(label) and base_key(label) not in pool:
            pool[base_key(label)] = {
                "kind": "term", "tool": "define", "args": {"term": label}, "doc_id": u.doc_id,
                "body": d["text"], "quotes": [list(q) for q in quotes]}
    chosen = random.Random(f"{seed}:terms").sample(sorted(pool), min(n, len(pool)))
    gone = {u.unit_id for u in ctx.units if u.type == "concept" and _labels(u) & set(chosen)}
    cf.repoint(path, units=[_without(u, gone) for u in ctx.units if u.unit_id not in gone])
    if state.serving(path).graph is not None:
        build_graph_again(path)
    return [pool[k] for k in chosen]


def _look_up(path: Path, removed: Iterable[dict]) -> list[bool]:
    """Whether each lookup finds something, made as `READER` and written to the store's log."""
    t, out = Tools(path, acl=True, caller=READER), []
    for x in removed:
        try:
            r = getattr(t, x["tool"])(**x["args"])
            out.append(bool(r.senses if x["tool"] == "define" else r.cards))
        except ToolError:
            out.append(False)
    return out


def _gap_states(c: Copy, removed: list[dict]) -> list[str | None]:
    """What the steward's report says of each lookup: its state when it is a gap of the store, its
    section when it is another, None when it is not in the report."""
    r = gap_report(c.path, c.caller(STEWARD), since=None, until=None)
    by_lookup = {(g.tool, json.dumps(g.example, sort_keys=True)): g for g in r.lookups}

    def said(x: dict) -> str | None:
        for (tool, example), g in by_lookup.items():
            args = json.loads(example)
            if tool == x["tool"] and all(args.get(k) == v for k, v in x["args"].items()):
                return g.state if g.section == "missing" else g.section
        return None

    return [said(x) for x in removed]


def removed_and_found(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """A5: things removed and looked up; then the terms repaired by proposals, and the provisions by
    bringing their documents back."""
    m = Measured({"asked": opts.removed})
    c = prepare(store, work, "removed", opts)
    path, store_, like = c.path, Store.open(c.path), recipe(c.path)
    removed = remove_terms_and_provisions(
        path, opts.removed, seed, opts=opts, sync=lambda: acl.sync(path, c.directory, c.policy))
    kinds = {k: [x for x in removed if x["kind"] == k] for k in ("term", "provision")}
    if not kinds["provision"]:
        m.counts["provisions"] = "none: the corpus has no rules"
    # the intact copy, asked the same
    whole = prepare(store, work, "intact", opts)
    answered = _look_up(whole.path, removed)
    open_there = [s is not None for s in _gap_states(whole, removed)]
    drop(whole.path, opts)
    _look_up(path, removed)
    said = _gap_states(c, removed)
    for x, found, gap, state_ in zip(removed, answered, open_there, said, strict=True):
        if gap or not found:
            m.fail("a gap on the intact copy", **x)
        if state_ != "open":
            m.fail("what was removed is no open gap", said=state_, **x)
    m.counts |= {
        "removed": {k: len(v) for k, v in kinds.items()}, "open": said.count("open"),
        "intact_open": sum(open_there), "intact_not_found": answered.count(False)}

    def closed(kind: str) -> int:
        found = _look_up(path, kinds[kind])         # asked again, as a caller would
        states = _gap_states(c, kinds[kind])
        good = [f and s == "closed" for f, s in zip(found, states, strict=True)]
        for x, ok in zip(kinds[kind], good, strict=True):
            if not ok:
                m.fail("a gap did not close", **x)
        return sum(good)

    for x in kinds["term"]:
        quotes = [span_of(path, x["doc_id"], *q) for q in x["quotes"]]
        try:
            decided(c, file_proposal(c, draft("add_unit", {"doc_id": x["doc_id"]}, {
                "type": "concept", "title": x["args"]["term"], "body": x["body"]}, quotes)))
        except CurationError as e:
            m.fail("a repair was refused", why=str(e), **x)
    try:
        r = apply(c, opts)
        m.counts["terms_applied"] = r.moved
        if not r.moved:
            m.fail("the repairs of the terms were not applied", flips=[
                *r.unit_flips, *r.graph_flips, *r.retrieval_lost])
    except StoreError as e:
        m.counts["terms_applied"] = False
        m.fail("the repairs of the terms could not be applied", why=str(e))
    m.counts["terms_closed"] = closed("term")
    if kinds["provision"]:
        m.counts["provisions_open_before"] = _gap_states(c, kinds["provision"]).count("open")
        _bring_back(path, store_, kinds["provision"][0]["docs"])
        acl.sync(path, c.directory, c.policy)
        build_all(path, like, opts, first=False)
        m.counts["provisions_closed"] = closed("provision")
    return m


def span_of(path: Path, doc_id: str, start: int, end: int) -> Span:
    return Span(doc_id=doc_id, start=start, end=end, quote=Store.open(path).text(doc_id)[start:end])


def _bring_back(path: Path, before: Store, docs: list[str]) -> None:
    """Ingest the documents again from their raw bytes."""
    s = Store.open(path)
    for d in docs:
        ingest(s, before, d)
    s.commit(before.paths)
    if s.snapshot_id != before.snapshot_id:
        raise StoreError("the documents that were brought back give another snapshot")
