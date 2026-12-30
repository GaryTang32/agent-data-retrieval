"""Stores and options for the tests of the Phase 6 criteria (`tests/test_probes_curation.py`,
`tests/test_phase6.py`): the audited fixture stores of `tests.store.curation_fixtures` with access
lists that hide some documents from each tenant, and gold cases that fit them. No model is
called."""

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from adr_eval import phase6, runner
from adr_eval.cache import Cache
from adr_eval.golden import graph as graph_golden
from adr_eval.llm import CachedStubClient
from adr_eval.models import write_items
from adr_eval.probes.curation_setup import AS_OF, Options
from adr_eval.probes.curation_unchanged import code_id
from adr_store import acl
from adr_store.curation import config as curation_config
from adr_store.curation import state
from adr_store.store import Store
from adr_store.units import index as ui
from tests.store import curation_fixtures as cx
from tests.store import test_curation_apply as ta
from tests.store import units_fixtures as uf
from tests.store.test_graph_gate import ONE_EACH_GOV, cases

TENANTS = ("tenant:acme", "tenant:globex", "tenant:initech")


def _access(path: Path) -> tuple[Path, Path]:
    """A directory and a policy under which every seventh source is public and each other one is of
    one tenant, and the access lists synced from them. The versions of a source are together."""
    store = Store.open(path)
    chain = {d: ids[0] for ids in acl.chains(store).values() for d in ids}
    sources = {d: chain.get(d, d) for d in store.doc_ids()}
    number = {x: k for k, x in enumerate(sorted(set(sources.values())))}
    policy = acl.default_policy().model_copy(update={
        "buckets": [acl.Bucket(below=100, access="public")],
        "rules": [acl.AttributeRule(match=acl.RuleMatch(uri_prefix=store.source(d).uri),
                                    access=[TENANTS[number[x] % 3]])
                  for d, x in sources.items() if number[x] % 7 != 1]})
    directory, file = path.with_name("directory.json"), path.with_name("policy.json")
    directory.write_bytes(acl.DIRECTORY_PATH.read_bytes())
    file.write_text(acl.render_config(policy), encoding="utf-8")
    acl.sync(path, directory, file)
    return directory, file


@pytest.fixture(scope="session")
def probe_stores(tmp_path_factory):
    """`stores(name)`: (path, options) of an audited fixture store, made once and only read."""
    made: dict[str, tuple[Path, Options]] = {}

    def stores(name: str) -> tuple[Path, Options]:
        if name not in made:
            path = tmp_path_factory.mktemp("probe-store") / name
            with pytest.MonkeyPatch.context() as mp:
                tuning = path.with_name("tuning.json")
                for corpus in ui.CORPUS_TYPES:
                    ui.write_tuning(corpus, ui.default_tuning(corpus), tuning)
                mp.setenv(ui.TUNING_ENV, str(tuning))
                (cx.make_drawbridge if name == "drawbridge" else lambda p: cx.make_audited(
                    p, name))(path)
                directory, policy = (acl.DIRECTORY_PATH, acl.POLICY_PATH
                                     ) if name == "drawbridge" else _access(path)
                mp.setattr(graph_golden, "GOV_TEMPLATES", ONE_EACH_GOV)
                drawn = cases(path) if name == "gov" else []
            made[name] = path, Options(
                n=2, removed=4, leaks=100, callers=4, tuning="lexical", directory=directory,
                policy=policy, gov_config=uf.UNITS_GOV_CONFIG, gold=_gold(name, path, drawn),
                start=Start(path.with_name(f"{path.name}-llm")),
                golden=path.with_name("v02.jsonl") if name == "gov" else None,
                # the code of today stands in for that of before; a change is patched in, and so in
                # this process only
                before_src=runner.REPO_ROOT, before_id=code_id(runner.REPO_ROOT))
        return made[name]

    return stores


@dataclass(frozen=True)
class Gold:
    """The gold arguments of `apply_set` for a fixture store. The processes of R2 get it pickled."""

    items: Path | None      # the golden file, of gov
    drawn: list

    def __call__(self, copy: Path) -> dict:
        if self.items is None:
            return {"unit_cases": [], "unit_hit": None, "graph_cases": [], "retrieval": None}
        return {"unit_cases": ta.GOV_CASES, "unit_hit": ta.live_hit, "graph_cases": self.drawn,
                "retrieval": phase6.retrieval_lost(copy, self.items, AS_OF)}


def _gold(name: str, path: Path, drawn: list) -> Gold:
    if name != "gov":
        return Gold(None, [])
    items = path.with_name("v02.jsonl")
    write_items(items, [
        ta._dev_item(path, "v02-1", cx.DOC_NEW, "open promptly and fully for",
                     "drawbridges open promptly and fully for the passage of vessels")])
    return Gold(items, drawn)


@dataclass(frozen=True)
class Start:
    """What `probe_env` patches here, in a process that a probe starts."""

    llm: Path

    def __call__(self) -> None:
        state.os.fsync = lambda fd: None
        runner.make_client = lambda *a, **kw: _replayed(self.llm)


def _replayed(llm: Path) -> CachedStubClient:
    def no_call(system, user, repeat):
        raise AssertionError("a probe made a model call")

    return CachedStubClient("stub", Cache(llm), no_call)


@pytest.fixture
def probe_env(monkeypatch, probe_stores, tmp_path_factory):
    """`use(name)`: (path, options) of a store for one test. Nothing is synced to disk, builds with
    a model pass replay the cached replies of the store, and an audit of the gov store reads its
    golden file, which is written to a temporary directory whoever uses this."""
    monkeypatch.setattr(state.os, "fsync", lambda fd: None)
    monkeypatch.setattr(curation_config, "GOLDEN_ROOT", tmp_path_factory.mktemp("golden-probe"))

    def use(name: str) -> tuple[Path, Options]:
        path, opts = probe_stores(name)
        monkeypatch.setattr(runner, "make_client", lambda *a, **kw: _replayed(opts.start.llm))
        if name == "gov":
            golden = curation_config.GOLDEN_ROOT / "golden" / "gov" / "v0.2"
            golden.mkdir(parents=True, exist_ok=True)
            (golden / "items.jsonl").write_bytes(path.with_name("v02.jsonl").read_bytes())
        return path, opts

    return use


def run_pair(root: Path, system: str, **changes) -> tuple[Path, Path]:
    """The directories of two test runs of a system on gov-rules with the same rows but for the
    handle; `changes` are of the second's rows."""
    out = []
    for name, own in (("before", {}), ("after", changes)):
        d = root / f"{system}-{name}"
        d.mkdir(parents=True)
        (d / "p4.json").write_text(json.dumps({
            "config": {"run_id": d.name, "corpus": "gov", "system": system, "split": "test",
                       "golden_sha256": "a", "caller": "user:auditor"},
            "rows": [{"item_id": f"i{k}", "ranked": ["x", "y"], "handle": name} | own
                     for k in range(2)]}))
        out.append(d)
    return out[0], out[1]


def listed(scratch: Path, criterion: str, corpus: str) -> list[dict]:
    return json.loads((scratch / f"{criterion}-{corpus}" / "failures.json").read_bytes())
