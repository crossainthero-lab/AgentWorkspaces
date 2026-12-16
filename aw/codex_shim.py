"""Loopback shim between Codex and a local Responses server that has no `namespace` tools (llama.cpp).

Codex sends every MCP server (and its sub-agent tools) as {"type": "namespace", ...}. For `POST .../responses` those
become flat functions `<ns>__<tool>`, the namespace descriptions move to `instructions`, the ChatGPT account's
connectors (`mcp__codex_apps*`) and other non-function tools are dropped, and every function_call item in the reply is turned back into {"name", "namespace"}. All other requests are
proxied unchanged. Headers (Authorization included) pass through and are never logged.

Started by agent-workspaces-codex-shim.socket (or by hand with --listen) and exits when idle.
"""
from __future__ import annotations

import argparse
import gzip
import http.client
import ipaddress
import json
import os
import select
import signal
import socket
import sys
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple

from . import paths

DEFAULT_LISTEN = "127.0.0.1:18787"
DEFAULT_IDLE = 900.0
CONNECT_TIMEOUT = 15.0
UPSTREAM_TIMEOUT = 900.0  # silence between two reads: a long prompt is processed before the first token
_LISTEN_FD = 3
# The ChatGPT account's connectors (Gmail, Figma, ...). Codex sends them to a local model too, where hundreds of
# definitions overflow its context window before the first word.
_ACCOUNT_APPS = "mcp__codex_apps"
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
        "trailer", "transfer-encoding", "upgrade", "expect", "host", "content-length"}

Back = Dict[str, Tuple[str, str]]  # flat name -> (namespace, name), built per request; names are never re-split


def flatten(body: dict) -> Back:
    """Rewrite a Responses request in place and return the map needed to restore the reply."""
    back: Back = {}
    notes: List[str] = []
    if isinstance(body.get("tools"), list):
        tools = []
        for tool in body["tools"]:
            if tool.get("type") == "function":
                tools.append(tool)
            elif tool.get("type") == "namespace" and not tool["name"].startswith(_ACCOUNT_APPS):
                space = tool["name"]
                for fn in tool.get("tools") or []:
                    if fn.get("type") != "function":
                        continue
                    flat = f"{space}__{fn['name']}"
                    back[flat] = (space, fn["name"])
                    tools.append(dict(fn, name=flat))
                if tool.get("description"):
                    notes.append(f"Tools named {space}__*:\n{tool['description']}")
        body["tools"] = tools
    if notes:
        body["instructions"] = "\n\n".join(([body["instructions"]] if body.get("instructions") else []) + notes)
    history = body["input"] if isinstance(body.get("input"), list) else []
    for item in history + [body.get("tool_choice")]:
        if isinstance(item, dict) and item.get("type") in ("function_call", "function") and item.get("namespace"):
            item["name"] = f"{item.pop('namespace')}__{item['name']}"
    return back


def restore(obj, back: Back) -> bool:
    """Give every function_call item below `obj` its namespace back. True if anything changed."""
    changed = False
    if isinstance(obj, dict):
        name = obj.get("name")
        if obj.get("type") == "function_call" and isinstance(name, str) and name in back:
            obj["namespace"], obj["name"] = back[name]
            changed = True
        children = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return False
    for child in children:
        changed = restore(child, back) or changed
    return changed


def _restore_json(raw: bytes, back: Back) -> bytes:
    """`raw` with namespaces restored; the original bytes if it is not JSON or needs no change."""
    try:
        obj = json.loads(raw)
    except ValueError:
        return raw
    return json.dumps(obj).encode() if restore(obj, back) else raw


def _restore_sse_line(line: bytes, back: Back) -> bytes:
    # Responses servers put one whole JSON event on one data: line.
    if not line.startswith(b"data:") or b"function_call" not in line:
        return line
    text = line.rstrip(b"\r\n")
    return b"data: " + _restore_json(text[5:].strip(), back) + line[len(text):]


