"""agent-workspacesd: the workspace manager daemon.

Local API: newline-delimited JSON over a unix socket that only your own user can open (docs/api.md). Whoever can open
it is you, so there is nothing to log in to: no tokens, scopes, grants or approvals.

A workspace is a named desktop workspace of YOUR GNOME Shell. The daemon starts the relay of each workspace
(aw/wlproxy.py) and the apps and commands of its agent, all as you; it sees the windows of those apps through the GNOME
Shell extension's D-Bus interface (aw/shellapi.py). Agents (MCP, `agent` envelope in each request) get workspaces of
their own with `workspace.acquire`; nothing ever waits for a person.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import queue
import re
import shlex
import signal
import socket
import socketserver
import struct
import sys
import threading
import time
import traceback
from typing import Any, Dict, List, Optional

from . import API_VERSION, __version__, paths
from .manager import AGENT_KINDS, Manager, ManagerError, auto_name
from .native import NativeError

INPUT_METHODS = {"input.move", "input.click", "input.drag", "input.type", "input.key", "input.scroll",
                 "window.action", "window.move", "window.resize", "window.set_geometry", "clipboard.set"}
IDENTITY_KINDS = ("claude-code", "codex", "antigravity", "hermes", "other")
SESSION_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
MAX_PROJECT = 120


def peer_cred(sock) -> tuple:
    """(pid, uid, gid) of the process on the other end of a unix socket, from the kernel."""
    return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))


class Ident:
    """Who an agent request comes from: the `agent` envelope of the request (kind, session, project)."""

    def __init__(self, kind: str, session: str, project: str, peer_pid: Optional[int]):
        self.agent_kind, self.session, self.project, self.peer_pid = kind, session, project, peer_pid

    @classmethod
    def parse(cls, d: Any, peer_pid: Optional[int]) -> "Ident":
        if not isinstance(d, dict):
            raise ManagerError("E_BAD_IDENTITY", "this needs an 'agent' object with kind, session and project in "
                               "the request")
        kind, session, project = d.get("kind"), d.get("session"), d.get("project")
        if kind not in IDENTITY_KINDS:
            raise ManagerError("E_BAD_IDENTITY", f"agent.kind must be one of {list(IDENTITY_KINDS)}")
        if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
            raise ManagerError("E_BAD_IDENTITY", f"agent.session must match {SESSION_RE.pattern}")
        if not isinstance(project, str) or len(project) > MAX_PROJECT:
            raise ManagerError("E_BAD_IDENTITY", f"agent.project must be a string of at most {MAX_PROJECT} characters")
        return cls(kind, session, project, peer_pid)


class EventBus:
    def __init__(self):
        self.subs: List[Dict[str, Any]] = []
        self.lock = threading.Lock()

    def subscribe(self, q: "queue.Queue", workspaces: Optional[List[str]], types: Optional[List[str]]):
        s = {"q": q, "ws": set(workspaces or []), "types": set(types or [])}
        with self.lock:
            self.subs.append(s)
        return s

    def unsubscribe(self, s):
        with self.lock:
            if s in self.subs:
                self.subs.remove(s)

    def emit(self, typ: str, data: Dict[str, Any]):
        ev = {"v": API_VERSION, "event": typ, "data": data, "ts": time.time()}
        with self.lock:
            subs = list(self.subs)
        for s in subs:
            if s["types"] and not any(typ == t or typ.startswith(t.rstrip("*")) and t.endswith("*")
                                      for t in s["types"]):
                continue
            if s["ws"] and data.get("id") not in s["ws"]:     # match on the immutable id only, never on names
                continue
            try:
                s["q"].put_nowait(ev)
            except queue.Full:
                pass


def _order(ws) -> tuple:
    return (ws.order or 0, ws.created_at)


def _numbered(base: str, n: int) -> str:
    """The n-th name of a series ("base", "base-2", ...), within the 40 characters a name may have."""
    if n == 1:
        return base
    suffix = f"-{n}"
    return base[:40 - len(suffix)].rstrip("-._ ") + suffix


def _is_numbered(name: str, base: str) -> bool:
    m = re.search(r"-([0-9]{1,6})$", name)
    return name == base or bool(m and int(m.group(1)) > 1 and name == _numbered(base, int(m.group(1))))


def _seconds_or_bytes(value: Any, default: float, most: float) -> float:
    if value is None:
        return default
    v = float(value)
    if v != v:
        raise ManagerError("E_BAD_ARGS", "not a number")
    return min(max(v, 0), most)


class RowPublisher:
    """Tells the GNOME Shell extension which agent desktops there are: the RUNNING native workspaces, in order.
    Changes arriving while a push is under way are folded into one more push."""
    EVENTS = ["workspace.created", "workspace.destroyed", "workspace.renamed", "workspace.state",
              "workspace.configured"]

    def __init__(self, mgr: Manager, bus: EventBus):
        self.mgr = mgr
        self.api = mgr.shell_api()          # now, so that the bus it talks to is the one of this moment
        self.q: "queue.Queue" = queue.Queue(maxsize=1)
        self.q.put(None)                    # once at start
        bus.subscribe(self.q, None, self.EVENTS)
        threading.Thread(target=self._run, name="aw-row", daemon=True).start()

    @staticmethod
    def enabled() -> bool:
        """Only the user's own daemon, or one told which bus to use: a test daemon never touches your Shell."""
        default = os.path.join(paths.host_runtime_dir(), "agent-workspaces")
        return bool(os.environ.get("AW_SHELL_BUS")) or os.path.normpath(paths.base_dir()) == os.path.normpath(default)

    def rows(self) -> List[Dict[str, str]]:
        with self.mgr.lock:
            return [{"id": w.id, "name": w.name} for w in sorted(self.mgr.workspaces.values(), key=_order)
                    if w.state == "running"]

    def _run(self):
        while True:
            self.q.get()
            try:
                self.api.set_row(self.rows())
            except Exception:  # noqa: BLE001  (no shell, or an older extension without SetRow)
                pass


