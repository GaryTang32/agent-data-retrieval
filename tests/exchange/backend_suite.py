"""What every target system of `adr export` must do: one class of tests, which the test file of a
backend subclasses. A backend gives it a `target` and three ways to look at and change what is in
the system without `adr` (`holds`, `fill`, `change`); everything else is the same for all."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest

from adr_store.exchange import backend as frame
from adr_store.exchange.layout import full_files
from adr_store.exchange.model import TABLES, ExchangeError, Row, Table, canon
from adr_store.exchange.rows import full_rows
from adr_store.exchange.run import ExportResult, export_store, import_store
from adr_store.exchange.scope import Scope
from tests.exchange import fixtures as fx
from tests.exchange import stops
from tests.store.tables_fixtures import REPO, T0

KINDS = ("value", "missing", "extra")
CHANGES = [(t, KINDS[n % 3]) for n, t in enumerate(TABLES)]
NAMES = ["it's dou\"ble", "x'; DROP TABLE documents; --", "[a-c]* {a,b}", "a?b=c", "#1 50%41",
         "back\\slash $HOME", "\u00fcn\u00ef\U0001f309 two\nlines", "-start"]


def required() -> bool:
    """Whether a missing library or server is a failure (in CI), not a skip."""
    return os.environ.get("ADR_REQUIRE_EXPORT") == "1"


def lacking(what: str) -> None:
    """For a test file whose system is not here."""
    if required():
        raise RuntimeError(f"{what} is missing, and ADR_REQUIRE_EXPORT=1 asks for it")
    pytest.skip(f"{what} is missing", allow_module_level=True)


def needs(*libraries: str) -> None:
    for name in libraries:
        if find_spec(name) is None:
            lacking(name)


def now() -> datetime:
    """A minute after the access lists of the fixture stores were made."""
    return T0 + timedelta(minutes=1)


def files_and_folders(path: Path) -> dict[str, bytes | None]:
    return {p.relative_to(path).as_posix(): p.read_bytes() if p.is_file() else None
            for p in sorted(path.rglob("*"))}


def by_key(t: Table, rows: list[Row]) -> list[str]:
    """The rows in one order, as text: `1 == 1.0` and `0.0 == -0.0`, and their texts differ."""
    return sorted(repr([(c.name, r[c.name]) for c in t.columns]) for r in rows)


def with_change(t: Table, rows: list[Row], kind: str) -> tuple[Row | None, Row | None]:
    """(the row to take out, the row to put in) for one change of the table."""
    if kind == "missing" and rows:
        return rows[-1], None
    if kind == "value" and rows:
        old = rows[0]
        c = next((c for c in t.columns if c.name not in t.key), t.columns[-1])
        return old, old | {c.name: other(c.type, old[c.name])}
    if rows:
        c = next(c for c in t.columns if c.name == t.key[-1])
        return None, rows[0] | {c.name: other(c.type, rows[0][c.name])}
    return None, {c.name: None if c.null else other(c.type, None) for c in t.columns}


def other(type_: str, value: Any) -> Any:
    return {"text": f"{value}x", "int": (value or 0) + 1 if type_ == "int" else None,
            "float": 0.25 if value != 0.25 else 0.5, "bool": not value, "date": "1999-12-31",
            "json": canon({"x": str(value)}), "bytes": b"other"}[type_]


class BackendSuite:
    name: str                       # the backend's
    libraries: tuple[str, ...]      # the packages that it loads, for `stops.py`
    # The import writes the same files in the same order for all: one backend tests each step.
    kills_each_import_step = False

    # -- what a backend's test file gives

    @classmethod
    def jobs_runner(cls, run: Callable[[list[dict]], list[tuple[int, str]]]) -> Callable:
        """How the jobs of `in_processes` are run: as they are, several at once."""
        return run

    @pytest.fixture(scope="class")
    @classmethod
    def target(cls) -> Callable[..., str]:
        """`target()`: a new place for an export each time; `target(name)`: one of that name."""
        raise NotImplementedError

    def holds(self, target: str) -> Any:
        """All that is at the place, to compare; None when there is no such place."""
        raise NotImplementedError

    def fill(self, target: str) -> None:
        """Make the place and put one thing there that is not of an export."""
        raise NotImplementedError

    def change(self, target: str, table: Table, rows: list[Row], old: Row | None, new: Row | None
               ) -> None:
        """Take the row `old` out of the table, which holds `rows`, and put `new` in, with the
        system's own means."""
        raise NotImplementedError

    def neighbours(self, target: str) -> Any:
        """The names of all places beside this one, itself included."""
        raise NotImplementedError

    def copy(self, exported: Callable[[str], tuple[str, ExportResult]], name: str,
             target: Callable[..., str]) -> str:
        """An export of the fixture store that the test may change."""
        raise NotImplementedError

    # -- helpers

    @pytest.fixture(scope="class")
    @classmethod
    def exported(cls, stores, target) -> Callable[[str], tuple[str, ExportResult]]:
        """`exported(store)`: a full export of the store, made once; not to be written to."""
        made: dict[str, tuple[str, ExportResult]] = {}

        def of(name: str) -> tuple[str, ExportResult]:
            if name not in made:
                place = target()
                made[name] = place, cls.export(stores(name), place)
            return made[name]
        return of

    @classmethod
    def export(cls, m: fx.Made, place: str) -> ExportResult:
        return export_store(m.path, cls.name, place, Scope(None), m.access, clock=now)

    def read(self, place: str, *tables: str) -> dict[str, list[Row]]:
        reader = frame.backend(self.name).open(place)
        try:
            return {t: list(reader.rows(TABLES[t])) for t in tables or TABLES}
        finally:
            reader.close()

    def refused(self, place: str, tmp_path: Path, match: str | None = None) -> str:
        """The import is refused and leaves nothing; its message."""
        before = files_and_folders(tmp_path)
        with pytest.raises(ExchangeError, match=match) as e:
            import_store(self.name, place, tmp_path / "new")
        assert files_and_folders(tmp_path) == before
        return str(e.value)

    # -- the tests

    @pytest.mark.parametrize("name", fx.STORES)
    def test_full_round_trip(self, name, stores, exported, tmp_path):
        m, (place, made) = stores(name), exported(name)
        got = import_store(self.name, place, tmp_path / "new")
        files = full_files(m.path)
        assert fx.files_under(tmp_path / "new") == {p: (m.path / p).read_bytes() for p in files}
        assert fx.files_under(tmp_path / "new-access") == {
            "directory.json": m.access.directory, "policy.json": m.access.policy}
        assert {p.name for p in tmp_path.iterdir()} == {"new", "new-access"}
        assert (got.exchange_id, got.ids, got.rows) == (made.exchange_id, made.ids, made.rows)

    @pytest.mark.parametrize("name", ["awkward", "gov"])
    def test_awkward_values_come_back_equal(self, name, stores, exported):
        m, got = stores(name), self.read(exported(name)[0])
        for t, rows in full_rows(m.path, m.access).items():
            if t != "export":
                assert by_key(TABLES[t], got[t]) == by_key(TABLES[t], list(rows())), t

    def test_numbers_and_long_texts_come_back_equal(self, target, monkeypatch):
        """Values that no fixture store has, in more than one batch."""
        monkeypatch.setattr(frame, "BATCH_BYTES", 3_000_000)
        t = TABLES["elements"]
        text = fx.AWKWARD + "\U0010ffff\x7f\x01"
        row = {"element_id": "", "doc_id": "d", "parent_id": None, "order": 0, "type": "",
               "level": None, "title": None, "start": 0, "end": 0, "page": None,
               "confidence": 1.0, "text_sha256": "NULL", "rest": "{}"}
        rows = [row | {"element_id": f"e{n}"} | x for n, x in enumerate((
            {}, {"title": ""}, {"title": "\x00"}, {"title": "NULL"}, {"title": text * 50_000},
            {"title": "x" * 4_000_000}, {"title": "\\N'\"\\x00"}, {"title": " \n"},
            {"start": -2**63, "end": 2**63 - 1}, {"start": 2**53 + 1}, {"confidence": -0.0},
            {"confidence": 5e-324}, {"confidence": 1.7976931348623157e308},
            {"confidence": 0.1 + 0.2}, {"rest": canon({"a": [1, 1.0, None, "\x00"]})}))]
        place = target()
        writer = frame.backend(self.name).create(place)
        days = TABLES["validity"]
        dated = [{c.name: None if c.null else "x" for c in days.columns} | {
            "doc_id": d, "valid_from": d, "provenance": "{}"}
            for d in ("0001-01-01", "1582-10-10", "1970-01-01", "9999-12-31")]
        files = TABLES["store_files"]
        raw = [{"path": str(n), "bytes": b} for n, b in enumerate((
            b"", b"\x00", bytes(range(256)) * 20_000, b"\\x00"))]
        try:
            for table, given in ((t, rows), (days, dated), (files, raw)):
                assert writer.write(table, iter(given)) == len(given)
            writer.finish(finished())
            got = self.read(place, t.name, days.name, files.name)
            assert by_key(t, got[t.name]) == by_key(t, rows)
            assert by_key(days, got[days.name]) == by_key(days, dated)
            assert by_key(files, got[files.name]) == by_key(files, raw)
        except BaseException:
            writer.abort()
            raise

    @pytest.mark.parametrize("name", ["gov", "folder"])
    def test_same_exchange_id_as_the_rows(self, name, stores, exported, target):
        m = stores(name)
        want = next(iter(full_rows(m.path, m.access)["identity"]()))["exchange_id"]
        assert exported(name)[1].exchange_id == want == self.export(m, target()).exchange_id

    def test_an_empty_table_comes_back_empty(self, exported):
        got = self.read(exported("folder")[0], "units", "proposals", "base_edges", "documents")
        assert got["units"] == got["proposals"] == got["base_edges"] == [] != got["documents"]

    def test_the_export_row_says_what_protects_the_target(self, exported):
        [row] = self.read(exported("folder")[0], "export")["export"]
        assert (row["complete"], row["scope"], row["access_enforced"]) == (
            True, "full", frame.backend(self.name).enforces_access)

    def test_a_target_that_holds_anything_is_refused_and_untouched(self, stores, exported, target):
        place = target()
        self.fill(place)
        for held in (place, exported("folder")[0]):
            before = self.holds(held)
            assert before is not None
            with pytest.raises(ExchangeError, match="nothing that exists is overwritten"):
                self.export(stores("folder"), held)
            assert self.holds(held) == before

    def test_a_target_that_is_no_export_is_refused(self, target, tmp_path):
        place = target()
        self.refused(place, tmp_path)
        assert self.holds(place) is None
        self.fill(place)
        before = self.holds(place)
        self.refused(place, tmp_path)
        assert self.holds(place) == before

    @pytest.mark.parametrize("name", NAMES)
    def test_a_name_with_quotes_and_sql_is_a_name_or_refused(self, name, stores, target, tmp_path):
        place = target(name)
        before = self.neighbours(place)
        try:
            self.export(stores("folder"), place)
        except ExchangeError:
            assert self.neighbours(place) == before
            return
        assert self.neighbours(place) - before == {name}
        import_store(self.name, place, tmp_path / "new")

    def steps(self, act: Callable[[], object]) -> list[str]:
        """The write steps of a whole export or import."""
        seen: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(frame, "on_write", seen.append)
            act()
        return seen

    @pytest.fixture(scope="class")
    @classmethod
    def in_processes(cls, stores, tmp_path_factory
                     ) -> Iterator[Callable[[list[dict]], list[tuple[int, str]]]]:
        """Run jobs (`stops.py`), each in a process of its own; exit codes and messages. An export
        is of the store `folder`."""
        m, tmp = stores("folder"), tmp_path_factory.mktemp("processes")
        (tmp / "directory.json").write_bytes(m.access.directory)
        (tmp / "policy.json").write_bytes(m.access.policy)
        frame.backend(cls.name)
        with open(tmp / "stderr", "w+") as err, subprocess.Popen(
                [sys.executable, "-W", "error", "-m", "tests.exchange.stops"], cwd=REPO, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err) as server:
            print(json.dumps({
                "backend": cls.name, "store": str(m.path),
                "access": [str(tmp / "directory.json"), str(tmp / "policy.json")],
                "now": now().isoformat(),
                # all that an export has loaded here by now, so that no child loads it again
                "modules": sorted(m for m, x in sys.modules.items() if x is not None and
                                  m.partition(".")[0] in ("adr_store", *cls.libraries))}),
                  file=server.stdin, flush=True)

            def run(jobs: list[dict]) -> list[tuple[int, str]]:
                print(json.dumps(jobs), file=server.stdin, flush=True)
                lines = [server.stdout.readline() for _ in jobs]
                assert all(lines), (tmp / "stderr").read_text()[-3000:]
                out = {n: (code, said) for n, code, said in map(json.loads, lines)}
                return [out[n] for n in range(len(jobs))]
            yield cls.jobs_runner(run)

    @staticmethod
    def stops(steps: list[str], kill_at_each: bool = True) -> list[dict]:
        """A kill at each step. An error at every fifth, and at the last three, which differ: what
        cleans up after it does not depend on the table."""
        n = len(steps)
        some = [i for i in range(n) if i % 5 == 0 or i >= n - 3]
        return [{"how": "kill", "step": i} for i in (range(n) if kill_at_each else some)] + [
            {"how": "raise", "step": i} for i in some]

    def test_a_stop_before_each_write_step_leaves_no_importable_export(self, stores, target,
                                                                       in_processes, tmp_path):
        m = stores("folder")
        steps = self.steps(lambda: self.export(m, target()))
        assert len(steps) > len(TABLES) and len(set(steps)) > len(TABLES)
        jobs = [{"what": "export", "place": target()} | s for s in self.stops(steps)]
        ended = in_processes(jobs)
        for job, (code, _) in zip(jobs, ended, strict=True):
            assert code == (stops.KILLED if job["how"] == "kill" else stops.RAISED), job
            assert job["how"] == "kill" or self.holds(job["place"]) is None, job
        killed = [j["place"] for j in jobs if j["how"] == "kill"]
        news = tmp_path / "news"
        news.mkdir()
        for code, said in in_processes([
                {"what": "import", "how": "run", "place": p, "new": str(news / str(n))}
                for n, p in enumerate(killed)]):
            assert code == stops.RAISED and said.startswith("ExchangeError: "), said
        assert list(news.iterdir()) == []
        left = [p for p in killed if self.holds(p) is not None]
        for p in left[:1] + left[-1:]:      # the owner clears it: nothing is written over
            before = self.holds(p)
            with pytest.raises(ExchangeError, match="nothing that exists is overwritten"):
                self.export(m, p)
            assert self.holds(p) == before

    def test_a_stop_during_import_leaves_no_store(self, exported, in_processes, tmp_path):
        place, _ = exported("folder")
        steps = self.steps(lambda: import_store(self.name, place, tmp_path / "whole"))
        assert len(steps) > len(TABLES)
        for how in ("raise", "kill"):
            (tmp_path / how).mkdir()
        jobs = [{"what": "import", "place": place, "new": str(tmp_path / s["how"] / str(s["step"]))}
                | s for s in self.stops(steps, self.kills_each_import_step)]
        for job, (code, _) in zip(jobs, in_processes(jobs), strict=True):
            assert code == (stops.KILLED if job["how"] == "kill" else stops.RAISED), job
        assert list((tmp_path / "raise").iterdir()) == []
        left = {p.name for p in (tmp_path / "kill").iterdir()}
        assert left and not left & {str(n) for n in range(len(steps))}
        # stopped between the two last steps: the access files are there and no store is
        last = tmp_path / "kill" / str(len(steps) - 1)
        assert Path(f"{last}-access").is_dir()
        with pytest.raises(ExchangeError, match="-access"):
            import_store(self.name, place, last)

    @pytest.fixture(scope="class")
    @classmethod
    def after_changes(cls, stores, exported, target, in_processes, tmp_path_factory
                      ) -> dict[tuple[str, str], str]:
        """For each of `CHANGES`, what the import of such an export said. All at once, since the
        imports can run beside each other."""
        self, m = cls(), stores("gov")
        rows = {t: list(r()) for t, r in full_rows(m.path, m.access).items()}
        rows["export"] = self.read(exported("gov")[0], "export")["export"]
        places = [self.copy(exported, "gov", target) for _ in CHANGES]

        def change(place: str, table: str, kind: str) -> None:
            t = TABLES[table]
            self.change(place, t, rows[table], *with_change(t, rows[table], kind))
        with ThreadPoolExecutor(4) as pool:
            for done in [pool.submit(change, p, *c) for p, c in zip(places, CHANGES, strict=True)]:
                done.result()
        news = tmp_path_factory.mktemp("changes")
        ended = in_processes([
            {"what": "import", "how": "run", "place": p, "new": str(news / str(n))}
            for n, p in enumerate(places)])
        assert list(news.iterdir()) == []
        return {c: said if code == stops.RAISED else f"exit code {code}"
                for c, (code, said) in zip(CHANGES, ended, strict=True)}

    @pytest.mark.parametrize("table, kind", CHANGES, ids=lambda x: x)
    def test_one_changed_missing_or_extra_row_is_refused(self, table, kind, after_changes):
        why = after_changes[table, kind]
        assert why.startswith(f"ExchangeError: {table}: "), why
        assert "outside" not in why and "adr does not write" not in why

    def test_an_export_that_is_not_complete_is_refused(self, exported, target, tmp_path):
        place = self.copy(exported, "folder", target)
        [row] = self.read(place, "export")["export"]
        self.change(place, TABLES["export"], [row], row, row | {"complete": False})
        self.refused(place, tmp_path, "not complete")

    @pytest.mark.parametrize("version", ["2.0", "1"])
    def test_another_major_version_is_refused(self, version, exported, target, tmp_path):
        place = self.copy(exported, "folder", target)
        [row] = self.read(place, "export")["export"]
        self.change(place, TABLES["export"], [row], row, row | {"format_version": version})
        self.refused(place, tmp_path, "reads 1.x")

    def test_a_view_cannot_be_imported(self, stores, target, tmp_path):
        place = target()
        made = export_store(stores("gov").path, self.name, place, Scope("user:auditor"), None,
                            clock=now)
        assert made.rows["units"] and not any(TABLES[t].rule == "owner" for t in made.rows
                                              if t != "identity")
        self.refused(place, tmp_path, "only a full export")


