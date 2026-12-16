#!/usr/bin/python3 -I
"""The agent row as a separate vertical layer: overview, switcher popup, navigation, animation, dynamic workspaces.

Runs in ISOLATED headless GNOME Shells (gnome_session.Session: private D-Bus, private HOME, input synthesised by the
shell's own virtual devices; nothing touches the real session) with the developer's own extension set (Desktop Cube,
Tiling Shell, Blur my Shell, Just Perfection, User Themes, Ubuntu Dock). The agent's app is a native GTK window that
connects through an AgentWorkspaces relay (aw.wlproxy serve --workspace layers), exactly as an agent's app does: the
extension recognises it by its relay and puts it on the agent workspace (run_native.py covers the daemon and agent
input). One check per requirement; screenshots of every visible state go to --out.

    run_layers.py [--out DIR] [--only single|one|dual|static|grid|lifecycle|many] [--keep]

Requirements covered:
  1. Overview:   the agent workspace is above the row of desktops, never in it; the desktops keep their order, size and spacing
  2. Popup:      the agent indicator is above the row of dots, centred, never one of them; the lit one is where you are
  3. Navigation: Left/Right = desktops only; Up enters the agent layer; Down returns to the desktop you came from;
                 vertical animation for up/down, GNOME's own (Desktop Cube) for left/right; dynamic workspaces keep working
  +  restarting the extension, the agent closing its last window, two monitors, static workspace count
  4. Grid (3 agent desktops): the Ctrl+Alt walk, the row's order after create/delete/disable-enable, no focus change on
     create or window map, Left/Right in the overview (also after disable), Tiling Shell's layouts, no swipe up there,
     and a row too wide for the monitor is drawn smaller
"""
import json
import os
import shutil
import sys
import time

from gi.repository import GLib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE]
from gnome_session import Session, FakeService, REALISTIC_COPY, REALISTIC_SYSTEM, UUID  # noqa: E402

AGENT = "dev.agentworkspaces.TestAgentApp"      # the agent's app (a native window through the relay)
AGENT_TITLE = "Agent app"
E = f"Main.extensionManager.lookup('{UUID}').stateObj"
RESULTS = []
OUT = None


def J(code):
    """JS source with @E@ standing for the extension object"""
    return code.replace("@E@", E)


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"   [{detail}]" if detail else ""), flush=True)


class Rig:
    """One isolated shell with n personal desktops (a window each) and, with `agent`, an agent's app on its desktop."""

    def __init__(self, monitors=("1600x900",), personal=3, extra_keyfile="", tag="rig", agent=True):
        self.tag = tag
        self.n = personal
        self.agent = agent
        self.s = Session(monitors=monitors, copy_extensions=REALISTIC_COPY, enable_extensions=REALISTIC_SYSTEM,
                         dump_user_settings=True, extra_keyfile=extra_keyfile,
                         own_settings="[org/gnome/shell/extensions/agent-workspaces]\ntest-hooks=true\n")

    def start(self):
        try:
            return self._start()
        except BaseException:
            self.stop()              # never leave a session behind
            raise

    def _start(self):
        s = self.s
        s.start()
        time.sleep(2.0)
        s.eval("Main.overview.hide(); return 1")
        time.sleep(1.0)
        standin = os.path.join(HERE, "standin_app.py")
        for i in range(self.n):
            app = f"dev.agentworkspaces.TestPersonal{i + 1}"
            s.launch([sys.executable, standin, f"Personal {i + 1}", app], f"p{i}.log")
            assert Session.wait(lambda: self.win_ws(app) is not None, 25, 0.15), app
            time.sleep(0.8)
            s.eval(f"""for (const a of global.get_window_actors()) {{ const m = a.meta_window;
                      if ((m.get_gtk_application_id?.() ?? m.get_wm_class()) === '{app}') m.change_workspace_by_index({i}, false); }} return 1""")
            time.sleep(0.6)
        s.eval("global.workspace_manager.get_workspace_by_index(0).activate(global.get_current_time()); return 1")
        time.sleep(1.2)
        if self.agent:
            self.launch_agent("agent.log")
        return self

    def launch_agent(self, logname):
        """The agent's app, connected through the relay (as an app the daemon launches in a native workspace)."""
        self.s.agent_app("layers", AGENT_TITLE, AGENT, logname)
        assert Session.wait(lambda: self.win_ws(AGENT) is not None, 25, 0.15), "the agent's window did not appear"
        time.sleep(1.0)

    def stop(self):
        if OUT and os.path.exists(self.s.log):
            shutil.copy(self.s.log, os.path.join(OUT, f"{self.tag}-shell.log"))
        self.s.stop()

    # ---- helpers ----------------------------------------------------------------------------------------
    def win_ws(self, app):
        """the Shell's index of a window's workspace (-1: the agent workspace)"""
        return next((w["shell_ws"] for w in self.s.state()["windows"] if w["app_id"] == app), None)

    def st(self):
        """the extension's State(), normalised to the Shell's view: active / n_workspaces are what the Shell and the other
        extensions see; native_* are Mutter's (the agent workspace is the last native one)"""
        x = json.loads(self.s.eval(f"return {E}.State()"))
        x["native_active"], x["native_n"], x["agent_native"] = x["active"], x["n_workspaces"], x["agent"]
        x["active"], x["n_workspaces"] = x["shell_active"], x["shell_n"]
        return x

    def brief(self):
        x = self.st()
        return {k: x[k] for k in ("active", "n_workspaces", "native_n", "agent_native", "agent_active", "sliding", "overview")}

    def settle(self, timeout=6):
        """no slide running"""
        Session.wait(lambda: not self.st()["sliding"], timeout, 0.1)
        time.sleep(0.25)

    def goto(self, i):
        self.s.eval(f"global.workspace_manager.get_workspace_by_index({i}).activate(global.get_current_time()); return 1")
        self.settle()

    def up(self):
        self.s.chord("Control_L", "Alt_L", "Up")
        Session.wait(lambda: self.st()["agent_active"], 8, 0.1)
        self.settle()

    def down(self):
        self.s.chord("Control_L", "Alt_L", "Down")
        Session.wait(lambda: not self.st()["agent_active"], 8, 0.1)
        self.settle()

    def shot(self, name):
        if OUT:
            self.s.shot(os.path.join(OUT, f"{self.tag}-{name}.png"))

    def errors(self, reenabled=False):
        return self.s.shell_errors(reenabled)

    def model(self, expr):
        return self.s.eval(f"const m = {E}.model; return {expr};")

    def layout(self):
        """native workspaces, in order: ['Personal 1', ..., '(e)', 'A:G'] (G: the agent's app)"""
        return self.s.eval(f"""const m = {E}.model; const out = [];
          for (let i = 0; i < m._native.count(); i++) {{ const w = m._native.at(i);
            out.push((w === m.agent ? 'A:' : '') + (w.list_windows().map(x => x.get_title().replace('Agent app', 'G')).join('+') || '(e)')); }}
          return out;""")

    def overview(self, show=True):
        self.s.eval(f"Main.overview.{'show' if show else 'hide'}(); return 1")
        time.sleep(2.2 if show else 1.0)

    def extents(self, js_actor):
        return self.s.eval(f"""const a = {js_actor}; const [x, y, w, h] = a.get_transformed_extents ? (() => {{ const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; }})() : [0,0,0,0];
          return [x, y, w, h];""")


def dots(rig):
    """popup structure right now"""
    return rig.s.eval("""
      const p = Main.wm._workspaceSwitcherPopup; if (!p) return null;
      const mp = p.get_children()[0];
      const ext = a => { const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; };
      const list = mp._list;
      return {dots: list.get_children().length, lit: list.get_children().map(c => c.has_style_pseudo_class('active')),
              list: ext(list), pill: mp._agentPill ? ext(mp._agentPill) : null,
              diamonds: mp._agentPill ? mp._agentPill.get_children().map(c => c.has_style_pseudo_class('active')) : [],
              boxes: mp._agentPill ? mp._agentPill.get_children().map(ext) : []};""")


