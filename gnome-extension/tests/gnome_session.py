"""A private, headless GNOME Shell session for AgentWorkspaces tests, screenshots and recordings.

Everything lives under one private base directory in /run/user/UID (or in $AW_TEST_DIR, which must be short enough for
unix socket paths):
  * env built from scratch (no host display, bus or runtime dir), private HOME / XDG_* dirs
  * GSETTINGS_BACKEND=keyfile: the user's dconf is never written (optionally their *extension settings* are read
    once, read-only, with `dconf dump`, and loaded into the PRIVATE keyfile)
  * a private D-Bus session bus AND a private stand-in "system" bus, so GDM, logind and polkit are unreachable
  * extensions: this extension and a test probe are installed into the private XDG_DATA_HOME only; other
    extensions are read-only COPIES of the locally installed ones, enabled only in this session
  * input is synthesised with Clutter virtual devices INSIDE that shell; nothing is sent to any other session
Teardown stops processes by exact handle, then reaps anything still carrying the private XDG_RUNTIME_DIR
(matched on that exact environment entry, never by name).

Modelled on the sibling Gnotch test harness (shellsession.py / realistic.py); written for this repository.
"""
import glob
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_SRC = os.path.dirname(HERE)
UUID = "agent-workspaces@agentworkspaces.dev"
PROBE = "probe@agentworkspaces.test"
REAL_EXT_DIR = os.path.expanduser("~/.local/share/gnome-shell/extensions")
DISPLAY_NAME = "aw-gs"
# Tiling Shell recurses on being enabled again, and what it leaves behind makes later workspace changes take tens of
# seconds (with or without this extension): a busy shell is waited for.
SLOW_MS = 150000

# The GNOME defaults of the machine this was developed on (read with gsettings, applied only to the private keyfile)
WM_KEYS = """[org/gnome/desktop/wm/keybindings]
switch-to-workspace-up=['<Control><Alt>Up']
switch-to-workspace-down=['<Control><Alt>Down']
move-to-workspace-up=['<Control><Shift><Alt>Up']
move-to-workspace-down=['<Control><Shift><Alt>Down']
switch-to-workspace-left=['<Super>Page_Up', '<Super>KP_Prior', '<Super><Alt>Left', '<Control><Alt>Left']
switch-to-workspace-right=['<Super>Page_Down', '<Super>KP_Next', '<Super><Alt>Right', '<Control><Alt>Right']
"""

# What the developer's own session enables (extension code is copied, settings are dumped read-only)
REALISTIC_COPY = ["desktop-cube@schneegans.github.com", "tilingshell@ferrarodomenico.com", "blur-my-shell@aunetx",
                  "just-perfection-desktop@just-perfection", "user-theme@gnome-shell-extensions.gcampax.github.com"]
REALISTIC_SYSTEM = ["ubuntu-dock@ubuntu.com"]


FORBIDDEN_COMMANDS = {"loginctl", "gnome-session-quit", "gnome-session", "gnome-screensaver-command", "dbus-send", "gdbus",
                      "busctl", "systemctl"}


def real_bus_address():
    return f"unix:path=/run/user/{os.getuid()}/bus"


def assert_private_bus(addr, session_base=None):
    """SAFETY: a tool that talks D-Bus and finds no (or the wrong) address silently falls back to the REAL session bus,
    where org.gnome.SessionManager, org.gnome.ScreenSaver or login1 would act on the person's real desktop. Every
    subprocess of the isolated session must be given the PRIVATE address explicitly, and this aborts when it is missing,
    empty, the real bus, or not inside this session's private directory."""
    if not addr or not addr.startswith("unix:path="):
        raise SystemExit(f"ABORT: DBUS_SESSION_BUS_ADDRESS is missing or not a private unix path: {addr!r}")
    path = addr[len("unix:path="):].split(",")[0]
    real = real_bus_address()
    if addr == real or path == real[len("unix:path="):] or os.path.realpath(path) == os.path.realpath(real[len("unix:path="):]):
        raise SystemExit(f"ABORT: D-Bus address {addr!r} is the REAL session bus")
    if session_base and not os.path.realpath(path).startswith(os.path.realpath(session_base) + os.sep):
        raise SystemExit(f"ABORT: D-Bus address {addr!r} is outside the isolated session {session_base!r}")


