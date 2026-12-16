#!/usr/bin/python3 -I
"""The extension alone in a plain GNOME Shell: keys, the service, the lock screen, disable, and the migration.

One ISOLATED headless GNOME Shell (gnome_session.Session: private D-Bus, private HOME, keyfile settings, input through the
shell's own virtual devices; nothing touches the real session), with no other extension. The AgentWorkspaces service is a
stand-in (gnome_session.FakeService). The settings start as an earlier version of the extension left them after a crash:
accelerators removed from two GNOME keys and recorded in `backup`. run_layers.py covers the agent row itself next to the
developer's extensions.

    run_isolated.py [--out DIR] [--keep]
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE]
from gnome_session import Session, FakeService, UUID  # noqa: E402

E = f"Main.extensionManager.lookup('{UUID}').stateObj"
OUT = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else None
RESULTS = []
WM = "org.gnome.desktop.wm.keybindings"
GNOME_KEYS = {
    "switch-to-workspace-up": ["<Control><Alt>Up"],
    "switch-to-workspace-down": ["<Control><Alt>Down"],
    "switch-to-workspace-left": ["<Super>Page_Up", "<Super>KP_Prior", "<Super><Alt>Left", "<Control><Alt>Left"],
    "switch-to-workspace-right": ["<Super>Page_Down", "<Super>KP_Next", "<Super><Alt>Right", "<Control><Alt>Right"],
}
VERTICAL = "global.workspace_manager.override_workspace_layout(Meta.DisplayCorner.TOPLEFT, false, {}, {}); return 1"


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"   [{detail}]" if detail else ""), flush=True)


class Shell:
    def __init__(self, s):
        self.s = s

    def st(self):
        return json.loads(self.s.eval(f"return {E}.State()"))

    def where(self):
        """('agent', id) or ('desktop', index)"""
        x = self.st()
        return ("agent", x["active_agent"]) if x["agent_active"] else ("desktop", x["shell_active"])

    def settle(self):
        Session.wait(lambda: not self.s.eval(f"return !!{E}._transition?.running"), 6, 0.1)
        time.sleep(0.35)

    def press(self, *keys):
        self.s.chord(*keys)
        time.sleep(0.3)
        self.settle()

    def ctrl_alt(self, key):
        self.press("Control_L", "Alt_L", key)

    def active(self):
        return self.s.eval("return global.workspace_manager.get_active_workspace_index()")

    def goto(self, i):
        self.s.eval(f"global.workspace_manager.get_workspace_by_index({i}).activate(global.get_current_time()); return 1")
        time.sleep(0.8)

    def overview(self, show):
        self.s.eval(f"Main.overview.{'show' if show else 'hide'}(); return 1")
        time.sleep(1.8 if show else 1.0)

    def keys(self):
        return {k: self.s.settings_get(WM, k) for k in [*GNOME_KEYS, "move-to-workspace-up", "move-to-workspace-down"]}

    def shot(self, name):
        if OUT:
            self.s.shot(os.path.join(OUT, f"isolated-{name}.png"))


def main():
    if OUT:
        os.makedirs(OUT, exist_ok=True)
    # as an earlier version left them: Ctrl+Shift+Alt+Up/Down taken out and recorded; <Super>Up added by the user since
    backup = json.dumps({k: {"before": [a], "removed": [a]} for k, a in (
        ("move-to-workspace-up", "<Control><Shift><Alt>Up"), ("move-to-workspace-down", "<Control><Shift><Alt>Down"))})
    s = Session(monitors=("1280x720",), keep="--keep" in sys.argv,
                own_settings=f"[org/gnome/shell/extensions/agent-workspaces]\ntest-hooks=true\nbackup='{backup}'\n",
                extra_keyfile=f"[{WM.replace('.', '/')}]\nmove-to-workspace-up=['<Super>Up']\nmove-to-workspace-down=@as []\n")
    try:
        s.start()
        r = Shell(s)
        time.sleep(2.0)
        s.eval("Main.overview.hide(); return 1")
        time.sleep(1.0)

        # ---- migration
        k = r.keys()
        check("migration: GNOME gets back the accelerators an earlier version removed, and keeps the one added since",
              sorted(k["move-to-workspace-up"]) == ["<Control><Shift><Alt>Up", "<Super>Up"] and
              k["move-to-workspace-down"] == ["<Control><Shift><Alt>Down"], json.dumps(k))
        check("migration: the backup is cleared", r.st()["backup"] == "")
        check("GNOME's workspace switching keys are left exactly as they were", all(k[x] == v for x, v in GNOME_KEYS.items()),
              json.dumps(k))

        # ---- a window of yours, so that there is a desktop and GNOME's trailing empty one
        s.launch([sys.executable, os.path.join(HERE, "standin_app.py"), "Mine", "dev.agentworkspaces.TestPersonal"], "p.log")
        # (mapped and focused, not only created: leaving while it is still on its way would make GNOME announce it as ready)
        Session.wait(lambda: r.st()["focus"] == "Mine", 20, 0.3)
        time.sleep(1.0)

        # ---- no service and no way to start one
        before = r.st()
        r.ctrl_alt("Up")
        st = r.st()
        check("no service: Ctrl+Alt+Up still goes up to the empty agent desktop; no new window, desktop or notification",
              st["agent_active"] and st["row"] == [None] and st["window_actors"] == before["window_actors"] and
              st["n_workspaces"] == before["n_workspaces"] and st["notifications"] == before["notifications"] and
              st["wg"] == [0, 0, 0], json.dumps({x: st[x] for x in ("row", "n_workspaces", "notifications", "wg")}))
        r.ctrl_alt("Down")
        Session.wait(lambda: "could not be started" in open(s.log, errors="replace").read(), 15, 0.3)
        log = open(s.log, errors="replace").read()
        check("... why the service is not there is in the shell log only", "could not be started" in log and
              "no agent-workspaces command found" in log)

        # ---- with the service
        svc = FakeService(s)
        r.ctrl_alt("Up")
        Session.wait(lambda: r.st()["row"] == ["dflt"], 10, 0.2)
        st = r.st()
        check("up: the service is asked for its list, then for the default desktop, then its list again; never workspace.enter",
              svc.calls == ["workspace.list", "workspace.ensure_default", "workspace.list"], str(svc.calls))
        check("the row holds the running native workspaces only", st["row"] == ["dflt"] and st["active_agent"] == "dflt",
              json.dumps(st["row"]))
        r.shot("up")
        r.ctrl_alt("Up")
        check("Ctrl+Alt+Up up there does nothing", r.where() == ("agent", "dflt"), str(r.where()))
        r.ctrl_alt("Down")
        check("Ctrl+Alt+Down comes back to the desktop you came from", r.where() == ("desktop", 0), str(r.where()))
        svc.calls.clear()
        r.ctrl_alt("Up")
        time.sleep(0.5)
        check("up again: only the list is asked for", svc.calls == ["workspace.list"] and r.where() == ("agent", "dflt"),
              str(svc.calls))
        r.ctrl_alt("Down")
        info = s.api("Info")
        check("Info reports row_version 2 and the row", info["row_version"] == 2 and info["row"] == ["dflt"] and
              info["active_agent"] is None, json.dumps({x: info[x] for x in ("row_version", "row", "active_agent")}))

        # ---- your desktops
        r.ctrl_alt("Right")
        a = r.active()
        r.ctrl_alt("Right")
        b = r.active()
        r.ctrl_alt("Left")
        check("Ctrl+Alt+Left/Right walk your desktops only", (a, b, r.active()) == (1, 1, 0) and not r.st()["agent_active"],
              str((a, b, r.active())))

        # ---- the public D-Bus methods
        s.api("Enter")
        time.sleep(0.4)
        r.settle()
        up = r.where()
        s.api("Return")
        time.sleep(0.4)
        r.settle()
        check("Enter and Return on D-Bus do what the keys do", up == ("agent", "dflt") and r.where() == ("desktop", 0),
              str((up, r.where())))

        # ---- a vertical workspace layout: everything is GNOME's
        s.eval(VERTICAL.format(-1, 1))
        r.ctrl_alt("Down")
        down = r.where()
        r.ctrl_alt("Up")
        check("vertical layout: Ctrl+Alt+Up/Down are GNOME's own and never lead into the agent row",
              down == ("desktop", 1) and r.where() == ("desktop", 0), str((down, r.where())))
        s.eval(VERTICAL.format(1, -1))

        # ---- the lock screen
        s.eval("Main.sessionMode.pushMode('unlock-dialog'); return 1")
        time.sleep(1.5)
        s.api("Enter")
        time.sleep(0.8)
        locked = r.st()["agent_active"]
        svc.set_row("dflt", "two")
        time.sleep(0.8)
        s.eval("Main.sessionMode.popMode('unlock-dialog'); return 1")
        time.sleep(1.5)
        check("locked: Enter does nothing, SetRow still works", locked is False and s.ext_state(UUID) == 1 and
              r.st()["row"] == ["dflt", "two"], str((locked, r.st()["row"])))

        # ---- disabled
        r.goto(0)
        keys = r.keys()
        s.ext_call("DisableExtension", UUID)
        time.sleep(1.5)
        r.ctrl_alt("Right")
        a = r.active()
        r.ctrl_alt("Left")
        b = r.active()
        r.overview(True)
        r.ctrl_alt("Right")
        c = (r.active(), s.eval("return Main.overview.visible"))
        r.ctrl_alt("Left")
        d = (r.active(), s.eval("return Main.overview.visible"))
        r.overview(False)
        check("disabled: GNOME's own handlers are back, on the desktop and in the overview",
              (a, b) == (1, 0) and c == (1, True) and d == (0, True), str((a, b, c, d)))
        check("disabling writes no GNOME key", {x: s.settings_get(WM, x) for x in keys} == keys)
        svc.calls.clear()
        s.ext_call("EnableExtension", UUID)
        time.sleep(2.0)
        r.ctrl_alt("Up")
        check("enabled again: the service is asked for its list, and Ctrl+Alt+Up enters the row",
              svc.calls[:1] == ["workspace.list"] and r.where() == ("agent", "dflt") and r.st()["row"] == ["dflt", "two"],
              str((svc.calls, r.where(), r.st()["row"])))
        r.ctrl_alt("Down")

        errs = s.shell_errors()
        check("no JS errors or workspace criticals in the shell log", not errs, errs[0] if errs else "")
    finally:
        s.stop()
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed")
    for n in bad:
        print("  FAILED:", n)
    return 1 if bad else 0


sys.exit(main())
