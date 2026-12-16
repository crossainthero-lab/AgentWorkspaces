#!/usr/bin/python3 -I
"""Acceptance of X11 applications in agent workspaces: the real daemon, real Xwayland, real apps, real GNOME Shell.

One ISOLATED headless GNOME Shell (gnome_session.Session; nothing touches the real session). Covered, with what each app
actually received or drew as the evidence, not that its process started:
  native X11         xclock (pixels in the agent's screenshot), xeyes, xev (the coordinates and keysyms X delivered)
  toolkits           GTK3 that only allows X11, GTK4 on X11, Qt on X11, Chrome on X11, Electron on X11 (--electron DIR)
  GPU                glxinfo / glxgears through Xwayland
  window management  resize, maximize, close by the agent; the titlebar's close button clicked by the agent
  coexistence        a Wayland app and X11 apps in one workspace; X11 apps in two workspaces at once
  you                focus and typing on your desktop unaffected; switching up, typing into an X app yourself
  lifecycle          on-demand start, recovery after the X server is killed, nothing left after workspace.stop

    run_x11.py [--out DIR] [--satellite PATH] [--electron DIR-with-node_modules/.bin/electron]
"""
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [HERE, WT]
from gnome_session import Session, REALISTIC_COPY, REALISTIC_SYSTEM, UUID  # noqa: E402


def opt(flag, default=None):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


E = f"Main.extensionManager.lookup('{UUID}').stateObj"
TICKER = os.path.join(HERE, "fixtures", "ticker.py")
OUT = opt("--out")
SATELLITE = opt("--satellite", shutil.which("xwayland-satellite"))
ELECTRON = opt("--electron")
RESULTS = []
USER = r"""
  const fw = global.display.focus_window; const m = %E%.model;
  return {focus: fw ? `${fw.get_title()}#${fw.get_pid()}` : null, agentActive: m.agentActive,
          active: global.workspace_manager.get_active_workspace_index()};
""".replace("%E%", E)

GTK3 = r"""
import ctypes, sys, gi
ctypes.CDLL('libgdk-3.so.0').gdk_set_allowed_backends(b'x11')   # before the import: PyGObject initialises GDK there
gi.require_version('Gdk', '3.0'); gi.require_version('Gtk', '3.0')
from gi.repository import Gdk, Gtk
log = open(sys.argv[1], 'a', buffering=1)
w = Gtk.Window(title='GTK3 X11 only'); w.set_default_size(480, 160)
e = Gtk.Entry(); e.connect('changed', lambda e: log.write('text %r\n' % e.get_text()))
w.add(e); w.connect('destroy', Gtk.main_quit); w.show_all(); e.grab_focus()
log.write('backend %s\n' % type(Gdk.Display.get_default()).__name__)
Gtk.main()
"""


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"   [{detail}]" if detail else ""), flush=True)


def read(path):
    try:
        return open(path, errors="replace").read()
    except FileNotFoundError:
        return ""


