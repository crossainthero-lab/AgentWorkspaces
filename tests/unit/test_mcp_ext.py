"""Unit tests: the terminal, job, file and window MCP tools (aw/mcp_ext.py). Terminal and window calls use a fake daemon
client; file tools work on the real filesystem, in a temporary directory, without any daemon."""
import base64
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from aw import mcp_ext  # noqa: E402
from aw.client import ApiError  # noqa: E402


class FakeClient:
    def __init__(self, **replies):
        self.calls = []
        self.replies = replies

    def call(self, method, **p):
        self.calls.append((method, p))
        if method.replace(".", "_") in self.replies:
            return self.replies[method.replace(".", "_")]
        if method.startswith("window."):
            return {"ok": True, "window": {"id": p["window"], "title": "t", "kind": "x11",
                                           "geometry": {"x": 1, "y": 2, "width": 3, "height": 4},
                                           "geometry_source": "x11", "maximized": False, "focused": True}}
        if method in ("exec.run", "exec.status"):
            return {"job": 7, "running": False, "exit_code": 0, "output": "out\n", "truncated": False}
        if method == "exec.kill":
            return {"ok": True, "running": False}
        return {"mode": "private"}


def text(out):
    return "\n".join(c["text"] for c in out)


class McpExt(unittest.TestCase):
    def test_tool_schemas(self):
        names = [t["name"] for t in mcp_ext.TOOLS]
        self.assertEqual(len(names), len(set(names)))
        for t in mcp_ext.TOOLS:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertFalse(t["inputSchema"]["additionalProperties"])
            self.assertIn("workspace", t["inputSchema"]["required"])
            for req in t["inputSchema"]["required"]:
                self.assertIn(req, t["inputSchema"]["properties"])
        # no audio, no browser profiles, no permission tooling
        self.assertFalse([n for n in names if "audio" in n or "browser" in n or "permission" in n])

    def test_window_calls(self):
        c = FakeClient()
        out = mcp_ext.call(c, "window_move", {"window": 5, "x": 10, "y": 20}, "ws")
        self.assertEqual(c.calls[-1], ("window.move", {"workspace": "ws", "window": 5, "x": 10, "y": 20}))
        self.assertEqual(json.loads(out[0]["text"])["geometry"]["width"], 3)
        mcp_ext.call(c, "window_resize", {"window": 5, "width": 300, "height": 200}, "ws")
        self.assertEqual(c.calls[-1][0], "window.resize")
        mcp_ext.call(c, "window_set_geometry", {"window": 5, "x": 1, "y": 2, "width": 3, "height": 4}, "ws")
        self.assertEqual(c.calls[-1][0], "window.set_geometry")
        with self.assertRaises(KeyError):
            mcp_ext.call(c, "nope", {}, "ws")

    def test_file_tools_are_served_here_not_by_the_daemon(self):
        self.assertEqual(mcp_ext.FILE_NAMES, {"file_read", "file_write"})
        self.assertTrue(mcp_ext.FILE_NAMES <= mcp_ext.NAMES)


