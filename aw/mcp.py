"""MCP server (stdio, JSON-RPC 2.0) for the agent's OWN AgentWorkspaces.

Configuration (environment of the MCP server process, set by `agent-workspaces integrate`):
  AW_AGENT_KIND    claude-code | codex | antigravity | hermes | other   (who is calling)
  AW_WORKSPACE     optional: pin one workspace; the `workspace` argument then defaults to it
  AW_SESSION       optional session id (default: the harness's `_meta.sessionId` / `threadId`, else one per process)
  AW_PROJECT       optional project name (default: <directory name>#<hash of its path>)
  AW_APP_DENY      comma list of substrings: apps whose id/name/command matches are not offered
  AW_VISION_URL / AW_VISION_MODEL / AW_VISION_KEY_ENV   backend for describe_screen (see aw/vision.py)
Every tool names its workspace: there is no shared "current workspace", so parallel agents cannot get in each
other's way. The server talks to the daemon through aw.client; file tools touch the real filesystem directly.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import secrets
import shlex
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from . import __version__, apps as appsmod, mcp_ext, vision, x11
from .client import ApiError, Client
from .mcp_ext import _t

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MIN_TIMEOUT = 180.0          # a call to the daemon: creating or starting a workspace can take a minute
EOF_GRACE = 10.0             # after stdin closes, how long running calls may still answer
IDENTITY_KINDS = ("claude-code", "codex", "antigravity", "hermes", "other")
SESSION_RE = re.compile(r"[A-Za-z0-9_.:-]{8,128}")   # a session id the daemon accepts as is
MAX_PROJECT = 120

# Keep this short (Claude Code cuts server instructions off at about 2 KB). Also the text of the skill file.
INSTRUCTIONS = (
    "AgentWorkspaces gives you separate GNOME desktop workspaces on the user's REAL computer. You run as the user, "
    "with the user's real files, apps, browser profiles, terminal, network and GPU. Only what you launch goes to your "
    "workspace: apps you start appear in it instead of the user's desktop. Call ensure_workspace once and pass the "
    "returned name as 'workspace' on every call. Delete only workspaces you created (workspace_control action='delete'). "
    "GUI loop: launch_app (e.g. 'browser', 'text editor') -> screenshot -> mouse_click / keyboard_type / keyboard_key / "
    "scroll -> screenshot to verify; coordinates are screenshot pixels. No approval is needed for these tools. Do not "
    "drive the user's own desktop with xdotool or similar: use these tools. Asked to OPEN or LOOK AT something, really "
    "use the application and answer from what you saw; never guess what is on screen. If you cannot see images, use "
    "describe_screen. If you get E_PAUSED, the human took over: stop sending input and poll workspace_status until "
    "input_mode is 'agent'."
)

NUM = {"type": "number"}
BTN = {"type": "string", "enum": ["left", "right", "middle"]}
TOOLS = [
    _t("list_workspaces", "List your AgentWorkspaces and free ones you may take over (name, state, resolution, "
       "input mode, windows).", ws=False),
    _t("ensure_workspace", "Get a workspace of your own and make sure it is running; do this first, then pass the "
       "returned name as 'workspace'. Without 'name' you get one nobody else is using (another call gives another "
       "one). With 'name' you re-attach to or create that one.",
       {"name": {"type": "string"}, "width": {"type": "integer"}, "height": {"type": "integer"}}, ws=False),
    _t("workspace_status", "State, input mode (agent/manual), windows, apps, CPU/memory use of your workspace."),
    _t("workspace_control", "Start, stop, restart, rename (new_name) or delete your workspace. 'stop' and 'restart' "
       "close every app in it; 'delete' removes the workspace.",
       {"action": {"type": "string", "enum": ["start", "stop", "restart", "rename", "delete"]},
        "new_name": {"type": "string"}}, ["action"]),
    _t("configure_display", "Change the workspace screen size or scale (applies live, apps keep running).",
       {"width": {"type": "integer"}, "height": {"type": "integer"}, "scale": NUM}),
    _t("display_info", "Output size, scale and the last pointer position of the workspace."),
    _t("screenshot", "SEE the screen: capture your workspace as an image. Call this before clicking and after "
       "every action to verify it. Coordinates for clicks are pixels of this image (unless you used max_width).",
       {"region": {"type": "array", "items": NUM, "minItems": 4, "maxItems": 4,
                   "description": "[x, y, width, height] crop"},
        "max_width": {"type": "integer", "description": "Downscale the image to this width."},
        "cursor": {"type": "boolean", "description": "Draw the pointer."}}),
    _t("describe_screen", "Describe the screen in TEXT with a separate vision model, for agents whose own model "
       "cannot see images (needs a configured vision backend; says so when it has none).",
       {"question": {"type": "string", "description": "What to look for."}}),
    _t("list_apps", "List graphical applications that can be launched in the workspace (browser, text editor, "
       "file manager, calculator, ...) with the id to pass to launch_app."),
    _t("launch_app", "Start a graphical program inside your workspace and return a screenshot once it appeared. "
       "Pass 'app' (a name or role such as 'browser', 'text editor', 'file manager', 'calculator', or an id "
       "from list_apps) or 'command' (argv array or shell-style string, e.g. [\"firefox\", \"https://agdc.dev\"]). "
       "Extra 'args' are appended (e.g. a URL for a browser, a path for the editor).",
       {"app": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}},
        "command": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]},
        "cwd": {"type": "string"}, "screenshot": {"type": "boolean", "description": "default true"}}),
    _t("list_windows", "List windows in the workspace: id, title, app id, focused/maximized/minimized, and "
       "position/size when known."),
    _t("window_action", "Focus, close, maximize, unmaximize, minimize, unminimize, fullscreen or unfullscreen "
       "a window (id from list_windows). Use this to switch between apps: focus the other window.",
       {"window": {"type": "integer"}, "action": {"type": "string", "enum": [
           "focus", "close", "maximize", "unmaximize", "minimize", "unminimize", "fullscreen",
           "unfullscreen"]}}, ["window", "action"]),
    _t("mouse_move", "Move the workspace pointer.", {"x": NUM, "y": NUM}, ["x", "y"]),
    _t("mouse_click", "Click in the workspace (moves the pointer first when x,y are given).", {
        "x": NUM, "y": NUM, "button": BTN, "count": {"type": "integer", "description": "2 = double click"}}),
    _t("double_click", "Double-click at x,y (opens files, selects a word).", {"x": NUM, "y": NUM, "button": BTN},
       ["x", "y"]),
    _t("mouse_drag", "Press at (x1,y1), drag to (x2,y2), release.",
       {"x1": NUM, "y1": NUM, "x2": NUM, "y2": NUM, "button": BTN}, ["x1", "y1", "x2", "y2"]),
    _t("scroll", "Scroll with the wheel. dy>0 scrolls down. Optionally move the pointer to x,y first.",
       {"dy": NUM, "dx": NUM, "x": NUM, "y": NUM}, ["dy"]),
    _t("keyboard_type", "Type text into the focused window of the workspace.", {"text": {"type": "string"}},
       ["text"]),
    _t("keyboard_key", "Press a key or chord, e.g. 'Return', 'ctrl+a', 'ctrl+s', 'alt+F4', 'ctrl+shift+t', 'Tab'.",
       {"combo": {"type": "string"}}, ["combo"]),
    _t("get_clipboard", "Read the workspace's OWN clipboard text (never the user's clipboard)."),
    _t("set_clipboard", "Set the workspace's OWN clipboard text (never the user's clipboard).",
       {"text": {"type": "string"}}, ["text"]),
    _t("wait", "Wait for the UI to settle.", {"seconds": {"type": "number", "minimum": 0, "maximum": 30}},
       ["seconds"], ws=False),
]
TOOLS = TOOLS + mcp_ext.TOOLS
TOOL_NAMES = {t["name"] for t in TOOLS}

def default_project() -> str:
    """Who is working: AW_PROJECT, else the directory name plus a hash of its path, so that two directories with the
    same name are two projects."""
    p = os.environ.get("AW_PROJECT")
    if p:
        return p[:MAX_PROJECT]
    real = os.path.realpath(os.getcwd())
    name = os.fsencode(os.path.basename(real)).decode("utf-8", "replace")
    return f"{name[:MAX_PROJECT - 9]}#{hashlib.sha1(os.fsencode(real)).hexdigest()[:8]}"


def session_id(raw: str) -> str:
    """`raw` as the daemon accepts it. A changed id keeps a hash of the original, so that two stay two."""
    if SESSION_RE.fullmatch(raw):
        return raw
    clean = re.sub(r"[^A-Za-z0-9_.:-]", "-", raw)[:100]
    return f"{clean}-{hashlib.sha1(raw.encode('utf-8', 'surrogatepass')).hexdigest()[:12]}"


class WorkspaceClient:
    """The daemon connection of ONE tool call, with two recoveries, each tried once: a stopped workspace is started,
    and the pinned workspace is acquired. Only the refused request is repeated, never a whole tool."""

    def __init__(self, client, tool: str, pinned: Optional[str]):
        self.client, self.tool, self.pinned = client, tool, pinned
        self.acquired = self.started = False
        self.stopped: List[str] = []          # workspaces the daemon stopped to make room

    def call(self, method: str, **p) -> Any:
        while True:
            try:
                r = self.client.call(method, **p)
                if method in ("workspace.start", "workspace.acquire"):
                    self.stopped += r.get("stopped") or []
                return r
            except ApiError as e:
                ws = p.get("workspace")
                if not ws:
                    raise
                if not self.acquired and self._claim(e, ws):
                    self.acquired = True
                    self.call("workspace.acquire", name=ws)
                elif not self.started and e.code == "E_NOT_RUNNING" and self.tool != "workspace_control":
                    self.started = True
                    try:
                        self.call("workspace.start", workspace=ws)
                    except ApiError as failed:
                        # the daemon refused the start: the first error says more
                        raise e if failed.code == "E_FORBIDDEN" else failed
                else:
                    raise

    def _claim(self, e: ApiError, ws: str) -> bool:
        if not self.pinned or ws.lower() != self.pinned.lower():
            return False
        if e.code == "E_NOT_OWNER":
            return True
        # not created yet: created on first use (but not just to stop or delete it)
        return e.code == "E_NOT_FOUND" and e.message.startswith("no workspace") and self.tool != "workspace_control"


class Server:
    def __init__(self, default_workspace: Optional[str] = None):
        kind = os.environ.get("AW_AGENT_KIND")
        self.kind = kind if kind in IDENTITY_KINDS else "other"
        self.pinned = default_workspace or os.environ.get("AW_WORKSPACE") or None
        self.project = default_project()
        self.fixed_project = bool(os.environ.get("AW_PROJECT"))
        self._moved: Dict[str, str] = {}     # session -> its default instead of a pinned workspace that others hold
        self.session = os.environ.get("AW_SESSION")
        self.own_session = secrets.token_hex(16)     # when neither the environment nor the harness names one
        self.client_class = Client
        self._connecting = threading.Lock()
        self._shots = itertools.count()

    def identity(self, meta: Any = None) -> Dict[str, str]:
        meta = meta if isinstance(meta, dict) else {}
        raw = next((x for x in (self.session, meta.get("sessionId"), meta.get("threadId"))
                    if isinstance(x, str) and x), self.own_session)
        return {"kind": self.kind, "session": session_id(raw), "project": self.project}

    def _default(self, identity: Dict[str, str]) -> Optional[str]:
        return self._moved.get(identity["session"], self.pinned)

    def _identity_for(self, identity: Dict[str, str], ws: Any) -> Dict[str, str]:
        """The pinned workspace belongs to no directory: whatever project a later session works in takes it over."""
        if self.fixed_project or not self.pinned or not isinstance(ws, str) or ws.lower() != self.pinned.lower():
            return identity
        return dict(identity, project=f"pinned:{self.pinned.lower()}"[:MAX_PROJECT])

    def tools(self) -> List[Dict[str, Any]]:
        """TOOLS; with a pinned workspace the `workspace` argument is optional."""
        if not self.pinned:
            return TOOLS
        ws = {"type": "string", "description": f"Optional: default is the pinned workspace '{self.pinned}'."}
        out = []
        for t in TOOLS:
            schema = t["inputSchema"]
            if "workspace" in schema["properties"]:
                t = dict(t, inputSchema=dict(schema, properties={**schema["properties"], "workspace": ws},
                                             required=[k for k in schema["required"] if k != "workspace"]))
            if t["name"] == "ensure_workspace":
                t = dict(t, description=f"{t['description']} This server is pinned to '{self.pinned}': without 'name' "
                         "you get that one (shared by every agent using this server process), or one of your own when "
                         "another process or session holds it. For a separate desktop pass a new name.")
            out.append(t)
        return out

    # ---- helpers
    @staticmethod
    def _text(s: str) -> List[Dict[str, Any]]:
        return [{"type": "text", "text": s}]

    def _shot(self, c, ws: str, a: Dict[str, Any], want_file: bool = True) -> Dict[str, Any]:
        kw: Dict[str, Any] = {}
        if a.get("region"):
            kw["region"] = a["region"]
        if a.get("max_width"):
            kw["max_width"] = int(a["max_width"])
        if want_file and os.environ.get("AW_SAVE_SHOTS", "1") != "0":
            # relative: only <ws>/shots may be written. The pid keeps two MCP processes apart.
            kw["path"] = f"shot-{os.getpid()}-{next(self._shots) % 40:02d}.png"
        return c.call("screen.screenshot", workspace=ws, cursor=bool(a.get("cursor")), inline=True, **kw)

    def _shot_parts(self, r: Dict[str, Any], prefix: str = "") -> List[Dict[str, Any]]:
        txt = f"{prefix}workspace '{r['workspace']}' screen {r['width']}x{r['height']} px (captured in {r['capture_ms']} ms)"
        if r.get("path"):
            txt += f"; also saved as {r['path']}"
        return [{"type": "image", "data": r["base64"], "mimeType": "image/png"}, {"type": "text", "text": txt}]

    # ---- applications
    def _list_apps(self, c, ws: str) -> List[Dict[str, Any]]:
        lst = appsmod.list_apps()
        if not lst:
            return self._text("no launchable applications found")
        roles = []
        for role in ("browser", "text editor", "file manager", "calculator", "image viewer"):
            f = appsmod.find_app(role, lst)
            if f:
                roles.append(f"{role}: {f['id']} ({f['name']})")
        rest = [f"{x['id']}: {x['name']}" for x in lst if "Game" not in x["categories"]
                and not any(cat.startswith("X-") for cat in x["categories"])]
        return self._text("Defaults (launch_app app=<role or id>):\n" + "\n".join(roles) +
                          f"\n\nAll ({len(rest)}):\n" + "\n".join(rest[:80]))

    @staticmethod
    def _window_count(c, ws: str) -> Optional[int]:
        try:
            return len(c.call("window.list", workspace=ws)["windows"])
        except ApiError:
            return None

    def _after_launch(self, c, ws: str, a: Dict[str, Any], head: str, before: int,
                      app: Optional[int] = None) -> List[Dict[str, Any]]:
        if a.get("screenshot") is False:
            time.sleep(1.5)
            return self._text(head + self._no_window_note(c, ws, app, before))
        self._wait_first_window(c, ws, before)
        head += self._no_window_note(c, ws, app, before)
        return self._shot_parts(self._shot(c, ws, {}), prefix=head + "; ")

    def _no_window_note(self, c, ws: str, app: Optional[int], before: int) -> str:
        """What the app said, when it ended without ever showing a window."""
        count = self._window_count(c, ws)
        if app is None or count is None or count > before:
            return ""
        try:
            r = c.call("exec.status", workspace=ws, job=app)
            if r.get("running") or r.get("exit_code") in (0, None):
                return ""
            output = str(r.get("output") or "").strip()
            note = f"\nIt opened no window and exited with code {r['exit_code']}."
            if output:
                note += " Its output ends with:\n" + output[-800:]
            state = next((w.get("x11") for w in c.call("workspace.list")["workspaces"] if w.get("name") == ws), None)
            why = x11.hint(output, state or {})
            return note + ("\n" + why if why else "")
        except Exception:  # noqa: BLE001  (a diagnosis must never turn a launch into an error)
            return ""

    def _wait_first_window(self, c, ws: str, before: int, timeout: float = 6.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            count = self._window_count(c, ws)
            if count is None or count > before:
                break
            time.sleep(0.3)
        time.sleep(0.8)

    def _launch(self, c, ws: str, a: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not a.get("app") and not a.get("command"):
            raise ApiError("E_BAD_ARGS", "give 'app' or 'command'")
        extra = [str(x) for x in (a.get("args") or [])]
        if a.get("app"):
            found = appsmod.find_app(a["app"], appsmod.list_apps())
            if not found:
                raise ApiError("E_NOT_FOUND", f"no installed application matches {a['app']!r}; call list_apps")
            argv = appsmod.launch_argv(found)
            label = found["name"]
        else:
            cmd = a["command"]
            argv = shlex.split(cmd) if isinstance(cmd, str) else [str(x) for x in cmd]
            label = argv[0] if argv else ""
        argv += extra
        if not argv:
            raise ApiError("E_BAD_ARGS", "empty command")
        before = self._window_count(c, ws) or 0
        r = c.call("workspace.launch", workspace=ws, argv=argv, cwd=a.get("cwd"))
        head = f"launched {label} (app {r['app']}, pid {r['pid']}) in workspace {ws}"
        return self._after_launch(c, ws, a, head, before, r["app"])

    # ---- tools
    def _list_workspaces(self, c) -> List[Dict[str, Any]]:
        lines = []
        for w in c.call("workspace.list")["workspaces"]:
            d = w["display"]
            mark = "free: ensure_workspace with this name takes it over" if w.get("attachable") else "yours"
            lines.append(f"- {w['name']}: {w['state']}, {d['width']}x{d['height']}, input={w['input_mode']}, "
                         f"windows={w['activity']['window_count']} ({mark})")
        return self._text("\n".join(lines) or "No workspaces yet: call ensure_workspace to get your own.")

    def _ensure_workspace(self, c, a: Dict[str, Any], identity: Dict[str, str]) -> List[Dict[str, Any]]:
        size = {k: a[k] for k in ("width", "height") if a.get(k)}
        pin = None if a.get("name") else self._default(identity)
        kw = dict(size)
        if a.get("name") or pin:
            kw["name"] = a.get("name") or pin
        if pin:
            kw["exclusive"] = True           # a default, not a request: only while no other process is using it
        note = None
        try:
            w = c.call("workspace.acquire", **kw)
        except ApiError as e:
            if not pin or e.code not in ("E_NOT_OWNER", "E_IN_USE"):
                raise
            own = self.client_class(identity=identity, timeout=MIN_TIMEOUT)
            try:
                w = own.call("workspace.acquire", **size)
            finally:
                own.close()
            self._moved[identity["session"]] = w["name"]
            note = (f"The pinned workspace was not given to you ({e.message.split('. Call ensure_workspace')[0]}), so "
                    f"this is one of your own; calls without 'workspace' now go to '{w['name']}'.")
        d = w["display"]
        lines = [f"workspace '{w['name']}' {'created' if w.get('created') else 'attached'} "
                 f"({w['state']}, {d['width']}x{d['height']}). Pass workspace='{w['name']}' on every call."]
        if note:
            lines.append(note)
        if w.get("existing_work"):
            lines.append("It existed before this session (left by an earlier one, or handed over by the user) and still "
                         "holds those files and apps: do not delete it unless you are asked to.")
        if w.get("also_yours"):
            lines.append(f"Other workspaces of this session: {', '.join(w['also_yours'])}. Your other agents or "
                         "subagents may be working in them right now: use or delete only ones you created yourself.")
        if w.get("stopped"):
            lines.append(f"Stopped (not deleted) to stay within the workspace limit: {', '.join(w['stopped'])}")
        return self._text("\n".join(lines))

    def _ws_tool(self, c: WorkspaceClient, name: str, ws: str, a: Dict[str, Any]) -> List[Dict[str, Any]]:
        if name == "workspace_status":
            return self._text(json.dumps(c.call("workspace.get", workspace=ws), indent=2))
        if name == "workspace_control":
            return self._control(c, ws, a)
        if name == "configure_display":
            kw = {k: a[k] for k in ("width", "height", "scale") if k in a}
            if not kw:
                raise ApiError("E_BAD_ARGS", "give width, height and/or scale")
            d = c.call("workspace.configure", workspace=ws, **kw)["display"]
            return self._text(f"display is now {d['width']}x{d['height']} scale {d['scale']}")
        if name == "screenshot":
            return self._shot_parts(self._shot(c, ws, a))
        if name == "describe_screen":
            r = self._shot(c, ws, {"max_width": a.get("max_width")}, want_file=False)
            try:
                return self._text(vision.describe(r["base64"], r["width"], r["height"], a.get("question")))
            except vision.VisionUnavailable as e:
                raise ApiError("E_NO_VISION", str(e))
        if name == "display_info":
            return self._text(json.dumps(c.call("screen.info", workspace=ws), indent=2))
        if name == "list_apps":
            return self._list_apps(c, ws)
        if name == "launch_app":
            return self._launch(c, ws, a)
        if name == "list_windows":
            return self._text(json.dumps(c.call("window.list", workspace=ws)["windows"], indent=2))
        if name == "window_action":
            c.call("window.action", workspace=ws, window=int(a["window"]), action=a["action"])
            return self._text("ok")
        if name in mcp_ext.NAMES:                 # terminal, jobs, window geometry: aw/mcp_ext.py
            return mcp_ext.call(c, name, a, ws)
        if name == "double_click":
            a = dict(a, count=2)
            name = "mouse_click"
        method = {"mouse_move": "input.move", "mouse_click": "input.click", "mouse_drag": "input.drag",
                  "scroll": "input.scroll", "keyboard_type": "input.type", "keyboard_key": "input.key"}.get(name)
        if method:
            p = {k: v for k, v in a.items() if k != "workspace"}
            ptr = c.call(method, workspace=ws, **p).get("pointer", {})
            return self._text(f"ok (pointer at {ptr.get('x')},{ptr.get('y')})")
        if name == "get_clipboard":
            return self._text(c.call("clipboard.get", workspace=ws)["text"] or "")
        if name == "set_clipboard":
            c.call("clipboard.set", workspace=ws, text=a["text"])
            return self._text("ok")
        raise ApiError("E_UNKNOWN_TOOL", f"unknown tool {name}")

    def _control(self, c: WorkspaceClient, ws: str, a: Dict[str, Any]) -> List[Dict[str, Any]]:
        act = a["action"]
        if act == "rename":
            if not a.get("new_name"):
                raise ApiError("E_BAD_ARGS", "rename needs 'new_name'")
            new = c.call("workspace.rename", workspace=ws, name=a["new_name"])["name"]
            if self.pinned and ws.lower() == self.pinned.lower():
                self.pinned = new
            self._moved = {s: new if n.lower() == ws.lower() else n for s, n in self._moved.items()}
            return self._text(f"workspace {ws} is now called {new}")
        if act == "delete":
            c.call("workspace.destroy", workspace=ws)
            self._moved = {s: n for s, n in self._moved.items() if n.lower() != ws.lower()}
            return self._text(f"workspace {ws} deleted")
        if act in ("stop", "restart"):
            c.call("workspace.stop", workspace=ws)
        if act in ("start", "restart"):
            c.call("workspace.start", workspace=ws)
        return self._text(f"workspace {ws}: {act} done")

    def call_tool(self, name: str, a: Dict[str, Any], meta: Any = None) -> List[Dict[str, Any]]:
        if name not in TOOL_NAMES:
            raise ApiError("E_UNKNOWN_TOOL", f"unknown tool {name}")
        if not isinstance(a, dict):
            raise ApiError("E_BAD_ARGS", "'arguments' must be an object")
        schema = next(t for t in TOOLS if t["name"] == name)["inputSchema"]
        identity = self.identity(meta)
        ws = None
        if "workspace" in schema["properties"] and name not in mcp_ext.FILE_NAMES:
            ws = a.get("workspace") or self._default(identity)
            if not ws:
                raise ApiError("E_WORKSPACE_REQUIRED", "call ensure_workspace first and pass the returned name as "
                               "'workspace'")
        missing = [k for k in schema["required"] if k != "workspace" and k not in a]
        if missing:
            raise ApiError("E_BAD_ARGS", f"missing required argument(s): {', '.join(missing)}")
        for k, v in a.items():                 # enum validation (the schema is advisory for some clients)
            en = schema["properties"].get(k, {}).get("enum")
            if en and v not in en:
                raise ApiError("E_BAD_ARGS", f"{k} must be one of {en}")
        if name == "wait":
            time.sleep(min(max(float(a["seconds"]), 0), 30))
            return self._text("waited")
        if name in mcp_ext.FILE_NAMES:            # the real filesystem, as this process's user: no daemon involved
            return mcp_ext.call_file(name, a)
        target = (a.get("name") or self._default(identity)) if name == "ensure_workspace" else ws
        client = self.client_class(identity=self._identity_for(identity, target),
                                   timeout=max(MIN_TIMEOUT, mcp_ext.wait_seconds(name, a) + 30))
        try:
            with self._connecting:        # parallel first calls must not each start a daemon
                client.connect()
            if name == "list_workspaces":
                return self._list_workspaces(client)
            if name == "ensure_workspace":
                return self._ensure_workspace(client, a, identity)
            c = WorkspaceClient(client, name, self.pinned)
            out = self._ws_tool(c, name, ws, a)
            if c.stopped:
                out = out + self._text(f"Stopped (not deleted) to stay within the workspace limit: "
                                       f"{', '.join(c.stopped)}")
            return out
        finally:
            client.close()

    # ---- JSON-RPC
    def handle(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        mid, method = msg.get("id"), msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            want = params.get("protocolVersion")
            ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "agent-workspaces", "version": __version__},
                "instructions": INSTRUCTIONS}}
        if isinstance(method, str) and method.startswith("notifications/"):
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": self.tools()}}
        if method == "tools/call":
            try:
                content = self.call_tool(params.get("name"), params.get("arguments") or {}, params.get("_meta"))
                return {"jsonrpc": "2.0", "id": mid, "result": {"content": content, "isError": False}}
            except ApiError as e:
                text = f"{e.code}: {e.message}"
                if e.code == "E_DISCONNECTED":
                    text += (" A command may still have run: workspace_status lists running and recently finished jobs "
                             "(job_status reads their output), so look there before running it again.")
                if e.code == "E_PAUSED":
                    text += ". Stop sending input: the user took over this workspace. Wait and poll workspace_status."
            except (TypeError, ValueError) as e:
                text = f"E_BAD_ARGS: bad arguments: {e!r}"
            except Exception as e:          # noqa: BLE001  (a call that is never answered hangs the agent)
                text = f"E_INTERNAL: {type(e).__name__}: {e}"
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"content": self._text(text), "isError": True}}
        if mid is not None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        return None


def run(default_workspace: Optional[str] = None, server: Optional[Server] = None, stdin=None, stdout=None) -> int:
    """Serve stdio. Each tool call runs in its own thread: a slow one blocks nothing."""
    srv = server or Server(default_workspace)
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    writing = threading.Lock()
    calls: List[threading.Thread] = []

    def answer(msg):
        resp = srv.handle(msg)
        if resp is None:
            return
        with writing:
            try:
                stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
                stdout.flush()
            except (OSError, ValueError):
                pass                        # the client is gone

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("method") != "tools/call":
            answer(msg)
            continue
        t = threading.Thread(target=answer, args=(msg,), daemon=True)
        t.start()
        calls = [c for c in calls if c.is_alive()] + [t]
    end = time.monotonic() + EOF_GRACE
    for t in calls:
        t.join(max(0.0, end - time.monotonic()))
    return 0


if __name__ == "__main__":
    sys.exit(run())