def main():
    if not SATELLITE:
        print("xwayland-satellite not found: pass --satellite PATH")
        return 2
    s = Session(monitors=("1920x1080",), copy_extensions=REALISTIC_COPY, enable_extensions=REALISTIC_SYSTEM,
                dump_user_settings=True,
                extra_keyfile="[org/gnome/mutter]\ndynamic-workspaces=true\n",
                own_settings="[org/gnome/shell/extensions/agent-workspaces]\ntest-hooks=true\n")
    tmp = os.path.join(s.base, "t")
    os.makedirs(tmp, mode=0o700)
    out = OUT or tmp
    os.makedirs(out, exist_ok=True)
    xtmp = os.environ.get("AW_X11_TMP") or "/tmp"
    try:
        s.start()
        s.eval("Main.overview.hide(); return 1")
        time.sleep(1.5)
        user_log = os.path.join(tmp, "user.log")
        s.launch([sys.executable, TICKER, user_log], "user-ticker.log")
        Session.wait(lambda: s.eval("return global.get_window_actors().some(a => a.meta_window.get_title() === 'Ticker')"), 20, 0.2)
        time.sleep(1.0)
        s.eval("""const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Ticker');
                  w.activate(global.get_current_time()); return 1""")
        time.sleep(0.8)
        s.warm_input()
        uw = s.eval("""const r = global.display.focus_window.get_frame_rect(); return [r.x, r.y, r.width, r.height]""")
        s.click(uw[0] + uw[2] // 2, uw[1] + 114)
        time.sleep(0.3)
        before = s.eval(USER)

        base = os.path.join(s.rt, "agent-workspaces")
        os.makedirs(base, mode=0o700, exist_ok=True)
        denv = {k: v for k, v in s.env.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY")}
        denv.update(PYTHONPATH=WT, AW_BASE_DIR=base, AW_SHELL_BUS=s.env["DBUS_SESSION_BUS_ADDRESS"],
                    AW_XWAYLAND_SATELLITE=SATELLITE)
        daemon = subprocess.Popen([sys.executable, "-m", "aw.daemon"], cwd=WT, env=denv, stdin=subprocess.DEVNULL,
                                  stdout=open(os.path.join(tmp, "daemon.log"), "ab"), stderr=subprocess.STDOUT,
                                  start_new_session=True)
        s.apps.append(daemon)
        assert Session.wait(lambda: os.path.exists(base + "/api.sock"), 15)
        os.environ["AW_BASE_DIR"] = base
        from aw.client import ApiError, Client
        c = Client(base, autostart=False, timeout=60)

        r = c.call("workspace.ensure_default")
        ws = r["name"]

        def summary(name=ws):
            return next(w for w in c.call("workspace.list")["workspaces"] if w["name"] == name)

        def windows(name=ws):
            for attempt in range(4):        # a shell busy starting a browser can miss one D-Bus deadline
                try:
                    return c.call("window.list", workspace=name)["windows"]
                except ApiError as e:
                    if e.code != "E_SHELL" or attempt == 3:
                        raise
                    time.sleep(1.0)

        def open_app(argv, name=ws, match=None, timeout=25):
            """Launch and wait for a NEW window on the agent workspace. Returns (window or None, seconds)."""
            seen = {w["id"] for w in windows(name)}
            t0 = time.monotonic()
            c.call("workspace.launch", workspace=name, argv=argv)
            found = []

            def look():
                found[:] = [w for w in windows(name) if w["id"] not in seen and (match is None or match(w))]
                return found
            Session.wait(look, timeout, 0.1)
            dt = time.monotonic() - t0
            if found:
                time.sleep(1.0)
                found[:] = [w for w in windows(name) if w["id"] == found[0]["id"]] or found
            return (found[0] if found else None), dt

        def close_all(name=ws):
            for _ in range(3):
                left = windows(name)
                if not left:
                    return
                for w in left:
                    try:
                        c.call("window.action", workspace=name, window=w["id"], action="close")
                    except Exception:  # noqa: BLE001
                        pass
                Session.wait(lambda: not windows(name), 4, 0.2)

        def run(cmd, name=ws, timeout=30):
            j = c.call("exec.run", workspace=name, argv=["sh", "-c", cmd], wait=timeout)
            st = c.call("exec.status", workspace=name, job=j["job"], wait=timeout)
            return st.get("exit_code"), st.get("output") or ""

        def focus(w, name=ws):
            c.call("window.action", workspace=name, window=w["id"], action="focus")
            time.sleep(0.4)

        def click(x, y, name=ws):
            c.call("input.click", workspace=name, x=x, y=y)
            time.sleep(0.4)

        def type_(text, name=ws):
            c.call("input.type", workspace=name, text=text)
            time.sleep(0.8)

        def on_demand():
            return summary()["x11"]

        T = "[x11]"
        st = on_demand()
        check(f"{T} a new workspace has its own display, and no X server yet", st["state"] == "on demand", json.dumps(st))
        disp = st["display"]
        code, o = run('echo "$DISPLAY $XAUTHORITY"')
        check(f"{T} agent terminals get that DISPLAY and the workspace's own XAUTHORITY", o.startswith(disp + " " + base), o.strip())

        # ---- native X11, first client starts the server
        w, cold = open_app(["xclock", "-bg", "#ff0000", "-geometry", "400x400"])
        check(f"{T} xclock opens on the agent workspace (first X client: the server starts on demand)",
              w and w["on_agent_workspace"], f"{cold:.2f} s")
        check(f"{T} the display reports running", on_demand()["state"] == "running")
        if w:
            g = w["geometry"]
            shot = c.call("screen.screenshot", workspace=ws)
            png = os.path.join(out, "x11-xclock.png")
            import base64
            data = base64.b64decode(shot["base64"]) if "base64" in shot else open(shot["path"], "rb").read()
            open(png, "wb").write(data)
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
            pb = GdkPixbuf.Pixbuf.new_from_file(png)
            px, py = g["x"] + 12, g["y"] + g["height"] - 12
            i = py * pb.get_rowstride() + px * pb.get_n_channels()
            rgb = tuple(pb.get_pixels()[i:i + 3])
            check(f"{T} screenshot: the agent sees what xclock drew (red background at its corner)",
                  rgb[0] > 200 and rgb[1] < 60 and rgb[2] < 60, str(rgb))
        w2, warm = open_app(["xeyes"])
        check(f"{T} xeyes opens beside it on the running server", w2 and len(windows()) == 2, f"{warm:.2f} s")
        close_all()
        check(f"{T} window.action close closes X11 windows", not windows())

        # ---- mouse and keyboard, as X saw them
        xev_log = os.path.join(tmp, "xev.log")
        w, _ = open_app(["sh", "-c", f"exec stdbuf -oL xev -geometry 600x500 -event button -event keyboard > {xev_log}"])
        check(f"{T} xev opens", w)
        if w:
            g = w["geometry"]
            bar = g["height"] - 500
            click(g["x"] + 100, g["y"] + bar + 100)
            type_("aZ")
            txt = read(xev_log)
            check(f"{T} the agent's click arrives at the pixel it aimed at (titlebar accounted for)",
                  "(100,100)" in txt, f"titlebar {bar}px; " + " ".join(l.strip() for l in txt.splitlines() if "root:" in l)[:200])
            check(f"{T} the agent's typing arrives as X keysyms, with Shift", "keysym 0x61, a" in txt and "keysym 0x5a, Z" in txt)
            res = c.call("window.set_geometry", workspace=ws, window=w["id"], width=800, height=625)
            time.sleep(1.0)
            code, info = run("xwininfo -name 'Event Tester'")
            check(f"{T} window.set_geometry resizes the X window itself", "Width: 800" in info, " ".join(info.split())[-260:])
            res = c.call("window.action", workspace=ws, window=w["id"], action="maximize")
            time.sleep(1.0)
            mx = next(x for x in windows() if x["id"] == w["id"])
            check(f"{T} window.action maximize", mx["maximized"], json.dumps(mx["geometry"]))
            c.call("window.action", workspace=ws, window=w["id"], action="unmaximize")
            time.sleep(1.2)
            g = next(x for x in windows() if x["id"] == w["id"])["geometry"]
            if bar > 0:
                click(g["x"] + g["width"] - bar // 2, g["y"] + bar // 2)
                gone = Session.wait(lambda: not windows(), 6, 0.2)
                check(f"{T} the agent clicks the close button in the X window's titlebar", gone)
        close_all()

        # ---- toolkits
        gtk3 = os.path.join(tmp, "gtk3.py")
        open(gtk3, "w").write(GTK3)
        glog = os.path.join(tmp, "gtk3.log")
        w, _ = open_app([sys.executable, gtk3, glog])
        check(f"{T} a GTK3 app that only supports X11 opens with no flags or wrappers", w and "X11Display" in read(glog), read(glog)[:120])
        if w:
            focus(w)
            type_("gtk3 works")
            check(f"{T} GTK3/X11 takes the agent's typing", "text 'gtk3 works'" in read(glog), read(glog)[-160:])
        close_all()

        tlog = os.path.join(tmp, "gtk4.log")
        w, _ = open_app(["env", "GDK_BACKEND=x11", sys.executable, TICKER, tlog])
        check(f"{T} GTK4 on X11 opens", w)
        if w:
            focus(w)
            g = w["geometry"]
            click(g["x"] + g["width"] // 2, g["y"] + 114)
            type_("gtk4")
            check(f"{T} GTK4/X11 takes the agent's click and typing", "gtk4" in read(tlog), read(tlog)[-160:])
        close_all()

        if shutil.which("kdialog"):
            qlog = os.path.join(tmp, "qt.log")
            w, _ = open_app(["sh", "-c", f"QT_QPA_PLATFORM=xcb exec kdialog --title QtX11 --inputbox 'type' > {qlog}"])
            check(f"{T} Qt on X11 opens (kdialog, xcb)", w)
            if w:
                focus(w)
                type_("qt works")
                c.call("input.key", workspace=ws, combo="Return")
                ok = Session.wait(lambda: "qt works" in read(qlog), 8, 0.2)
                check(f"{T} Qt/X11 takes the agent's typing and Return", ok, read(qlog)[:120])
            close_all()
        else:
            print("SKIP Qt: kdialog is not installed")

        page = os.path.join(tmp, "page.html")
        open(page, "w").write("""<title>ready</title><body style='margin:0'><input autofocus style='width:100vw;height:100vh'
            oninput='document.title="typed:"+this.value'>""")
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        if chrome:
            w, _ = open_app([chrome, "--ozone-platform=x11", "--no-first-run", "--no-default-browser-check",
                             "--password-store=basic", f"--user-data-dir={tmp}/chrome", "file://" + page], timeout=40,
                            match=lambda x: "ready" in (x["title"] or ""))
            check(f"{T} Chromium in X11 mode opens", w)
            if w:
                time.sleep(2.0)
                g = w["geometry"]
                click(g["x"] + g["width"] // 2, g["y"] + g["height"] * 3 // 4)
                type_("chromex")
                ok = Session.wait(lambda: any("typed:chromex" in (x["title"] or "") for x in windows()), 10, 0.3)
                check(f"{T} Chromium/X11 takes the agent's click and typing", ok, str([x["title"] for x in windows()]))
            close_all()
        else:
            print("SKIP Chromium: not installed")

        if ELECTRON:
            app = os.path.join(tmp, "electron-app")
            os.makedirs(app)
            elog = os.path.join(tmp, "electron.log")
            open(os.path.join(app, "package.json"), "w").write('{"name":"awx11","main":"main.js"}')
            open(os.path.join(app, "main.js"), "w").write(
                "const {app, BrowserWindow} = require('electron');\n"
                "app.whenReady().then(() => { const w = new BrowserWindow({width: 700, height: 500});\n"
                "  w.on('page-title-updated', (e, t) => console.log('title', t));\n"
                f"  w.loadFile({json.dumps(page)}); }});\napp.on('window-all-closed', () => app.quit());\n")
            exe = os.path.join(ELECTRON, "node_modules", ".bin", "electron")
            w, _ = open_app(["sh", "-c", f"exec {shlex.quote(exe)} {shlex.quote(app)} --ozone-platform=x11 --no-sandbox "
                             f"--user-data-dir={tmp}/electron-data > {elog} 2>&1"], timeout=40)
            check(f"{T} Electron in X11 mode opens", w, read(elog)[-300:])
            if w:
                time.sleep(3.0)
                focus(w)
                g = next(x for x in windows() if x["id"] == w["id"])["geometry"]
                click(g["x"] + g["width"] // 2, g["y"] + g["height"] * 3 // 4)
                type_("electronx")
                ok = Session.wait(lambda: "typed:electronx" in read(elog), 10, 0.3)
                check(f"{T} Electron/X11 takes the agent's click and typing", ok, read(elog)[-300:])
            close_all()
        else:
            print("SKIP Electron: pass --electron DIR")

        # ---- GPU
        code, info = run("glxinfo -B")
        rend = next((l.strip() for l in info.splitlines() if "renderer string" in l), info[-300:])
        check(f"{T} OpenGL through Xwayland is direct rendering", code == 0 and "direct rendering: Yes" in info, rend)
        check(f"{T} OpenGL through Xwayland is hardware accelerated", "Accelerated: yes" in info, rend)
        w, _ = open_app(["glxgears"])
        check(f"{T} glxgears opens on the agent workspace", w)
        close_all()

        # ---- Wayland and X11 side by side, and you undisturbed meanwhile
        wl_log = os.path.join(tmp, "wl.log")
        a, _ = open_app([sys.executable, TICKER, wl_log])
        xev_log = os.path.join(tmp, "xev2.log")
        b, _ = open_app(["sh", "-c", f"exec stdbuf -oL xev -geometry 500x400 -event button -event keyboard > {xev_log}"])
        check(f"{T} a Wayland app and an X11 app run side by side in one workspace", a and b and len(windows()) == 2)
        now = s.eval(USER)
        check(f"{T} opening X11 apps: your focus and desktop unchanged", now == before, f"{before} -> {now}")
        s.type_text("mine")
        time.sleep(0.8)
        check(f"{T} opening X11 apps: what you type goes to your window", "text 'mine'" in read(user_log), read(user_log)[-120:])
        check(f"{T} opening X11 apps: none of it reached the X app", "KeyPress" not in read(xev_log))
        if a and b:
            focus(b)
            type_("x")
            focus(a)
            g = a["geometry"]
            click(g["x"] + g["width"] // 2, g["y"] + 114)
            type_("w")
            check(f"{T} the agent's keys follow its focus between X11 and Wayland",
                  "keysym 0x78, x" in read(xev_log) and "keysym 0x77, w" not in read(xev_log) and "w" in read(wl_log))
            check(f"{T} agent input to X11 apps: your focus and desktop unchanged", s.eval(USER) == before)

        # ---- a second agent at the same time
        r2 = c.call("workspace.create", name="second", agent_kind="other")
        ws2 = "second"
        d2 = summary(ws2)["x11"]
        check(f"{T} a second workspace gets a different display", d2.get("display") and d2["display"] != disp, json.dumps(d2))
        xev_b = os.path.join(tmp, "xev-second.log")
        wb, _ = open_app(["sh", "-c", f"exec stdbuf -oL xev -name SecondAgent -geometry 500x400 -event keyboard > {xev_b}"], name=ws2)
        check(f"{T} its X11 window is listed in its workspace only",
              wb and not any(x["title"] == "SecondAgent" for x in windows()), str([x["title"] for x in windows()]))
        if wb and b:
            focus(wb, ws2)
            type_("q", ws2)
            focus(b)
            type_("k")
            t1, t2 = read(xev_log), read(xev_b)
            check(f"{T} two agents type into their own X11 apps at once, nothing crosses",
                  "keysym 0x71, q" in t2 and "keysym 0x6b, k" in t1 and "keysym 0x71, q" not in t1 and "keysym 0x6b, k" not in t2)
        code, o = run(f"DISPLAY={disp} xwininfo -root", name=ws2)
        check(f"{T} one agent's cookie does not open the other agent's display", code != 0, o.strip()[:160])
        close_all(ws2)
        c.call("workspace.destroy", workspace=ws2)
        check(f"{T} deleting that workspace removes its display socket and lock",
              not os.path.exists(f"{xtmp}/.X11-unix/X{d2['display'][1:]}") and not os.path.exists(f"{xtmp}/.X{d2['display'][1:]}-lock"))

        # ---- switching up to it
        if b:
            focus(b)
            s.chord("Control_L", "Alt_L", "Up")
            Session.wait(lambda: s.eval(f"return {E}.model.agentActive && !{E}._transition?.running"), 10, 0.2)
            time.sleep(0.8)
            check(f"{T} Ctrl+Alt+Up with X11 windows open: you are on the agent workspace", s.eval(USER)["agentActive"])
            s.eval("""const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Event Tester');
                      w.activate(global.get_current_time()); return 1""")
            time.sleep(0.8)
            s.type_text("h")
            ok = Session.wait(lambda: "keysym 0x68, h" in read(xev_log), 6, 0.2)
            check(f"{T} up there you type into the agent's X11 app with the real keyboard", ok)
            s.shot(os.path.join(out, "x11-in-the-agent-workspace.png"))
            s.chord("Control_L", "Alt_L", "Down")
            Session.wait(lambda: not s.eval(f"return {E}.model.agentActive"), 8, 0.2)
            time.sleep(1.0)
            down = s.eval(USER)
            check(f"{T} Ctrl+Alt+Down: back on your desktop with your window focused", down == before, json.dumps(down))

        # ---- recovery
        close_all()
        relay_pid = None
        for p in os.listdir("/proc"):
            if p.isdigit():
                try:
                    argv = open(f"/proc/{p}/cmdline", "rb").read().split(b"\0")
                except OSError:
                    continue
                if os.fsencode(SATELLITE) == argv[0] and os.fsencode(disp) in argv:
                    relay_pid = int(p)
        check(f"{T} exactly this workspace's X server is running", relay_pid)
        if relay_pid:
            os.kill(relay_pid, signal.SIGKILL)
            Session.wait(lambda: on_demand()["state"] == "on demand", 8, 0.2)
            time.sleep(1.5)
            w, again = open_app(["xclock"])
            check(f"{T} after the X server is killed, the next X11 app starts it again", w, f"{again:.2f} s; {json.dumps(on_demand())}")

        c.call("workspace.stop", workspace=ws)
        time.sleep(2.0)
        check(f"{T} workspace.stop leaves no display socket or lock behind",
              not os.path.exists(f"{xtmp}/.X11-unix/X{disp[1:]}") and not os.path.exists(f"{xtmp}/.X{disp[1:]}-lock"))
        errs = s.shell_errors()
        check(f"{T} no GNOME Shell JS errors", not errs, errs[0][:300] if errs else "")
    finally:
        try:
            print("--- daemon log (tail) ---")
            print(read(os.path.join(tmp, "daemon.log"))[-1500:])
        except OSError:
            pass
        s.stop()
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed")
    for n in bad:
        print("  FAILED:", n)
    return 1 if bad else 0


sys.exit(main())
