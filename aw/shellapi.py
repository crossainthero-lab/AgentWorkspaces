"""Client for the AgentWorkspaces GNOME Shell extension's D-Bus interface (dev.agentworkspaces.ShellExtension1).

A native workspace's apps are GNOME windows on the agent workspace; the extension is what knows them. It answers on the
user's session bus, to any caller of that bus.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional

NAME = "dev.agentworkspaces.ShellExtension"
PATH = "/dev/agentworkspaces/ShellExtension"
IFACE = "dev.agentworkspaces.ShellExtension1"


class ShellApiError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class ShellApi:
    def __init__(self, bus_address: Optional[str] = None):
        self.bus_address = bus_address
        self._conn = None
        self._lock = threading.Lock()

    def _gio(self):
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except (ImportError, ValueError) as e:
            raise ShellApiError("E_NO_SHELL", f"PyGObject is not available ({e}); native workspaces need it")
        return Gio, GLib

    def _connection(self):
        with self._lock:
            if self._conn is not None and not self._conn.is_closed():
                return self._conn
            Gio, _GLib = self._gio()
            try:
                if self.bus_address:
                    flags = (Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
                             Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION)
                    self._conn = Gio.DBusConnection.new_for_address_sync(self.bus_address, flags, None, None)
                else:
                    self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except Exception as e:  # noqa: BLE001 (GLib.Error)
                raise ShellApiError("E_NO_SHELL", f"cannot reach the session bus: {e}")
            return self._conn

    def available(self) -> bool:
        """True only when an extension that serves native workspaces answers with your display. The name alone is not
        enough: an older extension (which opened the viewer) owns the same name and has no Info, and it stays loaded in
        the running GNOME Shell until the next login."""
        try:
            Gio, GLib = self._gio()
            r = self._connection().call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                              "NameHasOwner", GLib.Variant("(s)", (NAME,)),
                                              GLib.VariantType("(b)"), Gio.DBusCallFlags.NONE, 2000, None)
            if not r.unpack()[0]:
                return False
            return bool(self._call("Info", "()", (), timeout_ms=3000).get("wayland_display"))
        except Exception:  # noqa: BLE001
            return False

    def _call(self, method: str, sig: str, args: tuple, timeout_ms: int = 8000) -> Any:
        Gio, GLib = self._gio()
        conn = self._connection()
        try:
            r = conn.call_sync(NAME, PATH, IFACE, method, GLib.Variant(sig, args), GLib.VariantType("(s)"),
                               Gio.DBusCallFlags.NONE, timeout_ms, None)
        except Exception as e:  # noqa: BLE001 (GLib.Error)
            text = str(e)
            if "ServiceUnknown" in text or "UnknownMethod" in text or "NameHasNoOwner" in text:
                raise ShellApiError("E_NO_SHELL", "the AgentWorkspaces GNOME Shell extension is not running in this "
                                    "session (enable it, then log out and in once)")
            msg = text.split(": ", 2)[-1] if ": " in text else text
            raise ShellApiError("E_SHELL", f"GNOME Shell: {msg}")
        return json.loads(r.unpack()[0])

    def call_public(self, method: str) -> None:
        Gio, GLib = self._gio()
        try:
            self._connection().call_sync(NAME, PATH, IFACE, method, None, None, Gio.DBusCallFlags.NONE, 4000, None)
        except Exception as e:  # noqa: BLE001
            raise ShellApiError("E_NO_SHELL", f"GNOME Shell extension: {e}")

    def info(self) -> Dict[str, Any]:
        return self._call("Info", "()", ())

    def set_row(self, rows: List[Dict[str, str]]) -> Dict[str, Any]:
        """The agent desktops the Shell is to keep: ordered [{"id", "name"}]."""
        return self._call("SetRow", "(s)", (json.dumps(rows),))

    def windows(self, ws_id: str) -> List[Dict[str, Any]]:
        return self._call("Windows", "(s)", (ws_id,))

    def capture(self, ws_id: str, path: str, region=None, scale: float = 1.0) -> Dict[str, Any]:
        opts = {"scale": scale}
        if region:
            opts["region"] = [float(v) for v in region]
        return self._call("Capture", "(sss)", (ws_id, os.path.abspath(path), json.dumps(opts)), timeout_ms=15000)

    def window_action(self, ws_id: str, window: int, action: str, args: Optional[Dict[str, Any]] = None):
        return self._call("WindowAction", "(suss)", (ws_id, int(window), action, json.dumps(args or {})))