def guard_command(argv, env):
    """Used for every program the harness starts: private bus in its environment, no session/lock/login tools at all."""
    assert_private_bus(env.get("DBUS_SESSION_BUS_ADDRESS"))
    if os.path.basename(argv[0]) in FORBIDDEN_COMMANDS:
        raise SystemExit(f"ABORT: {argv[0]} is never run by the isolated tests")
    for k in ("WAYLAND_DISPLAY", "DISPLAY"):
        if k in env and not (k == "WAYLAND_DISPLAY" and env[k] == DISPLAY_NAME):
            raise SystemExit(f"ABORT: {k} in the environment of {argv[0]} is not the isolated shell's")


# The longest socket the tests create below $AW_TEST_DIR: an app relay's control socket in a daemon's workspace.
LONGEST_SOCKET = "/k999/rt/agent-workspaces/w000000/rt/relays/4194304.sock"


def private_base():
    """A new private directory for one session. An AW_TEST_DIR too long for unix sockets is not used."""
    parent = os.environ.get("AW_TEST_DIR")
    if parent and len(os.fsencode(os.path.abspath(parent) + LONGEST_SOCKET)) > 107:
        print(f"note: AW_TEST_DIR ignored, unix socket paths are limited to 107 bytes: it may be at most "
              f"{107 - len(LONGEST_SOCKET)} long, {os.path.abspath(parent)} is longer", flush=True)
        parent = None
    if not parent:
        return tempfile.mkdtemp(prefix="awx-", dir=f"/run/user/{os.getuid()}")
    for i in range(1, 1000):       # short names: unix socket paths are limited to 107 bytes
        path = os.path.join(os.path.abspath(parent), f"k{i}")
        try:
            os.mkdir(path, 0o700)
            return path
        except FileExistsError:
            pass
    raise RuntimeError(f"no free session directory in {parent}")


def _b(s):
    return s.encode() if isinstance(s, str) else s


