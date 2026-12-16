"""UNIT tests of the MCP server with a fake daemon client."""
import json
import os
import queue
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from aw import apps, mcp  # noqa: E402
from aw.client import ApiError  # noqa: E402


def ws(name, **kw):
    return {"name": name, "id": "w" + name, "state": "running", "display": {"width": 100,
            "height": 50, "scale": 1.0}, "input_mode": "agent", "activity": {"window_count": 0}, **kw}


class FakeDaemon:
    """Records every request. `on[method]` overrides the default reply: a value, an exception, or a function of
    the parameters; a list is consumed one element per call."""

    def __init__(self):
        self.calls = []            # (method, params)
        self.clients = []
        self.on = {}

    def client(self, **kw):
        c = FakeClient(self, kw)
        self.clients.append(c)
        return c

    def methods(self):
        return [m for m, _ in self.calls]

    def params(self, method):
        return [p for m, p in self.calls if m == method]

    def reply(self, method, p):
        self.calls.append((method, p))
        if method in self.on:
            r = self.on[method]
            if isinstance(r, list):
                r = r.pop(0) if r else None
            if callable(r):
                r = r(p)
            if isinstance(r, BaseException):
                raise r
            if r is not None:
                return r
        if method == "workspace.list":
            return {"workspaces": []}
        if method in ("workspace.get", "workspace.start"):
            return ws(p["workspace"])
        if method == "workspace.acquire":
            return ws(p.get("name", "claude-code-proj"), created=True, attached=False, also_yours=[], stopped=[])
        if method == "workspace.configure":
            return ws(p["workspace"])
        if method == "workspace.rename":
            return ws(p["name"])
        if method == "window.list":
            return {"windows": []}
        if method == "workspace.launch":
            return {"app": 1, "pid": 42}
        if method in ("exec.run", "exec.status"):
            return {"job": 1, "running": method == "exec.status", "exit_code": None if method == "exec.status" else 0,
                    "output": "", "truncated": False}
        if method == "screen.screenshot":
            return {"base64": "AAAA", "width": 10, "height": 5, "capture_ms": 1.0, "workspace": p["workspace"]}
        if method.startswith("input."):
            return {"ok": True, "pointer": {"x": p.get("x"), "y": p.get("y")}}
        return {"ok": True}


class FakeClient:
    def __init__(self, daemon, kw):
        self.daemon, self.kw, self.closed = daemon, kw, False

    def connect(self):
        return self

    def close(self):
        self.closed = True

    def call(self, method, **p):
        return self.daemon.reply(method, p)


def server(pinned=None, **env):
    env = {"AW_AGENT_KIND": "claude-code", "AW_PROJECT": "proj", **env}
    with mock.patch.dict(os.environ, env):
        for k in ("AW_WORKSPACE", "AW_SESSION"):
            if k not in env:
                os.environ.pop(k, None)
        s = mcp.Server(pinned)
    d = FakeDaemon()
    s.client_class = d.client
    return s, d


def rpc(s, method, params=None, mid=1):
    return s.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


def tool(s, tool_name, /, **args):
    return rpc(s, "tools/call", {"name": tool_name, "arguments": args})["result"]


def text(result):
    return "\n".join(c["text"] for c in result["content"] if c["type"] == "text")


