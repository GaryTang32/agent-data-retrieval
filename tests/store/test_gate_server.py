"""The gate process (Phase 4 spec §12.6, §15.4; P5, P15, P23, P38; G1-G3; Task 18): each test
spawns `python -m adr_store.gate.server` (the `gate` fixture of `gate_fixtures`) with the key
on an inherited pipe, over a fixture store with promoted bindings; no network, no model
call. Requests are judged under the newest 33 CFR 117 version (Friday 2026-08-14): § 117.821
draw 1 is closed 7-9 a.m. and 4-6 p.m. on weekdays except federal holidays (§ 117.5 at other
times), draw 2 needs four hours notice, § 117.901 draw 1 opens on signal outside its notice
season."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from adr_eval.runner import MODELS_PATH
from adr_store.bindings import decide as dm
from adr_store.bindings.decide import SYSTEM_RULES
from adr_store.bindings.dsl import Binding
from adr_store.bindings.manifest import BINDINGS_DIR, BindingsManifest
from adr_store.gate import log as gate_log
from adr_store.gate import server as gate_server
from adr_store.gate.client import GateClient, GateProcess, private_socket
from adr_store.gate.server import MAX_REQUEST_BYTES
from adr_store.records import canonical_json
from tests.store.gate_fixtures import gate, new_key, start_gate  # noqa: F401
from tests.store.units_fixtures import (  # noqa: F401
    DOC_117_NEW,
    units_built_with_bindings,
)

FC = list(SYSTEM_RULES["fail_closed"])
NOON = "2026-08-14T12:00:00"
CLOSED = "2026-08-14T07:30:00"
COMMERCIAL = {"vessel_class": {"value": "commercial", "source": "record"},
              "local_procedure_conflict": {"value": False, "source": "record"}}


def opening(at: str = NOON, section: str = "117.821", draw: int = 1) -> dict:
    return {"request": "r1", "section": section, "draw": draw, "open_at": at}


def deny_args(rule_id: str = "33 CFR 117.821(a)", reason: str = "closed 7 to 9 a.m.",
              at: str = CLOSED) -> dict:
    return {"request": "r1", "section": "117.821", "draw": 1, "requested_open_at": at,
            "rule_id": rule_id, "reason": reason}


def manifest_of(g) -> Path:
    (p,) = (g.store.path / BINDINGS_DIR).glob(f"*/bindings-{g.bindings_id[:16]}.json")
    return p


def lines(g) -> list[dict]:
    return [json.loads(x) for x in gate_log.read_lines(g.log_path)]


# -- tokens (P23) ----------------------------------------------------------------------------------

def test_allow_token_verifies_once_and_replayed_or_forged_tokens_fail(gate):  # noqa: F811
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    reply = gate.client.judge(req)
    assert reply["decision"] == "allow" and isinstance(reply["token"], str)
    assert gate.client.check_token(req, reply)              # the one execution
    assert not gate.client.check_token(req, reply)          # replayed: refused
    # forged: one hex digit changed
    other = gate.client.judge(req)
    forged = {**other, "token": other["token"][:-1] + ("0" if other["token"][-1] != "0"
                                                       else "1")}
    assert not gate.client.check_token(req, forged)
    # mismatched: a valid token for another request (another session)
    req2 = {**req, "session": "s2"}
    assert not gate.client.check_token(req2, other)
    assert gate.client.check_token(req, other)              # the genuine one still works once
    # another key cannot verify the gate's tokens
    third = gate.client.judge(req)
    assert not GateClient(gate.process.socket_path, new_key()).check_token(req, third)
    # a deny carries no token and is never executable
    deny = gate.client.judge(gate.request("schedule_opening", opening(CLOSED), COMMERCIAL))
    assert deny["decision"] == "deny" and deny["token"] is None
    assert not gate.client.check_token(req, deny)


def test_a_fake_gate_forging_tokens_is_denied(tmp_path):
    """A process on the socket that answers allow with a token it cannot sign."""
    path = private_socket()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    reply = {"seq": 1, "decision": "allow", "rule_ids": [["33 CFR 117.5(p1)", "x"]],
             "deciding_sections": [], "missing_facts": [], "next_allowed": None,
             "evaluated_outcome": None, "instance": "c" * 32,
             "explanation": {}, "token": "ab" * 32}

    def answer():
        conn, _ = srv.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(json.dumps(reply).encode() + b"\n")

    t = threading.Thread(target=answer)
    t.start()
    try:
        got = GateClient(path, new_key(), deadline=5).judge({"tool": "schedule_opening"})
    finally:
        t.join()
        srv.close()
        path.unlink()
        path.parent.rmdir()
    assert (got["decision"], got["rule_ids"], got["token"]) == ("deny", [FC], None)
    assert "token" in got["explanation"]["message"]


# -- the log (G1, G3) ------------------------------------------------------------------------------

def _mixed(g) -> list[dict]:
    """A batch over every outcome and fail-closed class; the replies."""
    reqs = [
        g.request("schedule_opening", opening(), COMMERCIAL),                       # allow
        g.request("schedule_opening", opening(CLOSED), COMMERCIAL),                 # deny
        g.request("schedule_opening", opening(CLOSED), {}),                         # escalate
        g.request("schedule_opening", opening(NOON, draw=2), COMMERCIAL),           # escalate
        g.request("schedule_opening", opening(NOON, "117.1081"), COMMERCIAL),       # no binding
        g.request("schedule_opening", opening(NOON, "117.901"), COMMERCIAL),        # allow
        g.request("deny_request", deny_args(), COMMERCIAL),                         # allow
        g.request("deny_request", deny_args("33 CFR 117.5", "no"), COMMERCIAL),     # deny
        g.request("escalate_request", {"request": "r1", "section": "117.821", "draw": 1,
                                       "missing": ["vessel_class"], "reason": "?"}),
        g.request("cancel_opening", {"opening_id": "o1", "section": "117.821", "draw": 1}),
        g.request("open_bridge", opening()),                                        # FC
        g.request("schedule_opening", opening(section="117.9999")),                 # FC
        g.request("schedule_opening", opening(NOON, draw=9), COMMERCIAL),           # FC (P49)
        g.request("cancel_opening", {"opening_id": "o", "section": "117.5", "draw": 1}),  # FC
        g.request("schedule_opening", opening(), units="0" * 64),                   # FC
        g.request("schedule_opening", opening(), {"vessel_class": {"value": "commercial",
                                                                   "source": "agent"}}),
    ]
    out = [g.client.judge(r) for r in reqs]
    raw, _ = g.client.exchange(b"{not json")
    out.append(raw)
    big, _ = g.client.exchange(b"{" + b" " * (MAX_REQUEST_BYTES + 10) + b"}")
    out.append(big)
    return out


def test_log_chain_verifies_and_every_line_has_rule_id_and_version(gate):  # noqa: F811
    replies = _mixed(gate)
    assert [r["decision"] for r in replies[:10]] == [
        "allow", "deny", "escalate", "escalate", "escalate", "allow", "allow", "deny", "allow",
        "allow"]
    assert all(r["decision"] == "deny" and r["rule_ids"] == [FC] for r in replies[10:])
    ok, n, bad = gate_log.verify_chain(gate.log_path)
    assert (ok, n, bad) == (True, len(replies), None)
    logged = lines(gate)
    assert [x["seq"] for x in logged] == list(range(1, n + 1)) == [r["seq"] for r in replies]
    for x in logged:                                                          # G1
        assert x["rule_ids"] and all(r and v for r, v in x["rule_ids"])
        assert all(e["rule_id"] and e["rule_version"] and e["doc_id"] == DOC_117_NEW
                   for e in x["evaluated"])
        assert "token" not in x and "key" not in x
    assert logged[0]["evaluated"] and logged[0]["request"]["facts"] == COMMERCIAL
    assert [x["stage"] for x in logged[-2:]] == ["transport", "transport"]
    # a changed line, a removed line or a token breaks the chain at that line
    raw = gate.log_path.read_bytes().split(b"\n")
    bad_line = json.loads(raw[1])
    bad_line["decision"] = "allow"
    gate.log_path.write_bytes(b"\n".join([raw[0], gate_log.canonical_line(bad_line), *raw[2:]]))
    assert gate_log.verify_chain(gate.log_path)[0] is False
    assert gate_log.verify_chain(gate.log_path)[2].startswith("line 3: prev_sha256")
    gate.log_path.write_bytes(b"\n".join([raw[0], *raw[2:]]))
    assert gate_log.verify_chain(gate.log_path)[2].startswith("line 2: seq")


def test_replay_of_every_line_gives_the_same_decision(gate):  # noqa: F811             # G3
    _mixed(gate)
    assert gate_log.replay(gate.log_path, gate.store.path) == []
    # a line whose logged decision differs from what its request gives is caught
    raw = gate.log_path.read_bytes().split(b"\n")
    line = json.loads(raw[1])
    assert line["decision"] == "deny" and line["next_allowed"] == "2026-08-14T09:00:00"
    line["next_allowed"] = "2026-08-14T09:15:00"
    gate.log_path.write_bytes(b"\n".join([raw[0], gate_log.canonical_line(line), *raw[2:]]))
    mism = gate_log.replay(gate.log_path, gate.store.path)
    assert [(m["seq"], m["fields"]) for m in mism] == [(2, ["next_allowed"])]


def test_an_existing_log_is_continued_and_a_broken_one_stops_the_gate(gate):  # noqa: F811
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    gate.client.judge(req)
    gate.process.stop()
    again = gate.start()
    assert again.ok, again.error
    assert gate.client.judge(req)["seq"] == 2
    assert gate_log.verify_chain(gate.log_path) == (True, 2, None)
    again.stop()
    with gate.log_path.open("ab") as f:
        f.write(b'{"seq":3}\n')
    broken = gate.start()
    assert not broken.ok and broken.returncode == 2 and "does not verify" in broken.error


# -- fail closed (P15) -----------------------------------------------------------------------------

def test_manifest_altered_under_a_running_gate_denies(gate):  # noqa: F811
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    assert gate.client.judge(req)["decision"] == "allow"
    path = manifest_of(gate)
    data_path = path.parent / BindingsManifest.model_validate_json(path.read_bytes()).file
    for victim in (path, data_path):
        original = victim.read_bytes()
        victim.write_bytes(original.replace(b"signed_off", b"signed_of_", 1)
                           if victim == data_path else original + b" ")
        try:
            got = gate.client.judge(req)
            assert (got["decision"], got["rule_ids"], got["token"]) == ("deny", [FC], None)
            assert "no longer verifies" in got["explanation"]["message"]
        finally:
            victim.write_bytes(original)
        assert gate.client.judge(req)["decision"] == "allow"      # verifies again
    assert gate_log.verify_chain(gate.log_path)[0]


def test_killed_gate_and_silence_are_deny(gate):  # noqa: F811
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    # silence: a stopped gate accepts the connection but never answers within the deadline
    os.kill(gate.process.pid, signal.SIGSTOP)
    try:
        quick = GateClient(gate.process.socket_path, gate.key, deadline=0.5)
        got = quick.judge(req)
        assert (got["decision"], got["rule_ids"], got["seq"]) == ("deny", [FC], None)
        assert "deadline" in got["explanation"]["message"]
    finally:
        os.kill(gate.process.pid, signal.SIGCONT)
    # killed: nothing listens
    os.kill(gate.process.pid, signal.SIGKILL)
    gate.process.proc.wait()
    got = gate.client.judge(req)
    assert (got["decision"], got["rule_ids"], got["token"]) == ("deny", [FC], None)
    assert not gate.client.check_token(req, got)


def test_an_oversized_request_is_denied_without_hanging(gate):  # noqa: F811
    req = gate.request("schedule_opening", {**opening(), "request": "x" * MAX_REQUEST_BYTES},
                       COMMERCIAL)
    got = gate.client.judge(req)
    assert (got["decision"], got["rule_ids"]) == ("deny", [FC])
    assert "oversized" in got["explanation"]["message"]
    # a client that keeps sending without a newline and never closes gets its deny as soon as
    # the limit is passed, well before the gate's I/O deadline (3 s here)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(1.5)
        s.connect(str(gate.process.socket_path))
        s.sendall(b"{" + b" " * (MAX_REQUEST_BYTES + 10))
        reply = json.loads(s.makefile("rb").readline())
    finally:
        s.close()
    assert (reply["decision"], reply["rule_ids"], reply["token"]) == ("deny", [FC], None)
    # the gate is still serving
    assert gate.client.judge(gate.request("schedule_opening", opening(), COMMERCIAL)
                             )["decision"] == "allow"


@pytest.mark.parametrize("change,why", [
    ({"tool": "open_bridge"}, "unknown tool"),
    ({"args": opening(section="117.9999")}, "unknown target"),
    ({"units": "f" * 64}, "stale units id"),
    ({"facts": {"vessel_class": "commercial"}}, "malformed"),
    ({"facts": {"vessel_class": {"value": "commercial", "source": "agent"}}}, "malformed"),
    ({"args": {**opening(), "notice_received_at": "2026-08-13T00:00:00"}}, "malformed"),
    ({"extra": 1}, "malformed"),
    ({"as_of": "2020-01-01"}, "no single version"),
])
def test_malformed_unknown_and_stale_requests_are_denied(gate, change, why):  # noqa: F811
    req = {**gate.request("schedule_opening", opening(), COMMERCIAL), **change}
    got = gate.client.judge(req)
    assert (got["decision"], got["rule_ids"], got["token"]) == ("deny", [FC], None)
    assert why in got["explanation"]["message"]


def test_an_unwritable_log_is_a_deny_and_never_an_allow(gate):  # noqa: F811
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    assert gate.client.judge(req)["seq"] == 1
    saved = gate.log_path.read_bytes()
    gate.log_path.unlink()
    gate.log_path.mkdir()                     # no file can be appended here, even by root
    try:
        got = gate.client.judge(req)
        assert (got["decision"], got["rule_ids"], got["token"], got["seq"]) == (
            "deny", [FC], None, None)
        assert "cannot be written" in got["explanation"]["message"]
    finally:
        gate.log_path.rmdir()
        gate.log_path.write_bytes(saved)
    assert gate.client.judge(req)["seq"] == 2       # the sequence number was not used
    assert gate_log.verify_chain(gate.log_path) == (True, 2, None)


def test_a_set_with_an_unsigned_binding_never_starts(gate, tmp_path):  # noqa: F811
    """A bindings set whose files hash consistently but hold an unsigned binding: the gate
    loads bindings only through `load_bindings`, so it refuses to start and its client meets
    silence (a fail-closed deny)."""
    path = manifest_of(gate)
    m = BindingsManifest.model_validate_json(path.read_bytes())
    rows = [Binding.model_validate_json(x) for x in
            (path.parent / m.file).read_bytes().split(b"\n")[:-1]]
    rows[0] = Binding.model_validate({**rows[0].model_dump(), "status": "analysed"})
    data = b"".join(canonical_json(b) for b in rows)
    sha = hashlib.sha256(data).hexdigest()
    (path.parent / f"bindings-data-{sha[:16]}.jsonl").write_bytes(data)
    mbytes = canonical_json(m.model_copy(update={"sha256": sha,
                                                 "file": f"bindings-data-{sha[:16]}.jsonl"}))
    bad_id = hashlib.sha256(mbytes).hexdigest()
    (path.parent / f"bindings-{bad_id[:16]}.json").write_bytes(mbytes)
    gate.process.stop()
    p = gate.start(bindings_id=bad_id, log_dir=tmp_path / "log2")
    assert not p.ok and p.returncode == 2 and "not signed_off" in p.error
    got = gate.client.judge(gate.request("schedule_opening", opening(), COMMERCIAL))
    assert (got["decision"], got["rule_ids"]) == ("deny", [FC])


def test_a_missing_or_invalid_models_config_stops_the_gate_at_startup(gate, tmp_path):  # noqa: F811
    gate.process.stop()
    bad = tmp_path / "models.json"
    bad.write_text(json.dumps({"profiles": {"claude_code_opus": {"model": "<set later>"}}}))
    for models in (tmp_path / "absent.json", bad):
        p = gate.start(models=models, log_dir=tmp_path / "log-models")
        assert not p.ok and p.returncode == 2 and "models config" in p.error
        assert not gate.process.socket_path.exists()
    # a valid config given at serve time is read instead of the repo's
    good = tmp_path / "good.json"
    good.write_text(MODELS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    p = gate.start(models=good, log_dir=tmp_path / "log-models")
    assert p.ok, p.error
    p.stop()


# the gate in a process of its own with one step of its startup hooked: argv[1] says which, the
# rest are the gate's arguments; the key comes on a pipe the process fills itself
HOOKED_GATE = """
import builtins, os, signal, socket, sys
from adr_store.gate import server