# =====================================================================================================================
def suite_single():
    r = Rig(tag="single").start()
    s = r.s
    try:
        T = "[1 monitor]"
        check(f"{T} extension and Desktop Cube are ACTIVE", s.ext_state(UUID) == 1 and s.ext_state("desktop-cube@schneegans.github.com") == 1)
        b = r.brief()
        check(f"{T} the agent workspace exists from the start, above the row: the Shell counts your 3 desktops + GNOME's trailing empty one (4), Mutter 5",
              r.model("m.hasAgent") and b["n_workspaces"] == 4 and b["native_n"] == 5 and b["agent_native"] == 4 and not b["agent_active"], json.dumps(b))
        check(f"{T} the agent's app went to the agent workspace by itself (the Shell reports it as index -1), and you stayed on desktop 0 with your window focused",
              r.win_ws(AGENT) == -1 and b["active"] == 0 and s.eval("return global.display.focus_window?.get_title() ?? null") == "Personal 1",
              str(s.eval("return global.display.focus_window?.get_title() ?? null")))
        s.chord("Control_L", "Alt_L", "Left")
        time.sleep(0.35)
        d = dots(r)
        check(f"{T} GNOME's popup: your 4 desktops as dots (the current one lit) and the agent pill above them", d and d["dots"] == 4 and d["pill"] is not None and d["lit"] == [True, False, False, False], json.dumps(d))
        time.sleep(1.0)
        r.goto(1)

        # ---------------------------------------------------------------- the model
        s.chord("Control_L", "Alt_L", "Up")
        time.sleep(0.45)
        d_up = dots(r)
        r.shot("popup-entering")
        r.settle()
        b = r.brief()
        check(f"{T} Ctrl+Alt+Up goes up to the agent layer", b["agent_active"], json.dumps(b))
        check(f"{T} the Shell still counts only the 3 desktops + GNOME's trailing empty one (4); Mutter holds 5 and the agent workspace is the LAST",
              b["n_workspaces"] == 4 and b["native_n"] == 5 and b["agent_native"] == 4, json.dumps(b))
        check(f"{T} the row's own current desktop is the one you came from (index 1), not an index of the agent workspace", b["active"] == 1, json.dumps(b))
        check(f"{T} the agent's app is on the agent workspace, which the Shell reports as index -1, and no personal window is",
              r.win_ws(AGENT) == -1 and all(0 <= w["shell_ws"] < 4 for w in r.st()["windows"] if w["app_id"] != AGENT))
        wa = s.eval(J("""const m = @E@.model; const a = m.agent.get_work_area_for_monitor(0), p = m.personalWorkspaces()[0].get_work_area_for_monitor(0);
          return [[a.x, a.y, a.width, a.height], [p.x, p.y, p.width, p.height]];"""))
        check(f"{T} the agent workspace has the same work area as your desktops (the top bar's and the dock's struts), so a maximized agent window does not cover the bar", wa[0] == wa[1] and wa[0][1] > 0, json.dumps(wa))
        lay = r.layout()
        check(f"{T} Mutter's list is the desktops, then the trailing empty one, then the agent workspace", lay[0].startswith("Personal 1") and lay[-1].startswith("A:G") and lay[-2] == "(e)", json.dumps(lay))
        check(f"{T} Desktop Cube's face count is the number of desktops (it asks the workspace manager)",
              s.eval("return global.workspaceManager.get_n_workspaces() === global.workspace_manager.n_workspaces && global.workspace_manager.nWorkspaces === 4"))

        # ---------------------------------------------------------------- 2. the switcher popup
        check(f"{T} popup on entering: 4 dots in the row, NONE lit, the agent diamond lit", d_up and d_up["dots"] == 4 and not any(d_up["lit"]) and d_up["diamonds"] == [True], json.dumps(d_up))
        r.down()
        s.chord("Control_L", "Alt_L", "Left")
        time.sleep(0.35)
        d = dots(r)
        r.shot("popup-on-desktop")
        check(f"{T} popup on a desktop: 4 dots, exactly the current one lit (desktop 0), the diamond NOT lit", d and d["dots"] == 4 and d["lit"] == [True, False, False, False] and d["diamonds"] == [False], json.dumps(d))
        if d and d["pill"]:
            lx, ly, lw, lh = d["list"]
            px, py, pw, ph = d["pill"]
            check(f"{T} the agent pill is ABOVE the row of dots (never one of them) and centred on it",
                  py + ph <= ly + 1 and abs((px + pw / 2) - (lx + lw / 2)) <= 1.5, f"pill={d['pill']} row={d['list']}")
        else:
            check(f"{T} the agent pill is above the row and centred", False, json.dumps(d))
        time.sleep(1.0)

        # ---------------------------------------------------------------- 1. the overview
        r.goto(1)
        r.overview(True)
        r.shot("overview-desktop")
        ov = s.eval(J("""
          const c = Main.overview._overview.controls, tb = c._thumbnailsBox, l = @E@._layer;
          const ext = a => { const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; };
          return {thumbs: tb._thumbnails.map(t => ({ws: t.metaWorkspace.index(), titles: t.metaWorkspace.list_windows().map(w => w.get_title()), box: ext(t)})),
                  slot: l?.slots.length ? ext(l.slots[0]) : null, slots: l?.slots.length, slotVisible: l?.slots[0]?.visible, ring: l?.slots[0]?.indicator.visible, personalRing: tb._indicator.visible,
                  row: ext(tb), view: ext(c._workspacesDisplay), scroll: c._workspaceAdjustment.value};"""))
        th = ov["thumbs"]
        check(f"{T} overview: the row has exactly your 4 desktops, in order, and the agent workspace is not one of them",
              [t["ws"] for t in th] == [0, 1, 2, 3] and not any(AGENT_TITLE in t["titles"] for t in th), json.dumps([t["ws"] for t in th]))
        gaps = [round(th[i + 1]["box"][0] - (th[i]["box"][0] + th[i]["box"][2]), 1) for i in range(3)]
        check(f"{T} overview: the desktops keep GNOME's own spacing (equal gaps) and size", len(set(gaps)) == 1 and gaps[0] > 0 and len({tuple(round(v) for v in t["box"][2:]) for t in th}) == 1, f"gaps={gaps}")
        if ov["slot"]:
            sx, sy, sw, sh = ov["slot"]
            row_top = min(t["box"][1] for t in th)
            row_mid = (th[0]["box"][0] + th[-1]["box"][0] + th[-1]["box"][2]) / 2
            check(f"{T} overview: the agent workspace is a thumbnail ABOVE the row, centred on it, the same size as a desktop's",
                  sy + sh <= row_top + 0.5 and abs((sx + sw / 2) - row_mid) <= 1.5 and abs(sw - th[0]["box"][2]) <= 1.5 and abs(sh - th[0]["box"][3]) <= 1.5,
                  f"slot={ov['slot']} first={th[0]['box']} rowTop={row_top}")
            check(f"{T} overview: it sits below the search entry and above the big view (nothing overlaps)", sy > 36 and sy + sh < ov["view"][1], f"view={ov['view']}")
        else:
            check(f"{T} overview: the agent workspace is a thumbnail above the row", False, json.dumps(ov["slot"]))
        check(f"{T} overview: on a desktop the ring is on that desktop only (not on the agent thumbnail)", ov["personalRing"] is True and ov["ring"] is False, json.dumps({k: ov[k] for k in ("ring", "personalRing")}))
        check(f"{T} overview: the big view is on the current desktop", ov["scroll"] == 1, f"scroll={ov['scroll']}")
        live = s.eval(J("const t = @E@._layer.slots[0].thumbnail; return {n: t._windows.length, reactive: t._windows.filter(c => c.reactive).length};"))
        check(f"{T} overview: the live preview of the agent layer holds the agent's window, which can be picked up (and dragged onto a desktop, as on any thumbnail)",
              live["n"] >= 1 and live["reactive"] == live["n"], json.dumps(live))
        # a real click on the agent thumbnail goes up
        s.click(int(ov["slot"][0] + ov["slot"][2] / 2), int(ov["slot"][1] + ov["slot"][3] / 2))
        Session.wait(lambda: r.st()["agent_active"], 6, 0.1)
        r.settle()
        b = r.brief()
        check(f"{T} a click on the agent thumbnail closes the overview and goes up", b["agent_active"] and not b["overview"], json.dumps(b))

        # in the layer: overview
        r.overview(True)
        r.shot("overview-agent")
        ov = s.eval(J("""
          const c = Main.overview._overview.controls, tb = c._thumbnailsBox, l = @E@._layer;
          const ext = a => { const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; };
          return {n: tb._thumbnails.length, slot: ext(l.slots[0]), ring: l.slots[0].indicator.visible, personalRing: tb._indicator.visible, scroll: c._workspaceAdjustment.value};"""))
        check(f"{T} overview in the agent layer: the ring is on the agent thumbnail and on none of your desktops; the big view stays on the desktop you came from",
              ov["ring"] is True and ov["personalRing"] is False and ov["scroll"] == 1 and ov["n"] == 4, json.dumps({k: ov[k] for k in ("ring", "personalRing", "scroll", "n")}))
        # clicking a desktop thumbnail goes down to it
        tb = s.eval("const e = Main.overview._overview.controls._thumbnailsBox._thumbnails[2].get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]")
        s.click(int(tb[0] + tb[2] / 2), int(tb[1] + tb[3] / 2))
        Session.wait(lambda: not r.st()["agent_active"], 6, 0.1)
        r.settle()
        r.overview(False)
        b = r.brief()
        check(f"{T} a click on a desktop thumbnail in the agent layer goes down to THAT desktop", not b["agent_active"] and b["active"] == 2, json.dumps(b))

        # the real Super key
        s.chord("Super_L")
        time.sleep(1.8)
        check(f"{T} the real Super key opens the overview with the agent thumbnail", r.st()["overview"] and s.eval(f"return !!{E}._layer?.slots[0]?.visible"))
        # the keys from inside the overview: it closes and the move happens (as GNOME's own Ctrl+Alt+arrows do there)
        here = r.brief()["active"]
        s.chord("Control_L", "Alt_L", "Up")
        Session.wait(lambda: r.st()["agent_active"] and not r.st()["overview"], 8, 0.1)
        r.settle()
        b_up = r.brief()
        s.chord("Super_L")
        Session.wait(lambda: r.st()["overview"], 5, 0.1)
        time.sleep(1.0)
        s.chord("Control_L", "Alt_L", "Down")
        Session.wait(lambda: not r.st()["agent_active"] and not r.st()["overview"], 8, 0.1)
        r.settle()
        b_down = r.brief()
        ctl = s.eval("const c = Main.overview._overview.controls; return [c.scale_x, c.translation_y]")
        check(f"{T} Ctrl+Alt+Up/Down from inside the overview close it and go up / come back to the same desktop; the overview is left as GNOME had it",
              b_up["agent_active"] and not b_up["overview"] and not b_down["agent_active"] and not b_down["overview"] and
              b_down["active"] == here and ctl == [1, 0], json.dumps({"up": b_up, "down": b_down, "controls": ctl}))

        # ---------------------------------------------------------------- 3. navigation
        r.goto(2)
        s.chord("Control_L", "Alt_L", "Right"); r.settle()
        s.chord("Control_L", "Alt_L", "Right"); r.settle()
        b = r.brief()
        check(f"{T} Right walks desktops only: it stops on GNOME's trailing empty desktop, never the agent workspace", b["active"] == 3 and not b["agent_active"], json.dumps(b))
        s.chord("Control_L", "Alt_L", "Right"); r.settle()
        check(f"{T} Right at the end of the row stays put", r.brief()["active"] == 3 and not r.brief()["agent_active"])
        r.goto(2)
        r.up()
        b0 = r.brief()
        for k in ("Left", "Right"):
            s.chord("Control_L", "Alt_L", k); time.sleep(0.6)
        s.chord("Control_L", "Shift_L", "Alt_L", "Left"); time.sleep(0.5)
        b1 = r.brief()
        check(f"{T} with one agent desktop, Left/Right/move-Left up there do nothing at all: no switch, no popup", b1 == b0 and not s.eval("return !!Main.wm._workspaceSwitcherPopup"), json.dumps(b1))
        r.down()
        b = r.brief()
        check(f"{T} Ctrl+Alt+Down returns to the desktop you came from (2), not to the first or the last", b["active"] == 2 and not b["agent_active"], json.dumps(b))
        # the agent's app is just a window: every other way of activating it goes up the same way (Alt+Tab, a notification).
        # (Shell.App.activate() / Meta.Window.activate(), the dock icon's calls, do not switch workspaces in this harness even for
        # ordinary desktops, because of GNOME's focus-stealing rules without real input; they end in the same switch-workspace signal.)
        r.goto(0)
        s.eval("globalThis.__prep = 0; return 1")
        s.eval(f"""const w = global.get_window_actors().map(a => a.meta_window).find(m => (m.get_gtk_application_id?.() ?? m.get_wm_class()) === '{AGENT}');
                   Main.activateWindow(w); return 1""")
        Session.wait(lambda: r.st()["agent_active"], 8, 0.1)
        r.settle()
        check(f"{T} Main.activateWindow(the agent's window) (Alt+Tab, a notification) goes up to the agent layer", r.brief()["agent_active"] and r.brief()["active"] == 0, json.dumps(r.brief()))
        r.down()
        faces = s.eval("""const c = Main.wm._workspaceAnimation; c._prepareWorkspaceSwitch();
          const n = c._switchData.monitors[0]._workspaceGroups.length; c._finishWorkspaceSwitch(c._switchData); return n;""")
        check(f"{T} a touchpad swipe between desktops animates only your desktops (the faces GNOME lays out: {faces}), never the agent workspace", faces == 4, f"faces={faces}")

        # window focus returns
        titles_before = s.eval("return global.display.focus_window?.get_title() ?? null")
        r.up(); r.down(); time.sleep(0.5)
        check(f"{T} the keyboard returns to the window you were in", s.eval("return global.display.focus_window?.get_title() ?? null") == titles_before, f"before={titles_before}")

        # rapid presses
        for _ in range(3):
            s.chord("Control_L", "Alt_L", "Up"); time.sleep(0.05)
            s.chord("Control_L", "Alt_L", "Down"); time.sleep(0.05)
        time.sleep(2.5)
        r.settle()
        b = r.brief()
        check(f"{T} rapid Up/Down presses leave no half-finished slide and a consistent state", not b["sliding"] and b["n_workspaces"] == 4 and b["native_n"] == 5, json.dumps(b))

        # ---------------------------------------------------------------- animation
        r.goto(1)
        s.eval(f"""
          globalThis.__samples = []; const ext = {E};
          globalThis.__probe = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 6, () => {{ const d = ext._transition?._data;
            if (d) globalThis.__samples.push([Math.round(d.groups[0]._container.x), Math.round(d.groups[0]._container.y)]); return GLib.SOURCE_CONTINUE; }});
          globalThis.__prep = 0; const ctrl = Main.wm._workspaceAnimation; globalThis.__origPrep = ctrl._prepareWorkspaceSwitch;
          ctrl._prepareWorkspaceSwitch = function (...a) {{ globalThis.__prep++; return globalThis.__origPrep.apply(this, a); }};
          return 1""")
        r.up()
        up_samples = s.eval("return globalThis.__samples.slice()")
        prep_vertical = s.eval("return globalThis.__prep")
        s.eval("globalThis.__samples.length = 0; return 1")
        r.down()
        down_samples = s.eval("return globalThis.__samples.slice()")
        ys_up = [y for _, y in up_samples]
        ys_down = [y for _, y in down_samples]
        mono = lambda v, inc: all((v[i + 1] >= v[i]) if inc else (v[i + 1] <= v[i]) for i in range(len(v) - 1))  # noqa: E731
        check(f"{T} going up slides VERTICALLY (many frames, never sideways): the agent face comes down into place from above",
              len(ys_up) >= 6 and all(x == 0 for x, _ in up_samples) and mono(ys_up, True) and ys_up[-1] >= ys_up[0] and abs(ys_up[0]) > 400, f"{len(ys_up)} frames, y {ys_up[:2]}..{ys_up[-2:]}")
        check(f"{T} coming back slides VERTICALLY the other way", len(ys_down) >= 6 and all(x == 0 for x, _ in down_samples) and mono(ys_down, False) and abs(ys_down[-1]) > 400, f"{len(ys_down)} frames, y {ys_down[:2]}..{ys_down[-2:]}")
        check(f"{T} neither vertical move went through the horizontal (cube) animation", prep_vertical == 0, f"_prepareWorkspaceSwitch calls={prep_vertical}")
        s.eval("globalThis.__prep = 0; return 1")
        s.chord("Control_L", "Alt_L", "Right"); time.sleep(0.2)
        mid = s.eval("return globalThis.__prep")
        r.settle(8)
        check(f"{T} left/right between desktops still uses GNOME's own animation (Desktop Cube's cube)", mid == 1 and r.brief()["active"] == 2, f"prepare calls={mid}")
        s.eval("const ctrl = Main.wm._workspaceAnimation; ctrl._prepareWorkspaceSwitch = globalThis.__origPrep; delete ctrl._prepareWorkspaceSwitch; GLib.source_remove(globalThis.__probe); return 1")
        left = s.eval("""const g = global.window_group, c = Main.wm._workspaceAnimation;
          return {ty: g.translation_y, ry: g.rotation_angle_y, rx: g.rotation_angle_x, op: g.opacity, sw: !!c._switchData, panel: Main.layoutManager.panelBox.opacity,
                  tracker: c._swipeTracker.enabled, ui: Main.uiGroup.get_children().filter(a => a.constructor.name.includes('MonitorGroup')).length};""")
        check(f"{T} nothing is left behind by the moves (no transform on the windows, no switch group, bar visible, gestures back on)",
              left["ty"] == 0 and left["ry"] == 0 and left["rx"] == 0 and left["op"] == 255 and not left["sw"] and left["panel"] == 255 and left["tracker"] and left["ui"] == 0, json.dumps(left))

        # ---------------------------------------------------------------- dynamic workspaces
        r.goto(0)
        time.sleep(1.0)    # (moving a window onto a workspace while a switch is animating makes GNOME's own WorkspaceGroup throw)
        s.eval("global.get_window_actors().map(a => a.meta_window).find(m => m.get_title() === 'Personal 3').change_workspace_by_index(3, false); return 1")
        time.sleep(2.0)
        lay = r.layout()
        b = r.brief()
        check(f"{T} dynamic workspaces: a window on the trailing empty desktop makes GNOME add a new empty one, in the row, before the agent workspace",
              lay[-1].startswith("A:G") and lay[-2] == "(e)" and b["n_workspaces"] == 4 and b["native_n"] == 5, json.dumps(lay))
        s.eval("""const wm = global.workspace_manager; wm.get_workspace_by_index(wm.n_workspaces - 1).activate(global.get_current_time()); return 1""")
        time.sleep(1.2)
        s.eval("""const m = global.get_window_actors().map(a => a.meta_window).find(m => m.get_title() === 'Personal 3');
                  const wm = global.workspace_manager; m.change_workspace_by_index(wm.n_workspaces - 1, false); return 1""")
        time.sleep(2.0)
        b = r.brief()
        check(f"{T} dynamic workspaces: the Shell's count follows (and never counts the agent workspace)", b["native_n"] == b["n_workspaces"] + 1 and r.layout()[-1].startswith("A:G"), json.dumps(b))
        # go up from the trailing empty desktop and leave it alone for a while
        s.eval("const wm = global.workspace_manager; wm.get_workspace_by_index(wm.n_workspaces - 1).activate(global.get_current_time()); return 1")
        r.settle()
        nbefore = r.st()["n_workspaces"]
        r.up()
        time.sleep(3.0)
        nafter = r.st()["n_workspaces"]
        origin = r.st()["origin"]
        check(f"{T} dynamic workspaces: the desktop you came from is NOT tidied away while you are up there (empty or not)", nafter == nbefore and origin == nbefore - 1, f"before={nbefore} after={nafter} origin={origin}")
        r.down()
        check(f"{T} ... and you land on it", r.brief()["active"] == nbefore - 1 and not r.brief()["agent_active"])
        # overview open while desktops come and go
        r.overview(True)
        before = s.eval("return Main.overview._overview.controls._thumbnailsBox._thumbnails.length")
        s.eval("""const w = global.get_window_actors().map(a => a.meta_window).find(m => m.get_title() === 'Personal 2');
                  const wm = global.workspace_manager; w.change_workspace_by_index(wm.n_workspaces - 1, false); return 1""")
        time.sleep(1.6)
        after = s.eval("return Main.overview._overview.controls._thumbnailsBox._thumbnails.length")
        n_shell = r.st()["n_workspaces"]
        check(f"{T} overview open while desktops are added/removed: the row follows the Shell's count and still has no agent thumbnail",
              after == n_shell and not any(s.eval("return Main.overview._overview.controls._thumbnailsBox._thumbnails.map(t => t.metaWorkspace.list_windows().some(w => w.get_title() === 'Agent app'))")), f"thumbs {before}->{after}, shell n={n_shell}")
        r.shot("overview-after-change")
        r.overview(False)

        # stress: many windows and desktops at once, then the invariants
        for i in range(5):
            s.eval(f"""const wm = global.workspace_manager; const w = global.get_window_actors().map(a => a.meta_window).find(m => m.get_title() === 'Personal {1 + i % 3}');
                       w.change_workspace_by_index(Math.min(wm.n_workspaces - 1, {i + 1}), false); return 1""")
            time.sleep(0.25)
        time.sleep(2.5)
        inv = s.eval(J("""const m = @E@.model, wm = global.workspace_manager;
          const pers = m.personalWorkspaces();
          return {n: wm.n_workspaces, native: m._native.count(), trackerLen: Main.wm._workspaceTracker._workspaces.length, agentLast: m._native.index.call(m.agent) === m._native.count() - 1,
                  idx: pers.every((w, i) => w.index() === i && wm.get_workspace_by_index(i) === w), lastEmpty: pers[pers.length - 1].list_windows().length === 0};"""))
        check(f"{T} after a burst of window moves: indices are 0..n-1 for desktops, the tracker and the Shell agree, the last desktop is empty, the agent workspace is last",
              inv["n"] == inv["native"] - 1 == inv["trackerLen"] and inv["agentLast"] and inv["idx"] and inv["lastEmpty"], json.dumps(inv))

        # ---------------------------------------------------------------- the agent closes its last window while you are up there
        r.goto(0)
        r.up()
        s.eval(f"""const w = global.get_window_actors().map(a => a.meta_window).find(m => m.get_title() === '{AGENT_TITLE}'); w.delete(global.get_current_time()); return 1""")
        Session.wait(lambda: r.win_ws(AGENT) is None, 8, 0.2)
        time.sleep(1.5)
        b = r.brief()
        check(f"{T} when the agent's last window closes while you are up there, you stay on the agent workspace, now empty (it is a desktop, not a window)",
              b["agent_active"] and b["native_n"] == b["n_workspaces"] + 1 and r.model("m.hasAgent"), json.dumps(b))
        r.shot("agent-workspace-empty")
        r.down()
        # the agent starts an app again while you work on a desktop: it goes up there, you are not disturbed
        s.eval("""const w = global.get_window_actors().map(a => a.meta_window).find(m => m.get_title() === 'Personal 1');
                  Main.activateWindow(w); return 1""")
        r.settle()
        time.sleep(0.4)
        focus = s.eval("return global.display.focus_window?.get_title() ?? null")
        b0 = r.brief()
        r.launch_agent("agent2.log")
        b = r.brief()
        check(f"{T} a new agent app goes to the agent workspace while you stay on your desktop, your window keeping the keyboard",
              r.win_ws(AGENT) == -1 and not b["agent_active"] and b["active"] == b0["active"] and focus == "Personal 1" and
              s.eval("return global.display.focus_window?.get_title() ?? null") == focus, json.dumps(b) + f" focus={focus}")

        # ---------------------------------------------------------------- restart the extension
        r.up()
        n_shell = r.st()["n_workspaces"]
        s.ext_call("DisableExtension", UUID)
        time.sleep(1.5)
        after_off = s.eval(f"""const wm = global.workspace_manager; const act = wm.get_active_workspace();
          const v = global.get_window_actors().map(a => a.meta_window).find(w => (w.get_gtk_application_id?.() ?? w.get_wm_class()) === '{AGENT}');
          return {{n: wm.n_workspaces, active: wm.get_active_workspace_index(), idx: act.index(), viewerIdx: v.get_workspace().index(),
                  reachable: wm.get_workspace_by_index(act.index()) === act}};""")
        check(f"{T} disabling the extension while up there gives the agent workspace back to GNOME as an ordinary desktop with the agent's window (an index in the row, the Shell counts it)",
              after_off["n"] > after_off["idx"] >= 0 and after_off["idx"] == after_off["active"] and after_off["viewerIdx"] == after_off["idx"] and after_off["reachable"], json.dumps(after_off))
        s.ext_call("EnableExtension", UUID)
        time.sleep(2.0)
        check(f"{T} re-enabling works", s.ext_state(UUID) == 1)
        s.chord("Control_L", "Alt_L", "Down")
        time.sleep(0.6)
        r.goto(0)
        r.up()
        b = r.brief()
        check(f"{T} after the restart the workspace holding the agent's window is the agent workspace again, hidden above the row, and Up enters it", b["agent_active"] and b["native_n"] == b["n_workspaces"] + 1 and r.win_ws(AGENT) == -1, json.dumps(b))
        r.down()
        time.sleep(1.5)
        lay = r.layout()
        check(f"{T} no empty leftover desktop after the restart", lay.count("(e)") == 1, json.dumps(lay))
        # disable on a desktop with the agent workspace present: all native workspaces become ordinary desktops
        native_before = r.st()["native_n"]
        s.ext_call("DisableExtension", UUID)
        time.sleep(1.2)
        check(f"{T} disabling from a desktop hands GNOME every workspace as an ordinary desktop (count = Mutter's count)",
              s.eval("return global.workspace_manager.n_workspaces") == native_before, f"native before disable={native_before}")
        s.ext_call("EnableExtension", UUID)
        time.sleep(1.5)

        errs = r.errors(reenabled=True)
        check(f"{T} no JS errors from the shell or any extension during all of this (after the disable: but Tiling Shell's own on re-enable)",
              not errs, errs[0][:200] if errs else "")
        ours = [l for l in open(s.log, errors="replace").read().splitlines() if "agent-workspaces" in l and ("rror" in l or "ailed" in l and "service" not in l)]
        check(f"{T} nothing in the log from this extension is an error", not [l for l in ours if "could not be started" not in l], ours[0][:200] if ours else "")
    finally:
        r.stop()