class Protocol(unittest.TestCase):
    def test_initialize_states_the_rules(self):
        r = rpc(server()[0], "initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        for needle in ("REAL computer", "ensure_workspace", "'workspace' on every call", "E_PAUSED", "xdotool",
                       "No approval"):
            self.assertIn(needle, r["instructions"])
        self.assertLess(len(r["instructions"]), 2048)

    def test_skill_file_carries_the_same_text(self):
        from aw import integrations
        self.assertIn(mcp.INSTRUCTIONS, integrations.SKILL_MD)

    def test_tool_list(self):
        tools = {t["name"]: t for t in rpc(server()[0], "tools/list")["result"]["tools"]}
        for n in ("list_workspaces", "ensure_workspace", "workspace_status", "workspace_control", "screenshot",
                  "launch_app", "mouse_click", "keyboard_type", "terminal_exec", "job_status", "job_kill",
                  "file_write", "file_read", "window_move", "wait"):
            self.assertIn(n, tools)
        for n in ("request_permission", "request_human_input", "request_browser_profile", "list_browsers",
                  "launch_browser"):
            self.assertNotIn(n, tools)
        for n, t in tools.items():
            if n not in ("list_workspaces", "ensure_workspace", "wait"):
                self.assertIn("workspace", t["inputSchema"]["required"], n)
        self.assertEqual(tools["workspace_control"]["inputSchema"]["properties"]["action"]["enum"],
                         ["start", "stop", "restart", "rename", "delete"])

    def test_pinned_workspace_makes_the_argument_optional(self):
        s, _ = server("mine")
        for t in rpc(s, "tools/list")["result"]["tools"]:
            self.assertNotIn("workspace", t["inputSchema"]["required"], t["name"])
        # the shared definitions are not changed by it
        self.assertIn("workspace", next(t for t in mcp.TOOLS if t["name"] == "screenshot")["inputSchema"]["required"])

    def test_notifications_and_unknown_methods(self):
        s, _ = server()
        self.assertIsNone(s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(rpc(s, "bogus")["error"]["code"], -32601)

    def test_missing_workspace(self):
        s, d = server()
        r = tool(s, "screenshot")
        self.assertTrue(r["isError"])
        self.assertTrue(text(r).startswith("E_WORKSPACE_REQUIRED: call ensure_workspace first"), text(r))
        self.assertEqual(d.calls, [])

    def test_bad_arguments(self):
        s, d = server()
        self.assertIn("E_BAD_ARGS", text(tool(s, "mouse_move", workspace="a")))
        self.assertIn("E_BAD_ARGS", text(tool(s, "workspace_control", workspace="a", action="destroy")))
        self.assertIn("E_BAD_ARGS", text(tool(s, "job_status", workspace="a", job=1, wait="soon")))
        self.assertIn("E_UNKNOWN_TOOL", text(tool(s, "request_permission", kind="x")))
        self.assertEqual(d.calls, [])

    def test_paused_has_a_hint(self):
        s, d = server()
        d.on["input.click"] = ApiError("E_PAUSED", "manual takeover")
        r = tool(s, "mouse_click", workspace="a", x=1, y=2)
        self.assertTrue(r["isError"])
        self.assertIn("E_PAUSED", text(r))
        self.assertIn("Stop sending input", text(r))


class Identity(unittest.TestCase):
    def test_a_client_per_call_carries_the_identity(self):
        s, d = server()
        tool(s, "screenshot", workspace="a")
        tool(s, "screenshot", workspace="a")
        self.assertEqual(len(d.clients), 2)
        for c in d.clients:
            self.assertEqual(c.kw["timeout"], 180)
            self.assertEqual(c.kw["identity"]["kind"], "claude-code")
            self.assertTrue(c.closed)

    def test_timeout_follows_the_wait(self):
        s, d = server()
        tool(s, "terminal_exec", workspace="a", command="x", timeout=600)
        tool(s, "job_status", workspace="a", job=1, wait=400)
        tool(s, "terminal_exec", workspace="a", command="x", timeout=600, background=True)
        self.assertEqual([c.kw["timeout"] for c in d.clients], [630, 430, 180])

    def test_session_sources(self):
        s, _ = server()
        self.assertEqual(s.identity({"sessionId": "session-A", "threadId": "thread-B"})["session"], "session-A")
        self.assertEqual(s.identity({"threadId": "thread-B"})["session"], "thread-B")
        own = s.identity()["session"]
        self.assertEqual(s.identity({})["session"], own)
        self.assertNotEqual(own, server()[0].identity()["session"])
        self.assertEqual(server(AW_SESSION="from-the-env")[0].identity({"sessionId": "session-A"})["session"],
                         "from-the-env")

    def test_ids_are_made_valid_and_stay_distinct(self):
        s, _ = server()
        out = [s.identity({"sessionId": raw})["session"] for raw in ("a", "b", "x y/z", "x y?z", "é" * 300, "q" * 200)]
        for v in out:
            self.assertTrue(mcp.SESSION_RE.fullmatch(v), v)
        self.assertEqual(len(set(out)), len(out))

    def test_kind_and_project(self):
        self.assertEqual(server()[0].identity()["kind"], "claude-code")
        self.assertEqual(server(AW_AGENT_KIND="something")[0].identity()["kind"], "other")
        self.assertEqual(server(AW_PROJECT="My Project")[0].identity()["project"], "My Project")

    def test_same_directory_name_is_not_the_same_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = []
            old = os.getcwd()
            try:
                for parent in ("one", "two", "one"):
                    d = os.path.join(tmp, parent, "app")
                    os.makedirs(d, exist_ok=True)
                    os.chdir(d)
                    with mock.patch.dict(os.environ):
                        os.environ.pop("AW_PROJECT", None)
                        seen.append(mcp.default_project())
            finally:
                os.chdir(old)
        self.assertRegex(seen[0], r"^app#[0-9a-f]{8}$")
        self.assertNotEqual(seen[0], seen[1])
        self.assertEqual(seen[0], seen[2])


class Serving(unittest.TestCase):
    """mcp.run over real pipes."""

    def start(self, s):
        rfd, wfd = os.pipe()
        self.stdin = os.fdopen(wfd, "w")
        replies = self.replies = queue.Queue()

        class Out:
            def write(self, data):
                replies.put(json.loads(data))

            def flush(self):
                pass

        reader = os.fdopen(rfd)
        self.addCleanup(reader.close)
        self.thread = threading.Thread(target=mcp.run, kwargs={"server": s, "stdin": reader, "stdout": Out()},
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        if not self.stdin.closed:
            self.stdin.close()
        self.thread.join(15)
        self.assertFalse(self.thread.is_alive())

    def send(self, mid, method, params=None):
        self.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}) + "\n")
        self.stdin.flush()

    def call(self, mid, name, args, session=None):
        self.send(mid, "tools/call", {"name": name, "arguments": args,
                                      **({"_meta": {"sessionId": session}} if session else {})})

    def reply(self):
        return self.replies.get(timeout=10)

    def test_a_slow_call_does_not_block_ping(self):
        s, d = server()
        release = threading.Event()
        d.on["screen.screenshot"] = lambda p: release.wait(10) and None
        self.start(s)
        self.call(1, "screenshot", {"workspace": "a"})
        self.send(2, "ping")
        self.send(3, "tools/list")
        self.assertEqual([self.reply()["id"], self.reply()["id"]], [2, 3])
        release.set()
        self.assertEqual(self.reply()["id"], 1)

    def test_interleaved_calls_keep_their_own_identity(self):
        s, d = server()
        both = threading.Barrier(2, timeout=10)
        seen = {}

        def shot(p):
            both.wait()                          # both calls are inside the daemon at the same time

        d.on["screen.screenshot"] = shot
        factory = d.client

        def client(**kw):
            c = factory(**kw)
            real = c.call

            def call(method, **p):
                seen.setdefault(p["workspace"], set()).add(kw["identity"]["session"])
                return real(method, **p)
            c.call = call
            return c

        s.client_class = client
        self.start(s)
        self.call(1, "screenshot", {"workspace": "a"}, session="session-A")
        self.call(2, "screenshot", {"workspace": "b"}, session="session-B")
        for _ in range(2):
            self.assertFalse(self.reply()["result"]["isError"])
        self.assertEqual(seen, {"a": {"session-A"}, "b": {"session-B"}})

    def test_an_unexpected_exception_still_gets_a_reply(self):
        s, d = server()
        d.on["screen.screenshot"] = OSError("boom")
        d.on["window.list"] = [RuntimeError("odd")]
        self.start(s)
        self.call(1, "screenshot", {"workspace": "a"})
        r = self.reply()
        self.assertEqual((r["id"], r["result"]["isError"]), (1, True))
        self.assertTrue(text(r["result"]).startswith("E_INTERNAL: OSError: boom"), r)
        self.call(2, "list_windows", {"workspace": "a"})
        self.assertIn("E_INTERNAL: RuntimeError", text(self.reply()["result"]))

    def test_end_of_input_lets_running_calls_answer(self):
        s, d = server()
        release = threading.Event()
        d.on["screen.screenshot"] = lambda p: release.wait(10) and None
        self.start(s)
        self.call(1, "screenshot", {"workspace": "a"})
        self.stdin.write("not json\n[1]\n")
        self.stdin.close()
        threading.Timer(0.2, release.set).start()
        self.assertEqual(self.reply()["id"], 1)


