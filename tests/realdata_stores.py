"""The scratch stores under `.cache/store-p2` for the opt-in real-data tests."""

import os
import shutil
from pathlib import Path

from adr_store.curation.state import read_base


def before_decisions(path: Path, scratch: Path) -> Path:
    """The store `path` as it was before the decisions in force on it: `path` itself when it has
    none, else a copy under `scratch` with the units and graph HEADs of the decision set's base and
    no `curation/`. What these tests pin (ids, counts, known faults) is that of the builds before
    any repair. Builds are hard links; the files that are appended to are copied, so that nothing
    written in the copy reaches the store."""
    base = read_base(path)
    if base is None:
        return path
    copy = scratch / path.name
    if copy.exists():
        return copy
    shutil.copytree(path, copy, copy_function=os.link,
                    ignore=lambda d, names: [n for n in names if Path(d) == path
                                             and n in ("curation", "log", "acl")])
    shutil.copytree(path / "acl", copy / "acl")
    for part, head in (("units", base.units), ("graph", base.graph)):
        (copy / part / "HEAD").unlink()
        if head is not None:
            (copy / part / "HEAD").write_text(head + "\n", encoding="utf-8")
    return copy