def suite_one():
    """One desktop: GNOME shows no row of thumbnails at all (it hides it for a single desktop). The agent layer must still be there."""
    r = Rig(tag="one", personal=1).start()
    s = r.s
    try:
        T = "[one desktop]"
        r.up()
        b = r.brief()
        check(f"{T} up: the Shell sees the desktop + GNOME's trailing empty one (2), Mutter has the agent workspace as the 3rd", b["agent_active"] and b["n_workspaces"] == 2 and b["native_n"] == 3, json.dumps(b))
        r.overview(True)
        r.shot("overview-agent")
        ov = s.eval(J("""
          const c = Main.overview._overview.controls, tb = c._thumbnailsBox, l = @E@._layer;
          const ext = a => { const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; };
          return {rowShown: tb.visible, slot: l?.slots.length ? ext(l.slots[0]) : null, slotVisible: l?.slots[0]?.visible, ring: l?.slots[0]?.indicator.visible, view: ext(c._workspacesDisplay),
                  search: ext(c._searchEntryBin), width: global.stage.width};"""))
        check(f"{T} overview: GNOME shows no row of thumbnails for one desktop, and the agent layer is still there as a thumbnail", ov["rowShown"] is False and ov["slot"] and ov["slot"][2] > 20 and ov["slotVisible"], json.dumps(ov))
        if ov["slot"]:
            sx, sy, sw, sh = ov["slot"]
            check(f"{T} overview: it is centred, below the search entry and above the big view, with the ring on it (you are up there)",
                  abs((sx + sw / 2) - ov["width"] / 2) <= 1.5 and sy >= ov["search"][1] + ov["search"][3] and sy + sh <= ov["view"][1] and ov["ring"] is True, json.dumps(ov["slot"]))
        s.chord("Super_L")          # toggles the overview closed
        time.sleep(1.2)
        r.down()
        r.overview(True)
        r.shot("overview-desktop")
        slot = s.eval(J("const e = @E@._layer.slots[0].get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]"))
        ring = s.eval(J("return @E@._layer.slots[0].indicator.visible"))
        check(f"{T} overview on the desktop: the agent thumbnail is there without the ring", ring is False and slot[2] > 20, json.dumps(slot))
        s.click(int(slot[0] + slot[2] / 2), int(slot[1] + slot[3] / 2))
        Session.wait(lambda: r.st()["agent_active"], 8, 0.1)
        r.settle()
        b = r.brief()
        check(f"{T} a click on it closes the overview and goes up", b["agent_active"] and not b["overview"], json.dumps(b))
        r.down()
        errs = r.errors()
        check(f"{T} no JS errors", not errs, errs[0][:200] if errs else "")
    finally:
        r.stop()


