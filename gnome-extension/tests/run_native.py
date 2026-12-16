#!/usr/bin/python3 -I
"""Acceptance of the NATIVE agent workspace: the real daemon, a native workspace, real apps as GNOME windows.

One ISOLATED headless GNOME Shell (gnome_session.Session: private buses, private HOME, input through the shell's own virtual
devices; nothing touches the real session) with the developer's extension set (Desktop Cube, Tiling Shell, Blur my Shell,
Just Perfection, User Themes, Ubuntu Dock; their settings read once into a private keyfile) and the developer's monitor
layout (two 3440x1440 monitors, workspaces on all monitors, dynamic workspaces). The daemon runs from this checkout with a
private base dir and talks to the isolated shell's extension over the isolated session bus.

Requirements covered (one check each; screenshots of every visible state go to --out):
  native rendering   the agent's apps are GNOME windows on the agent workspace at full resolution, with the wallpaper,
                     top bar and dock of a desktop; screen.screenshot returns the agent screen at native size
  no disturbance     launching, typing, clicking and window management by the agent leave your focus, your pointer, your
                     workspace and your notifications alone, while you keep typing into your own window
  native WM          you can enter, use the agent's window with the real keyboard/pointer, tile it (Super+Left); the agent's
                     move/resize/maximize use Mutter
  organisation       an agent app stays on the agent workspace; dragging it out in the overview moves it to your desktop,
                     where it stays and the agent no longer drives it
  overview/switcher  the agent desktop above the row, its diamond in the pill above the dots, the vertical slide
  lifecycle          workspace.stop closes the agent's apps; the agent workspace stays

    run_native.py [--out DIR] [--monitors 3440x1440,3440x1440]
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [HERE, WT]
from gnome_session import Session, REALISTIC_COPY, REALISTIC_SYSTEM, UUID  # noqa: E402

E = f"Main.extensionManager.lookup('{UUID}').stateObj"
TICKER = os.path.join(HERE, "fixtures", "ticker.py")
RESULTS = []
OUT = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else None
MONITORS = tuple((sys.argv[sys.argv.index("--monitors") + 1] if "--monitors" in sys.argv else "3440x1440,3440x1440").split(","))


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"   [{detail}]" if detail else ""), flush=True)


HAS_DOCK = os.path.isdir("/usr/share/gnome-shell/extensions/ubuntu-dock@ubuntu.com")
DOCK = """const m = await import('file:///usr/share/gnome-shell/extensions/ubuntu-dock@ubuntu.com/docking.js');
           return m.DockManager.allDocks.map(d => !!d._intellihide.getOverlapStatus())[0] ?? null;"""
USER = r"""
  const [x, y] = global.get_pointer(); const fw = global.display.focus_window; const m = %E%.model;
  return {focus: fw ? `${fw.get_title()}#${fw.get_pid()}` : null, agentActive: m.agentActive,
          active: global.workspace_manager.get_active_workspace_index(), n: global.workspace_manager.n_workspaces,
          pointer: [x, y], sources: Main.messageTray.getSources().map(s => s.title)};
