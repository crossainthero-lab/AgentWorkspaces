"""REAL INTEGRATION TEST: Google Chrome through the AgentWorkspaces relay (aw/wlproxy.py), the piece that sits between
an agent's app and GNOME Shell in a native workspace.

Chrome is the heaviest client an agent runs: a browser process and a GPU process, each with its own Wayland connection,
dmabuf buffers and their file descriptors, many protocols. The upstream here is a private headless labwc on the GPU's
render node, not GNOME Shell: Chrome 152 crashes (SIGSEGV in its own code, the browser process) against a HEADLESS
GNOME Shell with or without the relay, so the isolated GNOME harness cannot run it. Chrome on the real GNOME Shell runs
as a Wayland client already (--ozone-platform=wayland); what is checked here is that the relay carries it unchanged.

Checks: Chrome opens its window through the relay (both processes relayed); the page is drawn (screencopy of the
compositor shows the page's colour); agent typing through the relay's control socket reaches the page and Ctrl+A then
typing replaces the text (the page title follows the text). Nothing is shown on your desktop: labwc is headless.
Requirements: labwc, /usr/bin/google-chrome, a render node.
"""
import glob
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from aw import wlproxy  # noqa: E402
from aw.session import WorkspaceSession  # noqa: E402

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Agent page</title></head>
<body style="margin:0;background:#f4efe6"><div style="height:200px;background:#c2410c"></div>
<input id="f" autofocus style="font-size:40px;width:80%" oninput="document.title = 'typed: ' + this.value"></body></html>"""


def wait(pred, timeout, step=0.2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


@unittest.skipUnless(shutil.which("labwc") and os.path.exists("/usr/bin/google-chrome") and glob.glob("/dev/dri/renderD*"),
                     "needs labwc, Google Chrome and a render node")
class ChromeThroughRelay(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="aw-relay-chrome-", dir=f"/run/user/{os.getuid()}")
        os.chmod(self.base, 0o700)
        self.rt, self.home = os.path.join(self.base, "rt"), os.path.join(self.base, "home")
        for d in (self.rt, self.home, os.path.join(self.rt, "relays")):
            os.makedirs(d, mode=0o700)
        self.procs = []
        node = sorted(glob.glob("/dev/dri/renderD*"))[0]
        self.spawn(["labwc"], {"PATH": "/usr/bin:/bin", "HOME": self.home, "XDG_RUNTIME_DIR": self.rt, "WLR_BACKENDS": "headless",
                               "WLR_LIBINPUT_NO_DEVICES": "1", "WLR_RENDERER": "gles2", "WLR_RENDER_DRM_DEVICE": node,
                               "LANG": "C.UTF-8", "XDG_DATA_DIRS": "/usr/share"}, "labwc.log")
        self.up = wait(lambda: (sorted(glob.glob(self.rt + "/wayland-[0-9]")) or [None])[0], 10, 0.05)
        self.assertIsNotNone(self.up, "labwc did not start")
        self.spawn([sys.executable, "-m", "aw.wlproxy", "serve", "--listen", self.rt + "/wayland-relay", "--upstream", self.up,
                    "--ctl-dir", self.rt + "/relays", "--log", self.base + "/relay.log", "--workspace", "chrome-test"],
                   {"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": self.rt, "HOME": self.home}, "relay.out", cwd=ROOT)
        self.assertTrue(wait(lambda: os.path.exists(self.rt + "/wayland-relay"), 5, 0.05))

    def tearDown(self):
        for p in reversed(self.procs):
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        wait(lambda: all(p.poll() is not None for p in self.procs), 5)
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait(2)
        shutil.rmtree(self.base, ignore_errors=True)

    def spawn(self, argv, env, log, **kw):
        with open(os.path.join(self.base, log), "ab") as out:
            p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True, **kw)
        self.procs.append(p)
        return p

    def titles(self, ws):
        return [t.get("title") or "" for t in ws.toplevels_snapshot()]

    def test_chrome_draws_and_takes_agent_typing_through_the_relay(self):
        page = os.path.join(self.base, "page.html")
        with open(page, "w") as f:
            f.write(PAGE)
        chrome = self.spawn(["/usr/bin/google-chrome", f"--user-data-dir={self.home}/profile", "--ozone-platform=wayland",
                             "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--disable-sync",
                             "--disable-background-networking", "file://" + page],
                            {"PATH": "/usr/bin:/bin", "HOME": self.home, "XDG_RUNTIME_DIR": self.rt, "WAYLAND_DISPLAY": "wayland-relay",
                             "LANG": "C.UTF-8", "XDG_DATA_DIRS": "/usr/share", "GSETTINGS_BACKEND": "memory", "NO_AT_BRIDGE": "1"},
                            "chrome.log")
        ws = WorkspaceSession(self.up)
        ws.key("Escape")     # a headless labwc's seat has a keyboard once one exists (GNOME's always has one)
        self.assertTrue(wait(lambda: any("Agent page" in t for t in self.titles(ws)), 30, 0.5), self.titles(ws))
        time.sleep(1.5)
        self.assertIsNone(chrome.poll(), "Chrome exited")
        with open(self.base + "/relay.log") as f:
            relayed = f.read().count(f"relay for app pid {chrome.pid}")
        self.assertGreaterEqual(relayed, 2, "the browser and the GPU process each through the relay")

        from PIL import Image
        im = Image.open(io.BytesIO(ws.screenshot_png())).convert("RGB")
        px = [im.getpixel((x, y)) for x in range(0, im.width, 40) for y in range(0, im.height, 20)]
        orange = sum(1 for p in px if abs(p[0] - 0xc2) < 30 and abs(p[1] - 0x41) < 30 and abs(p[2] - 0x0c) < 30)
        self.assertGreater(orange, 40, "the page Chrome drew is on the compositor's screen")

        ctl = wait(lambda: next((c for c in glob.glob(self.rt + "/relays/*.sock")
                                 if any("Agent page" in (t["title"] or "") for t in wlproxy.control(c, {"op": "state"})["toplevels"])), None), 10)
        self.assertIsNotNone(ctl, "the relay that carries Chrome's window")
        wlproxy.control(ctl, {"op": "type", "text": "first draft"})
        self.assertTrue(wait(lambda: any(t.endswith("typed: first draft - Google Chrome") or "typed: first draft" in t
                                         for t in self.titles(ws)), 10), self.titles(ws))
        wlproxy.control(ctl, {"op": "key", "combo": "ctrl+a"})
        wlproxy.control(ctl, {"op": "type", "text": "Hello from the agent"})
        self.assertTrue(wait(lambda: any("typed: Hello from the agent" in t for t in self.titles(ws)), 10), self.titles(ws))


if __name__ == "__main__":
    unittest.main()