def suite_dual():
    # like the developer's machine: workspaces span both monitors (GNOME's own default is primary only, which the code also honours)
    r = Rig(monitors=("1600x900", "1280x720"), tag="dual", extra_keyfile="[org/gnome/mutter]\nworkspaces-only-on-primary=false\n").start()
    s = r.s
    try:
        T = "[2 monitors]"
        r.goto(1)
        s.eval("St.Settings.get().slow_down_factor = 8; return 1")
        s.chord("Control_L", "Alt_L", "Up")
        time.sleep(0.9)
        groups = s.eval("return Main.uiGroup.get_children().filter(c => c.constructor.name === 'AgentLayerMonitorGroup').map(g => [g.index, Math.round(g.width), Math.round(g.height)])")
        r.shot("slide")
        check(f"{T} the vertical slide runs on BOTH monitors", sorted(g[0] for g in groups) == [0, 1], json.dumps(groups))
        s.eval("St.Settings.get().slow_down_factor = 1; return 1")
        r.settle(10)
        b = r.brief()
        check(f"{T} entering works", b["agent_active"] and b["n_workspaces"] == 4 and b["native_n"] == 5, json.dumps(b))
        STRIPS = J("""
          const c = Main.overview._overview.controls, tb = c._thumbnailsBox, l = @E@._layer;
          const ext = a => { const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; };
          const mon = i => (m => [m.x, m.y, m.width, m.height])(Main.layoutManager.monitors[i]);
          const strip = (box, slot, ring) => ({mon: mon(box._monitorIndex), slot: slot ? ext(slot) : null,
              shown: !!slot && slot.visible && slot.opacity > 0, ring: !!ring?.visible, rowRing: box._indicator.visible,
              n: box._thumbnails.length, first: box._thumbnails.length ? ext(box._thumbnails[0]) : null});
          return [strip(tb, l.slots[0], l.slots[0]?.indicator), ...l.secondaryStrips.map(st => strip(st.box, st.slots[0], st.slots[0]?.indicator))];""")

        def strips_ok(st, up):
            # on each monitor: 4 desktops in the row, the agent thumbnail above it, centred on that monitor, as tall as the
            # row's thumbnails; the ring on the agent thumbnails while up, else on a desktop
            ok = len(st) == 2
            for x in st:
                if not (x["shown"] and x["slot"] and x["first"] and x["n"] == 4):
                    return False
                sx, sy, sw, sh = x["slot"]
                mx, _my, mw, _mh = x["mon"]
                ok = ok and abs((sx + sw / 2) - (mx + mw / 2)) <= 1.5 and sy + sh <= x["first"][1] and \
                    abs(sh - x["first"][3]) <= 2 and x["ring"] is up and x["rowRing"] is (not up)
            return ok

        r.overview(True)
        r.shot("overview-agent")
        st = s.eval(STRIPS)
        check(f"{T} overview while up: on BOTH monitors the agent thumbnail is above that monitor's row of 4 desktops, centred, "
              f"thumbnail-sized, with the ring on it and on none of the desktops", strips_ok(st, True), json.dumps(st))
        r.overview(False)
        r.down()
        r.overview(True)
        r.shot("overview-desktop")
        st = s.eval(STRIPS)
        check(f"{T} overview on a desktop: both agent thumbnails without the ring, both rows have theirs", strips_ok(st, False), json.dumps(st))
        if len(st) == 2 and st[1]["slot"]:
            sx, sy, sw, sh = st[1]["slot"]
            s.click(int(sx + sw / 2), int(sy + sh / 2))
            Session.wait(lambda: r.st()["agent_active"], 8, 0.1)
            r.settle()
            b = r.brief()
            check(f"{T} a click on the second monitor's agent thumbnail closes the overview and goes up", b["agent_active"] and not b["overview"], json.dumps(b))
        r.overview(True)
        r.overview(False)
        n_left = s.eval(f"return {E}._layer.secondaryStrips.length")
        check(f"{T} closing the overview leaves no secondary agent thumbnail behind", n_left == 0, str(n_left))
        r.down()
        check(f"{T} returning works and nothing is left on either monitor", s.eval("return Main.uiGroup.get_children().filter(c => c.constructor.name === 'AgentLayerMonitorGroup').length") == 0 and not r.brief()["agent_active"])
        errs = r.errors()
        check(f"{T} no JS errors", not errs, errs[0][:200] if errs else "")
    finally:
        r.stop()