def dump_extension_settings():
    """`dconf dump /org/gnome/shell/extensions/` (a read of the real settings) as keyfile text with the group names
    the keyfile backend uses. Returns '' when dconf is unavailable."""
    env = {k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"}
    try:
        txt = subprocess.run(["dconf", "dump", "/org/gnome/shell/extensions/"], capture_output=True, text=True,
                             env=env, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    out = []
    for line in txt.splitlines():
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1]
            line = "[org/gnome/shell/extensions" + ("" if name == "/" else "/" + name) + "]"
        out.append(line)
    return "\n".join(out) + "\n"


class Session:
    def __init__(self, monitors=("1280x720",), copy_extensions=(), enable_extensions=(), extra_keyfile="",
                 pipewire=False, own_extension=True, own_settings="", dump_user_settings=False, keep=False):
        self.monitors = list(monitors)
        self.copy_extensions = list(copy_extensions)
        self.enable_extensions = list(enable_extensions)
        self.extra_keyfile = extra_keyfile
        self.pipewire = pipewire
        self.own_extension = own_extension
        self.own_settings = own_settings
        self.dump_user_settings = dump_user_settings
        self.keep = keep
        self.procs = []
        self.apps = []
        self.base = private_base()
        os.chmod(self.base, 0o700)
        d = lambda n: os.path.join(self.base, n)  # noqa: E731
        self.home, self.cfg, self.cache, self.data, self.rt, self.bus = (d(n) for n in ("home", "cfg", "cache", "data", "rt", "bus"))
        for p in (self.home, self.cfg, self.cache, self.data, self.rt, self.bus):
            os.makedirs(p, mode=0o700, exist_ok=True)
        self.keyfile = f"{self.cfg}/glib-2.0/settings/keyfile"
        self.log = f"{self.base}/shell.log"
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": self.home, "XDG_CONFIG_HOME": self.cfg, "XDG_CACHE_HOME": self.cache,
            "XDG_DATA_HOME": self.data, "XDG_RUNTIME_DIR": self.rt, "XDG_DATA_DIRS": "/usr/share",
            "XDG_CONFIG_DIRS": "/etc/xdg", "GSETTINGS_BACKEND": "keyfile", "LANG": "C.UTF-8",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.bus}/session.sock",
            "DBUS_SYSTEM_BUS_ADDRESS": f"unix:path={self.bus}/system.sock", "GIO_USE_VFS": "local",
            "NO_AT_BRIDGE": "1", "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "GNOME",
        }
        for k in ("WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY"):
            assert k not in self.env
        assert_private_bus(self.env["DBUS_SESSION_BUS_ADDRESS"], self.base)
        assert_private_bus(self.env["DBUS_SYSTEM_BUS_ADDRESS"], self.base)
        self._conn = None
        self._probe = None
        self.shell = None

    # ---- lifecycle -------------------------------------------------------------------------------------
    def _write_config(self):
        ext_dir = f"{self.data}/gnome-shell/extensions"
        os.makedirs(ext_dir, exist_ok=True)
        enabled = []
        if self.own_extension:
            # exactly what install.sh installs (a module it leaves out would fail here as it would at your login)
            subprocess.check_call(["sh", f"{EXT_SRC}/install.sh", "--dest", ext_dir], stdout=subprocess.DEVNULL)
        shutil.copytree(f"{HERE}/{PROBE}", f"{ext_dir}/{PROBE}")
        for uuid in self.copy_extensions:
            src = f"{REAL_EXT_DIR}/{uuid}"
            if os.path.isdir(src):
                shutil.copytree(src, f"{ext_dir}/{uuid}", ignore=shutil.ignore_patterns("*.po", "*.mo"))
                enabled.append(uuid)
            else:
                print(f"note: extension {uuid} is not installed here; skipped")
        enabled += [u for u in self.enable_extensions if os.path.isdir(f"/usr/share/gnome-shell/extensions/{u}")]
        enabled = ([UUID] if self.own_extension else []) + enabled + [PROBE]   # ours loads like a freshly enabled one
        os.makedirs(os.path.dirname(self.keyfile), exist_ok=True)
        with open(self.keyfile, "w") as f:
            if self.dump_user_settings:
                f.write(dump_extension_settings())
            f.write("[org/gnome/shell]\nenabled-extensions=[" + ", ".join(repr(u) for u in enabled) +
                    "]\ndisable-user-extensions=false\n\n")
            f.write(WM_KEYS + "\n" + self.own_settings + "\n" + self.extra_keyfile)
        # private buses: only the extensions service (prefs window host) is activatable
        os.makedirs(f"{self.bus}/services", exist_ok=True)
        for svc in ("org.gnome.Shell.Extensions", "org.gnome.Shell.Screencast"):   # prefs host, screen recorder
            shutil.copy(f"/usr/share/dbus-1/services/{svc}.service", f"{self.bus}/services/")
        for n in ("system", "session"):
            with open(f"{self.bus}/{n}.conf", "w") as f:
                f.write(f"""<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><keep_umask/><listen>unix:path={self.bus}/{n}.sock</listen><auth>EXTERNAL</auth>
<servicedir>{self.bus}/services</servicedir>
<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy>
</busconfig>""")

    def _spawn(self, argv, env, logfile):
        guard_command(argv, env) if "DBUS_SESSION_BUS_ADDRESS" in env else None
        p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=open(logfile, "ab"),
                             stderr=subprocess.STDOUT, start_new_session=True)
        self.procs.append(p)
        return p

    def start(self, timeout=45):
        self._write_config()
        assert_private_bus(self.env["DBUS_SESSION_BUS_ADDRESS"], self.base)
        for n in ("system", "session"):
            self._spawn(["dbus-daemon", f"--config-file={self.bus}/{n}.conf", "--nofork", "--nopidfile"], self.env,
                        f"{self.base}/{n}-bus.log")
        self.wait(lambda: os.path.exists(f"{self.bus}/session.sock") and os.path.exists(f"{self.bus}/system.sock"), 5)
        if self.pipewire:    # private PipeWire graph: lets the Shell's screen-cast service (recording) work
            for argv in (["pipewire"], ["wireplumber"]):
                self._spawn(argv, self.env, f"{self.base}/{argv[0]}.log")
                time.sleep(0.6)
        cmd = ["gnome-shell", "--headless", "--wayland", "--no-x11", "--wayland-display", DISPLAY_NAME] + \
              [a for m in self.monitors for a in ("--virtual-monitor", m)]
        self.shell = self._spawn(cmd, self.env, self.log)
        self._connect(timeout)
        self.warm_input()
        return self

    def _connect(self, timeout):
        t0, last = time.time(), None
        while time.time() - t0 < timeout:
            if self.shell.poll() is not None:
                raise RuntimeError("gnome-shell exited early:\n" + open(self.log, errors="replace").read()[-2500:])
            try:
                self._conn = Gio.DBusConnection.new_for_address_sync(
                    self.env["DBUS_SESSION_BUS_ADDRESS"],
                    Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
                self._probe = Gio.DBusProxy.new_sync(self._conn, Gio.DBusProxyFlags.NONE, None, "dev.agentworkspaces.Probe",
                                                     "/dev/agentworkspaces/Probe", "dev.agentworkspaces.Probe", None)
                if self._probe.get_name_owner():
                    self.eval("return 1")
                    time.sleep(1.0)
                    return
            except GLib.Error as e:
                last = e
            time.sleep(0.4)
        raise RuntimeError(f"probe did not appear within {timeout}s: {last}\n" + open(self.log, errors="replace").read()[-2500:])

    def stop(self):
        for a in self.apps:
            self._kill(a.pid)
        for p in reversed(self.procs):
            self._kill(p.pid)
        self._reap()
        if not self.keep:
            shutil.rmtree(self.base, ignore_errors=True)

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    @staticmethod
    def _kill(pid, sig=signal.SIGTERM):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass

    def mine(self):
        """pids whose XDG_RUNTIME_DIR is this session's private one or lies inside its private directory tree (the
        workspaces' own runtime dirs): an exact path match on that environment entry, never a name search."""
        out = []
        prefix = _b(f"XDG_RUNTIME_DIR={self.base}/")
        exact = _b(f"XDG_RUNTIME_DIR={self.rt}\0")
        for p in glob.glob("/proc/[0-9]*/environ"):
            try:
                with open(p, "rb") as f:
                    env = f.read()
            except OSError:
                continue
            if exact in env or any(e.startswith(prefix) for e in env.split(b"\0")):
                out.append(int(p.split("/")[2]))
        return [p for p in out if p != os.getpid()]

    def _reap(self):
        for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 1.5)):
            for pid in self.mine():
                self._kill(pid, sig)
            t0 = time.time()
            while self.mine() and time.time() - t0 < wait:
                time.sleep(0.1)
        for p in self.procs:
            try:
                p.wait(0.2)
            except subprocess.TimeoutExpired:
                pass

    @staticmethod
    def wait(pred, timeout, step=0.1):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            v = pred()
            if v:
                return v
            time.sleep(step)
        return None

    # ---- driving the shell -----------------------------------------------------------------------------
    def eval(self, code):
        r = self._probe.call_sync("Eval", GLib.Variant("(s)", (code,)), Gio.DBusCallFlags.NONE, SLOW_MS, None)
        out = json.loads(r.unpack()[0])
        if isinstance(out, dict) and "error" in out:
            raise RuntimeError(f"shell eval failed: {out['error']}\n{out.get('stack', '')}")
        return out

    def shot(self, path):
        self._probe.call_sync("Shot", GLib.Variant("(s)", (os.path.abspath(path),)), Gio.DBusCallFlags.NONE, 30000, None)
        return path

    def wayland_display(self):
        return DISPLAY_NAME if os.path.exists(f"{self.rt}/{DISPLAY_NAME}") else None

    def app_env(self, **extra):
        """Environment for a GUI program that is meant to appear in THIS shell (built from scratch, fails closed)."""
        d = self.wayland_display()
        assert d and self.rt == f"{self.base}/rt" and self.base != f"/run/user/{os.getuid()}", "isolated shell display missing"
        e = dict(self.env, WAYLAND_DISPLAY=d, GDK_BACKEND="wayland", GSETTINGS_BACKEND="memory")
        e.update(extra)
        assert_private_bus(e.get("DBUS_SESSION_BUS_ADDRESS"), self.base)
        return e

    def launch(self, argv, logname="app.log", **extra):
        env = self.app_env(**extra)
        guard_command(argv, env)
        p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                             stdout=open(f"{self.base}/{logname}", "ab"), stderr=subprocess.STDOUT, start_new_session=True)
        self.apps.append(p)
        return p

    def shell_errors(self, reenabled=False):
        """Every JS error and critical about a workspace in the shell log, whoever's, each with the lines that follow it.
        With `reenabled` (an extension was disabled or the screen locked since the start), Tiling Shell's "too much
        recursion" is left out: it throws that from its own constructor whenever GNOME enables it again, with or without
        this extension."""
        lines = open(self.log, errors="replace").read().splitlines()
        out = [" | ".join(x.strip() for x in lines[i:i + 6])[:900] for i, l in enumerate(lines)
               if "JS ERROR" in l or "Gjs-CRITICAL" in l or "meta_workspace" in l or
               "Extension agent-workspaces" in l and "rror" in l]
        return [e for e in out if not (reenabled and "too much recursion" in e and "tilingshell" in e)]

    # ---- an agent's app, and the extension's D-Bus interface ---------------------------------------------
    def relay(self, ws_id):
        """The AgentWorkspaces relay of agent workspace `ws_id` (started once); returns its Wayland socket's name."""
        name = f"wl-{ws_id}"
        if os.path.exists(f"{self.rt}/{name}"):
            return name
        ctl = f"{self.base}/r-{ws_id}"
        os.makedirs(ctl, mode=0o700, exist_ok=True)
        env = {k: v for k, v in self.env.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
        p = subprocess.Popen([sys.executable, "-m", "aw.wlproxy", "serve", "--listen", f"{self.rt}/{name}",
                              "--upstream", f"{self.rt}/{self.wayland_display()}", "--ctl-dir", ctl,
                              "--log", f"{self.base}/relay-{ws_id}.log", "--workspace", ws_id, "--upstream-exe", "gnome-shell"],
                             cwd=os.path.dirname(EXT_SRC), env=env, stdin=subprocess.DEVNULL, start_new_session=True,
                             stdout=open(f"{self.base}/relay-{ws_id}.out", "ab"), stderr=subprocess.STDOUT)
        self.apps.append(p)
        assert self.wait(lambda: os.path.exists(f"{self.rt}/{name}"), 8), f"the relay of {ws_id} did not start"
        return name

    def agent_app(self, ws_id, title, app_id, logname=None):
        """A stand-in app connected through that relay, as an app the daemon launches in a native workspace."""
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "standin_app.py"), title, app_id],
                             env=self.app_env(WAYLAND_DISPLAY=self.relay(ws_id)), stdin=subprocess.DEVNULL,
                             stdout=open(f"{self.base}/{logname or app_id + '.log'}", "ab"), stderr=subprocess.STDOUT,
                             start_new_session=True)
        self.apps.append(p)
        return p

    def api(self, method, sig=None, args=()):
        """dev.agentworkspaces.ShellExtension1 on the private bus; the JSON result, if the method has one."""
        r = self._conn.call_sync("dev.agentworkspaces.ShellExtension", "/dev/agentworkspaces/ShellExtension",
                                 "dev.agentworkspaces.ShellExtension1", method,
                                 GLib.Variant(sig, args) if sig else None, None, Gio.DBusCallFlags.NONE, 8000, None)
        v = r.unpack() if r else ()
        return json.loads(v[0]) if v else None

    # ---- synthetic input INSIDE the private shell (virtual devices of its own compositor) ---------------
    def _input(self, js):
        return self.eval("""
          const seat = Clutter.get_default_backend().get_default_seat();
          globalThis.__aw = globalThis.__aw ?? {
            ptr: seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE),
            kbd: seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE)};
          const t = () => GLib.get_monotonic_time();
        """ + js)

    def warm_input(self):
        self._input("return 1")
        time.sleep(0.8)
        self.move(5, 5)
        time.sleep(0.3)
        self.move(6, 6)

    def move(self, x, y, tol=3):
        for _ in range(8):
            self._input(f"__aw.ptr.notify_absolute_motion(t(), {x}, {y}); return 1")
            time.sleep(0.1)
            px, py = self.eval("const [x, y] = global.get_pointer(); return [x, y]")
            if abs(px - x) <= tol and abs(py - y) <= tol:
                return
        raise RuntimeError(f"pointer would not move to {x},{y}; stuck at {px},{py}")

    def click(self, x, y, button=1):
        self.move(x, y)
        self._probe.call_sync("Click", GLib.Variant("(iiu)", (int(x), int(y), button)), Gio.DBusCallFlags.NONE, 10000, None)
        time.sleep(0.15)

    def chord(self, *names):
        """Real key events through Mutter's input pipeline: modifiers pressed in order, the last name is the key,
        everything released in reverse. e.g. chord('Control_L', 'Alt_L', 'Down')."""
        self._probe.call_sync("Press", GLib.Variant("(as)", (list(names),)), Gio.DBusCallFlags.NONE, 10000, None)

    def type_text(self, text, gap=0.04):
        """ASCII text as key events (keyval == code point; no shifting: use lower case)."""
        for ch in text:
            kv = ord(ch)
            self._input(f"__aw.kbd.notify_keyval(t(), {kv}, Clutter.KeyState.PRESSED); "
                        f"__aw.kbd.notify_keyval(t(), {kv}, Clutter.KeyState.RELEASED); return 1")
            time.sleep(gap)

    def key(self, name):
        self.chord(name)

    # ---- state ------------------------------------------------------------------------------------------
    def state(self):
        """Mutter's numbers under `active` / `n` / each window's `ws` (the agent workspace is the last native one), and what the
        Shell and the other extensions see under `shell_active` / `shell_n` / `shell_ws` (your desktops only; -1 = the agent
        workspace). Without the extension (or before the agent workspace exists) the two are the same."""
        return self.eval("""
          const wm = global.workspace_manager;
          const m = Main.extensionManager.lookup('agent-workspaces@agentworkspaces.dev')?.stateObj?.model;
          const nat = ws => (!ws ? -1 : m ? m._native.index.call(ws) : ws.index());
          const wins = global.get_window_actors().map(a => a.meta_window)
            .filter(w => w.get_window_type() === Meta.WindowType.NORMAL)
            .map(w => ({title: w.get_title(), app_id: w.get_gtk_application_id?.() ?? w.get_wm_class(),
                        ws: nat(w.get_workspace()), shell_ws: w.get_workspace()?.index() ?? -1, maximized: w.is_maximized?.() ?? null}));
          const g = new Gio.Settings({schema_id: 'org.gnome.desktop.wm.keybindings'});
          const keys = {};
          for (const k of ['switch-to-workspace-up', 'switch-to-workspace-down', 'move-to-workspace-up', 'move-to-workspace-down', 'switch-to-workspace-left', 'switch-to-workspace-right'])
            keys[k] = g.get_strv(k);
          const wg = global.window_group;
          return {active: nat(wm.get_active_workspace()), n: m ? m._native.count() : wm.n_workspaces, shell_active: wm.get_active_workspace_index(),
                  shell_n: wm.n_workspaces, layout_rows: wm.layout_rows,
                  windows: wins, keys, overview: Main.overview.visible,
                  window_group: {ty: wg.translation_y, tx: wg.translation_x, ry: wg.rotation_angle_y, opacity: wg.opacity},
                  ui_children: Main.uiGroup.get_n_children()};
        """)

    def settings_get(self, schema, key):
        return self.eval(f"return new Gio.Settings({{schema_id: '{schema}'}}).get_value('{key}').deepUnpack();")

    def keyfile_get(self, group, key):
        kf = GLib.KeyFile()
        kf.load_from_file(self.keyfile, GLib.KeyFileFlags.NONE)
        try:
            v = kf.get_value(group, key)
        except GLib.Error:
            return None
        try:
            return list(GLib.Variant.parse(GLib.VariantType("as"), v).unpack())
        except GLib.Error:
            return v

    def ext_call(self, method, uuid):
        return self._conn.call_sync("org.gnome.Shell", "/org/gnome/Shell", "org.gnome.Shell.Extensions", method,
                                    GLib.Variant("(s)", (uuid,)), None, Gio.DBusCallFlags.NONE, SLOW_MS, None)

    def tiling_layouts(self):
        """(entries in Tiling Shell's selected-layouts, desktops the Shell counts): it records one per desktop."""
        return tuple(self.eval("""const x = Main.extensionManager.lookup('tilingshell@ferrarodomenico.com');
          const src = Gio.SettingsSchemaSource.new_from_directory(x.dir.get_child('schemas').get_path(),
                                                                  Gio.SettingsSchemaSource.get_default(), false);
          const st = new Gio.Settings({settings_schema: src.lookup('org.gnome.shell.extensions.tilingshell', false)});
          return [st.get_value('selected-layouts').deepUnpack().length, global.workspace_manager.n_workspaces];"""))

    def ext_state(self, uuid):
        r = self._conn.call_sync("org.gnome.Shell", "/org/gnome/Shell", "org.gnome.Shell.Extensions", "ListExtensions",
                                 None, None, Gio.DBusCallFlags.NONE, 10000, None).unpack()[0]
        return r.get(uuid, {}).get("state")


