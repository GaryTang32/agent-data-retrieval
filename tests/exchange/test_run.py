"""`adr export` and `adr import`: what they refuse, what they print, a store that moves meanwhile,
and that the imported store works. The systems themselves are in `backend_suite.py`."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from adr_store import acl, cli
from adr_store import tools as tools_mod
from adr_store.exchange import backend as frame
from adr_store.exchange import run
from adr_store.exchange.model import TABLES, ExchangeError
from adr_store.exchange.rows import full_rows
from adr_store.exchange.run import export_store, import_store
from adr_store.exchange.scope import Scope
from tests.exchange import backend_suite as bs
from tests.exchange import fixtures as fx
from tests.exchange import test_ducklake as lake  # noqa: F401  (skips without DuckDB)
from tests.store.tables_fixtures import T0

stores, copied = fx.stores, fx.copied
now = bs.now


def policy_of(m: fx.Made, tmp_path: Path) -> list[str]:
    """The options that name the access files of a fixture store."""
    file = tmp_path / "policy.json"
    file.write_bytes(m.access.policy)
    return ["--directory", str(fx.DIRECTORY), "--policy", str(file)]


def resync(m: fx.Made, tmp_path: Path) -> None:
    """A fresh access list, for a command that reads the real clock."""
    acl.sync(m.path, fx.DIRECTORY, Path(policy_of(m, tmp_path)[-1]))


def adr(capsys, *args: object) -> tuple[int, str, str]:
    try:
        code = cli.main([str(a) for a in args])
    except SystemExit as e:
        code = e.code
    out = capsys.readouterr()
    return code, out.out, out.err


# -- what is refused -------------------------------------------------------------------------------

@pytest.mark.parametrize("options", [
    [], ["--full", "--as", "user:auditor"], ["--as", "user:auditor", "--directory", "d.json"],
    ["--as", "user:auditor", "--policy", "p.json"],
    ["--as", "user:auditor", "--without-access-files"],
    ["--full", "--without-access-files", "--policy", "p.json"], ["--as", ""],
    ["--as", "user:nobody"], ["--full", "--policy", "/nowhere/policy.json"],
    ["--full"],     # the policy of the repository is not the one of this store
], ids=" ".join)
def test_a_wrong_scope_exits_2_and_writes_nothing(options, stores, copied, tmp_path, capsys):
    m = copied("gov_plain")
    resync(m, tmp_path)
    before = bs.files_and_folders(tmp_path)
    code, out, err = adr(capsys, "export", "--store", m.path, "--to", "ducklake", "--target",
                         tmp_path / "out", *options)
    assert (code, out) == (2, "") and err
    assert bs.files_and_folders(tmp_path) == before


def test_a_refused_view_says_nothing_of_the_cause(copied, tmp_path, capsys):
    """The cause can name a hidden document (`scope.REFUSED`), so it is in no output."""
    m = copied("folder")
    resync(m, tmp_path)
    doc = next((m.path / "docs").rglob("*.json"))
    doc.write_bytes(b"{}")
    capsys.readouterr()         # what making the store printed
    code, out, err = adr(capsys, "export", "--store", m.path, "--to", "ducklake", "--target",
                         tmp_path / "out", "--as", "user:auditor")
    assert (code, out) == (2, "")
    assert err.startswith("error: the store cannot be exported for one user now")
    assert doc.stem[:12] not in err and "Traceback" not in err and err.count("\n") == 1


@pytest.mark.parametrize("name", ["", "sqlite", "../run", "ducklake "])
def test_an_unknown_system_is_refused(name):
    with pytest.raises(ExchangeError, match="ducklake, iceberg, postgres"):
        frame.backend(name)


@pytest.mark.parametrize("name, library", [("ducklake", "duckdb"), ("iceberg", "pyiceberg"),
                                           ("postgres", "psycopg")])
def test_a_missing_library_is_named(name, library, stores, tmp_path, monkeypatch):
    for module in [x for x in sys.modules if x.partition(".")[0] == library]:
        monkeypatch.setitem(sys.modules, module, None)
    monkeypatch.setitem(sys.modules, library, None)
    for act in (lambda: export_store(stores("folder").path, name, str(tmp_path / "x"), Scope(None),
                                     None, clock=now),
                lambda: import_store(name, str(tmp_path / "x"), tmp_path / "new")):
        with pytest.raises(ExchangeError, match=re.escape("pip install 'adr-eval[export]'")):
            act()
    assert list(tmp_path.iterdir()) == []


def test_the_command_line_loads_no_library_of_a_target():
    code = ("import sys, adr_store.cli, adr_store.mcp_server\n"
            "print([m for m in ('duckdb', 'pyiceberg', 'psycopg', 'neo4j') if m in sys.modules])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


# -- the export ------------------------------------------------------------------------------------

def test_the_commands_print_ids_rows_and_warnings(copied, tmp_path, capsys):
    m = copied("gov_plain")
    resync(m, tmp_path)
    code, out, err = adr(capsys, "export", "--store", m.path, "--to", "ducklake", "--target",
                         tmp_path / "out", "--full", *policy_of(m, tmp_path))
    assert (code, err) == (0, "")
    rows = {t: list(r()) for t, r in full_rows(m.path, m.access).items()}
    [one] = rows["identity"]
    id_ = one["exchange_id"]
    for line in (f"exchange_id: {id_}", f"snapshot: {one['snapshot']}",
                 f"units_id: {one['units_id']}", f"documents: {len(rows['documents'])}"):
        assert re.search(rf"^ *{re.escape(line)}$", out, re.M), line
    assert re.search(r"[1-9][0-9]* of the [0-9]+ documents are not public", out)
    assert "Nothing in ducklake protects" in out and "access list" in out
    code, out, err = adr(capsys, "import", "--from", "ducklake", "--target", tmp_path / "out",
                         "--store", tmp_path / "new")
    assert (code, err) == (0, "")
    assert id_ in out and "the one that the export printed" in out
    assert f"documents: {len(rows['documents'])}" in out


def test_a_view_prints_no_id_of_the_store(copied, tmp_path, capsys):
    m = copied("gov")
    resync(m, tmp_path)
    code, out, err = adr(capsys, "export", "--store", m.path, "--to", "ducklake", "--target",
                         tmp_path / "out", "--as", "user:acme-0")
    assert (code, err) == (0, "") and "not public" not in out
    [one] = full_rows(m.path, None)["identity"]()
    held = [v for k, v in one.items() if k.endswith("_id") or k in ("snapshot", "curation")]
    assert not any(v in out for v in held if v)
    assert "user:acme-0" in out and "cannot be imported" in out


def test_an_old_access_list_is_accepted_and_its_age_is_told(stores, tmp_path):
    made = export_store(stores("folder").path, "ducklake", str(tmp_path / "out"), Scope(None), None,
                        clock=lambda: T0 + timedelta(days=9, hours=1))
    assert any("9 days" in n for n in made.notes) and any("older than" in n for n in made.notes)
    assert any("access files" in n for n in made.notes)
    fresh = export_store(stores("folder").path, "ducklake", str(tmp_path / "2"), Scope(None),
                         stores("folder").access, clock=now)
    assert not any("older than" in n or "access files" in n for n in fresh.notes)


def test_help_states_the_two_warnings(capsys):
    code, out, _ = adr(capsys, "export", "--help")
    out = " ".join(out.split())
    assert code == 0
    assert "Whoever can open it reads all of it" in out
    assert "keeps the access list of its moment" in out
    assert "They do not hold for superusers, for the role that made the export" in out


def _moving(monkeypatch, m: fx.Made, times: int) -> list[int]:
    """The stewards of the store change during each of the first `times` exports."""
    done = []

    def step(what: str) -> None:
        if "elements" in what and len(done) < times and (not done or "documents" in seen[-1]):
            done.append(1)
            (m.path / "curation").mkdir(exist_ok=True)
            (m.path / "curation" / "stewards.json").write_text(
                json.dumps({"stewards": [f"user:acme-{len(done)}"]}) + "\n")
        seen.append(what)
    seen: list[str] = []
    monkeypatch.setattr(frame, "on_write", step)
    return done


def test_a_store_that_moves_once_is_exported_again(copied, tmp_path, monkeypatch):
    m = copied("folder")
    moved = _moving(monkeypatch, m, 1)
    made = export_store(m.path, "ducklake", str(tmp_path / "out"), Scope(None), m.access, clock=now)
    assert len(moved) == 1
    assert made.exchange_id == next(full_rows(m.path, m.access)["identity"]())["exchange_id"]
    import_store("ducklake", str(tmp_path / "out"), tmp_path / "new")
    assert (tmp_path / "new/curation/stewards.json").read_text() == (
        m.path / "curation/stewards.json").read_text()


def test_a_store_that_moves_twice_is_not_exported(copied, tmp_path, monkeypatch):
    m = copied("folder")
    moved = _moving(monkeypatch, m, 2)
    with pytest.raises(ExchangeError, match="changed while it was exported"):
        export_store(m.path, "ducklake", str(tmp_path / "out"), Scope(None), m.access, clock=now)
    assert len(moved) == 2 and not (tmp_path / "out").exists()


def test_a_store_whose_move_was_stopped_names_the_command(copied, tmp_path):
    m = copied("gov")
    (m.path / "curation" / "journal.json").write_text("{}")
    with pytest.raises(ExchangeError, match="adr curate apply"):
        export_store(m.path, "ducklake", str(tmp_path / "out"), Scope(None), m.access, clock=now)
    assert not (tmp_path / "out").exists()


# -- the import ------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def out(stores, tmp_path_factory) -> Path:
    """The folder store in DuckLake; not to be written to."""
    m, place = stores("folder"), tmp_path_factory.mktemp("lake") / "out"
    export_store(m.path, "ducklake", str(place), Scope(None), m.access, clock=now)
    return place


@pytest.mark.parametrize("there", ["a file", "a full directory", "a link", "access files",
                                   "a dangling link", "no parent"])
def test_a_store_that_exists_is_not_written_to(there, out, tmp_path):
    new, mine = tmp_path / "new", tmp_path / "mine"
    mine.mkdir()
    if there == "a file":
        new.write_text("mine")
    elif there == "a full directory":
        new.mkdir()
        (new / "f").write_text("mine")
    elif there == "a link":
        new.symlink_to(mine)
    elif there == "a dangling link":
        new.symlink_to(tmp_path / "nowhere")
    elif there == "access files":
        (tmp_path / "new-access").mkdir()
    else:
        new = tmp_path / "no" / "new"
    before = bs.files_and_folders(tmp_path)
    with pytest.raises(ExchangeError):
        import_store("ducklake", str(out), new)
    assert bs.files_and_folders(tmp_path) == before


def test_an_empty_directory_becomes_the_store_or_stays(out, tmp_path):
    new = tmp_path / "new"
    new.mkdir()
    with pytest.raises(ExchangeError):
        import_store("ducklake", str(tmp_path / "nothing"), new)
    assert list(tmp_path.iterdir()) == [new] and not list(new.iterdir())
    import_store("ducklake", str(out), new)
    assert (new / "HEAD").is_file()


def test_a_store_inside_the_export_is_refused(out, tmp_path):
    shutil.copytree(out, tmp_path / "out")
    before = bs.files_and_folders(tmp_path)
    with pytest.raises(ExchangeError, match="inside the export"):
        import_store("ducklake", str(tmp_path / "out"), tmp_path / "out" / "new")
    assert bs.files_and_folders(tmp_path) == before


def test_what_appears_at_the_target_meanwhile_stays(out, tmp_path, monkeypatch):
    """Another program makes NEW or NEW-access during the import: nothing of it is lost."""
    for name in ("new", "new-access"):
        base = tmp_path / f"for-{name}"
        base.mkdir()

        def step(what: str, base=base, name=name) -> None:
            if "store_files" in what:
                (base / name).mkdir()
                (base / name / "f").write_text("mine")
        monkeypatch.setattr(frame, "on_write", step)
        with pytest.raises(ExchangeError):
            import_store("ducklake", str(out), base / "new")
        assert bs.files_and_folders(base) == {name: None, f"{name}/f": b"mine"}


def test_a_folder_store_has_only_the_commands_that_apply(out, stores, tmp_path):
    new = tmp_path / "it's new"
    got = import_store("ducklake", str(out), new)
    [sync] = got.next_commands      # no index was made of the folder, and it has no units
    assert shlex.split(sync) == ["adr", "acl", "sync", "--store", str(new), "--directory",
                                 f"{new}-access/directory.json", "--policy",
                                 f"{new}-access/policy.json"]


def test_an_export_without_access_files_says_so(stores, tmp_path):
    m = stores("folder")
    export_store(m.path, "ducklake", str(tmp_path / "out"), Scope(None), None, clock=now)
    got = import_store("ducklake", str(tmp_path / "out"), tmp_path / "new")
    assert got.next_commands == () and not (tmp_path / "new-access").exists()
    assert any("adr acl sync" in n for n in got.notes)


@pytest.mark.parametrize("change", [
    {"system": "p1-struct; rm -rf ~"}, {"system": ["p1-struct"]}, {"w_bc": "1 $(id)"},
    {"w_bc": True}, {"lexical_only": "no"}, {"lexical_only": False, "w": "0.5`id`"},
    {"lexical_only": False, "w": 7}, {"lexical_only": False, "w": True}])
def test_a_setting_that_is_none_does_not_reach_a_command(change):
    """The settings have no hash of their own, and the owner is asked to run what is printed."""
    good = {"system": "p1-struct-bc", "lexical_only": True, "w": None, "w_bc": 2}
    new = Path("/x/new")
    assert run.index_command(new, json.dumps(good)) == (
        "adr index /x/new --system p1-struct-bc --w-bc 2 --lexical-only")
    assert run.index_command(new, json.dumps(good | {"lexical_only": False, "w": 0.7})) == (
        "adr index /x/new --system p1-struct-bc --w-bc 2 --weight 0.7")
    assert run.index_command(new, json.dumps(good | change)) is None
    assert run.index_command(new, "[]") is None


def test_the_imported_store_answers_as_the_original(copied, tmp_path, capsys):
    """After the commands that the import prints, without a change to them."""
    m, new = copied("gov"), tmp_path / "new"
    made = export_store(m.path, "ducklake", str(tmp_path / "out"), Scope(None), m.access, clock=now)
    got = import_store("ducklake", str(tmp_path / "out"), new)
    assert got.exchange_id == made.exchange_id
    kinds = [shlex.split(c)[1:3] for c in got.next_commands]
    assert kinds == [["index", str(new)], ["units", "pin"], ["acl", "sync"]]
    for command in got.next_commands:
        assert cli.main(shlex.split(command)[1:]) == 0
    assert cli.main(["units", "pin", "--store", str(m.path)]) == 0
    resync(m, tmp_path)
    capsys.readouterr()
    assert _answers(new, capsys) == _answers(m.path, capsys)


def _answers(store: Path, capsys) -> list:
    t = tools_mod.Tools(store)
    out = [t.search("drawbridge", top=20).to_dict(),
           t.rule_lookup(rule_id="33 CFR 117.31").to_dict(),
           t.rule_lookup("open signal").to_dict(), t.procedure_lookup("replace a tag").to_dict()]
    assert out[0]["hits"] and out[1]["cards"]
    for args in (["sql", "SELECT * FROM drawbridge_bridges"], ["audit"],
                 ["audit", "--as", "user:auditor"]):
        assert cli.main([*args, "--store", str(store), "--json"]) == 0
        out.append(json.loads(capsys.readouterr().out))
    return out


def test_every_table_is_a_step_of_the_import(out, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(frame, "on_write", seen.append)
    import_store("ducklake", str(out), tmp_path / "new")
    assert all(any(t in s for s in seen) for t in TABLES)