def suite_static():
    keyfile = "[org/gnome/mutter]\ndynamic-workspaces=false\n\n[org/gnome/desktop/wm/preferences]\nnum-workspaces=4\n"
    r = Rig(tag="static", personal=3, extra_keyfile=keyfile).start()
    s = r.s
    try:
        T = "[static workspaces]"
        b = r.brief()
        check(f"{T} fixed count: the Shell sees your 4 desktops, Mutter has the agent workspace as a 5th", b["n_workspaces"] == 4 and b["native_n"] == 5, json.dumps(b))
        r.goto(2)
        r.up()
        b = r.brief()
        check(f"{T} up: the Shell still sees 4 desktops, Mutter has the 5th (hidden)", b["agent_active"] and b["n_workspaces"] == 4 and b["native_n"] == 5 and b["active"] == 2, json.dumps(b))
        r.overview(True)
        check(f"{T} overview: 4 desktops in the row + the agent thumbnail above", s.eval("return Main.overview._overview.controls._thumbnailsBox._thumbnails.length") == 4 and s.eval(f"return !!{E}._layer?.slots[0]?.visible"))
        r.overview(False)
        r.down()
        b = r.brief()
        check(f"{T} down returns to desktop 2", not b["agent_active"] and b["active"] == 2, json.dumps(b))
        errs = r.errors()
        check(f"{T} no JS errors", not errs, errs[0][:200] if errs else "")
    finally:
        r.stop()


# =====================================================================================================================
def overview_row(r):
    """the primary monitor's overview: the agent thumbnails and your desktops' thumbnails"""
    return r.s.eval(J("""
      const l = @E@._layer, m = @E@.model, c = Main.overview._overview.controls, tb = c._thumbnailsBox;
      const ext = a => { const e = a.get_transformed_extents(); return [e.get_x(), e.get_y(), e.get_width(), e.get_height()]; };
      return {agents: (l?.slots ?? []).map(sl => ({id: m.row[m.agentIndex(sl.workspace)] ?? null, box: ext(sl),
                      ring: sl.indicator.visible, titles: sl.thumbnail._windows.map(w => w.metaWindow.get_title())})),
              thumbs: tb._thumbnails.map(t => ext(t)), rowShown: tb.visible, personalRing: tb._indicator.visible,
              view: ext(c._workspacesDisplay), search: ext(c._searchEntryBin), width: global.stage.width,
              overview: Main.overview.visible};"""))


def center(box):
    return int(box[0] + box[2] / 2), int(box[1] + box[3] / 2)


def row_is_laid_out(ov, ids, same_size=True):
    """the agent thumbnails: these desktops, left to right, one size, centred, above your row, below the search entry"""
    a = ov["agents"]
    if [x["id"] for x in a] != ids:
        return False
    boxes = [x["box"] for x in a]
    if len({(round(b[2]), round(b[3])) for b in boxes}) != 1 or len({round(b[1]) for b in boxes}) != 1:
        return False
    if any(boxes[i + 1][0] < boxes[i][0] + boxes[i][2] for i in range(len(boxes) - 1)):
        return False
    left, right = boxes[0][0], boxes[-1][0] + boxes[-1][2]
    if abs((left + right) / 2 - ov["width"] / 2) > 1.5 or left < 0 or right > ov["width"]:
        return False
    if boxes[0][1] < ov["search"][1] + ov["search"][3]:
        return False
    if ov["rowShown"] and (boxes[0][1] + boxes[0][3] > ov["thumbs"][0][1] + 0.5 or
                           same_size and abs(boxes[0][2] - ov["thumbs"][0][2]) > 1.5):
        return False
    return boxes[0][1] + boxes[0][3] <= ov["view"][1]


class Watch:
    """every change of your keyboard focus and of the active workspace, as it happens"""

    def __init__(self, s):
        self.s = s
        s.eval("""globalThis.__seen = [];
          globalThis.__f = global.display.connect('notify::focus-window', () => __seen.push(global.display.focus_window?.get_title() ?? null));
          globalThis.__w = global.workspace_manager.connect('active-workspace-changed', () => __seen.push('workspace'));
          return 1""")

    def stop(self):
        return self.s.eval("""global.display.disconnect(__f); global.workspace_manager.disconnect(__w); return __seen""")


