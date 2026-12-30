"""The criteria of Phase 6 (spec §11), and the retrieval check of `adr curate apply`.

`run_criterion` measures one criterion on one store with a probe of `probes.curation` or one of the
modules `probes.curation_*` (`_probe`), and judges what it counted by the bars of the spec, which
are fixed here. A result is passed True, False, or None: not measured, or only
partly. Whatever is not certain is not passed. What failed is listed in the scratch directory only;
a result holds totals.

**The retrieval check** (`retrieval_lost`; criterion A4, preflight L5): no gov v0.2 dev item may
lose its evidence when a decision set is put in force.

Each dev item is searched twice on each of two handles, with the default filters and as of the day
of the apply, since a date that a decision set ends a document on shows only in the second. An
evidence span is found when a chunk among the first `TOP` hits, or one that a hit stands for,
overlaps it. An item is lost when a span that is found on the base is not found on the candidate in
the same search. Spans of a document that the set itself ends are left out: ending it says that its
text no longer holds; an item that loses only such spans is exempt. Nothing is logged, and only item
ids and counts are returned."""

from __future__ import annotations

import hashlib
import json
import os
import re
import traceback
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from adr_eval.models import GoldenItem, load_items
from adr_store.curation.apply import Evaluate, Retrieval
from adr_store.curation.checks.parts import corpus_of
from adr_store.handles import Handle
from adr_store.store import StoreError
from adr_store.tools import Tools

if TYPE_CHECKING:
    from adr_eval.probes.curation_setup import Measured, Options

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_ROOT = REPO_ROOT / "runs"
SCRATCH_ROOT = REPO_ROOT / ".cache" / "curation-probes"
SEED6 = 20261228
CRITERIA = ("A1", "A2", "A3", "A4", "A5", "R1", "R2", "R3", "N1", "S1", "S2", "T1")
READ_ONLY = ("A3", "T1")    # measured on the store itself, which they only read
TOP = 10
_READ = ("snapshot", "index", "applicability", "dedup")     # what a search reads of a handle


class _QuietTools(Tools):
    def _append_log(self, entry: dict) -> None:
        pass


def _found(tools: Tools, item: GoldenItem, handle: Handle, as_of: date | None) -> set[int]:
    """The numbers of the evidence spans of the item that its search returns."""
    filters = None if as_of is None else {"as_of": as_of.isoformat()}
    hits = tools.search(item.question, TOP, filters=filters, handle=handle.model_dump()).hits
    chunks = tools.active_index().chunks if any(h.alternates for h in hits) else {}
    places = [(h.doc_id, h.char_start, h.char_end) for h in hits] + [
        (a.doc_id, chunks[a.chunk_id].char_start, chunks[a.chunk_id].char_end)
        for h in hits for a in h.alternates]
    return {n for n, e in enumerate(item.evidence) if any(
        d == e.doc_id and start < e.char_end and e.char_start < end for d, start, end in places)}


def retrieval_lost(store_path: Path, golden: Path, as_of: date) -> Evaluate:
    """The check (module docstring) of the store on the dev items of the file `golden`, as the
    argument `retrieval` of `curation.apply.apply_set`. StoreError when it holds none, or an item of
    another corpus than the store's."""
    try:
        items = [i for i in load_items(golden) if i.split == "dev" and i.status != "rejected"]
    except (OSError, ValueError) as e:
        raise StoreError(f"cannot read the golden file {golden}: {str(e).splitlines()[0]}") from e
    if not items:
        raise StoreError(f"{golden} holds no dev item")
    corpus = corpus_of(store_path)      # None: nothing tells it, and `apply_set` refuses the store
    if corpus is not None and (other := sorted({i.corpus for i in items} - {corpus})):
        raise StoreError(f"{golden} holds {', '.join(other)} items, and the store is of {corpus}")
    tools = _QuietTools(store_path)
    memo: dict[tuple, set[int]] = {}

    def found(item: GoldenItem, handle: Handle, day: date | None) -> set[int]:
        key = (item.id, day, *(getattr(handle, f) for f in _READ))
        if key not in memo:
            memo[key] = _found(tools, item, handle, day)
        return memo[key]

    def evaluate(base: Handle, candidate: Handle, ended: frozenset[str]) -> Retrieval:
        lost, exempt, hits = [], 0, [0, 0]
        for i in items:
            for k, h in enumerate((base, candidate)):
                hits[k] += any(found(i, h, day) for day in (None, as_of))
            gone = {i.evidence[n].doc_id for day in (None, as_of)
                    for n in found(i, base, day) - found(i, candidate, day)}
            if gone - ended:
                lost.append(i.id)
            exempt += bool(gone) and gone <= ended
        return Retrieval(tuple(lost), len(items), *hits, exempt, as_of)

    return evaluate


