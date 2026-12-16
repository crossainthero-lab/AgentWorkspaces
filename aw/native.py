"""Native workspaces: the agent's apps are ordinary GNOME windows on the agent workspace of YOUR GNOME Shell.

How it fits together (docs/native-workspaces.md):

  agent app --Wayland--> relay (aw/wlproxy.py, one process per app connection) --Wayland--> GNOME Shell (Mutter)
                              ^ input, by JSON over <rt>/relays/<pid>.sock          ^ windows, capture: D-Bus
                              |                                                     |  (the GNOME Shell extension)
                              +------------------ this module ----------------------+

* Windows, positions, stacking and the capture of the agent's screen come from the GNOME Shell extension.
* Pointer and keyboard input goes to the app through its relay, which delivers it on the app's own pointer and keyboard
  objects. Mutter (one seat) is not involved, so your pointer, keyboard focus and windows are never touched.

Agent coordinates are the logical pixels of the agent's screen: your primary monitor, origin top-left.

This is workspace-level separation of windows, focus and input. It is NOT process or security isolation: the apps run
as you .
"""
from __future__ import annotations

import os
import secrets
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import wlproxy
from .shellapi import ShellApi, ShellApiError

TOPLEVEL_TYPES = ("normal", "dialog", "modal_dialog", "utility", "toolbar", "splashscreen")


class NativeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def png_size(data: bytes) -> Tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise NativeError("E_CAPTURE", "the capture is not a PNG")
    return struct.unpack(">II", data[16:24])