class Terminal(unittest.TestCase):
    def test_command_runs_in_a_login_shell_and_reports_the_exit_code(self):
        c = FakeClient()
        out = text(mcp_ext.call(c, "terminal_exec", {"command": "ls | wc -l"}, "ws"))
        self.assertEqual(c.calls[-1], ("exec.run", {"workspace": "ws", "argv": ["bash", "-lc", "ls | wc -l"],
                                                    "wait": 120}))
        self.assertEqual(out, "exit code 0 (job 7)\nout\n")

    def test_argv_cwd_timeout_and_background(self):
        c = FakeClient()
        mcp_ext.call(c, "terminal_exec", {"argv": ["echo", "$HOME"], "cwd": "/srv", "timeout": 5000}, "ws")
        self.assertEqual(c.calls[-1][1], {"workspace": "ws", "argv": ["echo", "$HOME"], "wait": 600, "cwd": "/srv"})
        mcp_ext.call(c, "terminal_exec", {"command": "sleep 99", "background": True}, "ws")
        self.assertEqual(c.calls[-1][1]["wait"], 0)

    def test_still_running_and_truncated(self):
        c = FakeClient(exec_run={"job": 3, "running": True, "exit_code": None, "output": "tail", "truncated": True})
        out = text(mcp_ext.call(c, "terminal_exec", {"command": "make", "timeout": 5}, "ws"))
        self.assertIn("job 3 is still running after 5 s", out)
        self.assertIn("job_status", out)
        self.assertIn("only the end", out)
        self.assertTrue(out.endswith("tail"))

    def test_exactly_one_of_command_and_argv(self):
        for a in ({}, {"command": "x", "argv": ["x"]}, {"argv": "ls -l"}):
            c = FakeClient()
            with self.assertRaises(ApiError):
                mcp_ext.call(c, "terminal_exec", a, "ws")
            self.assertEqual(c.calls, [])

    def test_job_status_and_kill(self):
        c = FakeClient(exec_status={"job": 3, "running": False, "exit_code": 2, "output": "", "truncated": False})
        out = text(mcp_ext.call(c, "job_status", {"job": 3, "wait": 9, "max_bytes": 10 ** 9}, "ws"))
        self.assertEqual(c.calls[-1], ("exec.status", {"workspace": "ws", "job": 3, "wait": 9, "max_bytes": 2 << 20}))
        self.assertIn("exit code 2", out)
        self.assertIn("(no output)", out)
        self.assertIn("stopped", text(mcp_ext.call(c, "job_kill", {"job": 3}, "ws")))
        self.assertEqual(c.calls[-1], ("exec.kill", {"workspace": "ws", "job": 3}))


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def write(self, **a):
        return mcp_ext.call_file("file_write", a)

    def read(self, **a):
        return mcp_ext.call_file("file_read", a)

    def test_write_append_and_read_on_the_real_filesystem(self):
        path = os.path.join(self.dir, "a dir", "$HOME;x.txt")          # parent created, no shell involved
        self.write(path=path, content="héllo\n")
        self.write(path=path, content="more\n", append=True)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "héllo\nmore\n")
        self.assertEqual(self.read(path=path), [{"type": "text", "text": "héllo\nmore\n"}])
        self.write(path=path, content="")
        self.assertEqual(os.path.getsize(path), 0)
        self.assertEqual(text(self.read(path=path)), "")

    def test_binary(self):
        path = os.path.join(self.dir, "b")
        data = bytes(range(256)) * 100
        self.write(path=path, content_base64=base64.encodebytes(data).decode())
        self.assertEqual(base64.b64decode(text(self.read(path=path, base64=True))), data)

    def test_longer_files_are_cut_and_say_so(self):
        path = os.path.join(self.dir, "long")
        for size, limit in ((100, 100), (101, 100), (5000, 4096), (3, 1)):
            with open(path, "w") as f:
                f.write("x" * size)
            out = self.read(path=path, max_bytes=limit)
            self.assertEqual(out[0]["text"], "x" * min(size, limit), (size, limit))
            self.assertEqual(len(out), 2 if size > limit else 1, (size, limit))

    def test_missing_file_and_directory_are_errors(self):
        for path in (os.path.join(self.dir, "none"), self.dir):
            with self.assertRaises(ApiError) as e:
                self.read(path=path)
            self.assertEqual(e.exception.code, "E_IO")
            self.assertIn("cannot read " + path, e.exception.message)

    def test_write_failure_and_bad_input(self):
        with self.assertRaises(ApiError) as e:
            self.write(path=self.dir, content="x")                       # a directory cannot be written
        self.assertEqual(e.exception.code, "E_IO")
        target = os.path.join(self.dir, "f")
        for a in ({}, {"content": "x", "content_base64": "eA=="}, {"content_base64": "***"}):
            with self.assertRaises(ApiError):
                self.write(path=target, **a)
        self.assertFalse(os.path.exists(target))

    def test_oversized_write_is_refused(self):
        with self.assertRaises(ApiError):
            self.write(path=os.path.join(self.dir, "big"), content="x" * (mcp_ext.MAX_WRITE + 1))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "big")))


if __name__ == "__main__":
    unittest.main()
