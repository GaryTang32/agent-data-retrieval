"""`adr audit` and `adr curate suggest --dry-run` on the real corpora's scratch stores
(`.cache/store-p2/<corpus>`; Phase 6 spec §11, criteria A3 and T1). The stores are only
read: each test checks that no file of one was added, removed or written. Skipped where a store is
absent."""

import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from adr_store.curation.state import read_base
from adr_store.store import Store
from tests.realdata_stores import before_decisions

pytestmark = pytest.mark.realdata

REPO = Path(__file__).parents[1]
CORPORA = ("gov", "research", "bench")
LIMIT_S = 60


def listing(path: Path) -> dict[str, tuple[int, int]]:
    """Every file and directory of the store: name -> (size, mtime)."""
    return {str(p.relative_to(path)): (p.lstat().st_size, p.lstat().st_mtime_ns)
            for p in path.rglob("*")}


@pytest.fixture(scope="module")
def copies(tmp_path_factory):
    return tmp_path_factory.mktemp("before-decisions")


@pytest.fixture(scope="module")
def audits(copies):
    """`audits(corpus)`: [(seconds, bytes)] of `adr audit --json` in two fresh processes, each with
    its own hash seed, on the store before any decision."""
    done: dict[str, list[tuple[float, bytes]]] = {}

    def run(corpus: str) -> list[tuple[float, bytes]]:
        path = REPO / ".cache" / "store-p2" / corpus
        if not (path / "units" / "HEAD").is_file():
            pytest.skip(f"no scratch store with units at {path}")
        path = before_decisions(path, copies)
        if corpus not in done:
            before, runs = listing(path), []
            for _ in range(2):
                start = time.perf_counter()
                out = subprocess.run(
                    [sys.executable, "-m", "adr_store.cli", "audit", "--store", str(path),
                     "--as-of", "2026-12-28", "--json"], capture_output=True, check=True, cwd=REPO,
                    env={**os.environ, "PYTHONHASHSEED": "random", "HF_HUB_OFFLINE": "1"}).stdout
                runs.append((time.perf_counter() - start, out))
            assert listing(path) == before
            done[corpus] = runs
        return done[corpus]

    return run


def test_known_gov_faults_are_listed(audits):
    """A3: the 15 references and 11 missing end dates of the survey, and no other error."""
    report = json.loads(audits("gov")[0][1])
    n = Counter(f["check"] for f in report["findings"])
    assert n["dead_reference"] == 15 and n["open_ended"] == 11
    assert sum(f["severity"] == "error" for f in report["findings"]) == 26


@pytest.mark.parametrize("corpus", CORPORA)
def test_audit_of_each_store_takes_under_60_seconds(corpus, audits):
    assert max(seconds for seconds, _ in audits(corpus)) < LIMIT_S


@pytest.mark.parametrize("corpus", CORPORA)
def test_two_processes_give_the_same_report(corpus, audits):
    first, second = (out for _, out in audits(corpus))
    assert first == second
    report = json.loads(first)
    assert report["corpus"] == corpus and report["coverage"]["units"] > 0


def test_no_error_is_left_on_a_store_with_decisions():
    """The owner's decisions of 2026-12-30: each of the 26 errors is repaired or waived."""
    path = REPO / ".cache" / "store-p2" / "gov"
    if not (path / "units" / "HEAD").is_file() or read_base(path) is None:
        pytest.skip(f"no scratch store with decisions at {path}")
    report = json.loads(subprocess.run(
        [sys.executable, "-m", "adr_store.cli", "audit", "--store", str(path),
         "--as-of", "2026-12-30", "--json"], capture_output=True, check=True, cwd=REPO,
        env={**os.environ, "HF_HUB_OFFLINE": "1"}).stdout)
    assert not [f for f in report["findings"] if f["severity"] == "error"]
    assert len(report["waived"]) == 15 and not report["orphaned"]


def test_real_suggestions_validate_and_write_nothing(copies):
    """What is suggested for the gov store is for its stewards: only a dry run, twice."""
    path = REPO / ".cache" / "store-p2" / "gov"
    if not (path / "units" / "HEAD").is_file():
        pytest.skip(f"no scratch store with units at {path}")
    path = before_decisions(path, copies)
    before = listing(path)
    first, second = (subprocess.run(
        [sys.executable, "-m", "adr_store.cli", "curate", "suggest", "--store", str(path),
         "--dry-run", "--json"], capture_output=True, check=True, cwd=REPO,
        env={**os.environ, "PYTHONHASHSEED": "random", "HF_HUB_OFFLINE": "1"}).stdout
        for _ in range(2))
    assert listing(path) == before
    assert first == second
    report, store = json.loads(first), Store.open(path)
    assert report["dry_run"] and report["suggestions"]
    assert report["counts"]["invalid"] == 0
    for s in report["suggestions"]:
        p = s["proposal"]
        assert (p["proposer"], p["via"]) == ("system:suggest", "suggest") and p["evidence"]
        for q in p["evidence"]:
            assert store.text(q["doc_id"])[q["start"]:q["end"]] == q["quote"]
