#!/usr/bin/python3 -I
"""Logging out and in again, with the AgentWorkspaces service kept running (user lingering, as on the developer's machine).

One ISOLATED headless GNOME Shell (gnome_session.Session: private buses, private HOME, nothing touches the real session)
with the developer's extension set. "Logging out" ends GNOME Shell only, as a real logout does: its Wayland clients go with
it, while the user's bus and user services (here: the private session bus, the daemon and its relay) keep running.
"Logging in" starts a new GNOME Shell on the same runtime dir, display name and settings.

    run_relogin.py [--out DIR]

Checks: before; while logged out (the agent's calls fail cleanly, the service stays up); after logging in (GNOME's
keybindings are as they were, the agent desktop is above the row again, the same native
workspace takes a new app onto it without touching your focus, agent input and capture work, up and down work).
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [HERE, WT]
from gnome_session import Session, REALISTIC_COPY, REALISTIC_SYSTEM, UUID, DISPLAY_NAME  # noqa: E402

E = f"Main.extensionManager.lookup('{UUID}').stateObj"
TICKER = os.path.join(HERE, "fixtures", "ticker.py")
OUT = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else None
RESULTS = []
T = "[relogin]"


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"   [{detail}]" if detail else ""), flush=True)


LAYER = f"""const m = {E}.model; const wm = global.workspace_manager;
  return {{n: wm.n_workspaces, native: m._native.count(), agentLast: !!m.agent && m._native.index.call(m.agent) === m._native.count() - 1,
           agentActive: m.agentActive, active: wm.get_active_workspace_index(),
           focus: global.display.focus_window?.get_title() ?? null,
           onAgent: global.get_window_actors().map(a => a.meta_window).filter(w => w.get_workspace() === m.agent).map(w => w.get_title())}};"""


GNOME_KEYS = {"switch-to-workspace-up": ["<Control><Alt>Up"], "switch-to-workspace-down": ["<Control><Alt>Down"],
              "move-to-workspace-up": ["<Control><Shift><Alt>Up"], "move-to-workspace-down": ["<Control><Shift><Alt>Down"]}


def keys(s):
    return {k: s.settings_get("org.gnome.desktop.wm.keybindings", k) for k in GNOME_KEYS}


def untouched(s):
    """GNOME's keys as they were, and nothing recorded as taken from them"""
    return keys(s) == GNOME_KEYS and s.eval(f"return {E}._settings.get_string('backup')") == ""


def your_window(s, log):
    s.launch([sys.executable, TICKER, log], "user-ticker.log")
    Session.wait(lambda: s.eval("return global.get_window_actors().some(a => a.meta_window.get_title() === 'Ticker')"), 20, 0.2)
    time.sleep(1.0)
    s.eval("""const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Ticker');
              w.activate(global.get_current_time()); return 1""")
    time.sleep(0.5)


def login(s):
    """A new GNOME Shell on the same runtime dir, display name, settings and session bus (what logging in gives)."""
    cmd = ["gnome-shell", "--headless", "--wayland", "--no-x11", "--wayland-display", DISPLAY_NAME] + \
          [a for m in s.monitors for a in ("--virtual-monitor", m)]
    s.shell = s._spawn(cmd, s.env, s.log)
    s._connect(45)
    s.warm_input()
    s.eval("Main.overview.hide(); return 1")
    time.sleep(1.5)