MAX_LINE = 16 * 1024 * 1024
MAX_STDIN = 8 * 1024 * 1024
MAX_OUTPUT = 2 * 1024 * 1024
MAX_WAIT = 600.0
AGENT_MAX_WORKSPACES = 12          # running ones; AW_AGENT_MAX_WORKSPACES


class Daemon:
    def __init__(self):
        self.bus = EventBus()
        self._ensure_lock = threading.Lock()        # ownership decisions only; never held while something starts
        self._default_lock = threading.Lock()       # workspace.ensure_default
        self._cap_lock = threading.Lock()           # the two sets below
        self._starting: List[str] = []              # ids of agent workspaces being started
        self._stopping: List[str] = []              # ids being stopped to make room
        self._input_locks: Dict[str, threading.Lock] = {}
        self.mgr = Manager(emit=self.bus.emit)
        for ws in [w for w in list(self.mgr.workspaces.values()) if w.closing]:
            threading.Thread(target=self._finish_delete, args=(ws,), daemon=True).start()
        self.started = time.time()
        self.row = RowPublisher(self.mgr, self.bus) if RowPublisher.enabled() else None

    # ---- helpers
    def _resolve_id(self, ref: str) -> Optional[str]:
        try:
            return self.mgr.get(ref).id
        except ManagerError:
            return None

    def _ws(self, p) -> Any:
        ref = p.get("workspace")
        if not ref:
            raise ManagerError("E_BAD_ARGS", "missing 'workspace'")
        return self.mgr.get(ref)

    @staticmethod
    def _actor(p, conn_state) -> str:
        """'agent' for a request with an agent envelope (the MCP server) or one that names an agent kind; else the person
        at the CLI or the GNOME extension. Only an agent is stopped by a manual takeover."""
        kind = p.get("agent_kind")
        if conn_state.get("identity") or p.get("actor") == "agent" or (kind and kind != "human"):
            return "agent"
        return "human"

    def _guard_input(self, ws, p, conn_state):
        actor = self._actor(p, conn_state)
        if actor == "agent" and ws.input_mode == "manual":
            self.bus.emit("input.rejected", {"id": ws.id, "name": ws.name, "reason": "manual_takeover"})
            raise ManagerError("E_PAUSED", f"workspace {ws.name!r} is in manual takeover: agent input is "
                               f"rejected until 'resume' (reason: {ws.takeover_reason or 'none'})")
        return actor

    def _session(self, ws):
        return self.mgr.session(ws)

    # ---- dispatch
    def handle(self, method: str, p: Dict[str, Any], conn_state: Dict[str, Any]) -> Any:
        if not isinstance(p, dict):
            raise ManagerError("E_BAD_ARGS", "params must be an object")
        try:
            return self._dispatch(method, p, conn_state)
        except OSError:
            # The connection to a workspace broke mid-call. If its relay is gone this becomes a clean E_NOT_RUNNING
            # (and the workspace is recorded as stopped); otherwise the cached connection is dropped so the next call
            # starts fresh.
            ref = p.get("workspace")
            ws = self.mgr.workspaces.get(self._resolve_id(ref) or "") if isinstance(ref, str) else None
            if ws is not None and ws.state == "running":
                self.mgr.check_after_failure(ws)
                raise ManagerError("E_SESSION", f"the connection to workspace {ws.name!r} failed; the operation may "
                                   "not have been applied. The connection was reset: try again")
            if isinstance(ref, str) and method.split(".")[0] in ("input", "screen", "window", "clipboard"):
                if ws is None:
                    raise ManagerError("E_NOT_FOUND", f"no workspace {ref!r}: it was deleted during this call")
                raise ManagerError("E_NOT_RUNNING", f"workspace {ws.name!r} was stopped during this call")
            raise

    def _ordered(self) -> List[Any]:
        with self.mgr.lock:
            return sorted(self.mgr.workspaces.values(), key=_order)

    def _list(self, p, ident: Optional[Ident]) -> Dict[str, Any]:
        allw = [self.mgr.summary(w) for w in self._ordered()]
        if p.get("agent_kind"):
            allw = [w for w in allw if w["agent"]["kind"] in (p["agent_kind"], "none")]
        if ident is not None:
            allw = [dict(w, mine=bool(w["owner"] and self.mgr.workspaces[w["id"]].owner.get("session") == ident.session))
                    for w in allw]
        return {"workspaces": allw}

    # ---- what an agent session gets
    @staticmethod
    def _owner_of(ident: Ident) -> Dict[str, Any]:
        return {"session": ident.session, "kind": ident.agent_kind, "project": ident.project, "holders": []}

    def _claimable(self, ws, ident: Ident) -> bool:
        """May this session take over a workspace it does not own? Only an idle one of its own agent kind."""
        if ws.destroying or ws.closing or ws.agent.get("kind") != ident.agent_kind:
            return False
        o = ws.owner
        return o is None or (o.get("kind") == ident.agent_kind and o.get("project") == ident.project
                             and o.get("session") != ident.session and not self.mgr.held(ws))

    def _acquire(self, p, ident: Ident) -> Dict[str, Any]:
        """A workspace of the session's own, running. Decided under the lock, started outside it."""
        name = p.get("name") or None
        if name is not None and not isinstance(name, str):
            raise ManagerError("E_BAD_NAME", "name must be a string")
        size = {k: int(p[k]) for k in ("width", "height") if p.get(k) is not None}
        if not (320 <= size.get("width", 320) <= 7680 and 240 <= size.get("height", 240) <= 4320):
            raise ManagerError("E_BAD_SIZE", "width 320-7680, height 240-4320")
        if not self.mgr.native_available():
            raise ManagerError("E_NO_SHELL", "the AgentWorkspaces GNOME Shell extension is not running in this "
                               "session (enable it, then log out and in once)")
        with self._ensure_lock:
            mine = [w for w in self._ordered() if w.owner and w.owner.get("session") == ident.session]
            ws, created = self._choose(name, ident, size, exclusive=p.get("exclusive") is True)
            previous = ws.owner
            if ws not in mine and not created:
                self.mgr.set_owner(ws, self._owner_of(ident))
            if ident.peer_pid:
                self.mgr.add_holder(ws, ident.peer_pid)
        stopped: List[str] = []
        try:
            if ws.state != "running":
                stopped = self._start_for_agent(ws, ident)
        except Exception as e:
            if created:
                try:
                    self._destroy(ws)
                except ManagerError:
                    traceback.print_exc()           # the reason it did not start matters more
            elif getattr(e, "code", None) == "E_LIMIT" and ws not in mine:
                self.mgr.set_owner(ws, previous)    # nothing was started: it was not taken
            raise
        if size and not created and any(getattr(ws, k) != v for k, v in size.items()):
            try:
                self.mgr.configure(ws.id, **size)
            except (ManagerError, NativeError, OSError) as e:
                self.bus.emit("workspace.warning", {"id": ws.id, "name": ws.name, "message": f"resize: {e}"})
        return dict(self.mgr.summary(ws), created=created, attached=not created,
                    also_yours=[w.name for w in mine
                                if w is not ws and not self.mgr.held_by_another(w, ident.peer_pid)], stopped=stopped,
                    existing_work=not created and ws not in mine)

    def _choose(self, name: Optional[str], ident: Ident, size: Dict[str, int], exclusive: bool = False) -> tuple:
        """(workspace, created) for workspace.acquire; a new one is only recorded, not started. Holds _ensure_lock."""
        def create(new_name: str):
            return self.mgr.create(new_name, agent_kind=ident.agent_kind, owner=self._owner_of(ident),
                                   start=False, **size), True

        if name:
            try:
                ws = self.mgr.get(name)
            except ManagerError as e:
                if e.code != "E_NOT_FOUND":
                    raise
                return create(name)
            if ws.closing:
                raise ManagerError("E_BUSY", f"workspace {ws.name!r} is being deleted. Use another name")
            mine = ws.owner and ws.owner.get("session") == ident.session
            if exclusive and mine and self.mgr.held_by_another(ws, ident.peer_pid):
                raise ManagerError("E_IN_USE", f"workspace {ws.name!r} is in use by another agent of this session")
            if mine or self._claimable(ws, ident):
                return ws, False
            if ws.agent.get("kind") == "none" and not ws.owner:
                return ws, False                # an unassigned workspace of yours: any agent may use it
            raise ManagerError("E_NOT_OWNER", f"workspace {ws.name!r} belongs to another agent session or project; "
                               "call ensure_workspace without a name to get your own, or ask the user to run "
                               f"`agent-workspaces assign {shlex.quote(ws.name)} {ident.agent_kind}`")
        base = auto_name(ident.agent_kind, ident.project)
        for ws in self._ordered():
            # without a name: never one in use (a job, a person at the controls), and an ownerless one only when it
            # carries this project's own name
            if (self._claimable(ws, ident) and ws.input_mode != "manual" and not self.mgr.running_job(ws)
                    and (ws.owner or _is_numbered(ws.name, base))):
                return ws, False
        n = 1
        while True:
            try:
                return create(_numbered(base, n))
            except ManagerError as e:
                if e.code != "E_EXISTS":
                    raise
                n += 1

    def _start_for_agent(self, ws, ident: Ident) -> List[str]:
        """Start within the cap on running agent workspaces, first stopping (never deleting) the oldest idle ones when
        it is reached. Returns their names."""
        try:
            limit = int(os.environ.get("AW_AGENT_MAX_WORKSPACES") or AGENT_MAX_WORKSPACES)
        except ValueError:
            limit = AGENT_MAX_WORKSPACES
        m = self.mgr
        with self._cap_lock:
            others = [w for w in self._ordered() if w is not ws and w.owner and w.id not in self._stopping
                      and (w.state in ("running", "starting") or w.id in self._starting)]
            over = len(others) + 1 - limit if ws.state != "running" else 0
            victims = []
            for w in others:
                if len(victims) >= over:
                    break
                if (w.state == "running" and w.id not in self._starting and w.input_mode != "manual"
                        and not m.held(w) and not m.running_job(w)):
                    victims.append(w)
            if len(victims) < over:
                mine = [w.name for w in others if w.owner.get("session") == ident.session]
                raise ManagerError("E_LIMIT", f"the limit of {limit} running agent workspaces is reached "
                                   "(AW_AGENT_MAX_WORKSPACES) and none is idle. Yours that are running: "
                                   f"{', '.join(mine) or 'none'}. Stop or delete one you no longer need")
            self._starting.append(ws.id)
            self._stopping += [w.id for w in victims]
        try:
            for w in victims:
                m.stop(w)
            m.start(ws)
        finally:
            with self._cap_lock:
                self._starting.remove(ws.id)
                for w in victims:
                    self._stopping.remove(w.id)
        return [w.name for w in victims]

    def _destroy(self, ws) -> None:
        self.mgr.destroy(ws.id)
        self._input_locks.pop(ws.id, None)

    def _finish_delete(self, ws) -> None:
        """A daemon died while deleting this workspace. On failure it stays marked: unusable until deleted again."""
        try:
            self._destroy(ws)
        except ManagerError:
            traceback.print_exc()

    # ---- commands (jobs) inside a workspace: ordinary processes of yours, with your environment and HOME
    def _exec(self, method: str, p, conn_state) -> Dict[str, Any]:
        m = self.mgr
        ws = self._ws(p)
        if method == "exec.kill":
            n = int(p["job"])
            m.kill_app(ws, n)
            return {"ok": True, "running": m.job(ws, n, max_bytes=0)["running"]}
        wait = _seconds_or_bytes(p.get("wait"), 0.0, MAX_WAIT)
        max_bytes = int(_seconds_or_bytes(p.get("max_bytes"), 30000, MAX_OUTPUT))
        if method == "exec.status":
            return m.job(ws, int(p["job"]), wait=wait, max_bytes=max_bytes)
        argv, cwd, env, data = p.get("argv"), p.get("cwd"), p.get("env"), p.get("stdin_b64")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ManagerError("E_BAD_ARGS", "'argv' must be a non-empty list of strings")
        if cwd is not None and not isinstance(cwd, str):
            raise ManagerError("E_BAD_ARGS", "'cwd' must be a string")
        if env is not None and not (isinstance(env, dict) and all(isinstance(v, str) for v in env.values())):
            raise ManagerError("E_BAD_ARGS", "'env' must map names to strings")
        if data is not None:
            if not isinstance(data, str) or len(data) > (MAX_STDIN + 2) // 3 * 4:
                raise ManagerError("E_BAD_ARGS", f"'stdin_b64' must be base64 of at most {MAX_STDIN} bytes")
            data = base64.b64decode(data, validate=True)
            if len(data) > MAX_STDIN:
                raise ManagerError("E_BAD_ARGS", f"'stdin_b64' must be base64 of at most {MAX_STDIN} bytes")
        n = m.launch(ws, argv, cwd=cwd, extra_env=env, stdin_data=data, kind="job")["app"]
        actor = self._actor(p, conn_state)
        if not (p.get("ephemeral") and actor == "human"):
            m.note_action(ws, "exec", actor)
        res = m.job(ws, n, wait=wait, max_bytes=max_bytes)
        if p.get("ephemeral") and not res["running"]:
            m.forget(ws, n)
        return res

    def _dispatch(self, method: str, p: Dict[str, Any], conn_state: Dict[str, Any]) -> Any:
        m = self.mgr
        if method == "hello":
            return {"api_version": API_VERSION, "daemon_version": __version__,
                    "agent_kinds": {k: v for k, v in AGENT_KINDS.items()}, "uptime": time.time() - self.started,
                    "systemd_scopes": m.use_systemd}
        if method == "workspace.list":
            ident = Ident.parse(conn_state["identity"], conn_state.get("peer_pid")) if conn_state.get("identity") else None
            return self._list(p, ident)
        if method == "workspace.acquire":
            return self._acquire(p, Ident.parse(conn_state.get("identity"), conn_state.get("peer_pid")))
        if method in ("exec.run", "exec.status", "exec.kill"):
            return self._exec(method, p, conn_state)
        if method in ("workspace.get", "workspace.status"):
            ws = self._ws(p)
            d = m.summary(ws)
            d["usage"] = m.usage(ws)
            d["finished_jobs"] = m.finished_jobs(ws)
            try:
                d["windows"] = self.mgr.winmgr(ws).list() if ws.state == "running" else []
            except (ManagerError, NativeError):
                d["windows"] = []
            return d
        if method == "workspace.create":
            allowed = ("agent_kind", "agent_label", "width", "height", "scale", "window_policy")
            ws = m.create(p.get("name", ""), start=p.get("start", True), **{k: p[k] for k in allowed if k in p})
            return m.summary(ws)
        if method == "workspace.ensure_default":
            # Idempotent: the default desktop for people ("agents", no agent assigned). Created on first use, started
            # when stopped, otherwise returned as it is. Used by the shell extension when Ctrl+Alt+Up is pressed with
            # nothing running, so the agent desktop is always there to go to.
            name = p.get("name") or "agents"
            if not isinstance(name, str):
                raise ManagerError("E_BAD_NAME", "name must be a string")
            with self._default_lock:
                try:
                    ws = m.get(name)
                    created = False
                except ManagerError as e:
                    if e.code != "E_NOT_FOUND":
                        raise
                    ws = m.create(name, agent_kind="none", start=True)
                    created = True
                if ws.state != "running":
                    ws = m.start(ws)
                d = m.summary(ws)
            d["created"] = created
            return d
        if method == "workspace.rename":
            return m.summary(m.rename(self._ws(p).id, p.get("name", "")))
        if method == "workspace.assign":
            return m.summary(m.assign(self._ws(p).id, p.get("agent_kind", "none"), p.get("agent_label", "")))
        if method == "workspace.configure":
            ws = self._ws(p)
            keys = ("width", "height", "scale", "window_policy")
            return m.summary(m.configure(ws.id, **{k: p.get(k) for k in keys}))
        if method == "workspace.start":
            ws = self._ws(p)
            if conn_state.get("identity"):
                stopped = self._start_for_agent(ws, Ident.parse(conn_state["identity"], conn_state.get("peer_pid")))
                return dict(m.summary(ws), stopped=stopped)
            return m.summary(m.start(ws))
        if method == "workspace.stop":
            m.stop(self._ws(p))
            return {"ok": True}
        if method == "workspace.destroy":
            self._destroy(self._ws(p))
            return {"ok": True}
        if method in ("workspace.pause", "workspace.takeover"):
            return m.summary(m.set_input_mode(self._ws(p).id, "manual", p.get("reason", "")))
        if method == "workspace.resume":
            return m.summary(m.set_input_mode(self._ws(p).id, "agent"))
        if method == "workspace.usage":
            return m.usage(self._ws(p))
        if method == "workspace.enter":
            try:
                m.shell_api().call_public("Enter")      # the agent desktop is a GNOME workspace: going there is a switch
            except Exception as e:  # noqa: BLE001
                raise ManagerError("E_NO_SHELL", str(e))
            return {"launched": False, "native": True, "entered": True}
        if method == "workspace.launch":
            ws = self._ws(p)
            argv = p.get("argv")
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
                raise ManagerError("E_BAD_ARGS", "'argv' must be a list of strings")
            m.note_action(ws, "launch", self._actor(p, conn_state))
            return m.launch(ws, argv, cwd=p.get("cwd"), extra_env=p.get("env"))
        if method == "app.list":
            return {"apps": m.summary(self._ws(p))["apps"]}
        if method == "app.kill":
            m.kill_app(self._ws(p), int(p["app"]))
            return {"ok": True}
        if method == "screen.screenshot":
            return self._screenshot(p, conn_state)
        if method == "screen.info":
            ws = self._ws(p)
            info = self._session(ws).display_info()
            info["workspace"] = ws.name
            return info
        if method == "window.list":
            return {"windows": self.mgr.winmgr(self._ws(p)).list()}
        if method in INPUT_METHODS:
            return self._input(method, p, conn_state)
        if method == "clipboard.get":
            return {"text": self._session(self._ws(p)).get_clipboard()}
        raise ManagerError("E_UNKNOWN_METHOD", f"unknown method {method!r}")

    def _screenshot(self, p, conn_state):
        from .native import png_size
        ws = self._ws(p)
        s = self._session(ws)
        t0 = time.perf_counter()
        png = s.capture_png(p.get("region"), int(p.get("max_width") or 0))     # painted by GNOME Shell
        w, h = png_size(png)
        if not p.get("quiet"):   # quiet: a thumbnail, not an action (keeps "activity" honest)
            self.mgr.note_action(ws, "screenshot", self._actor(p, conn_state))
        out: Dict[str, Any] = {"width": w, "height": h, "bytes": len(png), "format": "png",
                               "capture_ms": round((time.perf_counter() - t0) * 1000, 1),
                               "workspace": ws.name, "workspace_id": ws.id}
        path = p.get("path")
        if path:
            path = os.path.abspath(os.path.expanduser(str(path)))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "wb") as f:
                f.write(png)
            out["path"] = path
        if p.get("inline", not path):
            out["base64"] = base64.b64encode(png).decode()
        return out

    def _input(self, method: str, p, conn_state):
        ws = self._ws(p)
        # one action at a time per workspace: two clients must never interleave the keys of a chord or a drag
        with self._input_locks.setdefault(ws.id, threading.Lock()):
            return self._input_locked(method, p, ws, conn_state)

    def _input_locked(self, method: str, p, ws, conn_state):
        actor = self._guard_input(ws, p, conn_state)
        s = self._session(ws)
        kind = method.split(".", 1)[1]
        wres = None
        if method == "input.move":
            s.pointer_move(float(p["x"]), float(p["y"]))
        elif method == "input.click":
            s.click(p.get("x"), p.get("y"), p.get("button", "left"), int(p.get("count", 1)))
        elif method == "input.drag":
            s.drag(float(p["x1"]), float(p["y1"]), float(p["x2"]), float(p["y2"]), p.get("button", "left"))
        elif method == "input.type":
            s.type_text(str(p["text"]))
        elif method == "input.key":
            s.key(str(p["combo"]))
        elif method == "input.scroll":
            s.scroll(float(p.get("dx", 0)), float(p.get("dy", 0)), p.get("x"), p.get("y"))
        elif method == "window.action":
            wres = self.mgr.winmgr(ws).action(int(p["window"]), p["action"])
            kind = "window." + p["action"]
        elif method in ("window.move", "window.resize", "window.set_geometry"):
            g = {k: p.get(k) for k in ("x", "y", "width", "height")}
            if method == "window.move":
                g["width"] = g["height"] = None
            elif method == "window.resize":
                g["x"] = g["y"] = None
            wres = self.mgr.winmgr(ws).set_geometry(int(p["window"]), **g)
            kind = "window.geometry"
        elif method == "clipboard.set":
            s.set_clipboard(str(p["text"]))
            kind = "clipboard"
        self.mgr.note_action(ws, kind, actor, (s.pos[0], s.pos[1]) if kind in ("move", "click", "drag", "scroll") else None)
        res = {"ok": True, "pointer": {"x": s.pos[0], "y": s.pos[1]}}
        if method.startswith("window."):
            res["window"] = wres
        return res


