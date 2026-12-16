"""MCP tools beyond the screen: terminal and jobs, files, window geometry.

`aw/mcp.py` appends TOOLS to its own, resolves the workspace and calls `call(client, name, args, ws)`.
Terminal commands and window geometry go through the daemon (`exec.run`, `window.*`), which runs them as the user.
File tools read and write the real filesystem directly in this process (`file_read` / `file_write`): they need no
daemon at all, and they are the only tools that take no `ws` routing.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any, Dict, List

from .client import ApiError

WS = {"type": "string", "description": "Your workspace: the name returned by ensure_workspace."}
INT = {"type": "integer"}
STR = {"type": "string"}
BOOL = {"type": "boolean"}

MAX_WAIT = 600                    # longest one call waits for a job, seconds
DEFAULT_TIMEOUT = 120             # terminal_exec
MAX_OUTPUT = 2 << 20              # job output per reply, bytes
MAX_READ = 1 << 20                # file_read, bytes
DEFAULT_READ = 100_000
MAX_WRITE = 64 << 20             # file_write, bytes


def _t(name, desc, props=None, required=None, ws=True):
    """A tool definition. With `ws` it takes a REQUIRED `workspace` argument."""
    return {"name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": {**({"workspace": WS} if ws else {}), **(props or {})},
                            "required": (["workspace"] if ws else []) + (required or []),
                            "additionalProperties": False}}


TOOLS: List[Dict[str, Any]] = [
    _t("terminal_exec", "Run a command in your workspace, as you, on your real computer (your files, your "
       "environment, your network and GPU), and return its exit code and the end of its output. Give 'command' (run "
       "with bash -lc) or 'argv'. After 'timeout' seconds, or with background=true, the job keeps running and its id "
       "is returned for job_status / job_kill.", {
           "command": STR, "argv": {"type": "array", "items": STR},
           "cwd": {"type": "string", "description": "default: your home directory"},
           "timeout": {"type": "number", "minimum": 1, "maximum": MAX_WAIT, "description": "default 120"},
           "background": BOOL}),
    _t("job_status", "State, exit code and output of a job (or launched app) of your workspace; 'wait' waits that "
       "many seconds for it to finish.", {"job": INT, "wait": {"type": "number", "minimum": 0, "maximum": MAX_WAIT},
                                          "max_bytes": {"type": "integer", "maximum": MAX_OUTPUT}}, ["job"]),
    _t("job_kill", "Stop a running job (or launched app) of your workspace.", {"job": INT}, ["job"]),
    _t("file_write", "Write a file on the real filesystem, as you (parent directories are created). Give 'content' "
       "(text) or 'content_base64' (binary). A relative path is relative to the MCP server's working directory; "
       "'~' is your home.", {"path": STR, "content": STR, "content_base64": STR, "append": BOOL}, ["path"]),
    _t("file_read", "Read a file on the real filesystem, as you, as text or (base64=true) base64. A relative path is "
       "relative to the MCP server's working directory; '~' is your home.",
       {"path": STR, "base64": BOOL, "max_bytes": {"type": "integer", "maximum": MAX_READ,
                                                  "description": f"default {DEFAULT_READ}"}}, ["path"]),
    _t("window_move", "Move a window (list_windows gives ids). x,y = top-left of the window content in workspace "
       "pixels.", {"window": INT, "x": INT, "y": INT}, ["window", "x", "y"]),
    _t("window_resize", "Resize a window's content area in workspace pixels.",
       {"window": INT, "width": INT, "height": INT}, ["window", "width", "height"]),
    _t("window_set_geometry", "Move and resize a window in one step (content rectangle, workspace pixels).",
       {"window": INT, "x": INT, "y": INT, "width": INT, "height": INT},
       ["window", "x", "y", "width", "height"]),
]
NAMES = {t["name"] for t in TOOLS}
FILE_NAMES = {"file_read", "file_write"}      # served here, never by the daemon


def _text(s: str) -> List[Dict[str, Any]]:
    return [{"type": "text", "text": s}]


def _clamp(v: Any, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def wait_seconds(name: str, a: Dict[str, Any]) -> float:
    """How long the daemon may hold the reply of this tool call (the client's timeout must be longer)."""
    if name == "terminal_exec" and not a.get("background"):
        return _clamp(a.get("timeout") or DEFAULT_TIMEOUT, 1, MAX_WAIT)
    if name == "job_status":
        return _clamp(a.get("wait") or 0, 0, MAX_WAIT)
    return 0


def _job_text(r: Dict[str, Any], waited: float) -> str:
    if r.get("running"):
        after = f" after {waited:g} s" if waited else ""
        head = f"job {r['job']} is still running{after}; follow it with job_status, stop it with job_kill"
    else:
        code = r.get("exit_code")
        head = f"exit code {'unknown' if code is None else code} (job {r['job']})"
    if r.get("truncated"):
        head += "\n[only the end of the output is shown]"
    return head + ("\n" + r["output"] if r.get("output") else "\n(no output)")


def _file_write(a: Dict[str, Any]) -> List[Dict[str, Any]]:
    if ("content" in a) == ("content_base64" in a):
        raise ApiError("E_BAD_ARGS", "give exactly one of 'content' or 'content_base64'")
    if "content" in a:
        data = str(a["content"]).encode()
    else:
        try:
            data = base64.b64decode("".join(str(a["content_base64"]).split()), validate=True)
        except binascii.Error as e:
            raise ApiError("E_BAD_ARGS", f"content_base64 is not base64: {e}")
    if len(data) > MAX_WRITE:
        raise ApiError("E_BAD_ARGS", f"content is larger than {MAX_WRITE} bytes")
    path = os.path.expanduser(str(a["path"]))
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        with open(path, "ab" if a.get("append") else "wb") as f:
            f.write(data)
    except OSError as e:
        raise ApiError("E_IO", f"cannot write {path}: {e.strerror or e}")
    return _text(f"{'appended' if a.get('append') else 'wrote'} {len(data)} bytes to {path}")


def _file_read(a: Dict[str, Any]) -> List[Dict[str, Any]]:
    limit = int(_clamp(a.get("max_bytes") or DEFAULT_READ, 1, MAX_READ))
    path = os.path.expanduser(str(a["path"]))
    try:
        if os.path.isdir(path):
            raise ApiError("E_IO", f"cannot read {path}: it is a directory")
        with open(path, "rb") as f:
            data = f.read(limit + 1)          # one byte more tells a longer file from one of exactly `limit` bytes
    except OSError as e:
        raise ApiError("E_IO", f"cannot read {path}: {e.strerror or e}")
    cut, data = len(data) > limit, data[:limit]
    out = _text(base64.b64encode(data).decode() if a.get("base64") else data.decode("utf-8", "replace"))
    if cut:
        out += _text(f"[only the first {limit} bytes of {path}; max_bytes goes up to {MAX_READ}]")
    return out


def call_file(name: str, a: Dict[str, Any]) -> List[Dict[str, Any]]:
    """file_read / file_write: directly on the real filesystem, as the MCP process's user."""
    return _file_write(a) if name == "file_write" else _file_read(a)


def call(client, name: str, a: Dict[str, Any], ws: str) -> List[Dict[str, Any]]:
    """Execute one of TOOLS (not the file tools) against the daemon. `ws` is the resolved workspace."""
    if name == "terminal_exec":
        command, argv = a.get("command"), a.get("argv")
        if bool(command) == bool(argv):
            raise ApiError("E_BAD_ARGS", "give exactly one of 'command' or 'argv'")
        if command:
            argv = ["bash", "-lc", str(command)]
        elif not isinstance(argv, list):
            raise ApiError("E_BAD_ARGS", "'argv' must be a list of strings")
        wait = wait_seconds(name, a)
        r = client.call("exec.run", workspace=ws, argv=[str(x) for x in argv], wait=wait,
                        **({"cwd": a["cwd"]} if a.get("cwd") else {}))
        return _text(_job_text(r, wait))
    if name == "job_status":
        wait = wait_seconds(name, a)
        kw = {"max_bytes": int(_clamp(a["max_bytes"], 1, MAX_OUTPUT))} if a.get("max_bytes") else {}
        return _text(_job_text(client.call("exec.status", workspace=ws, job=int(a["job"]), wait=wait, **kw), wait))
    if name == "job_kill":
        job = int(a["job"])
        r = client.call("exec.kill", workspace=ws, job=job)
        return _text(f"job {job} is still running" if r.get("running") else f"job {job} is stopped")
    if name in ("window_move", "window_resize", "window_set_geometry"):
        method = {"window_move": "window.move", "window_resize": "window.resize",
                  "window_set_geometry": "window.set_geometry"}[name]
        p = {k: a[k] for k in ("window", "x", "y", "width", "height") if k in a}
        r = client.call(method, workspace=ws, **p)
        w = r.get("window") or {}
        return _text(json.dumps({k: w.get(k) for k in (
            "id", "title", "kind", "geometry", "geometry_source", "maximized", "focused")}))
    raise KeyError(name)