def main():
    s = Session(monitors=("1920x1080",), copy_extensions=REALISTIC_COPY, enable_extensions=REALISTIC_SYSTEM,
                dump_user_settings=True,
                extra_keyfile="[org/gnome/mutter]\nworkspaces-only-on-primary=false\ndynamic-workspaces=true\n",
                own_settings="[org/gnome/shell/extensions/agent-workspaces]\ntest-hooks=true\n")
    tmp = os.path.join(s.base, "t")
    os.makedirs(tmp, mode=0o700)
    out = OUT or tmp
    os.makedirs(out, exist_ok=True)
    try:
        s.start()
        s.eval("Main.overview.hide(); return 1")
        time.sleep(1.5)
        your_window(s, os.path.join(tmp, "user1.log"))

        base = os.path.join(s.rt, "agent-workspaces")
        os.makedirs(base, mode=0o700, exist_ok=True)
        denv = {k: v for k, v in s.env.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
        denv.update(PYTHONPATH=WT, AW_BASE_DIR=base, AW_SHELL_BUS=s.env["DBUS_SESSION_BUS_ADDRESS"], AW_DEFAULT_ENV="host")
        daemon = subprocess.Popen([sys.executable, "-m", "aw.daemon"], cwd=WT, env=denv, stdin=subprocess.DEVNULL,
                                  stdout=open(os.path.join(tmp, "daemon.log"), "ab"), stderr=subprocess.STDOUT,
                                  start_new_session=True)
        s.apps.append(daemon)
        assert Session.wait(lambda: os.path.exists(base + "/api.sock"), 15)
        os.environ["AW_BASE_DIR"] = base
        from aw.client import Client, ApiError
        c = Client(base, autostart=False, timeout=60)

        ws = c.call("workspace.ensure_default")["name"]
        # every painted frame from here on: is a window of the agent's ever to be seen on your desktop?
        s.eval("""globalThis.__awSeen = [];
          const m = Main.extensionManager.lookup('%s').stateObj;
          globalThis.__awPaint = global.stage.connect('after-paint', () => {
            for (const a of global.get_window_actors()) {
              if (m.desktop.isAgentWindow(a.meta_window) && !m.model.agentActive && a.visible && a.opacity > 0 &&
                  a.meta_window.located_on_workspace(global.workspace_manager.get_active_workspace()))
                globalThis.__awSeen.push([a.meta_window.get_title(), a.opacity]);
            }
          }); return 1;""" % UUID)
        c.call("workspace.launch", workspace=ws, argv=[sys.executable, TICKER, os.path.join(tmp, "agent1.log")])
        Session.wait(lambda: c.call("window.list", workspace=ws)["windows"], 20, 0.3)
        # it is on your workspace, transparent, until its first frame; then it goes up
        Session.wait(lambda: s.eval(LAYER)["onAgent"] == ["Ticker"], 15, 0.3)
        time.sleep(1.0)
        seen = s.eval("global.stage.disconnect(globalThis.__awPaint); return globalThis.__awSeen.slice(0, 5);")
        check(f"{T} before: no painted frame showed the agent's window on your desktop while it was on its way up",
              seen == [], json.dumps(seen))
        st = s.eval(LAYER)
        check(f"{T} before: the agent's app is on the agent workspace, you are on your desktop with your window focused",
              st["onAgent"] == ["Ticker"] and not st["agentActive"] and st["focus"] == "Ticker" and st["agentLast"], json.dumps(st))
        check(f"{T} before: GNOME's keybindings are untouched while the extension is enabled", untouched(s), json.dumps(keys(s)))

        # ---- log out: GNOME Shell ends; its clients go with it; the user's bus and services stay
        s.shell.terminate()
        try:
            s.shell.wait(15)
        except subprocess.TimeoutExpired:
            s.shell.kill()
            s.shell.wait(5)
        time.sleep(2.0)
        try:
            c.call("screen.screenshot", workspace=ws, inline=True)
            err = None
        except ApiError as e:
            err = e.code
        apps = c.call("workspace.status", workspace=ws)["apps"]
        check(f"{T} logged out: the agent's app went with the session, the service is still up and says the screen is not there",
              daemon.poll() is None and err in ("E_NO_SHELL", "E_SHELL") and not any(a["running"] for a in apps),
              f"screenshot error={err}, apps running={[a['running'] for a in apps]}")

        # ---- log in again
        login(s)
        check(f"{T} after logging in the extension is active", s.ext_state(UUID) == 1)
        st = s.eval(LAYER)
        check(f"{T} after logging in the agent workspace is above your desktops again (the Shell counts {st['n']}, Mutter {st['native']}, the agent workspace last), and you are on a desktop",
              st["native"] == st["n"] + 1 and st["agentLast"] and not st["agentActive"], json.dumps(st))
        check(f"{T} after logging in GNOME's keybindings are still untouched", untouched(s), json.dumps(keys(s)))
        your_window(s, os.path.join(tmp, "user2.log"))
        before = s.eval(LAYER)

        lst = {w["name"]: w for w in c.call("workspace.list")["workspaces"]}
        check(f"{T} the service kept the agent desktop as a running native workspace", lst.get(ws, {}).get("backend") == "native" and
              lst.get(ws, {}).get("state") == "running", json.dumps({k: lst.get(ws, {}).get(k) for k in ("backend", "state")}))
        agent_log = os.path.join(tmp, "agent2.log")
        c.call("workspace.launch", workspace=ws, argv=[sys.executable, TICKER, agent_log])
        Session.wait(lambda: c.call("window.list", workspace=ws)["windows"], 20, 0.3)
        time.sleep(1.2)
        st = s.eval(LAYER)
        check(f"{T} a new app the agent launches goes to the agent workspace of the new session; your window keeps the keyboard",
              st["onAgent"] == ["Ticker"] and st["focus"] == before["focus"] == "Ticker" and not st["agentActive"], json.dumps(st))
        w = c.call("window.list", workspace=ws)["windows"][0]
        g = w["geometry"]
        c.call("input.click", workspace=ws, x=g["x"] + g["width"] // 2, y=g["y"] + 114)
        c.call("input.type", workspace=ws, text="after login")
        time.sleep(0.6)
        typed = open(agent_log).read() if os.path.exists(agent_log) else ""
        shot = c.call("screen.screenshot", workspace=ws, path=os.path.join(out, "relogin-agent-screen.png"))
        check(f"{T} agent input and screen capture work through the new shell",
              "'after login'" in typed and shot.get("width") == 1920, f"typed={typed.strip()[-60:]!r} shot={shot.get('width')}x{shot.get('height')}")
        s.chord("Control_L", "Alt_L", "Up")
        Session.wait(lambda: s.eval(LAYER)["agentActive"], 8, 0.1)
        time.sleep(0.8)
        s.shot(os.path.join(out, "relogin-in-the-agent-workspace.png"))
        up = s.eval(LAYER)
        s.chord("Control_L", "Alt_L", "Down")
        Session.wait(lambda: not s.eval(LAYER)["agentActive"], 8, 0.1)
        time.sleep(0.8)
        down = s.eval(LAYER)
        check(f"{T} Ctrl+Alt+Up and Down work in the new session (down: your window has the keyboard again)",
              up["agentActive"] and not down["agentActive"] and down["focus"] == "Ticker", json.dumps({"up": up, "down": down}))
        # ---- the screen locked while the agent works (GNOME keeps this extension running on the lock screen)
        # what GNOME's screen shield does when it locks (the headless harness has no shield): the unlock-dialog mode, in
        # which GNOME disables every extension that does not declare it (the test probe declares it, to keep driving)
        s.eval("Main.sessionMode.pushMode('unlock-dialog'); return 1")
        locked = Session.wait(lambda: s.eval("return Main.sessionMode.isLocked"), 10, 0.2)
        n_before = len(c.call("window.list", workspace=ws)["windows"])
        c.call("workspace.launch", workspace=ws, argv=[sys.executable, os.path.join(HERE, "standin_app.py"), "Opened while locked",
                                                      "dev.agentworkspaces.TestLocked"])
        Session.wait(lambda: len(c.call("window.list", workspace=ws)["windows"]) > n_before, 20, 0.3)
        time.sleep(1.0)
        during = {"state": s.ext_state(UUID), "locked": s.eval("return Main.sessionMode.isLocked"),
                  "others": {u: s.ext_state(u) for u in ("ubuntu-dock@ubuntu.com", "desktop-cube@schneegans.github.com")}}
        s.eval("Main.sessionMode.popMode('unlock-dialog'); return 1")
        Session.wait(lambda: not s.eval("return Main.sessionMode.isLocked"), 10, 0.2)
        time.sleep(1.5)
        st = s.eval(LAYER)
        check(f"{T} screen locked: the extension stays on; an app the agent opens meanwhile is on the agent workspace after unlocking, and your window has the keyboard",
              locked and during["state"] == 1 and during["locked"] and "Opened while locked" in st["onAgent"] and st["focus"] == "Ticker" and
              not st["agentActive"], json.dumps({"during": during, **st}))
        s.shot(os.path.join(out, "relogin-after-unlock.png"))
        lines = open(s.log, errors="replace").read().splitlines()
        errs, foreign = [], []
        for i, l in enumerate(lines):
            if "JS ERROR" in l or "Gjs-CRITICAL" in l:
                ctx = " | ".join(x.strip() for x in lines[i:i + 6])
                (errs if "agent-workspaces@" in ctx or "AgentWorkspaces" in ctx else foreign).append(ctx[:900])
        gnome_ibus = [f for f in foreign if "ui/ibusCandidatePopup.js" in f]
        if gnome_ibus:
            print(f"info: {len(gnome_ibus)} errors from GNOME's own ibusCandidatePopup (disposed while the first shell exits)")
        for f in foreign:
            if f not in gnome_ibus:
                print("info: another extension's error:", f)
        check(f"{T} no JS errors from this extension in either session", not errs, "; ".join(errs[:2]))
    finally:
        s.stop()
    bad = [m for m, ok in RESULTS if not ok]
    print(f"{len(RESULTS) - len(bad)}/{len(RESULTS)} passed" + (f"; FAILED: {bad}" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