def suite_grid():
    r = Rig(tag="grid", agent=False).start()
    s = r.s
    try:
        T = "[grid]"
        svc = FakeService(s)

        def where():
            x = r.st()
            return ("agent", x["active_agent"]) if x["agent_active"] else ("desktop", x["active"])

        def press(*keys):
            s.chord(*keys)
            time.sleep(0.3)
            r.settle()
            return where()

        def ctrl_alt(key):
            return press("Control_L", "Alt_L", key)

        def row():
            """the agent ids of Mutter's workspaces after yours, in order, and whether that is exactly the end of its list"""
            return s.eval(J("""const m = @E@.model, n = m._native.count(), k = m.agents.length;
              return [m.row, m.agents.every((w, i) => m._native.at(n - k + i) === w)];"""))

        def on_desktop(title):
            """the agent id of the desktop a window is on, else the Shell's index of your desktop"""
            return s.eval(J(f"""const m = @E@.model;
              const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === '{title}');
              return !w ? 'gone' : m.isAgent(w.get_workspace()) ? m.row[m.agentIndex(w.get_workspace())] : w.get_workspace().index();"""))

        def close(title):
            s.eval(f"""global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === '{title}')
                       .delete(global.get_current_time()); return 1""")
            Session.wait(lambda: on_desktop(title) == "gone", 8, 0.2)
            time.sleep(1.2)

        def goto_agent(i):
            s.eval(J(f"@E@.model.agents[{i}].activate(global.get_current_time()); return 1"))
            time.sleep(0.3)
            r.settle()

        focus = lambda: s.eval("return global.display.focus_window?.get_title() ?? null")  # noqa: E731
        r.goto(0)
        s.eval("global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Personal 1')"
               ".activate(global.get_current_time()); return 1")
        time.sleep(0.8)

        # ---- create
        watch = Watch(s)
        reply = svc.set_row("a", "b", "c")
        time.sleep(1.5)
        seen = watch.stop()
        n = r.st()["n_workspaces"]
        check(f"{T} SetRow makes 3 agent desktops, in order, after yours; the Shell still counts your 4",
              reply == {"row": ["a", "b", "c"], "active": None} and row() == [["a", "b", "c"], True] and n == 4,
              f"{reply} {row()} n={n}")
        check(f"{T} creating them changes neither your focus nor your desktop", not seen and focus() == "Personal 1", str(seen))

        # ---- windows
        watch = Watch(s)
        for i in "abc":
            s.agent_app(i, f"App {i.upper()}", f"dev.agentworkspaces.TestApp{i.upper()}")
            Session.wait(lambda: on_desktop(f"App {i.upper()}") == i, 25, 0.2)
            time.sleep(1.5)
        seen = watch.stop()
        places = [on_desktop(f"App {i}") for i in "ABC"]
        check(f"{T} each agent's window is on its own desktop", places == ["a", "b", "c"], str(places))
        check(f"{T} their mapping changes neither your focus nor your desktop, and nothing is announced",
              not seen and focus() == "Personal 1" and not r.st()["notifications"], f"{seen} {r.st()['notifications']}")
        layouts, n = s.tiling_layouts()
        check(f"{T} Tiling Shell has one layout per desktop of yours", layouts == n == 4, f"layouts={layouts} desktops={n}")

        # ---- the walk, with real key events
        swipe = [r.st()["swipe_enabled"]]
        s.chord("Control_L", "Alt_L", "Up")
        time.sleep(0.4)
        d = dots(r)
        r.settle()
        walk = [where()]
        check(f"{T} popup on the way up: 3 diamonds in row order, the first lit, no dot lit",
              d and d["diamonds"] == [True, False, False] and not any(d["lit"]), json.dumps(d))
        s.chord("Control_L", "Alt_L", "Right")
        time.sleep(0.4)
        d = dots(r)
        r.shot("popup-agent-b")
        r.settle()
        walk.append(where())
        px, py, pw, ph = d["pill"]
        lx, ly, lw, _lh = d["list"]
        check(f"{T} popup on the second desktop: its diamond lit, the pill centred above the dots, all diamonds inside it",
              d["diamonds"] == [False, True, False] and abs(px + pw / 2 - (lx + lw / 2)) <= 1.5 and py + ph <= ly + 1 and
              all(px <= b[0] and b[0] + b[2] <= px + pw for b in d["boxes"]), json.dumps(d))
        axis = r.st()["slide_axis"]
        walk.append(ctrl_alt("Right"))
        walk.append(ctrl_alt("Right"))
        walk.append(ctrl_alt("Left"))
        walk.append(ctrl_alt("Up"))
        swipe.append(r.st()["swipe_enabled"])
        check(f"{T} Ctrl+Alt+Up enters at the first; Right, Right, Right (clamped), Left, Up (nothing)",
              walk == [("agent", x) for x in "abccbb"], str(walk))
        check(f"{T} moving along the row slides horizontally", axis == "x", str(axis))
        moved = press("Control_L", "Shift_L", "Alt_L", "Left")
        moved = (moved, press("Control_L", "Shift_L", "Alt_L", "Right"), on_desktop("App B"))
        check(f"{T} GNOME's move-window keys do nothing up there", moved == (("agent", "b"), ("agent", "b"), "b"), str(moved))
        other = (press("Super_L", "Alt_L", "Right"), press("Super_L", "Page_Up"))
        check(f"{T} GNOME's other switch keys (Super+Alt+Right, Super+Page Up) walk the row too",
              other == (("agent", "c"), ("agent", "b")), str(other))
        back = ctrl_alt("Down")
        swipe.append(r.st()["swipe_enabled"])
        check(f"{T} Ctrl+Alt+Down returns to the desktop you came from, with your window focused",
              back == ("desktop", 0) and focus() == "Personal 1", f"{back} {focus()}")
        r.goto(2)
        up = ctrl_alt("Up")
        s.chord("Control_L", "Alt_L", "Right")
        s.chord("Control_L", "Alt_L", "Right")
        time.sleep(0.6)
        r.settle()
        two = where()
        back = ctrl_alt("Down")
        check(f"{T} from desktop 3: Up enters the first, two quick Rights move two, Down returns to desktop 3",
              (up, two, back) == (("agent", "a"), ("agent", "c"), ("desktop", 2)), str((up, two, back)))
        r.goto(0)
        side = (ctrl_alt("Right"), ctrl_alt("Left"))
        check(f"{T} on your desktops Left/Right are GNOME's", side == (("desktop", 1), ("desktop", 0)), str(side))

        # ---- the overview
        r.overview(True)
        r.shot("overview-desktop")
        ov = overview_row(r)
        check(f"{T} overview: 3 agent thumbnails left to right, centred above your row, each the size of yours, with its windows",
              row_is_laid_out(ov, ["a", "b", "c"]) and [x["titles"] for x in ov["agents"]] == [["App A"], ["App B"], ["App C"]],
              json.dumps(ov))
        check(f"{T} overview on a desktop: the ring is on your desktop, on no agent thumbnail",
              ov["personalRing"] and not any(x["ring"] for x in ov["agents"]), json.dumps([x["ring"] for x in ov["agents"]]))
        side = (ctrl_alt("Right"), s.eval("return Main.overview.visible"), ctrl_alt("Left"), s.eval("return Main.overview.visible"))
        check(f"{T} overview on a desktop: Left/Right switch desktops and the overview stays open",
              side == (("desktop", 1), True, ("desktop", 0), True), str(side))
        s.click(*center(overview_row(r)["agents"][1]["box"]))
        Session.wait(lambda: r.st()["agent_active"] and not r.st()["overview"], 8, 0.1)
        r.settle()
        check(f"{T} a click on the second agent thumbnail closes the overview and goes up to that desktop",
              where() == ("agent", "b") and not r.st()["overview"], str(where()))
        r.overview(True)
        r.shot("overview-agent-b")
        ov = overview_row(r)
        check(f"{T} overview up there: the ring is on the desktop you are on and on nothing else",
              [x["ring"] for x in ov["agents"]] == [False, True, False] and not ov["personalRing"],
              json.dumps([[x["ring"] for x in ov["agents"]], ov["personalRing"]]))
        right = ctrl_alt("Right")
        ov = overview_row(r)
        swipe.append(r.st()["swipe_enabled"])
        check(f"{T} overview up there: Right moves along the row, the ring follows and the overview stays open",
              right == ("agent", "c") and ov["overview"] and [x["ring"] for x in ov["agents"]] == [False, False, True] and
              not ov["personalRing"], json.dumps([right, [x["ring"] for x in ov["agents"]], ov["overview"]]))
        left = ctrl_alt("Left")
        s.click(*center(overview_row(r)["agents"][0]["box"]))
        Session.wait(lambda: r.st()["active_agent"] == "a" and not r.st()["overview"], 8, 0.1)
        r.settle()
        check(f"{T} a click on another agent thumbnail up there goes to that desktop",
              left == ("agent", "b") and where() == ("agent", "a") and not r.st()["overview"], str((left, where())))
        r.overview(True)
        s.click(*center(overview_row(r)["agents"][0]["box"]))
        time.sleep(1.2)
        check(f"{T} a click on the thumbnail of the desktop you are on only closes the overview",
              where() == ("agent", "a") and not r.st()["overview"], str(where()))
        swipe.append(r.st()["swipe_enabled"])
        r.down()
        swipe.append(r.st()["swipe_enabled"])
        check(f"{T} GNOME's swipe: on on your desktops, off the whole time in the agent row, also after the overview",
              swipe == [True, False, True, False, False, True], str(swipe))

        # ---- create and delete while you are on your desktop
        r.overview(True)
        svc.set_row("a", "b", "c", "d")
        time.sleep(1.2)
        ov = overview_row(r)
        check(f"{T} a desktop created with the overview open appears at the end of the agent row",
              row() == [["a", "b", "c", "d"], True] and row_is_laid_out(ov, ["a", "b", "c", "d"]) and len(ov["thumbs"]) == 4,
              json.dumps([row(), ov["agents"]]))
        svc.set_row("a", "c", "d")
        time.sleep(1.2)
        kept = row()[0]
        close("App B")
        ov = overview_row(r)
        check(f"{T} a deleted desktop keeps its place while it has a window, and goes when that closes",
              kept == ["a", "b", "c", "d"] and row() == [["a", "c", "d"], True] and row_is_laid_out(ov, ["a", "c", "d"]),
              f"{kept} then {row()[0]}")
        watch = Watch(s)
        svc.set_row("d", "a", "c")
        time.sleep(1.2)
        seen = watch.stop()
        ov = overview_row(r)
        places = [on_desktop("App A"), on_desktop("App C")]
        check(f"{T} a new order: the desktops and the thumbnails follow, windows stay with theirs, nothing of yours changes",
              row() == [["d", "a", "c"], True] and row_is_laid_out(ov, ["d", "a", "c"]) and places == ["a", "c"] and not seen,
              f"{row()} {places} {seen}")
        r.overview(False)

        # ---- delete the one you are on
        goto_agent(1)
        svc.set_row("d", "c")
        close("App A")
        Session.wait(lambda: row()[0] == ["d", "c"], 8, 0.2)
        r.settle()
        check(f"{T} deleting the desktop you are on takes you to the one next to it",
              row() == [["d", "c"], True] and where()[0] == "agent" and where()[1] in ("d", "c"), f"{row()} {where()}")
        r.down()

        # ---- a desktop of yours added next to the row
        svc.set_row("d", "c", "e")
        r.goto(3)
        s.launch([sys.executable, os.path.join(HERE, "standin_app.py"), "Personal 4", "dev.agentworkspaces.TestPersonal4"],
                 "p4.log")
        Session.wait(lambda: r.st()["n_workspaces"] == 5, 20, 0.2)
        time.sleep(2.0)
        layouts, n = s.tiling_layouts()
        check(f"{T} Tiling Shell records a layout for a desktop of yours added next to the agent row",
              layouts == n == 5 and row() == [["d", "c", "e"], True], f"layouts={layouts} desktops={n} row={row()}")
        r.goto(0)
        time.sleep(0.8)

        # ---- disable, enable
        s.agent_app("d", "App D", "dev.agentworkspaces.TestAppD")
        s.agent_app("e", "App E", "dev.agentworkspaces.TestAppE")
        Session.wait(lambda: on_desktop("App D") == "d" and on_desktop("App E") == "e", 25, 0.2)
        time.sleep(1.5)
        errs = r.errors()
        check(f"{T} no JS errors up to here, Tiling Shell's included", not errs, errs[0][:300] if errs else "")
        s.ext_call("DisableExtension", UUID)
        time.sleep(1.5)
        r.overview(True)
        side = []
        for key in ("Right", "Left"):
            s.chord("Control_L", "Alt_L", key)
            time.sleep(1.0)
            side.append(s.eval("return [global.workspace_manager.get_active_workspace_index(), Main.overview.visible]"))
        r.overview(False)
        check(f"{T} extension disabled: Left/Right in the overview are GNOME's", side == [[1, True], [0, True]], str(side))
        svc.mute = True        # the row has to come back from the desktops themselves
        watch = Watch(s)
        s.ext_call("EnableExtension", UUID)
        time.sleep(2.5)
        seen = watch.stop()
        places = [on_desktop(f"App {i}") for i in "CDE"]
        check(f"{T} enabled again without an answer from the service: the same row in the same order, windows on theirs",
              row() == [["d", "c", "e"], True] and places == ["c", "d", "e"] and r.st()["n_workspaces"] == 5,
              f"{row()} {places} n={r.st()['n_workspaces']}")
        check(f"{T} re-enabling changes neither your focus nor your desktop", not seen, str(seen))
        svc.mute = False
        first = ctrl_alt("Up")
        walk = (first, ctrl_alt("Right"), ctrl_alt("Right"), ctrl_alt("Down"))
        check(f"{T} and the keys walk it", walk == (("agent", "d"), ("agent", "c"), ("agent", "e"), ("desktop", 0)), str(walk))

        # ---- drag a window out of one of them
        r.overview(True)
        ov = overview_row(r)
        clone = s.eval(J("""const t = @E@._layer.slots[1].thumbnail; const e = t._windows[0].get_transformed_extents();
                            return [e.get_x(), e.get_y(), e.get_width(), e.get_height()];"""))
        sx, sy = center(clone)
        tx, ty = center(ov["thumbs"][1])
        s.move(sx, sy)
        s._input("__aw.ptr.notify_button(t(), 1, Clutter.ButtonState.PRESSED); return 1")
        for i in range(1, 21):
            s._input(f"__aw.ptr.notify_absolute_motion(t(), {sx + (tx - sx) * i / 20}, {sy + (ty - sy) * i / 20}); return 1")
            time.sleep(0.04)
        time.sleep(0.3)
        s._input("__aw.ptr.notify_button(t(), 1, Clutter.ButtonState.RELEASED); return 1")
        time.sleep(1.2)
        check(f"{T} dragging a window from the second agent thumbnail onto your desktop 2 moves it there",
              on_desktop("App C") == 1 and r.st()["overview"], str(on_desktop("App C")))
        r.overview(False)

        errs = r.errors(reenabled=True)
        check(f"{T} no other JS errors after disable and enable (but Tiling Shell's own on re-enable)", not errs,
              errs[0][:300] if errs else "")
    finally:
        r.stop()


