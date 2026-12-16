"""Workspace lifecycle. A workspace is a named desktop workspace of YOUR GNOME Shell for one agent.

The agent's apps are ordinary processes of yours (your user, HOME, files, applications, network, GPU, session bus).
The only separation is graphical: each app reaches the Shell through the workspace's relay (aw/wlproxy.py), which keeps
the agent's input away from your seat, and the GNOME Shell extension puts the windows of those apps on the agent
workspace instead of your desktop. Processes run in a per-workspace systemd scope/slice so that stopping or deleting
a workspace ends everything it started.

Locking: Workspace.oplock serialises start, stop, destroy and launch of ONE workspace; Manager.lock guards shared
data. oplock is taken before lock, never while holding it (_reap_later only tries).
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import paths, x11
from .native import NativeError, NativeSession, NativeWindowManager
from .shellapi import ShellApi

AGENT_KINDS = {
    "claude-code": {"label": "Claude Code", "icon_hint": "claude"},
    "codex": {"label": "OpenAI Codex", "icon_hint": "openai"},
    "antigravity": {"label": "Google Antigravity", "icon_hint": "google-antigravity"},
    "hermes": {"label": "Hermes Agent", "icon_hint": "hermes"},
    "other": {"label": "Agent", "icon_hint": "robot"},
    "none": {"label": "Unassigned", "icon_hint": "none"},
}

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,39}$")
ID_LIKE_RE = re.compile(r"^w[0-9a-f]{6}$")   # names that look like ids would make references ambiguous
KEEP_FINISHED = 50                      # finished app/job records (and their logs) kept per workspace
# every app and job runs under this: the exit code reaches a file even when the daemon that started it is gone, and a
# TERM to the group ends the program while the wrapper stays to write it down
EXIT_WRAPPER = 'trap : TERM INT HUP; "$@"; echo $? > "$0"'


def auto_name(kind: str, project: str) -> str:
    """Stable workspace name for an agent kind in a project: valid per NAME_RE, <= 40 chars. `project` may carry a
    "#<hash of the directory>" suffix, which is not part of the name."""
    project = (project or "").split("#")[0]
    proj = re.sub(r"[^A-Za-z0-9_.\-]+", "-", project).strip("-._") or "project"
    name = f"{kind}-{proj}"
    if len(name) > 40:
        name = name[:33].rstrip("-._") + "-" + hashlib.sha1(project.encode()).hexdigest()[:6]
    return name


class ManagerError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _proc_start(pid: int) -> Optional[str]:
    try:
        with open(f"/proc/{pid}/stat") as f:
            s = f.read()
        return s.rsplit(")", 1)[1].split()[19]  # starttime (clock ticks)
    except (OSError, IndexError):
        return None


def _proc_gone_or_zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] in ("Z", "X")
    except (OSError, IndexError):
        return True


def _alive(pid: Optional[int], start: Optional[str]) -> bool:
    """The process exists, is not a zombie, and (when `start` is given) is the SAME process: a pid that was
    reused by something else has a different start time and counts as dead."""
    return (bool(pid) and _proc_start(pid) is not None and (start is None or _proc_start(pid) == start)
            and not _proc_gone_or_zombie(pid))


def _signal(pid: Optional[int], sig: int) -> None:
    """Signal the process group `pid` leads, or just the process when it leads none."""
    if not pid or pid <= 1 or pid == os.getpid():
        return
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    except PermissionError:
        pass


def _members(root: Optional[int], start: Optional[str]) -> List[tuple]:
    """(pid, start time) of `root`, everything in the session it leads and all their descendants. Needed because the
    helper that runs a program inside an environment takes a process group of its own (aw/envinit.py)."""
    if not root or _proc_start(root) not in (None, start):
        return []                                   # the pid was reused
    table = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/stat") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                if fields[0] not in ("Z", "X"):
                    table[int(name)] = (int(fields[1]), int(fields[3]), fields[19])
            except (OSError, IndexError, ValueError):
                continue
    found = {p for p, (_, session, _) in table.items() if p == root or session == root}
    while True:
        more = {p for p, (ppid, _, _) in table.items() if ppid in found and p not in found}
        if not more:
            break
        found |= more
    return [(p, table[p][2]) for p in sorted(found) if p > 1 and p != os.getpid()]


def _wait_gone(procs: List[tuple], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while any(_alive(p, st) for p, st in procs):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _terminate(procs: List[tuple], grace: float) -> None:
    """SIGTERM, then SIGKILL after `grace`, exactly the processes given as (pid, start time)."""
    procs = [(p, st) for p, st in procs if p and _alive(p, st)]
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 1.0)):
        for pid, start in procs:
            if _alive(pid, start):
                _signal(pid, sig)
        if _wait_gone(procs, wait):
            break


def _tail(path: Optional[str], max_bytes: int) -> tuple:
    """(last max_bytes of a log as text, whether something was cut). Never follows a symlink or blocks on a fifo."""
    try:
        fd = os.open(path or "", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return "", False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "", False
        left = min(st.st_size, max(0, int(max_bytes)))
        os.lseek(fd, st.st_size - left, os.SEEK_SET)
        data = b""
        while left > 0:
            chunk = os.read(fd, left)
            if not chunk:
                break
            data += chunk
            left -= len(chunk)
        return data.decode("utf-8", "replace"), st.st_size > max(0, int(max_bytes))
    finally:
        os.close(fd)


def _exit_code(record: Dict[str, Any], waited: Optional[int] = None) -> Optional[int]:
    """What the wrapper wrote down, else what wait() said (the wrapper itself was killed), else unknown."""
    text = _tail(record.get("exit"), 16)[0].strip()
    if text.isdigit():
        return int(text)
    if waited is None:
        return None
    return waited if waited >= 0 else 128 - waited


def _short(argv: List[str]) -> List[str]:
    return [a[:200] for a in argv[:20]]


def _write_json(path: str, data: Dict[str, Any]) -> None:
    with open(path + ".tmp", "w") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)


def find_render_node() -> Optional[str]:
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    return nodes[0] if nodes else None


def _systemd_available() -> bool:
    return shutil.which("systemd-run") is not None and os.path.exists(
        os.path.join(paths.host_runtime_dir(), "systemd"))






class Workspace:
    """Plain data holder; persisted as ws.json next to the workspace's runtime dir."""

    FIELDS = ("id", "name", "agent", "width", "height", "scale", "window_policy", "state", "input_mode",
              "compositor_pid", "compositor_start", "created_at", "apps", "next_app", "takeover_reason",
              "last_action", "last_action_at", "last_input_at", "order", "owner", "closing", "backend")

    def __init__(self, **kw):
        self.id: str = kw["id"]
        self.name: str = kw["name"]
        self.agent: Dict[str, Any] = kw.get("agent") or {"kind": "none", "label": ""}
        self.width: int = kw.get("width", 1280)
        self.height: int = kw.get("height", 720)
        self.scale: float = kw.get("scale", 1.0)
        self.window_policy: str = kw.get("window_policy", "maximized")
        self.state: str = kw.get("state", "stopped")
        self.input_mode: str = kw.get("input_mode", "agent")   # agent | manual (human takeover)
        self.compositor_pid: Optional[int] = kw.get("compositor_pid")      # the relay listener
        self.compositor_start: Optional[str] = kw.get("compositor_start")
        self.created_at: float = kw.get("created_at", time.time())
        self.apps: Dict[str, Dict[str, Any]] = kw.get("apps") or {}
        self.next_app: int = kw.get("next_app", 1)
        self.takeover_reason: str = kw.get("takeover_reason", "")
        self.last_action: str = kw.get("last_action", "")
        self.last_action_at: float = kw.get("last_action_at", 0.0)
        self.last_input_at: float = kw.get("last_input_at", 0.0)
        self.viewers: int = 0
        self.order: Optional[int] = kw.get("order")
        self.owner: Optional[Dict[str, Any]] = kw.get("owner")     # {"session","kind","project","holders"}
        self.oplock = threading.RLock()
        self.stale = False                      # its relay is gone; the other processes still have to go
        self.destroying = False
        self.closing: bool = bool(kw.get("closing"))    # being deleted (saved: a delete cut short is finished later)
        self.backend = "native"

    def to_meta(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in self.FIELDS}

    @property
    def dir(self) -> str:
        return paths.ws_dir(self.id)

    @property
    def rt(self) -> str:
        return paths.ws_rt(self.id)

    @property
    def socket(self) -> str:
        return os.path.join(self.rt, "wayland-0")

    @property
    def logs_dir(self) -> str:
        return self.dir

    @property
    def slice(self) -> str:
        return f"aw-{self.id}.slice"


