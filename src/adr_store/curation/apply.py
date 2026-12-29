"""`adr curate apply`: put the approved proposals in force, or take back what was withdrawn (Phase
6 spec §8, criteria A4, R2 and R3).

The approved set is always applied to the same base, the uncurated units and graph that the store
had before any decision (`curation/base.json`). So the builds depend on the base and the set only,
not on what was in force before: withdrawing one decision applies the rest to the base, and with
none left the store moves back to the ids of the base, for which nothing is built.

`apply_set` finishes a move that was stopped, finds the base, writes the set with its applicability
overlay, builds the units and then the graph, a child of the base's graph, and evaluates both
against the base without a tolerated flip, and the retrieval of gov (`retrieval`). Then the three
HEADs move together (`state.move`), when neither the state of the store nor the approved set
changed meanwhile. A refusal moves nothing. What it built stays, addressed by its content.

It is also the repair of the state that it writes (`adr audit` names it): the base and the approved
set say what the files must hold. A damaged file is moved aside as `<name>.damaged-<n>`, not
deleted. When the base is lost it is what the builds in use name as theirs. When these are gone too,
apply refuses, and says what to build.

The unit-index tuning of the base is pinned for the curated units as it is, and never tuned again.
Both are asked with it, so it is pinned before the evaluation; without a move the pin is removed."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from adr_store import handles
from adr_store.bindings.manifest import load_bindings, read_bindings_head
from adr_store.curation import state
from adr_store.curation.checks.parts import GRAPH_GOLD, UNIT_GOLD
from adr_store.curation.decide import approved_set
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

# base, candidate, the documents that the set ends -> the items that lose their evidence
Evaluate = Callable[[Handle, Handle, frozenset[str]], list[str]]
_UNITS = ("run `adr units build --store S` (with the model passes of the units before, if any), "
          "then `adr units gate --store S --candidate ID --max-flips 0`")
_GRAPH = "run `adr graph build --store S`, then `adr graph promote --store S --candidate ID`"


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

    @property
    def refused(self) -> bool:
        return bool(self.unit_flips or self.graph_flips or self.retrieval_lost)


@dataclass(frozen=True)
class _From:
    """The uncurated builds that a set is applied to."""

    units: str | None
    graph: str | None
    manifest: UnitsManifest | None
    derive: bool = False        # the graph is of other units, or lost: a new one is built


def apply_set(store_path: Path, *, unit_cases: list[UnitCase],
              unit_hit: Callable[[Path, str, UnitCase], bool], graph_cases: list[GraphCase],
              retrieval: Evaluate | None, emb=None, dry_run: bool = False) -> ApplyResult:
    """Put the approved set in force (module docstring). `emb` (an `EmbeddingCache`) is needed when
    the unit index of the store has dense vectors. `dry_run`: build and evaluate, and move nothing.
    CurationError or another StoreError, with nothing moved, when it cannot be evaluated: a corpus
    with a golden set for units, graph or retrieval without cases of it, builds of another snapshot,
    or a state that changed meanwhile."""
    path, notes = Path(store_path), []
    start = state.start(path)
    if start.unfinished:
        if dry_run:
            raise CurationError("an earlier move was stopped, and a dry run does not finish it: "
                                "run `adr curate apply` without --dry-run")
        if note := settle(path):
            notes.append(note)
        start = state.start(path)
    s, snapshot = approved_set(path), Store.open(path).snapshot_id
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
    graph = _sound("the graph in use", lambda: without_decisions(path, own), _GRAPH)
    curated |= graph != own
    g = None if graph is None else _sound(
        "the graph that the decisions are applied to", lambda: load_graph_manifest(path, graph),
        _GRAPH)
    if g is None or (g.units_id, g.snapshot) != (units, snapshot):
        if not curated:
            raise CurationError(f"the graph in use is not one of the units in use, {units[:12]}: "
                                f"{_GRAPH}, then apply again")
        return _From(units, graph, m, True)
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

    def check(self, unit_cases, graph_cases, retrieval, emb) -> None:
        """Refuse what cannot be evaluated or served, before anything is built."""
        corpus = self.base.manifest.corpus
        if corpus in UNIT_GOLD and not unit_cases:
            raise CurationError(f"{corpus} has a golden set for units: give its cases "
                                f"(--units-gold DIR)")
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
        try:
            self.entry = units_index.load_tuning(corpus)
        except (OSError, ValueError) as e:
            raise CurationError(f"the unit-index tuning cannot be read: {e}") from e
        if handles.current_unit_index(self.path, self.base.units) is None:
            raise CurationError(f"the unit-index tuning in force is not pinned for the units "
                                f"{self.base.units[:12]} that the decisions are applied to, so "
                                f"they cannot be compared: run `adr units pin --store S`, then "
                                f"apply again")
        if self.entry["w"] < 1 and emb is None:
            raise CurationError("the unit index in force has dense vectors, and the changed units "
                                "need theirs: give the embedding cache")

    def build(self) -> tuple[Ids, Base, list[Orphan]]:
        path, base = self.path, self.base
        file = state.set_path(path, curation_id(self.s))
        whole = file.is_file() and hashlib.sha256(file.read_bytes()).hexdigest() == file.stem
        dates = curated_dates(path, base.units, self.s)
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
        """Take back the pin of units that are not in use; another apply may have moved to them."""
        with state.writing(self.path, LOCK):
            if read_units_head(self.path) != units:
                pin.unlink(missing_ok=True)
                with suppress(OSError):
                    pin.parent.rmdir()          # unless dense vectors are there

    def evaluate(self, r: ApplyResult, base: Base, unit_cases, unit_hit, graph_cases, retrieval
                 ) -> ApplyResult:
        path, new = self.path, r.after
        units = evaluate_units(path, new.units, base.units, unit_cases, 0, unit_hit,
                               no_gold=self.base.manifest.corpus not in UNIT_GOLD)
        graph_flips: tuple[str, ...] = ()
        if new.graph is not None:
            graph_flips = evaluate_graph(path, new.graph, base.graph, graph_cases,
                                         units_id=new.units).flips
        lost: list[str] = []
        if retrieval is not None:
            pair = (handles.current(path, self.snapshot, ids=Ids(None, base.units, base.graph)),
                    handles.current(path, self.snapshot, ids=new))
            orphans = {o.pid for o in r.orphans}
            ended = frozenset(p.target["doc_id"] for p in self.s.proposals
                              if p.kind == "set_end" and proposal_id(p) not in orphans)
            lost = retrieval(*pair, ended)
            if ended:
                exempt = len(set(retrieval(*pair, frozenset())) - set(lost))
                self.notes.append(f"{exempt} dev item(s) of the golden file no longer find "
                                  f"evidence in a document that a set_end ends, and are exempt")
        return replace(r, unit_flips=tuple(units.flips), graph_flips=graph_flips,
                       retrieval_lost=tuple(sorted(lost)))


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