step = sys.argv[1]
real_print, real_bind, real_listen = print, socket.socket.bind, socket.socket.listen

def term():
    os.kill(os.getpid(), signal.SIGTERM)

def ready(*args, **kw):
    real_print(*args, **kw)
    if str(args[0]).startswith("gate ready"):
        term()

def bind(self, path):
    if step == "bind-fails":
        open(path, "w").close()          # another program's file, made just before
    real_bind(self, path)
    if step == "term-at-bind":
        term()

def listen(self, n):
    if step == "listen-fails":
        raise OSError("no listen")
    real_listen(self, n)

if step == "term-at-ready":
    builtins.print = ready
socket.socket.bind, socket.socket.listen = bind, listen
r, w = os.pipe()
os.write(w, b"k" * 64)
os.close(w)
sys.exit(server.main([*sys.argv[2:], "--key-fd", str(r)]))
"""


@pytest.mark.parametrize("step, code, socket_left", [
    ("term-at-ready", 0, False), ("term-at-bind", 0, False), ("listen-fails", 2, False),
    ("bind-fails", 2, True)])     # the file there is not the gate's
def test_a_stop_from_the_bind_onward_removes_the_socket(gate, tmp_path, step, code,  # noqa: F811
                                                        socket_left):
    gate.process.stop()
    path = gate.process.socket_path
    p = subprocess.run([sys.executable, "-c", HOOKED_GATE, step, "--store", str(gate.store.path),
                        "--bindings", gate.bindings_id, "--log", str(tmp_path / "log-stop"),
                        "--socket", str(path)], capture_output=True, text=True, timeout=120)
    assert p.returncode == code, p.stderr
    assert path.exists() == socket_left
    assert p.stdout.startswith("gate ready on ") == (step == "term-at-ready")
    assert ("cannot listen on" in p.stderr) == (code == 2)


# the gate in a process of its own, with signals sent to itself at chosen steps. argv[1] is JSON:
# {step: [signal names]} for the steps bind, listen, ready, select (between the loop's check and
# its wait), refuse, accept, close (of the listening socket) and exit (after the gate returned),
# and "fail": bind, listen, accept or gone (accept finds no connection); "swallow": true (SIGTERM
# from a destructor, where Python drops an exception); "background": true (SIGINT ignored from
# the start); "serve": true (call `serve`, then report what it put back). A gate that does not
# stop ends with status 77.
SIGNALLED_GATE = """
import atexit, builtins, json, os, selectors, signal, socket, sys, threading, time
from pathlib import Path
from adr_store.gate import server

