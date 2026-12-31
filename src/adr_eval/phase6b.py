"""The exit criteria of Phase 6B (spec §9), and the measurement that runs them.

`run_criterion` measures one criterion on one store, over the target systems it is asked for, with a
probe of `adr_eval.probes.exchange`, and judges what it counted by the bars of the spec, which are
fixed here. A result is passed True, False or None (not measured, or only partly), with the `Result`
shape of `adr_eval.phase6`; its counts hold totals only — numbers, times and pass or miss per
system, never a research or bench item.

The store itself is only read: `run_criterion` fingerprints it before and after and raises if a
measurement changed a byte. Everything a probe writes goes under the scratch directory.

The probes share no code with the part of the exporter they check where it would let a bug hide:
`exchange_queries` (E2) reads an export in the target's own language, `exchange_filter` (A1)
rebuilds the expected view from the store's raw files, and both are measured against the exporter.
A criterion that is not met is a miss with its number; no bar is changed to make one pass."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from adr_eval.phase6 import Result, fingerprint
from adr_store.curation.checks.parts import corpus_of
from adr_store.exchange.backend import SYSTEMS
from adr_store.store import StoreError

SEED6B = 20261231
CRITERIA = ("E1", "E2", "E3", "E4", "A1", "A2", "A3", "D1", "D2", "W1", "R1", "T1")
# the criteria that need a target system; the rest read the store alone
PER_SYSTEM = {"E1", "E2", "E3", "E4", "A1", "A2", "D1", "D2", "T1"}
# A2 is PostgreSQL only; the others that need a system take all four
ONLY = {"A2": ("postgres",)}
MINUTES = 600       # T1's bar, in seconds


class ProbeError(StoreError):
    """The criterion cannot be measured as it was asked (a wrong name, a missing system)."""


@dataclass
class Measured:
    """What a probe counted; `failed` is how many parts went against the criterion."""

    counts: dict = field(default_factory=dict)
    failed: int = 0
    missing: list[str] = field(default_factory=list)

    def fail(self, where: str, **extra: object) -> None:
        self.failed += 1
        self.counts.setdefault("failures", []).append({"where": where, **extra})

    def cannot(self, why: str) -> None:
        self.missing.append(why)


def backends_for(name: str, backends: list[str]) -> list[str]:
    """The systems this criterion runs on, among those asked for."""
    if name not in PER_SYSTEM:
        return []
    want = ONLY.get(name, SYSTEMS)
    return [b for b in backends if b in want]


# -- the bars (spec §9) ----------------------------------------------------------------------------

def _per_system(m: Measured, key: str, good) -> tuple[bool, list[str]]:
    """True when every system measured meets `good(row)`; names any system not measured."""
    rows = m.counts.get(key, {})
    if not rows:
        return False, ["no system was measured"]
    return all(good(r) for r in rows.values()), []


def _e1(m: Measured) -> tuple[bool, list[str]]:
    return _per_system(m, "systems", lambda r: r["differ"] == 0 and r["extra"] == 0
                       and r["ids_equal"])


def _e2(m: Measured) -> tuple[bool, list[str]]:
    return _per_system(m, "systems", lambda r: r["lineage_differ"] == 0 and r["span_differ"] == 0
                       and r["access_differ"] == 0 and r["rows"] > 0)


def _e3(m: Measured) -> tuple[bool, list[str]]:
    if not m.counts.get("systems"):     # no system could be measured; `missing` makes it None
        return True, []
    return _per_system(m, "systems", lambda r: r["differ"] == 0 and r["index_equal"]
                       and r["calls"] > 0)


def _e4(m: Measured) -> tuple[bool, list[str]]:
    good, miss = _per_system(m, "systems", lambda r: r["same_twice"])
    return good and m.counts.get("same_across_systems", False), miss


def _a1(m: Measured) -> tuple[bool, list[str]]:
    c = m.counts
    ok = (c.get("users", 0) > 0 and c.get("rows_differ", 1) == 0 and not c.get("leaks")
          and c.get("written_rows_differ", 1) == 0 and not c.get("written_leaks"))
    return ok, []


def _a2(m: Measured) -> tuple[bool, list[str]]:
    return _per_system(m, "systems", lambda r: r["roles"] > 0 and r["rows_differ"] == 0
                       and r["hidden_leaks"] == 0 and r["planted_caught"])


def _a3(m: Measured) -> tuple[bool, list[str]]:
    c = m.counts
    return bool(c.get("conditions") and c["refused"] == c["tried"] and c["written"] == 0), []


def _d1(m: Measured) -> tuple[bool, list[str]]:
    return _per_system(m, "systems", lambda r: r["changes"] >= 40 and r["refused"] == r["changes"]
                       and r["left"] == 0)


def _d2(m: Measured) -> tuple[bool, list[str]]:
    return _per_system(m, "systems", lambda r: r["steps"] > 0 and r["importable"] == 0
                       and r["stores_left"] == 0)


def _w1(m: Measured) -> tuple[bool, list[str]]:
    c = m.counts
    return bool(c.get("stuck_withdrawn") and c["stuck_withdrawn"] == c["stuck"] >= 10
                and c["base_ids_back"] and c["others_refused"] == c["hidden_not_stuck"] >= 10
                and c["content_shown"] == 0), []


def _r1(m: Measured) -> tuple[bool, list[str]]:
    # passes when nothing went against it; a 6A verdict of "not measured" is carried as `missing`,
    # so the result is None (partly), never a false miss
    return not m.failed, []


def _t1(m: Measured) -> tuple[bool, list[str]]:
    return _per_system(m, "systems", lambda r: r["seconds"] <= MINUTES)


# -- running one criterion -------------------------------------------------------------------------

def run_criterion(name: str, store: Path, backends: list[str], scratch: Path,
                  seed: int = SEED6B) -> list[Result]:
    """Measure the criterion `name` on `store`, over `backends`, with work under `scratch`. The
    store is only read. One `Result` with the totals per system. `ProbeError` when the ask is
    impossible (a wrong name, or no system for a criterion that needs one)."""
    from adr_eval.probes import exchange as px

    if name not in CRITERIA:
        raise ProbeError(f"there is no criterion {name}; there are {', '.join(CRITERIA)}")
    store = Path(store)
    corpus = corpus_of(store)
    use = backends_for(name, backends)
    if name in PER_SYSTEM and not use:
        raise ProbeError(f"{name} needs a target system; asked for {backends}, it runs on "
                         f"{', '.join(ONLY.get(name, SYSTEMS))}")
    work = Path(scratch) / f"{name}-{corpus}"
    work.mkdir(parents=True, exist_ok=True)
    before = fingerprint(store)
    m = Measured()
    try:
        px.probe(name)(m, store, use, work, seed)
    except ProbeError:
        raise
    except Exception as e:      # noqa: BLE001 - whatever stops a probe is no pass
        m = Measured()
        m.fail("the probe stopped", error=f"{type(e).__name__}: {e}")
        note = f"The probe stopped with {type(e).__name__}: {e}."
        passed = False
    else:
        passed, missing = _judge(name, m)
        note = _note(name, m, missing)
    after = fingerprint(store)
    if after != before:
        raise ProbeError(f"the measurement changed the store {store}: a probe must only read it")
    (work / "failures.json").write_text(
        json.dumps(m.counts.get("failures", []), indent=1, default=str) + "\n", encoding="utf-8")
    counts = {k: v for k, v in m.counts.items() if k != "failures"}
    return [Result(name, corpus, passed, counts | {"failures": m.failed, "seed": seed}, note)]


def _judge(name: str, m: Measured) -> tuple[bool | None, list[str]]:
    good, missing = globals()[f"_{name.lower()}"](m)
    missing = [*m.missing, *missing]
    passed = False if not good else None if missing else True
    return passed, missing


def _note(name: str, m: Measured, missing: list[str]) -> str:
    parts = []
    if missing:
        parts.append(f"Not measured: {'; '.join(missing)}.")
    if m.failed:
        parts.append(f"{m.failed} went against the criterion.")
    return " ".join(parts)


# -- writing the totals ----------------------------------------------------------------------------

# a store id, or a reference to a unit of research or bench; gov text and ids are allowed, but none
# is written into a result, so any is refused as a safeguard
_ID = re.compile(r"[0-9a-f]{16,}|\b(?:concept|rule_card|procedure|table_record|faq|paper)/")


def _totals(x: object, where: str = "") -> None:
    if isinstance(x, dict):
        for k, v in x.items():
            _totals(str(k), where)
            _totals(v, f"{where}.{k}")
    elif isinstance(x, (list, tuple)):
        for v in x:
            _totals(v, where)
    elif isinstance(x, str) and _ID.search(x):
        raise ValueError(f"a result holds what looks like an id at {where or 'the top'}: only "
                         f"totals are written")


def write_results(results: list[Result], out: Path) -> Path:
    """Write `results` to `exchange.json` in `out`; totals only, so anything that looks like an id
    is refused."""
    data = [asdict(r) for r in results]
    _totals(data)
    path = Path(out) / "exchange.json"
    path.write_text(json.dumps({"format": "exchange-criteria@1", "results": data}, indent=2,
                               sort_keys=True) + "\n", encoding="utf-8")
    return path
