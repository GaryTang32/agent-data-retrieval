"""What the audit's checks share: the data an audit reads, once (`load_audit_ctx`), the rule of
what is in force, and evidence re-sliced from the stored text (Phase 6 spec §5)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from adr_store import applicability as ap
from adr_store.applicability import Applicability, Envelope
from adr_store.curation import config
from adr_store.curation.model import (
    SEVERITY,
    Check,
    Finding,
    Kind,
    Span,
    finding_id,
    set_of,
)
from adr_store.curation.state import Ids, curated_overlay_path, ends_documents, serving
from adr_store.store import Store, StoreError
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.contracts import Contract, load_contracts, value_problems
from adr_store.tables.overlay import Manifest
from adr_store.units import overlay as units_overlay
from adr_store.units.envelope import Unit, is_retired
from adr_store.units.overlay import UnitsManifest


@dataclass
class AuditCtx:
    """What an audit reads: the store at the units' snapshot, the units of one build, the
    applicability envelope of each document (none when the snapshot has no overlay) and the rows of
    the tables in force; with `docs`, only those of these documents. The tables can be of another
    snapshot: rows of documents that the units' does not hold are then left out. `duplicate_keys`
    are the rows that a table of `value_conflict` rejected because an earlier one had their key
    (table -> `{doc_id, key}`); `golden` the items of the corpus's golden file, all of them whatever
    `docs` says (only a steward's audit shows `stale_golden`), `golden_missing` whether there is no
    such file, and `golden_error` why one that is there cannot be read (its items are then
    none)."""

    store: Store
    corpus: str
    units: list[Unit]
    envelopes: Mapping[str, Envelope]
    docs: frozenset[str] | None
    as_of: date
    include_superseded: bool
    tables: dict[str, list]
    duplicate_keys: dict[str, list[dict]] = field(default_factory=dict)
    golden: list[dict] = field(default_factory=list)
    golden_missing: bool = False
    golden_error: str | None = None
    _texts: dict[str, str] = field(default_factory=dict, repr=False)


CheckFn = Callable[[AuditCtx], list[Finding]]
CHECKS: dict[Check, CheckFn] = {}      # filled by each check module
STEWARD_ONLY: tuple[Check, ...] = ("stale_part", "stale_golden")   # shown to no one else
# what reading a damaged file of a store raises: the store's own error, or that of a file which is
# not there, holds no JSON, or holds JSON of another shape or nested too deep. For reading only:
# around other code it would hide a bug
UNREADABLE = (StoreError, OSError, ValueError, KeyError, TypeError, AttributeError,
              RecursionError)
# what a damaged text raises in a check, the first to read it; anything else there is a bug
DAMAGED = (StoreError, OSError, UnicodeDecodeError)
QUOTE_MAX = 400     # characters quoted of a whole unit, which can be a whole paper


def load_audit_ctx(store_path: Path, *, docs: frozenset[str] | None, as_of: date,
                   include_superseded: bool = False, ids: Ids | None = None,
                   golden: Path | None = None, read_golden: bool = True) -> AuditCtx:
    """The data of an audit of `ids` (default: what the store serves), as of `as_of`. Validity is
    the overlay the units build names, which was the derived one or that of its decision set.
    `docs` None means every document. `golden` is the golden items file to read (default: the one
    `config/curation.json` names for the corpus); one that is absent is reported by
    `golden_missing`. Without `read_golden` none is opened, and there are no items. A unit that a
    decision retired is left out: it is served to no lookup, and the finding it was retired for
    is settled.

    Refuses (StoreError) a store without units, a units build that does not load, and one whose
    overlay is missing or another: the dates of the units and of the documents would then disagree,
    and most findings would be false. A table report that cannot be read, rows without the key
    of their table's contract, or rows of a document that their own snapshot lacks, are refused
    too: the check that reads them would be silent. What a check reads is validated here, so that
    an error in a check is a bug. A golden file that cannot be read stops only `stale_golden`
    (`golden_error`).

    A version's envelope names its neighbours in the chain whether or not `docs` holds them;
    access is given by chain (`acl.assign`), so a caller's documents hold a chain's versions all
    or none."""
    ids = serving(store_path) if ids is None else ids
    if ids.units is None:
        raise StoreError(f"{store_path} has no units/HEAD; build and promote units first (`adr "
                         f"units build`, `adr units gate`)")
    m = units_overlay.load_units_manifest(store_path, ids.units)
    overlay = overlay_of(Path(store_path), m)
    store = Store.open(store_path, m.snapshot)
    known = frozenset(store.doc_ids())
    seen = known if docs is None else docs & known
    tables: dict[str, list] = {}
    duplicate_keys: dict[str, list[dict]] = {}
    if (tables_id := tables_overlay.read_head(store_path)) is not None:
        tm = tables_overlay.load_manifest(store_path, tables_id)
        contracts = load_contracts()
        # tables of another snapshot may rightly hold documents that this one does not
        own = known if tm.snapshot == m.snapshot else None
        for t in tm.tables:
            rows = tables_overlay.load_rows(store_path, tm, t.table)
            if t.table in config.curation_config().value_columns:
                c = contracts[t.table]
                for r in rows:
                    if problem := _key_problem(c, {k: r.row.get(k) for k in c.key}):
                        raise StoreError(f"table {t.table}: a row lacks the key of the table's "
                                         f"contract ({problem}); build the tables again with "
                                         f"`adr tables build`")
            if own is not None and any(r.doc_id not in own for r in rows):
                raise StoreError(f"table {t.table}: a row is of a document that is not in the "
                                 f"snapshot of the table; build the tables again with `adr "
                                 f"tables build`")
            tables[t.table] = [r for r in rows if r.doc_id in seen]
        duplicate_keys = _duplicate_keys(Path(store_path), tm, contracts, seen, own)
    items, golden_error = None, None
    try:
        items = _golden_items(m.corpus, golden) if read_golden else []
    except StoreError as e:
        golden_error = str(e)
    return AuditCtx(
        store=store, corpus=m.corpus,
        units=[u for u in units_overlay.load_units(store_path, m)
               if (docs is None or u.doc_id in docs) and not is_retired(u)],
        envelopes={d: e for d, e in ({} if overlay is None else overlay.records).items()
                   if docs is None or d in docs},
        docs=docs, as_of=as_of, include_superseded=include_superseded, tables=tables,
        duplicate_keys=duplicate_keys, golden=items or [],
        golden_missing=items is None and golden_error is None, golden_error=golden_error)


def is_text(v: Any) -> bool:
    """Whether `v` is a string that can be hashed and printed: JSON can hold half of a surrogate
    pair."""
    try:
        return isinstance(v, str) and v.encode("utf-8") is not None
    except UnicodeEncodeError:
        return False


def _key_problem(c: Contract, key: Any) -> str | None:
    """Why `key` is not the key of a row of `c`: each key column, and no other, with a value of
    its type."""
    if not isinstance(key, dict) or set(key) != set(c.key):
        return f"its key is not an object of {', '.join(c.key)}"
    for col in c.columns:
        if col.name in key:
            v = key[col.name]
            if v is None:
                return f"{col.name}: null"
            if problems := value_problems(col, v):
                return problems[0]
            if isinstance(v, str) and not is_text(v):
                return f"{col.name}: not a text"
    return None


def _duplicate_keys(store_path: Path, m: Manifest, contracts: Mapping[str, Contract],
                    docs: frozenset[str], own: frozenset[str] | None) -> dict[str, list[dict]]:
    """The rows each table of `value_columns` rejected as a second row of a key (table ->
    `{doc_id, key}`, those of `docs`), from the reports beside the tables. A table that rejected
    none is left out. With `own`, the documents of the tables' snapshot, a row of any other
    document is damage."""
    out: dict[str, list[dict]] = {}
    for t in m.tables:
        if not t.rejected or t.table not in config.curation_config().value_columns:
            continue
        path = (store_path / tables_overlay.TABLES_DIR / m.snapshot / t.file).with_suffix(
            ".report.json")
        try:
            rejected = json.loads(path.read_bytes())["rejected"]
            if len(rejected) != t.rejected:
                raise ValueError(f"it lists {len(rejected)} rejected rows, the manifest "
                                 f"{t.rejected}")
            again = [r for r in rejected if "duplicate key" in r["problems"]]
            for r in again:
                if not is_text(r["doc_id"]):
                    raise ValueError("a rejected row has no doc_id")
                if own is not None and r["doc_id"] not in own:
                    raise ValueError("a rejected row is of a document that is not in the "
                                     "snapshot of the table")
                if problem := _key_problem(contracts[t.table], r["key"]):
                    raise ValueError(f"a rejected row: {problem}")
            rows = [{"doc_id": r["doc_id"], "key": r["key"]} for r in again if r["doc_id"] in docs]
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
            raise StoreError(f"{path}: the report of table {t.table} cannot be read "
                             f"({type(e).__name__}: {e}); write it again with `adr tables build`"
                             ) from e
        if rows:
            out[t.table] = rows
    return out


def _golden_items(corpus: str, path: Path | None) -> list[dict] | None:
    """The items of a golden file (None: that of the corpus), or None when there is no such file.
    Each has an `id` of its own and `evidence`, quoted spans of documents. An error names the
    corpus's file as the config does, not by where this repository lies."""
    name = path
    if path is None:
        name = config.curation_config().golden.get(corpus)
        if name is None:
            return None
        path = config.GOLDEN_ROOT / name
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise StoreError(f"{name}: the golden file cannot be read "
                         f"({e.strerror if isinstance(e, OSError) else e})") from e
    out: dict[str, dict] = {}
    for n, line in enumerate(text.split("\n"), 1):      # a string may hold U+2028: no splitlines()
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            spans = [(e["doc_id"], e["char_start"], e["char_end"], e["quote"])
                     for e in item["evidence"]]
            if not is_text(item["id"]) or item["id"] in out or not all(
                    is_text(d) and is_text(quote) and type(start) is type(end) is int
                    and 0 <= start <= end for d, start, end, quote in spans):
                raise ValueError("its id is not its own, or a span of its evidence is none")
            if item.get("as_of") is not None and not is_text(item["as_of"]):
                raise ValueError("its as_of is not a text")
        except (ValueError, KeyError, TypeError, RecursionError) as e:
            raise StoreError(f"{name}:{n}: not a golden item ({type(e).__name__}: {e})") from e
        out[item["id"]] = item
    return list(out.values())


def overlay_of(store_path: Path, m: UnitsManifest) -> Applicability | None:
    """The applicability overlay the units manifest names (for one that names none, the one there
    is)."""
    curation = set_of(m)
    path, command = overlay_place(store_path, m)
    try:
        overlay = ap.load_overlay(store_path, m.snapshot, m.applicability, curation=curation)
        if overlay is not None or m.applicability is None:
            return overlay
        problem = "it is missing"
    except StoreError as e:
        problem = str(e)
    what = ("cannot be read, and the units in use name no overlay" if m.applicability is None else
            f"is not the applicability overlay {m.applicability[:12]} that the units in use were "
            f"built with")
    raise StoreError(f"{path} {what} ({problem}); move the file away if it is there and restore it "
                     f"with `{command} --store {store_path}`")


def overlay_place(store_path: Path, m: UnitsManifest) -> tuple[Path, str]:
    """Where the applicability overlay of a units build belongs, and the command that writes it:
    only a set that ends a document has an overlay of its own."""
    curation = set_of(m)
    if curation is not None and m.applicability is not None and ends_documents(
            store_path, curation):
        return curated_overlay_path(store_path, m.snapshot, curation, m.applicability), (
            "adr curate apply")
    return ap.overlay_path(store_path, m.snapshot), "adr applicability derive"


def in_force(env: Envelope | None, as_of: date) -> bool:
    """Not superseded, not a proposed rule, and not outside its known dates on `as_of` (P15:
    unknown dates, or no envelope, count as in force). `valid_to` is exclusive."""
    if env is None:
        return True
    return (env.superseded_by is None and env.status != "proposed_rule"
            and (env.valid_from is None or env.valid_from <= as_of)
            and (env.valid_to is None or as_of < env.valid_to))


def audited(ctx: AuditCtx, doc_id: str) -> bool:
    """Whether the checks of in-force units cover the units of `doc_id`: it is in force, or it is
    superseded and the audit includes superseded units."""
    env = ctx.envelopes.get(doc_id)
    return in_force(env, ctx.as_of) or (
        ctx.include_superseded and env is not None and env.superseded_by is not None)


def overlap(ctx: AuditCtx, a: str, b: str) -> bool:
    """Whether the validity of two documents shares a day; an unknown start or end is open, and an
    end is exclusive, so versions that meet do not overlap."""
    def begins_before_end(x: Envelope | None, y: Envelope | None) -> bool:
        start = None if x is None else x.valid_from
        end = None if y is None else y.valid_to
        return start is None or end is None or start < end

    x, y = ctx.envelopes.get(a), ctx.envelopes.get(b)
    return begins_before_end(x, y) and begins_before_end(y, x)


def reslice(ctx: AuditCtx, doc_id: str, start: int, end: int) -> Span:
    """The span as evidence, its quote read from the stored text."""
    if doc_id not in ctx._texts:
        ctx._texts[doc_id] = ctx.store.text(doc_id)
    return Span(doc_id=doc_id, start=start, end=end, quote=ctx._texts[doc_id][start:end])


def finding(check: Check, key: dict[str, Any], *, also: dict[str, Any], evidence: list[Span],
            detail: str, repair: list[Kind]) -> Finding:
    """A finding whose id is the hash of the values of `key`, in order; its subject is `key` and
    `also` (what a reader needs beside the key and what a rebuild may change)."""
    return Finding(finding_id=finding_id(check, list(key.values())), check=check,
                   severity=SEVERITY[check], subject=key | also, evidence=evidence,
                   detail=detail, repair=repair)


def by_id(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: f.finding_id)