""".replace("%E%", E)


def log_lines(path):
    try:
        return open(path).read().strip().splitlines()
    except FileNotFoundError:
        return []


def main():
    def shot(s, name):
        s.shot(os.path.join(out, name))

    s = Session(monitors=MONITORS, copy_extensions=REALISTIC_COPY, enable_extensions=REALISTIC_SYSTEM,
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
        T = "[native]"
        # your own window on desktop 1, with the keyboard
        user_log = os.path.join(tmp, "user.log")
        s.launch([sys.executable, TICKER, user_log], "user-ticker.log")
        Session.wait(lambda: s.eval("return global.get_window_actors().some(a => a.meta_window.get_title() === 'Ticker')"), 20, 0.2)
        time.sleep(1.0)
        s.launch([sys.executable, os.path.join(HERE, "standin_app.py"), "Personal 2", "dev.agentworkspaces.TestPersonal2"], "p2.log")
        Session.wait(lambda: s.eval("return global.get_window_actors().some(a => a.meta_window.get_title() === 'Personal 2')"), 20, 0.2)
        time.sleep(0.8)
        s.eval("""global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Personal 2').change_workspace_by_index(1, false);
                  return 1""")
        time.sleep(0.8)
        s.eval("""global.workspace_manager.get_workspace_by_index(0).activate(global.get_current_time());
                  const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Ticker');
                  w.activate(global.get_current_time()); return 1""")
        time.sleep(0.8)
        s.warm_input()
        uw = s.eval("""const w = global.display.focus_window; const r = w.get_frame_rect(); return [r.x, r.y, r.width, r.height]""")
        s.click(uw[0] + uw[2] // 2, uw[1] + 114)      # your text field
        time.sleep(0.3)
        before = s.eval(USER)

        # the daemon (this checkout), private base dir, the isolated shell's bus
        base = os.path.join(s.rt, "agent-workspaces")
        os.makedirs(base, mode=0o700, exist_ok=True)
        denv = {k: v for k, v in s.env.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
        # AW_DEFAULT_ENV=host: the app runs as an ordinary process of this private session
        denv.update(PYTHONPATH=WT, AW_BASE_DIR=base, AW_SHELL_BUS=s.env["DBUS_SESSION_BUS_ADDRESS"], AW_DEFAULT_ENV="host")
        daemon = subprocess.Popen([sys.executable, "-m", "aw.daemon"], cwd=WT, env=denv, stdin=subprocess.DEVNULL,
                                  stdout=open(os.path.join(tmp, "daemon.log"), "ab"), stderr=subprocess.STDOUT,
                                  start_new_session=True)
        s.apps.append(daemon)
        assert Session.wait(lambda: os.path.exists(base + "/api.sock"), 15)
        os.environ["AW_BASE_DIR"] = base
        from aw.client import Client
        c = Client(base, autostart=False, timeout=60)

        r = c.call("workspace.ensure_default")
        ws = r["name"]
        check(f"{T} the default agent desktop is a native workspace", r.get("backend") == "native" and r.get("state") == "running", r.get("backend"))
        info = c.call("screen.info", workspace=ws)
        mw, mh = (int(v) for v in MONITORS[0].split("x"))
        check(f"{T} the agent's screen is your primary monitor at full resolution ({mw}x{mh})",
              info["outputs"][0]["width"] == mw and info["outputs"][0]["height"] == mh, json.dumps(info["outputs"]))

        # ---- the agent launches apps while you type in your own window
        agent_log = os.path.join(tmp, "agent.log")
        a = c.call("workspace.launch", workspace=ws, argv=[sys.executable, TICKER, agent_log])
        c.call("workspace.launch", workspace=ws, argv=["gnome-text-editor", "--standalone", "--new-window"])
        s.type_text("mine")
        wins = []
        Session.wait(lambda: len(c.call("window.list", workspace=ws)["windows"]) >= 2, 25, 0.4)
        time.sleep(1.5)
        wins = c.call("window.list", workspace=ws)["windows"]
        check(f"{T} window.list: both apps' windows, each owned by the app that was launched",
              len(wins) >= 2 and any(w["app"] == a["app"] and w["title"] == "Ticker" for w in wins), json.dumps([(w["title"], w["app"]) for w in wins]))
        your_wa = s.eval("""const wa = global.workspace_manager.get_active_workspace().get_work_area_for_monitor(Main.layoutManager.primaryIndex);
                            return [wa.x, wa.y, wa.width, wa.height]""")
        tg0 = next(w for w in wins if w["title"] == "Ticker")["geometry"]
        check(f"{T} the agent's new window is placed as yours are (centred: your Mutter centres new windows)",
              abs(tg0["x"] + tg0["width"] / 2 - (your_wa[0] + your_wa[2] / 2)) <= 2 and abs(tg0["y"] + tg0["height"] / 2 - (your_wa[1] + your_wa[3] / 2)) <= 2,
              f"{tg0} in work area {your_wa}")
        after = s.eval(USER)
        check(f"{T} launching: your window keeps the keyboard", after["focus"] == before["focus"], f"{before['focus']} -> {after['focus']}")
        check(f"{T} launching: you stay on your desktop, no notification",
              not after["agentActive"] and after["active"] == before["active"] and not after["sources"], json.dumps(after))
        check(f"{T} launching: what you typed meanwhile went to YOUR window", any("'mine'" in l for l in log_lines(user_log)), log_lines(user_log)[-1:])
        on_agent = s.eval(r"""const m = %E%.model; return global.get_window_actors().map(a => a.meta_window)
            .filter(w => %E%.desktop.isAgentWindow(w)).map(w => w.get_workspace() === m.agent);""".replace("%E%", E))
        check(f"{T} every agent window is on the agent workspace", on_agent and all(on_agent), str(on_agent))
        shot(s, "1-your-desktop-while-the-agent-works.png")

        shot1 = c.call("screen.screenshot", workspace=ws, path=os.path.join(out, "2-agent-screen.png"))
        check(f"{T} screen.screenshot: the agent screen at native size", shot1.get("width") == mw and shot1.get("height") == mh,
              f"{shot1.get('width')}x{shot1.get('height')} in {shot1.get('capture_ms')} ms")

        # ---- agent input on the hidden apps; you keep typing
        tick = next(w for w in wins if w["title"] == "Ticker")
        g = tick["geometry"]
        cx = g["x"] + g["width"] // 2
        # both windows open centred, the later one on top: the agent raises the one it means to use
        c.call("window.action", workspace=ws, window=tick["id"], action="focus")
        time.sleep(0.5)
        c.call("input.click", workspace=ws, x=cx, y=g["y"] + 114)
        c.call("input.type", workspace=ws, text="draft")
        s.type_text("2")
        c.call("input.key", workspace=ws, combo="ctrl+a")
        c.call("input.type", workspace=ws, text="Written by the agent")
        c.call("input.click", workspace=ws, x=cx, y=g["y"] + 156)
        time.sleep(0.6)
        al = log_lines(agent_log)
        check(f"{T} agent typing reached its hidden app (Ctrl+A replaced the draft)", "text 'Written by the agent'" in al, al[-2:])
        check(f"{T} agent click reached its hidden app", any(l.startswith("clicked") for l in al))
        ul = log_lines(user_log)
        check(f"{T} your typing during the agent's went only to your window", ul and ul[-1] == "text 'mine2'", ul[-2:])
        mid = s.eval(USER)
        check(f"{T} agent input: your focus, pointer and desktop unchanged",
              mid["focus"] == before["focus"] and mid["pointer"] == after["pointer"] and mid["active"] == before["active"], json.dumps(mid))

        ed = next((w for w in wins if w["title"] != "Ticker"), None)
        if ed:
            c.call("window.action", workspace=ws, window=ed["id"], action="focus")
            eg = ed["geometry"]
            c.call("input.click", workspace=ws, x=eg["x"] + eg["width"] // 2, y=eg["y"] + eg["height"] // 2)
            c.call("input.type", workspace=ws, text="Notes from the agent: the native workspace works.")
            time.sleep(0.8)
            c.call("screen.screenshot", workspace=ws, path=os.path.join(out, "3-agent-screen-text-editor.png"))
            title = next((w["title"] for w in c.call("window.list", workspace=ws)["windows"] if w["id"] == ed["id"]), "")
            check(f"{T} a real app (GNOME Text Editor), raised by the agent, takes its typing (the document's title follows the text)",
                  "Notes from the agent" in title, f"{ed['title']!r} -> {title!r}")
            nf = s.eval(USER)
            check(f"{T} raising its window did not touch your focus", nf["focus"] == before["focus"], nf["focus"])

        # ---- the agent manages its windows through Mutter
        w = c.call("window.set_geometry", workspace=ws, window=tick["id"], x=300, y=200, width=1200, height=800)
        gg = w["window"]["geometry"]
        check(f"{T} window.set_geometry: Mutter moves and resizes the agent's window (agent coordinates)",
              abs(gg["x"] - 300) <= 2 and abs(gg["y"] - 200) <= 2 and abs(gg["width"] - 1200) <= 2, json.dumps(gg))
        w = c.call("window.action", workspace=ws, window=tick["id"], action="maximize")
        check(f"{T} window.action maximize", w["window"]["maximized"], json.dumps(w["window"]["geometry"]))
        c.call("window.action", workspace=ws, window=tick["id"], action="unmaximize")
        end = s.eval(USER)
        check(f"{T} window management by the agent: your focus unchanged", end["focus"] == before["focus"], end["focus"])

        # ---- switcher popup and overview from your desktop
        s.chord("Control_L", "Alt_L", "Left")
        time.sleep(0.3)
        pill = s.eval("""const p = Main.wm._workspaceSwitcherPopup; const mp = p?.get_children()[0];
            const ext = a => { const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; };
            return mp ? {pill: mp._agentPill ? ext(mp._agentPill) : null, list: ext(mp._list)} : null""")
        shot(s, "4-switcher-popup.png")
        check(f"{T} switcher popup: the agent pill above your row of dots, centred on it",
              pill and pill["pill"] and pill["pill"][1] + pill["pill"][3] <= pill["list"][1] + 1 and
              abs(pill["pill"][0] + pill["pill"][2] / 2 - (pill["list"][0] + pill["list"][2] / 2)) <= 1.5, json.dumps(pill))
        time.sleep(1.2)
        s.eval("Main.overview.show(); return 1")
        time.sleep(2.2)
        shot(s, "5-overview.png")
        ov = s.eval(f"""const l = {E}._layer, tb = Main.overview._overview.controls._thumbnailsBox;
            const ext = a => {{ const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; }};
            return {{slot: l?.slots.length ? ext(l.slots[0]) : null, n: l?.slots[0]?.thumbnail._windows.length ?? 0,
                     thumbs: tb._thumbnails.map(t => ext(t)), rowShown: tb.visible}}""")
        row_top = min((t[1] for t in ov["thumbs"]), default=10 ** 6) if ov["rowShown"] else 10 ** 6
        check(f"{T} overview: the agent workspace is a live thumbnail ABOVE your desktops with the agent's windows",
              ov["slot"] and ov["slot"][1] + ov["slot"][3] <= row_top + 0.5 and ov["n"] >= 2, json.dumps(ov))
        s.eval("Main.overview.hide(); return 1")
        time.sleep(1.2)

        # ---- what Super+Left does to one of YOUR windows (your Tiling Shell / GNOME settings decide). Tiling Shell keeps a
        # layout per desktop and uses desktop 1's for a workspace it has no entry for, which is what the agent workspace is.
        GEO = """const w = global.display.focus_window; const r = w.get_frame_rect(); const wa = w.get_work_area_current_monitor();
                 return {t: w.get_title(), rel: [r.x - wa.x, r.y - wa.y, r.width, r.height], max: w.is_maximized?.() ?? null}"""
        mine0 = s.eval(GEO)
        s.chord("Super_L", "Left")
        time.sleep(1.2)
        mine1 = s.eval(GEO)
        check(f"{T} (reference) Super+Left on your own window on desktop 1", mine1["t"] == "Ticker" and mine1["rel"] != mine0["rel"], json.dumps([mine0, mine1]))

        # ---- you go up (the vertical slide), use the agent's window, tile it
        dock_down = s.eval(DOCK) if HAS_DOCK else None
        s.eval("St.Settings.get().slow_down_factor = 6; return 1")
        s.chord("Control_L", "Alt_L", "Up")
        time.sleep(0.9)
        shot(s, "6-vertical-slide.png")
        s.eval("St.Settings.get().slow_down_factor = 1; return 1")
        Session.wait(lambda: s.eval(f"return {E}.model.agentActive && !{E}._transition?.running"), 10, 0.2)
        time.sleep(0.8)
        up = s.eval(USER)
        check(f"{T} Ctrl+Alt+Up: you are up on the agent workspace", up["agentActive"], json.dumps(up))
        if HAS_DOCK:
            check(f"{T} dock up there: it dodges the agent's windows, not the hidden desktop's (your full-size window there would hide it)",
                  dock_down is True and s.eval(DOCK) is False, f"overlap on your desktop={dock_down}, up there={s.eval(DOCK)}")
        else:
            print("SKIP dock checks: Ubuntu Dock is not installed here")
        shot(s, "7-in-the-agent-workspace.png")
        s.eval("""const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Ticker' && %E%.desktop.isAgentWindow(w));
                  w.activate(global.get_current_time()); return 1""".replace("%E%", E))
        time.sleep(0.5)
        fr = s.eval("""const w = global.display.focus_window; const r = w.get_frame_rect(); return {t: w.get_title(), agent: %E%.desktop.isAgentWindow(w), f: [r.x, r.y, r.width, r.height]}""".replace("%E%", E))
        check(f"{T} up there the agent's window takes YOUR keyboard when you pick it", fr["agent"], json.dumps(fr))
        x0, y0 = fr["f"][0] + fr["f"][2] // 2, fr["f"][1] + 114
        s.click(x0, y0)
        s.chord("Control_L", "a")
        s.type_text("human")
        time.sleep(0.5)
        al = log_lines(agent_log)
        check(f"{T} you type into the agent's app with the real keyboard", al and al[-1] == "text 'human'", al[-1:])
        # Tiling Shell picks the tile by where the window is: start the agent's where yours started
        s.eval("""const w = global.display.focus_window; const wa = w.get_work_area_current_monitor(); const [x, y, wd, h] = %s;
                  w.move_resize_frame(true, wa.x + x, wa.y + y, wd, h); return 1""" % json.dumps(mine0["rel"]))
        time.sleep(0.8)
        s.chord("Super_L", "Left")
        time.sleep(1.2)
        agent1 = s.eval(GEO)
        check(f"{T} Super+Left does to the agent's window what it does to yours (your tiling setup), and it moved",
              mine1["rel"] != mine0["rel"] and agent1["rel"] == mine1["rel"] and agent1["max"] == mine1["max"],
              json.dumps({"yours": [mine0["rel"], mine1["rel"]], "agent": agent1["rel"]}))
        shot(s, "8-agent-window-tiled.png")
        if HAS_DOCK:
            check(f"{T} dock up there: an agent window that covers its place makes it get out of the way", s.eval(DOCK) is True, str(s.eval(DOCK)))
        # the agent acts while you are up there: no conflict with your seat
        tg = next(w for w in c.call("window.list", workspace=ws)["windows"] if w["title"] == "Ticker")["geometry"]
        c.call("input.click", workspace=ws, x=tg["x"] + tg["width"] // 2, y=tg["y"] + 156)
        time.sleep(0.4)
        check(f"{T} the agent can still click while you watch", sum(l.startswith("clicked") for l in log_lines(agent_log)) >= 2)
        s.chord("Control_L", "Alt_L", "Down")
        Session.wait(lambda: not s.eval(f"return {E}.model.agentActive"), 8, 0.2)
        time.sleep(1.0)
        down = s.eval(USER)
        check(f"{T} Ctrl+Alt+Down: back on your desktop with your window focused again",
              not down["agentActive"] and down["active"] == before["active"] and down["focus"] == before["focus"], json.dumps(down))
        s.chord("Control_L", "Alt_L", "Up")
        Session.wait(lambda: s.eval(f"return {E}.model.agentActive && !{E}._transition?.running"), 10, 0.2)
        s.chord("Control_L", "Alt_L", "Down")
        Session.wait(lambda: not s.eval(f"return {E}.model.agentActive"), 8, 0.2)

        # ---- organisation: drag the agent's window out in the overview onto your desktop
        s.eval("Main.overview.show(); return 1")
        time.sleep(2.2)
        geo = s.eval(f"""const l = {E}._layer, tb = Main.overview._overview.controls._thumbnailsBox;
            const ext = a => {{ const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; }};
            const clone = l.slots[0].thumbnail._windows.find(c => c.metaWindow.get_title() === 'Ticker');
            return {{clone: clone ? ext(clone) : null, target: ext(tb._thumbnails[0])}}""")
        moved = None
        if geo["clone"]:
            sx, sy = int(geo["clone"][0] + geo["clone"][2] / 2), int(geo["clone"][1] + geo["clone"][3] / 2)
            tx, ty = int(geo["target"][0] + geo["target"][2] / 2), int(geo["target"][1] + geo["target"][3] / 2)
            s.move(sx, sy)
            s._input("__aw.ptr.notify_button(t(), 1, Clutter.ButtonState.PRESSED); return 1")
            for i in range(1, 21):
                s._input(f"__aw.ptr.notify_absolute_motion(t(), {sx + (tx - sx) * i / 20}, {sy + (ty - sy) * i / 20}); return 1")
                time.sleep(0.04)
            time.sleep(0.3)
            s._input("__aw.ptr.notify_button(t(), 1, Clutter.ButtonState.RELEASED); return 1")
            time.sleep(1.2)
            moved = s.eval("""const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Ticker' && %E%.desktop.isAgentWindow(w));
                              return {idx: w.get_workspace()?.index() ?? -2}""".replace("%E%", E))
        check(f"{T} dragging the agent's window from the agent thumbnail onto desktop 1 moves it there", moved and moved["idx"] == 0, json.dumps(moved))
        shot(s, "9-overview-after-drag-out.png")
        s.eval("Main.overview.hide(); return 1")
        time.sleep(1.5)
        wl = c.call("window.list", workspace=ws)["windows"]
        out_t = next((w for w in wl if w["title"] == "Ticker"), None)
        check(f"{T} it stays on your desktop, and the daemon reports it as no longer on the agent workspace",
              out_t and out_t["on_agent_workspace"] is False and s.eval("""return global.get_window_actors().map(a => a.meta_window)
                  .find(w => w.get_title() === 'Ticker' && %E%.desktop.isAgentWindow(w)).get_workspace()?.index()""".replace("%E%", E)) == 0, json.dumps(out_t))

        # ---- the agent is you: your files, your environment, your hardware, plain terminal commands
        mark = os.path.join(s.env["HOME"], ".aw-real-home-check")
        sh = ("echo \"$HOME|$XDG_RUNTIME_DIR|$DBUS_SESSION_BUS_ADDRESS|$WAYLAND_DISPLAY|${DISPLAY-}|$(id -un)\"; "
              f"echo agent > {mark}; ls /dev/dri | tr '\\n' ' '; echo; test -r /dev/dri/renderD128 && echo render-ok; "
              "gnome-text-editor --version | head -1")
        job = c.call("exec.run", workspace=ws, argv=["sh", "-c", sh], wait=20)
        outp = job.get("output", "")
        first = outp.splitlines()[0].split("|") if outp else []
        check(f"{T} a terminal command runs as you with your HOME, runtime dir and session bus (no AW private ones)",
              job.get("exit_code") == 0 and len(first) == 6 and first[0] == s.env["HOME"]
              and first[1] == s.env["XDG_RUNTIME_DIR"] and first[2] == s.env["DBUS_SESSION_BUS_ADDRESS"]
              and first[3].endswith("wayland-0") and first[3].startswith(base), outp[:300])
        check(f"{T} the agent wrote a file into your real home directory", open(mark).read().strip() == "agent")
        os.unlink(mark)
        check(f"{T} GPU device nodes are visible and readable to the agent (/dev/dri)", "renderD" in outp and "render-ok" in outp, outp[-200:])
        check(f"{T} your installed applications run (gnome-text-editor --version)", "Text Editor" in outp or "gnome-text-editor" in outp, outp[-120:])

        # ---- the same, through the MCP server an agent really talks to (no workspace/credential set-up of ours)
        from aw import mcp as awmcp
        srv = awmcp.Server()
        meta = {"sessionId": "harness-agent-1"}
        os.environ["AW_AGENT_KIND"] = "claude-code"
        def tool(name, **a):
            return srv.call_tool(name, a, meta)
        txt = lambda parts: " ".join(x.get("text", "") for x in parts if x.get("type") == "text")
        out = tool("ensure_workspace")
        mws = next((w for w in c.call("workspace.list")["workspaces"] if w["name"] != ws), None)
        check(f"{T} MCP ensure_workspace gives the agent a workspace of its own (no approval, no credential)",
              mws is not None and mws["state"] == "running", txt(out)[:160])
        mname = mws["name"] if mws else ws
        f_agent = os.path.join(s.env["HOME"], "mcp-agent-note.txt")
        tool("file_write", path=f_agent, content="from the agent\n")
        check(f"{T} MCP file_write/file_read use your real filesystem", "from the agent" in txt(tool("file_read", path=f_agent)) and open(f_agent).read() == "from the agent\n")
        os.unlink(f_agent)
        te = tool("terminal_exec", workspace=mname, command="echo hi-$USER-$(basename \"$HOME\")")
        check(f"{T} MCP terminal_exec runs your shell as you", "hi-" in txt(te) and os.path.basename(s.env["HOME"]) in txt(te), txt(te)[:160])
        before_m = len(c.call("window.list", workspace=mname)["windows"])
        la = tool("launch_app", workspace=mname, app="text editor")
        Session.wait(lambda: len(c.call("window.list", workspace=mname)["windows"]) > before_m, 25, 0.4)
        check(f"{T} MCP launch_app opens your own text editor in the agent's workspace", len(c.call("window.list", workspace=mname)["windows"]) > before_m, txt(la)[:160])
        shot = tool("screenshot", workspace=mname)
        check(f"{T} MCP screenshot returns an image of the agent's workspace", any(x.get("type") == "image" for x in shot), str([x.get("type") for x in shot]))
        tool("workspace_control", workspace=mname, action="delete")

        # ---- lifecycle
        c.call("workspace.stop", workspace=ws)
        time.sleep(2.0)
        left = s.eval("return global.get_window_actors().map(a => a.meta_window).filter(w => %E%.desktop.isAgentWindow(w)).length".replace("%E%", E))
        check(f"{T} workspace.stop closes the agent's apps; the agent workspace stays (empty)",
              left == 0 and s.eval(f"return {E}.model.hasAgent"), f"agent windows left: {left}")
        errs = s.shell_errors()
        check(f"{T} no JS errors, Tiling Shell's included", not errs, errs[0][:300] if errs else "")
    finally:
        try:
            print("--- daemon log (tail) ---")
            print(open(os.path.join(tmp, "daemon.log")).read()[-1500:])
        except OSError:
            pass
        s.stop()
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed")
    for n in bad:
        print("  FAILED:", n)
    return 1 if bad else 0


sys.exit(main())
