"""`adr curate apply`: put the approved proposals in force, or take back what was withdrawn (Phase
6 spec §8, criteria A4, R2 and R3).

The approved set is always applied to the same base, the uncurated units and graph that the store
had before any decision (`curation/base.json`). So the builds depend on the base and the set only,
not on what was in force before: withdrawing one decision applies the rest to the base, and with
none left the store moves back to the ids of the base, for which nothing is built. After an ingest
there is no base of the new snapshot yet, so withdrawing everything needs units of it first (`adr
units build`, `adr units gate`), as applying does.

`apply_set` finishes a move that was stopped, finds the base, writes the set with its applicability
overlay, builds the units and then the graph, a child of the base's graph, and evaluates both
against the base without a tolerated flip, and the retrieval of gov (`retrieval`). A check counts
only when it could fail: every golden set of the corpus must be given and no other, and the base
must answer some case of each (`Check`, one per set, is in the result). Then the three
HEADs move together (`state.move`), when neither the state of the store nor the approved set
changed meanwhile. A refusal moves nothing. What it built stays, addressed by its content.

It is also the repair of the state that it writes (`adr audit` names it): the base and the approved
set say what the files must hold. A damaged file is moved aside as `<name>.damaged-<n>`, not
deleted. When the base is lost it is what the builds in use name as theirs. When these are gone too,
apply refuses, and says what to build. The decisions it cannot repair: when the log has none for a
proposal of the set in use it refuses, since a lost line is no withdrawal (`decide.lost_decisions`).
When nothing is approved and a damaged state does not tell which set was in use, a steward has to
say that everything is withdrawn (`withdraw_all`).

The unit-index tuning of the base is pinned for the curated units as it is, and never tuned again.
Both are asked with it, so it is pinned before the evaluation; when no move began the pin is
removed.

When the units of the base changed since its graph was built, or that graph is lost, apply builds
the graph of the base itself. Nobody has compared that one, so it is compared here with the base's
earlier graph, or the one in use, of the same snapshot (`base_graph_flips`); without one to compare
with, apply refuses."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from adr_store import handles
from adr_store.bindings.manifest import load_bindings, read_bindings_head
from adr_store.curation import state
from adr_store.curation.checks.parts import GRAPH_GOLD, UNIT_GOLD
from adr_store.curation.decide import approved_set, lost_decisions
from adr_store.curation.model import DecisionSet, curation_id, proposal_id
from adr_store.curation.proposals import LOCK
from adr_store.curation.shape import CurationError
from adr_store.curation.state import Base, Ids, Start
from adr_store.curation.transform import Orphan, curated_dates, write_curated_units
from adr_store.graph.build import base_graph, build_graph, graph_inputs, without_decisions
from adr_store.graph.gate import GraphCase, evaluate_graph
from adr_store.graph.overlay import GRAPH_DIR, load_graph_manifest, write_graph
from adr_store.handles import Handle
from adr_store.store import Store, StoreError
from adr_store.units import index as units_index
from adr_store.units.gate import UnitCase, evaluate_units
from adr_store.units.overlay import UnitsManifest, load_units_manifest, read_units_head
from adr_store.units.tools_units import pin_build


@dataclass(frozen=True)
class Retrieval:
    """What the retrieval check found (`adr_eval.phase6`)."""

    lost: tuple[str, ...]       # items that lose evidence outside the documents that the set ends
    cases: int
    base_hits: int              # items of which some evidence is found
    candidate_hits: int
    exempt: int                 # items that lose evidence in such documents only
    as_of: date


# base, candidate, the documents that the set ends
Evaluate = Callable[[Handle, Handle, frozenset[str]], Retrieval]
_UNITS = ("run `adr units build --store S` (with the model passes of the units before, if any), "
          "then `adr units gate --store S --candidate ID --max-flips 0`")
_GRAPH = "run `adr graph build --store S`, then `adr graph promote --store S --candidate ID`"


@dataclass(frozen=True)
class Check:
    """What one gold set could show: a hit is a case that a build answers."""

    name: str
    cases: int
    base_hits: int
    candidate_hits: int
    exempt: int
    as_of: str | None           # None: each case has its own date


@dataclass(frozen=True)
class ApplyResult:
    moved: bool
    before: Ids
    after: Ids                          # of a refusal or a dry run: what it would be
    unit_flips: tuple[str, ...]         # hit on the base, missed with the set
    graph_flips: tuple[str, ...]
    retrieval_lost: tuple[str, ...]
    orphans: tuple[Orphan, ...]         # decisions that could not be applied
    notes: tuple[str, ...]
    checks: tuple[Check, ...] = ()
    base_graph_flips: tuple[str, ...] = ()      # exact on the graph in use, not on the new base's

    @property
    def refused(self) -> bool:
        return bool(self.unit_flips or self.graph_flips or self.retrieval_lost
                    or self.base_graph_flips)


@dataclass(frozen=True)
class _From:
    """The uncurated builds that a set is applied to."""

    units: str | None
    graph: str | None
    manifest: UnitsManifest | None
    derive: bool = False        # the graph is of other units, or lost: a new one is built
    against: str | None = None  # and compared with this one, of the same snapshot


def apply_set(store_path: Path, *, unit_cases: list[UnitCase],
              unit_hit: Callable[[Path, str, UnitCase], bool], graph_cases: list[GraphCase],
              retrieval: Evaluate | None, emb=None, dry_run: bool = False,
              withdraw_all: bool = False) -> ApplyResult:
    """Put the approved set in force (module docstring). `emb` (an `EmbeddingCache`) is needed when
    the unit index of the store has dense vectors. `dry_run`: build and evaluate, and move nothing.
    `withdraw_all`: a steward's word that no decision is to be in force.
    CurationError or another StoreError, with nothing moved, when it cannot be evaluated: gold that
    is not that of the corpus or that the base does not answer (module docstring), builds of another
    snapshot, or a state that changed meanwhile."""
    path, notes = Path(store_path), []
    start = state.start(path)
    if start.unfinished:
        if dry_run:
            raise CurationError("an earlier move was stopped, and a dry run does not finish it: "
                                "run `adr curate apply` without --dry-run")
        if note := settle(path):
            notes.append(note)
        start = state.start(path)
    if (lost := lost_decisions(path)) is not None and not (withdraw_all and lost.curation is None):
        raise CurationError(f"{lost.what}. Nothing was moved: {lost.remedy}")
    s, snapshot = approved_set(path), Store.open(path).snapshot_id
    if withdraw_all and s.proposals:
        raise CurationError(f"{len(s.proposals)} proposal(s) are approved, so not everything is "
                            f"withdrawn: withdraw each (adr curate withdraw), or leave out "
                            f"--withdraw-all")
    base = _base(path, snapshot, start, bool(s.proposals))
    if not s.proposals:
        return _withdraw(path, start, base, notes, dry_run)
    a = _Apply(path, snapshot, s, start, base, notes, dry_run)
    a.check(unit_cases, graph_cases, retrieval, emb)
    return a.run(unit_cases, unit_hit, graph_cases, retrieval, emb)


def settle(store_path: Path) -> str | None:
    """Settle a move that was stopped (`state.recover`), as every command does before it builds
    from the HEADs or moves one; what was done, for the person who ran it. A damaged journal is left
    as it is."""
    if not state.start(store_path).unfinished:
        return None
    return {"finished": "an earlier move was stopped half way: it is finished now",
            "undone": "an earlier move was stopped half way: it is undone, since a build that it "
                      "moved to is missing"}.get(state.recover(store_path))


# -- the base --------------------------------------------------------------------------------------

def _sound[T](what: str, load: Callable[[], T], repair: str) -> T:
    try:
        return load()
    except StoreError as e:
        raise CurationError(f"{what} cannot be read ({e}): {repair}, then apply again") from e


def _base(path: Path, snapshot: str, start: Start, needed: bool) -> _From:
    """The base in force when it is of the store's snapshot, else what the HEADs name: uncurated
    builds of that snapshot, or curated ones whose base is lost. Without `needed` (no decision is
    approved) a store without units has none."""
    ids, b = start.ids, start.base
    if b is not None and b.snapshot == snapshot:
        m = _sound("the units that the decisions are applied to",
                   lambda: load_units_manifest(path, b.units), _UNITS)
        return _with_graph(path, snapshot, b.units, m, b.graph, True)
    if ids.units is None:
        if not needed and start.sound and ids.curation is None:
            return _From(None, ids.graph, None)
        raise CurationError(f"the store has no units in use: {_UNITS}, then apply again")
    m = _sound("the units in use", lambda: load_units_manifest(path, ids.units), _UNITS)
    if m.snapshot != snapshot:
        raise CurationError(f"the units in use are of snapshot {m.snapshot[:12]}, the store is at "
                            f"{snapshot[:12]}: `adr audit` names what to build again; {_UNITS}, "
                            f"then apply again")
    units, lost = ids.units, not start.sound or m.curation is not None
    if m.curation is not None:
        units = m.curation.base
        m = _sound("the units that the decisions were applied to",
                   lambda: load_units_manifest(path, units), _UNITS)
    return _with_graph(path, snapshot, units, m, ids.graph, lost)


def _with_graph(path: Path, snapshot: str, units: str, m: UnitsManifest, graph: str | None,
                curated: bool) -> _From:
    """`curated`: a set is or was in force, so the graph of the base can be behind its units (`adr
    units gate` moved them), or its name lost. Otherwise to build one would change what a withdrawal
    restores."""
    if graph is None:
        lost = curated and any((path / GRAPH_DIR / "builds").glob("*/manifest.json"))
        return _From(units, None, m, lost)
    own = graph
    in_use = _sound("the graph in use", lambda: load_graph_manifest(path, own), _GRAPH)
    graph = _sound("the graph in use", lambda: without_decisions(path, own), _GRAPH)
    curated |= graph != own
    g = None if graph is None else _sound(
        "the graph that the decisions are applied to", lambda: load_graph_manifest(path, graph),
        _GRAPH)
    if g is None or (g.units_id, g.snapshot) != (units, snapshot):
        if not curated:
            raise CurationError(f"the graph in use is not one of the units in use, {units[:12]}: "
                                f"{_GRAPH}, then apply again")
        against = next((i for i, x in ((graph, g), (own, in_use))
                        if x is not None and x.snapshot == snapshot), None)
        return _From(units, graph, m, True, against)
    return _From(units, graph, m)


# -- moving back -----------------------------------------------------------------------------------

def _withdraw(path: Path, start: Start, base: _From, notes: list[str], dry_run: bool
              ) -> ApplyResult:
    new = Ids(None, base.units, base.graph)

    def result(moved: bool) -> ApplyResult:
        return ApplyResult(moved, start.ids, new, (), (), (), (), tuple(notes))

    if new == start.ids and start.sound:
        notes.append("no decision is approved, and none is in force: nothing to do")
        return result(False)
    notes.append("no decision is approved: back to the builds from before the decisions, which are "
                 "not built or compared again")
    if handles.current_unit_index(path, base.units) is None:
        notes.append("the unit-index tuning in force is not pinned for these units, so the unit "
                     "tools refuse until `adr units pin --store S` is run")
    if base.derive:
        notes.append(f"the graph from before the decisions is not one of these units: {_GRAPH}")
    if note := _bindings_note(path, new.units, False):
        notes.append(note)
    if dry_run:
        notes.append("dry run: nothing was moved")
        return result(False)
    with state.writing(path, LOCK):
        _still_approved(path, DecisionSet(format_version="0.1", proposals=[]))
        notes += _kept(path, state.move(path, new, None, start=start))
    return result(True)


def _still_approved(path: Path, s: DecisionSet) -> None:
    if approved_set(path) != s:
        raise CurationError("the approved decisions changed since the command began; nothing was "
                            "moved: run the command again")


def _kept(path: Path, files: tuple[Path, ...]) -> list[str]:
    return [f"a damaged file was set aside as {p.relative_to(path)}" for p in files]


# -- applying -------------------------------------------------------------------------------------

@dataclass
class _Apply:
    path: Path
    snapshot: str
    s: DecisionSet
    start: Start
    base: _From
    notes: list[str]
    dry_run: bool
    entry: dict | None = None       # the unit-index tuning in force
    dates: tuple[Path, bytes] | None = None     # the overlay of the set (`curated_dates`)

    def check(self, unit_cases, graph_cases, retrieval, emb) -> None:
        """Refuse what cannot be evaluated or served, before anything is built."""
        corpus = self.base.manifest.corpus
        needed, given = UNIT_GOLD.get(corpus, ()), {_set_of_case(c) for c in unit_cases}
        if lacks := [n for n in needed if n not in given]:
            raise CurationError(f"{corpus} has a golden set for units that is not given: "
                                f"{', '.join(lacks)}: give all of them (--units-gold DIR)")
        if other := sorted(given - set(needed)):
            raise CurationError(f"the units are of {corpus}, and the cases of {', '.join(other)} "
                                f"say nothing about them: leave them out of --units-gold")
        graph = self.base.graph is not None or self.base.derive
        if graph and corpus in GRAPH_GOLD and not any(c.item.split == "dev" for c in graph_cases):
            raise CurationError(f"{corpus} has a golden set for the graph: give its dev items "
                                f"(--graph-gold NAME)")
        if corpus == "gov" and retrieval is None:
            raise CurationError("gov has a golden file for retrieval: give it (--golden FILE)")
        if corpus not in UNIT_GOLD and not unit_cases:
            self.notes.append(f"units: {corpus} has no golden set, so they passed on build checks "
                              f"only")
        if graph and corpus not in GRAPH_GOLD and not graph_cases:
            self.notes.append(f"graph: {corpus} has no golden set, so it passed on build checks "
                              f"only")
        if self.base.derive and self.base.against is None:
            raise CurationError(f"the graph from before the decisions is not one of the units they "
                                f"are applied to, and there is no graph of this snapshot to "
                                f"compare a new one with: {_GRAPH}, then apply again")
        try:
            self.entry = units_index.load_tuning(corpus)
        except (OSError, ValueError) as e:
            raise CurationError(f"the unit-index tuning cannot be read: {e}") from e
        if handles.current_unit_index(self.path, self.base.units) is None:
            raise CurationError(f"the unit-index tuning in force is not pinned for the units "
                                f"{self.base.units[:12]} that the decisions are applied to, so "
                                f"they cannot be compared: run `adr units pin --store S`, then "
                                f"apply again")
        self.dates = _sound("the validity dates of the units that the decisions are applied to",
                            lambda: curated_dates(self.path, self.base.units, self.s),
                            "`adr audit` names what to do")
        if self.entry["w"] < 1 and emb is None:
            raise CurationError("the unit index in force has dense vectors, and the changed units "
                                "need theirs: give the embedding cache")

    def build(self) -> tuple[Ids, Base, list[Orphan]]:
        path, base = self.path, self.base
        file = state.set_path(path, curation_id(self.s))
        whole = file.is_file() and hashlib.sha256(file.read_bytes()).hexdigest() == file.stem
        dates = self.dates
        for p, fits in ((file, whole), *(() if dates is None else (
                (dates[0], dates[0].is_file() and dates[0].read_bytes() == dates[1]),))):
            if p.exists() and not fits:
                self.notes += _kept(path, (state.set_aside(path, p),))
        units, orphans = write_curated_units(path, base.units, self.s)
        graph, parent = None, base.graph
        if base.graph is not None or base.derive:
            parent, new = base_graph(path, base.units, base.graph)
            if new:
                self.notes.append(f"the graph from before the decisions was not one of the units "
                                  f"they are applied to; a new one was built: {parent[:12]}")
            graph = write_graph(path, build_graph(graph_inputs(path, units_id=units)), parent)[0]
        return (Ids(file.stem, units, graph), Base(self.snapshot, base.units, parent), orphans)

    def run(self, unit_cases, unit_hit, graph_cases, retrieval, emb) -> ApplyResult:
        path = self.path
        new, base, orphans = self.build()
        r = ApplyResult(False, self.start.ids, new, (), (), (), tuple(orphans), ())
        pin = units_index.pin_path(path, new.units, units_index.tuning_id(self.entry))
        pinned = pin.exists()
        if self.start.sound and (new, base) == (self.start.ids, self.start.base):
            if not self.dry_run:
                self.pin(new.units, emb)
            self.notes.append("the approved decisions are already in force: nothing to do")
            return replace(r, notes=tuple(self.notes))
        moved = False
        try:
            self.pin(new.units, emb)
            r = self.evaluate(r, base, unit_cases, unit_hit, graph_cases, retrieval)
            if note := _bindings_note(path, new.units, any(
                    p.kind == "retire" for p in self.s.proposals)):
                self.notes.append(note)
            if self.dry_run:
                self.notes.append("dry run: nothing was moved; the files of the builds, which are "
                                  "addressed by their content, were written and stay")
            elif not r.refused:
                with state.writing(path, LOCK):
                    _still_approved(path, self.s)
                    self.pin(new.units, None)
                    self.notes += _kept(path, state.move(path, new, base, start=self.start))
                moved = True
        finally:
            if not moved and not pinned:
                self.unpin(pin, new.units)
        return replace(r, moved=moved, notes=tuple(self.notes))

    def pin(self, units: str, emb: Any) -> None:
        """Pin the tuning of the base for `units`, with `emb` their dense vectors too."""
        try:
            if emb is not None or self.entry["w"] == 1:
                pin_build(self.path, units, self.entry, emb)
            else:
                units_index.pin_tuning(self.path, units, self.entry)
        except (OSError, ValueError) as e:
            raise CurationError(f"cannot pin the unit-index tuning for the units {units[:12]}: {e}"
                                ) from e

    def unpin(self, pin: Path, units: str) -> None:
        """Take back the pin of units that are not in use; another apply may have moved to them.
        Not after a move that began and failed: the next command finishes it, and brings them into
        use."""
        with state.writing(self.path, LOCK):
            if read_units_head(self.path) != units and not state.start(self.path).unfinished:
                pin.unlink(missing_ok=True)
                with suppress(OSError):
                    pin.parent.rmdir()          # unless dense vectors are there

    def evaluate(self, r: ApplyResult, base: Base, unit_cases, unit_hit, graph_cases, retrieval
                 ) -> ApplyResult:
        path, new, hits = self.path, r.after, set()

        def hit(store_path: Path, units_id: str, case: UnitCase) -> bool:
            found = unit_hit(store_path, units_id, case)
            if found:
                hits.add((units_id, case.case_id))
            return found

        units = evaluate_units(path, new.units, base.units, unit_cases, 0, hit,
                               no_gold=self.base.manifest.corpus not in UNIT_GOLD)
        checks = []
        for name in UNIT_GOLD.get(self.base.manifest.corpus, ()):
            ids = [c.case_id for c in unit_cases if _set_of_case(c) == name]
            checks.append(Check(f"units {name}", len(ids), *(
                sum((u, i) in hits for i in ids) for u in (base.units, new.units)), 0, None))

        def graph(name: str, candidate: str, against: str, units_id: str) -> tuple[str, ...]:
            exact: dict[str, set[str]] = {}
            flips = evaluate_graph(path, candidate, against, graph_cases, units_id=units_id,
                                   exact=exact).flips
            if n := sum(c.item.split == "dev" for c in graph_cases):
                checks.append(Check(name, n, len(exact[against]), len(exact[candidate]), 0, None))
            return flips

        base_flips = graph("graph of the base", base.graph, self.base.against, base.units
                           ) if self.base.derive else ()
        graph_flips = graph("graph", new.graph, base.graph, new.units) if new.graph else ()
        lost: tuple[str, ...] = ()
        if retrieval is not None:
            pair = (handles.current(path, self.snapshot, ids=Ids(None, base.units, base.graph)),
                    handles.current(path, self.snapshot, ids=new))
            orphans = {o.pid for o in r.orphans}
            ended = frozenset(p.target["doc_id"] for p in self.s.proposals
                              if p.kind == "set_end" and proposal_id(p) not in orphans)
            found = retrieval(*pair, ended)
            lost = found.lost
            checks.append(Check("retrieval", found.cases, found.base_hits, found.candidate_hits,
                                found.exempt, found.as_of.isoformat()))
        r = replace(r, unit_flips=tuple(units.flips), graph_flips=graph_flips,
                    base_graph_flips=base_flips, retrieval_lost=tuple(sorted(lost)),
                    checks=tuple(checks))
        for c in checks:
            if not c.base_hits and not r.refused:
                raise CurationError(f"{c.name}: none of the {c.cases} case(s) is answered by the "
                                    f"builds it is compared with, so it cannot fail and proves "
                                    f"nothing; nothing was moved. Give the golden set of this "
                                    f"store (the unit cases need a current ACL snapshot, adr acl "
                                    f"sync)")
        return r


def _set_of_case(case: UnitCase) -> str:
    """The name of the golden set that the case is of."""
    return str(case.payload.get("corpus"))


# -- bindings -------------------------------------------------------------------------------------

def _bindings_of(path: Path, bindings_id: str) -> str:
    """The units that the bindings were built against."""
    return load_bindings(path, bindings_id)[0].units_id


def _bindings_note(path: Path, units: str, retires: bool) -> str | None:
    """What the store's bindings need when `units` come into use (ruling 23); None when they were
    built against these units, or there are none."""
    bindings_id = read_bindings_head(path)
    if bindings_id is None or _bindings_of(path, bindings_id) == units:
        return None
    note = ("check_rules refuses until the bindings are built again for these units: run "
            "`adr bindings build --store S --facts ID --max-calls N`, then `adr units review "
            "--store S --candidates ID --generator PROFILE --max-calls N`, then `adr bindings "
            "promote --store S --bindings ID`")
    if retires:
        note += ("; that build refuses while a rule is bound to a card that the decisions retire: "
                 "remove the rule from the rulebook, or withdraw the retirement")
    return note
