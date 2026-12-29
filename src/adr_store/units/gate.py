"""The units merge gate (Phase 4 spec §6.6, criterion T6): with `adr curate apply`, which asks the
same question of a curated build (`evaluate_units`), the only code that moves `<store>/units/HEAD`.

A candidate build and the current build (HEAD) are each asked `hit(store_path, units_id, case)`
on every case of a retrieval gold set (rule ids for gov-rules, procedure ids for the procedure
sets; the hit functions are wired with the gold kinds). A **flip** is a case HEAD hits and the
candidate misses; the candidate becomes HEAD only when it has at most `max_flips` of them.

- **First promotion** (builder note 8): with no HEAD, the comparison is against an empty
  build, which hits nothing, so the case list may be empty and the candidate is promoted with
  0 flips.
- With a HEAD, an empty case list is refused (`UnitsError`, HEAD unchanged): it cannot show
  that the candidate keeps HEAD's hits.
- A HEAD file that names a build that does not load is refused too, rather than read as no
  HEAD; so is a candidate that does not load, and one of another corpus than HEAD's.
- **Promotion pins the unit-index tuning** (spec P42): before HEAD moves, the tuning file's
  entry for the candidate's corpus is pinned for the candidate, with its dense vectors when
  its `w` is below 1 (`tools_units.pin_build`; `emb`, default the tools' embedding cache).
  A tuning that cannot be read or pinned refuses the promotion and HEAD does not move.
- **A store with `curation/`** (Phase 6 spec §8): the candidate must be a build of the decision set
  in force for the store's snapshot, or of none when there is none (CurationStateError, HEAD
  unchanged), and HEAD moves by a joint move (`curation.state.move`), which refuses when the state
  changed during the evaluation and takes the candidate's base into `curation/base.json`. When
  `curation/` appears during the evaluation, the gate refuses too.
- **A new base is compared as well**: decisions can mask in the candidate what its base lost, and
  the base is what a withdrawal serves. So a base other than the one in force is asked the same
  cases as that one, and no flip is allowed there, whatever `max_flips` says. When the two cannot
  be compared, the result says why (`UnitsGateOnNewBase`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from adr_store.curation.state import NewBase, Start, gate_move, gate_start, still_without
from adr_store.store import StoreError
from adr_store.units.overlay import (
    UNITS_DIR,
    UnitsError,
    UnitsManifest,
    _set_units_head,
    load_units_manifest,
    read_units_head,
)


@dataclass(frozen=True)
class UnitCase:
    case_id: str
    kind: Literal["rule", "procedure"]
    payload: dict


@dataclass(frozen=True)
class UnitsGateResult:
    promoted: bool          # by `evaluate_units`, which moves nothing: would be promoted
    candidate: str
    current: str | None
    flips: list[str]        # hit on HEAD, missed by the candidate (sorted)
    gains: list[str]        # missed on HEAD, hit by the candidate (sorted)
    n: int


@dataclass(frozen=True, kw_only=True)
class UnitsGateOnNewBase(UnitsGateResult):
    """That of a candidate which brings another base than the one in force."""

    new_base: NewBase


def _head_file(store_path: Path) -> str | None:
    try:
        return (Path(store_path) / UNITS_DIR / "HEAD").read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def pin_promoted(store_path: Path, units_id: str, emb=None) -> str:
    """Pin the tuning file's entry in force for build `units_id` (module docstring), and for the
    base of a curated one, which comes back when its decisions are withdrawn; its `unit_index`.
    `UnitsError` when the tuning cannot be read or the vectors stored."""
    from adr_store.units import index as units_index
    from adr_store.units.tools_units import pin_build

    m = load_units_manifest(store_path, units_id)
    try:
        entry = units_index.load_tuning(m.corpus)
        if entry["w"] < 1 and emb is None:
            from adr_store.tools import make_embedding_cache  # the tools import this module

            emb = make_embedding_cache()
        if m.curation is not None:
            pin_build(store_path, m.curation.base, entry, emb)
        return pin_build(store_path, units_id, entry, emb)
    except (OSError, ValueError) as e:
        raise UnitsError(f"cannot pin the unit-index tuning for {units_id[:12]}: {e}; HEAD is "
                         f"unchanged") from e


def _checked(store_path: Path, candidate: str, cases: list[UnitCase], max_flips: int
             ) -> UnitsManifest:
    """The candidate's manifest, the arguments checked."""
    if max_flips < 0:
        raise ValueError(f"max_flips must not be negative, got {max_flips}")
    ids = [c.case_id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("gold cases must have distinct ids")
    return load_units_manifest(store_path, candidate)   # a candidate that does not load: refused


def _evaluate(store_path: Path, candidate: str, cand: UnitsManifest, against: str | None,
              cases: list[UnitCase], max_flips: int, hit, no_gold: bool) -> UnitsGateResult:
    if against is not None and (corpus := load_units_manifest(store_path, against).corpus) \
            != cand.corpus:
        raise UnitsError(f"units/HEAD is a build of {corpus}, the candidate one of "
                         f"{cand.corpus}; HEAD is unchanged")
    if against is not None and not cases and not no_gold:
        raise UnitsError(f"units/HEAD is {against[:12]}: an empty case list cannot show that "
                         f"the candidate keeps HEAD's hits; give gold cases (HEAD is unchanged)")
    hits_new = {c.case_id for c in cases if hit(store_path, candidate, c)}
    hits_old = {c.case_id for c in cases if hit(store_path, against, c)} \
        if against is not None else set()
    flips = sorted(hits_old - hits_new)
    return UnitsGateResult(len(flips) <= max_flips, candidate, against, flips,
                           sorted(hits_new - hits_old), len(cases))


def _new_base(store_path: Path, cand: UnitsManifest, start: Start | None, cases: list[UnitCase],
              hit) -> NewBase | None:
    """The comparison of the candidate's base with the one in force; None when it brings no other
    one."""
    if cand.curation is None or cand.curation.base == start.base.units:
        return None
    from adr_store.curation.checks.parts import UNIT_GOLD  # it imports the tools

    new, old = cand.curation.base, start.base.units
    snapshot, why = load_units_manifest(store_path, new).snapshot, None
    try:
        was = load_units_manifest(store_path, old).snapshot
        if was != snapshot:
            why = f"that one is of snapshot {was[:12]}"
    except StoreError as e:
        why = f"that one cannot be loaded: {e}"
    if why is None and not cases:
        if cand.corpus in UNIT_GOLD:
            raise UnitsError(f"the base in force is {old[:12]}, and the candidate brings "
                             f"{new[:12]}: an empty case list cannot show that the new base keeps "
                             f"its hits; give gold cases (HEAD is unchanged)")
        why = f"{cand.corpus} has no golden set for units"
    if why is not None:
        return NewBase(new, old, (), 0, why)
    return NewBase(new, old, tuple(sorted(
        c.case_id for c in cases if hit(store_path, old, c) and not hit(store_path, new, c))),
        len(cases), None)


def evaluate_units(store_path: Path, candidate: str, against: str | None, cases: list[UnitCase],
                   max_flips: int, hit: Callable[[Path, str, UnitCase], bool], *,
                   no_gold: bool = False) -> UnitsGateResult:
    """Evaluate `candidate` against the build `against` (None: the empty build) on `cases` as
    `units_gate` does against HEAD, and move nothing: `promoted` says that it has at most
    `max_flips` flips. `no_gold`: an empty case list is allowed, for a corpus without a gold
    set."""
    cand = _checked(store_path, candidate, cases, max_flips)
    return _evaluate(store_path, candidate, cand, against, cases, max_flips, hit, no_gold)


def units_gate(store_path: Path, candidate: str, cases: list[UnitCase], max_flips: int,
               hit: Callable[[Path, str, UnitCase], bool], *, emb=None) -> UnitsGateResult:
    """Evaluate `candidate` against HEAD on `cases` and move HEAD to it when it has at most
    `max_flips` flips, and a new base that it brings none (module docstring)."""
    cand = _checked(store_path, candidate, cases, max_flips)
    start = gate_start(store_path, candidate, cand.curation, cand.snapshot)
    current = read_units_head(store_path)
    named = _head_file(store_path)
    if current is None and named is not None:
        raise UnitsError(f"units/HEAD names {named[:12]}, a build that does not load; HEAD is "
                         f"unchanged")
    r = _evaluate(store_path, candidate, cand, current, cases, max_flips, hit, False)
    if (new := _new_base(store_path, cand, start, cases, hit)) is not None:
        r = UnitsGateOnNewBase(**vars(r) | {"promoted": r.promoted and not new.flips},
                               new_base=new)
    if r.promoted:
        pin_promoted(store_path, candidate, emb)
        if start is None:
            still_without(store_path)
            _set_units_head(store_path, candidate)
        else:
            gate_move(store_path, "units", candidate, cand.curation, start)
    return r