class Handler(socketserver.StreamRequestHandler):
    daemon: Daemon

    def handle(self):
        try:
            pid, uid, _gid = peer_cred(self.request)
        except OSError:
            return
        state: Dict[str, Any] = {"peer_pid": pid}
        wlock = threading.Lock()
        sub = None
        pump: Optional[threading.Thread] = None
        q: "queue.Queue" = queue.Queue(maxsize=1000)

        def send(obj):
            data = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
            with wlock:
                self.wfile.write(data)
                self.wfile.flush()

        def err(rid, code, message):
            send({"v": API_VERSION, "id": rid, "ok": False, "error": {"code": code, "message": message}})

        try:
            while True:
                raw = self.rfile.readline(MAX_LINE + 1)
                if not raw:
                    break
                if len(raw) > MAX_LINE:
                    err(None, "E_BAD_REQUEST", "request too large")
                    break
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    req = json.loads(raw)
                    rid, method, params = req.get("id"), req["method"], req.get("params") or {}
                    if not isinstance(method, str) or not isinstance(params, dict):
                        raise TypeError
                except (ValueError, KeyError, TypeError, AttributeError):
                    err(None, "E_BAD_REQUEST", "invalid JSON request")
                    continue
                try:
                    st = dict(state, identity=req.get("agent"))      # the envelope of this request only
                    if method == "events.subscribe":
                        if sub is None:
                            ids = [self.daemon._resolve_id(ref) or ref for ref in params.get("workspaces") or []]
                            sub = self.daemon.bus.subscribe(q, ids, params.get("types"))

                            def run():
                                while True:
                                    ev = q.get()
                                    if ev is None:
                                        return
                                    try:
                                        send(ev)
                                    except OSError:
                                        return
                            pump = threading.Thread(target=run, daemon=True)
                            pump.start()
                        send({"v": API_VERSION, "id": rid, "ok": True, "result": {"subscribed": True}})
                        continue
                    result = self.daemon.handle(method, params, st)
                    send({"v": API_VERSION, "id": rid, "ok": True, "result": result})
                except (ManagerError, NativeError) as e:
                    err(rid, e.code, e.message)
                except (KeyError, ValueError, TypeError) as e:
                    err(rid, "E_BAD_ARGS", f"bad arguments: {e!r}")
                except OSError as e:
                    err(rid, "E_IO", str(e))
                except Exception as e:  # keep the daemon alive
                    traceback.print_exc()
                    err(rid, "E_INTERNAL", repr(e))
        except (ConnectionError, OSError):
            pass
        finally:
            if sub is not None:
                self.daemon.bus.unsubscribe(sub)
                q.put(None)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = socket.SOMAXCONN    # tool calls run in parallel, each on a connection of its own
    allow_reuse_address = True

    def verify_request(self, request, client_address):
        """Only processes of the daemon's own user (you) may talk to the API."""
        try:
            _pid, uid, _ = peer_cred(request)
        except OSError:
            return False
        return uid == os.getuid()