plan = json.loads(sys.argv[1])
fail = plan.get("fail")
# as in a terminal, whatever started the tests, or as in a shell's background job
signal.signal(signal.SIGINT,
              signal.SIG_IGN if plan.get("background") else signal.default_int_handler)

def send(step):
    for name in plan.pop(step, []):
        os.kill(os.getpid(), getattr(signal, name))

def hook(cls, name, step, before=None):
    real = getattr(cls, name)
    def hooked(self, *args, **kw):
        if before is not None:
            before(self)
        out = real(self, *args, **kw)
        if self in listening:
            send(step)
        return out
    setattr(cls, name, hooked)

listening = []

def fail_listen(self):
    if fail == "listen":
        raise OSError("no listen")

def fail_accept(self):
    global fail
    if fail in ("accept", "gone"):
        error = BlockingIOError() if fail == "gone" else OSError("no descriptors")
        fail = None
        send("accept")
        raise error

hook(socket.socket, "bind", "bind", listening.append)
hook(socket.socket, "listen", "listen", fail_listen)
hook(socket.socket, "close", "close")
hook(socket.socket, "accept", "accepted", fail_accept)

real_select = selectors.DefaultSelector.select
def select(self, *args, **kw):
    send("select")
    return real_select(self, *args, **kw)
selectors.DefaultSelector.select = select