class Manager:
    def __init__(self, emit: Optional[Callable[[str, Dict[str, Any]], None]] = None):
        self.emit = emit or (lambda t, d: None)
        self.lock = threading.RLock()
        self.workspaces: Dict[str, Workspace] = {}
        self.sessions: Dict[str, NativeSession] = {}
        self._winmgrs: Dict[str, NativeWindowManager] = {}
        self.use_systemd = _systemd_available()
        self._expand_flag: Optional[bool] = None
        paths.ensure_private_dir(paths.base_dir())
        self._restore_registry()
        self._adopt()
        threading.Thread(target=self._watch_compositors, name="aw-watch", daemon=True).start()

    # ---- persistence / adoption
    def _save(self, ws: Workspace):
        with self.lock:
            if ws.destroying or self.workspaces.get(ws.id) is not ws:
                return                      # a late thread must not bring a destroyed workspace back
            meta = ws.to_meta()
            os.makedirs(ws.dir, mode=0o700, exist_ok=True)
            _write_json(os.path.join(ws.dir, "ws.json"), meta)
            os.makedirs(paths.registry_dir(), mode=0o700, exist_ok=True)
            _write_json(os.path.join(paths.registry_dir(), ws.id + ".json"), meta)

    def _restore_registry(self):
        """The base dir lives on tmpfs: after a reboot, bring back the records of the registry, all stopped."""
        for entry in glob.glob(os.path.join(paths.registry_dir(), "*.json")):
            wid = os.path.basename(entry)[:-len(".json")]
            if not ID_LIKE_RE.match(wid) or os.path.exists(os.path.join(paths.ws_dir(wid), "ws.json")):
                continue
            try:
                with open(entry) as f:
                    d = json.load(f)
                if d["id"] != wid:
                    continue
                d.update(state="stopped", compositor_pid=None, compositor_start=None)
                for record in (d.get("apps") or {}).values():
                    if record.get("running"):
                        record.update(running=False, exit_code=_exit_code(record), ended=time.time())
                paths.ensure_private_dir(paths.ws_dir(wid))
                _write_json(os.path.join(paths.ws_dir(wid), "ws.json"), d)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue

    def _adopt(self):
        for meta in glob.glob(os.path.join(paths.base_dir(), "*", "ws.json")):
            try:
                with open(meta) as f:
                    saved = json.load(f)
                    ws = Workspace(**saved)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if saved.get("env") == "contained" or saved.get("backend") == "labwc" or saved.get("bus_pid"):
                # a run of an older version (contained environment, private bus, own compositor): stopped for good;
                # the next start is an ordinary native one
                legacy = [(saved.get(k + "_pid"), saved.get(k + "_start"))
                          for k in ("compositor", "bus", "env", "env_outer")]
                legacy += [tuple(x) for x in saved.get("audio_pids") or []]
                if self.use_systemd:
                    self._stop_slice(ws)
                _terminate([(p_, st) for p_, st in legacy if p_], 5)
                ws.compositor_pid = ws.compositor_start = None
            if _alive(ws.compositor_pid, ws.compositor_start) and os.path.exists(ws.socket):
                ws.state = "running"
            else:
                ws.stale = ws.compositor_pid is not None          # _watch_compositors removes what is left
                ws.state = "stopped"
                ws.compositor_pid = None
            for record in ws.apps.values():
                record.setdefault("kind", "app")
                if record.get("running") and not _alive(record.get("pid"), record.get("start")):
                    record.update(running=False, exit_code=_exit_code(record), ended=time.time())
            self.workspaces[ws.id] = ws
        number = max((w.order or 0 for w in self.workspaces.values()), default=0)
        for ws in sorted(self.workspaces.values(), key=lambda w: w.created_at):
            if ws.order is None:
                number += 1
                ws.order = number
        for ws in self.workspaces.values():
            self._prune(ws)
            self._save(ws)

    def _watch_compositors(self):
        """A compositor that dies for any reason (crash, kill, OOM) is noticed within a second, also for
        workspaces adopted after a daemon restart (which have no Popen to wait on). Same for their apps and jobs."""
        while True:
            time.sleep(1.0)
            for ws in list(self.workspaces.values()):
                try:
                    if ws.state == "running" and ws.compositor_pid and not _alive(ws.compositor_pid,
                                                                                  ws.compositor_start):
                        self._on_compositor_exit(ws, ws.compositor_pid)
                    elif ws.stale:
                        self._reap_later(ws)
                    for record in list(ws.apps.values()):
                        self._refresh(ws, record)
                except Exception as e:  # noqa: BLE001  (one broken workspace must not end the watch)
                    self.emit("workspace.warning", {"id": ws.id, "message": f"watch: {e}"})

    # ---- lookup
    def get(self, ref: str) -> Workspace:
        with self.lock:
            if ref in self.workspaces:
                return self.workspaces[ref]
            for ws in self.workspaces.values():
                if ws.name == ref:
                    return ws
            low = [w for w in self.workspaces.values() if w.name.lower() == str(ref).lower()]
            if len(low) == 1:
                return low[0]
        raise ManagerError("E_NOT_FOUND", f"no workspace named {ref!r}")

    # ---- create / start
    def create(self, name: str, agent_kind: str = "none", agent_label: str = "", width: int = 1280,
               height: int = 720, scale: float = 1.0, window_policy: str = "maximized", start: bool = True,
               owner: Optional[Dict[str, Any]] = None) -> Workspace:
        if not NAME_RE.match(name or "") or ID_LIKE_RE.match(name):
            raise ManagerError("E_BAD_NAME", "name must be 1-40 chars: letters, digits, space, _ . - "
                               "(and must not look like a workspace id)")
        if agent_kind not in AGENT_KINDS:
            raise ManagerError("E_BAD_AGENT", f"agent kind must be one of {sorted(AGENT_KINDS)}")
        if window_policy not in ("maximized", "floating"):
            raise ManagerError("E_BAD_POLICY", "window_policy must be maximized|floating")
        if not (320 <= width <= 7680 and 240 <= height <= 4320 and 0.5 <= scale <= 4):
            raise ManagerError("E_BAD_SIZE", "width 320-7680, height 240-4320, scale 0.5-4")
        if not self.shell_api().available():
            raise ManagerError("E_NO_SHELL", "a workspace needs the AgentWorkspaces GNOME Shell extension running "
                               "in your session (enable it, then log out and in once)")
        with self.lock:
            if any(w.name.lower() == name.lower() for w in self.workspaces.values()):
                raise ManagerError("E_EXISTS", f"a workspace named {name!r} already exists")
            wid = "w" + secrets.token_hex(3)
            ws = Workspace(id=wid, name=name, width=width, height=height, scale=scale, window_policy=window_policy,
                           owner=self._owner_copy(owner),
                           order=max((w.order or 0 for w in self.workspaces.values()), default=0) + 1,
                           agent={"kind": agent_kind, "label": agent_label or AGENT_KINDS[agent_kind]["label"]})
            self.workspaces[wid] = ws
            paths.ensure_private_dir(ws.dir)
            self._save(ws)
        self.emit("workspace.created", self.summary(ws))
        if start:
            self.start(ws)
        return ws

    def shell_api(self) -> ShellApi:
        """The GNOME Shell extension. AW_SHELL_BUS: another session bus (isolated tests)."""
        api = getattr(self, "_shell_api", None)
        if api is None:
            api = self._shell_api = ShellApi(os.environ.get("AW_SHELL_BUS") or None)
        return api

    def native_available(self) -> bool:
        return self.shell_api().available()

    def _user_env(self) -> Dict[str, str]:
        """Your own session environment: this daemon's, refreshed from the systemd user manager (which gnome-session
        fills at login), so an app of an agent sees what an app you start yourself sees."""
        env = dict(os.environ)
        try:
            r = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=5)
            for line in r.stdout.splitlines():
                k, sep, v = line.partition("=")
                if sep and k and not v.startswith("$'"):
                    env[k] = v
        except (OSError, subprocess.SubprocessError):
            pass
        env.setdefault("HOME", os.path.expanduser("~"))
        env.setdefault("XDG_RUNTIME_DIR", paths.host_runtime_dir())
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        return env

    def app_env(self, ws: Workspace, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Your environment, except where the windows go: the workspace's relay instead of the Shell's display, and the
        workspace's own X display instead of yours (never yours: an X11 window would open on your desktop). Toolkits
        prefer Wayland and fall back to X11."""
        env = self._user_env()
        for k in ("WAYLAND_SOCKET", "DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN"):
            env.pop(k, None)
        env.update(extra or {})
        xenv = x11.client_env(ws.rt)
        env.update({"WAYLAND_DISPLAY": ws.socket, "XDG_SESSION_TYPE": "wayland",
                    "GDK_BACKEND": "wayland,x11" if xenv else "wayland",
                    "QT_QPA_PLATFORM": "wayland;xcb" if xenv else "wayland",
                    "SDL_VIDEODRIVER": "wayland,x11" if xenv else "wayland",
                    "MOZ_ENABLE_WAYLAND": "1", "ELECTRON_OZONE_PLATFORM_HINT": "wayland", "GTK_USE_PORTAL": "0"})
        for k in ("DISPLAY", "XAUTHORITY"):
            env.pop(k, None)
        env.update(xenv)
        return env

    def _wrap(self, ws: Workspace, unit: str, env: Dict[str, str], argv: List[str], cwd: Optional[str] = None,
              stdout=None, stdin=None, stderr=None) -> subprocess.Popen:
        """Start argv with env inside the workspace's systemd slice (when systemd is there)."""
        cmd = list(argv)
        if self.use_systemd:
            # systemd-run expands $VAR and $$ in the command with the DAEMON's environment: switch that off
            literal = self._systemd_keeps_dollars()
            if not literal:
                cmd = [a.replace("$", "$$") for a in cmd]
            cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--slice={ws.slice}",
                   f"--unit=aw-{ws.id}-{unit}", "-p", "TimeoutStopSec=5"] + \
                  (["--expand-environment=no"] if literal else []) + ["--"] + cmd
        return subprocess.Popen(cmd, env=env, cwd=cwd, stdin=stdin or subprocess.DEVNULL,
                                stdout=stdout or subprocess.DEVNULL, stderr=stderr or subprocess.STDOUT,
                                start_new_session=True)

    def _systemd_keeps_dollars(self) -> bool:
        """Whether systemd-run has --expand-environment (looked up once)."""
        if self._expand_flag is None:
            try:
                r = subprocess.run(["systemd-run", "--help"], capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                return False
            self._expand_flag = "--expand-environment" in r.stdout
        return self._expand_flag

    def _stop_slice(self, ws: Workspace) -> None:
        try:
            subprocess.run(["systemctl", "--user", "stop", ws.slice], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass

    def _host_wayland_socket(self) -> str:
        override = os.environ.get("AW_HOST_WAYLAND")
        if override:
            return override
        try:
            name = self.shell_api().info().get("wayland_display") or "wayland-0"
        except Exception as e:  # noqa: BLE001
            raise ManagerError("E_NO_SHELL", f"cannot ask GNOME Shell for its display: {e}")
        return name if os.path.isabs(name) else os.path.join(paths.host_runtime_dir(), name)

    def start(self, ws: Workspace) -> Workspace:
        with ws.oplock:
            if ws.destroying or self.workspaces.get(ws.id) is not ws:
                raise ManagerError("E_NOT_FOUND", f"no workspace named {ws.name!r}")
            if ws.closing:
                raise ManagerError("E_BUSY", f"workspace {ws.name!r} was being deleted: delete it again")
            if ws.state == "running" and _alive(ws.compositor_pid, ws.compositor_start):
                return ws
            if ws.stale or any(_alive(p, st) for p, st in self._processes(ws)):
                self._clean(ws)         # nothing of an earlier run may survive into this one
            upstream = self._host_wayland_socket()
            if not os.path.exists(upstream):
                raise ManagerError("E_NO_SHELL", f"GNOME Shell's display socket {upstream} does not exist")
            # The longest socket of a workspace is the control socket of an app's relay (7-digit pid). Past the
            # AF_UNIX limit the workspace would start and then drop every app that connects.
            longest = os.path.join(ws.rt, "relays", "4194304.sock")
            if len(os.fsencode(longest)) > 107:
                raise ManagerError("E_START_FAILED", f"unix socket paths are limited to 107 bytes and {longest} is "
                                   f"{len(os.fsencode(longest))}; set AW_BASE_DIR to a shorter path")
            ws.state = "starting"
            try:
                shutil.rmtree(ws.rt, ignore_errors=True)
                paths.ensure_private_dir(ws.dir)
                paths.ensure_private_dir(ws.rt)
                paths.ensure_private_dir(os.path.join(ws.rt, "relays"))
                pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                # `-m aw.wlproxy serve ... --workspace <id>` is also how the GNOME Shell extension recognises the
                # relay (and so the windows of this workspace's apps) from its command line.
                relay_argv = [sys.executable, "-m", "aw.wlproxy", "serve", "--listen", ws.socket,
                              "--upstream", upstream, "--ctl-dir", os.path.join(ws.rt, "relays"),
                              "--log", os.path.join(ws.dir, "relay.log"), "--workspace", ws.id, "--x11"]
                if not os.environ.get("AW_HOST_WAYLAND"):
                    relay_argv += ["--upstream-exe", "gnome-shell"]
                log = open(os.path.join(ws.dir, "compositor.log"), "ab")
                p = self._wrap(ws, "compositor", self._user_env(), relay_argv, cwd=pkg_root, stdout=log)
                log.close()
                ws.compositor_pid, ws.compositor_start = p.pid, _proc_start(p.pid)
                self._save(ws)
                threading.Thread(target=lambda: (p.wait(), self._on_compositor_exit(ws, p.pid)), daemon=True).start()
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not os.path.exists(ws.socket) and p.poll() is None:
                    time.sleep(0.05)
                if p.poll() is not None or not os.path.exists(ws.socket):
                    raise ManagerError("E_START_FAILED", f"the relay failed to start; see {ws.dir}/compositor.log")
                with self.lock:                 # from here on an exit of the relay counts as unexpected
                    if p.poll() is not None or ws.compositor_pid != p.pid:
                        raise ManagerError("E_START_FAILED", f"the relay failed to start; see {ws.dir}/compositor.log")
                    ws.state = "running"
                    self._save(ws)
            except Exception:
                with self.lock:
                    ws.state = "failed"
                self._kill_processes(ws)
                with self.lock:
                    ws.compositor_pid = None
                self._finish_all(ws)
                self._save(ws)
                self.emit("workspace.state", {"id": ws.id, "name": ws.name, "state": "failed"})
                raise
        self.emit("workspace.state", {"id": ws.id, "name": ws.name, "state": "running"})
        return ws

    def _on_compositor_exit(self, ws: Workspace, pid: int):
        with self.lock:
            if ws.compositor_pid != pid:
                return
            unexpected = ws.state == "running"
            sess = self.sessions.pop(ws.id, None)
            wm = self._winmgrs.pop(ws.id, None)
            if wm:
                wm.close()
            ws.compositor_pid = None
            ws.state = "stopped" if ws.state != "failed" else "failed"
            ws.stale = ws.stale or unexpected
            self._save(ws)
        if sess:
            sess.close()
        if unexpected:
            # The compositor died under us (crash, kill, OOM). Its apps cannot work any more and its private
            # session bus would be orphaned: remove them now so recovery starts from a clean slate.
            self._reap_later(ws)
        self.emit("workspace.state", {"id": ws.id, "name": ws.name, "state": ws.state,
                                      "reason": "compositor_exited" if unexpected else "stopped"})

    # ---- stop / destroy
    def _processes(self, ws: Workspace) -> List[tuple]:
        """(pid, start time) of what we started for this workspace and what runs under it."""
        out = [(ws.compositor_pid, ws.compositor_start)]
        for a in list(ws.apps.values()):
            if a.get("running") and _alive(a.get("pid"), a.get("start")):
                out += _members(a.get("pid"), a.get("start"))
        return [(p, st) for p, st in out if p]

    def _kill_processes(self, ws: Workspace):
        """Stop every process of this workspace: its systemd slice, then the exact pids we started."""
        cand = self._processes(ws)
        if self.use_systemd:
            self._stop_slice(ws)
        # only processes whose pid AND start time match what we recorded: a reused pid is never signalled
        _terminate(cand, 5)

    def _clean(self, ws: Workspace) -> None:
        """Remove everything a dead or half-started run left behind. The caller holds ws.oplock."""
        self._kill_processes(ws)
        self._finish_all(ws)
        ws.stale = False
        self._save(ws)

    def _reap_later(self, ws: Workspace) -> None:
        """_clean for callers that may hold self.lock and so must not wait for ws.oplock."""
        def clean():
            with ws.oplock:
                if ws.stale:                    # a start in between has already cleaned up
                    self._clean(ws)

        # reaping waits for processes: never inline while this thread holds the lock every other call needs
        if not self.lock._is_owned() and ws.oplock.acquire(blocking=False):
            try:
                clean()
            finally:
                ws.oplock.release()
        else:
            threading.Thread(target=clean, daemon=True).start()

    def stop(self, ws: Workspace):
        with ws.oplock:
            with self.lock:
                sess = self.sessions.pop(ws.id, None)
                if sess:
                    sess.close()
                wm = self._winmgrs.pop(ws.id, None)
                if wm:
                    wm.close()
                ws.state = "stopping"
            self._kill_processes(ws)
            with self.lock:
                ws.state = "stopped"
                ws.compositor_pid = None
                ws.stale = False
            self._finish_all(ws)
            self._save(ws)
        self.emit("workspace.state", {"id": ws.id, "name": ws.name, "state": "stopped"})

    def destroy(self, ref: str):
        ws = self.get(ref)
        with ws.oplock:
            if self.workspaces.get(ws.id) is not ws:
                raise ManagerError("E_NOT_FOUND", f"no workspace named {ref!r}")
            was = ws.closing
            with self.lock:
                ws.closing = True       # nobody is given it any more, and a daemon that dies now finishes the job
                self._save(ws)
            self.stop(ws)
            try:
                with self.lock:
                    ws.destroying = True
                entry = os.path.join(paths.registry_dir(), ws.id + ".json")
                if os.path.exists(entry):
                    os.unlink(entry)
                if os.path.exists(ws.dir):
                    shutil.rmtree(ws.dir)
            except OSError as e:
                ws.destroying = False                   # it stays listed, so it can be deleted again
                ws.closing = was
                self._save(ws)
                raise ManagerError("E_DESTROY_FAILED", f"workspace {ws.name!r} was stopped but not removed: {e}")
            with self.lock:
                self.workspaces.pop(ws.id, None)
        self.emit("workspace.destroyed", {"id": ws.id, "name": ws.name})

    # ---- ownership (which agent session a workspace belongs to; the daemon decides, this only records)
    @staticmethod
    def _owner_copy(owner: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if owner is None:
            return None
        return dict(owner, holders=[list(h) for h in owner.get("holders") or []])

    def set_owner(self, ws: Workspace, owner: Optional[Dict[str, Any]]):
        with self.lock:
            ws.owner = self._owner_copy(owner)
            self._save(ws)

    def add_holder(self, ws: Workspace, pid: int) -> None:
        """Remember a live process of the owning session."""
        with self.lock:
            if not ws.owner:
                return
            before = ws.owner.get("holders") or []
            holders = [h for h in before if _alive(h[0], h[1])]
            start = _proc_start(pid)
            if start and [pid, start] not in holders:
                holders.append([pid, start])
            if holders != before:
                ws.owner["holders"] = holders
                self._save(ws)

    def held_by_another(self, ws: Workspace, pid: Optional[int]) -> bool:
        """A live process other than `pid` has used it: for a sharing session, a sibling (a sub-agent or its parent)."""
        with self.lock:
            return any(p != pid and _alive(p, start) for p, start in (ws.owner or {}).get("holders") or [])

    def held(self, ws: Workspace) -> bool:
        """The owning session still runs: a holder is alive on any of its workspaces."""
        with self.lock:
            if not ws.owner:
                return False
            session = ws.owner.get("session")
            return any(_alive(pid, start)
                       for w in self.workspaces.values() if w.owner and w.owner.get("session") == session
                       for pid, start in w.owner.get("holders") or [])

    # ---- mutation
    def rename(self, ref: str, new_name: str) -> Workspace:
        ws = self.get(ref)
        if not NAME_RE.match(new_name or "") or ID_LIKE_RE.match(new_name):
            raise ManagerError("E_BAD_NAME", "invalid name")
        with self.lock:
            if any(w.name.lower() == new_name.lower() and w.id != ws.id for w in self.workspaces.values()):
                raise ManagerError("E_EXISTS", f"a workspace named {new_name!r} already exists")
            old = ws.name
            ws.name = new_name
            self._save(ws)
        self.emit("workspace.renamed", {"id": ws.id, "old": old, "name": new_name})
        return ws

    def assign(self, ref: str, kind: str, label: str = "") -> Workspace:
        ws = self.get(ref)
        if kind not in AGENT_KINDS:
            raise ManagerError("E_BAD_AGENT", f"agent kind must be one of {sorted(AGENT_KINDS)}")
        with self.lock:
            ws.agent = {"kind": kind, "label": label or AGENT_KINDS[kind]["label"]}
            ws.owner = None             # this is how a person hands a workspace to a new session or project
            self._save(ws)
        self.emit("workspace.assigned", {"id": ws.id, "name": ws.name, "agent": ws.agent})
        return ws

    def set_input_mode(self, ref: str, mode: str, reason: str = "") -> Workspace:
        ws = self.get(ref)
        if mode not in ("agent", "manual"):
            raise ManagerError("E_BAD_MODE", "mode must be agent|manual")
        with self.lock:
            changed = ws.input_mode != mode
            ws.input_mode = mode
            ws.takeover_reason = reason if mode == "manual" else ""
            self._save(ws)
        if changed:
            self.emit("workspace.input_mode", {"id": ws.id, "name": ws.name, "input_mode": mode, "reason": reason})
        return ws

    def configure(self, ref: str, **opts) -> Workspace:
        ws = self.get(ref)
        with ws.oplock:
            self._configure(ws, opts)
        self.emit("workspace.configured", self.summary(ws))
        return ws

    def _configure(self, ws: Workspace, opts: Dict[str, Any]) -> None:
        with self.lock:
            if opts.get("window_policy") is not None:
                if opts["window_policy"] not in ("maximized", "floating"):
                    raise ManagerError("E_BAD_POLICY", "window_policy must be maximized|floating")
                ws.window_policy = opts["window_policy"]
            self._save(ws)
        if any(opts.get(k) is not None for k in ("width", "height", "scale")):
            w = int(opts.get("width") or ws.width)
            h = int(opts.get("height") or ws.height)
            sc = float(opts.get("scale") or ws.scale)
            if not (320 <= w <= 7680 and 240 <= h <= 4320 and 0.5 <= sc <= 4):
                raise ManagerError("E_BAD_SIZE", "width 320-7680, height 240-4320, scale 0.5-4")
            if ws.state == "running":
                self.session(ws).set_display(w, h, sc)
            ws.width, ws.height, ws.scale = w, h, sc
            self._save(ws)

    # ---- sessions
    def session(self, ws: Workspace) -> NativeSession:
        with self.lock:
            if ws.state != "running" or not _alive(ws.compositor_pid, ws.compositor_start):
                raise ManagerError("E_NOT_RUNNING", f"workspace {ws.name!r} is {ws.state}")
            s = self.sessions.get(ws.id)
            if s is None or not s.alive:
                s = self.sessions[ws.id] = NativeSession(ws, self.shell_api())
            return s

    def drop_session(self, ws: Workspace):
        with self.lock:
            s = self.sessions.pop(ws.id, None)
        if s is not None:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass

    def check_after_failure(self, ws: Workspace):
        """A call on a workspace failed: say whether the workspace is gone (E_NOT_RUNNING) or only the cached
        connection is (dropped, so the next call starts fresh)."""
        if ws.state != "running" or not _alive(ws.compositor_pid, ws.compositor_start):
            if ws.state == "running":
                self._on_compositor_exit(ws, ws.compositor_pid)
            raise ManagerError("E_NOT_RUNNING", f"workspace {ws.name!r}: its relay is gone; run workspace.start")
        self.drop_session(ws)

    def winmgr(self, ws: Workspace) -> NativeWindowManager:
        with self.lock:
            wm = self._winmgrs.get(ws.id)
            if wm is None:
                wm = self._winmgrs[ws.id] = NativeWindowManager(ws, lambda: self.session(ws))
            return wm

    # ---- apps and jobs
    def launch(self, ws: Workspace, argv: List[str], cwd: Optional[str] = None,
               extra_env: Optional[Dict[str, str]] = None, stdin_data: Optional[bytes] = None,
               kind: str = "app") -> Dict[str, Any]:
        if not argv:
            raise ManagerError("E_BAD_ARGS", "empty command")
        if not all(isinstance(a, str) and "\0" not in a for a in argv):
            raise ManagerError("E_BAD_ARGS", "the command must be a list of strings")
        if kind not in ("app", "job"):
            raise ManagerError("E_BAD_ARGS", "kind must be 'app' or 'job'")
        argv = list(argv)
        with ws.oplock:                                 # no stop or environment restart underneath us
            if ws.state != "running":
                raise ManagerError("E_NOT_RUNNING", f"workspace {ws.name!r} is {ws.state}")
            exe = argv[0]
            if os.sep not in exe and not shutil.which(exe, path=self._user_env().get("PATH")):
                raise ManagerError("E_NO_SUCH_PROGRAM", f"{exe!r} not found in PATH")
            env = self.app_env(ws, extra_env)
            cmd, inner_env, popen_cwd = argv, env, cwd or os.path.expanduser("~")
            with self.lock:
                n = ws.next_app
                ws.next_app += 1
                self._save(ws)
            logs = ws.logs_dir
            os.makedirs(logs, mode=0o700, exist_ok=True)
            logp, exitp = os.path.join(logs, f"app-{n}.log"), os.path.join(logs, f"app-{n}.exit")
            for stale in (logp, exitp):
                try:
                    os.unlink(stale)
                except OSError:
                    pass
            log = os.open(logp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_APPEND, 0o600)
            try:
                with tempfile.TemporaryFile(dir=logs) as stdin:          # unlinked: nothing to clean up
                    stdin.write(stdin_data or b"")
                    stdin.seek(0)
                    p = self._wrap(ws, f"app{n}", inner_env, ["/bin/sh", "-c", EXIT_WRAPPER, exitp, *cmd],
                                   cwd=popen_cwd, stdout=log, stdin=stdin)
            except (OSError, ValueError) as e:
                os.unlink(logp)
                raise ManagerError("E_BAD_ARGS", f"cannot start {argv[0]!r}: {e}")
            finally:
                os.close(log)
            record = {"n": n, "pid": p.pid, "start": _proc_start(p.pid), "kind": kind, "argv": argv,
                      "started": time.time(), "running": True, "exit_code": None, "log": logp, "exit": exitp}
            with self.lock:
                ws.apps[str(n)] = record
                self._save(ws)
        self.emit("app.started", {"id": ws.id, "workspace": ws.name, "n": n, "argv": _short(argv)})
        threading.Thread(target=lambda: self._finish(ws, record, _exit_code(record, p.wait())), daemon=True).start()
        return {"app": n, "pid": p.pid, "log": logp, "argv": argv}



    def _record(self, ws: Workspace, n: int) -> Dict[str, Any]:
        record = ws.apps.get(str(n))
        if not record:
            raise ManagerError("E_NOT_FOUND", f"no app or job {n} in workspace {ws.name!r}")
        return record

    def _finish(self, ws: Workspace, record: Dict[str, Any], code: Optional[int]) -> None:
        with self.lock:
            ended = bool(record.get("running"))
            if ended:
                record.update(running=False, exit_code=code, ended=time.time())
            elif record.get("exit_code") is None and code is not None:
                record["exit_code"] = code
            else:
                return
            self._prune(ws)
            self._save(ws)
        if ended:
            self.emit("app.exited", {"id": ws.id, "workspace": ws.name, "n": record["n"], "exit_code": code})

    def _refresh(self, ws: Workspace, record: Dict[str, Any]) -> None:
        """Notice the end of an app nobody is waiting on (started by an earlier daemon)."""
        if record.get("running") and not _alive(record.get("pid"), record.get("start")):
            self._finish(ws, record, _exit_code(record))

    def _finish_all(self, ws: Workspace) -> None:
        for record in list(ws.apps.values()):
            if record.get("running"):
                self._finish(ws, record, _exit_code(record))

    def _drop(self, ws: Workspace, record: Dict[str, Any]) -> None:
        ws.apps.pop(str(record["n"]), None)
        for path in (record.get("log"), record.get("exit")):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def _prune(self, ws: Workspace) -> None:
        """Keep every running record and the most recently finished ones. The caller holds self.lock (or is alone)."""
        done = sorted((a for a in ws.apps.values() if not a.get("running")),
                      key=lambda a: (a.get("ended") or a.get("started") or 0, a["n"]))
        for record in done[:max(0, len(done) - KEEP_FINISHED)]:
            self._drop(ws, record)

    def job(self, ws: Workspace, n: int, wait: float = 0.0, max_bytes: int = 30000) -> Dict[str, Any]:
        """State and output tail of a job (or app), after waiting up to `wait` seconds for it to end."""
        record = self._record(ws, n)
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            self._refresh(ws, record)
            running = bool(record.get("running"))
            if not running or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        output, truncated = _tail(record.get("log"), max_bytes)       # read after the state: a finished job is complete
        return {"job": record["n"], "running": running, "exit_code": record.get("exit_code"), "output": output,
                "truncated": truncated}

    def forget(self, ws: Workspace, n: int) -> None:
        record = ws.apps.get(str(n))
        if not record:
            return
        self._refresh(ws, record)
        with self.lock:
            if not record.get("running"):
                self._drop(ws, record)
                self._save(ws)

    def running_job(self, ws: Workspace) -> bool:
        for record in list(ws.apps.values()):
            if record.get("kind") == "job":
                self._refresh(ws, record)
                if record.get("running"):
                    return True
        return False

    def finished_jobs(self, ws: Workspace, limit: int = 5) -> List[Dict[str, Any]]:
        """The latest finished jobs: how a caller that lost its answer finds out what became of its command."""
        done = sorted((a for a in list(ws.apps.values()) if a.get("kind") == "job" and not a.get("running")),
                      key=lambda a: a["n"])
        return [{"n": a["n"], "argv": _short(a["argv"]), "exit_code": a.get("exit_code")} for a in done[-limit:]]

    def busy(self) -> bool:
        """Is anything running or being watched? Records of stopped workspaces alone keep no daemon alive."""
        for ws in list(self.workspaces.values()):
            if ws.state not in ("stopped", "failed") or ws.stale or ws.closing or ws.viewers:
                return True
            if any(a.get("running") and _alive(a.get("pid"), a.get("start")) for a in list(ws.apps.values())):
                return True
        return False

    def kill_app(self, ws: Workspace, n: int):
        """SIGTERM an app or job and everything it started, SIGKILL after 3 s; returns once it is gone."""
        record = self._record(ws, n)
        self._refresh(ws, record)
        if not record.get("running"):
            return
        root, start = record.get("pid"), record.get("start")
        procs = _members(root, start)
        for pid, _ in procs:
            _signal(pid, signal.SIGTERM)
        code = 128 + signal.SIGTERM
        if not _wait_gone(procs, 3):
            # the wrapper last, so that it can still write the exit code down
            procs = sorted(set(procs) | set(_members(root, start)))
            for pid, st in procs:
                if pid != root and _alive(pid, st):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
            code = 128 + signal.SIGKILL
            if not _wait_gone([(root, start)], 0.5):
                _signal(root, signal.SIGKILL)
            _wait_gone(procs, 1)
        if not _alive(root, start):
            written = _exit_code(record)
            self._finish(ws, record, code if written is None else written)

    # ---- reporting
    def usage(self, ws: Workspace) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        if self.use_systemd and ws.state == "running":
            try:
                r = subprocess.run(["systemctl", "--user", "show", ws.slice, "-p",
                                    "MemoryCurrent,CPUUsageNSec,TasksCurrent"],
                                   capture_output=True, text=True, timeout=5)
                for line in r.stdout.splitlines():
                    k, _, v = line.partition("=")
                    if v.isdigit():
                        out[{"MemoryCurrent": "memory_bytes", "CPUUsageNSec": "cpu_ns",
                             "TasksCurrent": "tasks"}[k]] = int(v)
            except (subprocess.SubprocessError, OSError):
                pass
        return out

    def summary(self, ws: Workspace) -> Dict[str, Any]:
        kind = ws.agent.get("kind", "none")
        wins: List[Dict[str, Any]] = []
        s = self.sessions.get(ws.id)
        if s is not None and s.alive:
            try:
                wins = self.winmgr(ws).list(max_age=0.5)
            except Exception:
                wins = []
        focused = next((w for w in wins if w.get("focused")), None)
        now = time.time()
        return {
            "id": ws.id, "name": ws.name, "state": ws.state, "backend": ws.backend,
            "agent": {"kind": kind, "label": ws.agent.get("label", ""),
                      "icon_hint": AGENT_KINDS.get(kind, AGENT_KINDS["other"])["icon_hint"]},
            "input_mode": ws.input_mode, "takeover_reason": ws.takeover_reason,
            "display": {"width": ws.width, "height": ws.height, "scale": ws.scale},
            "order": ws.order,
            "owner": ({"kind": ws.owner.get("kind"), "project": str(ws.owner.get("project") or "").split("#")[0],
                       "held": self.held(ws)} if ws.owner else None),
            "window_policy": ws.window_policy,
            "x11": x11.describe(ws.rt) if ws.state == "running" else None,
            "activity": {"last_action": ws.last_action, "last_action_at": ws.last_action_at or None,
                         "idle_seconds": (now - ws.last_action_at) if ws.last_action_at else None,
                         "window_count": len(wins), "focused_window": focused["title"] if focused else None},
            "apps": [{"n": a["n"], "pid": a["pid"], "kind": a.get("kind", "app"), "argv": _short(a["argv"]),
                      "running": True}
                     for a in list(ws.apps.values()) if a.get("running") and _alive(a.get("pid"), a.get("start"))],
            "viewers": ws.viewers, "created_at": ws.created_at,
        }

    def _windows_changed(self, ws: Workspace):
        """Event `window.changed`, debounced to one per 150 ms burst, from the compositor's own toplevel events."""
        t = getattr(self, "_win_timers", None)
        if t is None:
            t = self._win_timers = {}
        with self.lock:
            if ws.id in t:
                return
            def fire(wid=ws.id):
                with self.lock:
                    t.pop(wid, None)
                w = self.workspaces.get(wid)
                if w is not None:
                    self.emit("window.changed", {"id": w.id, "name": w.name})
            tm = threading.Timer(0.15, fire)
            tm.daemon = True
            t[ws.id] = tm
            tm.start()

    def note_action(self, ws: Workspace, kind: str, actor: str, pos=None):
        """pos: the pointer position (logical output pixels) after a pointer action, so that a viewer can show
        where THAT actor's pointer is without polling."""
        now = time.time()
        ws.last_action, ws.last_action_at = f"{actor}:{kind}", now
        if kind in ("click", "move", "drag", "type", "key", "scroll"):
            ws.last_input_at = now
        ev = {"id": ws.id, "name": ws.name, "actor": actor, "action": kind, "at": now}
        if pos is not None:
            ev["x"], ev["y"] = round(pos[0], 1), round(pos[1], 1)
        self.emit("workspace.activity", ev)

    def shutdown_sessions(self):
        with self.lock:
            for s in self.sessions.values():
                s.close()
            self.sessions.clear()