class Workspaces(unittest.TestCase):
    def test_ensure_workspace_lists_other_and_stopped_ones(self):
        s, d = server()
        d.on["workspace.acquire"] = ws("claude-code-proj-3", created=False, attached=True,
                                       also_yours=["claude-code-proj", "build"], stopped=["old-one"])
        r = tool(s, "ensure_workspace", width=900, height=600)
        self.assertFalse(r["isError"], r)
        self.assertTrue(text(r).startswith("workspace 'claude-code-proj-3' attached"), text(r))
        self.assertIn("Other workspaces of this session: claude-code-proj, build.", text(r))
        self.assertIn("use or delete only ones you created yourself", text(r))
        self.assertNotIn("delete the ones you no longer need", text(r))
        self.assertIn("old-one", text(r))
        self.assertEqual(d.calls, [("workspace.acquire", {"width": 900, "height": 600})])

    def test_ensure_workspace_name_and_created(self):
        s, d = server()
        r = tool(s, "ensure_workspace", name="research")
        self.assertTrue(text(r).startswith("workspace 'research' created"), text(r))
        self.assertNotIn("Other workspaces", text(r))
        self.assertEqual(d.calls, [("workspace.acquire", {"name": "research"})])

    def test_ensure_workspace_without_a_name_acquires_the_pinned_one(self):
        s, d = server("pin")
        tool(s, "ensure_workspace")
        self.assertEqual(d.calls, [("workspace.acquire", {"name": "pin", "exclusive": True})])

    def test_list_workspaces(self):
        s, d = server()
        d.on["workspace.list"] = {"workspaces": [ws("mine"), ws("left-over", state="stopped", attachable=True)]}
        out = text(tool(s, "list_workspaces"))
        self.assertIn("- mine: running, 100x50, input=agent, windows=0 (yours)", out)
        self.assertIn("left-over: stopped", out)
        self.assertIn("takes it over", out)
        d.on["workspace.list"] = {"workspaces": []}
        self.assertIn("ensure_workspace", text(tool(s, "list_workspaces")))

    def test_pinned_workspace_is_acquired_once_and_the_call_retried(self):
        s, d = server("pin")
        d.on["screen.screenshot"] = [ApiError("E_NOT_OWNER", "not yours")]
        r = tool(s, "screenshot")
        self.assertFalse(r["isError"], r)
        self.assertEqual(d.methods(), ["screen.screenshot", "workspace.acquire", "screen.screenshot"])
        self.assertEqual(d.params("workspace.acquire"), [{"name": "pin"}])

    def test_pinned_workspace_is_not_acquired_twice(self):
        s, d = server("pin")
        d.on["screen.screenshot"] = ApiError("E_NOT_OWNER", "not yours")
        r = tool(s, "screenshot")
        self.assertIn("E_NOT_OWNER", text(r))
        self.assertEqual(d.methods().count("workspace.acquire"), 1)

    def test_other_workspaces_are_never_acquired_behind_the_agents_back(self):
        for s, d in (server(), server("pin")):
            d.on["screen.screenshot"] = ApiError("E_NOT_OWNER", "not yours")
            self.assertIn("E_NOT_OWNER", text(tool(s, "screenshot", workspace="theirs")))
            self.assertNotIn("workspace.acquire", d.methods())

    def test_pinned_workspace_is_created_on_first_use_but_not_to_delete_it(self):
        s, d = server("pin")
        missing = ApiError("E_NOT_FOUND", "no workspace 'pin'")
        d.on["screen.screenshot"] = [missing]
        self.assertFalse(tool(s, "screenshot")["isError"])
        self.assertIn("workspace.acquire", d.methods())
        d.calls.clear()
        d.on["workspace.destroy"] = missing
        self.assertTrue(tool(s, "workspace_control", action="delete")["isError"])
        self.assertEqual(d.methods(), ["workspace.destroy"])
        d.calls.clear()                              # a missing JOB does not touch the workspace
        d.on["exec.status"] = ApiError("E_NOT_FOUND", "no job 9")
        self.assertTrue(tool(s, "job_status", job=9)["isError"])
        self.assertEqual(d.methods(), ["exec.status"])

    def test_stopped_workspace_is_started_once(self):
        s, d = server()
        d.on["input.type"] = [ApiError("E_NOT_RUNNING", "stopped")]
        d.on["workspace.start"] = ws("a", stopped=["old-one"])
        r = tool(s, "keyboard_type", workspace="a", text="hi")
        self.assertFalse(r["isError"], r)
        self.assertEqual(d.methods(), ["input.type", "workspace.start", "input.type"])
        self.assertIn("old-one", text(r))
        d.calls.clear()
        d.on["input.type"] = ApiError("E_NOT_RUNNING", "stopped")
        self.assertIn("E_NOT_RUNNING", text(tool(s, "keyboard_type", workspace="a", text="hi")))
        self.assertEqual(d.methods().count("workspace.start"), 1)

    def test_start_failure_is_reported(self):
        s, d = server()
        d.on["input.type"] = ApiError("E_NOT_RUNNING", "stopped")
        d.on["workspace.start"] = ApiError("E_LIMIT", "too many")
        self.assertIn("E_LIMIT", text(tool(s, "keyboard_type", workspace="a", text="x")))
        d.on["workspace.start"] = ApiError("E_FORBIDDEN", "workspace credential")
        self.assertIn("E_NOT_RUNNING", text(tool(s, "keyboard_type", workspace="a", text="x")))

    def test_only_the_refused_request_is_repeated(self):
        s, d = server()
        d.on["screen.screenshot"] = [ApiError("E_NOT_RUNNING", "stopped")]
        with mock.patch.object(s, "_wait_first_window"):
            self.assertFalse(tool(s, "launch_app", workspace="a", command=["calc"])["isError"])
        self.assertEqual(d.methods().count("workspace.launch"), 1)

    def test_workspace_control(self):
        s, d = server()
        for action, methods in (("start", ["workspace.start"]), ("stop", ["workspace.stop"]),
                                ("restart", ["workspace.stop", "workspace.start"]),
                                ("delete", ["workspace.destroy"])):
            d.calls.clear()
            self.assertFalse(tool(s, "workspace_control", workspace="a", action=action)["isError"])
            self.assertEqual(d.methods(), methods)
        d.calls.clear()
        self.assertIn("new_name", text(tool(s, "workspace_control", workspace="a", action="rename")))
        tool(s, "workspace_control", workspace="a", action="rename", new_name="b")
        self.assertEqual(d.calls, [("workspace.rename", {"workspace": "a", "name": "b"})])

    def test_control_is_not_preceded_by_a_start(self):
        s, d = server()
        d.on["workspace.stop"] = ApiError("E_NOT_RUNNING", "stopped")
        self.assertTrue(tool(s, "workspace_control", workspace="a", action="stop")["isError"])
        self.assertEqual(d.methods(), ["workspace.stop"])

    def test_renaming_the_pinned_workspace_moves_the_pin(self):
        s, d = server("pin")
        tool(s, "workspace_control", action="rename", new_name="renamed")
        tool(s, "screenshot")
        self.assertEqual(d.params("screen.screenshot")[0]["workspace"], "renamed")

    def test_input_and_display_tools(self):
        s, d = server()
        tool(s, "double_click", workspace="a", x=1, y=2)
        self.assertEqual(d.calls[-1], ("input.click", {"workspace": "a", "x": 1, "y": 2, "count": 2}))
        tool(s, "configure_display", workspace="a", width=800)
        self.assertEqual(d.calls[-1], ("workspace.configure", {"workspace": "a", "width": 800}))
        self.assertIn("E_BAD_ARGS", text(tool(s, "configure_display", workspace="a")))

    def test_screenshot_file_is_relative_and_names_the_process(self):
        s, d = server()
        tool(s, "screenshot", workspace="a")
        tool(s, "screenshot", workspace="a")
        paths = [p["path"] for p in d.params("screen.screenshot")]
        self.assertFalse(os.path.isabs(paths[0]))
        self.assertIn(str(os.getpid()), paths[0])
        self.assertNotEqual(paths[0], paths[1])

    def test_describe_screen_without_backend_is_honest(self):
        s, _ = server()
        with mock.patch.dict(os.environ):
            for k in ("AW_VISION_URL", "AW_VISION_MODEL"):
                os.environ.pop(k, None)
            r = tool(s, "describe_screen", workspace="a")
        self.assertTrue(r["isError"])
        self.assertIn("E_NO_VISION", text(r))


