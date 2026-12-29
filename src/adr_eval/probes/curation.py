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
from datetime import date
from pathlib import Path
from typing import get_args

from adr_eval.probes import curation_faults as cf
from adr_eval.probes.curation_faults.validity import _without
from adr_eval.probes.curation_fresh import ingest
from adr_eval.probes.curation_leaks import leak_probes
from adr_eval.probes.curation_setup import (
    AS_OF,
    READER,
    STEWARD,
    Copy,
    Measured,
    NoAnswer,
    Options,
    apply,
    audited,
    build_all,
    build_graph_again,
    decided,
    draft,
    drop,
    file_proposal,
    finds,
    forget_builds,
    names,
    pin_units,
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
from adr_store.curation.model import Check, Finding, Span
from adr_store.curation.shape import CurationError
from adr_store.store import Store, StoreError
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.parse import base_key
from adr_store.tools import Tools
from adr_store.units.envelope import Unit

__all__ = ["known", "leak_probes", "planted_faults",
           "remove_terms_and_provisions", "removed_and_found"]

CHECKS: tuple[Check, ...] = get_args(Check)
SIZE = 20           # different faults, and near misses, of each check (spec §11)
COPIES = 40         # at most, for one check
IDLE = 4            # so many copies in a row without a new one end the search for more
SETTLED = 2         # as many are enough where the copies say how many there are to draw from
# spec §5, written out again: the checks are not asked how grave their findings are
SEVERITY = {
    "dead_reference": "error", "open_ended": "error", "version_overlap": "error",
    "definition_conflict": "error", "value_conflict": "error", "stale_part": "error",
    "unverified_field": "warning", "review_overdue": "warning", "stale_golden": "warning",
    "duplicate_unit": "info"}


# -- A1 and A2: planted faults ---------------------------------------------------------------------

def up_to(make: Callable, copy: Path, check: Check, n: int, seed: int
          ) -> tuple[list[cf.Planted], int | None]:
    """`n` faults or near misses, or as many as the copy holds; and how many it said it holds, when
    those are fewer."""
    most = None
    while n > 0:
        try:
            return make(copy, check, n, seed), most
        except ValueError as e:
            holds = re.search(r"\bholds (\d+)\b", str(e))
            if holds is None or int(holds[1]) >= n:
                raise
            n = most = int(holds[1])
    return [], most


def holds_tables(path: Path) -> bool:
    """Whether the store has the tables whose values `value_conflict` compares."""
    head = tables_overlay.read_head(path)
    return head is not None and bool(set(curation_config().value_columns) & {
        t.table for t in tables_overlay.load_manifest(path, head).tables})


def _items(path: Path) -> dict[str, dict]:
    file = Path(path) / cf.GOLDEN
    return {x["id"]: x for x in _json_lines(file)} if file.is_file() else {}


def content(p: cf.Planted, copy: Path) -> str:
    """What makes a fault or a near miss another one than the last, without what the draw made up:
    of a stale part, the part and what it is of; of a golden item, its evidence and its date, where
    all documents that are not there are one; of a review, the unit and not the day."""
    if p.check == "stale_part":
        said: object = [p.key["part"], p.key["of"]]
    elif p.check == "stale_golden":
        held, x = set(Store.open(copy).doc_ids()), _items(copy)[p.key["item_id"]]
        said = [x["as_of"], sorted([e["doc_id"], e["char_start"], e["char_end"]] if e[
            "doc_id"] in held else ["absent"] for e in x["evidence"])]
    else:
        said = {k: v for k, v in p.key.items() if k != "review_due"}
    return json.dumps(said, sort_keys=True, default=str)


def unsound(f: Finding, p: cf.Planted, copy: Path) -> str | None:
    """What is wrong with the finding that names a planted fault: another severity than the spec's,
    no quote, or a quote that is not the text at its place or not of the document at fault. A stale
    part has nothing to quote, nor has a table row that was rejected, nor a golden item whose
    document is not there."""
    if f.severity != SEVERITY[p.check]:
        return f"the severity is {f.severity}"
    store = Store.open(copy)
    held = set(store.doc_ids())
    for s in f.evidence:
        if not s.quote.strip():
            return "a quote is empty"
        if s.doc_id not in held or store.text(s.doc_id)[s.start:s.end] != s.quote:
            return "a quote is not the text at its place"
    docs = {s.doc_id for s in f.evidence}
    if p.key.get("doc_id") is not None:
        needs = {p.key["doc_id"]}
    elif p.check == "stale_golden":
        named = {e["doc_id"] for e in _items(copy)[p.key["item_id"]]["evidence"]}
        needs = named if named <= held else set()
    else:
        needs = set()
        if not docs and p.check != "stale_part" and not (
                p.check == "value_conflict" and p.key.get("column") is None):
            return "there is no quote"
    return None if needs <= docs else "the document at fault is not quoted"


def planted_faults(store: Path, work: Path, opts: Options, seed: int, *, near: bool) -> Measured:
    """A1, and with `near` A2: per check that the corpus can hold, faults planted in fresh copies
    until there are `opts.n` different ones (`content`), or no more are to be had. With `near` as
    many near misses on copies that hold faults too, and every finding there that the copy did not
    have before planting and no planted fault explains."""
    m = Measured({"asked": opts.n, "checks": {}})
    wide = near and opts.wants("version_overlap")

    def plain(source: Path, name: str) -> tuple[str, bool, dict[bool, set[str]]]:
        c = prepare(source, work, name, opts, stewards=False)
        found = {w: {f.finding_id for f in audited(c.path, wide=w)[0]}
                 for w in ((False, True) if wide else (False,))}
        tables = holds_tables(c.path)
        drop(c.path, opts)
        return c.corpus, tables, found

    corpus, tables, before = plain(store, "plain")
    for check in CHECKS:
        if not cf.can_hold(corpus, check) or not opts.wants(check):
            continue
        source, known = store, before
        if check == "value_conflict" and not tables:
            if opts.tables_store is None:
                m.missing.append("value_conflict: the store has no drawbridge tables, and no store "
                                 "that has them is given (--tables-store)")
                continue
            source, known = opts.tables_store, plain(opts.tables_store, "tables")[2]
        _Check(source, work, opts, seed, check, near, known, m).measure()
    return m


class _Versions:
    """The rule cards of a copy that holds planted overlaps, and when each is valid, to say what
    else such a fault explains in an audit that reads what is superseded. An old version that never
    ended is in force beside every version since: those of another text are named with it, and one
    of the same text, of whatever provision, is its duplicate."""

    def __init__(self, copy: Path):
        ctx = load_audit_ctx(copy, docs=None, as_of=AS_OF, include_superseded=True,
                             read_golden=False)
        self.cards = {u.unit_id: u for u in ctx.units if u.type == "rule_card"}
        self.dates = {d: (e.valid_from or date.min, e.valid_to or date.max)
                      for d, e in ctx.envelopes.items()}

    def beside(self, p: cf.Planted) -> list[Unit]:
        """The cards of other documents that are valid on some day of the planted old version: the
        first of the two texts to begin, and of a document without an end. Ends are exclusive."""
        def of(u: Unit) -> tuple[date, date]:
            return self.dates.get(u.doc_id, (date.min, date.max))

        old = min((u for u in self.cards.values() if u.canonical_ref == p.key["canonical_ref"]
                   and u.hashes["text"] in p.key["texts"] and of(u)[1] == date.max),
                  key=lambda u: (of(u)[0], u.unit_id))
        begin, end = of(old)
        return [old, *(u for u in self.cards.values() if u.doc_id != old.doc_id
                       and of(u)[0] < end and begin < of(u)[1])]

    def explain(self, f: Finding, p: cf.Planted) -> bool:
        if p.check != "version_overlap" or f.check not in ("version_overlap", "duplicate_unit"):
            return False
        ref, texts = p.key["canonical_ref"], set(p.key["texts"])
        beside = self.beside(p)
        if f.check == "version_overlap":
            return f.subject["canonical_ref"] == ref and texts < set(f.subject["texts"]) <= {
                u.hashes["text"] for u in beside if u.canonical_ref == ref}
        named, same = set(f.subject["unit_ids"]), {
            u.unit_id: u for u in beside if u.hashes["text"] == f.subject["text_sha256"]}
        return f.subject["text_sha256"] in texts and named <= same.keys() and any(
            same[i].canonical_ref == ref for i in named)


class _Check:
    """The faults or the near misses of one check, over as many copies as it takes."""

    def __init__(self, store: Path, work: Path, opts: Options, seed: int, check: Check, near: bool,
                 before: dict[bool, set[str]], m: Measured):
        self.store, self.work, self.opts, self.seed = store, work, opts, seed
        self.check, self.near, self.before, self.m = check, near, before, m
        self.seen: set[str] = set()
        self.faults: set[str] = set()
        self.not_run: set[str] = set()
        self.hits = self.wrong = self.unexplained = self.copies = 0

    def measure(self) -> None:
        idle, ended = 0, None
        while ended is None:
            had = len(self.seen)
            holds, all_kinds = self.one_copy()
            idle = idle + 1 if len(self.seen) == had else 0
            n = len(self.seen)
            if n >= self.opts.n:
                ended = "as many as asked"
            elif n == all_kinds or idle >= SETTLED and holds is not None and n >= holds:
                ended = "all that the corpus holds"
            elif idle >= IDLE:
                ended = f"{IDLE} copies in a row held no other"
            elif self.copies >= COPIES:
                ended = f"stopped after {COPIES} copies"
        n = len(self.seen)
        self.m.counts["checks"][self.check] = {
            "n": n, "n_below_20": n < SIZE, "ended": ended, "copies": self.copies,
            "not_run": sorted(self.not_run)} | (
            {"flagged": self.hits, "faults_beside": len(self.faults),
             "unexplained": self.unexplained} if self.near
            else {"found": self.hits, "wrong": self.wrong})

    def one_copy(self) -> tuple[int | None, int | None]:
        """Plant, audit and compare; how many the copy says it holds, and how many different ones
        there can be at all, where that is known."""
        c = prepare(self.store, self.work, f"{self.check}-{self.copies}", self.opts, stewards=False)
        seed = self.seed + self.copies
        self.copies += 1
        if self.check == "stale_part":
            planted, holds = self.stale_parts(c.path, seed), None
        else:
            planted, holds = up_to(cf.plant, c.path, self.check, self.opts.n, seed)
        drawn = planted
        if self.near:
            most = self.opts.n if self.check != "stale_part" else min(
                self.opts.n, len(cf.stale_kinds(c.path)))
            drawn, holds = up_to(cf.near_misses, c.path, self.check, most, seed)
        # a whole audit; and where versions meet, one that reads what has ended as well
        reports = {wide: audited(c.path, wide=wide) for wide in (
            (False, True) if self.near and self.check == "version_overlap" else (False,))}
        self.faults |= {content(p, c.path) for p in planted}
        for p in drawn:
            if (what := content(p, c.path)) not in self.seen:
                self.seen.add(what)
                self.compare(p, [f for found, _ in reports.values() for f in found], c.path)
        for wide, (found, why) in reports.items():
            self.not_run |= set(why)
            if self.near:
                self.explain(found, planted, self.before[wide],
                             _Versions(c.path) if wide else None)
        kinds = len(cf.stale_kinds(c.path)) if self.check == "stale_part" else None
        drop(c.path, self.opts)
        return holds, kinds

    def stale_parts(self, copy: Path, seed: int) -> list[cf.Planted]:
        """Parts of the copy made stale, those that no copy before had if there are any. A few fit
        in one copy, and a draw among so few kinds would give the same ones again."""
        def new(kinds: tuple[str, ...]) -> int:
            return sum(json.dumps(k.split("-")) not in self.faults for k in kinds)

        sets = [ks for ks in cf.stale_sets(copy) if len(ks) <= self.opts.n]
        sets = random.Random(f"{seed}:stale").sample(sets, len(sets))
        kinds = max(sets, key=lambda ks: (new(ks), len(ks)))
        return [cf.Planted("stale_part", key, False) for key in cf.make_stale(copy, kinds, seed)]

    def compare(self, p: cf.Planted, found: list[Finding], copy: Path) -> None:
        named = [f for f in found if names(f, self.check, p.key)]
        self.hits += bool(named)
        if bool(named) is self.near:
            self.m.fail("a near miss is flagged" if self.near else "a planted fault is not found",
                        check=self.check, key=p.key, copy=self.copies)
        if not self.near and (why := [w for f in named if (w := unsound(f, p, copy))]):
            self.wrong += 1
            self.m.fail("a planted fault is found, and the finding is wrong", check=self.check,
                        key=p.key, why=why)

    def explain(self, found: list[Finding], planted: list[cf.Planted], before: set[str],
                versions: _Versions | None) -> None:
        """`versions`: of an audit that reads what is superseded."""
        for f in found:
            if f.finding_id not in before and not any(
                    names(f, p.check, p.key) or versions is not None and versions.explain(f, p)
                    for p in planted):
                self.unexplained += 1
                self.m.fail("a finding that no planted fault explains", planted=self.check,
                            check=f.check, subject=f.subject, copy=self.copies)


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
    for f in r.findings:
        if f.severity != SEVERITY[f.check]:
            m.fail("the severity of a finding is not the spec's", check=f.check, id=f.finding_id,
                   severity=f.severity)
    others = [f for f in r.findings if SEVERITY[f.check] == "error"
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
    pin_units(path)
    if state.serving(path).graph is not None:
        build_graph_again(path)
    return [pool[k] for k in chosen]


def _look_up(path: Path, removed: Iterable[dict]) -> list[bool]:
    """Whether each lookup finds something, made as `READER` and written to the store's log."""
    t = Tools(path, acl=True, caller=READER)
    return [finds(t, x["tool"], x["args"]) for x in removed]


def _gap_states(c: Copy, removed: list[dict]) -> tuple[list[str | None], int]:
    """What the steward's report says of each lookup: its state when it is a gap of the store, its
    section when it is another, None when it is not in the report. And how many gaps it could not
    look up again: those stay open whatever the store holds (`_all_checked`)."""
    r = gap_report(c.path, c.caller(STEWARD), since=None, until=None)
    by_lookup = {(g.tool, json.dumps(g.example, sort_keys=True)): g for g in r.lookups}

    def said(x: dict) -> str | None:
        for (tool, example), g in by_lookup.items():
            args = json.loads(example)
            if tool == x["tool"] and all(args.get(k) == v for k, v in x["args"].items()):
                return g.state if g.section == "missing" else g.section
        return None

    return [said(x) for x in removed], (r.failed or 0) + (r.refused or 0)


def _all_checked(unknown: int) -> None:
    if unknown:
        raise NoAnswer(f"the report could not look {unknown} gap(s) up again")


def removed_and_found(store: Path, work: Path, opts: Options, seed: int) -> Measured:
    """A5: things removed and looked up; then the terms repaired by proposals, and the provisions by
    bringing their documents back."""
    m = Measured({"asked": opts.removed})
    with m.asking():
        _removed_and_found(m, store, work, opts, seed)
    return m


def _removed_and_found(m: Measured, store: Path, work: Path, opts: Options, seed: int) -> None:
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
    there, unknown = _gap_states(whole, removed)
    _all_checked(unknown)
    open_there = [s is not None for s in there]
    drop(whole.path, opts)
    m.changed = bool(kinds["provision"])        # the parts built again went through their gates
    _look_up(path, removed)
    said, unknown = _gap_states(c, removed)
    for x, found, gap, state_ in zip(removed, answered, open_there, said, strict=True):
        if gap or not found:
            m.fail("a gap on the intact copy", **x)
        if state_ != "open":
            m.fail("what was removed is no open gap", said=state_, **x)
    m.counts |= {
        "removed": {k: len(v) for k, v in kinds.items()}, "open": said.count("open"),
        "intact_open": sum(open_there), "intact_not_found": answered.count(False)}
    _all_checked(unknown)

    def closed(kind: str) -> int:
        found = _look_up(path, kinds[kind])         # asked again, as a caller would
        states, unknown = _gap_states(c, kinds[kind])
        good = [f and s == "closed" for f, s in zip(found, states, strict=True)]
        for x, ok in zip(kinds[kind], good, strict=True):
            if not ok:
                m.fail("a gap did not close", **x)
        _all_checked(unknown)
        return sum(good)

    for x in kinds["term"]:
        quotes = [span_of(path, x["doc_id"], *q) for q in x["quotes"]]
        try:
            decided(c, file_proposal(c, draft("add_unit", {"doc_id": x["doc_id"]}, {
                "type": "concept", "title": x["args"]["term"], "body": x["body"]}, quotes)))
        except CurationError as e:
            m.fail("a repair was refused", why=str(e), **x)
    m.changed = True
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
        states, unknown = _gap_states(c, kinds["provision"])
        _all_checked(unknown)
        m.counts["provisions_open_before"] = states.count("open")
        _bring_back(path, store_, kinds["provision"][0]["docs"])
        acl.sync(path, c.directory, c.policy)
        build_all(path, like, opts, first=False)
        m.counts["provisions_closed"] = closed("provision")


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
