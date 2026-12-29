"""Planted faults and near misses for the curation audit (Phase 6 spec §11, A1 and A2):
deterministic, no model calls.

`scratch_copy` copies a store. `plant` puts `n` faults of one check into the copy; `near_misses`
names `n` things of the copy that look like the fault and are not, making them where the store has
none. Each is a `Planted`: every item of its `key` is in the subject of the finding that must name
it (or, for a near miss, that must not exist). This package imports no check, so that a check is
never tested against its own reading of the rules; `_in_force` is written out again here for the
same reason.

**What is planted** is a state the build writes when it misreads one thing: a real unit or document
of the copy with one fact changed, its unit still valid under its contract and every span still
re-slicing. Both functions edit files under the copy, with plain file writes and not through a gate,
and leave it consistent (`repoint`), so that nothing but the planted fault is new to an audit. The
reports written beside the files (the derive report, the unit reports' own counts) and the edges in
the graph's shards keep describing the store the copy was made from. Existing files are replaced,
never written into.

Two checks are planted otherwise. `stale_part` needs parts that disagree: one is made of another
snapshot, or as if built on other tables or units, and the rest follow it. A store has few parts,
so one copy holds four such faults at most (`make_stale`). `stale_golden` is a fault of a file
beside the store: items are made, from documents of the copy, and added to `GOLDEN` in the copy,
the file to give an audit of it.

**Only a scratch copy is written to.** `scratch_copy` marks what it makes with a file `MARKER` that
names the source and the copy itself; every function that writes refuses a store without it, one
whose marker names another path (a marker that was copied along with a store, or a copy that was
moved), and one with a link that leads out of it.

**Draws** are seeded, and no target is drawn twice in one call. A target at fault is never drawn
again, neither by a second `plant` nor by `near_misses`; so on one copy call `plant` first.

**The date.** Faults and near misses are made for an audit as of `AS_OF`.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adr_eval.probes.curation_faults.conflicts import (
    _near_definition_conflict,
    _near_duplicate_unit,
    _near_value_conflict,
    _plant_definition_conflict,
    _plant_duplicate_unit,
    _plant_value_conflict,
)
from adr_eval.probes.curation_faults.copies import (
    AS_OF,
    GOLDEN,
    MARKER,
    _Copy,
    _read,
    repoint,
    scratch_copy,
)
from adr_eval.probes.curation_faults.fields import (
    _near_review_overdue,
    _near_unverified_field,
    _plant_review_overdue,
    _plant_unverified_field,
)
from adr_eval.probes.curation_faults.golden import _near_stale_golden, _plant_stale_golden
from adr_eval.probes.curation_faults.parts import (
    STALE,
    _near_stale_part,
    _plant_stale_part,
    make_stale,
    stale_kinds,
    stale_sets,
)
from adr_eval.probes.curation_faults.references import _near_dead_reference, _plant_dead_reference
from adr_eval.probes.curation_faults.validity import (
    _near_open_ended,
    _near_version_overlap,
    _plant_open_ended,
    _plant_version_overlap,
)
from adr_store.curation.model import Check

__all__ = ["AS_OF", "GOLDEN", "MARKER", "STALE", "Planted", "can_hold", "make_stale", "near_misses",
           "plant", "repoint", "scratch_copy", "stale_kinds",
           "stale_sets"]

_CORPORA: dict[Check, tuple[str, ...]] = {
    "dead_reference": ("gov",),
    "open_ended": ("gov",),
    "version_overlap": ("gov",),
    "unverified_field": ("gov", "bench"),
    "review_overdue": ("gov", "research", "bench"),
    "definition_conflict": ("gov",),
    "duplicate_unit": ("gov", "research", "bench"),
    "value_conflict": ("gov",),
    "stale_part": ("gov", "research", "bench"),
    "stale_golden": ("gov", "research", "bench"),
}


@dataclass(frozen=True)
class Planted:
    check: Check
    key: dict[str, Any]     # what the finding must name (a near miss: must not name)
    near_miss: bool


def can_hold(corpus: str, check: Check) -> bool:
    """Whether a store of `corpus` can hold the fault. False for:
    - `dead_reference` on research and bench: only rule cards hold references, and only gov has
      rule cards;
    - `open_ended` on research and bench: their documents have no validity dates and none is a
      temporary rule;
    - `version_overlap` on research and bench: their documents have no dates and no versions, so
      no provision has a second text;
    - `unverified_field` on research: no model writes any field of its concepts and table records;
    - `definition_conflict` on research and bench: every scope there is one document, which gives
      one concept per term;
    - `value_conflict` on research and bench: the drawbridge tables are of gov. A gov store can
      be built without them; then there is nothing to draw.
    Every unit has a review date field, and every store has units, parts and may have golden
    items, so every corpus can hold the others."""
    return corpus in _CORPORA[check]


# -- the two calls -----------------------------------------------------------------------------

_Maker = Callable[[_Copy, random.Random, int], list[dict]]
_PLANT: dict[Check, _Maker] = {
    "dead_reference": _plant_dead_reference,
    "open_ended": _plant_open_ended,
    "version_overlap": _plant_version_overlap,
    "unverified_field": _plant_unverified_field,
    "review_overdue": _plant_review_overdue,
    "definition_conflict": _plant_definition_conflict,
    "duplicate_unit": _plant_duplicate_unit,
    "value_conflict": _plant_value_conflict,
    "stale_part": _plant_stale_part,
    "stale_golden": _plant_stale_golden,
}
_NEAR: dict[Check, _Maker] = {
    "dead_reference": _near_dead_reference,
    "open_ended": _near_open_ended,
    "version_overlap": _near_version_overlap,
    "unverified_field": _near_unverified_field,
    "review_overdue": _near_review_overdue,
    "definition_conflict": _near_definition_conflict,
    "duplicate_unit": _near_duplicate_unit,
    "value_conflict": _near_value_conflict,
    "stale_part": _near_stale_part,
    "stale_golden": _near_stale_golden,
}


def _make(makers: dict[Check, _Maker], kind: str, store_copy: Path, check: Check, n: int,
          seed: int) -> list[Planted]:
    c = _read(store_copy)
    if not can_hold(c.corpus, check):
        raise ValueError(f"a {c.corpus} store cannot hold {check}")
    keys = makers[check](c, random.Random(f"{seed}:{kind}:{check}"), n)
    return [Planted(check, key, kind == "near miss") for key in keys]


def plant(store_copy: Path, check: Check, n: int, seed: int) -> list[Planted]:
    """Plant `n` faults of `check` in the scratch copy (module docstring). ValueError, with
    nothing changed, when it is no scratch copy, when its corpus cannot hold the fault, and when
    it has fewer than `n` targets."""
    return _make(_PLANT, "fault", store_copy, check, n, seed)


def near_misses(store_copy: Path, check: Check, n: int, seed: int) -> list[Planted]:
    """`n` near misses of `check` in the scratch copy (module docstring); ValueError as
    `plant`."""
    return _make(_NEAR, "near miss", store_copy, check, n, seed)