class NativeSession:
    """The interface aw.daemon uses for a workspace (screen, pointer, keyboard), for a native workspace."""

    def __init__(self, ws, api: ShellApi):
        self.ws = ws
        self.api = api
        self.lock = threading.RLock()
        self.pos: Tuple[float, float] = (0.0, 0.0)
        self.kbd_relay: Optional[int] = None      # the app the agent's keyboard goes to: the one it last clicked
        self.drag_relay: Optional[int] = None
        self.alive = True
        self.epoch = 0
        self._info: Optional[Dict[str, Any]] = None
        self._info_at = 0.0

    def close(self):
        self.alive = False

    # ---- what the shell knows ----------------------------------------------------------------------------------
    def info(self, max_age: float = 2.0) -> Dict[str, Any]:
        if self._info is None or time.monotonic() - self._info_at > max_age:
            self._info = self._shell(self.api.info)
            self._info_at = time.monotonic()
        return self._info

    def _shell(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except ShellApiError as e:
            raise NativeError(e.code, e.message)

    def windows(self) -> List[Dict[str, Any]]:
        return self._shell(self.api.windows, self.ws.id)

    def display_info(self) -> Dict[str, Any]:
        mon = self.info().get("monitor") or {}
        return {"outputs": [{"name": "agent workspace", "enabled": True, "width": mon.get("width"),
                             "height": mon.get("height"), "scale": mon.get("scale", 1), "x": 0, "y": 0}],
                "pointer": {"x": self.pos[0], "y": self.pos[1]}, "backend": "native",
                "note": "the agent workspace has the size of your primary monitor"}

    def set_display(self, *_a, **_kw):
        raise NativeError("E_UNSUPPORTED", "a native workspace has the size of your primary monitor; "
                          "it cannot be resized")

    def _extent(self) -> Tuple[int, int]:
        mon = self.info().get("monitor") or {}
        return int(mon.get("width") or 1), int(mon.get("height") or 1)

    # ---- capture -----------------------------------------------------------------------------------------------
    def capture_png(self, region=None, max_width: int = 0) -> bytes:
        w, _h = self._extent()
        rw = float(region[2]) if region else float(w)
        scale = min(1.0, max_width / rw) if max_width and rw > max_width else 1.0
        path = os.path.join(self.ws.dir, f".capture-{secrets.token_hex(6)}.png")
        try:
            self._shell(self.api.capture, self.ws.id, path, region, scale)
            with open(path, "rb") as f:
                return f.read()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    # ---- input through the relays ------------------------------------------------------------------------------
    def _relay_path(self, pid: int) -> str:
        return os.path.join(self.ws.rt, "relays", f"{int(pid)}.sock")

    def relay(self, pid: int, req: Dict[str, Any]) -> Dict[str, Any]:
        path = self._relay_path(pid)
        if not os.path.exists(path):
            raise NativeError("E_NOT_FOUND", f"the app of window process {pid} is not one of this workspace's apps")
        try:
            return wlproxy.control(path, req)
        except wlproxy.RelayError as e:
            raise NativeError("E_INPUT", str(e))
        except (OSError, ValueError) as e:
            raise NativeError("E_INPUT", f"the app's relay did not answer: {e}")

    @staticmethod
    def _frames(wins: List[Dict[str, Any]], pid: int) -> List[Dict[str, Any]]:
        return [{"title": w["title"], "frame": w["frame"], "seq": w["id"]}
                for w in wins if w["relay_pid"] == pid and w["type"] in TOPLEVEL_TYPES]

    @staticmethod
    def _at(wins: List[Dict[str, Any]], x: float, y: float) -> Optional[Dict[str, Any]]:
        for w in sorted(wins, key=lambda d: d["stack"]):
            if not w["on_agent_workspace"] or w["minimized"]:
                continue
            fx, fy, fw, fh = w["frame"]
            if fx <= x < fx + fw and fy <= y < fy + fh:
                return w
        return None

    def _dismiss_others(self, wins, keep_pid: Optional[int]):
        """A click anywhere closes menus the agent opened elsewhere (what a grab would do)."""
        for pid in {w["relay_pid"] for w in wins} - {keep_pid}:
            try:
                self.relay(pid, {"op": "dismiss"})
            except NativeError:
                pass

    def _pointer(self, x: float, y: float, action: str, **extra) -> Dict[str, Any]:
        ew, eh = self._extent()
        x = min(max(float(x), 0.0), ew - 1.0)
        y = min(max(float(y), 0.0), eh - 1.0)
        with self.lock:
            wins = self.windows()
            if action in ("move", "up") and self.drag_relay is not None:
                pid = self.drag_relay
                res = self.relay(pid, {"op": "pointer", "action": action, "x": x, "y": y,
                                       "frames": self._frames(wins, pid), **extra})
                if action == "up":
                    self.drag_relay = None
                self.pos = (x, y)
                return res
            hit = self._at(wins, x, y)
            if hit is None:
                if action in ("click", "down"):
                    self._dismiss_others(wins, None)
                self.pos = (x, y)
                return {"hit": None}
            pid = hit["relay_pid"]
            target = hit if hit["type"] in TOPLEVEL_TYPES else None
            req = {"op": "pointer", "action": action, "x": x, "y": y, "frames": self._frames(wins, pid), **extra}
            if target is not None:
                req["target"] = {"title": target["title"], "frame": target["frame"], "seq": target["id"]}
            if action in ("click", "down"):
                self._dismiss_others(wins, pid)
            res = self.relay(pid, req)
            if action in ("click", "down"):
                self.kbd_relay = pid
            if action == "down":
                self.drag_relay = pid
            self.pos = (x, y)
            return res

    def pointer_move(self, x: float, y: float):
        return self._pointer(x, y, "move")

    def click(self, x: Optional[float] = None, y: Optional[float] = None, button: str = "left", count: int = 1):
        if x is None:
            x, y = self.pos
        return self._pointer(x, y, "click", button=button, count=int(count))

    def drag(self, x1, y1, x2, y2, button="left", steps: int = 12):
        self._pointer(x1, y1, "down", button=button)
        try:
            for i in range(1, steps + 1):
                self._pointer(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps, "move")
                time.sleep(0.01)
        finally:
            self._pointer(x2, y2, "up", button=button)

    def scroll(self, dx: float = 0, dy: float = 0, x: Optional[float] = None, y: Optional[float] = None):
        if x is None:
            x, y = self.pos
        return self._pointer(x, y, "scroll", dx=float(dx), dy=float(dy))

    def _keyboard_relay(self, wins) -> int:
        pids = {w["relay_pid"] for w in wins if w["on_agent_workspace"]}
        if self.kbd_relay in pids:
            return self.kbd_relay
        top = next((w for w in sorted(wins, key=lambda d: d["stack"])
                    if w["on_agent_workspace"] and not w["minimized"] and w["type"] in TOPLEVEL_TYPES), None)
        if top is None:
            raise NativeError("E_NO_WINDOW", "no window on the agent workspace to type into; launch an app first")
        self.kbd_relay = top["relay_pid"]
        return self.kbd_relay

    def key(self, combo: str, hold_ms: int = 30):
        with self.lock:
            wins = self.windows()
            pid = self._keyboard_relay(wins)
            return self.relay(pid, {"op": "key", "combo": combo, "frames": self._frames(wins, pid)})

    def type_text(self, text: str, delay_ms: int = 4):
        with self.lock:
            wins = self.windows()
            pid = self._keyboard_relay(wins)
            # long text in pieces, so the app keeps up (one relay round trip per piece)
            for i in range(0, len(text), 200):
                self.relay(pid, {"op": "type", "text": text[i:i + 200], "frames": self._frames(wins, pid)})

    def focus_window(self, window: Dict[str, Any], wins: List[Dict[str, Any]]):
        """Give the agent's keyboard to this window (no Mutter focus: that is the user's)."""
        pid = window["relay_pid"]
        frames = self._frames(wins, pid)
        top = {"title": window["title"], "frame": window["frame"], "seq": window["id"]}
        self.relay(pid, {"op": "focus", "frames": [top] + [f for f in frames if f["seq"] != window["id"]]})
        self.kbd_relay = pid

    # ---- clipboard -----------------------------------------------------------------------------------------------
    def get_clipboard(self, timeout: float = 2.0):
        raise NativeError("E_UNSUPPORTED", "a native workspace has no clipboard of its own yet; it shares nothing with "
                          "yours. Type text with keyboard_type instead")

    def set_clipboard(self, text: str):
        raise NativeError("E_UNSUPPORTED", "a native workspace has no clipboard of its own yet; it shares nothing with "
                          "yours. Type text with keyboard_type instead")


def descends_from(pid: int, ancestor: int) -> bool:
    for _ in range(64):
        if pid == ancestor:
            return True
        if not pid or pid <= 1:
            return False
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return False


class NativeWindowManager:
    """aw.windows.WindowManager's interface for a native workspace."""

    ACTIONS = ("focus", "close", "maximize", "unmaximize", "restore", "minimize", "unminimize",
               "fullscreen", "unfullscreen")

    def __init__(self, ws, session_fn):
        self.ws = ws
        self._session = session_fn
        self._app_cache: Dict[int, Tuple[int, Optional[int]]] = {}   # relay pid -> (app pid, app n)

    def _app_of(self, s: NativeSession, relay_pid: int) -> Tuple[Optional[int], Optional[int]]:
        hit = self._app_cache.get(relay_pid)
        if hit:
            return hit
        try:
            cpid = int(s.relay(relay_pid, {"op": "state"}).get("client_pid") or 0)
        except NativeError:
            return None, None
        n = None
        for a in self.ws.apps.values():
            if a.get("pid") and cpid and descends_from(cpid, a["pid"]):
                n = a["n"]
                break
        self._app_cache[relay_pid] = (cpid or None, n)
        if len(self._app_cache) > 256:
            self._app_cache.pop(next(iter(self._app_cache)))
        return cpid or None, n

    def list(self, max_age: float = 0.0) -> List[Dict[str, Any]]:
        s = self._session()
        wins = s.windows()
        kbd = s.kbd_relay
        top_of_kbd = next((w["id"] for w in sorted(wins, key=lambda d: d["stack"])
                           if w["relay_pid"] == kbd and w["type"] in TOPLEVEL_TYPES and w["on_agent_workspace"]), None)
        out = []
        for w in wins:
            if w["type"] not in TOPLEVEL_TYPES:
                continue
            pid, n = self._app_of(s, w["relay_pid"])
            x, y, width, height = w["frame"]
            out.append({
                "id": w["id"], "kind": "wayland", "title": w["title"], "app_id": w["app_id"], "class": w["app_id"],
                "instance": "", "pid": pid, "app": n, "focused": w["id"] == top_of_kbd,
                "maximized": w["maximized"], "minimized": w["minimized"], "fullscreen": w["fullscreen"],
                "geometry": {"x": x, "y": y, "width": width, "height": height}, "geometry_source": "native",
                "on_agent_workspace": w["on_agent_workspace"],
            })
        out.sort(key=lambda d: d["id"])
        return out

    def _find(self, window: int) -> Dict[str, Any]:
        for w in self.list():
            if w["id"] == int(window):
                return w
        raise NativeError("E_NOT_FOUND", f"no such window {window}")

    def action(self, window: int, action: str) -> Dict[str, Any]:
        if action not in self.ACTIONS:
            raise NativeError("E_BAD_ARGS", f"unknown window action {action!r}; one of {sorted(self.ACTIONS)}")
        s = self._session()
        self._find(window)
        s._shell(s.api.window_action, self.ws.id, int(window), "raise" if action == "focus" else action)
        if action == "focus":
            wins = s.windows()
            w = next((x for x in wins if x["id"] == int(window)), None)
            if w:
                s.focus_window(w, wins)
        time.sleep(0.12)
        return self._find(window) if action != "close" else {"id": int(window), "closing": True}

    def set_geometry(self, window: int, x=None, y=None, width=None, height=None) -> Dict[str, Any]:
        for k, v in (("x", x), ("y", y), ("width", width), ("height", height)):
            if v is not None and not isinstance(v, (int, float)):
                raise NativeError("E_BAD_ARGS", f"{k} must be a number")
        if (x is None) != (y is None) or (width is None) != (height is None) or (x is None and width is None):
            raise NativeError("E_BAD_ARGS", "give x and y, and/or width and height")
        if width is not None and (width < 20 or height < 20):
            raise NativeError("E_BAD_ARGS", "width and height must be at least 20")
        s = self._session()
        self._find(window)
        args = {k: v for k, v in (("x", x), ("y", y), ("width", width), ("height", height)) if v is not None}
        s._shell(s.api.window_action, self.ws.id, int(window), "move_resize", args)
        time.sleep(0.15)
        return self._find(window)

    def close(self):
        self._app_cache.clear()
