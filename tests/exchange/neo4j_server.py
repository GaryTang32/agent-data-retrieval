"""A Neo4j server for the tests, started once from the unpacked server at `ADR_NEO4J_HOME` and
stopped at the end. It listens for Bolt on a free port of 127.0.0.1 and nowhere else, has no login,
and keeps its data in a directory of its own: the one at `ADR_NEO4J_HOME` is not written to."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.exchange import backend_suite as bs

HOME = "ADR_NEO4J_HOME"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _configure(home: Path, base: Path, port: int) -> Path:
    """A copy of the server's configuration with our directories and port."""
    conf = base / "conf"
    shutil.copytree(home / "conf", conf)
    ours = {f"server.directories.{name}": base / name
            for name in ("data", "logs", "run", "import")}
    ours |= {
        "server.directories.transaction.logs.root": base / "data" / "transactions",
        "server.default_listen_address": "127.0.0.1",
        "server.bolt.listen_address": f"127.0.0.1:{port}",
        "server.bolt.advertised_address": f"127.0.0.1:{port}",
        "server.http.enabled": "false", "server.https.enabled": "false",
        "dbms.security.auth_enabled": "false", "dbms.usage_report.enabled": "false"}
    file = conf / "neo4j.conf"
    kept = [line for line in file.read_text(encoding="utf-8").splitlines()
            if line.partition("=")[0].strip() not in ours]
    file.write_text("\n".join([*kept, *(f"{k}={v}" for k, v in ours.items()), ""]),
                    encoding="utf-8")
    return conf


def _wait(process: subprocess.Popen, uri: str, log: Path) -> None:
    import neo4j

    end = time.monotonic() + 120
    while True:
        try:
            with neo4j.GraphDatabase.driver(uri) as driver, driver.session(
                    database="neo4j") as session:
                session.run("MATCH (n) RETURN count(n)").consume()
            return
        except Exception as e:
            if process.poll() is not None or time.monotonic() > end:
                raise RuntimeError(f"Neo4j did not start: {e}\n{log.read_text()[-3000:]}") from e
            time.sleep(0.5)


@contextmanager
def server(home: Path) -> Iterator[str]:
    """The address of a server with an empty database."""
    base = Path(tempfile.mkdtemp(prefix="adr-neo4j-"))
    try:
        port, log = _free_port(), base / "console.log"
        env = os.environ | {"NEO4J_HOME": str(home),
                            "NEO4J_CONF": str(_configure(home, base, port))}
        with open(log, "w") as out:
            process = subprocess.Popen([home / "bin" / "neo4j", "console"], env=env, cwd=base,
                                       stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                       start_new_session=True)
        try:
            uri = f"bolt://127.0.0.1:{port}"
            _wait(process, uri, log)
            yield uri
        finally:
            os.killpg(process.pid, signal.SIGTERM)     # the script and the Java it started
            try:
                process.wait(60)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(30)
    finally:
        shutil.rmtree(base)


@pytest.fixture(scope="session")
def neo4j_uri() -> Iterator[str]:
    home = os.environ.get(HOME, "")
    if not (home and (Path(home) / "bin" / "neo4j").is_file()):
        if bs.required():
            raise RuntimeError(f"{HOME} names no Neo4j server, and ADR_REQUIRE_EXPORT=1 asks "
                               f"for it")
        pytest.skip(f"{HOME} names no Neo4j server")
    with server(Path(home)) as uri:
        yield uri