# -- the criteria ----------------------------------------------------------------------------------

FOUND, FLAGGED, OPEN, CLOSED = 0.95, 0.05, 0.95, 0.95       # shares (spec §11)
SECONDS = 60
CONTENT = HIDDEN = 0.2      # S1: the least share of each family's probes that must say something


@dataclass(frozen=True)
class Result:
    """What one criterion gave on one store: totals only."""

    criterion: str
    corpus: str | None
    passed: bool | None     # None: not measured, or only partly
    counts: dict
    note: str


# A judge gives (whether the bar is met, what was not measured). It reads the counts alone, except
# where the bar is zero: there nothing that a probe holds against the criterion may be left.
_Verdict = tuple[bool, list[str]]


def _a1(m: Measured, o: Options) -> _Verdict:
    rows = m.counts["checks"]
    return not any(r["wrong"] for r in rows.values()) and all(
        r["found"] >= FOUND * r["n"] for r in rows.values()), [
        f"{c}: nothing could be planted" for c, r in rows.items() if not r["n"]] + _none(rows)


def _a2(m: Measured, o: Options) -> _Verdict:
    rows = m.counts["checks"]
    unseen = sorted({c for r in rows.values() for c in r["not_run"]} - {"stale_golden"})
    return all(r["flagged"] <= FLAGGED * r["n"] and not r["unexplained"] for r in rows.values()), [
        f"{c}: no near miss, or no fault beside them" for c, r in rows.items()
        if not r["n"] or not r["faults_beside"]] + _none(rows) + [
        f"{c} did not run on a planted copy" for c in unseen]


def _none(rows: Iterable) -> list[str]:
    return [] if rows else ["no check was measured"]