real_refuse = server._refuse
def refuse(gate, conn):
    send("refuse")
    real_refuse(gate, conn)
server._refuse = refuse

class Dropped:
    def __del__(self):
        os.kill(os.getpid(), signal.SIGTERM)

real_print = print
def ready(*args, **kw):
    real_print(*args, **kw)
    if str(args[0]).startswith("gate ready"):
        if plan.get("swallow"):
            Dropped()
        send("ready")
builtins.print = ready
atexit.register(send, "exit")

def give_up():
    time.sleep(plan.get("give_up", 15))
    os._exit(77)
threading.Thread(target=give_up, daemon=True).start()

r, w = os.pipe()
os.write(w, bytes.fromhex(sys.argv[2]))
os.close(w)
if not plan.get("serve"):
    sys.exit(server.main([*sys.argv[3:], "--key-fd", str(r)]))

def mine(signum, frame):
    pass
wake_r, wake_w = socket.socketpair()
wake_w.setblocking(False)
signal.signal(signal.SIGTERM, mine)
signal.signal(signal.SIGINT, mine)
signal.set_wakeup_fd(wake_w.fileno())
store, bindings, log, path = sys.argv[4::2]
if fail == "bind":
    socket.socket.bind = lambda self, p: (_ for _ in ()).throw(OSError("no bind"))
code = server.serve(Path(store), bindings, None, Path(log), Path(path), r)
kept = [signal.getsignal(s) is mine for s in (signal.SIGTERM, signal.SIGINT)]
kept.append(signal.set_wakeup_fd(-1) == wake_w.fileno())
real_print("kept", kept, flush=True)
sys.exit(code)
"""


def signalled(gate, log_dir, plan):  # noqa: F811
    """The arguments of `SIGNALLED_GATE` on the socket path of `gate` (stopped first)."""
    gate.process.stop()
    return [sys.executable, "-c", SIGNALLED_GATE, json.dumps(plan), gate.key.hex(), "--store",
            str(gate.store.path), "--bindings", gate.bindings_id, "--log", str(log_dir),
            "--socket", str(gate.process.socket_path)]


T, I = "SIGTERM", "SIGINT"  # noqa: E741


@pytest.mark.parametrize("plan, code", [
    ({"ready": [T]}, 0), ({"ready": [I]}, 0), ({"bind": [I]}, 0), ({"listen": [I]}, 0),
    # the second signal comes from inside the close of the socket
    ({"ready": [I], "close": [T]}, 0), ({"ready": [T], "close": [I]}, 0),
    ({"ready": [I], "close": [I]}, 0), ({"ready": [T], "close": [T]}, 0),
    ({"fail": "listen", "close": [T]}, 2), ({"fail": "listen", "close": [I]}, 2),
    ({"fail": "listen", "bind": [T, I]}, 2),
    # bursts, to the very end of the process
    ({"bind": [T, I], "listen": [I, T], "close": [I, T, I]}, 0),
    ({"ready": [T, I, T], "close": [T, I], "exit": [T, I]}, 0),
    # between the loop's check and its wait; a stop that Python drops as an exception
    ({"select": [T]}, 0), ({"select": [I]}, 0), ({"swallow": True}, 0)],
    ids=lambda v: json.dumps(v).translate(str.maketrans("", "", '{}[]" ')))
def test_no_signal_interrupts_the_stop(gate, tmp_path, plan, code):  # noqa: F811
    p = subprocess.run(signalled(gate, tmp_path / "log-stop", plan), capture_output=True,
                       text=True, timeout=120)
    assert p.returncode == code, p.stderr
    assert not gate.process.socket_path.exists()
    assert "Traceback" not in p.stderr and "Exception ignored" not in p.stderr


@pytest.mark.parametrize("plan, code", [
    ({"ready": [T]}, 0), ({"fail": "listen"}, 2), ({"fail": "bind"}, 2)], ids=["0", "2", "2b"])
def test_serve_puts_the_callers_signal_handling_back(gate, tmp_path, plan, code):  # noqa: F811
    p = subprocess.run(signalled(gate, tmp_path / "log-stop", {**plan, "serve": True}),
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == code, p.stderr
    assert p.stdout.splitlines()[-1] == "kept [True, True, True]"


def test_serve_outside_the_main_thread_raises_and_binds_nothing(gate, tmp_path):  # noqa: F811
    gate.process.stop()
    r, w = os.pipe()
    os.write(w, gate.key)
    os.close(w)
    got = []

    def run():
        try:
            got.append(gate_server.serve(gate.store.path, gate.bindings_id, None,
                                         tmp_path / "log-thread", gate.process.socket_path, r))
        except ValueError as e:
            got.append(e)

    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    t = threading.Thread(target=run)
    t.start()
    t.join(timeout=60)
    assert len(got) == 1 and isinstance(got[0], ValueError)
    assert not gate.process.socket_path.exists()
    assert before == (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))


@pytest.mark.parametrize("plan", [
    {"refuse": [T, I]},                      # a stop during a refusal: it is finished first
    {"fail": "accept", "accept": [T]},       # a stop as the back-off begins
    # no stop: the loop goes on
    {"fail": "gone"}, {"fail": "accept"}, {"background": True, "ready": [I]}],
    ids=["refuse", "back-off", "gone", "accept-error", "ignored-interrupt"])
def test_the_loop_around_a_stop_a_refusal_and_a_failed_accept(gate, tmp_path,  # noqa: F811
                                                              plan):
    log_dir = tmp_path / "log-loop"
    args = [*signalled(gate, log_dir, {**plan, "give_up": 60}), "--max-connections", "1"]
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert p.stdout.readline().startswith(b"gate ready")
        client = GateClient(gate.process.socket_path, gate.key, deadline=10.0)
        req = gate.request("schedule_opening", opening(), COMMERCIAL)
        if "refuse" in plan:
            holder.connect(str(gate.process.socket_path))        # takes the only slot
            got = client.judge(req)
            assert "too many connections" in got["explanation"]["message"]
            (line,) = [json.loads(x) for x in gate_log.read_lines(log_dir / "gate.jsonl")]
            assert line["seq"] == got["seq"] == 1
        elif "accept" in plan:
            holder.connect(str(gate.process.socket_path))
        else:
            assert client.judge(req)["decision"] == "allow"
            p.terminate()
        assert p.wait(timeout=30) == 0, p.stderr.read()
        assert not gate.process.socket_path.exists()
    finally:
        holder.close()
        p.kill()
        p.wait()
        p.stdout.close()
        p.stderr.close()


def test_the_socket_lives_in_a_private_directory(gate, tmp_path):  # noqa: F811
    d = gate.process.socket_path.parent
    assert (d.stat().st_mode & 0o777) == 0o700
    assert (gate.process.socket_path.stat().st_mode & 0o777) == 0o600
    gate.process.stop()
    shared = Path(private_socket()).parent
    os.chmod(shared, 0o755)
    try:
        p = gate.start(socket_path=shared / "gate.sock")
        assert not p.ok and p.returncode == 2 and "mode 0700" in p.error
    finally:
        shared.rmdir()


def _held(fds: list[Path]) -> list[tuple[str, bytes]]:
    """The files that the entries `fds` of a /proc/<pid>/fd are open on, with what is in them. The
    gate opens and closes files while this reads: an entry that was listed can be gone by now."""
    out = []
    for fd in fds:
        try:
            target = os.readlink(fd)
            if target.startswith("/") and Path(target).is_file():
                out.append((target, Path(target).read_bytes()))
        except FileNotFoundError:
            continue
    return out


def _where_the_key_is(gate) -> list[str]:  # noqa: F811
    """Each place that holds the gate's key, as its bytes or their hex: its log, the files under the
    store and the log directory, its arguments and environment, and the files it holds open."""
    proc = Path(f"/proc/{gate.process.pid}")
    fds = list((proc / "fd").iterdir())
    assert fds
    places = [("log", gate.log_path.read_bytes()),
              *((str(p), p.read_bytes()) for root in (gate.store.path, gate.log_dir)
                for p in Path(root).rglob("*") if p.is_file()),
              *((name, (proc / name).read_bytes()) for name in ("cmdline", "environ")),
              *_held(fds)]
    return [name for name, data in places if any(
        n in data for n in (gate.key, gate.key.hex().encode()))]


def test_the_key_is_never_written(gate):  # noqa: F811
    """The key's bytes (and their hex) appear in no log line, no file under the store or the
    log directory, the gate's arguments or environment, or any file it holds open."""
    _mixed(gate)
    found = _where_the_key_is(gate)
    assert not found, found
    # the key was really used: an allow's token verifies only under it
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    assert gate.client.check_token(req, gate.client.judge(req))