def suite_lifecycle():
    """Every key in every cell, where Down leads, disable/enable and the screen lock from the agent row and with the
    overview open, and a fixed number of workspaces being lowered under the agent row."""
    r = Rig(tag="lifecycle", agent=False).start()
    s = r.s
    try:
        T = "[lifecycle]"
        svc = FakeService(s)
        svc.set_row("a", "b", "c")
        for i in "abc":
            s.agent_app(i, f"App {i.upper()}", f"dev.agentworkspaces.TestApp{i.upper()}")

        def where():
            x = r.st()
            return ("agent", x["active_agent"]) if x["agent_active"] else ("desktop", x["active"])

        def press(*keys):
            s.chord(*keys)
            time.sleep(0.4)
            r.settle()
            return where()

        def ctrl_alt(key):
            return press("Control_L", "Alt_L", key)

        def places():
            return s.eval(J("""const m = @E@.model; return ['App A', 'App B', 'App C'].map(t => {
              const w = global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === t);
              return !w ? 'gone' : m.isAgent(w.get_workspace()) ? m.row[m.agentIndex(w.get_workspace())] : w.get_workspace().index(); });"""))

        def toggle():
            s.ext_call("DisableExtension", UUID)
            time.sleep(1.5)
            s.ext_call("EnableExtension", UUID)
            time.sleep(2.5)
            r.settle()

        def lock():
            s.eval("Main.sessionMode.pushMode('unlock-dialog'); return 1")
            time.sleep(1.5)
            s.eval("Main.sessionMode.popMode('unlock-dialog'); return 1")
            time.sleep(2.5)

        def view():
            """the overview's big view, as positions in your row (a hole or a stranger shows), and the agent thumbnails"""
            return s.eval(J("""const wm = global.workspace_manager, want = [];
              for (let i = 0; i < wm.n_workspaces; i++) want.push(wm.get_workspace_by_index(i));
              const v = Main.overview._overview.controls._workspacesDisplay._workspacesViews?.[0];
              const t = Main.overview._overview.controls._thumbnailsBox;
              return {visible: Main.overview.visible, n: want.length, thumbs: t.visible,
                      row: t._thumbnails.filter(x => x.state <= 4).map(x => want.indexOf(x.metaWorkspace)),
                      view: v?._workspaces ? Array.from(v._workspaces, x => x ? want.indexOf(x.metaWorkspace) : 'hole') : null,
                      slots: @E@._layer?.slots.length ?? 0};"""))

        Session.wait(lambda: places() == ["a", "b", "c"], 30, 0.3)
        time.sleep(1.5)
        check(f"{T} three agent apps on their desktops", places() == ["a", "b", "c"], str(places()))

        def counts():
            """what follows the number of workspaces: the Shell's count, the top bar's dots (all of them, also one that
            is on its way out), the overview's scroll range"""
            return s.eval("""return [global.workspace_manager.n_workspaces,
              Main.panel.statusArea.activities.get_first_child().get_children().length,
              Main.overview._overview.controls._workspaceAdjustment.upper];""")

        time.sleep(1.0)
        n = counts()
        check(f"{T} the top bar has one dot per desktop of yours, none for the agent desktops", n == [n[0]] * 3, str(n))
        svc.set_row("a", "b", "c", "extra")
        time.sleep(0.05)
        early = counts()
        time.sleep(1.0)
        svc.set_row("a", "b", "c")
        time.sleep(1.0)
        check(f"{T} no dot appears, not even for a moment, when an agent desktop comes or goes",
              early == n and counts() == n, str((n, early, counts())))
        s.ext_call("DisableExtension", UUID)
        time.sleep(1.5)
        off = counts()
        s.ext_call("EnableExtension", UUID)
        time.sleep(2.0)
        on = counts()
        check(f"{T} disabled, the dots are one per workspace again; enabled, one per desktop of yours",
              off == [off[0]] * 3 and off[0] >= n[0] + 3 and on == [n[0]] * 3, str((off, on)))

        # ---- every cell: a desktop
        r.goto(1)
        got = [ctrl_alt("Down"), ctrl_alt("Right"), ctrl_alt("Left"), press("Super_L", "End"), press("Super_L", "Home")]
        check(f"{T} desktop: Down does nothing; Right, Left, Super+End, Super+Home are GNOME's",
              got == [("desktop", 1), ("desktop", 2), ("desktop", 1), ("desktop", 3), ("desktop", 0)], str(got))
        s.eval("global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'Personal 1')"
               ".activate(global.get_current_time()); return 1")
        time.sleep(0.8)
        press("Control_L", "Shift_L", "Alt_L", "Right")
        got = s.eval("""const w = t => global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === t);
            const here = global.workspace_manager.get_active_workspace();
            return [w('Personal 1').get_workspace() === here, w('Personal 2').get_workspace() === here];""")
        check(f"{T} desktop: GNOME's move-window keys move your window (to your next desktop, and you with it)",
              got == [True, True] and where()[0] == "desktop", str((got, where())))

        # ---- every cell: the agent row, at the first, a middle and the last desktop
        r.goto(1)
        dead = [("Control_L", "Alt_L", "Up"), ("Super_L", "Home"), ("Super_L", "End"), ("Super_L", "Shift_L", "Home"),
                ("Super_L", "Shift_L", "End"), ("Control_L", "Shift_L", "Alt_L", "Up"), ("Control_L", "Shift_L", "Alt_L", "Down"),
                ("Control_L", "Shift_L", "Alt_L", "Left"), ("Control_L", "Shift_L", "Alt_L", "Right")]
        first = ctrl_alt("Up")
        cells = {}
        for name, walk in (("a", ["Left"]), ("b", ["Right"]), ("c", ["Right", "Right"])):
            for k in walk:
                ctrl_alt(k)
            here = where()
            cells[name] = (here, sorted({str(press(*keys)) for keys in dead}), places())
        check(f"{T} row: Up enters the first; Left is clamped there, Right at the last",
              first == ("agent", "a") and [cells[x][0] for x in "abc"] == [("agent", x) for x in "abc"], str((first, cells)))
        check(f"{T} row: Up, numbers, last and every move key do nothing at the first, a middle and the last desktop",
              all(cells[x][1] == [str(("agent", x))] and cells[x][2] == ["a", "b", "c"] for x in "abc"), str(cells))
        got = [ctrl_alt("Down")]
        for steps in (0, 1, 2):
            r.goto(steps)
            ctrl_alt("Up")
            for _ in range(steps):
                ctrl_alt("Right")
            got.append(ctrl_alt("Down"))
        check(f"{T} row: Down from the first, middle and last desktop returns to where you came from",
              got == [("desktop", 1), ("desktop", 0), ("desktop", 1), ("desktop", 2)], str(got))

        # ---- the overview
        r.goto(1)
        r.overview(True)
        up = (ctrl_alt("Up"), r.st()["overview"])
        r.overview(True)
        got = (ctrl_alt("Right"), ctrl_alt("Down"), r.st()["overview"])
        check(f"{T} overview: Up closes it and enters the first; Down up there closes it and returns",
              up == (("agent", "a"), False) and got == (("agent", "b"), ("desktop", 1), False), str((up, got)))

        # ---- keys pressed faster than the slides: the newest wins
        r.goto(1)
        ends = []
        for gap in (0.02, 0.15, 0.3):
            for seq in (("Up", "Down", "Up", "Down"), ("Up", "Down", "Up")):
                for key in seq:
                    s.chord("Control_L", "Alt_L", key)
                    time.sleep(gap)
                time.sleep(1.2)
                r.settle()
                ends.append((seq[-1], where()[0]))
                if where()[0] == "agent":
                    ctrl_alt("Down")
        check(f"{T} keys faster than the slides: you end where the last one leads",
              all(row == ("desktop" if key == "Down" else "agent") for key, row in ends), str(ends))

        # ---- the desktop you came from becomes empty while you are up there
        r.goto(1)
        ctrl_alt("Up")
        s.eval("""const ws = global.workspace_manager.get_workspace_by_index(1);
            global.get_window_actors().map(a => a.meta_window).filter(w => w.get_workspace() === ws && !w.is_on_all_workspaces())
              .forEach(w => w.delete(global.get_current_time())); return 1""")
        time.sleep(2.0)
        back = ctrl_alt("Down")
        check(f"{T} the desktop you came from is kept while you are up there, even emptied", back == ("desktop", 1), str(back))

        # ---- disable/enable and the lock screen keep where Down leads
        for name, fn in (("disabled and enabled", toggle), ("the screen locked and unlocked", lock),
                         ("disabled and enabled again", toggle), ("locked again", lock)):
            r.goto(0)
            ctrl_alt("Up")
            ctrl_alt("Right")
            fn()
            state = (where(), places(), r.model("m.row"))
            back = ctrl_alt("Down")
            check(f"{T} {name} while on the second agent desktop: still there, same row, Down returns to desktop 0",
                  state == (("agent", "b"), ["a", "b", "c"], ["a", "b", "c"]) and back == ("desktop", 0), f"{state} {back}")

        # ---- disable/enable with the overview open, from the last desktop and from the row
        for name, tag, start in (("your last desktop", "desktop", -1), ("an agent desktop", "row", -1),
                                 ("an agent desktop, from your first one", "row-first", 0)):
            r.goto(start % r.st()["n_workspaces"])
            if tag != "desktop":
                ctrl_alt("Up")
            here = where()
            r.overview(True)
            toggle()
            check(f"{T} re-enabled with the overview open on {name}: you are still there", where() == here, f"{here} {where()}")
            v = view()
            check(f"{T} re-enabled with the overview open on {name}: your thumbnail row holds your desktops, in order",
                  v["row"] == list(range(v["n"])), str(v))
            r.shot("reenabled-overview-" + tag)
            n = counts()
            press("Escape")
            time.sleep(1.0)
            closed = view()
            press("Super_L")
            time.sleep(1.5)
            again = view()
            press("Super_L")
            time.sleep(1.5)
            check(f"{T} re-enabled with the overview open on {name}: whole view, agent row drawn, closes and reopens",
                  v["view"] == list(range(v["n"])) and v["slots"] == 3 and not closed["visible"] and
                  again["view"] == list(range(again["n"])) and not r.st()["overview"], json.dumps([v, closed, again]))
            check(f"{T} re-enabled with the overview open on {name}: dots and your thumbnails as GNOME draws them",
                  n == [n[0]] * 3 and v["thumbs"] == (v["n"] > 2), str((n, v)))
            if r.st()["agent_active"]:
                ctrl_alt("Down")

        # ---- a fixed number of workspaces, lowered under the row: Mutter removes the agent desktops
        r.goto(0)
        for num in (3, 2):
            s.eval(f"""new Gio.Settings({{schema_id: 'org.gnome.desktop.wm.preferences'}}).set_int('num-workspaces', {num});
                       new Gio.Settings({{schema_id: 'org.gnome.mutter'}}).set_boolean('dynamic-workspaces', false); return 1""")
            time.sleep(4.0)
            got = (places(), r.model("m.row"), where())
            walk = (ctrl_alt("Up"), ctrl_alt("Right"), ctrl_alt("Right"), ctrl_alt("Down"))
            check(f"{T} fixed number lowered to {num}: every agent window is back on its own desktop, the keys walk the row",
                  got == (["a", "b", "c"], ["a", "b", "c"], ("desktop", 0)) and
                  walk == (("agent", "a"), ("agent", "b"), ("agent", "c"), ("desktop", 0)), f"{got} {walk}")

        errs = r.errors(reenabled=True)
        check(f"{T} no JS errors or workspace criticals (but Tiling Shell's own recursion on re-enable)", not errs,
              errs[0][:600] if errs else "")
    finally:
        r.stop()


