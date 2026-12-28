"""Guards for tracked files that manifests and golden sets pin (offline, no corpus data)."""

import hashlib
import json
import re
import shutil
import subprocess

import pytest

from adr_eval.corpora import REPO_ROOT
from adr_eval.golden.verify import EXCLUSIONS_FILE, assign_split, load_exclusions
from adr_eval.models import GoldenItem, Manifest, jsonl_lines

PINNED_PREFIXES = ("reports/", "research_notes/")
GOV_GOLDEN = REPO_ROOT / "golden" / "gov" / "v0.2"
GOV_GOLDEN_V01 = REPO_ROOT / "golden" / "gov" / "v0.1"
HEX64 = re.compile(r"[0-9a-f]{64}")


def _manifest(corpus: str) -> Manifest:
    path = REPO_ROOT / "corpora" / corpus / "manifest.json"
    return Manifest.model_validate_json(path.read_text(encoding="utf-8"))


def _research_repo_docs():
    return [d for d in _manifest("research").documents
            if d.path.startswith(PINNED_PREFIXES) or d.path == "papers/manifest.csv"]


def test_research_manifest_pins_tracked_repo_files():
    docs = _research_repo_docs()
    assert docs, "the research manifest should pin reports, notes and papers/manifest.csv"
    changed = []
    for d in docs:
        path = REPO_ROOT / d.path
        if not path.is_file():
            changed.append(f"{d.path}: missing")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != d.doc_id:
            changed.append(f"{d.path}: bytes differ from the pinned doc_id")
    assert not changed, (
        "pinned research corpus documents changed:\n  " + "\n  ".join(changed) + "\n"
        "These files are part of the research corpus snapshot. Restore them (for example "
        "`git checkout papers/manifest.csv` after scripts/download_papers.py), or rebuild "
        "the manifest (`python -m adr_eval.corpora.registry build research`) and regenerate "
        "the research golden set (`adr-eval golden research --gen`).")


@pytest.fixture(scope="module")
def gov_items() -> list[GoldenItem]:
    text = (GOV_GOLDEN / "items.jsonl").read_text(encoding="utf-8")
    return [GoldenItem.model_validate_json(line) for line in jsonl_lines(text)]


def test_gov_golden_items_load_with_unique_ids(gov_items):
    ids = [i.id for i in gov_items]
    assert gov_items and len(ids) == len(set(ids))


def test_gov_golden_items_match_the_gov_manifest_snapshot(gov_items):
    snapshot = _manifest("gov").snapshot()
    assert {i.snapshot for i in gov_items} == {snapshot}


def test_gov_golden_splits_follow_assign_split(gov_items):
    seed = json.loads((REPO_ROOT / "config" / "eval.json").read_text())["seed"]
    assert [i.id for i in gov_items if i.split != assign_split(i.id, seed)] == []


def test_gov_golden_has_no_review_excluded_items(gov_items):
    excluded = load_exclusions(GOV_GOLDEN / EXCLUSIONS_FILE)
    assert excluded, "golden/gov/v0.2/review_exclusions.json should list the review findings"
    assert sorted(set(excluded) & {i.id for i in gov_items}) == []


def test_runs_read_gov_v02_and_other_corpora_v01():
    from adr_eval import runner

    assert runner.golden_dir("gov") == GOV_GOLDEN
    assert runner.golden_dir("bench") == REPO_ROOT / "golden" / "bench" / "v0.1"
    assert runner.golden_dir("research") == REPO_ROOT / "golden" / "research" / "v0.1"


@pytest.mark.parametrize("name", ["items.jsonl", "rejected.jsonl", "review_exclusions.json"])
def test_gov_v02_is_v01_with_only_the_repinned_ids_changed(name):
    """v0.2 is v0.1 after the re-pin of four IRM pages (golden/gov/v0.2/README.md): every
    64-hex id differs only through the one-to-one doc_id and snapshot map, nothing else."""
    old = (GOV_GOLDEN_V01 / name).read_text(encoding="utf-8")
    new = (GOV_GOLDEN / name).read_text(encoding="utf-8")
    assert HEX64.sub("H", old) == HEX64.sub("H", new)
    pairs = {(a.group(), b.group()) for a, b in zip(HEX64.finditer(old), HEX64.finditer(new),
                                                 strict=True)}
    changed = {a: b for a, b in pairs if a != b}
    assert len(changed) == len({a for a, _ in pairs if a in changed})  # one-to-one
    doc_map = {o.doc_id: n.doc_id for o, n in zip(_v01_manifest().documents,
                                                  _manifest("gov").documents, strict=True)}
    allowed = {k: v for k, v in doc_map.items() if k != v}
    allowed[_v01_manifest().snapshot()] = _manifest("gov").snapshot()
    assert set(changed.items()) <= set(allowed.items())


def _v01_manifest() -> Manifest:
    """The gov manifest the v0.1 set was built from: today's manifest with the four IRM pins
    of the 2026-11-08 snapshot (corpora/gov/README.md, "Re-pin")."""
    m = _manifest("gov").model_copy(deep=True)
    for d in m.documents:
        if d.path in V01_IRM_PINS:
            d.doc_id, d.bytes = V01_IRM_PINS[d.path]
    return m


V01_IRM_PINS = {
    "data/gov/irm/part20/irm_20-001-001r.html":
        ("968a8c95cbe86e9f76f5a71a8e2d2002a41a4cfdb1f509460a53a5b38a8b0318", 681276),
    "data/gov/irm/part21/irm_21-004-001r.html":
        ("a6494c916809eb60c752767079309edb4f584c96270895ec7bb50ade73004a32", 626609),
    "data/gov/irm/part21/irm_21-005-001r.html":
        ("c45a720083ff5a3096239156a7d9a0cd1b9add24ca9952f42be97a560d5c199d", 416815),
    "data/gov/irm/part5/irm_05-019-001r.html":
        ("6bcaf92be7180127df477ce821e0606ff787349c622614f8d91cca498c1a071e", 1747616),
}


def test_v01_gov_items_match_the_pre_repin_snapshot():
    text = (GOV_GOLDEN_V01 / "items.jsonl").read_text(encoding="utf-8")
    items = [GoldenItem.model_validate_json(line) for line in jsonl_lines(text)]
    assert {i.snapshot for i in items} == {_v01_manifest().snapshot()}


@pytest.mark.parametrize("corpus", ["bench", "research"])
def test_local_only_golden_sets_are_pinned_by_readme(corpus):
    assert (REPO_ROOT / "golden" / corpus / "v0.1" / "README.md").is_file()


def _tracked(paths: list[str]) -> list[str]:
    git = shutil.which("git")
    if git is None or not (REPO_ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    out = subprocess.run([git, "ls-files", "--", *paths], cwd=REPO_ROOT, check=True,
                         capture_output=True, text=True).stdout
    return out.split()


@pytest.mark.parametrize("corpus", ["bench", "research"])
def test_local_only_golden_items_are_not_tracked(corpus):
    files = [f"golden/{corpus}/v0.1/{n}" for n in ("items.jsonl", "rejected.jsonl")]
    assert _tracked(files) == []