def finished() -> Row:
    """For an export of a few tables only, which a full one cannot be."""
    return {"format_version": "1.0", "scope": "view", "corpus": None, "acl_synced_at": "x",
            "access_enforced": False, "complete": True}


class FolderSuite(BackendSuite):
    """The tests of a system whose export is a directory."""

    catalog: str        # the file in it that says what the export holds

    @pytest.fixture(scope="class")
    @classmethod
    def target(cls, tmp_path_factory) -> Callable[..., str]:
        base, count = tmp_path_factory.mktemp(cls.name), iter(range(10**6))

        def of(name: str | None = None) -> str:
            folder = base / str(next(count))
            folder.mkdir()
            return str(folder / (name or "export"))
        return of

    def holds(self, target: str) -> Any:
        return files_and_folders(Path(target)) if os.path.lexists(target) else None

    def fill(self, target: str) -> None:
        Path(target).mkdir()
        (Path(target) / "notes.txt").write_text("mine")

    def neighbours(self, target: str) -> Any:
        return {p.name for p in Path(target).parent.iterdir()}

    def copy(self, exported, name, target) -> str:
        place = target()
        shutil.copytree(exported(name)[0], place)
        return place

    def test_a_moved_copy_can_be_imported(self, stores, exported, target, tmp_path):
        """Moved, and the place it was written at is gone, or holds something else now."""
        m, first = stores("folder"), self.copy(exported, "folder", target)
        place = target("it's [moved] #1")
        written = target()
        self.export(m, written)
        shutil.move(written, place)
        import_store(self.name, place, tmp_path / "new")
        shutil.copytree(first, written)
        for f in Path(written).rglob("*"):
            if f.is_file():
                f.write_bytes(b"damaged")
        import_store(self.name, place, tmp_path / "again")
        assert fx.files_under(tmp_path / "again") == fx.files_under(tmp_path / "new")

    def test_an_import_does_not_change_the_export(self, exported, target, tmp_path):
        place = self.copy(exported, "folder", target)
        before = self.holds(place)
        import_store(self.name, place, tmp_path / "new")
        assert self.holds(place) == before

    def test_an_empty_directory_is_a_target_and_stays_after_a_failure(self, stores, target,
                                                                      monkeypatch):
        place = target()
        Path(place).mkdir()

        def stop(what: str) -> None:
            raise RuntimeError("no more room")
        monkeypatch.setattr(frame, "on_write", stop)
        with pytest.raises(ExchangeError, match="no more room"):
            self.export(stores("folder"), place)
        assert self.holds(place) == {}
        monkeypatch.setattr(frame, "on_write", None)
        self.export(stores("folder"), place)

    def test_what_others_put_into_the_target_stays_after_a_failure(self, stores, target,
                                                                   monkeypatch):
        place = target()

        def stop(what: str) -> None:
            if "units" in what:
                (Path(place) / "notes.txt").write_text("mine")
                raise KeyboardInterrupt
        monkeypatch.setattr(frame, "on_write", stop)
        with pytest.raises(KeyboardInterrupt):
            self.export(stores("folder"), place)
        assert self.holds(place) == {"notes.txt": b"mine"}

    @pytest.mark.parametrize("what", ["the directory", "the catalog", "a data file", "a folder"])
    def test_a_link_in_an_export_is_refused(self, what, exported, target, tmp_path):
        """A copy with links could make the import read files elsewhere."""
        place = Path(self.copy(exported, "folder", target))
        linked = {"the directory": place, "the catalog": place / self.catalog,
                  "a data file": next(place.rglob("*.parquet")), "a folder": place / "data"}[what]
        away = place.parent / "away"
        shutil.move(linked, away)
        linked.symlink_to(away)
        self.refused(str(place), tmp_path, "link")

    def test_a_target_inside_the_store_is_refused(self, copied):
        m = copied("folder")
        before = files_and_folders(m.path)
        with pytest.raises(ExchangeError, match="inside the store"):
            self.export(m, str(m.path / "export"))
        assert files_and_folders(m.path) == before

    def test_a_target_without_a_parent_is_refused(self, stores, target):
        place = Path(target()) / "deeper"
        with pytest.raises(ExchangeError, match="no directory"):
            self.export(stores("folder"), str(place))
        assert not place.parent.exists()