def entry(name, exe, categories="", extra=""):
    return f"[Desktop Entry]\nType=Application\nName={name}\nExec={exe} %U\nCategories={categories}\n{extra}"


CHROME = ("google-chrome", entry("Google Chrome", "/usr/local/bin/google-chrome", "WebBrowser;"))
EDITOR = ("org.gnome.TextEditor", entry("Text Editor", "gnome-text-editor", "TextEditor;"))


class Apps(unittest.TestCase):
    def setUp(self):
        sleep = mock.patch.object(mcp.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.s, self.d = server()
        self.windows = [{"windows": []}]
        self.d.on["window.list"] = lambda p: self.windows.pop(0) if self.windows else {"windows": [{}]}

    def test_command_string_is_split_without_a_shell(self):
        tool(self.s, "launch_app", workspace="a", command="gnome-calculator --x; rm -rf /")
        self.assertEqual(self.d.params("workspace.launch")[0]["argv"],
                         ["gnome-calculator", "--x;", "rm", "-rf", "/"])

    def test_launch_uses_the_host_apps_as_the_user(self):
        host = [apps.parse_desktop_text(*CHROME), apps.parse_desktop_text(*EDITOR)]
        with mock.patch.object(apps, "list_apps", return_value=host):
            out = text(tool(self.s, "list_apps", workspace="a"))
            r = tool(self.s, "launch_app", workspace="a", app="browser", args=["https://example.org"])
            self.assertFalse(r["isError"], r)
            self.assertEqual(r["content"][0]["type"], "image")
            self.windows = [{"windows": []}]
            self.assertFalse(tool(self.s, "launch_app", workspace="a", app="text editor")["isError"])
        self.assertIn("browser: google-chrome", out)
        self.assertIn("text editor: org.gnome.TextEditor", out)
        argv = self.d.params("workspace.launch")[0]["argv"]
        self.assertEqual((argv[0], argv[-1]), ("/usr/local/bin/google-chrome", "https://example.org"))
        self.assertIn("--ozone-platform=wayland", argv)
        self.assertEqual(self.d.params("workspace.launch")[1]["argv"], ["gnome-text-editor"])
        self.assertEqual(self.d.methods().count("workspace.launch"), 2)
        self.assertNotIn("browser.launch", self.d.methods())
        self.assertNotIn("exec.run", self.d.methods())

    def test_a_program_that_exits_cleanly_or_runs_on_is_not_an_error(self):
        for state in ({"running": False, "exit_code": 0}, {"running": True, "exit_code": None}):
            self.d.on["exec.status"] = {"job": 1, "output": "", **state}
            self.windows = [{"windows": []}]
            self.assertFalse(tool(self.s, "launch_app", workspace="a", command=["calc"])["isError"])

    def test_parse_and_deny(self):
        self.assertIsNone(apps.parse_desktop_text("x", entry("X", "x", extra="NoDisplay=true")))
        self.assertIsNone(apps.parse_desktop_text("x", ""))
        listed = apps.list_apps_from([("x", entry("X", "x", extra="Hidden=true")), ("x", entry("X", "x")), CHROME,
                                      EDITOR], deny=["chrome"])
        self.assertEqual([a["id"] for a in listed], ["org.gnome.TextEditor"])


    def test_chromium_gets_its_flags_and_keeps_the_user_profile(self):
        app = apps.parse_desktop_text("google-chrome", entry("Google Chrome", "google-chrome", "WebBrowser;"))
        argv = apps.launch_argv(app)
        self.assertEqual(argv[0], "google-chrome")
        self.assertNotIn("--user-data-dir", " ".join(argv))
        self.assertNotIn("--password-store=basic", argv)


if __name__ == "__main__":
    unittest.main()