def _a3(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    return not m.failed and all(
        c[k]["known"] == c[k]["listed"] == n and not c[k]["listed_only"]
        for k, n in c["expected"].items() if k in c), []


def _a4(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    return bool(not m.failed and c.get("applied") and all(
        r["gone"] == r["found"] == r["planted"] for r in c["checks"].values())
        and not any(g["flips"] for g in c["gates"].values())
        and not c.get("retrieval", {}).get("lost")), [
        f"{k}: nothing could be planted" for k, r in c["checks"].items() if not r["planted"]
        ] + _none(c["checks"])


def _a5(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    n = c["removed"]
    total = sum(n.values())
    good = (c["open"] >= OPEN * total and not c["intact_open"] and not c["intact_not_found"]
            and c["terms_closed"] >= CLOSED * n["term"]
            and (not n["provision"] or c["provisions_closed"] >= CLOSED * n["provision"]
                 and c["provisions_open_before"] >= OPEN * n["provision"]))
    return good, [] if n["term"] else ["no term could be removed"]


def _r1(m: Measured, o: Options) -> _Verdict:
    return not m.failed, []


def _r2(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    return bool(not m.failed and c["applied"] and not c["orphans"] and c["withdrawn_ids_equal"]
                and c["withdrawn_handle_equal"] and c["fresh_ids_equal"] and c["fresh_set_in_force"]
                and not c["files_different"]), [] if c["decisions"] else ["no decision was made"]


def _r3(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    # one stop in an apply, and at each step of the move there and back, with and without the build
    # that it goes to
    whole = c["steps"] > 0 and c["stops"] == 1 + 4 * c["steps"] and c["finished"] and c["undone"]
    return bool(not m.failed and whole and c.get("reads_tell_apart")), []


def _n1(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    return bool(not m.failed and not c["head_changes"] and not c["decision_changes"]
                and all(c["gates"].values()) and all(c["controls"].values())), [
        ] if c["attempts"] and c["gates"] else ["not every way to write was tried"]


def _s1(m: Measured, o: Options) -> _Verdict:
    asked = sum(r["n"] for r in m.counts["families"].values())
    rows = m.counts["families"] | m.counts["whole"]
    missing = _none(rows) + [
        f"{f}: too few probes had content, or something to hide" for f, r in rows.items()
        if not r["n"] or r["with_content"] < CONTENT * r["n"]
        or r["with_hidden"] < HIDDEN * r["n"]]
    if not o.only:
        missing += [f"{f}: not asked" for f in ("reports", "writes") if f not in rows]
        if asked < o.leaks:
            missing.append(f"{asked} of {o.leaks} probes")
    return not m.failed and not any(r["leaks"] for r in rows.values()), missing


def _s2(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    return bool(not m.failed and not c["content"] and not c["written"] and all(
        r["refused"] == r["n"] for r in c["conditions"].values())), [
        f"{f} was not tried" for f in ("F1", "F2", "F3", "F4", "F5") if not c["conditions"].get(f)]


def _t1(m: Measured, o: Options) -> _Verdict:
    c = m.counts
    return bool(not m.failed and c["identical"] and all(s < SECONDS for s in c["seconds"])), []


NOTES = {
    "A1": "Planted faults, not real ones: this does not show that unknown faults are found.",
    "A2": "Near misses that were made, and what else is new beside planted faults.",
    "A3": "The known faults of the gov store as it is.",
    "A4": "The findings afterwards and the gates are compared with the probe's own evaluation. "
          "Repairs by a made-up steward who knows what was planted. A stale part has no kind of "
          "proposal: it is repaired by building again, and is left out. A stale golden item and a "
          "value conflict can only be waived. A unit that was read wrongly is retired, and not "
          "written anew.",
    "A5": "Things that were taken away and asked for: this does not show that real users are "
          "helped.",
    "R1": "", "R2": "The set holds decisions that a gate lets pass.",
    "R3": "A stop is an exception before a file is replaced or deleted, not a loss of power.",
    "N1": "", "S1": "The callers are no stewards.",
    "S2": "", "T1": ""}


def _judge(name: str, m: Measured, o: Options) -> tuple[bool | None, str]:
    good, missing = globals()[f"_{name.lower()}"](m, o)
    missing = [*m.missing, *missing]
    if o.only:
        missing.append(f"only {', '.join(o.only)}")
    passed = False if not good else None if missing else True
    says = [NOTES[name]] if NOTES[name] else []
    if missing:
        says.append(f"Not measured: {'; '.join(missing)}.")
    if (short := _short(name, m)):
        says.append(f"Fewer than the spec asks for: {'; '.join(short)}.")
    if name == "S2" and m.counts.get("split_chain") is False:
        says.append("Not tried: access lists that split the versions of a document. The store has "
                    "no document with two versions that both callers see.")
    if (other := _sizes(o)):
        says.append(f"Measured with other sizes than the spec's: {other}.")
    return passed, " ".join(says)


def _short(name: str, m: Measured) -> list[str]:
    """What was measured on fewer different things than the spec's, and why there are no more."""
    if name in ("A1", "A2", "A4"):
        return [f"{c}, n below 20: {r.get('n', r.get('planted'))}" + (
            f" ({r['ended']})" if "ended" in r else "")
            for c, r in m.counts["checks"].items() if r["n_below_20"]]
    if name == "A5" and sum(m.counts["removed"].values()) < m.counts["asked"]:
        return [f"{k}s {v}" for k, v in m.counts["removed"].items()]
    return []


def _sizes(o: Options) -> str:
    want, sizes = type(o)(), ("n", "removed", "leaks", "callers", "expected")
    return ", ".join(f"{k} {getattr(o, k)}" for k in sizes if getattr(o, k) != getattr(want, k))


def _ended(m: Measured) -> tuple[bool | None, str]:
    """The verdict on a probe that a refusal ended before all was measured."""
    if m.changed:
        return False, ("The probe ended early: after an apply or a gate of the product, something "
                       "that it asked was refused.")
    says = ("The probe ended early: before any apply or gate of the product, something that it "
            "asked was refused, which says nothing of the criterion.")
    return (False, f"{says} What had failed until then counts.") if m.failed else (
        None, f"Not measured. {says}")


def _probe(name: str) -> Callable[..., Measured]:
    from adr_eval.probes import (
        curation,
        curation_access,
        curation_builds,
        curation_leaks,
        curation_repairs,
        curation_unchanged,
    )

    return {"A1": lambda *a: curation.planted_faults(*a, near=False),
            "A2": lambda *a: curation.planted_faults(*a, near=True),
            "A3": curation.known, "A4": curation_repairs.applied_repairs,
            "A5": curation.removed_and_found,
            "R1": curation_unchanged.unchanged, "R2": curation_builds.rebuilt,
            "R3": curation_builds.interrupted, "T1": curation_builds.audit_twice,
            "N1": curation_access.unapproved, "S1": curation_leaks.leaks,
            "S2": curation_access.fail_closed}[name]


def run_criterion(name: str, store_path: Path, scratch: Path, seed: int = SEED6, *,
                  options: Options | None = None) -> list[Result]:
    """Measure the criterion `name` on a store (module docstring), in the directory
    `<name>-<corpus>` of `scratch`; what failed is listed there in `failures.json`. The store itself
    is only read. An error of the code that is measured fails the criterion; `ProbeError` says that
    it cannot be measured as it was asked. A probe that a refusal ended early (`Measured.asking`)
    fails the criterion with what it had counted against it, or else it is not measured."""
    from adr_eval.probes.curation_setup import (
        Measured,
        Options,
        ProbeError,
        tuning,
        tuning_record,
        workspace,
    )

    if name not in CRITERIA:
        raise ProbeError(f"there is no criterion {name}; there are {', '.join(CRITERIA)}")
    opts, store = options or Options(), Path(store_path)
    corpus = corpus_of(store)
    if corpus is None:
        raise ProbeError(f"{store}: nothing tells its corpus")
    with workspace(scratch, f"{name}-{corpus}", opts.keep) as work, tuning(opts, work):
        record = tuning_record(opts, corpus)
        try:
            m = _probe(name)(store, work, opts, seed)
        except ProbeError:
            raise
        except Exception as e:      # noqa: BLE001 - whatever stops a probe is no pass
            m = Measured({})
            m.fail("the probe stopped", error=f"{type(e).__name__}: {e}",
                   where=traceback.format_exc())
            passed, note = False, f"The probe stopped with {type(e).__name__}."
        else:
            if m.ended:
                passed, note = _ended(m)
            else:
                m.counts["corpus"] = corpus
                passed, note = _judge(name, m, opts)
                del m.counts["corpus"]
        (work / "failures.json").write_text(json.dumps(m.failures, indent=1, default=str) + "\n",
                                            encoding="utf-8")
    return [Result(name, corpus, passed, m.counts | {"failures": m.failed, "seed": seed,
                                                     "tuning": record}, note)]


def _walk(top: Path, stop: Callable[[Path], bool] = lambda d: False) -> Iterator[
        tuple[Path, list[str]]]:
    """Every directory from `top` on with the names of its files, through links, each directory
    once whatever leads to it. What `stop` says of a directory holds for all that is in it."""
    seen = set()
    for d, dirs, files in os.walk(top, followlinks=True):
        real = os.path.realpath(d)
        if real in seen or stop(Path(d)):
            dirs.clear()
            continue
        seen.add(real)
        dirs.sort()
        yield Path(d), sorted(files)


def fingerprint(store: Path) -> dict[str, str]:
    """What a measurement must not change of a store: the bytes, the size and the time of every
    file, and every directory, also where a link leads out of the store."""
    store, out = Path(store), {}
    for d, files in _walk(store):
        if d != store:
            out[d.relative_to(store).as_posix()] = "directory"
        for name in files:
            p = d / name
            if not p.is_file():     # a link to nothing, a socket
                out[p.relative_to(store).as_posix()] = "no file"
                continue
            st = p.stat()
            with p.open("rb") as f:
                sha = hashlib.file_digest(f, "sha256").hexdigest()
            out[p.relative_to(store).as_posix()] = (
                f"{st.st_mode} {st.st_size} {st.st_mtime_ns} {sha}")
    return out


def _is_store(d: Path) -> bool:
    """Whether the directory holds a store, or what is left of one."""
    from adr_eval.probes.curation_setup import HEADS

    return (d / "docs").is_dir() and (d / "snapshots").is_dir() or any(
        (d / h).is_file() for h in HEADS if h != "HEAD")        # a git directory has a HEAD too


def store_near(path: Path, stores: Iterable[Path] = ()) -> Path | None:
    """The store that something written to the directory `path` could reach: one that it is in, that
    is in it, or to which a link in it leads; also a directory outside of one of `stores` that a
    link in that leads to. The copies of these probes are none."""
    from adr_eval.probes.curation_setup import is_workspace

    path = Path(path).resolve()
    for d in (path, *path.parents):
        if _is_store(d):
            return d
    for d, _ in _walk(path, is_workspace):
        inside = next((x for x in (d.resolve(), *d.resolve().parents) if _is_store(x)), None)
        if inside is not None:
            return inside
    for s in stores:
        for d, _ in _walk(Path(s)):
            real = d.resolve()
            if path.is_relative_to(real) or real.is_relative_to(path):
                return Path(s)
    return None


# what looks like an id, or a reference to a unit, of a store
_ID = re.compile(r"[0-9a-f]{12,}|\b(?:concept|rule_card|procedure|table_record|faq)/")


def _totals(x: Any, where: str = "") -> None:
    """ValueError when `x` holds anything that looks like an id."""
    if isinstance(x, dict):
        for k, v in x.items():
            _totals(str(k), where)
            if k != "sha256":       # of the tuning
                _totals(v, f"{where}.{k}")
    elif isinstance(x, (list, tuple)):
        for v in x:
            _totals(v, where)
    elif isinstance(x, str) and _ID.search(x):
        raise ValueError(f"a result holds an id at {where or 'the top'}: only totals are written")


def write_results(results: list[Result], out: Path) -> Path:
    """Write the results to `curation.json` in the directory `out`; its path. Totals only: what
    looks like an id is refused."""
    data = [asdict(r) for r in results]
    _totals(data)
    path = Path(out) / "curation.json"
    path.write_text(json.dumps({"format": "curation-criteria@1", "results": data}, indent=2,
                               sort_keys=True) + "\n", encoding="utf-8")
    return path