class _Handler(BaseHTTPRequestHandler):
    timeout = 120  # a client that connects and stays silent must not keep the shim alive

    def log_message(self, *args) -> None:
        pass

    def _fail(self, status: int, message: str) -> None:
        data = json.dumps({"error": {"message": f"codex-shim: {message}", "type": "codex_shim"}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _proxy(self) -> None:
        if not self.path.startswith("/"):
            return self._fail(400, "only origin-form request paths")
        if self.headers.get("transfer-encoding"):
            return self._fail(411, "send a Content-Length")
        try:
            length = int(self.headers.get("content-length") or 0)
            if length < 0:
                raise ValueError
        except ValueError:
            return self._fail(400, "bad Content-Length")
        data = self.rfile.read(length)
        headers = [(k, v) for k, v in self.headers.items() if k.lower() not in _HOP]
        back: Back = {}
        route = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if self.command == "POST" and route.endswith("/responses"):
            encoding = (self.headers.get("content-encoding") or "identity").strip().lower()
            if encoding not in ("identity", "gzip"):
                return self._fail(415, f"unsupported Content-Encoding {encoding!r} (gzip or none)")
            try:
                body = json.loads(gzip.decompress(data) if encoding == "gzip" else data)
                back = flatten(body)
            except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError, AttributeError):
                return self._fail(400, "the request body is not a Responses request")
            data = json.dumps(body).encode()
            # the reply has to be readable to be restored
            headers = [(k, v) for k, v in headers if k.lower() not in ("content-encoding", "accept-encoding")]
            headers.append(("Accept-Encoding", "identity"))

        upstream = self.server.upstream
        path = self.path
        if path == "/v1" or path.startswith(("/v1/", "/v1?")):
            path = upstream.path.rstrip("/") + path[3:]
        cls = http.client.HTTPSConnection if upstream.scheme == "https" else http.client.HTTPConnection
        # the port is always explicit: without one http.client would split an IPv6 address at its last colon
        conn = cls(upstream.hostname, upstream.port or cls.default_port, timeout=CONNECT_TIMEOUT)
        try:
            try:
                conn.connect()
                conn.sock.settimeout(UPSTREAM_TIMEOUT)
                conn.putrequest(self.command, path or "/", skip_accept_encoding=True)
                for key, value in headers:
                    conn.putheader(key, value)
                if data or self.command in ("POST", "PUT", "PATCH"):
                    conn.putheader("Content-Length", str(len(data)))
                conn.endheaders(data or None)
                if not self._await_upstream(conn.sock):
                    return                  # the client hung up: closing `conn` stops the model server's work
                reply = conn.getresponse()
            except (OSError, http.client.HTTPException, ValueError) as exc:
                return self._fail(502, f"upstream request failed ({type(exc).__name__})")
            try:
                self._relay(reply, back)
            except (OSError, http.client.HTTPException):
                pass  # one side went away: closing both connections tells the other
        finally:
            conn.close()

    def _await_upstream(self, upstream: socket.socket) -> bool:
        """Wait for the reply to begin, watching the client too (a long prompt is silent for minutes). False: the
        client went away."""
        watch = [upstream, self.connection]
        end = time.monotonic() + UPSTREAM_TIMEOUT
        while True:
            ready = select.select(watch, [], [], max(0.0, end - time.monotonic()))[0]
            if upstream in ready or not ready:
                return True                 # (not ready: out of time, which the read itself reports)
            try:
                if not self.connection.recv(1, socket.MSG_PEEK):
                    return False
            except OSError:
                return False
            watch = [upstream]              # it sent more instead of leaving: nothing more to learn from it

    def _relay(self, reply: http.client.HTTPResponse, back: Back) -> None:
        kind = (reply.getheader("content-type") or "").lower()
        stream = bool(back) and "text/event-stream" in kind
        whole = reply.read() if back and not stream and "json" in kind else None
        if whole is not None:
            whole = _restore_json(whole, back)
        self.send_response_only(reply.status, reply.reason)
        for key, value in reply.getheaders():
            if key.lower() not in _HOP:
                self.send_header(key, value)
        # an unknown length is delimited by closing the connection (HTTP/1.0)
        size = reply.getheader("content-length") if whole is None else str(len(whole))
        if size is not None and not stream:
            self.send_header("Content-Length", size)
        self.send_header("Connection", "close")
        self.end_headers()
        if whole is not None:
            self.wfile.write(whole)
            return
        pending = b""
        while True:
            chunk = reply.read1(65536)
            if not chunk:
                break
            if stream:
                lines = (pending + chunk).split(b"\n")
                pending = lines.pop()
                chunk = b"".join(_restore_sse_line(line + b"\n", back) for line in lines)
            self.wfile.write(chunk)
        if pending:
            self.wfile.write(_restore_sse_line(pending, back))

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _proxy


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Server(ThreadingHTTPServer):
    """Threaded loopback proxy. `sock` is an already listening socket (systemd socket activation)."""

    request_queue_size = 128            # sub-agents ask all at once

    def __init__(self, listen: str, upstream: str, sock: Optional[socket.socket] = None) -> None:
        self.upstream = urllib.parse.urlsplit(upstream)
        if self.upstream.scheme not in ("http", "https") or not self.upstream.hostname:
            raise ValueError("upstream must be an http:// or https:// URL")
        self.upstream.port  # raises ValueError for a bad port
        if sock is None:
            host, sep, port = listen.rpartition(":")
            host = host.strip("[]")
            if not sep or not port.isdigit():
                raise ValueError(f"listen address must be HOST:PORT, not {listen!r}")
        else:
            host, port = sock.getsockname()[:2]
        if not _loopback(host):
            raise ValueError(f"refusing to listen on {host!r}: loopback only")
        self._lock = threading.Lock()
        self._last = time.monotonic()
        self.active = 0
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, int(port)), _Handler, bind_and_activate=sock is None)
        if sock is not None:
            self.socket.close()
            self.socket = sock
            self.server_address = sock.getsockname()

    def process_request(self, request, client_address) -> None:
        with self._lock:
            self.active += 1
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._lock:
                self.active -= 1
                self._last = time.monotonic()

    def idle_for(self) -> float:
        with self._lock:
            return 0.0 if self.active else time.monotonic() - self._last

    def handle_error(self, request, client_address) -> None:
        # the type only: exception texts can quote header values
        print(f"codex-shim: request failed ({sys.exc_info()[0].__name__})", file=sys.stderr, flush=True)


