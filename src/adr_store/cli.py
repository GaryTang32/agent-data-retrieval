"""`adr` command line: `adr ingest <corpus> --store <dir>` and `adr ingest --path <folder>
--store <dir>` (below), and the retrieval tools `adr index`, `adr search`, `adr read` and
`adr grep` (spec §9; the code is in `adr_store.tools`, this module only parses arguments and
prints), `adr applicability derive` (Phase 2 spec §4.2: the applicability overlay of the
store's HEAD snapshot, code in `adr_store.applicability`), `adr dedup build` (Phase 2 spec
§4.5: the dedup overlay of the active index's chunks, code in `adr_store.dedup`), and `adr acl
sync` and `adr acl show` (Phase 2 spec §5.3: one sync cycle of the ACL snapshot from the
directory and policy, and the principals of a chunk, a document or a user; code in
`adr_store.acl`), and `adr tools ingest` (Phase 2 spec §8.1, §8.3: tool records from a
captured MCP `tools/list` result, an OpenAPI 3.x JSON document or the local ToolRet corpus into
a store's tool catalog; code in `adr_store.tool_records` and `adr_store.tool_catalog`), and
`adr mcp --store <dir> --as USER` (Phase 2 spec §9.3: the five tools over MCP on stdio as one
caller; code in `adr_store.mcp_server`, needs the `[mcp]` extra), and the typed tables (Phase 3
spec §5.2, §8): `adr tables build` (build the 3A tables of the store's HEAD snapshot as a
candidate and print its tables id; the corpus is the store's, `--tables-for` when it holds
both; `--generator` and `--max-calls` (default 0) name the model profile and call cap of an
extraction build, and a metadata build calls no model; an extraction build that needs an uncached
reply beyond the cap stops with exit 1), `adr tables extract` (the 3B extraction of the store's
33 CFR 117 sections with a model profile, first pass or `--second-pass`, under `--max-calls`,
which counts every transport attempt, retries included; it prints the units, writes the
unhashed `extraction-report.json` or `second-pass-report.json` and the second pass's facts
file, and stops with exit 1 and nothing written at the cap or on a model failure that is no
stored input rejection), `adr tables gate` (the merge gate:
evaluate a candidate against `tables/HEAD` on gold sets and promote it when it has at most
`--max-flips` flips; exit 1 when refused), `adr tables show` (a build's manifest and its
semantic layer; never its `.report.json` files), `adr query` and `adr sql` (the `query_table`
and `sql` tools, with the filter flags and `--as USER` of `adr search`), and the knowledge
units (Phase 4 spec §5.2, §6.6): `adr units build` (every unit type of the store's corpus as a
candidate build, by code; `--units-for` when the store holds documents of several corpora;
only `--with-passes` makes a model client, and `--with-passes procedure|rules` reads that
pass's replies, by default from the cache only), `adr units compile --procedures` (the
procedure pass over the procedures of one or more `--store`s with a model profile under the
required `--max-calls`, every transport attempt counting; `--limit N` compiles the first N, the
canary; it prints the procedures per store, writes the unhashed `procedure-pass-report.json`
of each store and ends with the status, calls and budget units, or stops with exit 1 and
nothing written at the cap or on a model failure that is no stored input rejection), `adr
units compile --rules` (the rule enrichment of the binding sections of one gov `--store`, the
same way; `--list` prints the sections and calls nothing, with no `--max-calls`; it writes the
enrichment file and `rules-pass-report.json` with the binding compiler's report and, with
`--facts ID`, E2 against both Phase 3 passes; a served model other than the profile's fails
the run after writing them), `adr units show` (a build's manifest, counts per
type and its reports), `adr units gate` (the units merge gate; without gold sets only a
first promotion, with no `units/HEAD`, can pass; exit 1 when refused), the rule bindings
(Phase 4 spec §12.2-§12.5): `adr bindings build --store S --facts ID [--units ID] --max-calls
N` (needs the `[analysis]` extra; compiles the cached enrichment against the rule cards of the
units build, default units/HEAD, tests, grids the agreement set against the reference
evaluator and analyses the bindings, then writes the candidates and prints their id and the
B1 and B2 totals), `adr units review --store S --candidates ID --generator P --max-calls N
[--limit N]` (one review call per section with bindings; approved, tested and analysed draws
are signed off and written as a bindings set whose id it prints; a served model other than
the profile's fails the run after writing), `adr bindings promote --store S --bindings ID`
(moves bindings/HEAD to a set whose every binding verifies and is signed off) and `adr
bindings show`, the gate (Phase 4 spec §12.6, code in `adr_store.gate`): `adr gate serve
--store S --bindings ID --log DIR --socket PATH --key-fd N` (the out-of-process gate; the key on
an inherited file descriptor, never an argument), `adr gate verify --log DIR` (the hash chain
and G1) and `adr gate replay --store S --log DIR` (G3), the statement graph
(Phase 5 spec §5, code in `adr_store.graph`): `adr graph build --store S` (the graph of
units/HEAD and tables/HEAD built by code as a candidate; graph/HEAD does not move; it
prints its id and counts), `adr graph promote --store S --candidate ID [--gold NAME... |
--draws] [--max-flips N]` (the graph merge gate, `adr_store.graph.gate`: the dev items of the
named golden sets, or of the unphrased draw of the store's corpus, run through their plans on
graph/HEAD and on the candidate; exit 1 when refused for flips), `adr graph stats --store S
[--graph ID]` (nodes per kind and edges per predicate, default graph/HEAD) and, for
debugging, the graph tools `adr graph find TEXT [--kind K]`, `adr graph neighbors NODE
[--predicate P] [--direction D] [--history]` and `adr graph paths START --predicate P...
[--end NODE] [--max-hops N]` (each with `--store`, `--as-of`, `--include-superseded`,
`--known-at`, `--as USER` and `--json`); the navigation tree (spec
§9.1, code in `adr_store.graph.tree`): `adr graph export-tree --store S [--as USER] --out DIR`
(one view's tree as files, the bytes `browse` serves), `adr graph lint --store S [--as USER...]`
(N1 over every view of the ACL directory, exit 1 on a failure) and `adr graph facets --store S
[--as USER]` (F1: each candidate facet's coherence in the view); and the four unit tools
(Phase 4 spec §11.2, code in `adr_store.tools`): `adr units define TERM`, `adr units rules
[QUERY] [--rule-id ID]`, `adr units procedures [TASK] [--id ID --view V]` and `adr units search
QUERY [--type T]`, each with `--store`, `--as-of`, `--as USER` and `--json`; and the curation
commands (Phase 6 spec §5, code in `adr_store.cli_curation`): `adr audit --store S [--as USER]
[--check NAME ...] [--as-of DATE] [--include-superseded] [--save] [--json]` (the store's faults;
it writes nothing without `--save` and exits 0 whatever it finds), `adr gaps --store S [--as USER]
[--since DATE] [--until DATE] [--json]` (spec §6: the lookups that found nothing, run again, and
the gaps that callers reported; it writes nothing), `adr gaps request GAP --store S --as USER
--note TEXT` (a steward's note that a document is missing) and `adr curate propose KIND
--target JSON [--change JSON] [--evidence DOC:START:END ...] [--answers ID] [--reason TEXT]`,
`adr curate approve|reject|withdraw ID --note TEXT`, `adr curate list [--status S | --stuck]
[--json]` and `adr curate show ID`, each with `--store S [--as USER]` (spec §7: proposals of
repairs and the decisions of the store's stewards; both need `--as`, and neither changes a build),
and `adr curate suggest --store S [--dry-run] [--json]` (the operator's: proposals that code can
work out); and the exchange commands (Phase 6B spec §8, code in `adr_store.cli_exchange`): `adr
export --store S --to SYSTEM --target WHERE (--as USER | --full) [--directory FILE --policy FILE |
--without-access-files]` (the store, or what one user may see, in DuckLake or Iceberg) and `adr
import --from SYSTEM --target WHERE --store NEW` (the store again, from a full export). `adr` is not
a security boundary (Phase 2 spec §7.1): whoever can run it can read the store directory.

The tools take the store as `--store <dir>` or `--corpus <name>` (the store
`.cache/store/<name>`); `adr index` takes a corpus name or a store directory as its argument.
`--json` prints the result as JSON, otherwise a short table; every result names its snapshot.
`adr search`, `adr grep` and `adr read` take the applicability filters (Phase 2 spec §4.4):
`--include-superseded`, `--as-of YYYY-MM-DD`, `--status S` and `--jurisdiction J`
(repeatable) and `--max-tier N`; with none given the call passes no filters (the default:
superseded documents excluded when the store has an applicability overlay). `adr search
--dedup/--no-dedup` turns collapse on or off (default: on when the active index's chunks have
a dedup overlay). `adr search`, `adr read` and `adr grep` take `--as USER`: the call runs as
that caller with the ACL layer (Phase 2 spec §5.4: the caller's view only, F1–F5 deny); for
tests and simulation only, since `adr` is not a security boundary.
A refused call (unknown id, range out of bounds, bad pattern, a pattern that runs past
`adr grep --timeout`, a missing or damaged index) exits 2 with a message on stderr; every tool
call, refused or not, writes one line to the store's retrieval log, and an unexpected error
(exit 3) is logged too.

Ingest reads a pinned corpus through the harness (the manifest is verified, the canonical text
is the harness's), parses and checks every document, and commits one snapshot. Any
conformance violation fails the command with the documents and rules named, and no snapshot
is written. The compile figures of spec §10.3 are printed and written to
`<store>/compile/<snapshot>.json` (no timings in that file, so it is reproducible).

`--path` ingests the loose files of a folder instead (recursive, in relative-path order):
`doc_id` is the SHA-256 of the bytes and the text is the harness's `extract_text`, as for a
corpus. Hidden files and directories (a name that starts with a dot) are not read or counted;
everything else is ingested, counted or reported: files with an unsupported extension (and
anything that is not a regular file) as `unsupported`, symbolic links (to files or
directories, dangling or not; never followed) as `symlinks`, names that are not UTF-8 as
`bad_names` with a warning line each; identical files are ingested once (`duplicates`). A
store directory inside the folder is not read. Every file is read and extracted before the
first write: each file or directory that cannot be read ("cannot read <path>: <reason>") and
each file whose text cannot be extracted is reported on its own line and nothing is written
(exit 3 if any could not be read, else 2). The snapshot records each file's relative path
(`paths`), so re-ingesting a changed folder into the same store gives a new snapshot and an
unchanged one the same; the doc records stay as first written (their uri names the path the
bytes were first ingested under), and bytes stored under another format (a new extension) are
refused. The compile figures do not record the folder, so they do not depend on where it is
or how it is spelled. A missing folder or one without supported files exits 2.

Exit codes: 0 done; 1 a document fails conformance; 2 the corpus cannot be loaded or the
store refuses a write; 3 a document that cannot be read or an unexpected error (a bug),
reported on one line with the document being processed.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import stat
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePath

from adr_eval import runner as eval_runner
from adr_eval.corpora import REPO_ROOT
from adr_eval.corpora.base import Document, ExtractionError, HashMismatch, sha256_bytes
from adr_eval.corpora.extract import extract_text
from adr_eval.corpora.registry import NAMES, LocalFilesMissing, check_local_files
from adr_eval.corpora.toolret import ToolRetMissing
from adr_eval.runner import RunError, load_checked_corpus
from adr_store import (
    acl,
    applicability,
    cli_curation,
    cli_exchange,
    dedup,
    handles,
    mcp_server,
    tool_catalog,
    tool_records,
    tools,
)
from adr_store import tools_graph as tg_mod
from adr_store.curation.shape import CurationError
from adr_store.exchange.model import ExchangeError
from adr_store.gate import server as gate_server
from adr_store.graph import build as graph_build
from adr_store.graph import overlay as graph_overlay
from adr_store.store import (
    Added,
    ConformanceError,
    Store,
    StoreError,
    stored_source,
    write_atomic,
)
from adr_store.tables import build as tables_build
from adr_store.tables import extract as tables_extract
from adr_store.tables import gate as tables_gate
from adr_store.tables import overlay as tables_overlay
from adr_store.tables.engine import OPS, QUERY_LIMIT, contracts_of
from adr_store.tables.loaders import FR_PREFIX, PAPERS_URI
from adr_store.tables.semantic import describe
from adr_store.units import build as units_build
from adr_store.units import gate as units_gate_mod
from adr_store.units import overlay as units_overlay
from adr_store.units import procedure_pass
from adr_store.units.tools_units import said_of

UNKNOWN_LICENSES = frozenset({"", "unknown"})
PROBLEMS_SHOWN = 5
EXIT_CONFORMANCE, EXIT_LOAD_OR_STORE, EXIT_UNEXPECTED = 1, 2, 3


class _Unexpected(Exception):
    """An unexpected error while ingesting one document: which document, and the error."""

    def __init__(self, path: str, doc_id: str, error: Exception):
        super().__init__(f"{path} ({doc_id[:12]})")
        self.path, self.doc_id, self.error = path, doc_id, error


def _one_line(e: Exception) -> str:
    return f"{type(e).__name__}: {' '.join(str(e).split())}"


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _format_figures(added: list[Added]) -> dict:
    leaves = [e for a in added for e in a.elements if e.is_leaf]
    found = sum(a.headings_found for a in added)
    aligned = sum(a.headings_aligned for a in added)
    with_sections = sum(1 for a in added if any(e.type == "section" for e in a.elements))
    paged = sum(1 for e in leaves if e.page is not None)
    return {
        "documents": len(added),
        "elements": sum(len(a.elements) for a in added),
        "leaves": len(leaves),
        "sections": sum(1 for a in added for e in a.elements if e.type == "section"),
        "with_sections": with_sections,
        "share_with_sections": _share(with_sections, len(added)),
        "headings_found": found,
        "headings_aligned": aligned,
        "alignment_rate": _share(aligned, found),
        "leaves_with_page": paged,
        "share_leaves_with_page": _share(paged, len(leaves)) if added[0].format == "pdf"
        else None,
    }


def compile_figures(corpus: str | None, snapshot: str, added: list[Added], checked: int,
                    failures: int) -> dict:
    """The compile track of spec §10.3 for one ingest (evidence-in-one-chunk needs chunks
    and comes with the chunker)."""
    by_format: dict[str, list[Added]] = defaultdict(list)
    for a in added:
        by_format[a.format].append(a)
    leaves = [e for a in added for e in a.elements if e.is_leaf]
    spanned = sum(1 for e in leaves if e.char_end > e.char_start)
    return {
        "corpus": corpus,
        "snapshot": snapshot,
        "documents": len(added),
        "elements": sum(len(a.elements) for a in added),
        "leaves": len(leaves),
        "sections": sum(1 for a in added for e in a.elements if e.type == "section"),
        "conformance": {"documents": checked, "failures": failures,
                        "pass_rate": _share(checked - failures, checked)},
        "leaves_with_span": _share(spanned, len(leaves)),
        "by_format": {fmt: _format_figures(group) for fmt, group in sorted(by_format.items())},
    }


def _print_figures(f: dict, label: str, seconds: float) -> None:
    print(f"{label}: snapshot {f['snapshot']}")
    print(f"  documents {f['documents']}, elements {f['elements']}, leaves {f['leaves']}, "
          f"sections {f['sections']}")
    c = f["conformance"]
    print(f"  conformance failures: {c['failures']} of {c['documents']}; "
          f"leaves with a character span: {f['leaves_with_span']:.2%}")
    print("  format  docs  with sections  headings aligned/found  leaves with page")
    for fmt, g in f["by_format"].items():
        share = "-" if g["share_with_sections"] is None else f"{g['share_with_sections']:.1%}"
        rate = "" if g["alignment_rate"] is None else f" ({g['alignment_rate']:.1%})"
        paged = "-" if g["share_leaves_with_page"] is None else \
            f"{g['share_leaves_with_page']:.1%}"
        print(f"  {fmt:<6}  {g['documents']:>4}  {share:>13}  "
              f"{g['headings_aligned']:>8}/{g['headings_found']:<6}{rate:<9}  {paged:>8}")
    print(f"  wall-clock {seconds:.1f}s")


def _report_failures(failures: list[tuple[str, ConformanceError]], checked: int) -> int:
    print(f"error: {len(failures)} of {checked} documents fail conformance; "
          f"no snapshot written", file=sys.stderr)
    for path, e in failures:
        print(f"  {path} ({e.doc_id[:12]}):", file=sys.stderr)
        for p in e.problems[:PROBLEMS_SHOWN]:
            print(f"    {p}", file=sys.stderr)
    return EXIT_CONFORMANCE


def _commit(store: Store, store_dir: Path, label: str, added: list[Added], checked: int,
            t0: float, extra: dict | None = None, *, paths: dict[str, str] | None = None,
            corpus: str | None) -> int:
    """Commit the snapshot (with `paths` for loose files), write and print its compile
    figures (plus `extra` keys); `label` (the corpus, or the folder as given) is printed, not
    written."""
    snapshot = store.commit(paths=paths)
    figures = compile_figures(corpus, snapshot, added, checked, 0)
    figures.update(extra or {})
    payload = json.dumps(figures, indent=2, sort_keys=True) + "\n"
    write_atomic(Path(store_dir) / "compile" / f"{snapshot}.json", payload.encode("utf-8"))
    _print_figures(figures, label, time.perf_counter() - t0)
    return 0


def _ingest(a: argparse.Namespace) -> int:
    if a.path is not None:
        return _ingest_path(a)
    t0 = time.perf_counter()
    check_local_files(a.corpus)
    loaded = load_checked_corpus(a.corpus)
    store = Store.create(a.store)
    added: list[Added] = []
    failures: list[tuple[str, ConformanceError]] = []
    manifest_docs = sorted(loaded.manifest.documents, key=lambda d: d.doc_id)
    for d in manifest_docs:
        license = None if d.license.strip().lower() in UNKNOWN_LICENSES else d.license
        try:
            raw = (loaded.root / d.path).read_bytes()
            added.append(store.add(loaded.docs[d.doc_id], raw, license=license))
        except ConformanceError as e:
            failures.append((d.path, e))
        except StoreError:
            raise
        except Exception as e:  # a bug: name the document, then stop
            raise _Unexpected(d.path, d.doc_id, e) from e
    if failures:
        return _report_failures(failures, len(manifest_docs))
    return _commit(store, a.store, a.corpus, added, len(manifest_docs), t0, corpus=a.corpus)


# -- `adr ingest --path <dir>`: loose files ----------------------------------------------

# file extension (lower case) -> harness format; other files are skipped and counted
PATH_FORMATS = {".md": "md", ".markdown": "md", ".txt": "txt", ".html": "html",
                ".htm": "html", ".pdf": "pdf", ".xml": "xml", ".json": "json", ".csv": "csv"}


class _UsageError(Exception):
    """`adr ingest --path` cannot start (no such folder, nothing to ingest)."""


@dataclass
class Walk:
    """What `loose_files` found under a folder. `files` are the supported regular files as
    (relative POSIX path, path), sorted by relative path; `unsupported` counts the other
    regular files and anything that is neither a file, a directory nor a symlink (a fifo, a
    socket, a device); `symlinks` the symbolic links, to files or directories, dangling or
    not, none of them followed; `bad_names` the escaped relative paths of entries whose name
    is not UTF-8 (a directory counts once, its contents are not listed); `unreadable` the
    (relative path, reason) of directories or entries that could not be listed or examined."""

    files: list[tuple[str, Path]] = field(default_factory=list)
    unsupported: int = 0
    symlinks: int = 0
    bad_names: list[str] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)


def _reason(e: OSError) -> str:
    return e.strerror or _one_line(e)


def _escaped(rel: str) -> str:
    """A relative path that may hold undecodable bytes (surrogate escapes), printable."""
    return os.fsencode(rel).decode("utf-8", "backslashreplace")


def loose_files(folder: Path, exclude: str | None = None) -> Walk:
    """Walk `folder` (top down, symlinks not followed): every entry is ingested, counted or
    reported, none skipped silently except hidden ones (a name that starts with a dot: hidden
    files are not counted and hidden directories are not entered). `exclude` is the relative
    path of a directory left out (the store, when it is inside the folder)."""
    walk = Walk()
    top = os.fspath(folder)

    def rel_of(p: str) -> str:
        return PurePath(os.path.relpath(p, top)).as_posix()

    def failed(e: OSError) -> None:
        walk.unreadable.append((rel_of(e.filename or top), _reason(e)))

    for dirpath, dirnames, filenames in os.walk(top, onerror=failed, followlinks=False):
        keep = []
        for name in sorted(dirnames):
            full = os.path.join(dirpath, name)
            rel = rel_of(full)
            if name.startswith("."):
                continue
            if not _utf8(name):
                walk.bad_names.append(_escaped(rel))
            elif os.path.islink(full):
                walk.symlinks += 1
            elif rel != exclude:
                keep.append(name)
        dirnames[:] = keep  # top down: only these are entered
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = rel_of(full)
            if name.startswith("."):
                continue
            if not _utf8(name):
                walk.bad_names.append(_escaped(rel))
                continue
            try:
                mode = os.lstat(full).st_mode
            except OSError as e:
                walk.unreadable.append((rel, _reason(e)))
                continue
            if stat.S_ISLNK(mode):
                walk.symlinks += 1
            elif stat.S_ISREG(mode) and Path(name).suffix.lower() in PATH_FORMATS:
                walk.files.append((rel, Path(full)))
            else:
                walk.unsupported += 1
    walk.files.sort()
    walk.bad_names.sort()
    walk.unreadable.sort()
    return walk


def _utf8(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:  # undecodable bytes, kept as surrogate escapes
        return False
    return True


def _store_inside(folder: Path, store: Path) -> str | None:
    """The store's path relative to the folder when it is inside it (whether or not it
    exists yet), else None; both resolved, so the spelling does not matter."""
    rel = os.path.relpath(os.path.realpath(store), os.path.realpath(folder))
    if rel == os.curdir:
        raise _UsageError(f"{store}: the store cannot be the folder itself")
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return None
    return PurePath(rel).as_posix()


def _ingest_path(a: argparse.Namespace) -> int:
    """Ingest the loose files of a folder like a corpus: `doc_id` is the SHA-256 of the bytes,
    the text is the harness's `extract_text`, the uri `file://<relative path>` and the source
    version `sha256:<doc_id[:12]>` (as the research corpus has them), no licence. Identical
    files are ingested once, under the first relative path. Every file is read and its text
    extracted before anything is written; any failure is reported, each on its own line, and
    nothing is written. The snapshot holds every file's relative path (`paths`); a doc record
    already in the store whose uri names an earlier path of the same bytes is kept."""
    t0 = time.perf_counter()
    folder = Path(a.path)
    if not folder.is_dir():
        raise _UsageError(f"{folder}: not a directory")
    store_rel = _store_inside(folder, a.store)
    walk = loose_files(folder, exclude=store_rel)
    for name in walk.bad_names:
        print(f"warning: skipped {name}: the name is not UTF-8", file=sys.stderr)
    if not walk.files and not walk.unreadable:
        raise _UsageError(f"{folder}: no supported files (extensions "
                          f"{', '.join(sorted(PATH_FORMATS))}); {walk.unsupported} "
                          f"unsupported")
    # read and extract everything first
    failed = [(rel, f"cannot read {rel}: {reason}") for rel, reason in walk.unreadable]
    cannot_read = len(failed)
    docs: list[tuple[str, Document, bytes]] = []
    paths: dict[str, str] = {}
    seen: set[str] = set()
    duplicates = 0
    for rel, p in walk.files:
        fmt = PATH_FORMATS[p.suffix.lower()]
        try:
            raw = p.read_bytes()
        except OSError as e:
            failed.append((rel, f"cannot read {rel}: {_reason(e)}"))
            cannot_read += 1
            continue
        doc_id = sha256_bytes(raw)
        paths[rel] = doc_id
        if doc_id in seen:
            duplicates += 1
            continue
        seen.add(doc_id)
        try:
            text = extract_text(raw, fmt)
        except Exception as e:  # as when a corpus is loaded
            failed.append((rel, f"{rel}: could not extract text ({fmt}): {_one_line(e)}"))
            continue
        held = stored_source(a.store, doc_id)
        if held is not None and held.format != fmt:
            failed.append((rel, f"{rel}: the store holds these bytes as {held.format} (from "
                                f"{held.uri}); a store keeps one reading of a file: use a new "
                                f"store or the earlier extension"))
            continue
        docs.append((rel, Document(doc_id, text, fmt, f"sha256:{doc_id[:12]}",
                                   f"file://{rel}"), raw))
    if failed:
        for _, line in sorted(failed):
            print(f"error: {line}", file=sys.stderr)
        n = len(failed)
        print(f"error: {n} {'entry' if n == 1 else 'entries'} could not be read or "
              f"extracted; nothing written", file=sys.stderr)
        return EXIT_UNEXPECTED if cannot_read else EXIT_LOAD_OR_STORE
    store = Store.create(a.store)
    added: list[Added] = []
    failures: list[tuple[str, ConformanceError]] = []
    for rel, doc, raw in docs:
        try:
            added.append(store.add(doc, raw, license=None, keep_uri=True))
        except ConformanceError as e:
            failures.append((rel, e))
        except StoreError:
            raise
        except Exception as e:  # a bug: name the document, then stop
            raise _Unexpected(rel, doc.doc_id, e) from e
    if failures:
        return _report_failures(failures, len(docs))
    counts = {"found": len(walk.files) + walk.unsupported + walk.symlinks
              + len(walk.bad_names),
              "ingested": len(added), "unsupported": walk.unsupported,
              "duplicates": duplicates, "symlinks": walk.symlinks,
              "bad_names": len(walk.bad_names)}
    code = _commit(store, a.store, str(folder), added, len(docs), t0, {"files": counts},
                   paths=paths, corpus=None)
    print(f"  files {counts['found']}: ingested {counts['ingested']}, unsupported "
          f"{counts['unsupported']}, duplicates {duplicates}, symlinks {walk.symlinks}, "
          f"bad names {counts['bad_names']} (hidden files not read, symlinks not followed)")
    if store_rel is not None:
        print(f"  store {store_rel} is inside the folder: not read")
    return code


# -- the retrieval tools -----------------------------------------------------------------

STORE_ROOT = Path(".cache/store")
TABLE_FIELD = 60  # characters of a long field (breadcrumb, context) shown in a table


def _cut(s: str, n: int = TABLE_FIELD) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _store_of(a: argparse.Namespace) -> Path:
    if a.store is not None:
        return a.store
    return STORE_ROOT / a.corpus


def _tools(a: argparse.Namespace) -> tools.Tools:
    """The tools of a search, read or grep: with `--as USER`, as that caller with the ACL
    layer (for tests and simulation, `NOT_A_BOUNDARY`), else without it."""
    caller = getattr(a, "as_user", None)
    if caller is None:
        return tools.Tools(_store_of(a), emb_cache=a.emb_cache)
    return tools.Tools(_store_of(a), emb_cache=a.emb_cache, acl=True, caller=caller)


def _print_json(result) -> None:
    print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))


def _index(a: argparse.Namespace) -> int:
    if a.target in NAMES:
        store = a.store if a.store is not None else STORE_ROOT / a.target
    elif a.store is not None:
        raise tools.ToolError(f"{a.target!r} is not a corpus name; give a corpus name with "
                              f"--store, or a store directory alone")
    else:
        store = Path(a.target)
    info = tools.Tools(store, emb_cache=a.emb_cache).index(
        a.system, lexical_only=a.lexical_only, w_bc=a.w_bc, weight=a.weight, tuning=a.tuning,
        threads=a.threads)
    if a.json:
        _print_json(info)
        return 0
    mode = "lexical only" if info.lexical_only else f"fusion weight {info.w} ({info.w_from})"
    print(f"{info.system}: index {info.fingerprint[:12]} ({info.source}) for snapshot "
          f"{info.snapshot[:12]}")
    print(f"  chunks {info.n_chunks}; w_bc {info.w_bc} ({info.w_bc_from}); {mode}; "
          f"prefix {info.prefix}; rerank {info.rerank}")
    if info.tuning is not None:
        match = {True: "same fingerprint as the run", False: "fingerprint differs from the run",
                 None: "values overridden"}[info.tuning["fingerprint_match"]]
        print(f"  tuning from {info.tuning['path']} ({match})")
    return 0


def _filters(a: argparse.Namespace) -> dict | None:
    """The filters the flags give, or None when no filter flag is given."""
    f = {}
    if a.include_superseded:
        f["include_superseded"] = True
    for key in ("as_of", "status", "jurisdiction", "max_tier"):
        if getattr(a, key) is not None:
            f[key] = getattr(a, key)
    return f or None


def _print_filters(res, excluded: int | None, filters: dict | None = None) -> None:
    """One line naming the filters of a result (`filters`, else `res.filters`) and what they
    excluded; none without an overlay (the table is then Phase 1's)."""
    if res.applicability is None:
        return
    f = res.filters if filters is None else filters
    parts = [f"as_of {f['as_of']}" if f["as_of"] is not None else
             "include_superseded" if f["include_superseded"] else "default"]
    parts += [f"{k} {','.join(map(str, f[k]))}" for k in ("status", "jurisdiction") if f[k]]
    if f["max_tier"] is not None:
        parts.append(f"max_tier {f['max_tier']}")
    tail = "" if excluded is None else f", {excluded} document(s) excluded"
    print(f"  filters {'; '.join(parts)} (overlay {res.applicability[:12]}){tail}")


def _search(a: argparse.Namespace) -> int:
    res = _tools(a).search(a.query, top=a.top, filters=_filters(a), dedup=a.dedup)
    if a.json:
        _print_json(res)
        return 0
    lex = ", lexical only" if res.lexical_only else ""
    print(f"snapshot {res.snapshot[:12]}  index {res.system} {res.fingerprint[:12]}{lex}  "
          f"{len(res.hits)} hit(s)")
    _print_filters(res, res.excluded_by_filter)
    if res.dedup_note not in (None, dedup.OFF, dedup.NO_OVERLAY):  # an overlay of other chunks
        print(f"  dedup off: {res.dedup_note}")
    if res.dedup is None:  # the Phase 1 table
        print(f"{'rank':>4}  {'score':>10}  {'chunk':<12}  {'doc':<12}  {'range':<15}  "
              f"breadcrumb")
        for h in res.hits:
            print(f"{h.rank:>4}  {h.score:>10.4f}  {h.chunk_id[:12]}  {h.doc_id[:12]}  "
                  f"{f'{h.char_start}-{h.char_end}':<15}  {_cut(h.breadcrumb)}")
        return 0
    print(f"  dedup overlay {res.dedup[:12]}: one hit per cluster, the canonical copy shown; "
          f"alt = other copies")
    print(f"{'rank':>4}  {'score':>10}  {'chunk':<12}  {'doc':<12}  {'range':<15}  {'alt':>3}  "
          f"breadcrumb")
    for h in res.hits:
        print(f"{h.rank:>4}  {h.score:>10.4f}  {h.chunk_id[:12]}  {h.doc_id[:12]}  "
              f"{f'{h.char_start}-{h.char_end}':<15}  {len(h.alternates):>3}  "
              f"{_cut(h.breadcrumb)}")
    if res.short_by:
        print(f"  short by {res.short_by}: the index reranks its top {tools.RERANK_TOP} "
              f"chunks only, which collapse to {len(res.hits)} hit(s); the ranking below them "
              f"has more (ask for --top {len(res.hits)} or fewer, or use --no-dedup)")
    return 0


def _read(a: argparse.Namespace) -> int:
    res = _tools(a).read(a.doc_id, a.start, a.end, element=a.element, chunk=a.chunk,
                         filters=_filters(a))
    if a.json:
        _print_json(res)
        return 0
    what = (f" element {res.element_id[:12]}" if res.element_id else "") + \
        (f" chunk {res.chunk_id[:12]}" if res.chunk_id else "")
    print(f"# doc {res.doc_id[:12]} [{res.char_start}:{res.char_end}]{what} snapshot "
          f"{res.snapshot[:12]} sha256 {res.text_sha256[:12]}")
    print(res.text, end="" if res.text.endswith("\n") else "\n")
    return 0


def _grep(a: argparse.Namespace) -> int:
    res = _tools(a).grep(a.pattern, doc=a.doc, max=a.max, ignore_case=a.ignore_case,
                         timeout=a.timeout, filters=_filters(a))
    if a.json:
        _print_json(res)
        return 0
    more = f" (stopped at --max {res.max})" if res.truncated else ""
    print(f"snapshot {res.snapshot[:12]}  {len(res.matches)} match(es){more}")
    _print_filters(res, res.excluded_by_filter)
    for m in res.matches:
        print(f"{m.doc_id[:12]}  {m.char_start}-{m.char_end}  line {m.line}  "
              f"{_cut(m.context, 2 * TABLE_FIELD)}")
    return 0


GOV_CONFIG = REPO_ROOT / "corpora" / "gov" / "config.json"


def _applicability_derive(a: argparse.Namespace) -> int:
    """Derive the applicability overlay of HEAD, write it once (the same bytes again are a
    no-op, other bytes are refused) with its report beside it, and print the report."""
    store = Store.open(_store_of(a))
    try:
        gov_config = json.loads(Path(a.gov_config).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise _UsageError(f"cannot read the gov config {a.gov_config}: {_one_line(e)}") from e
    try:
        overlay, report = applicability.derive(store, gov_config)
    except ValueError as e:
        raise _UsageError(str(e)) from e
    existed = applicability.overlay_path(store.path, overlay.snapshot).is_file()
    overlay_id, path = applicability.write_overlay(store.path, overlay)
    applicability.write_report(store.path, report)
    if a.json:
        print(json.dumps({"overlay_id": overlay_id, "path": str(path),
                          "snapshot": overlay.snapshot, "report": report}, indent=2,
                         ensure_ascii=False))
        return 0
    print(f"applicability: overlay {overlay_id[:12]} for snapshot {overlay.snapshot[:12]} "
          f"({'unchanged' if existed else 'written'})")
    print(f"  {path}")
    fams = ", ".join(f"{k} {v}" for k, v in report["families"].items())
    print(f"  documents {report['documents']}: {fams}")
    print("  status: " + ", ".join(f"{k} {v}" for k, v in report["status"].items()))
    print("  validity basis: " + ", ".join(f"{k} {v}"
                                           for k, v in report["validity_basis"].items() if v))
    print("  authority tier: " + ", ".join(f"{k} {v}"
                                           for k, v in report["authority_tier"].items()))
    c = report["chains"]
    print(f"  chains {c['count']}, {c['multi_version']} with more than one version "
          f"({c['documents']} documents, {c['links']} supersession links); superseded "
          f"documents {report['superseded_documents']}")
    t = report["temporary_end_dates"]
    print(f"  temporary end dates parsed {t['parsed']} of {t['of']}")
    for f in report["fr_dates_parse_failures"]:
        print(f"    not parsed: {f['document_number']} ({f['doc_id'][:12]}): "
              f"{_cut(f['dates'], 2 * TABLE_FIELD)}")
    for caveat in report["caveats"]:
        print(f"  caveat: {caveat}")
    return 0


# widths fit 5-digit counts and 100.0% shares ("99999 = 100.0% (100.0% of tokens)": 33)
_DEDUP_COLUMNS = [("chunks", 7), ("exact clusters (chunks)", 23), ("redundant (tokens)", 33),
                  ("near pairs (clusters)", 21), ("redundant at {t}", 17)]


def _dedup_header(threshold: float) -> str:
    """The cluster table's header: `view` left-aligned, the other columns right-aligned to
    the widths `_dedup_row` uses."""
    return "  " + f"{'view':<14}" + "".join(
        f"  {label.format(t=f'{threshold:g}'):>{width}}" for label, width in _DEDUP_COLUMNS)


def _dedup_row(label: str, f: dict) -> str:
    def pct(x):
        return "-" if x is None else f"{100 * x:.1f}%" if x == 0 or x >= 0.01 else \
            f"{100 * x:.2f}%"

    cells = [str(f["chunks"]), f"{f['exact_clusters']} ({f['exact_chunks']})",
             f"{f['exact_redundant']} = {pct(f['exact_redundant_share'])} "
             f"({pct(f['exact_redundant_token_share'])} of tokens)",
             f"{f['near_pairs']} ({f['clusters']})", pct(f["redundant_share"])]
    return "  " + f"{label:<14}" + "".join(
        f"  {cell:>{width}}" for cell, (_, width) in zip(cells, _DEDUP_COLUMNS, strict=True))


def _dedup_build(a: argparse.Namespace) -> int:
    """Build the dedup overlay of the active index's chunks, write it once (the same bytes
    again are a no-op, other bytes are refused) and print the cluster table (spec §4.5): all
    chunks, and the default view (superseded documents excluded) when the store has an
    applicability overlay."""
    t = tools.Tools(_store_of(a), emb_cache=a.emb_cache)
    idx = t.active_index()
    t0 = time.perf_counter()
    overlay = dedup.build(list(idx.chunks.values()), idx.snapshot, idx.chunker)
    seconds = time.perf_counter() - t0
    path = dedup.overlay_path(t.store_path, overlay.snapshot, idx.chunker,
                              overlay.chunk_content_sha256)
    existed = path.is_file()
    overlay_id, path = dedup.write_overlay(t.store_path, overlay)
    figures = {"all": dedup.figures(idx.chunks, overlay.clusters), "default": None}
    app = handles.served_overlay(t.store_path, t.snapshot)
    if app is not None:
        allowed, _ = app.allowed_docs(t.store.doc_ids(), applicability.Filters())
        figures["default"] = dedup.figures(idx.chunks, overlay.clusters,
                                           lambda cid: idx.chunks[cid].doc_id in allowed)
    if a.json:
        print(json.dumps({"overlay_id": overlay_id, "path": str(path), "existed": existed,
                          "snapshot": overlay.snapshot, "index": idx.fingerprint,
                          "params": overlay.params, "stats": overlay.stats,
                          "figures": figures, "seconds": round(seconds, 3)}, indent=2,
                         ensure_ascii=False))
        return 0
    p, st = overlay.params, overlay.stats
    print(f"dedup: overlay {overlay_id[:12]} for snapshot {overlay.snapshot[:12]}, index "
          f"{idx.fingerprint[:12]} ({'unchanged' if existed else 'written'}, built in "
          f"{seconds:.1f} s)")
    print(f"  {path}")
    print(f"  exact {p['exact']}; near: MinHash {p['num_perm']} over word {p['shingle']}-shingles, "
          f"LSH {p['bands']} x {p['rows']}, seed {p['seed']}, threshold {p['threshold']:g} "
          f"(Jaccard, every candidate verified)")
    print(f"  {st['distinct_texts']} distinct texts, {st['candidate_pairs']} candidate pairs, "
          f"{st['verified_candidates']} verified, {st['rejected_candidates']} rejected")
    print(_dedup_header(p["threshold"]))
    print(_dedup_row("all chunks", figures["all"]))
    if figures["default"] is not None:
        print(_dedup_row("default view", figures["default"]))
    return 0


_KIND_LABELS = {"public": "public", "two_tenants": "two tenants", "tenant": "one tenant",
                "group": "one group", "rule": "by attribute rule"}
NOT_A_BOUNDARY = ("`adr` is not a security boundary: whoever can run it can read the store "
                  "directory. The enforcement point is the Tools API, served over MCP "
                  "(Phase 2 spec §7.1).")


def _acl_sync(a: argparse.Namespace) -> int:
    """Run one sync cycle and print what it wrote."""
    res = acl.sync(_store_of(a), a.directory, a.policy)
    if a.json:
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return 0
    print(f"acl: snapshot {res.acl_snapshot[:12]} sequence {res.sequence} for content snapshot "
          f"{res.content_snapshot[:12]} (access {'changed' if res.changed else 'unchanged'}"
          f"{'' if res.previous is None else f' since {res.previous[:12]}'})")
    print(f"  {res.path}")
    print(f"  documents {res.documents}: " + ", ".join(
        f"{_KIND_LABELS[k]} {n}" for k, n in res.kinds.items() if n or k != "rule"))
    if res.tool_snapshot is not None:
        print(f"  tools {res.tools} (tool snapshot {res.tool_snapshot[:12]}): " + ", ".join(
            f"{_KIND_LABELS[k]} {n}" for k, n in res.tool_kinds.items() if n or k != "rule"))
    print(f"  entries {res.entries_sha256[:12]}; sync {res.duration_s:.3f} s; lag "
          f"{res.lag_s:.1f} s since the directory or policy changed")
    return 0


def _acl_show(a: argparse.Namespace) -> int:
    """The principals of a chunk (through the active index), a document, or a user, as the
    current ACL snapshot has them."""
    store_path = _store_of(a)
    sid, snap = acl.read_head(store_path)
    out: dict = {"acl_snapshot": sid, "content_snapshot": snap.content_snapshot}
    head = Store.open(store_path).snapshot_id
    warning = None if head == snap.content_snapshot else (
        f"the ACL snapshot is for content snapshot {snap.content_snapshot[:12]}, the store is "
        f"at {head[:12]}: tools deny every call (F2) until `adr acl sync`")
    out["warning"] = warning
    if a.user is not None:
        principals = acl.caller_principals(snap, a.user)
        visible = sum(1 for v in snap.docs.values() if set(v) & set(principals))
        out.update(user=a.user, principals=list(principals), visible_documents=visible,
                   documents=len(snap.docs))
        lines = [f"{a.user}: {' '.join(principals)}",
                 f"  sees {visible} of {len(snap.docs)} documents"]
    else:
        if a.chunk is not None:
            idx = tools.Tools(store_path, emb_cache=a.emb_cache).active_index()
            cid = tools._resolve(a.chunk, sorted(idx.chunks), "chunk", "the active index")
            doc_id = idx.chunks[cid].doc_id
            out["chunk_id"] = cid
        else:
            doc_id = tools._resolve(a.doc, sorted(snap.docs), "document",
                                    f"ACL snapshot {sid[:12]}")
        principals = snap.docs.get(doc_id)
        out.update(doc_id=doc_id, principals=principals)
        who = "no entry: visible to no one" if not principals else " ".join(principals)
        lines = ([f"chunk {out['chunk_id']}"] if a.chunk is not None else []) + \
            [f"document {doc_id}: {who}"]
    if a.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    print(f"acl snapshot {sid[:12]} (sequence {snap.sequence}, synced "
          f"{snap.synced_at.isoformat().replace('+00:00', 'Z')})")
    for line in lines:
        print(line)
    if warning:
        print(f"warning: {warning}")
    return 0


TOOL_STORE = REPO_ROOT / ".cache" / "store-p2" / "toolret"


def _toolret_records(a: argparse.Namespace) -> tuple[str, list[tool_records.ToolRecord]]:
    from adr_eval.corpora import toolret

    cfg = toolret.load_config(toolret.CONFIG_PATH)
    rows = toolret.tools(a.root if a.root is not None else toolret.DATA_DIR,
                         toolret.CONFIG_PATH)
    recs = []
    for r in rows:
        try:
            doc = json.loads(r["documentation"])
        except ValueError as e:
            raise _UsageError(f"ToolRet tool {r['id']}: documentation is not JSON: "
                              f"{_one_line(e)}") from e
        try:
            recs.append(tool_records.from_toolret(
                doc, tool_records.toolret_uri(r["repo"], r["revision"], r["config"], r["id"]),
                r["revision"], r["license"], toolret_id=r["id"]))
        except tool_records.AdapterError as e:
            raise _UsageError(f"ToolRet tool {r['id']}: {e}") from e
    files = [cfg["files"][k] for k in cfg["tool_files"]]
    return (f"toolret {files[0]['repo']}@{files[0]['revision'][:12]} "
            f"({', '.join(f['config'] for f in files)})", recs)


def _tool_source(a: argparse.Namespace, refs: dict
                 ) -> tuple[str, list[tool_records.ToolRecord]]:
    """(description of the source, its tool records) for `adr tools ingest`; an OpenAPI
    source fills `refs` with its $ref counts."""
    if a.toolret:
        return _toolret_records(a)
    path = a.mcp or a.openapi
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise _UsageError(f"cannot read {path}: {_one_line(e)}") from e
    try:
        if a.mcp:
            for key in ("tools_list", "server"):
                if key not in doc:
                    raise _UsageError(f"{path}: not a captured tools/list file (no {key!r})")
            uri = a.source_uri or doc.get("source_uri")
            lic = a.license or doc.get("license")
            if not uri or not lic:
                raise _UsageError(f"{path}: give --source-uri and --license (the file has "
                                  f"no source_uri or license)")
            recs = tool_records.from_mcp(doc["tools_list"], doc["server"], uri,
                                         a.source_version or str(doc.get("version", "")), lic)
            return f"MCP server {doc['server']} ({path})", recs
        if not a.source_uri or not a.license:
            raise _UsageError("--openapi needs --source-uri and --license (they are part of "
                              "every record, and the source_uri of its tool_id)")
        version = a.source_version or str((doc.get("info") or {}).get("version", ""))
        return f"OpenAPI {path}", tool_records.from_openapi(doc, a.source_uri, version,
                                                            a.license, stats=refs)
    except (ValueError, TypeError, AttributeError) as e:
        raise _UsageError(f"{path}: {_one_line(e)}") from e


def _tools_ingest(a: argparse.Namespace) -> int:
    """Add the tool records of one source to a store's tool catalog and commit a tool
    snapshot; every record is checked first and none is written if one fails."""
    if a.store is None and not a.toolret:
        raise _UsageError("--mcp and --openapi need --store (the default store "
                          f"{TOOL_STORE} is the ToolRet one)")
    store = a.store if a.store is not None else TOOL_STORE
    refs: dict = {}
    source, recs = _tool_source(a, refs)
    failed = [(r, p) for r in recs if (p := tool_records.conformance(r))]
    if failed:
        for r, problems in failed:
            print(f"error: tool {r.name!r} ({r.tool_id[:12]}): {'; '.join(problems)}",
                  file=sys.stderr)
        print(f"error: {len(failed)} of {len(recs)} tools from {source} fail conformance; "
              f"nothing written", file=sys.stderr)
        return EXIT_CONFORMANCE
    sid, before, after = tool_catalog.ingest(store, recs)
    res = {"store": str(store), "source": source, "records": len(recs),
           "added": after - before, "tools": after, "tool_snapshot": sid,
           "content_snapshot": Store.open(store).snapshot_id, "conformance": 1.0,
           "definition_tokens": sum(r.definition_tokens for r in recs),
           "refs": refs or None}
    if a.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    print(f"tools: {len(recs)} tools from {source}: conformance 100%, {res['added']} new; "
          f"catalog {sid[:12]} holds {after} tools")
    print(f"  store {store} (content snapshot {res['content_snapshot'][:12]}); definitions "
          f"{res['definition_tokens']} tokens")
    if refs:
        print(f"  $refs: {refs['missing_refs']} missing $refs and {refs['external_refs']} "
              f"external ones left as {{}}; cut to {{}}: {refs['cycle_cuts']} cycles, "
              f"{refs['depth_cuts']} at depth {tool_records.REF_DEPTH}, "
              f"{refs['budget_cuts']} past the {tool_records.NODE_BUDGET} node budget")
    return 0


def _tools_index(a: argparse.Namespace) -> int:
    """Build or load the tool index of the store's tool catalog and make it active."""
    store = a.store if a.store is not None else TOOL_STORE
    info = tools.Tools(store, emb_cache=a.emb_cache).tools_index(
        a.w_name, weight=a.weight, lexical_only=a.lexical_only, threads=a.threads)
    if a.json:
        _print_json(info)
        return 0
    mode = "lexical only" if info.lexical_only else f"fusion weight {info.w}"
    print(f"tool index {info.fingerprint[:12]} ({info.source}) for tool snapshot "
          f"{info.tool_snapshot[:12]}")
    print(f"  tools {info.n_tools}; w_name {info.w_name}; {mode}")
    return 0


def _search_tools(a: argparse.Namespace) -> int:
    filters = None if not a.source_kind else {"source_kind": a.source_kind}
    res = _tools(a).search_tools(a.query, top=a.top, filters=filters)
    if a.json:
        _print_json(res)
        return 0
    lex = ", lexical only" if res.lexical_only else ""
    kinds = res.filters["source_kind"]
    only = "" if kinds is None else f"; source_kind {','.join(kinds)} ({res.excluded_by_filter}" \
                                    f" excluded)"
    print(f"tool snapshot {res.tools_snapshot[:12]}  tool index {res.fingerprint[:12]}{lex}  "
          f"{len(res.hits)} hit(s){only}")
    print(f"{'rank':>4}  {'score':>10}  {'tool':<12}  {'kind':<8}  {'name':<32}  summary")
    for h in res.hits:
        print(f"{h.rank:>4}  {h.score:>10.4f}  {h.tool_id[:12]}  {h.source_kind:<8}  "
              f"{_cut(h.name, 32):<32}  {_cut(h.summary)}")
    return 0


def _load_tool(a: argparse.Namespace) -> int:
    res = _tools(a).load_tool(a.tool_id)
    if a.json:
        _print_json(res)
        return 0
    print(f"# tool {res.tool_id[:12]} ({res.source_kind}, {res.source_uri}) tool snapshot "
          f"{res.tools_snapshot[:12]}; {res.definition_tokens} tokens")
    print(json.dumps(res.definition, indent=2, ensure_ascii=False))
    return 0


ECFR_PREFIX = "https://www.ecfr.gov/"


def _tables_corpus(a: argparse.Namespace) -> str:
    """The corpus whose tables to build: `--tables-for`, else the one the store's documents
    are of (Federal Register or eCFR documents: gov; the papers manifest: research)."""
    if a.tables_for is not None:
        return a.tables_for
    store = Store.open(a.store)
    found = set()
    for doc_id in store.doc_ids():
        uri = store.source(doc_id).uri
        if uri == PAPERS_URI:
            found.add("research")
        elif uri.startswith((FR_PREFIX, ECFR_PREFIX)):
            found.add("gov")
    if len(found) != 1:
        what = "both gov and research documents" if found else \
            "no Federal Register, eCFR or papers manifest document"
        raise _UsageError(f"{a.store}: the store holds {what}; give --tables-for gov or "
                          f"--tables-for research")
    return found.pop()


def _tables_build(a: argparse.Namespace) -> int:
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded, stop_status

    corpus = _tables_corpus(a)
    # only an extraction build calls a model: a metadata build resolves no profile, and an
    # extraction build reads its replies through a meter whose units the stop status reports
    generator = (a.generator or eval_runner.load_config()["generator"]) if a.with_extraction \
        else a.generator
    try:
        meter = {"meter": tables_extract.metered_client(a.max_calls, profile=generator)} \
            if a.with_extraction else {}
        res = tables_build.build_tables(a.store, corpus, with_extraction=a.with_extraction,
                                        generator_profile=generator, max_calls=a.max_calls,
                                        **meter)
    except eval_runner.ProfileError as e:
        raise tools.ToolError(str(e)) from e
    except (BudgetExceeded, ModelError) as e:   # a stored input rejection never reaches here
        print(stop_status(meter["meter"].budget if meter else None, e))
        return 1
    m = tables_overlay.load_manifest(a.store, res.tables_id)
    head = tables_overlay.read_head(a.store)
    if a.json:
        print(json.dumps({"tables_id": res.tables_id, "manifest_path": str(res.manifest_path),
                          "head": head, "manifest": m.model_dump(mode="json")}, indent=2,
                         ensure_ascii=False))
        return 0
    print(res.tables_id)
    print(f"candidate tables of {m.corpus} for snapshot {m.snapshot[:12]}: {len(m.tables)} "
          f"table(s), {sum(t.rows for t in m.tables)} row(s), "
          f"{sum(t.rejected for t in m.tables)} rejected; HEAD "
          f"{'is this build' if head == res.tables_id else head[:12] if head else 'none'}")
    _print_tables(m)
    if head != res.tables_id:
        print(f"  not current until promoted: adr tables gate --store {a.store} --candidate "
              f"{res.tables_id} --gold DIR --max-flips N")
    return 0


def _tables_extract(a: argparse.Namespace) -> int:
    """`adr tables extract`: the first (or with --second-pass the second) extraction pass over
    the store's 33 CFR 117 sections, under --max-calls (every transport attempt counts). A
    model failure other than a stored input rejection stops it with exit 1, nothing written."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded, stop_status
    from adr_store.tables.contracts import load_contracts
    from adr_store.tables.ecfr import chain_docs

    store = Store.open(a.store)
    us = tables_extract.units(store)
    docs = chain_docs(store)
    newest = sum(o.doc_id == docs[-1] for u in us for o in u.occurrences) if docs else 0
    print(f"33 CFR 117: {len(us)} distinct section texts from "
          f"{sum(len(u.occurrences) for u in us)} sections, {newest} in the newest version")
    try:
        meter = tables_extract.metered_client(a.max_calls, profile=a.generator)
    except eval_runner.ProfileError as e:
        raise tools.ToolError(str(e)) from e
    contracts = load_contracts(corpus="gov")
    workers = a.concurrency or eval_runner.load_config().get("concurrency", 1)
    try:
        if a.second_pass:
            facts, report = tables_extract.second_pass_all(store, meter, contracts,
                                                           workers=workers)
        else:
            _, report = tables_extract.extract_all(store, meter, tables_extract.load_config(),
                                                   contracts, workers=workers)
    except (BudgetExceeded, ModelError) as e:   # a stored input rejection never reaches here
        print(stop_status(meter.budget, e))
        return 1
    report = {**report, "generator": a.generator, "adapter": meter.name, "model": meter.model,
              "max_calls": a.max_calls, "budget_units": meter.budget.calls,
              "served_models": sorted(meter.served_models)}
    snapshot_dir = a.store / tables_overlay.TABLES_DIR / store.snapshot_id
    if a.second_pass:
        facts_id, facts_path = tables_extract.write_facts(a.store, store.snapshot_id, facts)
        report["facts_id"] = facts_id
    name = "second-pass-report.json" if a.second_pass else "extraction-report.json"
    write_atomic(snapshot_dir / name, (json.dumps(report, indent=2, sort_keys=True,
                                                  ensure_ascii=False) + "\n").encode("utf-8"))
    calls = report["calls"]
    print(f"status: {report['pass']} pass complete; {calls['made']} model call(s) made, "
          f"{calls['cached']} cached, {calls['failed']} failed; {meter.budget.calls} budget "
          f"unit(s) of {a.max_calls} used")
    print(f"report {snapshot_dir / name}")
    if a.second_pass:
        print(f"facts {facts_path} {facts_id}")
    return 0


def _print_tables(m: tables_overlay.Manifest) -> None:
    for t in m.tables:
        print(f"  {t.table:<16} v{t.contract_version}  {t.kind:<10} {t.rows:>7} row(s)  "
              f"{t.rejected:>5} rejected  {t.sha256[:12]}")


def _tables_show(a: argparse.Namespace) -> int:
    head = tables_overlay.read_head(a.store)
    tables_id = a.tables or head
    if tables_id is None:
        raise tools.ToolError(f"{a.store}: no current tables (tables/HEAD); run `adr tables "
                              f"build` and `adr tables gate`, or give --tables ID")
    m = tables_overlay.load_manifest(a.store, tables_id)
    semantic = describe(list(contracts_of(m, tables_id).values()))
    if a.json:
        print(json.dumps({"tables_id": tables_id, "head": head,
                          "manifest": m.model_dump(mode="json"), "semantic": semantic},
                         indent=2, ensure_ascii=False))
        return 0
    state = "HEAD" if tables_id == head else "not HEAD"
    print(f"tables {tables_id[:12]} ({state}) of {m.corpus} for snapshot {m.snapshot[:12]}; "
          f"applicability overlay {m.applicability[:12] if m.applicability else 'none'}")
    _print_tables(m)
    print(json.dumps(semantic, indent=2, ensure_ascii=False))
    return 0


def _gold_path(p: Path) -> Path:
    return p / "items.jsonl" if p.is_dir() else p


def _tables_gate(a: argparse.Namespace) -> int:
    m = tables_overlay.load_manifest(a.store, a.candidate)
    cases = []
    for g in a.gold:
        try:
            cases += tables_gate.gold_cases(_gold_path(g), m.corpus)
        except (OSError, ValueError) as e:
            raise tools.ToolError(f"cannot read the gold set {_gold_path(g)}: "
                                  f"{_one_line(e)}") from e
    try:
        r = tables_gate.gate(a.store, a.candidate, cases, a.max_flips,
                             allow_unreadable_head=a.allow_unreadable_head)
    except ValueError as e:
        raise tools.ToolError(str(e)) from e
    if a.json:
        print(json.dumps(dataclasses.asdict(r), indent=2, ensure_ascii=False))
    else:
        was = r.current[:12] if r.current else "none"
        verdict = (f"promoted: {r.candidate[:12]} is HEAD (was {was})" if r.promoted else
                   f"refused: HEAD stays {was}")
        print(f"{verdict}; candidate right on {r.right_candidate} of {r.n}, HEAD on "
              f"{r.right_current} of {r.n}; {len(r.flips)} flip(s) (at most {a.max_flips}), "
              f"{len(r.gains)} gain(s)")
        if r.flips:
            print(f"  flips: {', '.join(r.flips)}")
        if r.head_unreadable:
            print(f"  HEAD could not be evaluated: {r.head_unreadable}")
    return 0 if r.promoted else EXIT_CONFORMANCE


def _bench_uri() -> str:
    """The URI prefix of bench documents (read when needed, not at import)."""
    return json.loads((REPO_ROOT / "corpora" / "bench" / "config.json").read_text(
        encoding="utf-8"))["documents"]["url"]


def _units_corpus(a: argparse.Namespace) -> str:
    """The corpus whose units to build: `--units-for`, else the one the store's documents are
    of (Federal Register, eCFR or IRM documents: gov; the papers manifest: research; bench
    documents: bench)."""
    if a.units_for is not None:
        return a.units_for
    store = Store.open(a.store)
    bench_uri = _bench_uri()
    found = set()
    for doc_id in store.doc_ids():
        uri = store.source(doc_id).uri
        if applicability.family_of(uri) != "unknown":
            found.add("gov")
        elif uri == PAPERS_URI:
            found.add("research")
        elif uri.startswith(bench_uri):
            found.add("bench")
    if len(found) != 1:
        what = f"documents of {' and '.join(sorted(found))}" if found else \
            "no gov, research or bench document it can tell"
        raise _UsageError(f"{a.store}: the store holds {what}; give --units-for gov, "
                          f"research or bench")
    return found.pop()


def _passes(text: str | None) -> tuple[str, ...]:
    if not text:
        return ()
    names = tuple(p.strip() for p in text.split(","))
    for p in names:
        if p not in units_build.PASSES:
            raise _UsageError(f"--with-passes: unknown model pass {p!r}; one of "
                              f"{', '.join(units_build.PASSES)}")
    return names


def _print_units(m: units_overlay.UnitsManifest) -> None:
    for f in m.units:
        print(f"  {f.type:<13} v{f.contract_version}  {f.units:>7} unit(s)  {f.rejected:>5} "
              f"rejected  {f.sha256[:12]}")


def _settle_move(store: Path) -> None:
    """Settle a joint move of the HEADs that was stopped, before a command that builds from them or
    moves one, and say so."""
    from adr_store.curation.apply import settle

    if note := settle(store):
        print(note, file=sys.stderr)


def _units_build(a: argparse.Namespace) -> int:
    """`adr units build`: a candidate units build (units/HEAD does not move). Only a build
    with --with-passes makes a model client (and resolves a profile); the passes read their
    replies under --max-calls (default 0: the cache only)."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded, stop_status

    corpus = _units_corpus(a)
    passes = _passes(a.with_passes)
    if "procedure" in passes and "procedure" not in units_build.CORPUS_TYPES[corpus]:
        raise _UsageError(f"--with-passes procedure: the procedure pass fills procedure units "
                          f"and corpus {corpus!r} has none")
    if "rules" in passes and "rule_card" not in units_build.CORPUS_TYPES[corpus]:
        raise _UsageError(f"--with-passes rules: the rules pass fills rule cards and corpus "
                          f"{corpus!r} has none")
    _settle_move(a.store)
    meter = None
    try:
        if passes:
            generator = a.generator or eval_runner.load_config()["generator"]
            meter = tables_extract.metered_client(a.max_calls, profile=generator)
        res = units_build.build_units(a.store, corpus, passes=passes, client=meter)
    except eval_runner.ProfileError as e:
        raise tools.ToolError(str(e)) from e
    except NotImplementedError as e:
        raise tools.ToolError(str(e)) from e
    except (BudgetExceeded, ModelError) as e:   # a stored input rejection never reaches here
        print(stop_status(meter.budget if meter is not None else None, e))
        return 1
    m = units_overlay.load_units_manifest(a.store, res.units_id)
    head = units_overlay.read_units_head(a.store)
    if a.json:
        more = {} if m.curation is None else {"orphans": [vars(o) for o in res.orphans]}
        print(json.dumps({"units_id": res.units_id, "manifest_path": str(res.manifest_path),
                          "head": head, "manifest": m.model_dump(mode="json"), **more}, indent=2,
                         ensure_ascii=False))
        return 0
    print(res.units_id)
    print(f"candidate units of {m.corpus} for snapshot {m.snapshot[:12]}: {len(m.units)} "
          f"type(s), {sum(f.units for f in m.units)} unit(s), "
          f"{sum(f.rejected for f in m.units)} rejected; tables "
          f"{m.tables_id[:12] if m.tables_id else 'none'}; HEAD "
          f"{'is this build' if head == res.units_id else head[:12] if head else 'none'}")
    if m.curation is not None:
        print(f"decision set {m.curation.id[:12]} applied to the uncurated build "
              f"{m.curation.base[:12]}; {len(res.orphans)} proposal(s) could not be applied")
        for o in res.orphans:
            cli_curation.print_text(f"  {o.pid[:12]}  {o.reason}")
    _print_units(m)
    if head != res.units_id:
        print(f"  not current until promoted: adr units gate --store {a.store} --candidate "
              f"{res.units_id} --max-flips 0")
    return 0


def _compile_usage(message: str) -> None:
    """An argparse-style usage error of `adr units compile` (exit 2)."""
    print(f"adr units compile: error: {message}", file=sys.stderr)
    raise SystemExit(2)


def _units_compile(a: argparse.Namespace) -> int:
    """`adr units compile --procedures|--rules`: --list (rules only) calls nothing and needs
    neither --generator nor --max-calls (preflight N6); every other run needs both."""
    if not a.rules and (a.list or a.facts):
        _compile_usage("--list and --facts go with --rules")
    if not (a.rules and a.list):
        missing = [f for f, v in (("--generator", a.generator), ("--max-calls", a.max_calls))
                   if v is None]
        if missing:
            _compile_usage(f"the following arguments are required: {', '.join(missing)}")
    return _units_compile_rules(a) if a.rules else _units_compile_procedures(a)


def _units_compile_rules(a: argparse.Namespace) -> int:
    """`adr units compile --rules`: the rule enrichment of the binding sections of one gov
    store under --max-calls, then the binding compiler on it (no call) and, with --facts, E2
    against both Phase 3 passes. --list prints the sections and calls nothing. The cap or a
    model failure other than a stored input rejection stops it with exit 1 and nothing
    written; otherwise it writes the enrichment file and `rules-pass-report.json`, and a
    served model other than the profile's fails the run (exit 1) after writing them."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded, stop_status
    from adr_store.bindings import compile as bindings_compile
    from adr_store.bindings import enrich

    if len(a.store) != 1:
        raise _UsageError("--rules takes one --store (the gov store with tables/HEAD)")
    store = Store.open(a.store[0])
    tables_id = tables_overlay.read_head(store.path)
    if tables_id is None:
        raise tools.ToolError(f"{store.path}: no tables/HEAD; the rules pass draws its pool "
                              f"from the Phase 3 first-pass table")
    pool = enrich.pools(store, tables_id)
    groups = ("subpart_a", "closed_window", "notice")
    sections = [(g, s) for g in groups for s in pool[g]]
    print(f"{len(sections)} binding section(s): {len(pool['subpart_a'])} subpart A, "
          f"{len(pool['closed_window'])} closed window, {len(pool['notice'])} notice")
    if a.list:
        for g, s in sections:
            print(f"{g} {s}")
        return 0
    facts = tables_extract.load_facts(store.path, a.facts) if a.facts else None
    if a.limit is not None:
        print(f"canary: the first {a.limit} section(s)")
    try:
        meter = tables_extract.metered_client(a.max_calls, profile=a.generator)
    except eval_runner.ProfileError as e:
        raise tools.ToolError(str(e)) from e
    workers = a.concurrency or eval_runner.load_config().get("concurrency", 1)
    try:
        items, report = enrich.enrich_all(store, meter, limit=a.limit, workers=workers)
    except (BudgetExceeded, ModelError) as e:   # a stored input rejection never reaches here
        print(stop_status(meter.budget, e))
        return 1
    enrichment_id, path = enrich.write_enrichment(store.path, store.snapshot_id, items)
    _, cards = enrich.section_cards(store)
    bindings, compiled = bindings_compile.compile_bindings(items, cards)
    e2 = None
    if facts is not None:
        rows = tables_overlay.load_rows(store.path, tables_overlay.load_manifest(
            store.path, tables_id), "drawbridge_bridges")
        e2 = enrich.e2_agreement(items, rows, facts)
    other = [m for m in report["served_models"] if m != meter.model]
    run = {"generator": a.generator, "adapter": meter.name, "model": meter.model,
           "max_calls": a.max_calls, "budget_units": meter.budget.calls,
           "served_model_mismatch": bool(other), "store": str(store.path),
           "enrichment_id": enrichment_id, "facts_id": a.facts, "compile": compiled, "e2": e2}
    out = Path(store.path) / units_overlay.UNITS_DIR / store.snapshot_id / "rules-pass-report.json"
    write_atomic(out, (json.dumps({**report, **run}, indent=2, sort_keys=True,
                                  ensure_ascii=False) + "\n").encode("utf-8"))
    d = compiled["draws"]
    print(f"enrichment {enrichment_id}: {len(items)} section(s) in {path}")
    print(f"bindings: {len(bindings)} from {d['compiled']} of {d['total']} draw(s); "
          f"{d['failed']} draw(s) listed with no bindings; "
          f"{len(compiled['sentence_qualifiers'])} draw(s) flagged for sentence qualifiers")
    if e2 is not None:
        for p in ("first", "second"):
            shares = {c: e2[p][c]["share"] for c in ("notice_hours", "opens_on_signal",
                                                     "closed_windows")}
            print(f"E2 against the {p} pass: " + ", ".join(
                f"{c} {'n/a' if v is None else f'{v:.3f}'}" for c, v in shares.items()))
    print(f"report {out}")
    calls = report["calls"]
    served = ", ".join(report["served_models"]) or "none reported"
    head = (f"served model mismatch: {', '.join(other)} != {meter.model}" if other
            else "rules pass complete")
    print(f"status: {head}; {calls['made']} model call(s) made, {calls['cached']} cached, "
          f"{calls['failed']} failed; {meter.budget.calls} budget unit(s) of {a.max_calls} "
          f"used; served {served}")
    return 1 if other else 0


def _units_compile_procedures(a: argparse.Namespace) -> int:
    """`adr units compile --procedures`: the procedure pass over the procedures of every
    --store, under --max-calls (every transport attempt counts). A model failure other than a
    stored input rejection, or the cap, stops it with exit 1 and nothing written; the replies
    made are cached, so a rerun resumes."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded, stop_status
    from adr_store.units.grounding import load_pass_config

    stores = [Store.open(path) for path in a.store]
    units = [procedure_pass.store_procedures(s) for s in stores]
    for s, us in zip(stores, units, strict=True):
        irm = sum(u.canonical_ref.startswith("IRM ") for u in us)
        print(f"{s.path}: {len(us)} procedure(s): {irm} IRM, {len(us) - irm} bench")
    if a.limit is not None:
        print(f"canary: the first {a.limit} procedure(s)")
    try:
        meter = tables_extract.metered_client(a.max_calls, profile=a.generator)
    except eval_runner.ProfileError as e:
        raise tools.ToolError(str(e)) from e
    cfg = load_pass_config("procedure")
    workers = a.concurrency or eval_runner.load_config().get("concurrency", 1)
    try:
        _, report = procedure_pass.compile_procedures(stores, meter, cfg, limit=a.limit,
                                                      workers=workers, units=units)
    except (BudgetExceeded, ModelError) as e:   # a stored input rejection never reaches here
        print(stop_status(meter.budget, e))
        return 1
    run = {"generator": a.generator, "adapter": meter.name, "model": meter.model,
           "max_calls": a.max_calls, "budget_units": meter.budget.calls,
           "run_calls": report["calls"], "run_served_models": report["served_models"],
           "served_model_mismatch": any(m != meter.model for m in report["served_models"])}
    common = {k: v for k, v in report.items()
              if k not in ("stores", "calls", "served_models")}
    for s in stores:
        out = Path(s.path) / units_overlay.UNITS_DIR / s.snapshot_id / \
            "procedure-pass-report.json"
        write_atomic(out, (json.dumps({**common, **run, "store": str(s.path),
                                       **report["stores"][str(s.path)]}, indent=2,
                                      sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
        print(f"report {out}")
    calls = report["calls"]
    served = ", ".join(report["served_models"]) or "none reported"
    # the run checks the served model equals the profile's (global constraint): a mismatch
    # keeps the report and the cached replies but fails the run
    other = [m for m in report["served_models"] if m != meter.model]
    head = (f"served model mismatch: {', '.join(other)} != {meter.model}" if other
            else "procedure pass complete")
    print(f"status: {head}; {calls['made']} model call(s) made, "
          f"{calls['cached']} cached, {calls['failed']} failed; {meter.budget.calls} budget "
          f"unit(s) of {a.max_calls} used; served {served}")
    return 1 if other else 0


def _units_show(a: argparse.Namespace) -> int:
    head = units_overlay.read_units_head(a.store)
    units_id = a.units or head
    if units_id is None:
        raise tools.ToolError(f"{a.store}: no current units (units/HEAD); run `adr units "
                              f"build` and `adr units gate`, or give --units ID")
    m = units_overlay.load_units_manifest(a.store, units_id)
    reports = units_build.unit_reports(a.store, units_id)
    if a.json:
        print(json.dumps({"units_id": units_id, "head": head,
                          "manifest": m.model_dump(mode="json"), "reports": reports},
                         indent=2, ensure_ascii=False))
        return 0
    state = "HEAD" if units_id == head else "not HEAD"
    print(f"units {units_id[:12]} ({state}) of {m.corpus} for snapshot {m.snapshot[:12]}; "
          f"tables {m.tables_id[:12] if m.tables_id else 'none'}; applicability overlay "
          f"{m.applicability[:12] if m.applicability else 'none'}; model passes "
          f"{', '.join(m.passes) or 'none'}")
    _print_units(m)
    directory = a.store / units_overlay.UNITS_DIR / m.snapshot
    for f in m.units:
        print(f"  report {f.type}: {(directory / f.file).with_suffix('.report.json')}")
    return 0


def _print_graph_counts(g: graph_overlay.Graph) -> None:
    """Nodes per kind and edges per predicate, each name then its count."""
    kinds = Counter(n.kind for n in g.nodes.values())
    preds = Counter(e.predicate for e in g.edges)
    print(f"  nodes: {len(g.nodes)}")
    for k, n in sorted(kinds.items()):
        print(f"    {k:<20} {n}")
    print(f"  edges: {len(g.edges)} ({len(g.manifest.cross)} cross shard(s))")
    for k, n in sorted(preds.items()):
        print(f"    {k:<20} {n}")


def _graph_build(a: argparse.Namespace) -> int:
    """`adr graph build`: the graph of units/HEAD (and tables/HEAD) by code, written as a
    candidate whose parent is graph/HEAD; graph/HEAD does not move. With `--since GRAPH_ID`,
    built incrementally from that build (`graph.incremental`), which is then its parent.

    With a decision set in force the units are curated, and the parent is the graph of their base
    (`curation/base.json`), which is built first when that is one of other units; the gate records
    it. So no graph has a curated ancestor (Phase 6 spec §8)."""
    from adr_store.graph import incremental

    _settle_move(a.store)
    inputs = graph_build.graph_inputs(a.store)
    head = graph_overlay.read_graph_head(a.store)
    own = graph_build.without_decisions(a.store, head)
    if a.since is not None and (inputs.curation is not None or own != head):
        raise tools.ToolError("--since: the current graph or units are of a decision set, and "
                              "such a graph is always built whole")
    cost, new_base = None, False
    if inputs.curation is not None:
        parent, new_base = _curated_parent(a.store, inputs)
        built = graph_build.build_graph(inputs)
    elif a.since is not None:
        if a.since != head:     # recorded time (P9) and the merge gate compare with HEAD
            raise tools.ToolError(f"--since {a.since[:12]} is not graph/HEAD "
                                  f"({head[:12] if head else 'none'}); an incremental build "
                                  f"starts from the current graph")
        built, cost = incremental.build_incremental(inputs, a.since)
        parent = a.since
    else:
        built, parent = graph_build.build_graph(inputs), own
    graph_id, m = graph_overlay.write_graph(a.store, built, parent)
    if a.json:
        out = {"graph_id": graph_id, "head": head, "manifest": m.model_dump(mode="json")}
        if cost is not None:
            out["update"] = {"rows_recomputed": cost.rows_recomputed,
                             "rows_total": cost.rows_total, "ratio": cost.ratio,
                             "shards_rebuilt": list(cost.shards_rebuilt),
                             "cross_rebuilt": list(cost.cross_rebuilt),
                             "docs_processed": len(cost.docs_processed),
                             "pages_total": cost.pages_total,
                             "pages_changed": list(cost.pages_changed),
                             "seconds": round(cost.seconds, 3)}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    print(graph_id)
    print(f"candidate graph of {m.corpus} for snapshot {m.snapshot[:12]} (units "
          f"{m.units_id[:12] if m.units_id else 'none'}, tables "
          f"{m.tables_id[:12] if m.tables_id else 'none'}): build {m.seq}, parent "
          f"{parent[:12] if parent else 'none'}; {m.counts['shards']} shard(s); graph/HEAD "
          f"{'is this build' if head == graph_id else head[:12] if head else 'none'} "
          f"(a build never moves it)")
    if m.curation is not None:
        print(f"  with decision set {m.curation.id[:12]}; the parent is the graph without "
              f"decisions{', built now, since there was none of these units' if new_base else ''}")
    if cost is not None:
        print(f"  incremental since {a.since[:12]}: {len(cost.shards_rebuilt)} shard(s) and "
              f"{len(cost.cross_rebuilt)} cross shard(s) rebuilt, {len(cost.docs_processed)} "
              f"document(s) processed; rows recomputed {cost.rows_recomputed} of "
              f"{cost.rows_total} shard rows ({100 * cost.ratio:.2f}%) in {cost.seconds:.1f} s; "
              f"pages recomputed globally {cost.pages_total}, {len(cost.pages_changed)} "
              f"changed")
    _print_graph_counts(graph_overlay.load_graph(a.store, graph_id))
    return 0


def _curated_parent(store: Path, inputs) -> tuple[str, bool]:
    """The graph that the one of the curated units `inputs` is a child of, and whether it is new."""
    from adr_store.curation.state import serving_base

    ids, base = serving_base(store, Store.open(store).snapshot_id)
    if ids.curation != inputs.curation:
        raise tools.ToolError(f"units/HEAD is of decision set {inputs.curation[:12]}, which is not "
                              f"the one in force: run `adr curate apply`")
    units = units_overlay.load_units_manifest(store, inputs.units_id).curation.base
    return graph_build.base_graph(store, units, base.graph)


GRAPH_GOLD = ("gov-graph", "research-graph")


def _graph_gold(name: str, corpus: str) -> list:
    """The items of golden set `name`: `gov-graph` or `research-graph` (its committed or local
    `items.jsonl`, `golden.graph.graph_dir`), else a path (a directory with items.jsonl, or
    the file)."""
    from adr_eval.golden import graph as graph_golden

    if name in GRAPH_GOLD:
        path = graph_golden.graph_dir(name.removesuffix("-graph")) / "items.jsonl"
    else:
        path = _gold_path(Path(name))
    try:
        items = graph_golden.load_items(path)
    except (OSError, ValueError) as e:
        raise tools.ToolError(f"cannot read the gold set {path}: {_one_line(e)}") from e
    if bad := sorted({i.corpus for i in items} - {corpus}):
        raise tools.ToolError(f"the gold set {path} holds {', '.join(bad)} items; the "
                              f"candidate is a graph of {corpus}")
    return items


def apply_gold(store: Path, corpus: str | None, units: list[Path], graph: list[str],
               golden: Path | None, as_of: date) -> dict:
    """The gold arguments of `curation.apply.apply_set`, from the options of `adr curate apply`."""
    from adr_eval import phase4, phase6
    from adr_eval.runner import RunError
    from adr_store.graph.gate import GraphCase

    try:
        unit_cases = [c for d in units for c in phase4.gold_cases(d)]
    except (RunError, ValueError) as e:
        raise tools.ToolError(str(e)) from e
    return {"unit_cases": unit_cases, "unit_hit": phase4.gate_hit,
            "graph_cases": [GraphCase(i.item_id, i) for n in graph for i in _graph_gold(n, corpus)],
            "retrieval": None if golden is None else phase6.retrieval_lost(store, golden, as_of)}


def _graph_promote(a: argparse.Namespace) -> int:
    """`adr graph promote`: the graph merge gate (`graph.gate.graph_gate`) on the dev items of
    `--gold` sets or of `--draws` (`golden.graph.draw_items` of the store's corpus, unphrased,
    so the graph can be promoted before its golden set is phrased); without either only a
    first promotion (no graph/HEAD), the HEAD itself or a corpus with no graph golden set
    (bench: build checks only) can pass. Counts are printed, and the
    ids of the flips."""
    from adr_eval.golden import graph as graph_golden
    from adr_store.graph.gate import GraphCase, graph_gate

    _settle_move(a.store)
    corpus = graph_overlay.load_graph_manifest(a.store, a.candidate).corpus
    items = []
    if a.draws:
        try:
            items = graph_golden.draw_items(corpus, Store.open(a.store))
        except (ValueError, graph_golden.GraphGoldenError) as e:
            raise tools.ToolError(f"cannot draw graph items of {corpus}: {_one_line(e)}") from e
    for name in a.gold or ():
        items += _graph_gold(name, corpus)
    cases = [GraphCase(i.item_id, i) for i in items]
    n = sum(1 for i in items if i.split == "dev")
    try:
        r = graph_gate(a.store, a.candidate, cases, a.max_flips)
    except ValueError as e:
        raise tools.ToolError(str(e)) from e
    if a.json:
        print(json.dumps(dataclasses.asdict(r), indent=2, ensure_ascii=False))
        return 0 if r.promoted else EXIT_CONFORMANCE
    was = r.head_before[:12] if r.head_before else "none"
    if r.promoted and r.head_before == a.candidate:
        print(f"already HEAD: {a.candidate[:12]} is graph/HEAD; nothing to do")
    elif r.promoted and r.note:
        print(f"promoted: {a.candidate[:12]} is graph/HEAD (was {was}); {r.note}")
    elif r.promoted and r.head_before is None:
        print(f"promoted: {a.candidate[:12]} is graph/HEAD (was none); first promotion, no "
              f"comparison")
    else:
        verdict = (f"promoted: {a.candidate[:12]} is graph/HEAD (was {was})" if r.promoted
                   else f"refused: graph/HEAD stays {was}")
        print(f"{verdict}; {len(r.flips)} flip(s) of {n} dev case(s) (at most {a.max_flips}), "
              f"{len(r.gains)} gain(s)")
        if r.flips:
            print(f"  flips: {', '.join(r.flips)}")
    _print_new_base(r)
    return 0 if r.promoted else EXIT_CONFORMANCE


# a loss in a new base stays when the decisions that hide it are withdrawn, so no gate lets it by
_ACCEPT_LOSS = ("to accept this loss, withdraw the decisions first (adr curate withdraw, adr "
                "curate apply), promote, then propose and approve them again")
_NEW_BASE_HELP = ("; with curation decisions in force, a loss in the new base of the candidate "
                  f"(its build without them) refuses whatever --max-flips says: {_ACCEPT_LOSS}")


def _print_new_base(r) -> None:
    """The line of a gate on the base that a build with decisions brings, if it brings one."""
    b = getattr(r, "new_base", None)
    if b is None:
        return
    line = f"  base: {b.id[:12]} for {b.current[:12] if b.current else 'none'}, the base in force; "
    if b.note is not None:
        print(f"{line}it was not compared: {' '.join(b.note.split())}")
    else:
        print(f"{line}{len(b.flips)} flip(s) of {b.n} case(s) (none is allowed)"
              + (f": {', '.join(b.flips)}" if b.flips else ""))
        if b.flips:
            print(f"  {_ACCEPT_LOSS}")


def _graph_stats(a: argparse.Namespace) -> int:
    """`adr graph stats`: counts per node kind and edge predicate of a graph build."""
    head = graph_overlay.read_graph_head(a.store)
    graph_id = a.graph or head
    if graph_id is None:
        raise tools.ToolError(f"{a.store}: no current graph (graph/HEAD); give --graph ID "
                              f"(the id `adr graph build` printed)")
    g = graph_overlay.load_graph(a.store, graph_id)
    if a.json:
        print(json.dumps({"graph_id": graph_id, "head": head,
                          "nodes": dict(sorted(Counter(n.kind for n in g.nodes.values())
                                               .items())),
                          "edges": dict(sorted(Counter(e.predicate for e in g.edges)
                                               .items())),
                          "manifest": g.manifest.model_dump(mode="json")},
                         indent=2, ensure_ascii=False))
        return 0
    m = g.manifest
    print(f"graph {graph_id[:12]} ({'HEAD' if graph_id == head else 'not HEAD'}) of "
          f"{m.corpus} for snapshot {m.snapshot[:12]}: build {m.seq}, units "
          f"{m.units_id[:12] if m.units_id else 'none'}, tables "
          f"{m.tables_id[:12] if m.tables_id else 'none'}, code {m.code_version}")
    _print_graph_counts(g)
    return 0


def _graph_head(res, what: str) -> None:
    f = res.applicability_filters
    shown = f"as_of {f['as_of']}" if f["as_of"] else \
        "include_superseded" if f["include_superseded"] else "default"
    print(f"snapshot {res.snapshot[:12]}  graph {res.graph[:12]} (build {res.known_at})  "
          f"filters {shown}  {what}")


def _graph_kw(a: argparse.Namespace) -> dict:
    return {"as_of": a.as_of, "include_superseded": a.include_superseded,
            "known_at": a.known_at}


def _graph_node_line(n) -> str:
    docs = sorted({e["doc_id"][:12] for e in n.evidence})
    return f"{n.node_id}  [{n.kind}]  {_cut(' | '.join(n.labels), 80)}" + (
        f"  docs {', '.join(docs)}" if docs else "")


def _graph_edge_line(e) -> str:
    when = f"valid {e.valid_from or '-'}..{e.valid_to or '-'}  recorded {e.recorded_from}.." + (
        str(e.recorded_to) if e.recorded_to is not None else "")
    return f"{e.predicate:<18} {e.src} -> {e.dst}  {when}"


def _graph_find(a: argparse.Namespace) -> int:
    """`adr graph find`: the graph_find tool."""
    res = _unit_tools(a).graph_find(a.text, a.kinds, **_graph_kw(a))
    if a.json:
        _print_json(res)
        return 0
    _graph_head(res, f"{len(res.nodes)} node(s){' (truncated)' if res.truncated else ''}")
    for n, m in zip(res.nodes, res.match, strict=True):
        print(f"  {m:<6} {_graph_node_line(n)}")
    return 0


def _graph_neighbors(a: argparse.Namespace) -> int:
    """`adr graph neighbors`: the graph_neighbors tool (one page)."""
    res = _unit_tools(a).graph_neighbors(a.node, a.predicates, direction=a.direction,
                                         history=a.history, cursor=a.cursor, **_graph_kw(a))
    if a.json:
        _print_json(res)
        return 0
    _graph_head(res, f"{len(res.edges)} edge(s) {res.direction}")
    print(f"  {_graph_node_line(res.node)}")
    for e in res.edges:
        print(f"    {_graph_edge_line(e)}")
    if res.next_cursor is not None:
        print(f"  next cursor: {res.next_cursor}")
    return 0


def _graph_paths(a: argparse.Namespace) -> int:
    """`adr graph paths`: the graph_paths tool (one page)."""
    res = _unit_tools(a).graph_paths(a.start, a.predicates, end=a.end, max_hops=a.max_hops,
                                     cursor=a.cursor, **_graph_kw(a))
    if a.json:
        _print_json(res)
        return 0
    _graph_head(res, f"{len(res.paths)} path(s)")
    for p in res.paths:
        print("  " + " -> ".join(p["nodes"]) + "  (" + ", ".join(
            e["predicate"] for e in p["edges"]) + ")")
    if res.next_cursor is not None:
        print(f"  next cursor: {res.next_cursor}")
    return 0


def _tree_kw(a: argparse.Namespace) -> dict:
    return {"as_of": a.as_of, "include_superseded": a.include_superseded}


def _graph_export_tree(a: argparse.Namespace) -> int:
    """`adr graph export-tree`: one view's navigation tree written as files (P13), the bytes
    `browse` serves that caller."""
    from adr_store.graph import tree

    tv = _unit_tools(a).tree_view(**_tree_kw(a))
    try:
        n = tree.export_tree(tv.view, tv.facets, a.out, store_path=tv.store_path)
    except ValueError as e:
        raise tools.ToolError(str(e)) from e
    print(f"{n} file(s) of the tree of {a.as_user or 'every document (no ACL)'} written to "
          f"{a.out} (graph {tv.graph[:12]}, snapshot {tv.snapshot[:12]})")
    return 0


def _lint_callers(a: argparse.Namespace) -> list[tuple[str | None, int]]:
    """(caller, users sharing its view) to lint: the `--as` users, else one user of each
    distinct view of the ACL directory, else no caller (no ACL state)."""
    if a.as_users:
        return [(u, 1) for u in a.as_users]
    if not (Path(a.store) / "acl" / "HEAD").is_file():
        return [(None, 0)]
    from adr_eval.probes.equivalence import views

    return [(v.caller, len(v.users)) for v in views(acl.read_head(a.store)[1])]


def _graph_lint(a: argparse.Namespace) -> int:
    """`adr graph lint` (N1): the navigation tree of each view checked by `graph.tree.lint`;
    exit 1 when any check fails."""
    from adr_store.graph import tree

    rows = []
    for caller, users in _lint_callers(a):
        t = tools.Tools(a.store) if caller is None else tools.Tools(a.store, acl=True,
                                                                    caller=caller)
        tv = t.tree_view(**_tree_kw(a))
        rows.append({"caller": caller, "users": users, "graph": tv.graph,
                     **tree.lint(tv.view, tv.facets, tv.hidden_titles,
                                 store_path=tv.store_path)})
    ok = all(r["ok"] for r in rows)
    if a.json:
        print(json.dumps({"ok": ok, "views": rows}, indent=2))
        return 0 if ok else 1
    for r in rows:
        print(f"{r['caller'] or '(no ACL)'}: {r['documents']} document(s), {r['directories']} "
              f"directories, {r['pages']} index page(s) (largest {r['max_page_bytes']:,} B, "
              f"{r['oversized']} over {tree.INDEX_LIMIT:,}), deepest document at level "
              f"{r['max_level']} ({r['unreachable']} unreachable, {r['too_deep']} too deep), "
              f"{r['links']} link(s) ({r['broken_links']} broken), {r['hidden_titles']} hidden "
              f"title(s): {'pass' if r['ok'] else 'FAIL'}")
    print(f"lint: {'pass' if ok else 'FAIL'} ({len(rows)} view(s))")
    return 0 if ok else 1


def _graph_facets(a: argparse.Namespace) -> int:
    """`adr graph facets` (F1): each candidate facet's coherence at the root of the caller's
    tree, passing or not, with the tests it fails."""
    tv = _unit_tools(a).tree_view(**_tree_kw(a))
    rows = [c.to_dict() for c in tv.facets]
    if a.json:
        print(json.dumps({"graph": tv.graph, "caller": a.as_user, "facets": rows}, indent=2))
        return 0
    print(f"facets of the tree of {a.as_user or 'every document (no ACL)'} (graph "
          f"{tv.graph[:12]}): non-null >= 0.90, 2-50 values, top share <= 0.80, exclusive "
          f"or multi-valued")
    for r in rows:
        verdict = "pass" if r["ok"] else "fail: " + ", ".join(r["failed"])
        print(f"  {r['facet']:<14} non-null {r['non_null']:.3f}  values {r['n_values']:>3}  "
              f"top share {r['top_share']:.3f}  {'exclusive' if r['exclusive'] else 'multi'}"
              f"{' (declared multi)' if r['multi'] else ''}  {verdict}")
    return 0


def _units_gate(a: argparse.Namespace) -> int:
    """`adr units gate`: with `--gold DIR` (unit golden sets), gov-rules items are rule cases
    and procedure items procedure cases (`adr_eval.phase4.gold_cases`), each hit as
    `user:auditor` on the build (`phase4.gate_hit`: every gold provision within the 2,000-token
    budget of `p4-units`, or the gold section among the first five); without one only a first
    promotion (no units/HEAD) can pass."""
    _settle_move(a.store)
    units_overlay.load_units_manifest(a.store, a.candidate)
    if a.gold:
        from adr_eval import phase4
        from adr_eval.runner import RunError

        try:
            cases = [c for d in a.gold for c in phase4.gold_cases(d)]
        except (RunError, ValueError) as e:
            raise tools.ToolError(str(e)) from e
        hit = phase4.gate_hit
    else:
        cases = []

        def hit(store_path, units_id, case):
            raise AssertionError("no gold case to evaluate")

    try:
        r = units_gate_mod.units_gate(a.store, a.candidate, cases, a.max_flips, hit=hit)
    except ValueError as e:
        raise tools.ToolError(str(e)) from e
    if a.json:
        print(json.dumps(dataclasses.asdict(r), indent=2, ensure_ascii=False))
    else:
        was = r.current[:12] if r.current else "none"
        verdict = (f"promoted: {r.candidate[:12]} is HEAD (was {was})" if r.promoted else
                   f"refused: HEAD stays {was}")
        print(f"{verdict}; {len(r.flips)} flip(s) of {r.n} case(s) (at most {a.max_flips}), "
              f"{len(r.gains)} gain(s)")
        if r.flips:
            print(f"  flips: {', '.join(r.flips)}")
        _print_new_base(r)
    return 0 if r.promoted else EXIT_CONFORMANCE


def _bindings_build(a: argparse.Namespace) -> int:
    """`adr bindings build`: the candidate bindings of a gov store (preflight C5, C6). It needs
    the `[analysis]` extra (z3), checked first. The enrichment is read under --max-calls
    (0: the cache only); the cap or a model failure other than a stored input rejection stops
    it with exit 1 and nothing written. It writes the candidates and their report, prints the
    candidates id and the B1 and B2 totals; a served model other than the profile's fails the
    run (exit 1) after writing them."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded, stop_status
    from adr_store.bindings import build as bb
    from adr_store.bindings import manifest as bm

    bb.analysis_module()          # "install the analysis extra" before any work
    store = Store.open(a.store)
    units_id = a.units or units_overlay.read_units_head(store.path)
    if units_id is None:
        raise tools.ToolError(f"{store.path}: no units/HEAD; give --units ID (the units build "
                              f"whose rule cards the bindings cite)")
    try:
        meter = tables_extract.metered_client(a.max_calls, profile=a.generator)
    except eval_runner.ProfileError as e:
        raise tools.ToolError(str(e)) from e
    try:
        c = bb.build_candidates(store, meter, units_id=units_id, facts_id=a.facts)
    except (BudgetExceeded, ModelError) as e:   # a stored input rejection never reaches here
        print(stop_status(meter.budget, e))
        return 1
    other = [m for m in c.served_models if m != meter.model]
    report = {**c.report, "generator": a.generator, "adapter": meter.name,
              "model": meter.model, "max_calls": a.max_calls,
              "budget_units": meter.budget.calls, "served_model_mismatch": bool(other)}
    cid, path = bm.write_candidates(store.path, store.snapshot_id, units_id, c.tables_id,
                                    c.bindings, facts_id=a.facts,
                                    enrichment_id=c.enrichment_id,
                                    agreement_pairs=c.agreement_pairs, report=report,
                                    known_draws=c.known_draws)
    b1, b2, st = c.report["b1"], c.report["b2"], c.report["statuses"]
    print(f"candidates {cid}")
    print(f"{len(c.bindings)} binding(s) of {b1['draws']} draw(s): {st['analysed']} analysed, "
          f"{st['rejected']} rejected; units {units_id[:12]}, enrichment "
          f"{c.enrichment_id[:12]}, facts {a.facts[:12]}")
    print(f"B1: {b1['bindings_passed']} of {b1['bindings']} binding(s) passed their tests, "
          f"{b1['draws_rejected_by_tests']} of {b1['draws']} draw(s) rejected whole; grid "
          f"equal on {b1['grid_equal']} of {b1['agreement_draws']} agreement-set draw(s)")
    print(f"B2: {b2['conflicts']} conflict(s), {b2['vacuous']} vacuous binding(s) over "
          f"{b2['draws_analysed']} analysed draw(s); {b2['redundant']} redundant, "
          f"{b2['draws_with_gaps']} draw(s) with gaps")
    print(f"report {path.with_suffix('.report.json')}")
    print(f"  review: adr units review --store {store.path} --candidates {cid} --generator "
          f"claude_code_opus --max-calls N")
    calls = c.report["calls"]
    served = ", ".join(c.served_models) or "none reported"
    head = (f"served model mismatch: {', '.join(other)} != {meter.model}" if other
            else "bindings build complete")
    print(f"status: {head}; {calls['made']} model call(s) made, {calls['cached']} cached, "
          f"{calls['failed']} failed; {meter.budget.calls} budget unit(s) of {a.max_calls} "
          f"used; served {served}")
    return 1 if other else 0


def _units_review(a: argparse.Namespace) -> int:
    """`adr units review`: one review call per section with analysed candidate bindings
    (builder note 16) under --max-calls (every transport attempt counts); approved, tested and
    analysed bindings become signed_off, whole draws only (P48). The cap or a model failure
    other than a stored input rejection stops it with exit 1 and nothing written; otherwise it
    writes the signed-off set with its manifest and the review report, prints the bindings id
    `adr bindings promote` takes (N16), and a served model other than the profile's fails the
    run (exit 1) after writing them. Only the `claude_code_opus` profile is taken (exit 2
    before any call otherwise), since the records are labelled `model-review:claude_code_opus`.
    Beside the report it writes a local per-binding verdicts file (never committed)."""
    from adr_eval.llm import ModelError
    from adr_eval.pipeline import BudgetExceeded, stop_status
    from adr_store.bindings import manifest as bm
    from adr_store.bindings import review as br

    if a.generator != br.REVIEW_PROFILE:   # the record says model-review:claude_code_opus (I2)
        raise _UsageError(f"--generator {a.generator}: the binding review runs only under "
                          f"the {br.REVIEW_PROFILE} profile (its records are labelled "
                          f"{br.VERIFIER})")
    store = Store.open(a.store)
    m, cands = bm.load_candidates(store.path, a.candidates)
    cards = units_overlay.load_units(store.path, units_overlay.load_units_manifest(
        store.path, m.units_id), "rule_card")
    sections = br.review_sections(cands)
    print(f"{len(cands)} candidate binding(s); {len(sections)} section(s) with analysed "
          f"bindings to review")
    if a.limit is not None:
        print(f"canary: the first {a.limit} section(s)")
    try:
        meter = tables_extract.metered_client(a.max_calls, profile=a.generator)
    except eval_runner.ProfileError as e:
        raise tools.ToolError(str(e)) from e
    try:
        out, report = br.review_all(store, cands, meter, limit=a.limit, cards=cards)
    except (BudgetExceeded, ModelError) as e:   # a stored input rejection never reaches here
        print(stop_status(meter.budget, e))
        return 1
    bindings_id, path = bm.write_bindings(store.path, m.snapshot, m.units_id, m.tables_id, out,
                                          facts_id=m.facts_id, enrichment_id=m.enrichment_id,
                                          agreement_pairs=m.agreement_pairs,
                                          candidate_draws=m.draws,
                                          known_draws=m.known_draws)
    written = bm.load_bindings(store.path, bindings_id)[0]
    other = [x for x in report["served_models"] if x != meter.model]
    full = {**report, "generator": a.generator, "adapter": meter.name, "model": meter.model,
            "max_calls": a.max_calls, "budget_units": meter.budget.calls,
            "served_model_mismatch": bool(other), "candidates_id": a.candidates,
            "bindings_id": bindings_id, "store": str(store.path)}
    out_path = path.parent / f"review-{bindings_id[:16]}.report.json"
    verdicts_path = path.parent / f"review-{bindings_id[:16]}.verdicts.jsonl"   # local only
    write_atomic(verdicts_path, b"".join(
        (json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        for r in br.verdict_records(out)))
    full["verdicts_file"] = verdicts_path.name
    write_atomic(out_path, (json.dumps(full, indent=2, sort_keys=True, ensure_ascii=False)
                            + "\n").encode("utf-8"))
    n = report["bindings"]
    print(f"{report['sections_reviewed']} section(s) reviewed: {n['approved']} approved, "
          f"{n['rejected_by_review']} rejected, {n['no_verdict']} without a verdict, "
          f"{n['blocked']} blocked by their draw; {report['flagged']} flagged binding(s)")
    inc, srv, unp = (report["incomplete_draws"], report["served_by_another_model"],
                     report["review_unparseable"])
    print(f"rejected unreviewed: {inc['draws']} incomplete draw(s); {unp['draws']} draw(s) of "
          f"{unp['sections']} unparseable repl(ies); {srv['bindings']} binding(s) of "
          f"{srv['sections']} section(s) served by another model")
    for sec in report["sections"]:
        print(f"  § {sec['section']}: {sec['bindings']} binding(s), {sec['flagged']} flagged, "
              f"{sec['approved']} approved, {sec['rejected']} rejected, "
              f"{sec['no_verdict']} without a verdict ({sec['outcome']})")
    print(f"bindings {bindings_id}")
    print(f"{written.bindings} signed-off binding(s) written; agreement set "
          f"{len(written.agreement_set)} draw(s); {n['rejected']} rejected kept in the "
          f"candidates; {n['not_reviewed']} not reviewed")
    print(f"report {out_path}; verdicts {verdicts_path.name}")
    print(f"  promote: adr bindings promote --store {store.path} --bindings {bindings_id}")
    calls = report["calls"]
    served = ", ".join(report["served_models"]) or "none reported"
    head = (f"served model mismatch: {', '.join(other)} != {meter.model}" if other
            else "review complete")
    print(f"status: {head}; {calls['made']} model call(s) made, {calls['cached']} cached, "
          f"{calls['failed']} failed; {meter.budget.calls} budget unit(s) of {a.max_calls} "
          f"used; served {served}")
    return 1 if other else 0


def _bindings_promote(a: argparse.Namespace) -> int:
    from adr_store.bindings import manifest as bm

    bm.promote_bindings(a.store, a.bindings)
    print(f"bindings/HEAD -> {a.bindings}")
    return 0


def _bindings_show(a: argparse.Namespace) -> int:
    from collections import Counter

    from adr_store.bindings import manifest as bm

    head = bm.read_bindings_head(a.store)
    bindings_id = a.bindings or head
    if bindings_id is None:
        raise tools.ToolError(f"{a.store}: no current bindings (bindings/HEAD); run `adr "
                              f"units review` and `adr bindings promote`, or give --bindings ID")
    m, bs = bm.load_bindings(a.store, bindings_id)
    if a.json:
        print(json.dumps({"bindings_id": bindings_id, "head": head,
                          "manifest": m.model_dump(mode="json")}, indent=2,
                         ensure_ascii=False))
        return 0
    state = "HEAD" if bindings_id == head else "not HEAD"
    print(f"bindings {bindings_id[:12]} ({state}) for snapshot {m.snapshot[:12]}: "
          f"{m.bindings} signed-off binding(s), {m.language}; units {m.units_id[:12]}, tables "
          f"{m.tables_id[:12]}, facts {(m.facts_id or 'none')[:12]}, enrichment "
          f"{(m.enrichment_id or 'none')[:12]}")
    effects = Counter(b.effect for b in bs)
    draws = {(b.target["selector"]["section"], b.target["selector"]["draw"]) for b in bs}
    print(f"  {len(draws)} draw(s); {effects['forbid']} forbid, {effects['basis']} basis; "
          f"agreement set {len(m.agreement_set)} draw(s)")
    return 0


def _gate_serve(a: argparse.Namespace) -> int:
    return gate_server.serve(a.store, a.bindings, a.units, a.log, a.socket, a.key_fd,
                             models=a.models, deadline=a.deadline,
                             max_connections=a.max_connections, process_ends=True)


def _gate_log_file(path: Path) -> Path:
    from adr_store.gate import log as gate_log

    return path / gate_log.LOG_NAME if path.is_dir() else path


def _gate_verify(a: argparse.Namespace) -> int:
    """`adr gate verify --log DIR`: exit 1 when the chain or G1 fails."""
    from adr_store.gate import log as gate_log

    ok, n, bad = gate_log.verify_chain(_gate_log_file(a.log), a.lines)
    print(f"{n} line(s); " + ("the chain verifies and every line carries a rule id and "
                              "version" if ok else f"FAILS at {bad}"))
    return 0 if ok else 1


def _gate_replay(a: argparse.Namespace) -> int:
    """`adr gate replay --store S --log DIR`: exit 1 when a line replays differently (G3)."""
    from adr_store.gate import log as gate_log

    path = _gate_log_file(a.log)
    n = len(gate_log.read_lines(path))
    mism = gate_log.replay(path, a.store)
    print(f"{n} line(s) replayed; {n - len(mism)} identical, {len(mism)} differ")
    for m in mism[:20]:
        print(f"  seq {m['seq']}: {', '.join(m['fields'])}")
    return 0 if not mism else 1


def _units_pin(a: argparse.Namespace) -> int:
    """`adr units pin --store S`: pin the tuning file's entry in force for the store's
    units/HEAD, and for the base of curated units, with their dense vectors when its `w` is below 1
    (idempotent; spec P42). For a store whose tuning file changed other than by
    `adr-eval p4-tune`."""
    head = units_overlay.read_units_head(a.store)
    if head is None:
        raise tools.ToolError(f"{a.store}: no units/HEAD to pin a tuning for")
    emb = tools.make_embedding_cache(a.emb_cache if a.emb_cache is not None
                                     else tools.DEFAULT_EMB_CACHE)
    try:
        tid = units_gate_mod.pin_promoted(a.store, head, emb)
    except units_overlay.UnitsError as e:
        raise tools.ToolError(str(e)) from e
    print(f"units {head[:12]}: unit_index {tid[:12]} pinned")
    return 0


def _unit_tools(a: argparse.Namespace) -> tools.Tools:
    """The tools of a unit command: with `--as USER`, as that caller with the ACL layer."""
    if a.as_user is None:
        return tools.Tools(a.store)
    return tools.Tools(a.store, acl=True, caller=a.as_user)


def _unit_head(res, what: str) -> None:
    print(f"snapshot {res.snapshot[:12]}  units {res.units[:12]}  {what}")
    f = res.applicability_filters
    shown = f"as_of {f['as_of']}" if f["as_of"] else \
        "include_superseded" if f["include_superseded"] else "default"
    print(f"  filters {shown}")


def _units_define(a: argparse.Namespace) -> int:
    res = _unit_tools(a).define(a.term, a.context, as_of=a.as_of,
                                include_superseded=a.include_superseded)
    if a.json:
        _print_json(res)
        return 0
    _unit_head(res, f"{len(res.senses)} sense(s) of {res.term!r}")
    for k, x in enumerate(res.senses, 1):
        print(f"{k}. {said_of(x)}{x.term}  [{x.scope['kind']} {x.scope['ref']}]  doc "
              f"{x.doc_id[:12]} [{x.start}:{x.end}]")
        print(f"   {x.definition}")
    if not res.senses:
        print(tools.NO_DEFINITION + (f"; nearest labels: {', '.join(res.nearest)}"
                                     if res.nearest else ""))
    return 0


def _units_rules(a: argparse.Namespace) -> int:
    res = _unit_tools(a).rule_lookup(a.query, rule_id=a.rule_id, part=a.part, as_of=a.as_of,
                                     include_superseded=a.include_superseded,
                                     closure=not a.no_closure, limit=a.limit)
    if a.json:
        _print_json(res)
        return 0
    more = f" (truncated at --limit {a.limit})" if res.truncated else ""
    _unit_head(res, f"{len(res.cards)} rule card(s){more}, {res.excluded_by_filter} "
                    f"document(s) excluded by the filters")
    for c in res.cards:
        print(f"{said_of(c)}{c.rule_id}  {c.modality}  version {c.rule_version}  doc "
              f"{c.doc_id[:12]} [{c.start}:{c.end}]")
        print(f"   {c.text}")
        for e in c.closure:
            print(f"   {e['relation']:<12} {e['ref']}  [{e['start']}:{e['end']}]  "
                  f"{_cut(e['text'], 80)}")
    return 0


def _units_procedures(a: argparse.Namespace) -> int:
    res = _unit_tools(a).procedure_lookup(a.task, id=a.id, view=a.view, as_of=a.as_of,
                                          limit=a.limit)
    if a.json:
        _print_json(res)
        return 0
    if res.catalog is None:
        if said := said_of(res):        # before it: a rendering has no room to say so
            print(f"{said}{res.id}")
        print(res.rendering if isinstance(res.rendering, str) else
              json.dumps(res.rendering, indent=2, ensure_ascii=False), end="")
        if not isinstance(res.rendering, str):
            print()
        return 0
    _unit_head(res, f"{len(res.catalog)} procedure(s)")
    for e in res.catalog:
        print(f"{e['rank']}. {said_of(e)}{e['canonical_ref']}  {e['title']}  ({e['unit_id']})")
        if e["when_to_use"]:
            print(f"   {_cut(e['when_to_use'], 200)}")
    return 0


def _units_search(a: argparse.Namespace) -> int:
    res = _unit_tools(a).unit_search(a.query, a.types, as_of=a.as_of, limit=a.limit)
    if a.json:
        _print_json(res)
        return 0
    _unit_head(res, f"{len(res.hits)} unit(s) of {', '.join(res.types)}")
    for h in res.hits:
        print(f"{h['rank']:>3}. {h['score']:.4f}  {h['type']:<12} {said_of(h)}"
              f"{h['canonical_ref']}  doc {h['doc_id'][:12]} [{h['start']}:{h['end']}]")
        print(f"     {_cut(h['text'], 100)}")
    return 0


def _query_filters(a: argparse.Namespace) -> dict | None:
    if a.query_filters is None:
        return None
    try:
        return json.loads(a.query_filters)
    except ValueError as e:
        raise _UsageError(f"--filters is not JSON: {_one_line(e)}") from e


def _query(a: argparse.Namespace) -> int:
    res = _tools(a).query_table(a.table, _query_filters(a), a.op, fields=a.fields,
                                order=a.order, limit=a.limit, applicability=_filters(a))
    if a.json:
        _print_json(res)
        return 0
    more = " (truncated)" if res.truncated else ""
    print(f"snapshot {res.snapshot[:12]}  tables {res.tables[:12]}  {res.op} on "
          f"{res.table}{more}")
    _print_filters(res, res.excluded_by_filter, res.applicability_filters)
    for why in res.never_matches:
        print(f"  never matches: {why}")
    if res.op == "count":
        print(res.count)
    elif res.op == "list":
        for i in res.ids:
            print(i)
    elif res.op == "count_by":
        for g in res.groups:
            print(f"{g['count']:>8}  {json.dumps(g['value'], ensure_ascii=False)}")
    else:
        for r in res.rows:
            print(f"{r['doc_id'][:12]}  {json.dumps(r['row'], ensure_ascii=False)}")
    return 0


def _sql(a: argparse.Namespace) -> int:
    res = _tools(a).sql(a.statement, applicability=_filters(a))
    if a.json:
        _print_json(res)
        return 0
    more = " (truncated)" if res.truncated else ""
    print(f"snapshot {res.snapshot[:12]}  tables {res.tables[:12]}  {len(res.rows)} "
          f"row(s){more}")
    _print_filters(res, res.excluded_by_filter, res.applicability_filters)
    print("\t".join(res.columns))
    for row in res.rows:
        print("\t".join(json.dumps(v, ensure_ascii=False) for v in row))
    return 0


def _mcp(a: argparse.Namespace) -> int:
    """`adr mcp`: the server of `adr_store.mcp_server` (which imports the `mcp` package only
    when it builds the server, so the rest of `adr` runs without the `[mcp]` extra)."""
    return mcp_server.serve(a.store, a.as_user, a.emb_cache, layers=a.layers,
                            all_layers=a.all_layers)


def _non_negative(s: str) -> int:
    v = int(s)
    if v < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {v}")
    return v


def _positive(s: str) -> int:
    v = int(s)
    if v < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {v}")
    return v


AS_HELP = ("call as this user principal (e.g. user:acme-0) with the ACL enforced: the "
           "caller's view only, and no access at all if the ACL snapshot is missing, stale, "
           "for another content snapshot or does not know the caller (F1-F5). For tests and "
           "simulation only: ")


def _tool_parser(sub, name: str, help: str, fn) -> argparse.ArgumentParser:
    p = sub.add_parser(name, help=help,
                       description=None if name == "index" else f"{help}. {NOT_A_BOUNDARY}")
    where = p.add_mutually_exclusive_group(required=name != "index")
    where.add_argument("--store", type=Path, default=None, help="store directory")
    if name != "index":
        where.add_argument("--corpus", choices=NAMES,
                           help=f"use the store {STORE_ROOT}/<corpus>")
    p.add_argument("--emb-cache", type=Path, default=tools.DEFAULT_EMB_CACHE,
                   help="embedding cache directory (dense indexes only)")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    if name != "index":
        p.add_argument("--as", dest="as_user", default=None, metavar="USER",
                       help=AS_HELP + NOT_A_BOUNDARY)
    p.set_defaults(fn=fn)
    return p


def _filter_flags(p: argparse.ArgumentParser) -> None:
    f = p.add_argument_group("applicability filters (Phase 2; need an applicability overlay, "
                             "except --include-superseded)")
    f.add_argument("--include-superseded", action="store_true",
                   help="keep superseded documents (the Phase 1 view)")
    f.add_argument("--as-of", default=None, metavar="YYYY-MM-DD",
                   help="only documents in force on this date (replaces the superseded "
                        "default; excludes proposed rules unless --status names them)")
    f.add_argument("--status", action="append", default=None, metavar="S",
                   help="keep this status (repeatable)")
    f.add_argument("--jurisdiction", action="append", default=None, metavar="J",
                   help="keep this jurisdiction (repeatable)")
    f.add_argument("--max-tier", type=int, default=None, metavar="N",
                   help="keep authority tier N or lower (1 to 4)")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="adr", description="Evidence store tools. " +
                                 NOT_A_BOUNDARY)
    sub = ap.add_subparsers(dest="command", required=True)
    ing = sub.add_parser("ingest", help="read a pinned corpus, or the loose files of a "
                                        "folder, into a store and commit a snapshot")
    what = ing.add_mutually_exclusive_group(required=True)
    what.add_argument("corpus", nargs="?", choices=NAMES, help="a pinned corpus")
    what.add_argument("--path", type=Path, default=None,
                      help="a folder of loose files (recursive; hidden files skipped, "
                           "symlinks not followed; extensions "
                           f"{' '.join(sorted(PATH_FORMATS))})")
    ing.add_argument("--store", required=True, type=Path, help="store directory")
    ing.set_defaults(fn=_ingest)

    idx = _tool_parser(sub, "index", "build or load the index of a system for the store's "
                                     "HEAD snapshot and make it the active index", _index)
    idx.add_argument("target", help=f"a corpus name (store {STORE_ROOT}/<corpus>, or --store) "
                                    f"or a store directory")
    idx.add_argument("--system", required=True, choices=tuple(tools.SYSTEMS))
    idx.add_argument("--lexical-only", action="store_true",
                     help="BM25 channel only: no embedding, fusion or reranker")
    idx.add_argument("--tuning", type=Path, default=None,
                     help="an adr-eval retrieval run (directory or retrieval.json) of this "
                          "system on this store snapshot, for its tuned w_bc and weight")
    idx.add_argument("--w-bc", type=int, default=None, help="breadcrumb weight (overrides "
                                                            "--tuning)")
    idx.add_argument("--weight", type=float, default=None,
                     help="linear fusion weight in [0, 1] (overrides --tuning)")
    idx.add_argument("--threads", type=_non_negative, default=1,
                     help="threads of the embedding model while building (default 1, as the "
                          "baseline; 0 = all cores); the vectors do not depend on it")

    se = _tool_parser(sub, "search", "ranked chunks for a query from the active index",
                      _search)
    se.add_argument("query")
    se.add_argument("--top", type=_positive, default=tools.SEARCH_TOP,
                    help=f"number of chunks (default {tools.SEARCH_TOP})")
    se.add_argument("--dedup", action=argparse.BooleanOptionalAction, default=None,
                    help="collapse copies to one hit per cluster (default: on when the "
                         "active index's chunks have a dedup overlay; `adr dedup build`)")
    _filter_flags(se)

    rd = _tool_parser(sub, "read", "the exact text of a document range", _read)
    rd.add_argument("doc_id", help="document id (or a unique prefix of 8+ characters)")
    rd.add_argument("--start", type=int, default=None)
    rd.add_argument("--end", type=int, default=None)
    rd.add_argument("--element", default=None, help="an element id of the document")
    rd.add_argument("--chunk", default=None, help="a chunk id of the active index")
    _filter_flags(rd)

    gr = _tool_parser(sub, "grep", "regular-expression matches in (doc_id, offset) order",
                      _grep)
    gr.add_argument("pattern", help="a Python regular expression (multi-line mode: ^ and $ "
                                    "match around \\n only)")
    gr.add_argument("--doc", default=None, help="search one document only")
    gr.add_argument("--max", type=_positive, default=tools.GREP_MAX,
                    help=f"at most this many matches (default {tools.GREP_MAX})")
    gr.add_argument("--ignore-case", action="store_true")
    gr.add_argument("--timeout", type=float, default=tools.GREP_TIMEOUT,
                    help=f"seconds the pattern may spend matching (default "
                         f"{tools.GREP_TIMEOUT:g}, at most {tools.GREP_TIMEOUT_MAX:g})")
    _filter_flags(gr)

    st = _tool_parser(sub, "search-tools", "ranked tools of the store's tool catalog for a query "
                                           "(Phase 2)", _search_tools)
    st.add_argument("query")
    st.add_argument("--top", type=_positive, default=tools.SEARCH_TOP,
                    help=f"number of tools (default {tools.SEARCH_TOP})")
    st.add_argument("--source-kind", action="append", default=None, metavar="K",
                    choices=tools.SOURCE_KINDS, help="keep tools of this source kind "
                                                     "(repeatable)")
    lt = _tool_parser(sub, "load-tool", "the MCP Tool definition of one tool (Phase 2)",
                      _load_tool)
    lt.add_argument("tool_id", help="tool id (or a unique prefix of 8+ characters)")

    app = sub.add_parser("applicability", help="the applicability overlay (Phase 2)")
    app_sub = app.add_subparsers(dest="action", required=True)
    der = app_sub.add_parser("derive", help="derive the applicability overlay of the store's "
                                            "HEAD snapshot and write it once")
    where = der.add_mutually_exclusive_group(required=True)
    where.add_argument("--store", type=Path, default=None, help="store directory")
    where.add_argument("--corpus", choices=NAMES, help=f"use the store {STORE_ROOT}/<corpus>")
    der.add_argument("--gov-config", type=Path, default=GOV_CONFIG,
                     help="the gov corpus config, for eCFR issuers (default "
                          "corpora/gov/config.json)")
    der.add_argument("--json", action="store_true", help="print the result as JSON")
    der.set_defaults(fn=_applicability_derive)

    dd = sub.add_parser("dedup", help="the dedup overlay (Phase 2)")
    dd_sub = dd.add_subparsers(dest="action", required=True)
    bld = dd_sub.add_parser("build", help="find exact and near-duplicate chunks of the active "
                                          "index and write the dedup overlay once")
    where = bld.add_mutually_exclusive_group(required=True)
    where.add_argument("--store", type=Path, default=None, help="store directory")
    where.add_argument("--corpus", choices=NAMES, help=f"use the store {STORE_ROOT}/<corpus>")
    bld.add_argument("--emb-cache", type=Path, default=tools.DEFAULT_EMB_CACHE,
                     help="embedding cache directory (to load a dense active index)")
    bld.add_argument("--json", action="store_true", help="print the result as JSON")
    bld.set_defaults(fn=_dedup_build)

    acl_p = sub.add_parser("acl", help="the ACL snapshot (Phase 2): sync and show",
                           description="ACL snapshots: `adr acl sync` runs one sync cycle "
                                       "(read and validate the directory and policy, compute "
                                       "every document's access list, write the snapshot, "
                                       "replace acl/HEAD atomically); `adr acl show` prints "
                                       "principals. " + NOT_A_BOUNDARY)
    acl_sub = acl_p.add_subparsers(dest="action", required=True)
    sy = acl_sub.add_parser("sync", help="one sync cycle: write a new ACL snapshot and move "
                                         "acl/HEAD to it", description=NOT_A_BOUNDARY)
    where = sy.add_mutually_exclusive_group(required=True)
    where.add_argument("--store", type=Path, default=None, help="store directory")
    where.add_argument("--corpus", choices=NAMES, help=f"use the store {STORE_ROOT}/<corpus>")
    sy.add_argument("--directory", type=Path, default=acl.DIRECTORY_PATH,
                    help="the directory (default config/acl/directory.json)")
    sy.add_argument("--policy", type=Path, default=acl.POLICY_PATH,
                    help="the policy (default config/acl/policy.json)")
    sy.add_argument("--json", action="store_true", help="print the result as JSON")
    sy.set_defaults(fn=_acl_sync)
    sh = acl_sub.add_parser("show", help="the principals of a chunk, a document or a user in "
                                         "the current ACL snapshot",
                            description=NOT_A_BOUNDARY)
    where = sh.add_mutually_exclusive_group(required=True)
    where.add_argument("--store", type=Path, default=None, help="store directory")
    where.add_argument("--corpus", choices=NAMES, help=f"use the store {STORE_ROOT}/<corpus>")
    what = sh.add_mutually_exclusive_group(required=True)
    what.add_argument("--chunk", default=None, help="a chunk id of the active index (or a "
                                                   "unique prefix of 8+ characters)")
    what.add_argument("--doc", default=None, help="a document id (or a unique prefix of 8+ "
                                                 "characters)")
    what.add_argument("--user", default=None, help="a user principal, e.g. user:acme-0")
    sh.add_argument("--emb-cache", type=Path, default=tools.DEFAULT_EMB_CACHE,
                    help="embedding cache directory (to load a dense active index)")
    sh.add_argument("--json", action="store_true", help="print the result as JSON")
    sh.set_defaults(fn=_acl_show)

    mc = sub.add_parser("mcp", help="serve the tools over MCP (stdio) as one caller (Phase 2; "
                                     "needs the [mcp] extra)",
                        description="Serve search, read, grep, search_tools and load_tool over "
                                    "MCP on stdio, as one caller with the ACL enforced on every "
                                    "call (code in adr_store.mcp_server). Without a caller "
                                    "(--as or ADR_CALLER) it refuses to start. " +
                                    mcp_server.HELP_HANDLES)
    mcp_server.add_arguments(mc)
    mc.set_defaults(fn=_mcp)

    qt = _tool_parser(sub, "query", "query a typed table: count, list, lookup or count_by "
                                    "(Phase 3; the query_table tool)", _query)
    qt.add_argument("--table", required=True, help="a table (adr tables show lists them)")
    qt.add_argument("--filters", dest="query_filters", default=None, metavar="JSON",
                    help='column filters as a JSON object, e.g. \'{"type": "Rule", '
                         '"year__gte": 2020}\'')
    qt.add_argument("--op", choices=OPS, default="count", help="default count")
    qt.add_argument("--fields", nargs="+", default=None, metavar="F",
                    help="lookup: the columns to show; count_by: the one column to group by")
    qt.add_argument("--order", nargs="+", default=None, metavar="F",
                    help="lookup: sort columns (descending: --order=-F)")
    qt.add_argument("--limit", type=_positive, default=QUERY_LIMIT,
                    help=f"lookup: at most this many rows (default {QUERY_LIMIT})")
    _filter_flags(qt)
    sq = _tool_parser(sub, "sql", "one guarded read-only SELECT over the typed tables (Phase 3; "
                                  "the sql tool)", _sql)
    sq.add_argument("statement", help="one SELECT statement")
    _filter_flags(sq)

    tb = sub.add_parser("tables", help="the typed tables (Phase 3): build, gate and show",
                        description="Typed tables of the store's HEAD snapshot: `build` writes "
                                    "a candidate build, `gate` promotes it to tables/HEAD "
                                    "through the merge gate, `show` prints a build. "
                                    + NOT_A_BOUNDARY)
    tb_sub = tb.add_subparsers(dest="action", required=True)
    tbb = tb_sub.add_parser("build", help="build the tables of the store's HEAD snapshot (a "
                                          "candidate: tables/HEAD does not move)")
    tbb.add_argument("--store", type=Path, required=True, help="store directory")
    tbb.add_argument("--tables-for", choices=("gov", "research"), default=None,
                     help="the corpus whose tables to build (default: the one the store's "
                          "documents are of)")
    tbb.add_argument("--with-extraction", action="store_true",
                     help="also build the extraction (3B) tables")
    tbb.add_argument("--generator", metavar="PROFILE", default=None,
                     help="model profile in config/models.json of an extraction build "
                          "(default: config generator); a metadata build calls no model")
    tbb.add_argument("--max-calls", type=_non_negative, default=0,
                     help="model calls an extraction build may make (default 0: cached "
                          "replies only)")
    tbb.add_argument("--json", action="store_true", help="print the result as JSON")
    tbb.set_defaults(fn=_tables_build)
    tbx = tb_sub.add_parser("extract", help="extract the 3B drawbridge facts of the store's 33 "
                                            "CFR 117 sections with a model (cached; every "
                                            "transport attempt counts against --max-calls)")
    tbx.add_argument("--store", type=Path, required=True, help="store directory")
    tbx.add_argument("--second-pass", action="store_true",
                     help="the independent second pass (numbered questions); writes the facts "
                          "file")
    tbx.add_argument("--generator", metavar="PROFILE", required=True,
                     help="model profile in config/models.json")
    tbx.add_argument("--max-calls", type=_non_negative, required=True,
                     help="model calls (transport attempts, retries included) this command may "
                          "make; 0 reads cached replies only")
    tbx.add_argument("--concurrency", type=_positive, default=None,
                     help="calls in flight at once (default: config concurrency)")
    tbx.set_defaults(fn=_tables_extract)
    tbg = tb_sub.add_parser("gate", help="evaluate a candidate against tables/HEAD on gold sets "
                                         "and promote it when it has at most --max-flips flips")
    tbg.add_argument("--store", type=Path, required=True, help="store directory")
    tbg.add_argument("--candidate", required=True, help="the candidate's tables id")
    tbg.add_argument("--gold", type=Path, action="append", required=True, metavar="DIR",
                     help="a golden set (directory with items.jsonl, or the file); repeatable")
    tbg.add_argument("--max-flips", type=_non_negative, required=True,
                     help="cases HEAD answers right that the candidate may answer wrong")
    tbg.add_argument("--allow-unreadable-head", action="store_true",
                     help="promote even when HEAD cannot be evaluated under the current "
                          "contracts (no comparison)")
    tbg.add_argument("--json", action="store_true", help="print the result as JSON")
    tbg.set_defaults(fn=_tables_gate)
    tbs = tb_sub.add_parser("show", help="a build's manifest and semantic layer (default: "
                                         "tables/HEAD)")
    tbs.add_argument("--store", type=Path, required=True, help="store directory")
    tbs.add_argument("--tables", default=None, metavar="ID", help="a tables id (default HEAD)")
    tbs.add_argument("--json", action="store_true", help="print the result as JSON")
    tbs.set_defaults(fn=_tables_show)
    un = sub.add_parser("units", help="the knowledge units (Phase 4): build, gate and show",
                        description="Knowledge units of the store's HEAD snapshot: `build` "
                                    "writes a candidate build, `gate` promotes it to "
                                    "units/HEAD through the units merge gate, `show` prints a "
                                    "build. " + NOT_A_BOUNDARY)
    un_sub = un.add_subparsers(dest="action", required=True)
    unb = un_sub.add_parser("build", help="build the units of the store's HEAD snapshot (a "
                                          "candidate: units/HEAD does not move)")
    unb.add_argument("--store", type=Path, required=True, help="store directory")
    unb.add_argument("--units-for", choices=tuple(units_build.CORPUS_TYPES), default=None,
                     help="the corpus whose units to build (default: the one the store's "
                          "documents are of)")
    unb.add_argument("--with-passes", default=None, metavar="PASS[,PASS]",
                     help=f"model passes whose replies fill model-written fields "
                          f"({', '.join(units_build.PASSES)}); without it the build makes no "
                          f"model client")
    unb.add_argument("--generator", metavar="PROFILE", default=None,
                     help="model profile in config/models.json of the passes (default: config "
                          "generator)")
    unb.add_argument("--max-calls", type=_non_negative, default=0,
                     help="model calls the passes may make (default 0: cached replies only)")
    unb.add_argument("--json", action="store_true", help="print the result as JSON")
    unb.set_defaults(fn=_units_build)
    unc = un_sub.add_parser("compile", help="run a model pass over the units of one or more "
                                            "stores (cached; every transport attempt counts "
                                            "against --max-calls)")
    which = unc.add_mutually_exclusive_group(required=True)
    which.add_argument("--procedures", action="store_true",
                       help="the procedure pass: when_to_use, not_for, trigger_examples and "
                            "problem_abstractions of every procedure")
    which.add_argument("--rules", action="store_true",
                       help="the rule enrichment of the 53 binding sections of one gov store "
                            "(rule-card fields and draw parameters), then the binding compiler "
                            "and E2 (no call)")
    unc.add_argument("--store", type=Path, action="append", required=True,
                     help="store directory; repeatable for --procedures")
    unc.add_argument("--generator", metavar="PROFILE", default=None,
                     help="model profile in config/models.json (required but with --list)")
    unc.add_argument("--max-calls", type=_non_negative, default=None,
                     help="model calls (transport attempts, retries included) this command may "
                          "make; 0 reads cached replies only (required but with --list)")
    unc.add_argument("--limit", type=_positive, default=None,
                     help="compile only the first N procedures over the stores, or the first N "
                          "binding sections, in order (the canary)")
    unc.add_argument("--list", action="store_true",
                     help="--rules: print the binding sections and call nothing")
    unc.add_argument("--facts", metavar="ID", default=None,
                     help="--rules: the Phase 3 second-pass facts id, for E2 (preflight C5)")
    unc.add_argument("--concurrency", type=_positive, default=None,
                     help="calls in flight at once (default: config concurrency)")
    unc.set_defaults(fn=_units_compile)
    unv = un_sub.add_parser("review", help="review candidate bindings: one model call per "
                                           "section with bindings; approved, tested and "
                                           "analysed draws are signed off and written")
    unv.add_argument("--store", type=Path, required=True, help="store directory")
    unv.add_argument("--candidates", required=True, metavar="ID",
                     help="the candidates id `adr bindings build` printed")
    unv.add_argument("--generator", metavar="PROFILE", required=True,
                     help="model profile in config/models.json (the review profile, "
                          "claude_code_opus)")
    unv.add_argument("--max-calls", type=_non_negative, required=True,
                     help="model calls (transport attempts, retries included) this command may "
                          "make; 0 reads cached replies only")
    unv.add_argument("--limit", type=_positive, default=None,
                     help="review only the first N sections, in order (the canary)")
    unv.set_defaults(fn=_units_review)
    uns = un_sub.add_parser("show", help="a build's manifest, counts per type and reports "
                                         "(default: units/HEAD)")
    uns.add_argument("--store", type=Path, required=True, help="store directory")
    uns.add_argument("--units", default=None, metavar="ID", help="a units id (default HEAD)")
    uns.add_argument("--json", action="store_true", help="print the result as JSON (reports "
                                                         "included)")
    uns.set_defaults(fn=_units_show)
    ung = un_sub.add_parser("gate", help="evaluate a candidate against units/HEAD on gold sets "
                                         "and promote it when it has at most --max-flips flips")
    ung.add_argument("--store", type=Path, required=True, help="store directory")
    ung.add_argument("--candidate", required=True, help="the candidate's units id")
    ung.add_argument("--gold", type=Path, action="append", default=[], metavar="DIR",
                     help="a unit golden set directory (items.jsonl of gov-rules, "
                          "gov-procedures or bench-procedures; repeatable), its dev and test "
                          "items evaluated as user:auditor; without one only a first "
                          "promotion (no units/HEAD) can pass")
    ung.add_argument("--max-flips", type=_non_negative, required=True,
                     help=f"cases HEAD hits that the candidate may miss{_NEW_BASE_HELP}")
    ung.add_argument("--json", action="store_true", help="print the result as JSON")
    ung.set_defaults(fn=_units_gate)
    unp = un_sub.add_parser("pin", help="pin the unit-index tuning in force for units/HEAD "
                                        "(and its dense vectors when w < 1); idempotent")
    unp.add_argument("--store", type=Path, required=True, help="store directory")
    unp.add_argument("--emb-cache", type=Path, default=None,
                     help="embedding cache directory (used only when w < 1)")
    unp.set_defaults(fn=_units_pin)

    def unit_tool(name: str, help: str, fn) -> argparse.ArgumentParser:
        p = un_sub.add_parser(name, help=help, description=f"{help}. {NOT_A_BOUNDARY}")
        p.add_argument("--store", type=Path, required=True, help="store directory")
        p.add_argument("--as-of", default=None, metavar="YYYY-MM-DD",
                       help="only units of documents in force on this date (default: "
                            "superseded documents excluded)")
        p.add_argument("--as", dest="as_user", default=None, metavar="USER",
                       help=AS_HELP + NOT_A_BOUNDARY)
        p.add_argument("--json", action="store_true", help="print the result as JSON")
        p.set_defaults(fn=fn)
        return p

    def unit_limit(p: argparse.ArgumentParser, default: int) -> None:
        p.add_argument("--limit", type=_positive, default=default,
                       help=f"at most this many (default {default}, at most "
                            f"{tools.UNIT_LIMIT_MAX})")

    und = unit_tool("define", "every visible definition of a term (the define tool)",
                    _units_define)
    und.add_argument("term")
    und.add_argument("--context", default=None, metavar="REF",
                     help="a canonical ref or unit id: senses whose scope holds it rank first")
    und.add_argument("--include-superseded", action="store_true",
                     help="keep senses of superseded documents")
    unr = unit_tool("rules", "rule cards for a query, or the cards of a rule id (the "
                             "rule_lookup tool)", _units_rules)
    unr.add_argument("query", nargs="?", default=None)
    unr.add_argument("--rule-id", default=None, metavar="ID",
                     help="'33 CFR 117.1081(a)(2)', '§117.1081(a)(2)' or a section "
                          "('117.1081')")
    unr.add_argument("--part", default=None, help="only this CFR part ('33 CFR 117')")
    unr.add_argument("--include-superseded", action="store_true",
                     help="keep cards of superseded documents")
    unr.add_argument("--no-closure", action="store_true", help="leave out each card's closure")
    unit_limit(unr, 10)
    unp = unit_tool("procedures", "procedure catalog entries for a task, or one procedure "
                                  "rendered (the procedure_lookup tool)", _units_procedures)
    unp.add_argument("task", nargs="?", default=None)
    unp.add_argument("--id", default=None, help="a procedure's unit id or canonical ref")
    unp.add_argument("--view", choices=tools.PROCEDURE_VIEWS, default="catalog",
                     help="catalog (default), or for --id: skill, mermaid or ir")
    unit_limit(unp, 5)
    unq = unit_tool("search", "units of any type for a query (the unit_search tool)",
                    _units_search)
    unq.add_argument("query")
    unq.add_argument("--type", dest="types", action="append", default=None,
                     choices=tools.UNIT_TYPES, help="only this unit type (repeatable)")
    unit_limit(unq, 10)
    gr = sub.add_parser("graph", help="the statement graph (Phase 5): build, stats and the "
                                      "graph tools",
                        description="The statement graph of the store's units/HEAD and "
                                    "tables/HEAD, built by code: `build` writes a candidate "
                                    "(graph/HEAD does not move), `stats` prints counts per "
                                    "node kind and edge predicate, `promote` runs the graph "
                                    "merge gate, `find`, `neighbors` and "
                                    "`paths` run the graph tools (for debugging), "
                                    "`export-tree`, `lint` and `facets` write, check and "
                                    "report a view's navigation tree. "
                                    + NOT_A_BOUNDARY)
    gr_sub = gr.add_subparsers(dest="action", required=True)
    grb = gr_sub.add_parser("build", help="build the graph by code as a candidate (graph/HEAD "
                                          "does not move)")
    grb.add_argument("--store", type=Path, required=True, help="store directory")
    grb.add_argument("--since", default=None, metavar="GRAPH_ID",
                     help="build incrementally from graph/HEAD, which must be GRAPH_ID: only "
                          "the shards the documents added or removed since then reach are "
                          "rebuilt")
    grb.add_argument("--json", action="store_true", help="print the result as JSON")
    grb.set_defaults(fn=_graph_build)
    grm = gr_sub.add_parser("promote", help="the graph merge gate: run the dev items' plans on "
                                            "graph/HEAD and on a candidate and promote it when "
                                            "it has at most --max-flips flips")
    grm.add_argument("--store", type=Path, required=True, help="store directory")
    grm.add_argument("--candidate", required=True, metavar="ID", help="the candidate's graph id")
    grm_gold = grm.add_mutually_exclusive_group()
    grm_gold.add_argument("--gold", nargs="+", default=None, metavar="NAME",
                          help="golden sets: gov-graph or research-graph (committed or local "
                               "items), or a directory with items.jsonl or the file; their dev "
                               "items are run")
    grm_gold.add_argument("--draws", action="store_true",
                          help="run the dev items of the unphrased draw of the store's corpus "
                               "(before the golden set is phrased)")
    grm.add_argument("--max-flips", type=_non_negative, default=0,
                     help="dev items exact on HEAD that the candidate may answer otherwise "
                          f"(default 0){_NEW_BASE_HELP}")
    grm.add_argument("--json", action="store_true", help="print the result as JSON")
    grm.set_defaults(fn=_graph_promote)
    grs = gr_sub.add_parser("stats", help="nodes per kind and edges per predicate of a graph "
                                          "(default: graph/HEAD)")
    grs.add_argument("--store", type=Path, required=True, help="store directory")
    grs.add_argument("--graph", default=None, metavar="ID", help="a graph id (default HEAD)")
    grs.add_argument("--json", action="store_true", help="print the result as JSON")
    grs.set_defaults(fn=_graph_stats)

    def graph_tool(name: str, help: str, fn) -> argparse.ArgumentParser:
        p = gr_sub.add_parser(name, help=help, description=f"{help}. {NOT_A_BOUNDARY}")
        p.add_argument("--store", type=Path, required=True, help="store directory")
        p.add_argument("--as-of", default=None, metavar="YYYY-MM-DD",
                       help="only documents in force on this date, and edges valid then "
                            "(default: superseded documents and ended edges excluded)")
        p.add_argument("--include-superseded", action="store_true",
                       help="keep superseded documents and ended edges")
        p.add_argument("--known-at", type=_positive, default=None, metavar="N",
                       help="read the edges as graph build N asserted them (default: the "
                            "current build)")
        p.add_argument("--as", dest="as_user", default=None, metavar="USER",
                       help=AS_HELP + NOT_A_BOUNDARY)
        p.add_argument("--json", action="store_true", help="print the result as JSON")
        p.set_defaults(fn=fn)
        return p

    grf = graph_tool("find", "the nodes a name resolves to (the graph_find tool)", _graph_find)
    grf.add_argument("text")
    grf.add_argument("--kind", dest="kinds", action="append", default=None,
                     help="only nodes of this kind (repeatable)")
    grn = graph_tool("neighbors", "one typed hop from a node (the graph_neighbors tool)",
                     _graph_neighbors)
    grn.add_argument("node", help="a node id")
    grn.add_argument("--predicate", dest="predicates", action="append", default=None,
                     help="only edges of this predicate (repeatable)")
    grn.add_argument("--direction", choices=tg_mod.DIRECTIONS, default="out")
    grn.add_argument("--history", action="store_true", help="add the invalidated edges")
    grn.add_argument("--cursor", default=None, help="the next cursor of the previous page")
    grp = graph_tool("paths", "typed walks from a node (the graph_paths tool)", _graph_paths)
    grp.add_argument("start", help="a node id")
    grp.add_argument("--predicate", dest="predicates", action="append", required=True,
                     help="a predicate (repeatable; ^name follows it backwards); without "
                          "--end, hop i follows the i-th")
    grp.add_argument("--end", default=None, help="a node id: every path to it instead")
    grp.add_argument("--max-hops", type=_positive, default=tg_mod.MAX_HOPS,
                     help=f"at most this many hops (default and most {tg_mod.MAX_HOPS})")
    grp.add_argument("--cursor", default=None, help="the next cursor of the previous page")

    def tree_cmd(name: str, help: str, fn, *, many: bool = False) -> argparse.ArgumentParser:
        p = gr_sub.add_parser(name, help=help, description=f"{help}. {NOT_A_BOUNDARY}")
        p.add_argument("--store", type=Path, required=True, help="store directory")
        p.add_argument("--as-of", default=None, metavar="YYYY-MM-DD",
                       help="only documents in force on this date (default: superseded "
                            "documents excluded)")
        p.add_argument("--include-superseded", action="store_true",
                       help="keep superseded documents")
        if many:
            p.add_argument("--as", dest="as_users", action="append", default=None,
                           metavar="USER", help="lint this user's view (repeatable; default: "
                                                "one user of every view of the ACL directory, "
                                                "or every document without ACL state). "
                                                + AS_HELP + NOT_A_BOUNDARY)
        else:
            p.add_argument("--as", dest="as_user", default=None, metavar="USER",
                           help=AS_HELP + NOT_A_BOUNDARY)
        p.set_defaults(fn=fn)
        return p

    gre = tree_cmd("export-tree", "write one view's navigation tree to a directory (the "
                   "files browse serves)", _graph_export_tree)
    gre.add_argument("--out", type=Path, required=True, help="an empty or absent directory")
    grl = tree_cmd("lint", "check the navigation tree of every view (N1: index sizes, links, "
                   "reachability, no hidden title)", _graph_lint, many=True)
    grl.add_argument("--json", action="store_true", help="print the result as JSON")
    grc = tree_cmd("facets", "the coherence of each candidate facet in a view (F1, P16)",
                   _graph_facets)
    grc.add_argument("--json", action="store_true", help="print the result as JSON")
    bd = sub.add_parser("bindings", help="the rule bindings (Phase 4): build, promote and "
                                         "show", description="Rule bindings of a gov store: "
                        "`build` writes candidates (compiled, tested, analysed; needs the "
                        "[analysis] extra), `adr units review` signs them off, `promote` moves "
                        "bindings/HEAD, `show` prints a set. " + NOT_A_BOUNDARY)
    bd_sub = bd.add_subparsers(dest="action", required=True)
    bdb = bd_sub.add_parser("build", help="compile the cached enrichment into candidate bindings, "
                                          "test them, compare the agreement set with the "
                                          "reference on the grid, and analyse them (z3)")
    bdb.add_argument("--store", type=Path, required=True, help="store directory")
    bdb.add_argument("--facts", metavar="ID", required=True,
                     help="the Phase 3 second-pass facts id the reference evaluator reads "
                          "(preflight C5)")
    bdb.add_argument("--units", metavar="ID", default=None,
                     help="the units build whose rule cards the bindings cite (default "
                          "units/HEAD; preflight C6)")
    bdb.add_argument("--generator", metavar="PROFILE", default="claude_code_sonnet",
                     help="model profile of the enrichment replies (default claude_code_sonnet)")
    bdb.add_argument("--max-calls", type=_non_negative, required=True,
                     help="model calls the enrichment may make; 0 reads cached replies only")
    bdb.set_defaults(fn=_bindings_build)
    bdp = bd_sub.add_parser("promote", help="move bindings/HEAD to a set whose every binding "
                                            "verifies and is signed off")
    bdp.add_argument("--store", type=Path, required=True, help="store directory")
    bdp.add_argument("--bindings", metavar="ID", required=True, help="the bindings id")
    bdp.set_defaults(fn=_bindings_promote)
    bds = bd_sub.add_parser("show", help="a bindings manifest (default: bindings/HEAD)")
    bds.add_argument("--store", type=Path, required=True, help="store directory")
    bds.add_argument("--bindings", metavar="ID", default=None,
                     help="a bindings id (default HEAD)")
    bds.add_argument("--json", action="store_true", help="print the manifest as JSON")
    bds.set_defaults(fn=_bindings_show)
    gt = sub.add_parser("gate", help="the gate (Phase 4): serve, replay and verify its log",
                        description="`serve` runs the out-of-process gate (Phase 4 §12.6) on a "
                        "Unix socket with the HMAC key on an inherited file descriptor; "
                        "`verify` checks a decision log's hash chain and that every line "
                        "carries a rule id and version (G1); `replay` re-evaluates every "
                        "line against the store (G3). " + NOT_A_BOUNDARY)
    gt_sub = gt.add_subparsers(dest="action", required=True)
    gts = gt_sub.add_parser("serve", help="run the gate until terminated")
    gate_server.add_arguments(gts)
    gts.set_defaults(fn=_gate_serve)
    gtv = gt_sub.add_parser("verify", help="verify a decision log (hash chain, G1)")
    gtv.add_argument("--log", type=Path, required=True, metavar="DIR",
                     help="the log directory (gate.jsonl) or the log file")
    gtv.add_argument("--lines", type=int, default=None, metavar="N",
                     help="the number of lines the log must hold (detects deleted tail lines)")
    gtv.set_defaults(fn=_gate_verify)
    gtr = gt_sub.add_parser("replay", help="replay every line of a decision log (G3)")
    gtr.add_argument("--store", type=Path, required=True, help="store directory")
    gtr.add_argument("--log", type=Path, required=True, metavar="DIR",
                     help="the log directory (gate.jsonl) or the log file")
    gtr.set_defaults(fn=_gate_replay)
    tl = sub.add_parser("tools", help="the tool catalog (Phase 2): tool records as data")
    tl_sub = tl.add_subparsers(dest="action", required=True)
    ti = tl_sub.add_parser("ingest", help="add the tools of one source to a store's tool "
                                          "catalog and commit a tool snapshot")
    src = ti.add_mutually_exclusive_group(required=True)
    src.add_argument("--mcp", type=Path, default=None, metavar="F",
                     help="a captured tools/list file (server, version, source_uri, license, "
                          "tools_list)")
    src.add_argument("--openapi", type=Path, default=None, metavar="F",
                     help="an OpenAPI 3.x JSON document (needs --source-uri and --license)")
    src.add_argument("--toolret", action="store_true",
                     help="the local ToolRet toolbench tools (`adr-eval tools-fetch` first)")
    ti.add_argument("--store", type=Path, default=None,
                    help=f"store directory (made a tools-only store if new; default "
                         f"{TOOL_STORE} with --toolret)")
    ti.add_argument("--root", type=Path, default=None,
                    help="--toolret: the data directory (default data/tools)")
    ti.add_argument("--source-uri", default=None, help="the records' source_uri")
    ti.add_argument("--source-version", default=None,
                    help="the records' source_version (default: the file's version)")
    ti.add_argument("--license", default=None, help="the records' licence")
    ti.add_argument("--json", action="store_true", help="print the result as JSON")
    ti.set_defaults(fn=_tools_ingest)
    tx = tl_sub.add_parser("index", help="build or load the tool index of the store's tool "
                                         "catalog (tools/HEAD) and make it the active one")
    tx.add_argument("--store", type=Path, default=None,
                    help=f"store directory (default {TOOL_STORE})")
    tx.add_argument("--w-name", type=_non_negative, required=True,
                    help="times the split tool name is repeated in the BM25 text (tuned by "
                         "`adr-eval tools-retrieval`)")
    mode = tx.add_mutually_exclusive_group(required=True)
    mode.add_argument("--weight", type=float, default=None,
                      help="linear fusion weight in [0, 1] on BM25 (tuned)")
    mode.add_argument("--lexical-only", action="store_true",
                      help="BM25 channel only: no embedding, no fusion")
    tx.add_argument("--emb-cache", type=Path, default=tools.DEFAULT_EMB_CACHE,
                    help="embedding cache directory (dense index only)")
    tx.add_argument("--threads", type=_non_negative, default=1,
                    help="threads of the embedding model while building (default 1; 0 = all "
                         "cores); the vectors do not depend on it")
    tx.add_argument("--json", action="store_true", help="print the result as JSON")
    tx.set_defaults(fn=_tools_index)
    cli_curation.register(sub)
    cli_exchange.register(sub)
    return ap


def _silence_stdout() -> None:
    """Point stdout at /dev/null, so the interpreter's flush at exit does not fail again."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    except (OSError, ValueError):  # no file descriptor (a replaced sys.stdout)
        pass


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    code = None
    try:
        code = a.fn(a)
        sys.stdout.flush()  # inside the try: a closed pipe shows here, not at exit
        return code
    except BrokenPipeError:
        # the reader stopped early (`adr ... | head`): every command prints after its work is
        # done, so only output is lost; stop quietly (with the command's own code if it had
        # one), and keep the interpreter's flush at exit from failing too
        _silence_stdout()
        return 0 if code is None else code
    except (RunError, LocalFilesMissing, ExtractionError, StoreError, tools.ToolError,
            acl.AclDenied, _UsageError, ToolRetMissing, HashMismatch) as e:
        if isinstance(e, CurationError | ExchangeError):    # it can quote a proposal, or an export
            cli_curation.print_text(f"error: {e}", file=sys.stderr)
        else:
            print(f"error: {e}", file=sys.stderr)
        return EXIT_LOAD_OR_STORE
    except _Unexpected as e:
        doc = f" ({e.doc_id[:12]})" if e.doc_id else ""
        print(f"error: unexpected {_one_line(e.error)} while processing {e.path}{doc}; "
              f"no snapshot written", file=sys.stderr)
        return EXIT_UNEXPECTED
    except Exception as e:  # a bug outside any one document
        print(f"error: unexpected {_one_line(e)} in adr {a.command}", file=sys.stderr)
        return EXIT_UNEXPECTED


if __name__ == "__main__":
    sys.exit(main())
