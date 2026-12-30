"""`stale_part`: a part of the store built from another part than the store's own, or one that is
damaged (Phase 6 spec §5). The audit's context refuses some of these stores, so `stale_parts`
reads the HEADs and manifests itself and needs only the store's path; the check of `CHECKS` calls
it with the path of the context's store. Whatever stands in a file it reads, it reports it.

A part is judged only against parts that are sound. A part of another snapshot is reported for
that alone, since whatever else it was built from is of that snapshot too, and nothing is compared
with a damaged part or with one of another snapshot: once that one is right, the next audit says
what follows from it. A part that was never built (no HEAD) is not stale, but a part built from it
is.

The detail of a finding ends with the repair: the files to move away (paths in the store) and the
commands to run, in order, each in backquotes, which stand nowhere else in it. In a command STORE
is the store's directory, ID the id that the build before it printed, DIR a golden set and STEWARD
who decides. No gate replaces a HEAD that names a build it cannot load, and no build replaces a
file that holds other bytes than it writes, so both are moved away first. When parts that a build
reads are reported too, the repair says that they come first.

`adr curate apply` repairs the curation state and the builds of a decision set, from the approved
decisions and the base, the uncurated builds that the set is applied to; damaged files it moves
aside itself. The builds of units and graph read the curation state, so beside a damaged one they
are left to apply when the base is there. When the base is gone with the units, the state is moved
away too, and the decisions are applied again to new units (`_Reading.beside_damage`).

A move that was stopped (`state.move`) is reported too, as the part `curation`: apply finishes it.

The decisions themselves (the part `decisions`) have no command: a log that lost some, or that
cannot be read, is repaired by people, from a backup or by deciding again. Apply refuses until
then. That comes before every repair that moves curation/HEAD or units/HEAD away, since these tell
which decisions were in force."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from adr_store import applicability as ap
from adr_store import handles
from adr_store.curation.checks.common import (
    CHECKS,
    UNREADABLE,
    AuditCtx,
    by_id,
    finding,
    overlay_of,
    overlay_place,
)
from adr_store.curation.model import Finding, set_of
from adr_store.curation.state import (
    CURATION_DIR,
    CurationStateError,
    Ids,
    headless,
    load_set,
    read_state,
    start,
    stopped,
)
from adr_store.graph.overlay import GRAPH_DIR, GraphManifest, load_graph_manifest
from adr_store.records import _HEX64
from adr_store.retrieval.lexical import check_w_bc
from adr_store.store import Store, StoreError
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.overlay import TABLES_DIR
from adr_store.tools import SYSTEMS
from adr_store.units import overlay as units_overlay
from adr_store.units.overlay import UNITS_DIR, UnitsManifest

# what the build of a part reads, in the order in which the parts are repaired
_READS = {"tables": ("applicability",), "units": ("applicability", "tables"),
          "graph": ("applicability", "tables", "units", "index"),
          "curation": ("decisions", "applicability", "tables", "units", "index", "graph")}
_DERIVE = ("adr applicability derive --store STORE",)
# the corpora with golden sets for the gate of a part, and the names of the sets: for units those of
# `adr units gate --gold`
UNIT_GOLD = {"gov": ("gov-rules", "gov-procedures"), "bench": ("bench-procedures",)}
GRAPH_GOLD = {"gov": "gov-graph", "research": "research-graph"}
_NOT_COMPARED = "the new build is then promoted without a comparison with the old one"
_STILL = "if the units still name another one after that, build them again"
_TABLES_OF = ("gov", "research")        # the corpora that `adr tables build` can build


def stale_parts(store_path: Path) -> list[Finding]:
    """One finding per part (snapshot, tables, units, graph, index, curation, applicability,
    decisions) that was built from something else than what the store has, or is damaged (then
    nothing was expected and what the damaged file names is given). During a move the ids are the
    old ones, as for every reader. A store whose own snapshot cannot be read gets that finding
    alone. StoreError only for a path that holds no store."""
    store_path = Path(store_path)
    try:
        snapshot = Store.open(store_path).snapshot_id
    except UNREADABLE as e:
        return [_no_snapshot(store_path, e)]
    r = _Reading(store_path, snapshot)
    r.read()
    return r.findings()


@dataclass(frozen=True)
class _Repair:
    """Files to move away, then commands to run, then what the reader must know beside them."""

    away: tuple[Path, ...] = ()
    commands: tuple[str, ...] = ()
    note: str = ""
    builds: str = ""        # the part that the commands build
    after: str = ""         # the one part to repair first, when not those of `_READS`
    write: str = ""         # what to write into the store's HEAD, for which there is no command

    def text(self, store_path: Path) -> str:
        steps = []
        if self.away:
            steps.append("move " + _and([f"`{p.relative_to(store_path)}`" for p in self.away])
                         + " away")
        if self.write:
            steps.append(f"write into `HEAD` {self.write}")
        if self.commands:
            steps.append("run " + ", then ".join(f"`{c}`" for c in self.commands))
        if not steps:
            return self.note
        return ", then ".join(steps) + (f" ({self.note})" if self.note else "")


@dataclass(frozen=True)
class _Fault:
    """`of` is what the ids are of: a snapshot, the tables, units or decision set built from, the
    overlay or the file of the set that the units name, the HEAD (or record) itself when it is
    damaged, or a move that was stopped (without ids)."""

    part: str
    of: str
    expected: str | None
    found: str | None
    why: str
    repair: _Repair


@dataclass
class _Reading:
    """One reading of the parts of the store at `path`, whose snapshot is `snapshot`."""

    path: Path
    snapshot: str
    faults: list[_Fault] = field(default_factory=list)
    known_set: bool = True      # the curation state is sound
    in_force: str | None = None     # the decision set in force for the snapshot

    def findings(self) -> list[Finding]:
        if not self.known_set:
            self.beside_damage()
        out, tell = [], {self.path / d / "HEAD" for d in (CURATION_DIR, UNITS_DIR)}
        undecided = any(f.part == "decisions" for f in self.faults)
        for f in self.faults:
            first = [p for p in _READS.get(f.repair.builds, ()) if any(
                g.part == p and self.goes_before(g, f) for g in self.faults)]
            if f.repair.after:
                first = [f.repair.after]
            if undecided and "decisions" not in first and tell & set(f.repair.away):
                first = ["decisions", *first]
            after = f"after the repair of {_and(first)}, " if first else ""
            out.append(finding(
                "stale_part", {"part": f.part, "expected": f.expected, "found": f.found},
                also={"of": f.of}, evidence=[],
                detail=f"{f.part}: {f.why}; {after}{f.repair.text(self.path)}", repair=[]))
        return by_id(out)

    def stale(self, part: str, of: str, expected: str | None, found: str | None, why: str,
              repair: _Repair) -> None:
        self.faults.append(_Fault(part, of, _shown(expected), _shown(found), why, repair))

    def damaged(self, part: str, found: str | None, why: str | Exception, repair: _Repair
                ) -> None:
        if isinstance(why, Exception):
            why = reason(why, self.path)
        self.stale(part, "HEAD", None, found, f"what is in use is damaged ({why})", repair)

    def goes_before(self, g: _Fault, f: _Fault) -> bool:
        """Whether the repair of `g`, whose part that of `f` reads, comes first. `adr curate apply`
        waits for no part that it builds itself, nor for one that waits for it or that it leaves
        nothing to do for."""
        if f.repair.builds != "curation":
            return True
        if g.part != "decisions" and not (g.repair.away or g.repair.commands or g.repair.write):
            return False
        applied = {h.part for h in self.faults if h.repair.builds == "curation"}
        return g.repair.builds != "curation" and g.repair.after != "curation" and not (
            g.part == "graph" and "units" in applied)

    def beside_damage(self) -> None:
        """Change the repairs that build units or graph, since the curation state that such a build
        reads is damaged. With a base that loads, `adr curate apply` comes first, and builds what is
        damaged. Without one, units that are damaged too are built as if nothing had been decided:
        what is left of the state is moved away for that. A graph that is damaged or gone with the
        base leaves `apply` none to compare a new one with: the state is moved away then too, and
        the units from before the decisions are put in use again, with a graph of them."""
        s = start(self.path)
        based = s.base is not None and s.base.snapshot == self.snapshot and _loads(
            self.path, s.base.units)
        lost = not based and any(f.repair.builds == "units" for f in self.faults)
        state = tuple(p for n in ("HEAD", "base.json", "journal.json")
                      if (p := self.path / CURATION_DIR / n).exists())
        first = None if based or lost else self.without_graph(s.ids)
        for k, f in enumerate(self.faults):
            r = f.repair
            if first is not None and r.builds == "curation":
                away, commands = first
                self.faults[k] = replace(f, repair=replace(
                    r, away=(*state, *away, *r.away), commands=commands + r.commands,
                    note=f"{r.note}; what is promoted before it is not compared with the builds "
                         f"in use"))
                state, first = (), None
            if r.builds not in ("units", "graph"):
                continue
            if lost:
                if r.builds == "units":
                    r, state = replace(r, away=(*state, *r.away)), ()
            elif not based or f.of == "HEAD" or (f.of, f.expected) == (r.builds, None):
                head = self.path / r.builds / "HEAD"        # it is damaged, or gone
                r = _Repair(r.away or ((head,) if head.exists() else ()), (),
                            "the repair of curation builds it again", builds=r.builds)
            else:
                r = replace(r, after="curation")
            self.faults[k] = replace(f, repair=r)

    def without_graph(self, ids: Ids) -> tuple[tuple[Path, ...], tuple[str, ...]] | None:
        """When the store had a graph, and none that loads is in use: what to move away and to run
        to have units and graph as before the decisions. None: `apply` finds what it needs."""
        m = None if ids.units is None else handles.units_manifest(self.path, ids.units)
        graph = handles.graph_manifest(self.path, ids.graph)
        if m is None or (graph is not None and graph.snapshot == self.snapshot) or not any(
                (self.path / GRAPH_DIR / "builds").glob("*/manifest.json")):
            return None
        away, commands = (), ()
        if m.curation is not None:
            away = (self.path / UNITS_DIR / "HEAD",)
            commands = _commands("units", m, first=True)
            if _loads(self.path, m.curation.base):
                commands = (commands[-1].replace("--candidate ID",
                                                 f"--candidate {m.curation.base}"),)
        return away, commands + _commands("graph", None, first=True)

    def apply(self, away: tuple[Path, ...] = ()) -> _Repair:
        """`adr curate apply`, with the golden sets that the corpus has."""
        corpus = corpus_of(self.path)
        command, note = "adr curate apply --store STORE --as STEWARD", ""
        if corpus is None:
            note = ("with --units-gold, --graph-gold and --golden for the golden sets that the "
                    "corpus has")
        if corpus in UNIT_GOLD:
            command += " --units-gold DIR"
            note = (f"DIR stands for the golden set {_and(list(UNIT_GOLD[corpus]))}, all that the "
                    f"corpus has, in one directory or more; the gold cases need a current ACL "
                    f"snapshot (adr acl sync)")
        if corpus in GRAPH_GOLD:
            command += f" --graph-gold {GRAPH_GOLD[corpus]}"
        if corpus == "gov":
            command += " --golden FILE"
        return _Repair(away, (command,), note, builds="curation")

    # -- the parts

    def read(self) -> None:
        tables_id, units_id, graph_id, curation_id = (
            head_text(self.path / d / "HEAD") for d in (TABLES_DIR, UNITS_DIR, GRAPH_DIR,
                                                    CURATION_DIR))
        try:
            ids, base = read_state(self.path)
            # it gives None for a HEAD that is absent and for one that names nothing
            units_id = ids.units or ("" if units_id == "" else None)
            graph_id = ids.graph or ("" if graph_id == "" else None)
            curation_id = ids.curation
            if curation_id is None and base is not None:
                raise headless(self.path, base)
            if curation_id is not None:
                load_set(self.path, curation_id)
                if base is None:
                    raise CurationStateError("curation/base.json is missing")
                if base.snapshot == self.snapshot:
                    self.in_force = curation_id
                else:
                    self.stale("curation", "snapshot", self.snapshot, base.snapshot,
                               f"the decisions were applied to snapshot {_short(base.snapshot)} "
                               f"and are not in force, the store is at {_short(self.snapshot)}",
                               self.apply())
            if stopped(self.path):
                self.stale("curation", "move", None, None,
                           "a move of the builds in use was stopped half way, and what was in use "
                           "before it is served until it is finished",
                           self.apply())
        except CurationStateError as e:
            self.known_set = False
            self.damaged("curation", curation_id, e, self.apply())
        self.decisions()

        tables, tables_known = self.build("tables", tables_id, tables_overlay.load_manifest)
        units, units_known = self.build("units", units_id, units_overlay.load_units_manifest)
        graph, _ = self.build("graph", graph_id, load_graph_manifest)
        if units is not None:
            # units are built without tables when those there are describe another corpus
            if tables_known and not (units.tables_id is None and tables is not None
                                     and tables.corpus != units.corpus):
                self.built_on("units", units, "tables", tables_id, units.tables_id)
            if self.known_set:
                self.built_on("units", units, "decision set", self.in_force, set_of(units))
                self.overlay(units)
        else:
            self.derived_overlay()
        if graph is not None:
            # a graph of another set is built again by `adr curate apply`, on whatever units: a
            # graph without decisions in its place would leave nothing that asks for them
            if units_known and not (self.known_set and self.in_force != set_of(graph)):
                self.built_on("graph", graph, "units", units_id, graph.units_id)
            if tables_known:
                self.built_on("graph", graph, "tables", tables_id, graph.tables_id)
            if self.known_set:
                self.built_on("graph", graph, "decision set", self.in_force, set_of(graph))
        self.index()

    def decisions(self) -> None:
        """The decisions that made the set in use, from which `adr curate apply` works."""
        from adr_store.curation.decide import lost_decisions  # it imports this module

        log = self.path / CURATION_DIR / "decisions.jsonl"
        try:
            lost = lost_decisions(self.path)
        except (StoreError, OSError) as e:
            self.stale("decisions", "log", None, _sha256(log),
                       f"the decisions cannot be read ({reason(e, self.path)})",
                       _Repair(note="restore that file from a backup"))
            return
        if lost is not None:
            self.stale("decisions", "decision set", lost.curation, None, lost.what,
                       _Repair(note=lost.remedy))

    def build(self, part: str, id_: str | None, load: Any) -> tuple[Any, bool]:
        """(The manifest of the build in use, None unless it is sound and of the store's snapshot;
        whether other parts can be compared with this one: it is sound, or absent.)"""
        if id_ is None:
            return None, True
        try:
            if re.fullmatch(_HEX64, id_) is None:
                raise StoreError(f"{part}/HEAD names no build")
            m = load(self.path, id_)
        except UNREADABLE as e:
            self.damaged(part, id_, e, self.build_first(part, id_))
            return None, False
        if m.snapshot != self.snapshot:
            self.stale(part, "snapshot", self.snapshot, m.snapshot,
                       f"the build in use is of snapshot {_short(m.snapshot)}, the store is at "
                       f"{_short(self.snapshot)}", self.rebuild(part, m))
            return None, False
        return m, True

    def built_on(self, part: str, m: Any, of: str, expected: str | None, found: str | None
                 ) -> None:
        if expected == found:
            return
        if of == "decision set":
            repair = self.apply()
        elif expected is None and found is not None and (of != "tables" or m.corpus in _TABLES_OF):
            # its HEAD is gone: `part` may be right
            repair = self.build_first(of, found)
        else:
            repair = self.rebuild(part, m)
        self.stale(part, of, expected, found, f"the build in use is of {of} {_short(found)}, in "
                   f"use now: {_short(expected)}", repair)

    def rebuild(self, part: str, m: Any) -> _Repair:
        """Replace a sound build `m`, on which the gate compares the new one with it, unless it
        cannot: it needs gold cases for units, which it asks at the snapshot of the store, and
        runs a graph with its units. (A graph without a golden set has only its build checked, and
        its HEAD can stay.)"""
        runs = part != "units" or (m.snapshot == self.snapshot and m.corpus in UNIT_GOLD)
        if isinstance(m, GraphManifest) and m.units_id is not None:
            units = handles.units_manifest(self.path, m.units_id)
            runs = units is not None and units.snapshot == m.snapshot
        note = ""
        if not runs or (part == "graph" and m.corpus not in GRAPH_GOLD):
            note = _NOT_COMPARED
        elif part == "units":
            note = "the gate needs a current ACL snapshot (adr acl sync)"
        commands, note = self.commands(part, m, not runs, note)
        return _Repair(() if runs else (self.path / part / "HEAD",),
                       self.derive_first(m) + commands, note, builds=part)

    def build_first(self, part: str, id_: str) -> _Repair:
        """Build the part anew in the place of the build `id_`, which is damaged or which no HEAD
        names any more: nothing is left for the gate to compare with."""
        away, m = [self.path / part / "HEAD"], None
        if re.fullmatch(_HEX64, id_) is not None:
            if part == "graph":
                away.append(self.path / GRAPH_DIR / "builds" / id_)
            else:
                m = _manifest(self.path, part, id_)
                away += self.altered(part, id_, m)
        note = _NOT_COMPARED + ("" if m is not None else {
            "tables": "; with --with-extraction if the build in use had the extraction tables",
            "units": "; with --with-passes and the model passes of the build in use, if it had any",
            "graph": ""}[part])
        commands, note = self.commands(part, m, True, note)
        return _Repair(tuple(p for p in away if p.exists()),
                       self.derive_first(m) + commands, note, builds=part)

    def commands(self, part: str, m: Any, first: bool, note: str) -> tuple[tuple[str, str], str]:
        """`_commands` and the note on them; with gold also when there is no HEAD to compare with
        while a decision set is in force: the gate compares a new base with the one in force."""
        build, promote = _commands(part, m, first=first)
        gold = {"units": UNIT_GOLD, "graph": GRAPH_GOLD}.get(part, {})
        corpus = corpus_of(self.path) if m is None else m.corpus
        if self.in_force is not None and corpus in gold and " --gold " not in promote:
            promote += f" --gold {'DIR' if part == 'units' else GRAPH_GOLD[corpus]}"
            note += ("; the gold is for the base of the decisions, which the gate compares with "
                     "the one in force when it changes")
            if part == "units":
                note += ", and needs a current ACL snapshot (adr acl sync)"
        return (build, promote), note

    def derive_first(self, m: Any) -> tuple[str, ...]:
        """The command for an overlay when `m` was built with one and the snapshot has none yet
        (after an ingest): a build would go on without, and nothing say so later."""
        had = getattr(m, "applicability", None) is not None
        return _DERIVE if had and not ap.overlay_path(self.path, self.snapshot).exists() else ()

    def altered(self, part: str, id_: str, m: Any) -> list[Path]:
        """The files of the build that a rebuild would not replace: the manifest, or those it
        lists that are not as it says."""
        if m is None:
            return sorted((self.path / part).glob(f"*/{part}-{id_[:16]}.json"))
        files = {self.path / part / m.snapshot / f.file: f.sha256
                 for f in (m.tables if part == "tables" else m.units)}
        return [p for p, sha in files.items() if _sha256(p) != sha]

    def overlay(self, units: UnitsManifest) -> None:
        """The applicability overlay, when it is not the one the units name: what the audit's
        context refuses."""
        set_ = set_of(units)
        if set_ is not None:
            if self.base_overlay(units):
                return
            try:
                load_set(self.path, set_)
            except CurationStateError as e:     # which overlay is theirs is not known then
                self.stale("curation", "set", set_, None,
                           f"the units in use are of decision set {_short(set_)}, which cannot be "
                           f"read ({reason(e, self.path)})", self.apply())
                return
        try:
            overlay_of(self.path, units)
            return
        except (StoreError, OSError) as e:
            problem = e
        path = overlay_place(self.path, units)[0]
        if set_ is not None and path == ap.overlay_path(self.path, units.snapshot):
            return              # that of the base
        away = (path,) if path.exists() else ()
        found = _sha256(path)
        if units.applicability is None:
            self.damaged("applicability", found, problem, _Repair(away, _DERIVE))
            return
        self.stale("applicability", "overlay", units.applicability, found,
                   f"the units in use were built with the overlay {_short(units.applicability)}, "
                   f"and {path.relative_to(self.path)} is "
                   f"{_short(found) if found else 'unreadable' if away else 'missing'}",
                   self.apply(away) if set_ is not None else _Repair(away, _DERIVE, _STILL))

    def base_overlay(self, units: UnitsManifest) -> bool:
        """Whether the derived overlay was replaced by another one since the base of the curated
        `units` was built with it. No decision can be applied to that base then, so it is built
        again, and the decisions with it. One that is missing or damaged is reported here too, and
        derived again."""
        base = _manifest(self.path, "units", units.curation.base)
        path = ap.overlay_path(self.path, self.snapshot)
        found = _sha256(path)
        if base is None or found == base.applicability:
            return False
        try:
            replaced = ap.load_overlay(self.path, self.snapshot, curation=None) is not None
        except UNREADABLE:
            replaced = False
        if replaced:
            self.stale("units", "overlay", found, base.applicability,
                       f"the decisions are applied to units that were built with the overlay "
                       f"{_short(base.applicability)}, in use now: {_short(found)}",
                       self.rebuild("units", units))
            return True
        self.stale("applicability", "overlay", base.applicability, found,
                   f"the decisions are applied to units that were built with the overlay "
                   f"{_short(base.applicability)}, and {path.relative_to(self.path)} is "
                   f"{_short(found) if found else 'unreadable' if path.exists() else 'missing'}",
                   _Repair((path,) if path.exists() else (), _DERIVE, _STILL))
        return False

    def derived_overlay(self) -> None:
        """The overlay the next units build reads, when no units say which it should be."""
        try:
            ap.load_overlay(self.path, self.snapshot, curation=None)
        except (StoreError, OSError) as e:
            path = ap.overlay_path(self.path, self.snapshot)
            self.damaged("applicability", _sha256(path), e, _Repair((path,), _DERIVE))

    def index(self) -> None:
        active = self.path / "index" / "active.json"
        if not active.exists():
            return
        rec = handles.read_meta(active) or {}
        commands, note = _index_command(rec)
        named = rec.get("fingerprint") if isinstance(rec.get("fingerprint"), str) else None
        directory = active.with_name(named) if named and re.fullmatch(_HEX64, named) else None
        if not isinstance(rec.get("snapshot"), str) or handles.active_index(
                self.path, rec["snapshot"]) is None:
            broken = directory is not None and directory.exists() and handles.index_meta(
                self.path, named) is None
            self.damaged("index", named, f"{directory.relative_to(self.path)}/meta.json is not "
                         f"the record of an index" if broken else
                         "index/active.json is not the record of a saved index",
                         _Repair((active,) if active.is_dir() else (directory,) if broken else (),
                                 commands, note))
            return
        own = handles.index_meta(self.path, named)["snapshot"]
        for of in (rec["snapshot"], own):
            if of != self.snapshot:
                # a saved index is loaded, not built again
                self.stale("index", "snapshot", self.snapshot, of, f"the index in use is of "
                           f"snapshot {_short(of)}, the store is at {_short(self.snapshot)}",
                           _Repair((directory,) if rec["snapshot"] == self.snapshot else (),
                                   commands, note))
                return


# -- the repairs ----------------------------------------------------------------------------------

def _commands(part: str, m: Any, *, first: bool) -> tuple[str, str]:
    """Build the part as `m` was built (None: not known) and promote it; `first`: there is no HEAD
    then, and so nothing for the gate to compare with."""
    build, promote = f"adr {part} build --store STORE", "--store STORE --candidate ID"
    if part == "tables":
        return (build + (" --with-extraction" if m is not None and m.extraction else ""),
                f"adr tables gate {promote} --gold DIR --max-flips 0")
    if part == "units":
        return (build + (f" --with-passes {','.join(sorted(m.passes))}"
                         if m is not None and m.passes else ""),
                f"adr units gate {promote}{'' if first else ' --gold DIR'} --max-flips 0")
    return build, f"adr graph promote {promote}" + (
        f" --gold {GRAPH_GOLD[m.corpus]}" if not first and m.corpus in GRAPH_GOLD else "")


def _index_command(rec: dict) -> tuple[tuple[str], str]:
    """The command that makes the index `rec` (`index/active.json`) again, and what the operator
    must supply when `rec` does not say it."""
    system, lexical, w = rec.get("system"), rec.get("lexical_only"), rec.get("w")
    try:
        w_bc = check_w_bc(rec.get("w_bc"))
        known = (isinstance(system, str) and system in SYSTEMS and isinstance(lexical, bool)
                 and (lexical or type(w) in (int, float) and 0 <= w <= 1)
                 and (SYSTEMS[system].tune_w_bc or w_bc == 0))
    except ValueError:
        known = False
    if known:
        return (f"adr index STORE --system {system} --w-bc {w_bc} "
                + ("--lexical-only" if lexical else f"--weight {w}"),), ""
    return ("adr index STORE --system SYSTEM SETTINGS",), (
        f"index/active.json does not say how the index was built, so you must supply it: SYSTEM is "
        f"one of {', '.join(SYSTEMS)}, SETTINGS its --w-bc N with --weight W or --lexical-only, or "
        f"the --tuning run they come from")


def _no_snapshot(store_path: Path, e: Exception) -> Finding:
    """The finding of a store whose HEAD or snapshot cannot be read; `e` again when there is no
    store."""
    head, snapshots = head_text(store_path / "HEAD"), store_path / "snapshots"
    if head is None and not snapshots.is_dir():
        raise e
    r = _Reading(store_path, "")
    ingest = ("adr ingest",), "of the documents the store was made from"
    if head and re.fullmatch(_HEX64, head):
        file = store_path / "snapshots" / f"{head}.json"
        away = tuple(p for p in (store_path / "HEAD", file) if p.exists())
        r.damaged("snapshot", head, e, _Repair(away, *ingest))
    elif not any(snapshots.glob("*.json")):
        r.damaged("snapshot", head, "HEAD does not name a snapshot, and there is none", _Repair(
            (store_path / "HEAD",) if head is not None else (), *ingest))
    else:
        r.damaged("snapshot", head, "HEAD does not name a snapshot", _Repair(
            write="the id of the snapshot to serve, the name of its file in snapshots/",
            away=(store_path / "HEAD",) if (store_path / "HEAD").is_dir() else ()))
    return r.findings()[0]


# -- files ----------------------------------------------------------------------------------------

def head_text(path: Path) -> str | None:
    """What a HEAD file names: None when there is no file, "" when it is empty or unreadable."""
    try:
        return path.read_bytes().decode("utf-8", "replace").strip()
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def corpus_of(store_path: Path) -> str | None:
    """The corpus of the store, from the first of its manifests that can be read."""
    s = start(store_path)
    for part, id_ in (("units", s.ids.units), ("units", s.base and s.base.units),
                      ("tables", head_text(store_path / TABLES_DIR / "HEAD"))):
        if id_ and re.fullmatch(_HEX64, id_) and (m := _manifest(store_path, part, id_)):
            return m.corpus
    return None


def sets_in_use(store_path: Path) -> list[str]:
    """The decision set that curation/HEAD names, then those of the units and the graph in use: when
    the HEAD is damaged or names what cannot be read, they tell which it was."""
    ids = start(store_path).ids
    m = _manifest(store_path, "units", ids.units) if ids.units and re.fullmatch(
        _HEX64, ids.units) else None
    g = handles.graph_manifest(store_path, ids.graph)
    return list(dict.fromkeys(i for i in (ids.curation, m and set_of(m), g and set_of(g)) if i))


def units_to_decide_on(store_path: Path, snapshot: str) -> tuple[str, str] | None:
    """(The units in use, those the decisions are applied to), of `snapshot` and whole, as far as
    the HEADs, the base and the graph in use tell when some of them are damaged; the second for both
    when only they are left. None: a proposal cannot be checked."""
    def whole(units_id: str | None) -> UnitsManifest | None:
        m = handles.units_manifest(store_path, units_id)
        return m if m is not None and m.snapshot == snapshot else None

    s = start(store_path)
    g = handles.graph_manifest(store_path, s.ids.graph)
    if (m := whole(s.ids.units)) is not None:
        base = s.ids.units if m.curation is None else m.curation.base
        if whole(base) is not None:
            return s.ids.units, base
    before = g and g.curation and handles.graph_manifest(store_path, g.curation.base)
    for id_ in (s.base and s.base.units, before and before.units_id):
        if (m := whole(id_)) is not None and m.curation is None:
            return id_, id_
    return None


def _loads(store_path: Path, units_id: str) -> bool:
    try:
        units_overlay.load_units_manifest(store_path, units_id)
    except UNREADABLE:
        return False
    return True


def _manifest(store_path: Path, part: str, id_: str) -> Any:
    """The manifest of a tables or units build whose other files may be damaged, or None."""
    path_of, model = {
        "tables": (tables_overlay.manifest_path, tables_overlay.Manifest),
        "units": (units_overlay.units_manifest_path, UnitsManifest)}[part]
    try:
        path = path_of(store_path, id_)
        return None if path is None else model.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return None


# -- text -----------------------------------------------------------------------------------------

def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _short(id_: str | None) -> str:
    return (_shown(id_) or "none")[:12]


def _shown(id_: str | None) -> str | None:
    """What a file names, as a finding can show it: a damaged one can hold any text."""
    return (id_ or "").encode("utf-8", "replace").decode()[:64].replace("`", "'") or None


def reason(e: Exception, store_path: Path) -> str:
    """The message of an error, with paths as the store sees them: a report must not depend on
    how the store's path was written."""
    return str(e).replace(f"{store_path}/", "").replace(str(store_path), "the store").replace(
        "`", "'")


def stale_part(ctx: AuditCtx) -> list[Finding]:
    """`stale_parts` of the context's store, whatever build or documents the context reads."""
    return stale_parts(ctx.store.path)


CHECKS["stale_part"] = stale_part
