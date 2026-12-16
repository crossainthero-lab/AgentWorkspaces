"""X11 applications in an agent workspace: one rootless Xwayland per workspace, started by the first X11 client.

    X11 app --X--> Xwayland --Wayland--> xwayland-satellite --Wayland--> the workspace's relay --> GNOME Shell

xwayland-satellite is an X window manager that presents every X window as an ordinary xdg_toplevel (menus as popups). It
is just one more client of the workspace's relay, so placement on the agent workspace, agent input, capture and window
management work as they do for Wayland apps.

The workspace's relay process (`aw.wlproxy serve`) owns a Display: it holds the listening X sockets and the display
number for as long as the workspace runs, and starts the satellite when the first client connects. Until then X11 costs
two idle sockets. If the satellite or Xwayland dies, the next client starts it again.

What the rest of the program needs is in <rt>/x11.json (client_env, describe, hint).
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional

FIRST_DISPLAY = 200                     # clear of desktops (:0, :1, gdm) and of ssh X forwarding (:10 and up)
LAST_DISPLAY = 999
QUICK_EXIT = 10.0                       # a server that lived shorter than this failed to start
MAX_QUICK_EXITS = 3
COOLDOWN = 30.0                         # after that many failures, clients are turned away for this long

STATUS_FILE = "x11.json"
AUTH_FILE = "Xauthority"
SATELLITE = "xwayland-satellite"


def _tmp() -> str:
    return os.environ.get("AW_X11_TMP") or "/tmp"


def find_satellite() -> Optional[str]:
    """$AW_XWAYLAND_SATELLITE (exactly that, when set), the copy install.sh put next to us, else PATH."""
    override = os.environ.get("AW_XWAYLAND_SATELLITE")
    if override is not None:
        return override if os.path.isfile(override) and os.access(override, os.X_OK) else None
    own = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "libexec", SATELLITE)
    if os.path.isfile(own) and os.access(own, os.X_OK):
        return own
    return shutil.which(SATELLITE)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _take_lock(path: str) -> bool:
    """The X server's own locking convention (/tmp/.X<n>-lock holds the owner's pid), so that no X server picks our
    number and we pick none of theirs. A lock whose owner is gone is taken over."""
    for _ in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444)
        except FileExistsError:
            try:
                with open(path) as f:
                    owner = int(f.read().strip())
                if owner <= 0 or _pid_alive(owner):
                    return False
                os.unlink(path)
            except (OSError, ValueError):
                return False
            continue
        except OSError:
            return False
        with os.fdopen(fd, "w") as f:
            f.write("%10d\n" % os.getpid())
        return True
    return False


def _listen(address) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    try:
        s.bind(address)
        s.listen(64)
    except OSError:
        s.close()
        raise
    return s


def xauthority(display: int, cookie: bytes) -> bytes:
    """An Xauthority file with one MIT-MAGIC-COOKIE-1 for `display`: under this host's name, and as a wildcard for
    clients that see another host name."""
    def field(b: bytes) -> bytes:
        return struct.pack(">H", len(b)) + b

    tail = field(str(display).encode()) + field(b"MIT-MAGIC-COOKIE-1") + field(cookie)
    local = struct.pack(">H", 256) + field(os.fsencode(socket.gethostname())) + tail
    wild = struct.pack(">H", 0xFFFF) + field(b"") + tail
    return local + wild


class Display:
    """The X display of one workspace. Lives in the workspace's relay process, which drives it from its select loop."""

    def __init__(self, rt: str, wayland_socket: str, log: Callable[[str], None]):
        self.rt, self.wayland_socket, self.log = rt, wayland_socket, log
        self.number: Optional[int] = None
        self.socks: List[socket.socket] = []
        self.proc: Optional[subprocess.Popen] = None
        self.started = 0.0
        self.quick_exits = 0
        self.refuse_until = 0.0
        self.error = ""
        self.satellite = find_satellite()

    # ---- setup -------------------------------------------------------------------------------------------------------
    def open(self) -> bool:
        if not self.satellite:
            self.error = (f"{SATELLITE} is not installed, so X11-only apps cannot open here. Re-run AgentWorkspaces' "
                          "install.sh (it builds it), then restart the workspace")
        elif not shutil.which("Xwayland"):
            self.error = "Xwayland is not installed (Ubuntu: sudo apt install xwayland), then restart the workspace"
        elif not self._claim():
            self.error = f"no free X display number between :{FIRST_DISPLAY} and :{LAST_DISPLAY} in {_tmp()}"
        else:
            try:
                path = os.path.join(self.rt, AUTH_FILE)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(xauthority(self.number, os.urandom(16)))
            except OSError as e:
                self.error = f"cannot write the X authority file: {e}"
                self._release()
        if self.error:
            self.log(f"x11: unavailable: {self.error}")
        else:
            self.log(f"x11: display :{self.number} ready, {self.satellite} starts with the first client")
        self._publish()
        return not self.error

    def _claim(self) -> bool:
        sockdir = os.path.join(_tmp(), ".X11-unix")
        try:
            os.makedirs(sockdir, exist_ok=True)
        except OSError:
            return False
        for n in range(FIRST_DISPLAY, LAST_DISPLAY + 1):
            lock = os.path.join(_tmp(), f".X{n}-lock")
            if not _take_lock(lock):
                continue
            path = os.path.join(sockdir, f"X{n}")
            socks: List[socket.socket] = []
            try:
                socks.append(_listen("\0" + path))          # libX11/libxcb try the abstract name first
                try:
                    os.unlink(path)                         # a leftover: we hold the lock for this number
                except FileNotFoundError:
                    pass
                socks.append(_listen(path))
            except OSError:
                for s in socks:
                    s.close()
                try:
                    os.unlink(lock)
                except OSError:
                    pass
                continue
            self.number, self.socks = n, socks
            return True
        return False

    def _publish(self):
        data: Dict[str, Any] = {"error": self.error}
        if self.number is not None:
            data.update(display=f":{self.number}", xauthority=os.path.join(self.rt, AUTH_FILE),
                        running=self.proc is not None)
        path = os.path.join(self.rt, STATUS_FILE)
        try:
            with open(path + ".tmp", "w") as f:
                json.dump(data, f)
            os.replace(path + ".tmp", path)
        except OSError as e:
            self.log(f"x11: cannot write {path}: {e}")

    # ---- driven by the relay's select loop ---------------------------------------------------------------------------
    def waiting_on(self) -> List[socket.socket]:
        """The sockets to select on. None while a server runs: it accepts its clients itself."""
        return [] if self.proc is not None else list(self.socks)

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc is not None else None

    def on_client(self, sock: socket.socket):
        if self.proc is not None:
            return
        if time.monotonic() < self.refuse_until:
            # hang up at once: "cannot open display" now is better than an app that waits for ever
            try:
                conn, _ = sock.accept()
                conn.close()
            except OSError:
                pass
            return
        fds = [s.fileno() for s in self.socks]
        argv = [self.satellite, f":{self.number}", "-auth", os.path.join(self.rt, AUTH_FILE)]
        for fd in fds:
            argv += ["-listenfd", str(fd)]
        env = dict(os.environ, WAYLAND_DISPLAY=self.wayland_socket)
        for k in ("DISPLAY", "XAUTHORITY", "WAYLAND_SOCKET"):
            env.pop(k, None)
        self.started = time.monotonic()
        try:
            self.proc = subprocess.Popen(argv, env=env, pass_fds=fds, stdin=subprocess.DEVNULL)
        except OSError as e:
            self._failed(f"cannot run {self.satellite}: {e}")
            return
        self.log(f"x11: first client on :{self.number}, started {SATELLITE} (pid {self.proc.pid})")
        self._publish()

    def on_exit(self, wait_status: int):
        code = os.waitstatus_to_exitcode(wait_status)
        if self.proc is not None:
            self.proc.returncode = code             # reaped by the relay's loop, not by Popen
        self.proc = None
        lived = time.monotonic() - self.started
        how = f"signal {-code}" if code < 0 else f"exit code {code}"
        if lived < QUICK_EXIT:
            self._failed(f"the X server stopped {lived:.1f} s after starting ({how}); "
                         f"its output: journalctl -t {SATELLITE} -n 40")
        else:
            self.log(f"x11: the X server ended after {lived:.0f} s ({how}); the next client starts it again")
            self.quick_exits, self.error = 0, ""
            self._publish()

    def _failed(self, why: str):
        self.quick_exits += 1
        self.error = why
        if self.quick_exits >= MAX_QUICK_EXITS:
            self.refuse_until = time.monotonic() + COOLDOWN
            self.quick_exits = MAX_QUICK_EXITS - 1  # after the cool-down: one try, and back to refusing if it fails
        self.log(f"x11: {why}")
        self._publish()

    # ---- teardown ----------------------------------------------------------------------------------------------------
    def close_in_child(self):
        """A forked relay has no business holding the display's sockets."""
        for s in self.socks:
            s.close()

    def _release(self):
        for s in self.socks:
            s.close()
        self.socks = []
        if self.number is not None:
            for path in (os.path.join(_tmp(), ".X11-unix", f"X{self.number}"),
                         os.path.join(_tmp(), f".X{self.number}-lock")):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        self.number = None

    def close(self):
        p, self.proc = self.proc, None
        if p is not None:
            try:
                os.kill(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    if os.waitpid(p.pid, os.WNOHANG)[0]:
                        break
                except ChildProcessError:
                    break
                time.sleep(0.05)
            else:
                try:
                    os.kill(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            p.returncode = 0
        self._release()
        try:
            os.unlink(os.path.join(self.rt, AUTH_FILE))
        except OSError:
            pass
        try:
            os.unlink(os.path.join(self.rt, STATUS_FILE))
        except OSError:
            pass


# ---- for the daemon, the CLI and the MCP server --------------------------------------------------------------------

def _read(rt: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(rt, STATUS_FILE)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def client_env(rt: str) -> Dict[str, str]:
    """DISPLAY and XAUTHORITY for the apps of the workspace whose runtime dir is `rt`; empty when it has no usable
    display. Validated here: a status file alone does not prove the socket is still there."""
    d = _read(rt)
    display, auth = d.get("display"), d.get("xauthority")
    if not isinstance(display, str) or not display[1:].isdigit() or not isinstance(auth, str):
        return {}
    if not os.path.exists(os.path.join(_tmp(), ".X11-unix", "X" + display[1:])) or not os.path.isfile(auth):
        return {}
    return {"DISPLAY": display, "XAUTHORITY": auth}


def describe(rt: str) -> Dict[str, Any]:
    """The workspace's X11 state for status output."""
    env = client_env(rt)
    d = _read(rt)
    if env:
        out = {"display": env["DISPLAY"], "state": "running" if d.get("running") else "on demand"}
        if d.get("error"):
            out["error"] = d["error"]
        return out
    if d.get("error"):
        return {"state": "unavailable", "error": d["error"]}
    return {"state": "unavailable",
            "error": "this workspace was started without X11 support: restart it (workspace_control action='restart')"}


_NO_DISPLAY = ("can't open display", "cannot open display", "unable to open display", "could not connect to display",
               "couldn't connect to display", "cannot connect to x server", "can't connect to x", "missing x server",
               "no display name", "failed to open display", "x11 display variable", "no x11 display variable",
               "qt.qpa.xcb: could not connect", "no protocol specified", "failed to initialize gtk")


def hint(output: str, state: Dict[str, Any]) -> str:
    """One actionable sentence for an app that produced no window, or '' when its output does not look like X11."""
    low = output.lower()
    if not any(s in low for s in _NO_DISPLAY):
        return ""
    if state.get("state") == "unavailable":
        return "X11: " + str(state.get("error") or "not available in this workspace")
    if state.get("error"):
        return f"X11: {state['error']}"
    return (f"X11: this workspace's display is {state.get('display')}, and the app could not use it. Run it without "
            "overriding DISPLAY or XAUTHORITY; if it still fails, restart the workspace")