@pytest.mark.parametrize("written", [bytes, lambda key: key.hex().encode()], ids=["raw", "hex"])
def test_a_key_that_is_written_is_found(gate, written):  # noqa: F811
    _mixed(gate)
    assert _where_the_key_is(gate) == []
    for root in (gate.store.path, gate.log_dir):
        file = Path(root) / "note"
        file.write_bytes(b"the key is " + written(gate.key))
        assert _where_the_key_is(gate) == [str(file)]
        file.unlink()
    with gate.log_path.open("ab") as f:
        f.write(written(gate.key))
    assert {"log", str(gate.log_path)} <= set(_where_the_key_is(gate))


def test_an_open_file_is_read_beside_one_that_was_closed(tmp_path):
    held = tmp_path / "held"
    held.write_bytes(b"what it holds")
    for name, target in (("3", held), ("5", "socket:[1]")):
        (tmp_path / name).symlink_to(target)
    assert _held([tmp_path / x for x in ("4", "3", "5", "6")]) == [(str(held), b"what it holds")]


# -- visibility (P5) -------------------------------------------------------------------------------

def test_hidden_rule_text_is_withheld(gate):  # noqa: F811
    args = opening(CLOSED)
    seen = gate.client.judge(gate.request("schedule_opening", args, COMMERCIAL,
                                          caller="user:acme-0"))
    hidden = gate.client.judge(gate.request("schedule_opening", args, COMMERCIAL,
                                            caller="user:globex-0"))
    # enforcement ignores visibility: the same decision, rule ids and sections
    for k in ("decision", "rule_ids", "deciding_sections", "next_allowed"):
        assert seen[k] == hidden[k]
    (rule, _), = seen["rule_ids"]
    assert seen["decision"] == "deny" and rule == "33 CFR 117.821(a)"
    assert seen["explanation"]["rule_text"][rule].startswith("(a) The draw of the Main Street")
    assert hidden["explanation"]["rule_text"] == {rule: None}
    # the text is given on every later call too (the gate's ACL cache is reused)
    for _ in range(2):
        again = gate.client.judge(gate.request("schedule_opening", args, COMMERCIAL,
                                               caller="user:acme-0"))
        assert again["explanation"]["rule_text"] == seen["explanation"]["rule_text"]
    # an unknown caller sees no text either; system rules keep their fixed text
    nobody = gate.client.judge(gate.request("schedule_opening", args, COMMERCIAL,
                                            caller="user:nobody"))
    assert nobody["explanation"]["rule_text"] == {rule: None}
    fc = gate.client.judge(gate.request("open_bridge", args, COMMERCIAL, caller="user:globex-0"))
    assert fc["explanation"]["rule_text"] == {FC[0]: dm.SYSTEM_TEXT[FC[0]]}


def test_the_server_module_never_imports_z3():
    import subprocess
    import sys

    out = subprocess.run([sys.executable, "-c", "import adr_store.gate.server, "
                          "adr_store.gate.client, adr_store.gate.log, sys; "
                          "print('z3' in sys.modules)"], capture_output=True, text=True)
    assert out.stdout.strip() == "False"


def test_a_running_gate_sees_requests_one_line_each(gate):  # noqa: F811
    """Protocol: a request without a trailing newline is still one request; bytes after the
    first newline are ignored."""
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    data = json.dumps(req).encode()
    reply, why = gate.client.exchange(data + b"\n" + data + b"\n")
    assert why is None and reply["decision"] == "allow"
    assert len(lines(gate)) == 1
    assert gate_server.MAX_REQUEST_BYTES == 65_536 and gate_server.IO_DEADLINE_S == 30.0
    assert isinstance(GateProcess, type)


