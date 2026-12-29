"""The gate process (Phase 4 spec §12.6, P5, P13, P15, P23, P31, P38; Task 18):

    adr gate serve --store S --bindings ID --log DIR --socket PATH --key-fd N
                   [--units ID] [--models PATH] [--deadline SECONDS]
    python -m adr_store.gate.server (the same arguments)

**Startup.** The HMAC key is read whole from the inherited file descriptor `--key-fd` (a pipe
the parent writes and closes) and then lives only in memory: it is never written to the log,
a file, an argument, an environment variable or a message. The review model is read once from
`--models` (default the repo's `config/models.json`) because loading bindings checks each
review's served model; a missing or invalid file stops the gate here. The bindings are loaded
only through `manifest.load_bindings` (every hash, sign-off and draw verified); the units id
must be the one the bindings were built against (default: that one); the 33 CFR 117 versions
come from the snapshot's applicability overlay and the sections of each from the rule cards of
the units build. An existing log must verify end to end (`log.verify_chain`) and is
continued. The socket's directory must be private (mode 0700; it is created so when absent)
and the socket is made 0600. Any startup failure prints one line on stderr and exits 2, with
no socket: a client then meets silence, which it treats as a fail-closed deny.

**Stopping.** From the bind onward SIGTERM and SIGINT, one or many, only ask for a stop: the
handler records it and wakes the accept loop, which ends; the socket is closed and removed and
the gate exits 0 (2 when it could not listen, with the socket removed all the same). Nothing is
interrupted, so a stop waits for what the main thread is doing: a failed accept's back-off
(`ACCEPT_BACKOFF_S`), or the refusal of a connection over the cap, which waits its turn behind at
most one decision for each connection being served and then has `DRAIN_S` to send its reply.
Connections being served are not waited for: they end with the process.

**Instance.** At startup the gate draws a random instance id (16 bytes from `secrets`, hex);
it is in every reply and log line and in every token's HMAC payload, so a restarted gate's
sequence numbers (which continue its log, or restart with a fresh one) never make a genuine
allow look used, and an old instance's token never verifies for a new one.

**Protocol.** One connection per request: one JSON object on one line, at most
`MAX_REQUEST_BYTES` bytes, `{session, caller, tool, args, as_of, facts, units}` with `facts`
`{name: {value, source ("record" or "user"), seq?}}` (P13, P33: facts only from the
environment's record; `args` define only the action). The reply is one line, `{seq,
decision, rule_ids, deciding_sections, missing_facts, next_allowed, explanation: {message,
rule_text}, evaluated_outcome, instance, token}`, with a token (`tokens.sign`) on allows only and
`evaluated_outcome` the outcome of the opening a `deny_request` judged (None otherwise).
Each connection runs on its own thread and must deliver its whole request within the I/O
deadline (`IO_DEADLINE_S`, one end time for the whole read; P38: a clock input that can only
deny), so a slow client never delays another; at most `MAX_CONNECTIONS` (64) are served at
once, and a connection over the cap gets an immediate fail-closed deny, logged as a transport
line, and is closed; the listen backlog is `BACKLOG` (128), and a failed `accept` backs off
`ACCEPT_BACKOFF_S` instead of spinning. Decisions are made one at a time (one sequence, one
chain). Any failure while reading, judging or replying is a fail-closed deny (logged when
the log can be written: an unparseable, unencodable or too deeply nested request is a
`transport` line), and the gate keeps serving.

**Every request** is first checked against the gate's state: the bindings manifest and data
file are stat-ed and, when either changed, the set is loaded again; a set that no longer loads
(an altered manifest, an unsigned binding) denies every request until it loads again. Then
`evaluate_request`: a malformed request (not an object, other keys, wrong types, a fact
without a value or with another source), a units id other than the loaded one, or anything
`decide.judge` fails closed on (an unknown tool or target, malformed arguments or facts, an
evaluation error) is a deny under `adr.gate.fail-closed@1`; otherwise the decision of §12.6.
An oversized or unparseable request is a `transport` deny (`log` module text). The log line is
written before the reply; when it cannot be written the reply is a fail-closed deny without a
token (and the sequence number is not used).

**Visibility (P5).** Enforcement ignores what the caller may read. The explanation's
`rule_text` gives each deciding rule's card text when the caller can see its document under
the current ACL (`acl.resolve` per request, against the store's HEAD), else None; system rules
give their fixed text. An ACL that cannot be resolved (stale: the ACL freshness check, the
other clock input that can only deny) withholds every rule text.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import selectors
import signal
import socket
import stat
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

from adr_store import acl as acl_mod
from adr_store.bindings import decide as dm
from adr_store.bindings.decide import Decision, Enforcement, fail_closed
from adr_store.gate import log as gate_log
from adr_store.gate import tokens

__all__ = ["FACT_SOURCES", "IO_DEADLINE_S", "MAX_CONNECTIONS", "MAX_REQUEST_BYTES",
           "REQUEST_KEYS", "Gate",
           "decision_fields", "evaluate_request", "load_enforcement", "main", "serve"]

MAX_REQUEST_BYTES = 65_536
IO_DEADLINE_S = 30.0
REQUEST_KEYS = ("args", "as_of", "caller", "facts", "session", "tool", "units")
FACT_SOURCES = ("record", "user")
FACT_KEYS = ("seq", "source", "value")
MAX_CONNECTIONS = 64          # connections served at once; more get an immediate deny
BACKLOG = 128
ACCEPT_BACKOFF_S = 0.05
DRAIN_BYTES = 4 * MAX_REQUEST_BYTES
DRAIN_S = 1.0


class GateStartError(Exception):
    """The gate cannot start (module text); the message never holds the key."""


# -- the enforcement context -----------------------------------------------------------------------

def load_enforcement(store_path: Path, bindings_id: str, units_id: str | None = None
                     ) -> Enforcement:
    """The bindings `bindings_id` (loaded through `load_bindings`, which verifies them), the
    33 CFR 117 versions of their snapshot and the rule cards of the units build (`units_id`,
    default the bindings'); the versions' dates are those of that build's decision set. Raises
    when any of them does not load, the ids disagree or a binding is of a retired card
    (`manifest.refuse_retired`)."""
    from adr_store.applicability import built_overlay
    from adr_store.bindings.manifest import BindingsError, load_bindings, refuse_retired
    from adr_store.units import overlay as units_overlay
    from adr_store.units.envelope import is_retired

    m, bindings = load_bindings(store_path, bindings_id)
    units_id = units_id or m.units_id
    if units_id != m.units_id:
        raise BindingsError(f"bindings {bindings_id[:12]} were built against units "
                            f"{m.units_id[:12]}, not {units_id[:12]}")
    um = units_overlay.load_units_manifest(store_path, units_id)
    if um.snapshot != m.snapshot:
        raise BindingsError(f"units {units_id[:12]} are of snapshot {um.snapshot[:12]}, the "
                            f"bindings of {m.snapshot[:12]}")
    overlay = built_overlay(store_path, um, units_id)
    if overlay is None:
        raise BindingsError(f"no applicability overlay for snapshot {m.snapshot[:12]}")
    envelopes = {d: env for d, env in overlay.records.items() if env.chain_id == dm.CHAIN}
    cards = units_overlay.load_units(store_path, um, "rule_card")
    refuse_retired(bindings, cards)
    texts = {(u.canonical_ref, u.doc_id): u.body["text"] for u in cards
             if u.doc_id in envelopes and not is_retired(u)}
    known: dict[str, set[tuple[str, int]]] = {}
    for doc, section, draw in m.known_draws:
        known.setdefault(doc, set()).add((section, draw))
    return Enforcement(bindings_id, units_id, m.snapshot, tuple(bindings), envelopes,
                       {d: frozenset(k) for d, k in known.items()}, texts)


def _request_problem(req: object, units_loaded: str) -> str | None:
    if not isinstance(req, dict):
        return "malformed request: not a JSON object"
    keys = sorted(map(str, req))
    if keys != list(REQUEST_KEYS):
        return f"malformed request: keys {', '.join(keys)[:200]} are not {', '.join(REQUEST_KEYS)}"
    for k in ("session", "caller", "tool", "as_of", "units"):
        if not isinstance(req[k], str):
            return f"malformed request: {k} must be a string"
    if not isinstance(req["args"], dict) or not isinstance(req["facts"], dict):
        return "malformed request: args and facts must be objects"
    for name, entry in req["facts"].items():
        if not isinstance(entry, dict) or "value" not in entry or "source" not in entry or \
                any(k not in FACT_KEYS for k in entry):
            return f"malformed request: fact {name[:40]!r} is not {{value, source, seq?}}"
        if entry["source"] not in FACT_SOURCES:
            return f"malformed request: fact {name[:40]!r} has source other than record or user"
        if "seq" in entry and (type(entry["seq"]) is not int or entry["seq"] < 0):
            return f"malformed request: fact {name[:40]!r} has a bad seq"
    if req["units"] != units_loaded:
        return f"stale units id: {req['units'][:12]} is not the loaded {units_loaded[:12]}"
    return None


def evaluate_request(enf: Enforcement, req: object, units_loaded: str) -> Decision:
    """The gate's decision on a parsed request (module text): fail closed on a malformed request
    or another units id, else `decide.judge`. Never raises."""
    problem = _request_problem(req, units_loaded)
    if problem is not None:
        return fail_closed(problem)
    return dm.judge(enf, req["tool"], req["args"], req["facts"], req["as_of"])


def decision_fields(d: Decision) -> dict:
    """The logged fields of a decision (compared by `log.replay`)."""
    return {"decision": d.outcome, "rule_ids": [list(r) for r in d.rule_ids],
            "deciding_sections": list(d.deciding_sections),
            "missing_facts": list(d.missing_facts), "next_allowed": d.next_allowed,
            "evaluated": [dict(e.__dict__) for e in d.evaluated],
            "fail_closed": d.fail_closed, "evaluated_outcome": d.evaluated_outcome,
            "message_sha256": d.message_sha256}


# -- the gate --------------------------------------------------------------------------------------

def _stat_key(path: Path) -> tuple | None:
    try:
        s = path.stat()
    except OSError:
        return None
    return (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


class Gate:
    """One gate's state: the key, the loaded bindings, the log position. `handle` turns the
    bytes of one request into the reply (module text)."""

    def __init__(self, store_path: Path, bindings_id: str, units_id: str | None, log_dir: Path,
                 key: bytes):
        from adr_store.bindings.manifest import _find

        if not isinstance(key, bytes) or len(key) < tokens.MIN_KEY_BYTES:
            raise GateStartError(f"the key must be at least {tokens.MIN_KEY_BYTES} bytes")
        self._key = key
        self.store_path = Path(store_path)
        self.bindings_id = bindings_id
        try:
            self.enf = load_enforcement(self.store_path, bindings_id, units_id)
            self.manifest = _find(self.store_path, "bindings", bindings_id, "bindings")
        except Exception as e:  # noqa: BLE001 - the gate does not start on bindings it cannot load
            raise GateStartError(f"bindings {bindings_id[:12]} do not load: {e}") from e
        from adr_store.bindings.manifest import BindingsManifest

        data = BindingsManifest.model_validate_json(self.manifest.read_bytes()).file
        self.files = (self.manifest, self.manifest.parent / data)
        self.state = tuple(_stat_key(p) for p in self.files)
        self.units_id = self.enf.units_id
        self.broken: str | None = None
        self.log_path = Path(log_dir) / gate_log.LOG_NAME
        ok, n, bad = gate_log.verify_chain(self.log_path)
        if not ok:
            raise GateStartError(f"{self.log_path} does not verify: {bad}")
        lines = gate_log.read_lines(self.log_path)
        self.seq = n
        self.prev = gate_log.GENESIS if not lines else gate_log._sha256(lines[-1])
        self._acl_cache: OrderedDict = OrderedDict()   # parsed ACL snapshots (acl.resolve)
        self._lock = threading.Lock()                  # one decision at a time (seq, chain)
        self.instance = secrets.token_hex(16)          # this process's id (tokens, log, replies)
        self.max_connections = MAX_CONNECTIONS

    # -- state ----------------------------------------------------------------------------------

    def _check_state(self) -> str | None:
        """Why the loaded bindings cannot be trusted now, or None (re-loaded when a file
        changed)."""
        now = tuple(_stat_key(p) for p in self.files)
        if now != self.state:
            try:
                self.enf = load_enforcement(self.store_path, self.bindings_id, self.units_id)
                self.broken = None
            except Exception as e:  # noqa: BLE001 - bindings that do not load deny everything
                self.broken = f"the bindings manifest no longer verifies: {e}"[:300]
            self.state = now
        return self.broken

    def _rule_text(self, caller: object, d: Decision) -> dict[str, str | None]:
        visible: frozenset[str] = frozenset()
        try:
            head = (self.store_path / "HEAD").read_text(encoding="utf-8").strip()
            visible = frozenset(acl_mod.resolve(self.store_path, caller, head,
                                                cache=self._acl_cache).docs)
        except Exception:  # noqa: BLE001 - no resolvable access: every rule text withheld
            pass
        out: dict[str, str | None] = {}
        for rule_id, _ in d.rule_ids:
            if rule_id in dm.SYSTEM_TEXT:
                out[rule_id] = dm.SYSTEM_TEXT[rule_id]
                continue
            doc = d.sources.get(rule_id)
            out[rule_id] = self.enf.texts.get((rule_id, doc)) if doc in visible else None
        return out

    # -- one request ----------------------------------------------------------------------------

    def _judge(self, raw: bytes, oversized: bool) -> tuple[Decision, object, str]:
        """(the decision, the request object or None, the stage) for the request bytes."""
        if oversized:
            return fail_closed(f"oversized request (more than {MAX_REQUEST_BYTES} bytes)"), \
                None, "transport"
        if (broken := self._check_state()) is not None:
            return fail_closed(broken), None, "transport"
        try:
            req = json.loads(raw.decode("utf-8"))
            gate_log.canonical_line({"request": req})        # loggable: UTF-8, not too deep
        except Exception as e:  # noqa: BLE001 - any unreadable request is a fail-closed deny
            return fail_closed(f"malformed request: not loggable JSON ({type(e).__name__})"), \
                None, "transport"
        return evaluate_request(self.enf, req, self.units_id), req, "request"

    def handle(self, raw: bytes, *, oversized: bool = False, overloaded: bool = False
               ) -> dict:
        """The reply to the request bytes `raw` (one line, newline excluded), the log line
        written first (module text). Never raises: any failure is a fail-closed deny, logged
        when the log can be written. Requests are decided one at a time."""
        with self._lock:
            try:
                if overloaded:
                    d, req, stage = fail_closed(f"too many connections (more than "
                                                f"{self.max_connections})"), None, "transport"
                else:
                    d, req, stage = self._judge(raw, oversized)
            except Exception as e:  # noqa: BLE001 - a failure on the enforcement path denies
                d, req, stage = fail_closed(f"the request could not be judged "
                                            f"({type(e).__name__})"), None, "transport"
            caller = req.get("caller") if isinstance(req, dict) else None
            seq = self.seq + 1
            line = {"seq": seq, "instance": self.instance, "stage": stage,
                    "request": req if stage == "request" else None,
                    "request_sha256": gate_log._sha256(raw), "request_bytes": len(raw),
                    "bindings": self.bindings_id, "units_loaded": self.units_id,
                    **decision_fields(d), "token_issued": d.outcome == "allow"}
            try:
                sha = gate_log.append(self.log_path, line, self.prev)
            except Exception:  # noqa: BLE001 - an unwritten decision is never an allow
                return self._reply(None, fail_closed("the decision log cannot be written"),
                                   caller, None)
            self.seq, self.prev = seq, sha
            try:
                return self._reply(seq, d, caller, req)
            except Exception as e:  # noqa: BLE001 - logged as decided; replied as a deny
                return self._reply(None, fail_closed(f"the reply could not be built "
                                                     f"({type(e).__name__})"), None, None)

    def _reply(self, seq, d: Decision, caller, signed_req) -> dict:
        token = None
        if d.outcome == "allow" and isinstance(signed_req, dict) and seq is not None:
            token = tokens.sign(self._key, signed_req, "allow", seq, self.instance)
        return {"seq": seq, "instance": self.instance, "decision": d.outcome,
                "rule_ids": [list(r) for r in d.rule_ids],
                "deciding_sections": list(d.deciding_sections),
                "missing_facts": list(d.missing_facts), "next_allowed": d.next_allowed,
                "evaluated_outcome": d.evaluated_outcome,
                "explanation": {"message": d.message, "rule_text": self._rule_text(caller, d)},
                "token": token}


# -- the socket ------------------------------------------------------------------------------------

def _read_key(fd: int) -> bytes:
    chunks = []
    try:
        while True:
            b = os.read(fd, 4096)
            if not b:
                break
            chunks.append(b)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    return b"".join(chunks)


def _private_dir(path: Path) -> None:
    if not path.exists():
        path.mkdir(mode=0o700, parents=True)
    s = path.stat()
    if not stat.S_ISDIR(s.st_mode) or s.st_mode & 0o077 or s.st_uid != os.getuid():
        raise GateStartError(f"{path}: the socket directory must be ours with mode 0700")


def _receive(conn: socket.socket, deadline: float) -> tuple[bytes | None, bool]:
    """(the request line without its newline, oversized?) read within `deadline` seconds in
    all (one end time for the whole request, so a slow client cannot hold the connection
    longer); None on silence, the deadline, or EOF without a request."""
    buf = bytearray()
    end = time.monotonic() + deadline
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return None, False
        try:
            conn.settimeout(left)
            chunk = conn.recv(65536)
        except OSError:
            return None, False
        if not chunk:
            return (bytes(buf) if buf else None), False
        nl = chunk.find(b"\n")
        if nl >= 0:
            buf += chunk[:nl]
            return (bytes(buf), False) if len(buf) <= MAX_REQUEST_BYTES else (None, True)
        buf += chunk
        if len(buf) > MAX_REQUEST_BYTES:
            return None, True


def _drain(conn: socket.socket) -> None:
    """Read and drop what the client still sends (bounded), so closing does not reset the
    connection before it reads the reply."""
    conn.settimeout(DRAIN_S)
    left = DRAIN_BYTES
    with contextlib.suppress(OSError):
        while left > 0:
            chunk = conn.recv(min(65536, left))
            if not chunk:
                break
            left -= len(chunk)


def _refuse(gate: Gate, conn: socket.socket) -> None:
    """A connection over the cap: an immediate fail-closed deny (logged as a transport line),
    then closed. Never raises."""
    with conn:
        try:
            reply = gate.handle(b"", overloaded=True)
            conn.settimeout(DRAIN_S)
            conn.sendall(json.dumps(reply, sort_keys=True, ensure_ascii=True).encode("ascii")
                         + b"\n")
        except Exception:  # noqa: BLE001 - one connection's failure never stops the gate
            pass


def _serve_one(gate: Gate, conn: socket.socket, deadline: float,
               slots: threading.BoundedSemaphore) -> None:
    """One connection, on its own thread: the request read within the deadline, decided (one
    at a time, `Gate.handle`), the reply sent, its slot released. Never raises."""
    with conn:
        try:
            raw, oversized = _receive(conn, deadline)
            if raw is None and not oversized:
                return                               # silence: no request, no decision
            reply = gate.handle(raw or b"", oversized=oversized)
            data = json.dumps(reply, sort_keys=True, ensure_ascii=True).encode("ascii")
            conn.settimeout(deadline)
            conn.sendall(data + b"\n")
            conn.shutdown(socket.SHUT_WR)
            _drain(conn)
        except Exception:  # noqa: BLE001 - one connection's failure never stops the gate
            pass
        finally:
            slots.release()


class _Stop:
    """A stop asked for by SIGTERM or SIGINT. The handler only records it (`asked`), so it never
    interrupts what the main thread is doing, and Python's wakeup descriptor makes this object
    readable, so a signal that lands just before a select still ends that select. A SIGINT the
    process was started with ignored (a shell's background job) stays ignored."""

    def __init__(self) -> None:
        self.asked = False
        self._previous: dict[int, object] = {}
        self._wakeup: int | None = None
        self._r, self._w = socket.socketpair()
        self._r.setblocking(False)
        self._w.setblocking(False)

    def _ask(self, signum, frame) -> None:
        self.asked = True

    def fileno(self) -> int:
        return self._r.fileno()

    def install(self) -> None:
        """Take both signals over; ValueError outside the main thread (`signal.signal`)."""
        self._wakeup = signal.set_wakeup_fd(self._w.fileno(), warn_on_full_buffer=False)
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous = signal.getsignal(signum)
            if signum == signal.SIGINT and previous is signal.SIG_IGN:
                continue
            signal.signal(signum, self._ask)
            self._previous[signum] = previous

    def drain(self) -> None:
        """Drop the wakeup bytes, so a signal that is no stop does not keep the loop awake."""
        with contextlib.suppress(BlockingIOError):
            while self._r.recv(4096):
                pass

    def restore(self, *, ignore: bool) -> None:
        """Give the signals and the wakeup descriptor back as `install` found them; with
        `ignore` the signals are ignored instead (the process is about to end)."""
        for signum, previous in self._previous.items():
            if ignore:
                signal.signal(signum, signal.SIG_IGN)
            elif previous is not None:            # None: not set from Python, nothing to set
                signal.signal(signum, previous)
        if self._wakeup is not None:
            signal.set_wakeup_fd(self._wakeup)
        self._r.close()
        self._w.close()


def _accept_until(stop: _Stop, srv: socket.socket, gate: Gate, deadline: float,
                  max_connections: int) -> None:
    """Serve the connections of `srv` until a stop is asked for (module text)."""
    slots = threading.BoundedSemaphore(max_connections)
    srv.setblocking(False)              # a connection gone since the select never blocks accept
    with selectors.DefaultSelector() as sel:
        sel.register(srv, selectors.EVENT_READ)
        sel.register(stop, selectors.EVENT_READ)
        while not stop.asked:
            if not any(key.fileobj is srv for key, _ in sel.select()):
                stop.drain()
                continue
            try:
                conn, _ = srv.accept()
            except BlockingIOError:         # the connection went away: select again
                continue
            except OSError:                 # e.g. out of descriptors: back off, never spin
                time.sleep(ACCEPT_BACKOFF_S)
                continue
            conn.setblocking(True)          # some systems pass the listener's mode on
            if not slots.acquire(blocking=False):
                _refuse(gate, conn)
                continue
            threading.Thread(target=_serve_one, args=(gate, conn, deadline, slots),
                             daemon=True).start()


def serve(store_path: Path, bindings_id: str, units_id: str | None, log_dir: Path,
          socket_path: Path, key_fd: int, *, models: Path | None = None,
          deadline: float = IO_DEADLINE_S, max_connections: int = MAX_CONNECTIONS,
          process_ends: bool = False) -> int:
    """Run the gate until a stop (module text); 2 when it cannot start. Main thread only (the
    signal handlers; ValueError elsewhere, with nothing bound). The caller's handlers and
    wakeup descriptor are put back at the end. With `process_ends` (the commands, which exit
    with the result) SIGTERM and SIGINT are left ignored instead, so a late one cannot change
    the exit status."""
    from adr_store.bindings import review

    key = _read_key(key_fd)
    socket_path, log_dir = Path(socket_path), Path(log_dir)
    try:
        if models is None:
            from adr_eval import runner

            models = runner.MODELS_PATH
        try:
            review.use_models_file(models)
        except ValueError as e:
            raise GateStartError(f"the models config cannot be read: {e}") from e
        log_dir.mkdir(parents=True, exist_ok=True)
        gate = Gate(store_path, bindings_id, units_id, log_dir, key)
        gate.max_connections = max_connections
        _private_dir(socket_path.parent)
        if socket_path.exists() or socket_path.is_symlink():
            socket_path.unlink()
        stop = _Stop()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except (GateStartError, OSError) as e:
        print(f"error: gate: {e}", file=sys.stderr)
        return 2
    del key
    try:
        stop.install()                      # before bind: no stop leaves the socket
        try:
            srv.bind(str(socket_path))
            os.chmod(socket_path, 0o600)
            srv.listen(BACKLOG)
        except OSError as e:
            print(f"error: gate: cannot listen on {socket_path}: {e}", file=sys.stderr)
            return 2
        if not stop.asked:
            print(f"gate ready on {socket_path} (instance {gate.instance}, bindings "
                  f"{bindings_id[:12]}, units {gate.units_id[:12]}, log {gate.log_path}, "
                  f"{gate.seq} line(s) before)", flush=True)
            _accept_until(stop, srv, gate, deadline, max_connections)
        return 0
    finally:                                # neither signal interrupts this
        try:
            bound = bool(srv.getsockname())     # asked of the kernel: a failed bind owns no file
            srv.close()
            if bound:
                with contextlib.suppress(OSError):
                    socket_path.unlink()
        finally:
            stop.restore(ignore=process_ends)


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--store", type=Path, required=True, help="store directory")
    p.add_argument("--bindings", required=True, metavar="ID", help="the bindings id to enforce")
    p.add_argument("--units", default=None, metavar="ID",
                   help="the units id requests must name (default: the bindings')")
    p.add_argument("--log", type=Path, required=True, metavar="DIR",
                   help="the decision log directory (gate.jsonl; continued when present)")
    p.add_argument("--socket", type=Path, required=True, metavar="PATH",
                   help="the Unix socket (its directory must be private, mode 0700)")
    p.add_argument("--key-fd", type=int, required=True, metavar="N",
                   help="an inherited file descriptor holding the HMAC key (read to EOF)")
    p.add_argument("--models", type=Path, default=None, metavar="PATH",
                   help="the models config (default config/models.json)")
    p.add_argument("--max-connections", type=int, default=MAX_CONNECTIONS, metavar="N",
                   help=f"connections served at once; more get an immediate fail-closed deny "
                        f"(default {MAX_CONNECTIONS})")
    p.add_argument("--deadline", type=float, default=IO_DEADLINE_S, metavar="SECONDS",
                   help=f"the I/O deadline of each connection's whole request (default "
                        f"{IO_DEADLINE_S:g})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="adr gate serve",
                                 description="Run the out-of-process gate (Phase 4 §12.6).")
    add_arguments(ap)
    a = ap.parse_args(argv)
    return serve(a.store, a.bindings, a.units, a.log, a.socket, a.key_fd, models=a.models,
                 deadline=a.deadline, max_connections=a.max_connections, process_ends=True)


if __name__ == "__main__":
    sys.exit(main())