def suite_many():
    r = Rig(monitors=("1024x768",), personal=2, tag="many", agent=False).start()
    s = r.s
    try:
        T = "[30 desktops, 1024x768]"
        svc = FakeService(s)
        ids = [f"w{i:02}" for i in range(30)]      # at GNOME's own thumbnail size (35 px here) about 25 fit
        svc.set_row(*ids)
        s.agent_app("w29", "App", "dev.agentworkspaces.TestAppMany")
        Session.wait(lambda: r.win_ws("dev.agentworkspaces.TestAppMany") == -1, 25, 0.2)
        time.sleep(1.5)
        r.overview(True)
        r.shot("overview")
        ov = overview_row(r)
        w = ov["agents"][0]["box"][2] if ov["agents"] else 0
        check(f"{T} overview: a row too wide for the monitor is drawn smaller, whole, in order, centred, without overlap",
              row_is_laid_out(ov, ids, same_size=False) and 0 < w < ov["thumbs"][0][2], json.dumps([ov["thumbs"][0], ov["agents"][0], ov["agents"][-1]]))
        s.click(*center(ov["agents"][-1]["box"]))
        Session.wait(lambda: r.st()["active_agent"] == "w29" and not r.st()["overview"], 8, 0.1)
        r.settle()
        check(f"{T} a click on the last one goes there", r.st()["active_agent"] == "w29", str(r.st()["active_agent"]))
        r.down()
        svc.set_row(*ids[:12])
        Session.wait(lambda: r.model("m.row.length") == 13, 8, 0.2)
        s.eval("global.get_window_actors().map(a => a.meta_window).find(w => w.get_title() === 'App').delete(global.get_current_time()); return 1")
        Session.wait(lambda: r.model("m.row.length") == 12, 8, 0.2)
        time.sleep(1.0)
        s.chord("Control_L", "Alt_L", "Up")
        time.sleep(0.4)
        d = dots(r)
        r.shot("popup-12")
        r.settle()
        px, _py, pw, _ph = d["pill"]
        check(f"{T} popup with the default maximum of 12: 12 diamonds, the first lit, all on the screen",
              d["diamonds"] == [True] + [False] * 11 and px >= 0 and px + pw <= 1024, json.dumps(d["pill"]))
        r.down()
        r.overview(True)
        r.shot("overview-12")
        ov = overview_row(r)
        check(f"{T} overview with 12: each the size of your desktops'", row_is_laid_out(ov, ids[:12]), json.dumps(ov["agents"][0]))
        r.overview(False)
        errs = r.errors()
        check(f"{T} no JS errors", not errs, errs[0][:300] if errs else "")
    finally:
        r.stop()


def main():
    global OUT
    OUT = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else None
    if OUT:
        os.makedirs(OUT, exist_ok=True)
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
    for name, fn in (("single", suite_single), ("one", suite_one), ("dual", suite_dual), ("static", suite_static),
                     ("grid", suite_grid), ("lifecycle", suite_lifecycle), ("many", suite_many)):
        if only in (None, name):
            print(f"\n=== {name} ===", flush=True)
            fn()
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed")
    for n in bad:
        print("  FAILED:", n)
    sys.exit(1 if bad else 0)


main()
