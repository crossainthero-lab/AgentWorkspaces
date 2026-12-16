"""aw/codex_shim.py against an in-process fake upstream. No model server and no systemd unit is touched."""
from __future__ import annotations

import contextlib
import gzip
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from aw import codex_shim

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NS = "mcp__agent-workspaces"
FLAT = NS + "__take__screenshot"  # the tool name holds "__" itself: restoring must not split names
SECRET = "Bearer sk-never-log-me"


def fn(name):
    return {"type": "function", "name": name, "description": "d", "strict": False,
            "parameters": {"type": "object", "properties": {}}}


def request_body():
    return {
        "model": "m", "stream": True,
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            {"type": "function_call", "call_id": "c1", "namespace": NS, "name": "take__screenshot", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            {"type": "function_call", "call_id": "c2", "name": "exec_command", "arguments": "{}"},
        ],
        "tools": [
            fn("exec_command"),
            {"type": "namespace", "name": NS, "description": "SERVER INSTRUCTIONS",
             "tools": [fn("take__screenshot")]},
            {"type": "namespace", "name": "multi_agent_v1", "description": "Sub-agents.", "tools": [fn("spawn")]},
            {"type": "web_search"},
            {"type": "custom", "name": "apply_patch"},
        ],
    }


def call_item():
    return {"type": "function_call", "id": "fc", "call_id": "c3", "name": FLAT, "arguments": "{\"x\": \"function_call\"}"}


