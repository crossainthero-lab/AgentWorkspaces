"""UNIT tests (no GNOME Shell): the native-workspace backend (aw/native.py) with a fake GNOME Shell extension API and
fake relays. Covers routing of agent input to the app under the pointer (stacking, menus, minimized and moved-out
windows), drags staying with the app they started in, the keyboard following the app the agent clicked, capture
scaling, and the honest refusals (clipboard, resizing the agent screen)."""
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from aw import native  # noqa: E402
from aw.native import NativeError, NativeSession, NativeWindowManager  # noqa: E402


def win(wid, pid, frame, stack, title="App", wtype="normal", on_agent=True, minimized=False):
    return {"id": wid, "title": title, "app_id": "app", "relay_pid": pid, "type": wtype, "transient_for": None,
            "frame": list(frame), "stack": stack, "on_agent_workspace": on_agent, "minimized": minimized,
            "maximized": False, "fullscreen": False, "focused": False, "settled": True}


class FakeApi:
    def __init__(self, wins, monitor=(1920, 1080)):
        self.wins = wins
        self.monitor = monitor
        self.captures = []
        self.actions = []

    def info(self):
        return {"monitor": {"width": self.monitor[0], "height": self.monitor[1], "scale": 1}}

    def windows(self, ws_id):
        return self.wins

    def capture(self, ws_id, path, region=None, scale=1.0):
        self.captures.append((region, scale))
        with open(path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + (960).to_bytes(4, "big") + (540).to_bytes(4, "big"))
        return {}

    def window_action(self, ws_id, window, action, args=None):
        self.actions.append((window, action, args))


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="awnative")
        os.makedirs(os.path.join(self.dir, "relays"))
        self.ws = types.SimpleNamespace(id="w1", dir=self.dir, rt=self.dir, apps={})
        self.sent = []

        def control(path, req):
            self.sent.append((int(os.path.basename(path).split(".")[0]), req))
            return {"ok": True, "client_pid": 0}
        self.patch = mock.patch.object(native.wlproxy, "control", control)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def relays(self, *pids):
        for p in pids:
            open(os.path.join(self.dir, "relays", f"{p}.sock"), "w").close()

    def ops(self, pid=None):
        return [(p, r["op"], r.get("action")) for p, r in self.sent if pid is None or p == pid]


class Routing(Base):
    def test_click_goes_to_the_topmost_window_under_the_pointer(self):
        self.relays(100, 200)
        api = FakeApi([win(1, 100, (0, 32, 800, 600), 1, "Below"), win(2, 200, (400, 300, 800, 600), 0, "Above")])
        s = NativeSession(self.ws, api)
        s.click(500, 400)                  # inside both: the one on top (stack 0)
        self.assertIn((200, "pointer", "click"), self.ops())
        self.assertNotIn((100, "pointer", "click"), self.ops())
        self.assertIn((100, "dismiss", None), self.ops(), "menus the agent left open elsewhere are closed")
        self.assertEqual(s.kbd_relay, 200, "the keyboard follows the app the agent clicked")

    def test_minimized_and_moved_out_windows_are_not_hit(self):
        self.relays(100, 200)
        api = FakeApi([win(1, 100, (0, 0, 800, 600), 0, minimized=True),
                       win(2, 200, (0, 0, 800, 600), 1, on_agent=False)])
        s = NativeSession(self.ws, api)
        self.assertEqual(s.click(100, 100), {"hit": None})
        self.assertFalse([o for o in self.ops() if o[1] == "pointer"])

    def test_a_drag_stays_with_the_app_it_started_in(self):
        self.relays(100, 200)
        api = FakeApi([win(1, 100, (0, 0, 500, 500), 0), win(2, 200, (600, 0, 500, 500), 1)])
        s = NativeSession(self.ws, api)
        s.drag(100, 100, 800, 100, steps=3)
        pointer = [(p, a) for p, op, a in self.ops() if op == "pointer"]
        self.assertEqual(pointer[0], (100, "down"))
        self.assertTrue(all(p == 100 for p, _ in pointer), pointer)
        self.assertEqual(pointer[-1], (100, "up"))

    def test_menus_are_hit_and_sent_without_a_target_window(self):
        self.relays(100)
        api = FakeApi([win(5, 100, (100, 100, 200, 150), 0, "", wtype="popup_menu"), win(1, 100, (0, 0, 800, 600), 1)])
        s = NativeSession(self.ws, api)
        s.click(150, 150)
        req = next(r for p, r in self.sent if r["op"] == "pointer")
        self.assertNotIn("target", req)
        self.assertEqual([f["seq"] for f in req["frames"]], [1], "only toplevels are frames")

    def test_keys_without_a_click_go_to_the_top_window(self):
        self.relays(100, 200)
        api = FakeApi([win(1, 100, (0, 0, 800, 600), 1), win(2, 200, (0, 0, 800, 600), 0)])
        s = NativeSession(self.ws, api)
        s.type_text("hi")
        self.assertEqual(self.ops(), [(200, "type", None)])

    def test_no_window_no_keys(self):
        s = NativeSession(self.ws, FakeApi([]))
        with self.assertRaises(NativeError) as e:
            s.key("Return")
        self.assertEqual(e.exception.code, "E_NO_WINDOW")

    def test_pointer_is_clamped_to_the_agent_screen(self):
        self.relays(100)
        api = FakeApi([win(1, 100, (0, 0, 1920, 1080), 0)])
        s = NativeSession(self.ws, api)
        s.pointer_move(5000, -20)
        self.assertEqual(s.pos, (1919.0, 0.0))


