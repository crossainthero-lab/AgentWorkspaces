"""Client for the agent-workspacesd local API (docs/api.md).

Connects to the user's unix socket and sends newline-JSON requests. No login and no token: the daemon serves the
user who owns the socket. An agent's identity (`identity`, {"kind", "session", "project"}) travels in the `agent`
field of every request, so the daemon can tell whose workspace a call is about.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from typing import Any, Dict, Iterator, Optional

from . import API_VERSION, paths

# Calls that are safe to repeat after a lost connection (no side effect). Anything else is never resent
# once it may have been delivered.
READ_ONLY = {"hello", "workspace.list", "workspace.get", "workspace.status", "workspace.usage",
             "app.list", "exec.status", "screen.screenshot", "screen.info", "window.list", "clipboard.get"}

CONNECT_WAIT = 5.0      # seconds to keep trying while the daemon's listen queue is full


class ApiError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class Client:
    def __init__(self, base: Optional[str] = None, identity: Optional[Dict[str, str]] = None,
                 autostart: bool = True, timeout: float = 30.0):
        self.path = os.path.join(base, "api.sock") if base else paths.api_socket()
        self.base = os.path.dirname(self.path)
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self._buf = b""
        self._id = 0
        self.autostart = autostart and not os.environ.get("AW_NO_AUTOSTART")
        self.identity = identity

    # ---- connection
    def connect(self) -> "Client":
        if self.sock:
            return self
        try:
            self._open()
        except BlockingIOError:
            # something IS listening, only too busy to take us: never a reason to start a second daemon
            raise ApiError("E_BUSY", f"agent-workspacesd is too busy to accept a connection (socket {self.path}); "
                           "nothing was sent: try again")
        except OSError:
            if not self.autostart:
                raise ApiError("E_NO_DAEMON", f"agent-workspacesd is not running (socket {self.path})")
            self._spawn_daemon()
            self._open()
        return self

    def _open(self):
        end, pause = time.monotonic() + CONNECT_WAIT, 0.005
        while True:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            try:
                s.connect(self.path)
                break
            except BlockingIOError:             # EAGAIN: the listen queue is full for the moment
                s.close()
                if time.monotonic() >= end:
                    raise
                time.sleep(pause)
                pause = min(pause * 2, 0.2)
            except OSError:
                s.close()
                raise
        self.sock = s
        self._buf = b""

    def _spawn_daemon(self):
        from . import service
        if service.use_systemd():                   # the installed user unit first, when this is the normal socket
            ok, _ = service.start_unit()
            if ok:
                end = time.monotonic() + 8
                while time.monotonic() < end:
                    if service.alive(self.path):
                        return
                    time.sleep(0.1)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ)
        env.setdefault("AW_IDLE_EXIT_SECONDS", "1800")     # on-demand daemon: leave nothing behind when unused
        env["PYTHONPATH"] = root + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        log = os.path.join(paths.ensure_private_dir(paths.base_dir()), "daemon.log")
        subprocess.Popen([sys.executable, "-m", "aw.daemon"], env=env, stdin=subprocess.DEVNULL,
                         stdout=open(log, "ab"), stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if os.path.exists(self.path):
                try:
                    t = socket.socket(socket.AF_UNIX)
                    t.connect(self.path)
                    t.close()
                    return
                except OSError:
                    pass
            time.sleep(0.05)
        raise ApiError("E_NO_DAEMON", f"could not start agent-workspacesd (see {log})")

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def _readline(self) -> bytes:
        while b"\n" not in self._buf:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise ApiError("E_DISCONNECTED", "daemon closed the connection")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    # ---- calls
    def _send(self, method: str, params: Dict[str, Any]) -> int:
        self._id += 1
        req: Dict[str, Any] = {"v": API_VERSION, "id": self._id, "method": method, "params": params}
        if self.identity:
            req["agent"] = self.identity
        self.sock.sendall((json.dumps(req) + "\n").encode())
        return self._id

    def _roundtrip(self, method: str, params: Dict[str, Any]) -> Any:
        rid = self._send(method, params)
        while True:
            msg = json.loads(self._readline())
            if "event" in msg:
                continue  # events are only consumed through events()
            if msg.get("id") != rid:
                continue
            if msg.get("ok"):
                return msg["result"]
            e = msg.get("error") or {}
            raise ApiError(e.get("code", "E_UNKNOWN"), e.get("message", ""))

    def call(self, method: str, **params) -> Any:
        self.connect()
        return self._with_reconnect(method, params)

    def _with_reconnect(self, method, params):
        try:
            self.connect()          # an earlier call of a series may have closed the socket
            try:
                return self._roundtrip(method, params)
            except (BrokenPipeError, ConnectionResetError, ApiError) as e:
                if isinstance(e, ApiError) and e.code != "E_DISCONNECTED":
                    raise
                self.close()
                if method not in READ_ONLY:
                    raise ApiError("E_DISCONNECTED", "connection to the daemon was lost during a call that changes "
                                   "state; its outcome is unknown. Check the workspace before repeating it.")
                self.connect()      # idempotent call: safe to repeat on a fresh connection (daemon restart)
                return self._roundtrip(method, params)
        except socket.timeout:
            self.close()            # the late answer must never be read as the answer to a later call
            raise ApiError("E_TIMEOUT", f"no answer to {method} within {self.timeout:g} s; outcome unknown; "
                           "check before repeating")

    def subscribe(self, workspaces=None, types=None):
        """Turn this connection into an event stream and wait for the daemon's acknowledgement (so nothing that
        happens afterwards can be missed); read with next_event()."""
        self.timeout = None
        self.connect()
        self.sock.settimeout(None)
        rid = self._send("events.subscribe", {"workspaces": workspaces or [], "types": types or []})
        while True:
            msg = json.loads(self._readline())
            if msg.get("id") == rid:
                if not msg.get("ok", True):
                    e = msg.get("error") or {}
                    raise ApiError(e.get("code", "E_UNKNOWN"), e.get("message", ""))
                return

    def next_event(self) -> Dict[str, Any]:
        """Block until the next event arrives (ApiError E_DISCONNECTED when the daemon goes away)."""
        while True:
            msg = json.loads(self._readline())
            if "event" in msg:
                return msg

    def events(self, workspaces=None, types=None) -> Iterator[Dict[str, Any]]:
        self.timeout = None
        self.connect()
        self.sock.settimeout(None)
        rid = self._send("events.subscribe", {"workspaces": workspaces or [], "types": types or []})
        while True:
            msg = json.loads(self._readline())
            if msg.get("id") == rid and not msg.get("ok", True):
                e = msg.get("error") or {}
                raise ApiError(e.get("code", "E_UNKNOWN"), e.get("message", ""))
            if "event" in msg:
                yield msg