class FakeService(threading.Thread):
    """STAND-IN for the AgentWorkspaces daemon on the session's private runtime dir: `workspace.list` and
    `workspace.ensure_default`, recording the calls. set_row() also pushes the row to the extension, as the daemon does."""

    def __init__(self, session):
        super().__init__(daemon=True)
        self.s = session
        base = f"{session.rt}/agent-workspaces"
        os.makedirs(base, mode=0o700, exist_ok=True)
        self.path = f"{base}/api.sock"
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(self.path)
        self.srv.listen(8)
        self.calls = []
        self.workspaces = []
        self.mute = False          # True: calls are dropped without an answer
        self.start()

    @staticmethod
    def entry(ws_id, state="running", backend="native"):
        return {"id": ws_id, "name": ws_id, "state": state, "backend": backend}

    def run(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with c, c.makefile("rwb") as f:
                line = f.readline()
                if not line or self.mute:
                    continue
                req = json.loads(line)
                self.calls.append(req["method"])
                if req["method"] == "workspace.list":
                    res = {"workspaces": self.workspaces}
                elif req["method"] == "workspace.ensure_default":
                    # with one that is not native and one that is not running: neither belongs in the agent row
                    self.workspaces = [self.entry("dflt"), self.entry("headless", backend="labwc"),
                                       self.entry("stopped", state="stopped")]
                    res = dict(self.workspaces[0], created=True)
                else:
                    res = {}
                f.write((json.dumps({"v": 2, "id": req.get("id"), "ok": True, "result": res}) + "\n").encode())
                f.flush()

    def set_row(self, *ids):
        self.workspaces = [self.entry(i) for i in ids]
        return self.s.api("SetRow", "(s)", (json.dumps([{"id": i, "name": i} for i in ids]),))