class Upstream(ThreadingHTTPServer):
    """Records every request; `reply(handler)` answers it."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), UpstreamHandler)
        self.requests = []
        self.reply = json_reply({"ok": True})
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/base/v1"


class UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.server.requests.append((self.command, self.path, self.headers, body))
        self.close_connection = True
        self.server.reply(self)

    do_POST = do_GET

    def chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()


def json_reply(obj, status=200, extra=()):
    def reply(handler):
        data = json.dumps(obj).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        for key, value in extra:
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(data)
    return reply


def sse_start(handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()


def sse(event, data, eol="\n"):
    return f"event: {event}{eol}data: {json.dumps(dict(data, type=event))}{eol}{eol}".encode()


def post(base, body, path="/v1/responses", headers=None, raw=False):
    data = body if raw else json.dumps(body).encode()
    hdr = {"Content-Type": "application/json", "Authorization": SECRET, "Accept-Encoding": "zstd,gzip"}
    hdr.update(headers or {})
    return urllib.request.urlopen(urllib.request.Request(base + path, data, hdr), timeout=10)


# no proxy from the environment may sit between the test and loopback
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.up = Upstream()
        self.addCleanup(self.up.server_close)
        self.addCleanup(self.up.shutdown)
        self.shim = codex_shim.Server("127.0.0.1:0", self.up.url)
        self.addCleanup(self.shim.server_close)
        self.addCleanup(self.shim.shutdown)
        threading.Thread(target=self.shim.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.shim.server_address[1]}"

    def sent(self):
        return json.loads(self.up.requests[-1][3])

    def test_request_is_flattened(self):
        body = request_body()
        body["instructions"] = "BASE"
        body["tool_choice"] = {"type": "function", "namespace": NS, "name": "take__screenshot"}
        post(self.base, body).read()
        _, path, headers, _ = self.up.requests[-1]
        sent = self.sent()
        self.assertEqual(path, "/base/v1/responses")
        self.assertEqual([t["name"] for t in sent["tools"]], ["exec_command", FLAT, "multi_agent_v1__spawn"])
        self.assertEqual({t["type"] for t in sent["tools"]}, {"function"})
        self.assertEqual(sent["tools"][1]["parameters"], fn("x")["parameters"])
        self.assertEqual(sent["input"][1]["name"], FLAT)
        self.assertNotIn("namespace", sent["input"][1])
        self.assertEqual(sent["input"][3]["name"], "exec_command")
        self.assertEqual(sent["tool_choice"], {"type": "function", "name": FLAT})
        self.assertTrue(sent["instructions"].startswith("BASE\n\n"))
        self.assertIn(f"{NS}__*:\nSERVER INSTRUCTIONS", sent["instructions"])
        self.assertIn("multi_agent_v1__*:\nSub-agents.", sent["instructions"])
        self.assertEqual(headers["Authorization"], SECRET)
        self.assertEqual(headers.get_all("Accept-Encoding"), ["identity"])

    def test_instructions_created_when_absent_and_untouched_without_namespaces(self):
        post(self.base, request_body()).read()
        self.assertTrue(self.sent()["instructions"].startswith(f"Tools named {NS}__*:"))
        post(self.base, {"model": "m", "input": "plain text", "tools": [fn("a")]}).read()
        self.assertNotIn("instructions", self.sent())
        self.assertEqual(self.sent()["input"], "plain text")

    def test_gzip_request(self):
        data = gzip.compress(json.dumps(request_body()).encode())
        post(self.base, data, headers={"Content-Encoding": "gzip"}, raw=True).read()
        self.assertIsNone(self.up.requests[-1][2]["Content-Encoding"])
        self.assertEqual(self.sent()["tools"][1]["name"], FLAT)

    def test_bad_requests_never_reach_upstream(self):
        cases = [(b"{}", {"Content-Encoding": "zstd"}, 415),
                 (b"not gzip", {"Content-Encoding": "gzip"}, 400),
                 (b"not json", {}, 400),
                 (b"[1]", {}, 400)]
        for data, headers, status in cases:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post(self.base, data, headers=headers, raw=True)
            self.assertEqual(ctx.exception.code, status, data)
            ctx.exception.close()
        self.assertEqual(self.up.requests, [])

    def test_sse_reply_restored_with_events_split_across_chunks(self):
        wire = (sse("response.output_item.added", {"item": call_item()})
                + sse("response.function_call_arguments.delta", {"delta": "{}"})
                + sse("response.output_item.done", {"item": call_item()}, eol="\r\n")
                + sse("response.completed", {"response": {"id": "r", "output": [call_item()]}})
                + b"data: [DONE]")  # no trailing newline

        def reply(handler):
            sse_start(handler)
            for i in range(0, len(wire), 7):
                handler.chunk(wire[i:i + 7])
            handler.wfile.write(b"0\r\n\r\n")

        self.up.reply = reply
        with post(self.base, request_body()) as res:
            self.assertEqual(res.headers["Content-Type"], "text/event-stream")
            got = res.read()
        events = [json.loads(line[5:]) for line in got.splitlines() if line.startswith(b"data: {")]
        items = [events[0]["item"], events[2]["item"], events[3]["response"]["output"][0]]
        for item in items:
            self.assertEqual((item["namespace"], item["name"]), (NS, "take__screenshot"))
            self.assertEqual(item["arguments"], call_item()["arguments"])
        # lines without a call are forwarded byte for byte, line endings included
        self.assertIn(sse("response.function_call_arguments.delta", {"delta": "{}"}), got)
        self.assertIn(b"}\r\n\r\n", got)
        self.assertTrue(got.endswith(b"data: [DONE]"))

    def test_sse_is_streamed_not_buffered(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def reply(handler):
            sse_start(handler)
            handler.chunk(sse("response.created", {"response": {"id": "r"}}))
            release.wait(10)
            handler.chunk(sse("response.completed", {"response": {"id": "r"}}))
            handler.wfile.write(b"0\r\n\r\n")

        self.up.reply = reply
        with post(self.base, request_body()) as res:
            self.assertEqual(res.readline(), b"event: response.created\n")  # while upstream still waits
            self.assertFalse(release.is_set())
            release.set()
            self.assertIn(b"response.completed", res.read())

    def test_json_reply_restored(self):
        self.up.reply = json_reply({"output": [call_item(), {"type": "function_call", "name": "exec_command"}]})
        with post(self.base, request_body()) as res:
            data = res.read()
            self.assertEqual(int(res.headers["Content-Length"]), len(data))
        out = json.loads(data)["output"]
        self.assertEqual((out[0]["namespace"], out[0]["name"]), (NS, "take__screenshot"))
        self.assertEqual(out[1], {"type": "function_call", "name": "exec_command"})

    def test_upstream_error_passed_through(self):
        self.up.reply = json_reply({"error": {"message": "context too long"}}, status=400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post(self.base, request_body())
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(json.load(ctx.exception)["error"]["message"], "context too long")
        ctx.exception.close()

    def test_other_paths_proxied_unchanged(self):
        self.up.reply = json_reply({"data": [call_item()]}, extra=[("X-Server", "fake")])
        req = urllib.request.Request(self.base + "/v1/models?client_version=1", headers={"Authorization": SECRET})
        with urllib.request.urlopen(req, timeout=10) as res:
            self.assertEqual(res.headers["X-Server"], "fake")
            self.assertEqual(res.read(), json.dumps({"data": [call_item()]}).encode())
        method, path, headers, _ = self.up.requests[-1]
        self.assertEqual((method, path, headers["Authorization"]), ("GET", "/base/v1/models?client_version=1", SECRET))

        raw = gzip.compress(json.dumps(request_body()).encode())
        post(self.base, raw, path="/v1/chat/completions", headers={"Content-Encoding": "gzip"}, raw=True).read()
        _, path, headers, body = self.up.requests[-1]
        self.assertEqual((path, body, headers["Content-Encoding"]), ("/base/v1/chat/completions", raw, "gzip"))
        self.assertEqual(headers["Accept-Encoding"], "zstd,gzip")

        urllib.request.urlopen(self.base + "/health", timeout=10).read()
        self.assertEqual(self.up.requests[-1][1], "/health")

    def test_unreachable_upstream_is_502(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))  # bound, never listening: connections are refused
            self.shim.upstream = self.shim.upstream._replace(netloc=f"127.0.0.1:{s.getsockname()[1]}")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post(self.base, request_body())
        self.assertEqual(ctx.exception.code, 502)
        self.assertNotIn(b"sk-never", ctx.exception.read())
        ctx.exception.close()


class AccountAppsTest(unittest.TestCase):
    def test_account_connectors_are_left_out_for_a_local_model(self):
        fn = {"type": "function", "name": "go", "parameters": {}}
        body = {"tools": [{"type": "namespace", "name": "mcp__codex_apps__gmail", "description": "mail", "tools": [fn]},
                          {"type": "namespace", "name": "mcp__agent_workspaces", "tools": [fn]}]}
        back = codex_shim.flatten(body)
        self.assertEqual([t["name"] for t in body["tools"]], ["mcp__agent_workspaces__go"])
        self.assertEqual(list(back), ["mcp__agent_workspaces__go"])
        self.assertNotIn("instructions", body)


class RefusalTest(unittest.TestCase):
    def run_main(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = codex_shim.main(list(argv))
        return code, err.getvalue()

    def test_loopback_only(self):
        for listen in ("0.0.0.0:0", "192.0.2.1:0", ":0", "[::]:0", "example.com:80"):
            code, err = self.run_main("--listen", listen, "--upstream", "http://127.0.0.1:1/v1")
            self.assertEqual(code, 1, listen)
            self.assertIn("loopback only", err)

    def test_inherited_socket_must_be_loopback(self):
        # Unbound on purpose: a wildcard bind needs a free ephemeral port, which hosts
        # with tens of thousands of open sockets do not have (EADDRINUSE). An unbound
        # socket reports the same ('0.0.0.0', 0) address, and Server refuses it before use.
        with socket.socket() as s:
            with self.assertRaisesRegex(ValueError, "loopback only"):
                codex_shim.Server("127.0.0.1:0", "http://127.0.0.1:1/v1", s)

    def test_bad_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "nope.json")
            self.assertEqual(self.run_main("--config", missing)[0], 1)
        self.assertEqual(self.run_main("--listen", "127.0.0.1:0", "--upstream", "ftp://x")[0], 1)


class ProcessTest(unittest.TestCase):
    """main() as a real process: config file, idle exit, SIGTERM, socket activation."""

    def setUp(self):
        self.up = Upstream()
        self.addCleanup(self.up.server_close)
        self.addCleanup(self.up.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        os.makedirs(os.path.join(self.tmp, "agent-workspaces"))
        with open(os.path.join(self.tmp, "agent-workspaces", "codex-shim.json"), "w") as f:
            json.dump({"listen": "127.0.0.1:0", "upstream": self.up.url}, f)

    def start(self, *args, wrapper="", **popen):
        code = wrapper + "import sys; from aw.codex_shim import main; sys.exit(main(sys.argv[1:]))"
        env = {k: v for k, v in os.environ.items() if not k.startswith("LISTEN_")}
        env["XDG_CONFIG_HOME"] = self.tmp
        proc = subprocess.Popen([sys.executable, "-c", code, *args], cwd=ROOT, env=env,
                                stderr=subprocess.PIPE, text=True, **popen)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        watchdog = threading.Timer(30, proc.kill)  # bounds readline() and every later wait
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        line = proc.stderr.readline()
        self.assertIn("listening on 127.0.0.1:", line)
        return proc, "http://" + line.rsplit(" ", 1)[1].strip()

    def test_idle_exit_waits_for_the_active_request(self):
        def slow(handler):
            time.sleep(1.5)
            json_reply({"output": [call_item()]})(handler)

        self.up.reply = slow
        proc, base = self.start("--idle", "0.5")  # upstream and listen come from the default config
        with post(base, request_body()) as res:
            self.assertEqual(json.load(res)["output"][0]["namespace"], NS)
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertNotIn("sk-never", proc.stderr.read())

    def test_sigterm_exits_during_a_stream(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def stuck(handler):
            sse_start(handler)
            handler.chunk(sse("response.created", {"response": {"id": "r"}}))
            release.wait(20)

        self.up.reply = stuck
        proc, base = self.start()
        with post(base, request_body()) as res:
            self.assertEqual(res.readline(), b"event: response.created\n")
            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=5), 0)
        self.assertLess(time.monotonic() - started, 3)
        self.assertNotIn("sk-never", proc.stderr.read())

    def test_socket_activation(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            fd = s.fileno()
            # what systemd does: the listener on fd 3, LISTEN_PID naming the process
            wrapper = (f"import os; os.dup2({fd}, 3); os.set_inheritable(3, True); "
                       "os.environ.update(LISTEN_FDS='1', LISTEN_PID=str(os.getpid())); ")
            proc, base = self.start("--idle", "1", "--listen", "127.0.0.1:1", wrapper=wrapper, pass_fds=(fd,))
            self.assertEqual(base, f"http://127.0.0.1:{s.getsockname()[1]}")
            post(base, request_body()).read()
            self.assertEqual(proc.wait(timeout=5), 0)
            # the listener survives the exit: the next connection queues for the next start
            socket.create_connection(s.getsockname(), timeout=2).close()


if __name__ == "__main__":
    unittest.main()
