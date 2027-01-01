"""`python -m tests.exchange.stops`: many exports and imports, each in a process of its own, most of
which end at a write step; for `backend_suite.py`. The first line of stdin names the modules to load
and the store, each further line is a list of jobs; for each job one line goes to stdout, `[number,
exit code, message]`.

A stop is `kill` (the process is gone, and nothing of it runs any more) or `raise`; with `run` the
job goes on to its end. The children are forks, made before any library has started a thread, so
that a job costs the time of an export and not that of all imports."""

from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from adr_store.exchange import backend as frame
from adr_store.exchange.rows import AccessFiles
from adr_store.exchange.run import export_store, import_store
from adr_store.exchange.scope import Scope

KILLED, RAISED, DONE, BROKEN = 9, 7, 0, 1
AT_ONCE = 4


class Stop(Exception):
    pass


def _child(work: dict, job: dict) -> tuple[int, str]:
    left = job.get("step", 0)

    def stop(what: str) -> None:
        nonlocal left
        if left == 0:
            if job["how"] == "kill":
                os._exit(KILLED)
            raise Stop(what)
        left -= 1
    if job["how"] != "run":
        frame.on_write = stop
    try:
        if job["what"] == "export":
            access = AccessFiles(*(Path(p).read_bytes() for p in work["access"]))
            export_store(Path(work["store"]), work["backend"], job["place"], Scope(None), access,
                         clock=lambda: datetime.fromisoformat(work["now"]))
        else:
            import_store(work["backend"], job["place"], Path(job["new"]))
    except Exception as e:
        return RAISED, f"{type(e).__name__}: {e}"
    return DONE, ""


def main() -> None:
    work = json.loads(sys.stdin.readline())
    for module in work["modules"]:
        importlib.import_module(module)
    for line in sys.stdin:
        _run(work, json.loads(line))


def _run(work: dict, jobs: list[dict]) -> None:
    running: dict[int, tuple[int, int]] = {}

    def one_less() -> None:
        pid, status = os.wait()
        n, end = running.pop(pid)
        with open(end, encoding="utf-8") as f:
            print(json.dumps([n, os.waitstatus_to_exitcode(status), f.read()]), flush=True)
    for n, job in enumerate(jobs):
        if len(running) == AT_ONCE:
            one_less()
        end, said = os.pipe()
        if (pid := os.fork()) == 0:
            code = BROKEN
            try:
                code, message = _child(work, job)
                os.write(said, message[:2000].encode())
            finally:
                os._exit(code)
        os.close(said)
        running[pid] = n, end
    while running:
        one_less()


if __name__ == "__main__":
    main()