def _lock_instance(sock: str, wait: float = 5.0) -> Optional[int]:
    """The exclusive right to be the daemon of this base directory, held (as an open file) for the process's life.
    None: another daemon has it. Waits a little for one that is just going away."""
    from . import service
    fd = os.open(os.path.join(paths.base_dir(), "daemon.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    end = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= end or service.alive(sock):
                os.close(fd)
                return None
            time.sleep(0.05)


def serve(foreground: bool = True) -> int:
    paths.ensure_private_dir(paths.base_dir())
    sock = paths.api_socket()
    lock = _lock_instance(sock)          # before anything is probed, removed or initialised
    if lock is None:
        print("agent-workspacesd already running", file=sys.stderr)
        return 1
    # refuse to start if another daemon answers
    if os.path.exists(sock):
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(sock)
            print("agent-workspacesd already running", file=sys.stderr)
            return 1
        except OSError:
            os.unlink(sock)
        finally:
            probe.close()
    d = Daemon()
    Handler.daemon = d
    old = os.umask(0o177)
    srv = Server(sock, Handler)
    os.umask(old)
    os.chmod(sock, 0o600)
    stop = threading.Event()

    def on_sig(*_):
        stop.set()
        threading.Thread(target=srv.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)
    print(f"agent-workspacesd {__version__} listening on {sock}", flush=True)
    pidfile = os.path.join(paths.base_dir(), "daemon.pid")
    with open(pidfile, "w") as f:
        f.write(str(os.getpid()))
    idle = float(os.environ.get("AW_IDLE_EXIT_SECONDS") or 0)
    if idle > 0:
        # A daemon started on demand by an agent's MCP server exits by itself after being idle (nothing running) for this
        # long: no persistent process is left behind when nobody uses it. Workspaces are never touched by this.
        def idle_watch():
            since = None
            while not stop.wait(min(15.0, max(idle / 2, 0.5))):
                if d.mgr.busy():
                    since = None
                elif since is None:
                    since = time.time()
                elif time.time() - since >= idle:
                    on_sig()
                    return
        threading.Thread(target=idle_watch, daemon=True).start()
    try:
        srv.serve_forever()
    finally:
        try:
            os.unlink(pidfile)
        except OSError:
            pass
        d.mgr.shutdown_sessions()
        srv.server_close()
        try:
            os.unlink(sock)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(serve())
