"""One fresh build for R2 of the Phase 6 criteria (spec §11): a store made from the raw documents of
another, every part built, and a decision set put in force. `probes.curation_builds` runs this file
twice, as a program, so that each build has a process and a hash seed of its own; it prints nothing
and writes what the store then holds to a file."""

from __future__ import annotations

import hashlib
import json
import logging
import pickle
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from adr_eval.corpora.base import Document
from adr_eval.corpora.extract import extract_text
from adr_eval.probes import curation_faults as cf
from adr_eval.probes.curation_setup import Copy, Options, Recipe, apply, build_all, digests
from adr_store import acl
from adr_store.curation import state
from adr_store.store import Store, StoreError


@dataclass(frozen=True)
class Fresh:
    """What to build: the store whose raw documents are read, where, with whose access lists, how,
    with which decisions."""

    source: Path
    path: Path
    copy: Copy
    like: Recipe
    decisions: Path
    opts: Options


def ingest(s: Store, of: Store, doc_id: str) -> None:
    """Add a document of the store `of` to `s`, its text extracted again from its raw bytes. What
    the PDF reader warns of is not printed: it quotes the file."""
    source = of.source(doc_id)
    raw = (of.path / "blobs" / doc_id[:2] / doc_id).read_bytes()
    log = logging.getLogger("pypdf")
    was = log.level
    log.setLevel(logging.ERROR)
    try:
        text = extract_text(raw, source.format)
    finally:
        log.setLevel(was)
    s.add(Document(hashlib.sha256(raw).hexdigest(), text, source.format, source.source_version,
                   source.uri), raw, source.license)


def _runs_differ(name: str) -> bool:
    """The files that tell of a run and not of the store: access lists and their times, the log, the
    locks, the token of a move, and what these probes add."""
    return (name.split("/")[0] in ("acl", "log") or name.endswith(".lock")
            or name in ("curation/lock", "curation/MOVE", cf.MARKER))


def _built(source: Store, path: Path, c: Copy, like: Recipe, opts: Options) -> Copy:
    """A store made from the raw documents of `source` with every part built, marked as a scratch
    copy of nothing."""
    s = Store.create(path)
    for d in source.doc_ids():
        ingest(s, source, d)
    s.commit(source.paths)
    (path / cf.MARKER).write_text(json.dumps({"path": str(path.resolve())}) + "\n")
    if s.snapshot_id != source.snapshot_id:
        raise StoreError("the raw documents give another snapshot than the store's")
    acl.sync(path, c.directory, c.policy)
    build_all(path, like, opts)
    return Copy(path, c.corpus, c.directory, c.policy)


def build(x: Fresh) -> dict:
    """The ids of the store then in use, every file, and whether the decisions were taken."""
    d = _built(Store.open(x.source), x.path, x.copy, x.like, x.opts)
    kept = x.path / "curation"
    kept.mkdir()
    shutil.copytree(x.decisions / "proposals", kept / "proposals")
    shutil.copyfile(x.decisions / "decisions.jsonl", kept / "decisions.jsonl")
    r = apply(d, x.opts)
    files = digests(x.path, leave_out=_runs_differ)
    # it names the directory of the store, which is the one thing that may differ
    active = (x.path / "index" / "active.json").read_text()
    files["index/active.json"] = hashlib.sha256(
        active.replace(str(x.path), "<store>").encode()).hexdigest()
    return {"ids": vars(state.serving(x.path)), "files": files, "moved": r.moved,
            "flips": [*r.unit_flips, *r.graph_flips, *r.retrieval_lost]}


def main() -> int:
    x: Fresh = pickle.loads(Path(sys.argv[1]).read_bytes())     # written by `curation_builds`
    if x.opts.start is not None:
        x.opts.start()
    Path(sys.argv[2]).write_text(json.dumps(build(x)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