class Screen(Base):
    def test_display_is_the_primary_monitor(self):
        info = NativeSession(self.ws, FakeApi([], (3440, 1440))).display_info()
        self.assertEqual((info["outputs"][0]["width"], info["outputs"][0]["height"]), (3440, 1440))

    def test_capture_scales_to_max_width_on_the_gpu(self):
        api = FakeApi([], (1920, 1080))
        png = NativeSession(self.ws, api).capture_png(max_width=960)
        self.assertEqual(api.captures, [(None, 0.5)])
        self.assertEqual(native.png_size(png), (960, 540))
        self.assertFalse([f for f in os.listdir(self.dir) if f.startswith(".capture")], "the temporary file is removed")

    def test_honest_refusals(self):
        s = NativeSession(self.ws, FakeApi([]))
        for fn in (lambda: s.set_clipboard("x"), lambda: s.get_clipboard(), lambda: s.set_display(800, 600)):
            with self.assertRaises(NativeError) as e:
                fn()
            self.assertEqual(e.exception.code, "E_UNSUPPORTED")


class Windows(Base):
    def test_list_and_actions_use_mutter(self):
        self.relays(100)
        api = FakeApi([win(1, 100, (10, 20, 300, 200), 0, "Doc"), win(9, 100, (0, 0, 50, 50), 0, "", wtype="tooltip")])
        s = NativeSession(self.ws, api)
        wm = NativeWindowManager(self.ws, lambda: s)
        lst = wm.list()
        self.assertEqual([w["id"] for w in lst], [1])
        self.assertEqual(lst[0]["geometry"], {"x": 10, "y": 20, "width": 300, "height": 200})
        with mock.patch.object(native.time, "sleep"):
            wm.set_geometry(1, x=5, y=6)
            wm.action(1, "maximize")
            with self.assertRaises(NativeError):
                wm.action(1, "explode")
        self.assertEqual(api.actions, [(1, "move_resize", {"x": 5, "y": 6}), (1, "maximize", None)])


class Availability(unittest.TestCase):
    """Native workspaces only when the extension that serves them answers. An older extension owns the same bus name
    (it stays loaded in the running shell until the next login) and has no Info."""
    def test_only_an_extension_that_answers_info_counts(self):
        from unittest import mock
        from aw import shellapi
        api = shellapi.ShellApi()
        conn = mock.Mock()
        owned = conn.call_sync.return_value.unpack
        with mock.patch.object(api, "_connection", return_value=conn):
            owned.return_value = (True,)
            with mock.patch.object(api, "_call", side_effect=shellapi.ShellApiError("E_NO_SHELL", "UnknownMethod")):
                self.assertFalse(api.available(), "older extension")
            with mock.patch.object(api, "_call", return_value={"wayland_display": "wayland-0"}):
                self.assertTrue(api.available())
            owned.return_value = (False,)
            with mock.patch.object(api, "_call", side_effect=AssertionError("asked with nobody on the name")):
                self.assertFalse(api.available(), "no extension")


if __name__ == "__main__":
    unittest.main()