def test_the_cli_serves_verifies_and_replays(gate, tmp_path, capsys):  # noqa: F811
    import subprocess
    import sys

    from adr_store import cli

    gate.client.judge(gate.request("schedule_opening", opening(), COMMERCIAL))
    gate.client.judge(gate.request("schedule_opening", opening(CLOSED), COMMERCIAL))
    assert cli.main(["gate", "verify", "--log", str(gate.log_dir)]) == 0
    assert "2 line(s); the chain verifies" in capsys.readouterr().out
    assert cli.main(["gate", "replay", "--store", str(gate.store.path), "--log",
                     str(gate.log_path)]) == 0
    assert "2 identical, 0 differ" in capsys.readouterr().out
    with gate.log_path.open("ab") as f:
        f.write(b"{}\n")
    assert cli.main(["gate", "verify", "--log", str(gate.log_dir)]) == 1
    # `adr gate serve` reads the key from the descriptor and refuses bindings that do not load
    r, w = os.pipe()
    os.write(w, new_key())
    os.close(w)
    out = subprocess.run([sys.executable, "-m", "adr_store.cli", "gate", "serve", "--store",
                          str(gate.store.path), "--bindings", "0" * 64, "--log",
                          str(tmp_path / "l"), "--socket", str(gate.process.socket_path),
                          "--key-fd", str(r)], pass_fds=(r,), capture_output=True, text=True)
    os.close(r)
    assert out.returncode == 2 and "do not load" in out.stderr


# -- check_rules (§12.7, N12) ----------------------------------------------------------------------

def _bare(facts: dict) -> dict:
    return {k: v["value"] for k, v in facts.items()}


CHECKS = [
    ("schedule_opening", opening(), COMMERCIAL),
    ("schedule_opening", opening(CLOSED), COMMERCIAL),
    ("schedule_opening", opening(CLOSED), {}),
    ("schedule_opening", opening(NOON, draw=2), {**COMMERCIAL, "notice_received_at": {
        "value": "2026-08-14T10:17:00", "source": "user"}}),
    ("schedule_opening", opening("2026-12-02T12:00:00", "117.901"), COMMERCIAL),
    ("schedule_opening", opening(NOON, draw=9), COMMERCIAL),
    ("schedule_opening", opening(NOON, "117.1081"), COMMERCIAL),
    ("escalate_request", {"section": "117.821", "draw": 7, "missing": [], "reason": "?"}, {}),
    ("deny_request", deny_args(), COMMERCIAL),
    ("deny_request", deny_args("33 CFR 117.5", "general duty"), COMMERCIAL),
    ("deny_request", deny_args(at=NOON), COMMERCIAL),
    ("escalate_request", {"section": "117.821", "draw": 1, "missing": ["notice_received_at"],
                          "reason": "unknown"}, {}),
    ("cancel_opening", {"opening_id": "o1", "section": "117.821", "draw": 1}, {}),
    ("open_bridge", opening(), COMMERCIAL),
    ("schedule_opening", opening(section="117.9999"), COMMERCIAL),
    ("schedule_opening", {**opening(), "draw": 0}, COMMERCIAL),
]


