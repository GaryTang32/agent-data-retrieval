"""A PostgreSQL server for the tests, started once and stopped at the end. It listens on a socket in
a directory of its own and nowhere else. The server refuses to run as root, so it then runs as the
user `postgres`."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.exchange import backend_suite as bs

BIN = Path("/usr/lib/postgresql/16/bin")
OWNER, SUPERUSER, DATABASE = "adr_owner", "adr_super", "adr"
PASSWORD = "Tr0ub4dor-and-3"


@dataclass(frozen=True)
class Server:
    socket: str

    @property
    def env(self) -> dict[str, str]:
        """The settings with which `adr` reaches it, as an ordinary role that owns the database."""
        return {"PGHOST": self.socket, "PGDATABASE": DATABASE, "PGUSER": OWNER}

    def connect(self, role: str = OWNER, database: str = DATABASE):
        import psycopg

        return psycopg.connect(host=self.socket, dbname=database, user=role, autocommit=True)


@contextmanager
def server() -> Iterator[Server]:
    # a socket's path has at most 107 bytes, and that of pytest's directories can be longer
    base = Path(tempfile.mkdtemp(prefix="adr-pg-", dir="/tmp"))
    who: dict = {}
    if os.geteuid() == 0:
        shutil.chown(base, "postgres", "postgres")
        who = {"user": "postgres", "group": "postgres", "extra_groups": []}

    def run(*command: object) -> None:
        # the output goes to a file: the server would hold a pipe open
        with open(base.with_name(f"{base.name}.log"), "a+") as log:
            done = subprocess.run([str(c) for c in command], cwd="/", stdin=subprocess.DEVNULL,
                                  stdout=log, stderr=log, timeout=60,
                                  env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}, **who)
            log.seek(0)
            assert done.returncode == 0, log.read()[-3000:]
    data = base / "data"
    try:
        run(BIN / "initdb", "-D", data, "-A", "trust", "-U", SUPERUSER, "-E", "UTF8", "--no-sync")
        hba = data / "pg_hba.conf"
        hba.write_text(f"local all with_password scram-sha-256\n{hba.read_text()}")
        run(BIN / "pg_ctl", "-D", data, "-w", "-l", data / "log", "-o",
            f"-k {base} -c listen_addresses= -c fsync=off -c max_connections=60", "start")
        try:
            s = Server(str(base))
            with s.connect(SUPERUSER, "postgres") as con:
                con.execute(f"CREATE ROLE {OWNER} LOGIN")
                con.execute(f"CREATE ROLE with_password LOGIN PASSWORD '{PASSWORD}'")
                con.execute(f"CREATE DATABASE {DATABASE} OWNER {OWNER}")
                con.execute(f"GRANT CREATE ON DATABASE {DATABASE} TO with_password")
            yield s
        finally:
            run(BIN / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop")
    finally:
        shutil.rmtree(base)
        base.with_name(f"{base.name}.log").unlink(missing_ok=True)


@pytest.fixture(scope="session")
def pg() -> Iterator[Server]:
    """No setting of the shell counts while it runs: PGHOSTADDR or PGSERVICE would lead elsewhere,
    whatever socket a connection names."""
    if not (BIN / "postgres").is_file():
        if bs.required():
            raise RuntimeError(f"{BIN} is missing, and ADR_REQUIRE_EXPORT=1 asks for it")
        pytest.skip(f"no PostgreSQL server in {BIN}")
    with pytest.MonkeyPatch.context() as mp:
        for name in [k for k in os.environ if k.startswith("PG")]:
            mp.delenv(name)
        with server() as s:
            yield s