def _inherited_socket() -> Optional[socket.socket]:
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    return socket.socket(fileno=_LISTEN_FD)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="agent-workspaces codex-shim",
                                 description="Flatten Codex namespace tools for a local Responses server.")
    ap.add_argument("--listen", metavar="HOST:PORT", help=f"loopback address (default {DEFAULT_LISTEN})")
    ap.add_argument("--upstream", metavar="URL", help="the model server, e.g. http://host:port/v1")
    ap.add_argument("--config", metavar="PATH", help="JSON with listen and upstream (default: codex-shim.json)")
    ap.add_argument("--idle", type=float, default=DEFAULT_IDLE, metavar="SECONDS",
                    help="exit after this long without a request; 0 never (default %(default)s)")
    args = ap.parse_args(argv)

    config = args.config or os.path.join(paths.config_dir(), "codex-shim.json")
    try:
        conf = {}
        if args.config or os.path.exists(config):
            with open(config, encoding="utf-8") as f:
                conf = json.load(f)
        upstream = args.upstream or conf.get("upstream")
        if not upstream:
            raise ValueError(f"no upstream: give --upstream or set it in {config}")
        server = Server(args.listen or conf.get("listen") or DEFAULT_LISTEN, upstream, _inherited_socket())
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        print(f"codex-shim: {exc}", file=sys.stderr)
        return 1

    stopping: List[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda num, _frame: stopping.append(num))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    print(f"codex-shim: listening on {host}:{port}", file=sys.stderr, flush=True)
    while not stopping and not (args.idle > 0 and server.idle_for() >= args.idle):
        time.sleep(0.1)
    server.shutdown()
    while not stopping and server.active:  # accepted just as the idle limit passed: finish it
        time.sleep(0.1)
    server.server_close()  # with socket activation systemd keeps its own copy listening
    return 0
