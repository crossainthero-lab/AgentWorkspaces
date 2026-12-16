"""UNIT tests (no GNOME Shell, no X server): the per-workspace X display (aw/x11.py), including the real relay process
with a satellite that cannot start, the app environment, and hit-testing of a window with a titlebar subsurface."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from aw import manager, wlproxy, x11  # noqa: E402


def script(path, body):
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, 0o755)
    return path


class DisplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="awx")
        self.rt = os.path.join(self.tmp, "rt")
        os.makedirs(self.rt)
        self.sat = script(os.path.join(self.tmp, "sat"), "exit 1")
        script(os.path.join(self.tmp, "Xwayland"), "exit 0")
        p = mock.patch.dict(os.environ, {"AW_X11_TMP": self.tmp, "AW_XWAYLAND_SATELLITE": self.sat,
                                         "PATH": self.tmp + os.pathsep + os.environ["PATH"]})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp)
        self.opened = []
        self.addCleanup(lambda: [d.close() for d in self.opened])

    def display(self):
        d = x11.Display(self.rt, os.path.join(self.rt, "wayland-0"), lambda m: None)
        d.open()
        self.opened.append(d)
        return d

    def test_claims_number_lock_socket_and_cookie(self):
        d = self.display()
        self.assertEqual(d.error, "")
        with open(os.path.join(self.tmp, f".X{d.number}-lock")) as f:
            self.assertEqual(int(f.read()), os.getpid())
        env = x11.client_env(self.rt)
        self.assertEqual(env["DISPLAY"], f":{d.number}")
        self.assertEqual(os.stat(env["XAUTHORITY"]).st_mode & 0o777, 0o600)
        self.assertEqual(x11.describe(self.rt), {"display": f":{d.number}", "state": "on demand"})
        self.assertIsNone(d.proc, "nothing may run before the first client")

    @unittest.skipUnless(shutil.which("xauth"), "needs xauth")
    def test_xauth_reads_the_cookie_file(self):
        path = os.path.join(self.tmp, "auth")
        with open(path, "wb") as f:
            f.write(x11.xauthority(237, bytes(range(16))))
        out = subprocess.run(["xauth", "-n", "-f", path, "list"], capture_output=True, text=True, check=True).stdout
        self.assertIn("MIT-MAGIC-COOKIE-1", out)
        self.assertIn("000102030405060708090a0b0c0d0e0f", out)

    def test_two_workspaces_get_different_displays(self):
        a = self.display()
        self.rt = os.path.join(self.tmp, "rt2")
        os.makedirs(self.rt)
        b = self.display()
        self.assertNotEqual(a.number, b.number)

    def test_a_live_lock_is_respected_and_a_stale_one_reclaimed(self):
        n = x11.FIRST_DISPLAY
        with open(os.path.join(self.tmp, f".X{n}-lock"), "w") as f:
            f.write("%10d\n" % os.getppid())
        dead = subprocess.Popen(["true"])
        dead.wait()
        d = self.display()
        self.assertEqual(d.number, n + 1)
        d.close()
        with open(os.path.join(self.tmp, f".X{n}-lock"), "w") as f:
            f.write("%10d\n" % dead.pid)
        self.assertEqual(self.display().number, n)

    def test_close_leaves_nothing_behind(self):
        d = self.display()
        n = d.number
        d.close()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, f".X{n}-lock")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".X11-unix", f"X{n}")))
        self.assertEqual(x11.client_env(self.rt), {})

    def test_missing_satellite_is_explained(self):
        os.environ["AW_XWAYLAND_SATELLITE"] = os.path.join(self.tmp, "nope")
        d = self.display()
        self.assertIn("not installed", d.error)
        self.assertEqual(x11.client_env(self.rt), {})
        self.assertIn("install.sh", x11.describe(self.rt)["error"])

    def test_a_workspace_from_before_the_upgrade_says_restart(self):
        self.assertIn("restart it", x11.describe(self.rt)["error"])

    def test_a_display_whose_socket_is_gone_is_not_handed_out(self):
        d = self.display()
        os.unlink(os.path.join(self.tmp, ".X11-unix", f"X{d.number}"))
        self.assertEqual(x11.client_env(self.rt), {})

    def test_hint(self):
        running = {"display": ":200", "state": "on demand"}
        self.assertEqual(x11.hint("Segmentation fault", running), "")
        self.assertIn(":200", x11.hint("Error: Can't open display: :0", running))
        self.assertIn("boom", x11.hint("cannot open display", {"state": "unavailable", "error": "boom"}))


class RelayProcessTest(unittest.TestCase):
    """The real `aw.wlproxy serve --x11` with a satellite that exits at once."""

    def test_clients_are_turned_away_instead_of_hanging(self):
        tmp = tempfile.mkdtemp(prefix="awx")
        self.addCleanup(shutil.rmtree, tmp)
        rt = os.path.join(tmp, "rt")
        os.makedirs(rt)
        starts = os.path.join(tmp, "starts")
        sat = script(os.path.join(tmp, "sat"), f"echo x >> {starts}; exit 7")
        script(os.path.join(tmp, "Xwayland"), "exit 0")
        env = dict(os.environ, AW_X11_TMP=tmp, AW_XWAYLAND_SATELLITE=sat, PATH=tmp + os.pathsep + os.environ["PATH"])
        p = subprocess.Popen([sys.executable, "-m", "aw.wlproxy", "serve", "--x11", "--listen", os.path.join(rt, "wayland-0"),
                              "--upstream", "/nonexistent", "--log", os.path.join(tmp, "log")], cwd=ROOT, env=env)
        try:
            end = time.time() + 10
            while not os.path.exists(os.path.join(rt, "wayland-0")) and time.time() < end:
                time.sleep(0.05)
            xenv = x11.client_env(rt) if os.environ.update({"AW_X11_TMP": tmp}) is None else {}
            path = os.path.join(tmp, ".X11-unix", "X" + xenv["DISPLAY"][1:])
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(20)
            t0 = time.time()
            s.connect(path)
            self.assertEqual(s.recv(1), b"", "the client must be hung up on once the server has failed repeatedly")
            self.assertLess(time.time() - t0, 15)
            s.close()
            with open(starts) as f:
                self.assertEqual(len(f.read().split()), x11.MAX_QUICK_EXITS)
            with open(os.path.join(rt, "x11.json")) as f:
                err = json.load(f)["error"]
            self.assertIn("exit code 7", err)
            self.assertIn("journalctl", err)
        finally:
            os.environ.pop("AW_X11_TMP", None)
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        self.assertFalse(os.path.exists(path), "the display socket goes with the workspace")


class AppEnvTest(unittest.TestCase):
    def env(self, xenv, extra=None):
        m = manager.Manager.__new__(manager.Manager)
        m._user_env = lambda: {"DISPLAY": ":0", "XAUTHORITY": "/run/user/1000/.mutter-Xwaylandauth.X", "HOME": "/h"}
        ws = manager.Workspace(id="wabc123", name="t")
        with mock.patch.object(x11, "client_env", lambda rt: dict(xenv)):
            return m.app_env(ws, extra)

    def test_the_workspace_display_replaces_yours(self):
        e = self.env({"DISPLAY": ":201", "XAUTHORITY": "/rt/Xauthority"}, {"DISPLAY": ":0"})
        self.assertEqual((e["DISPLAY"], e["XAUTHORITY"]), (":201", "/rt/Xauthority"))
        self.assertEqual(e["GDK_BACKEND"], "wayland,x11")
        self.assertEqual(e["QT_QPA_PLATFORM"], "wayland;xcb")

    def test_without_a_display_neither_yours_nor_its_cookie_leaks(self):
        e = self.env({})
        self.assertNotIn("DISPLAY", e)
        self.assertNotIn("XAUTHORITY", e)
        self.assertEqual(e["GDK_BACKEND"], "wayland")


class SubsurfaceGeometryTest(unittest.TestCase):
    """A window without set_window_geometry and with a 25 px titlebar subsurface above it (xwayland-satellite)."""

    def setUp(self):
        a, b = socket.socketpair()
        c, d = socket.socketpair()
        for s in (a, b, c, d):
            self.addCleanup(s.close)
        r = self.r = wlproxy.Relay(a, c)
        for sid in (10, 11):
            r.surfaces[sid] = wlproxy.Surface(sid)
            r.surfaces[sid].has_buffer = True
        r.xdg[20] = 10
        t = wlproxy.Toplevel(30, 20, 1)
        t.title = "xev"
        r.toplevels[30] = t
        r.role_of_xdg[20] = ("toplevel", 30)
        r.subsurfaces[40] = [11, 10, 0, -25]
        self.frames = [{"title": "xev", "frame": [1000, 500, 600, 525], "seq": 1}]

    def test_the_content_is_below_the_titlebar(self):
        self.assertEqual(self.r.hit(1100, 625, self.frames), (10, 100, 100, "toplevel", 30))

    def test_the_titlebar_is_its_own_surface(self):
        self.assertEqual(self.r.hit(1590, 510, self.frames), (11, 590, 10, "subsurface", 30))

    def test_a_hidden_titlebar_takes_no_space(self):
        self.r.surfaces[11].has_buffer = False
        self.assertEqual(self.r.hit(1100, 600, self.frames), (10, 100, 100, "toplevel", 30))

    def test_explicit_geometry_wins(self):
        self.r.geom[20] = (12, 8, 600, 525)
        self.assertEqual(self.r.hit(1100, 600, self.frames), (10, 112, 108, "toplevel", 30))


if __name__ == "__main__":
    unittest.main()