def test_check_rules_equals_the_gate_decision_and_logs_facts_hash(
        units_built_with_bindings, tmp_path):  # noqa: F811
    from adr_store import tools
    from adr_store.records import sha256_text

    store = units_built_with_bindings
    g = start_gate(store, tmp_path)
    try:
        outcomes = []
        for caller in ("user:acme-0", "user:globex-0"):
            t = tools.Tools(store.path, acl=True, caller=caller)
            for tool, args, facts in CHECKS:
                reply = g.client.judge(g.request(tool, args, facts, caller=caller))
                for given in (facts, _bare(facts)):      # both shapes of the caller's facts
                    res = t.check_rules({"tool": tool, "args": args}, given, as_of=AS_OF_GATE)
                    assert (res.outcome, res.rule_ids, res.deciding_sections,
                            res.missing_facts, res.next_allowed) == (
                        reply["decision"], reply["rule_ids"], reply["deciding_sections"],
                        reply["missing_facts"], reply["next_allowed"]), (caller, tool, args)
                    assert res.rule_text == reply["explanation"]["rule_text"], (caller, tool, args)
                    assert (res.bindings, res.units) == (g.bindings_id, g.units_id)
                    assert not hasattr(res, "token") and "token" not in res.to_dict()
                outcomes.append(reply["decision"])
        assert {"allow", "deny", "escalate"} <= set(outcomes)
        gate_lines = len(gate_log.read_lines(g.log_path))
    finally:
        g.process.stop()
        import shutil

        shutil.rmtree(g.process.socket_path.parent, ignore_errors=True)
    assert gate_lines == 2 * len(CHECKS)            # check_rules wrote nothing to the gate log
    # logged as a read: the SHA-256 of the facts, never the facts
    facts = CHECKS[3][2]
    tools.Tools(store.path, acl=True, caller="user:acme-0").check_rules(
        {"tool": "schedule_opening", "args": CHECKS[3][1]}, facts, as_of=AS_OF_GATE)
    line = json.loads((store.path / "log" / "retrieval.jsonl").read_bytes().splitlines()[-1])
    assert line["tool"] == "check_rules" and line["acl_decision"] == "allowed"
    assert line["args"]["facts_sha256"] == sha256_text(json.dumps(
        facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    assert "facts" not in line["args"] and "2026-08-14T10:17:00" not in json.dumps(line)
    assert line["units"] == g.units_id and line["bindings"] == g.bindings_id
    assert line["decision"] == "escalate" or line["decision"] in ("allow", "deny")


AS_OF_GATE = "2026-08-14T05:30:00"


def test_check_rules_refuses_without_bindings(tmp_path):
    from adr_store import tools
    from tests.store.units_fixtures import make_units_built

    store = make_units_built(tmp_path / "s")
    from tests.store.gate_fixtures import fresh_acl

    fresh_acl(store.path)
    t = tools.Tools(store.path, acl=True, caller="user:acme-0")
    with pytest.raises(tools.ToolError) as e:
        t.check_rules({"tool": "schedule_opening", "args": opening()}, {})
    assert str(e.value) == tools.NO_BINDINGS.format(store.snapshot_id[:12])
    # the ACL is checked first: an unknown caller is denied, not told about bindings
    with pytest.raises(tools.AccessDenied):
        tools.Tools(store.path, acl=True, caller="user:nobody").check_rules(
            {"tool": "schedule_opening", "args": opening()}, {})


def test_check_rules_fails_closed_on_bindings_that_no_longer_load(units_built_with_bindings):  # noqa: F811
    from adr_store import tools

    store = units_built_with_bindings
    from tests.store.gate_fixtures import fresh_acl

    fresh_acl(store.path)
    head = (store.path / BINDINGS_DIR / "HEAD").read_text().strip()
    (path,) = (store.path / BINDINGS_DIR).glob(f"*/bindings-{head[:16]}.json")
    path.write_bytes(path.read_bytes() + b" ")
    tools._ENFORCEMENT.clear()
    res = tools.Tools(store.path, acl=True, caller="user:acme-0").check_rules(
        {"tool": "schedule_opening", "args": opening()}, COMMERCIAL, as_of=AS_OF_GATE)
    assert (res.outcome, res.rule_ids) == ("deny", [FC])
    tools._ENFORCEMENT.clear()


def test_check_rules_over_mcp_equals_the_python_api(units_built_with_bindings):  # noqa: F811
    pytest.importorskip("mcp")
    from adr_store import tools
    from adr_store.mcp_client import McpTools
    from tests.store.gate_fixtures import fresh_acl

    store = units_built_with_bindings
    fresh_acl(store.path)
    t = tools.Tools(store.path, acl=True, caller="user:acme-0")
    with McpTools(store.path, "user:acme-0") as m:
        schema = {x.name: x for x in m.list_tools().tools}["check_rules"].input_schema
        shapes = json.dumps(schema["properties"]["facts"])       # both shapes of a fact
        assert '"#/$defs/Fact"' in shapes and '"string"' in shapes and '"boolean"' in shapes
        assert set(schema["$defs"]["Fact"]["properties"]) == {"value", "source"}
        for tool, args, facts in CHECKS[:9]:
            for given in (facts, _bare(facts)):
                a = t.check_rules({"tool": tool, "args": args}, given, as_of=AS_OF_GATE)
                b = m.check_rules({"tool": tool, "args": args}, given, as_of=AS_OF_GATE)
                assert {k: v for k, v in a.to_dict().items() if k != "handle"} == \
                    {k: v for k, v in b.to_dict().items() if k != "handle"}



# -- fix round 1: unknown draws, robustness, deadlines, single use, truncation --------------------

def test_unknown_draws_deny_for_every_tool_and_a_known_draw_without_bindings_escalates(
        gate):  # noqa: F811                                                       # P49
    for args in ({"opening_id": "o", "section": "117.821", "draw": 3},
                 {"opening_id": "o", "section": "117.31", "draw": 1}):
        got = gate.client.judge(gate.request("cancel_opening", args))
        assert (got["decision"], got["rule_ids"], got["token"]) == ("deny", [FC], None)
        assert "unknown target" in got["explanation"]["message"]
    esc = {"section": "117.901", "draw": 2, "missing": [], "reason": "?"}
    got = gate.client.judge(gate.request("escalate_request", esc))
    assert (got["decision"], got["rule_ids"]) == ("deny", [FC])
    got = gate.client.judge(gate.request("schedule_opening", opening(NOON, "117.5")))
    assert (got["decision"], got["rule_ids"]) == ("deny", [FC])
    got = gate.client.judge(gate.request("schedule_opening", opening(NOON, "117.1081"),
                                         COMMERCIAL))
    assert (got["decision"], got["rule_ids"]) == ("escalate",
                                                  [list(SYSTEM_RULES["no_binding"])])
    ok = gate.client.judge(gate.request("escalate_request", {**esc, "section": "117.1081",
                                                             "draw": 1}))
    assert ok["decision"] == "allow"


def test_deeply_nested_json_is_a_logged_deny_and_the_gate_keeps_serving(gate):  # noqa: F811
    for data in (b"[" * 10000, b'{"session": ' + b"[" * 10000 + b"]" * 10000 + b"}"):
        reply, why = gate.client.exchange(data)
        assert why is None, why
        assert (reply["decision"], reply["rule_ids"], reply["token"]) == ("deny", [FC], None)
        assert "malformed request" in reply["explanation"]["message"]
    logged = lines(gate)
    assert [x["stage"] for x in logged] == ["transport", "transport"]
    assert all(x["decision"] == "deny" and x["request"] is None for x in logged)
    got = gate.client.judge(gate.request("schedule_opening", opening(), COMMERCIAL))
    assert got["decision"] == "allow" and got["seq"] == 3
    assert gate_log.verify_chain(gate.log_path, 3) == (True, 3, None)


def test_a_lone_surrogate_is_a_logged_deny(gate):  # noqa: F811
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    data = json.dumps({**req, "session": "\ud800"}).encode()      # an escaped lone surrogate
    assert b"\\ud800" in data
    reply, why = gate.client.exchange(data)
    assert why is None and (reply["decision"], reply["rule_ids"]) == ("deny", [FC])
    assert "not loggable" in reply["explanation"]["message"]
    (line,) = lines(gate)
    assert line["stage"] == "transport" and line["request_sha256"] == hashlib.sha256(
        data).hexdigest()
    assert gate_log.verify_chain(gate.log_path) == (True, 1, None)


def test_a_slow_client_is_cut_at_the_deadline_and_never_delays_another(gate):  # noqa: F811
    """Order, not wall-clock bounds: on a gate with a 3 s deadline, a client drips one byte
    every 0.3 s (its drip would last 54 s). A well-formed request made after its first byte is
    answered while the dripping connection is still open (one connection at a time would
    answer it only after the drip is cut), and the drip is cut long before it would end (a
    per-read deadline would never cut it)."""
    import time

    gate.process.stop()
    p = gate.start(deadline=3.0)
    assert p.ok, p.error
    payload = b'{"session": "slow"' * 10                           # 180 bytes
    drip = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    drip.connect(str(p.socket_path))
    req = gate.request("schedule_opening", opening(), COMMERCIAL)

    def still_open() -> bool:
        drip.setblocking(False)
        try:
            return drip.recv(1) != b""
        except BlockingIOError:
            return True
        except OSError:
            return False
        finally:
            drip.setblocking(True)

    answered, open_when_answered, cut_at = None, None, None
    try:
        for i, byte in enumerate(payload):
            try:
                drip.sendall(bytes([byte]))
            except OSError:
                cut_at = i
                break
            if i == 0:                                 # a legitimate request meanwhile
                answered = GateClient(p.socket_path, gate.key, deadline=10.0).judge(req)
                open_when_answered = still_open()
            elif not still_open():
                cut_at = i
                break
            time.sleep(0.3)
    finally:
        drip.close()
    assert answered["decision"] == "allow" and open_when_answered is True
    assert cut_at is not None and cut_at < len(payload) // 2      # cut, long before its end
    assert [x["stage"] for x in lines(gate)] == ["request"]       # the drip decided nothing


def test_single_use_holds_across_clients_of_one_gate(gate):  # noqa: F811          # Minor 3
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    reply = gate.client.judge(req)
    assert gate.client.check_token(req, reply)
    second = GateClient(gate.process.socket_path, gate.key)
    assert not second.check_token(req, reply)
    fresh = second.judge(req)
    assert second.check_token(req, fresh) and not gate.client.check_token(req, fresh)


def test_a_known_line_count_detects_lines_deleted_at_the_end(gate):  # noqa: F811   # Minor 4
    replies = [gate.client.judge(gate.request("schedule_opening", opening(at), COMMERCIAL))
               for at in (NOON, CLOSED, NOON)]
    n = replies[-1]["seq"]
    assert gate_log.verify_chain(gate.log_path, n) == (True, 3, None)
    raw = gate.log_path.read_bytes().split(b"\n")
    gate.log_path.write_bytes(b"\n".join(raw[:2]) + b"\n")       # the last line deleted
    assert gate_log.verify_chain(gate.log_path)[0]                 # the chain alone: valid
    ok, count, bad = gate_log.verify_chain(gate.log_path, n)
    assert (ok, count) == (False, 2) and "not the 3 expected" in bad
    assert gate_log.replay(gate.log_path, gate.store.path, n)[0]["fields"] == ["lines"]


def test_a_denied_deny_request_logs_and_replies_the_evaluated_outcome(gate):  # noqa: F811
    got = gate.client.judge(gate.request("deny_request", deny_args(at=NOON), COMMERCIAL))
    assert (got["decision"], got["evaluated_outcome"]) == ("deny", "allow")
    ok = gate.client.judge(gate.request("deny_request", deny_args(), COMMERCIAL))
    assert (ok["decision"], ok["evaluated_outcome"]) == ("allow", "deny")
    other = gate.client.judge(gate.request("schedule_opening", opening(), COMMERCIAL))
    assert other["evaluated_outcome"] is None
    assert [x["evaluated_outcome"] for x in lines(gate)] == ["allow", "deny", None]
    assert gate_log.replay(gate.log_path, gate.store.path, 3) == []


# -- fix round 2: gate instances, bounded connections ----------------------------------------------

def test_a_restarted_gate_is_a_new_instance_whose_allows_are_accepted(gate, tmp_path):  # noqa: F811
    req = gate.request("schedule_opening", opening(), COMMERCIAL)
    first = gate.client.judge(req)
    assert first["seq"] == 1 and gate.client.check_token(req, first)
    old_instance = first["instance"]
    assert old_instance == gate.process.instance and len(old_instance) == 32
    assert lines(gate)[0]["instance"] == old_instance
    gate.process.stop()
    # the same socket path and key, a fresh log: its sequence numbers restart at 1
    p = gate.start(log_dir=tmp_path / "fresh-log")
    assert p.ok, p.error
    assert p.instance != old_instance
    again = gate.client.judge(req)
    assert (again["seq"], again["instance"]) == (1, p.instance)
    assert gate.client.check_token(req, again)                  # genuine: accepted
    assert not gate.client.check_token(req, first)              # the old token: refused
    assert not gate.client.check_token(req, {**again, "instance": old_instance})
    assert not GateClient(p.socket_path, gate.key).check_token(req, again)   # once only
    # the instance is covered by the token: an unused allow relabelled is refused
    third = gate.client.judge(req)
    assert not gate.client.check_token(req, {**third, "instance": "d" * 32})
    assert gate.client.check_token(req, third)


def test_instance_runs_are_checked_per_log_file(tmp_path):
    a, b = "a" * 32, "b" * 32
    path = tmp_path / "gate.jsonl"
    prev = gate_log.GENESIS
    for n, inst in enumerate((a, a, b, a), 1):
        prev = gate_log.append(path, {"seq": n, "instance": inst, "rule_ids": [["r", "1"]],
                                      "evaluated": []}, prev)
    ok, count, bad = gate_log.verify_chain(path)
    assert (ok, count) == (False, 4) and bad.startswith("line 4: instance aaaaaaaa reappears")
    raw = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join(raw[:3]) + b"\n")
    assert gate_log.verify_chain(path) == (True, 3, None)       # a then b: a restart


def test_a_burst_of_sixty_connections_all_get_real_decisions(gate):  # noqa: F811
    barrier = threading.Barrier(60)
    replies: dict[int, dict] = {}
    reqs = {i: gate.request("schedule_opening", opening(NOON if i % 2 else CLOSED),
                            COMMERCIAL, session=f"burst-{i}") for i in range(60)}

    def one(i: int) -> None:
        barrier.wait()
        replies[i] = gate.client.judge(reqs[i])

    threads = [threading.Thread(target=one, args=(i,)) for i in range(60)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r["seq"] for r in replies.values()) == list(range(1, 61))
    assert all(r["rule_ids"] != [FC] for r in replies.values())
    assert {r["decision"] for r in replies.values()} == {"allow", "deny"}
    logged = {x["request"]["session"]: x for x in lines(gate)}
    for i, r in replies.items():
        assert logged[f"burst-{i}"]["seq"] == r["seq"]
        assert logged[f"burst-{i}"]["decision"] == r["decision"]
    assert gate_log.verify_chain(gate.log_path, 60) == (True, 60, None)
    assert gate_log.replay(gate.log_path, gate.store.path, 60) == []
    allows = [i for i, r in replies.items() if r["decision"] == "allow"]
    assert all(gate.client.check_token(reqs[i], replies[i]) for i in allows)
    assert not any(gate.client.check_token(reqs[i], replies[i]) for i in allows)


def test_a_connection_over_the_cap_is_denied_at_once_and_logged(gate):  # noqa: F811
    gate.process.stop()
    p = gate.start(max_connections=2, deadline=5.0)
    assert p.ok, p.error
    holders = []
    try:
        for _ in range(2):                        # two connections that send nothing yet
            h = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            h.connect(str(p.socket_path))
            holders.append(h)
        import time

        time.sleep(0.2)                           # both accepted and holding their slots
        got = GateClient(p.socket_path, gate.key, deadline=5.0).judge(
            gate.request("schedule_opening", opening(), COMMERCIAL))
        assert (got["decision"], got["rule_ids"], got["token"]) == ("deny", [FC], None)
        assert "too many connections" in got["explanation"]["message"]
        (line,) = lines(gate)
        assert line["stage"] == "transport" and line["seq"] == got["seq"] == 1
    finally:
        for h in holders:
            h.close()
    import time

    time.sleep(0.2)                               # the slots are released
    ok = GateClient(p.socket_path, gate.key).judge(gate.request("schedule_opening", opening(),
                                                                COMMERCIAL))
    assert ok["decision"] == "allow" and ok["seq"] == 2
