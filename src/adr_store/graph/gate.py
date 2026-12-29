"""The graph merge gate (Phase 5 spec §5.4, §13.3, criterion T6): with `adr curate apply`, which
asks the same question of a curated build (`evaluate_graph`), the only code that moves
`<store>/graph/HEAD`.

Each dev case (a `gov-graph` or `research-graph` item, `adr_eval.golden.graph.GraphItem`) is
executed through its recorded plan (`adr_eval.golden.graph_plans.execute_plan`) twice: with the
tools pinned to HEAD and pinned to the candidate. A case is **exact** when the plan's answer
keys are its `gold_ids` (each normalised by `answer_key`); a plan that fails with a ToolError is
not exact. A **flip** is a case exact on HEAD and not on the candidate, a **gain** the reverse;
the candidate becomes HEAD only when it has at most `max_flips` flips (default 0). Test-split
cases are never run.

- **Refusals first** (`GraphError`, nothing run, HEAD unchanged): a candidate that does not load
  (no such build, or a manifest or a file it lists that fails its check), one of another
  `CODE_VERSION`, one whose content snapshot or units id is not the store's (`HEAD`,
  `units/HEAD`); a `graph/HEAD` that names a build that does not load (rather than read as no
  HEAD); with a HEAD, a case list with no dev case when the corpus has a graph golden set (it
  cannot show that the candidate keeps HEAD's exact cases); and a build either pin cannot be
  resolved for (its content snapshot or its units no longer load: a stale HEAD is read at its
  own snapshot and units, and refused when it cannot be).
- **First promotion** (no HEAD): no comparison, no plan run, no flips.
- **A corpus with no graph golden set** (bench: `golden.graph.templates` names none) promotes
  on the build checks above only when it has no dev case; the result's `note` says so
  (`NO_CASES`).
- **The candidate that is HEAD**: a no-op success (`head_before == head_after`).
- **Pinning**: each graph is read through a handle naming it, at its own content snapshot and
  units (`handles.current`, then `handles.resolve`): there is no fallback to HEAD.
- **Nothing else is written**: the gate's tools log nothing (`Tools` would append to the
  store's `log/retrieval.jsonl`), and HEAD moves by `overlay._set_graph_head` (temporary file
  and rename). Like the tables and units gates, the gate takes no lock.
- **A store with `curation/`** (Phase 6 spec §8): as in the units gate, the candidate must be a
  build of the decision set in force, or of none (CurationStateError), and HEAD moves by a joint
  move under its lock (`curation.state.move`); it refuses too when `curation/` appears during the
  evaluation. Also as there, a base that the candidate brings is compared with the one in force,
  without a tolerated flip (`GraphGateOnNewBase`).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from adr_store import handles
from adr_store.curation.model import set_of
from adr_store.curation.state import Ids, NewBase, Start, gate_move, gate_start, still_without
from adr_store.graph.model import GraphError
from adr_store.graph.overlay import (
    CODE_VERSION,
    GRAPH_DIR,
    GraphManifest,
    _set_graph_head,
    load_graph_manifest,
    read_graph_head,
)
from adr_store.store import Store, StoreError
from adr_store.tools import ToolError, Tools
from adr_store.units.overlay import read_units_head

if TYPE_CHECKING:
    from adr_eval.golden.graph import GraphItem


NO_CASES = "no gate cases: promoted on build checks only"


@dataclass(frozen=True)
class GraphCase:
    item_id: str
    item: GraphItem


@dataclass(frozen=True)
class GraphGateResult:
    promoted: bool              # by `evaluate_graph`, which moves nothing: would be promoted
    flips: tuple[str, ...]      # exact on HEAD, not on the candidate (sorted)
    gains: tuple[str, ...]      # not exact on HEAD, exact on the candidate (sorted)
    head_before: str | None
    head_after: str | None
    note: str | None = None     # NO_CASES when promoted on the build checks only


@dataclass(frozen=True, kw_only=True)
class GraphGateOnNewBase(GraphGateResult):
    """That of a candidate which brings another base than the one in force."""

    new_base: NewBase


class _PinnedTools(Tools):
    """Tools whose graph calls and reads run on one graph build (a handle naming it) and that
    log nothing: the gate writes nothing in the store but `graph/HEAD`."""

    def __init__(self, store_path: Path, handle: dict):
        super().__init__(store_path)
        self._gate_handle = handle

    def _append_log(self, entry: dict) -> None:
        pass

    def graph_find(self, *args, **kw):
        return super().graph_find(*args, handle=self._gate_handle, **kw)

    def graph_neighbors(self, *args, **kw):
        return super().graph_neighbors(*args, handle=self._gate_handle, **kw)

    def graph_paths(self, *args, **kw):
        return super().graph_paths(*args, handle=self._gate_handle, **kw)

    def read(self, *args, **kw):
        return super().read(*args, handle=self._gate_handle, **kw)


def _head_file(store_path: Path) -> str | None:
    try:
        return (Path(store_path) / GRAPH_DIR / "HEAD").read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _has_golden_set(corpus: str) -> bool:
    from adr_eval.golden.graph import templates

    try:
        return bool(templates(corpus))
    except ValueError:
        return False


def _pin(store_path: Path, graph_id: str, m: GraphManifest) -> dict:
    """The handle of build `graph_id` at its own content snapshot and units, resolved."""
    if m.units_id is not None and handles.units_manifest(store_path, m.units_id) is None:
        raise GraphError(f"graph {graph_id[:12]} cannot be pinned: its units "
                         f"{m.units_id[:12]} do not load; graph/HEAD is unchanged")
    # `ids`: a candidate can be of a decision set that is not in force yet
    h = handles.current(store_path, m.snapshot, units=m.units_id, graph=graph_id,
                        ids=Ids(set_of(m), m.units_id, graph_id)).model_dump()
    try:
        handles.resolve(store_path, h)
    except ToolError as e:
        raise GraphError(f"graph {graph_id[:12]} cannot be pinned: {e}; graph/HEAD is "
                         f"unchanged") from e
    return h


def _exact(tools: Tools, item: GraphItem) -> bool:
    from adr_eval.golden import graph_plans
    from adr_eval.golden.graph import answer_key

    try:
        got = set(graph_plans.execute_plan(tools, item))
    except ToolError:
        return False
    return got == {answer_key(item.answer_type, g) for g in item.gold_ids}


def _checked(store_path: Path, candidate: str, cases: list[GraphCase], max_flips: int
             ) -> GraphManifest:
    """The candidate's manifest, the arguments and the candidate itself checked."""
    if max_flips < 0:
        raise ValueError(f"max_flips must not be negative, got {max_flips}")
    ids = [c.item_id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("graph cases must have distinct item ids")
    if bad := [c.item_id for c in cases if c.item.item_id != c.item_id]:
        raise ValueError(f"graph cases whose item has another id: {bad[:3]}")
    cand = load_graph_manifest(store_path, candidate)   # no such build, or damaged: refused
    if cand.code_version != CODE_VERSION:
        raise GraphError(f"graph {candidate[:12]} was built by {cand.code_version}, this code "
                         f"is {CODE_VERSION}; rebuild it (graph/HEAD is unchanged)")
    snapshot = Store.open(store_path).snapshot_id
    if cand.snapshot != snapshot:
        raise GraphError(f"graph {candidate[:12]} is of snapshot {cand.snapshot[:12]}, the "
                         f"store's HEAD is {snapshot[:12]}; graph/HEAD is unchanged")
    return cand


def _check_fits(candidate: str, cand: GraphManifest, units: str | None, cases: list[GraphCase]
                ) -> None:
    """Refuse a candidate that is not built on `units`, or not of the corpus of the cases."""
    if cand.units_id is None or cand.units_id != units:
        raise GraphError(f"graph {candidate[:12]} is built on units "
                         f"{(cand.units_id or 'none')[:12]}, the store's units/HEAD is "
                         f"{(units or 'none')[:12]}; graph/HEAD is unchanged")
    if bad := sorted({c.item.corpus for c in cases} - {cand.corpus}):
        raise GraphError(f"graph {candidate[:12]} is of {cand.corpus}, the cases name "
                         f"{', '.join(bad)}; graph/HEAD is unchanged")


def _evaluate(store_path: Path, candidate: str, cand: GraphManifest, against: str | None,
              cases: list[GraphCase], max_flips: int, exact: dict[str, set[str]] | None = None
              ) -> GraphGateResult:
    if against == candidate or against is None:         # itself, or the first: no comparison
        return GraphGateResult(True, (), (), against, against)
    dev = sorted((c for c in cases if c.item.split == "dev"), key=lambda c: c.item_id)
    if not dev and not _has_golden_set(cand.corpus):     # bench: the build checks only
        return GraphGateResult(True, (), (), against, against, NO_CASES)
    if not dev:
        raise GraphError(f"graph/HEAD is {against[:12]}: no dev case to show that the candidate "
                         f"keeps HEAD's exact cases; give gold cases (graph/HEAD is "
                         f"unchanged)")
    pin_new = _pin(store_path, candidate, cand)
    pin_old = _pin(store_path, against, load_graph_manifest(store_path, against))
    try:
        on_new, on_old = _PinnedTools(store_path, pin_new), _PinnedTools(store_path, pin_old)
    except ToolError as e:                              # the store does not open
        raise GraphError(f"{e}; graph/HEAD is unchanged") from e
    exact_new = {c.item_id for c in dev if _exact(on_new, c.item)}
    exact_old = {c.item_id for c in dev if _exact(on_old, c.item)}
    if exact is not None:
        exact |= {against: exact_old, candidate: exact_new}
    flips = tuple(sorted(exact_old - exact_new))
    return GraphGateResult(len(flips) <= max_flips, flips, tuple(sorted(exact_new - exact_old)),
                           against, against)


def _new_base(store_path: Path, cand: GraphManifest, start: Start | None, cases: list[GraphCase]
              ) -> NewBase | None:
    """The comparison of the candidate's base with the one in force; None when it brings no other
    one."""
    if cand.curation is None or cand.curation.base == start.base.graph:
        return None
    new, old = cand.curation.base, start.base.graph
    m, why = load_graph_manifest(store_path, new), None
    n = sum(c.item.split == "dev" for c in cases)
    if old is None:
        why = "there is none"
    else:
        try:
            was = load_graph_manifest(store_path, old)
            if was.snapshot != m.snapshot:
                why = f"that one is of snapshot {was.snapshot[:12]}"
            else:
                _pin(store_path, old, was)
        except StoreError as e:
            why = f"that one cannot be loaded: {e}"
    if why is None and not n:
        if _has_golden_set(cand.corpus):
            raise GraphError(f"the base in force is {old[:12]}, and the candidate brings "
                             f"{new[:12]}: no dev case to show that the new base keeps its exact "
                             f"cases; give gold cases (graph/HEAD is unchanged)")
        why = f"{cand.corpus} has no golden set for the graph"
    if why is not None:
        return NewBase(new, old, (), 0, why)
    return NewBase(new, old, _evaluate(store_path, new, m, old, cases, 0).flips, n, None)


def evaluate_graph(store_path: Path, candidate: str, against: str | None, cases: list[GraphCase],
                   max_flips: int = 0, *, units_id: str,
                   exact: dict[str, set[str]] | None = None) -> GraphGateResult:
    """Evaluate `candidate`, a graph of the units `units_id`, against the build `against` (None:
    no comparison) on the dev cases of `cases` as `graph_gate` does against HEAD, and move
    nothing: `promoted` says that it has at most `max_flips` flips, and both `head_before` and
    `head_after` are `against`. `exact`, when given, gets for each of the two builds the ids of the
    cases that are exact on it."""
    store_path = Path(store_path)
    cand = _checked(store_path, candidate, cases, max_flips)
    _check_fits(candidate, cand, units_id, cases)
    return _evaluate(store_path, candidate, cand, against, cases, max_flips, exact)


def graph_gate(store_path: Path, candidate: str, cases: list[GraphCase], max_flips: int = 0
               ) -> GraphGateResult:
    """Evaluate `candidate` against `graph/HEAD` on the dev cases of `cases` and move HEAD to it
    when it has at most `max_flips` flips, and a new base that it brings none (module docstring).
    GraphError: refused, HEAD unchanged."""
    store_path = Path(store_path)
    cand = _checked(store_path, candidate, cases, max_flips)
    start = gate_start(store_path, candidate, cand.curation, cand.snapshot)
    _check_fits(candidate, cand, read_units_head(store_path), cases)
    head = read_graph_head(store_path)
    named = _head_file(store_path)
    if head is None and named is not None:
        raise GraphError(f"graph/HEAD names {named[:12]}, a build that does not load; "
                         f"graph/HEAD is unchanged")
    new = None if head == candidate else _new_base(store_path, cand, start, cases)
    r = _evaluate(store_path, candidate, cand, head, cases, max_flips)
    if new is not None:
        r = GraphGateOnNewBase(**vars(r) | {"promoted": r.promoted and not new.flips},
                               new_base=new)
    if r.promoted and head != candidate:
        if start is None:
            still_without(store_path)
            _set_graph_head(store_path, candidate)
        else:
            gate_move(store_path, "graph", candidate, cand.curation, start)
    return replace(r, head_after=read_graph_head(store_path))
