"""UNIT tests: `integrate` and the CLI in throw-away homes. Nothing real is touched: HOME, CODEX_HOME,
CLAUDE_CONFIG_DIR, the XDG dirs, the base dir and the systemd unit dir are all temporary, the agent CLIs are fakes (plus
one round trip with the real `codex` when installed, in the same temporary homes) and no daemon is started."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from aw import cli, integrations  # noqa: E402
from aw.client import ApiError  # noqa: E402

REAL_CODEX = shutil.which("codex")

# behaves like `codex mcp add|remove|list` as observed with codex-cli 0.174: add replaces the whole server table
FAKE_AGENT = r'''#!/usr/bin/env python3
import os, sys, json
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(os.path.basename(sys.argv[0]) + " " + " ".join(a) + "\n")
if os.path.basename(sys.argv[0]) != "codex":
    sys.exit(0)
cfg = os.path.join(os.environ["CODEX_HOME"], "config.toml")
text = open(cfg).read() if os.path.exists(cfg) else ""
def drop(t):
    out, skip = [], False
    for line in t.splitlines(True):
        if line.startswith("["):
            skip = line.startswith(("[mcp_servers.agent-workspaces]", "[mcp_servers.agent-workspaces."))
        if not skip:
            out.append(line)
    return "".join(out).rstrip("\n") + "\n" if "".join(out).strip() else ""
if a[:2] == ["mcp", "add"]:
    envs = [a[i + 1] for i, x in enumerate(a) if x == "--env"]
    cmd = a[a.index("--") + 1:]
    base = drop(text)
    text = base + ("\n" if base else "") + "[mcp_servers.agent-workspaces]\ncommand = %s\nargs = %s\n" % (
        json.dumps(cmd[0]), json.dumps(cmd[1:])) + "\n[mcp_servers.agent-workspaces.env]\n" + "".join(
        "%s = %s\n" % (e.split("=", 1)[0], json.dumps(e.split("=", 1)[1])) for e in envs)
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    open(cfg, "w").write(text)
elif a[:2] == ["mcp", "remove"]:
    open(cfg, "w").write(drop(text))
elif a[:2] == ["mcp", "list"]:
    print("agent-workspaces" if "[mcp_servers.agent-workspaces]" in text else "none")
'''

CONFIG = '''# my codex
model = "vis"
model_provider = "spark"
model_catalog_json = "catalog.json"

[model_providers.spark]
name = "Spark"
base_url = "{url}"   # on the LAN
wire_api = "responses"

[mcp_servers.other]
command = "x"
'''
PROFILE = '''model = "txt"

[model_providers.spark]
base_url = '{url}'
'''
CATALOG = ('{\n    "models": [\n        {"slug": "vis", "input_modalities": ["text"]},\n'
           '        {"slug": "txt", "input_modalities": ["text"]},\n        {"slug": "bare"}\n    ]\n}')


class FakeModels(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        data = json.dumps({"data": [
            {"id": "vis", "architecture": {"input_modalities": ["text", "image"]}},
            {"id": "txt", "architecture": {"input_modalities": ["text"]}},
            {"id": "other", "aliases": ["bare"], "architecture": {"input_modalities": ["text", "image"]}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Args:
    def __init__(self, agent, action, **kw):
        self.agent, self.action = agent, action
        self.workspace = self.prompt = self.model = self.project = self.config = self.local_provider = None
        self.dry_run = self.no_auto_approve = False
        self.__dict__.update(kw)


class Home(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="awig-")
        p = lambda *a: os.path.join(self.d, *a)
        self.codex, self.claude, self.units = p("codex"), p("claude"), p("units")
        for d in ("home", "bin", "codex", "claude", "rt"):
            os.makedirs(p(d))
        for name in ("codex", "claude"):
            with open(p("bin", name), "w") as f:
                f.write(FAKE_AGENT)
            os.chmod(p("bin", name), 0o755)
        env = {"HOME": p("home"), "PATH": p("bin") + ":/usr/bin:/bin", "CODEX_HOME": self.codex,
               "CLAUDE_CONFIG_DIR": self.claude, "XDG_CONFIG_HOME": p("xconfig"), "XDG_DATA_HOME": p("xdata"),
               "XDG_STATE_HOME": p("xstate"), "XDG_RUNTIME_DIR": p("rt"), "AW_BASE_DIR": p("base"),
               "AW_HOST_RUNTIME_DIR": p("rt"), "AW_SYSTEMD_UNIT_DIR": self.units, "AW_ENV_DIR": p("env"),
               "AW_NO_AUTOSTART": "1", "FAKE_LOG": p("calls.log")}
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(shutil.rmtree, self.d, True)

    def integrate(self, agent, action, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = integrations.run(Args(agent, action, **kw))
        return code, out.getvalue()

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="") as f:
            f.write(text)

    def read(self, path):
        with open(path, "rb") as f:
            return f.read().decode()

    def tree(self):
        """Every file below the temporary directory, except the fake CLIs' call log."""
        return {os.path.join(r, n): self.read(os.path.join(r, n)) for r, _, files in os.walk(self.d)
                for n in files if n != "calls.log"}

    def calls(self):
        path = os.environ["FAKE_LOG"]
        return self.read(path) if os.path.exists(path) else ""


class Claude(Home):
    def setUp(self):
        super().setUp()
        self.settings = os.path.join(self.claude, "settings.json")
        self.write(self.settings, '{\n    "model": "opus",\n    "permissions": {\n        "allow": [\n'
                                  '            "Bash(git *)"\n        ]\n    }\n}')

    def allow(self):
        return json.loads(self.read(self.settings))["permissions"]["allow"]

    def test_install_allows_only_this_server_and_uninstall_restores_the_bytes(self):
        before = self.read(self.settings)
        code, out = self.integrate("claude-code", "install")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.allow(), ["Bash(git *)", "mcp__agent-workspaces"])
        once = self.read(self.settings)
        self.integrate("claude-code", "install")
        self.assertEqual(self.read(self.settings), once)
        self.assertTrue(os.path.exists(os.path.join(self.claude, "skills", "agent-workspaces", "SKILL.md")))
        self.assertIn("auto-approval of its tools is ON", self.integrate("claude-code", "status")[1])
        code, out = self.integrate("claude-code", "uninstall")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read(self.settings), before)
        self.assertFalse(os.path.exists(os.path.join(self.claude, "skills", "agent-workspaces")))

    def test_no_auto_approve_skips_it_and_takes_back_an_earlier_one(self):
        before = self.read(self.settings)
        self.integrate("claude-code", "install", no_auto_approve=True)
        self.assertEqual(self.allow(), ["Bash(git *)"])
        self.integrate("claude-code", "install")
        self.integrate("claude-code", "install", no_auto_approve=True)
        self.assertEqual(self.allow(), ["Bash(git *)"])
        self.integrate("claude-code", "uninstall")
        self.assertEqual(self.read(self.settings), before)

    def test_dry_run_writes_nothing(self):
        before = self.tree()
        code, out = self.integrate("claude-code", "install", dry_run=True)
        self.assertEqual(code, 0, out)
        self.assertIn("would add mcp__agent-workspaces", out)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), "")
        self.integrate("claude-code", "install")
        before = self.tree()
        log = self.calls()
        out = self.integrate("claude-code", "uninstall", dry_run=True)[1]
        self.assertIn("permissions.allow", out)
        self.assertIn("would remove", out)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), log)

    def test_skill_of_an_earlier_version_is_refreshed_but_a_users_own_is_not(self):
        sp = integrations.skill_path("claude-code")
        old = ("---\nname: agent-workspaces\ndescription: old\n---\n\n## Graphical computer use: AgentWorkspaces\n\n"
               "old text\n")
        self.write(sp, old)
        self.assertIn("would update", self.integrate("claude-code", "install", dry_run=True)[1])
        self.assertEqual(self.read(sp), old)
        self.integrate("claude-code", "install")
        self.assertEqual(self.read(sp), integrations.SKILL_MD)
        mine = "---\nname: agent-workspaces\n---\n\nmy own notes\n"
        self.write(sp, mine)
        self.integrate("claude-code", "install")
        self.integrate("claude-code", "uninstall")
        self.assertEqual(self.read(sp), mine)

    def test_workspace_that_exists_is_assigned(self):
        calls = []

        class Fake:
            def __init__(self, **kw):
                calls.append(("client", kw.get("autostart")))

            def call(self, method, **p):
                calls.append((method, p))
                if p.get("workspace") == "gone":
                    raise ApiError("E_NOT_FOUND", "no workspace")
                return {"id": "w1", "name": "demo", "agent": {"label": "Claude Code"}}

            def close(self):
                pass

        with mock.patch.object(integrations, "Client", Fake):
            out = self.integrate("claude-code", "install", workspace="demo")[1]
            self.assertIn("'demo' is assigned to Claude Code", out)
            self.assertIn(("workspace.assign", {"workspace": "w1", "agent_kind": "claude-code"}), calls)
            self.assertIn(("client", True), calls)
            self.assertIn("AW_WORKSPACE=demo", self.calls())
            out = self.integrate("claude-code", "install", workspace="gone")[1]
            self.assertIn("created on first use", out)
            del calls[:]
            self.integrate("claude-code", "install", workspace="demo", dry_run=True)
            self.assertNotIn("workspace.assign", [c[0] for c in calls])
            self.assertIn(("client", False), calls)


class Codex(Home):
    def setUp(self):
        super().setUp()
        self.cfg = os.path.join(self.codex, "config.toml")

    def server(self):
        return tomllib.loads(self.read(self.cfg))["mcp_servers"]["agent-workspaces"]

    def test_server_settings_survive_reinstall_and_uninstall_restores_the_bytes(self):
        for before in ('model = "m"\n\n[mcp_servers.other]\ncommand = "x"\n', 'model = "m"', None):
            if before is None:
                os.remove(self.cfg)
            else:
                self.write(self.cfg, before)
            code, out = self.integrate("codex", "install")
            self.assertEqual(code, 0, out)
            s = self.server()
            self.assertEqual(s["default_tools_approval_mode"], "approve")
            self.assertEqual(s["tool_timeout_sec"], 3600)
            self.assertEqual(s["env_vars"], ["XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"])
            self.assertEqual(s["env"]["AW_AGENT_KIND"], "codex")
            once = self.read(self.cfg)
            self.integrate("codex", "install")                     # `mcp add` wiped the keys: set again, no duplicates
            self.assertEqual(self.read(self.cfg), once)
            self.assertNotIn("approval_policy", once)
            self.assertNotIn("sandbox", once)
            self.assertEqual(self.integrate("codex", "uninstall")[0], 0)
            if before is None:
                self.assertFalse(os.path.exists(self.cfg))
            else:
                self.assertEqual(self.read(self.cfg), before)

    def test_no_auto_approve(self):
        self.integrate("codex", "install")
        self.integrate("codex", "install", no_auto_approve=True)
        self.assertNotIn("default_tools_approval_mode", self.server())
        self.assertEqual(self.server()["tool_timeout_sec"], 3600)
        self.assertIn("auto-approval of its tools is OFF", self.integrate("codex", "status")[1])

    def test_local_provider_needs_codex(self):
        self.assertEqual(self.integrate("claude-code", "install", local_provider="spark")[0], 2)


class LocalProvider(Home):
    def setUp(self):
        super().setUp()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), FakeModels)
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}/v1"
        self.cfg = os.path.join(self.codex, "config.toml")
        self.profile = os.path.join(self.codex, "fast.config.toml")
        self.catalog = os.path.join(self.codex, "catalog.json")
        self.write(self.cfg, CONFIG.format(url=self.url))
        self.write(self.profile, PROFILE.format(url=self.url))
        self.write(self.catalog, CATALOG)
        self.shim_conf = os.path.join(os.environ["XDG_CONFIG_HOME"], "agent-workspaces", "codex-shim.json")
        self.originals = {p: self.read(p) for p in (self.cfg, self.profile, self.catalog)}

    def assert_restored(self):
        for path, text in self.originals.items():
            self.assertEqual(self.read(path), text, path)
        self.assertFalse(os.path.exists(self.shim_conf))
        self.assertEqual(os.listdir(self.units), [])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.shim_conf), "guard-state.json")))
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.shim_conf)) if n.endswith(".orig")], [])

    def models(self):
        return {m["slug"]: m.get("input_modalities") for m in json.loads(self.read(self.catalog))["models"]}

    def test_install_reinstall_uninstall(self):
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 0, out)
        self.assertIn('base_url = "http://127.0.0.1:18787/v1"   # on the LAN\n', self.read(self.cfg))
        self.assertEqual(self.read(self.profile),
                         PROFILE.format(url="X").replace("'X'", '"http://127.0.0.1:18787/v1"'))
        self.assertEqual(json.loads(self.read(self.shim_conf)), {"listen": "127.0.0.1:18787", "upstream": self.url})
        self.assertEqual(sorted(os.listdir(self.units)), ["agent-workspaces-codex-shim.service",
                                                          "agent-workspaces-codex-shim.socket"])
        service = self.read(os.path.join(self.units, "agent-workspaces-codex-shim.service"))
        self.assertIn(os.path.join(integrations.ROOT, "bin", "agent-workspaces"), service)
        self.assertNotIn("Restart=always", service)
        self.assertEqual(self.models(), {"vis": ["text", "image"], "txt": ["text"], "bare": ["text", "image"]})
        installed = self.tree()
        for flags in ({"local_provider": "spark"}, {}):           # the upgrade step, with and without the flag
            code, out = self.integrate("codex", "install", **flags)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.tree(), installed)
        self.assertIn(f"goes through the shim to {self.url}", self.integrate("codex", "status")[1])
        self.assertEqual(self.integrate("codex", "uninstall")[0], 0)
        self.assert_restored()

    def test_dry_run_writes_nothing(self):
        before = self.tree()
        code, out = self.integrate("codex", "install", local_provider="spark", dry_run=True)
        self.assertEqual(code, 0, out)
        for needle in ("would set base_url", "codex-shim.json", "would install", "catalog.json"):
            self.assertIn(needle, out)
        self.assertEqual(self.tree(), before)
        self.integrate("codex", "install", local_provider="spark")
        before = self.tree()
        out = self.integrate("codex", "uninstall", dry_run=True)[1]
        self.assertIn("would restore base_url", out)
        self.assertEqual(self.tree(), before)

    def test_different_base_urls_are_refused_before_anything_changes(self):
        self.write(self.profile, PROFILE.format(url="http://elsewhere:1/v1"))
        before = self.tree()
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 1)
        self.assertIn("different base_url values", out)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), "")
        code, out = self.integrate("codex", "install", local_provider="nope")
        self.assertEqual(code, 1)
        self.assertIn("no [model_providers.nope]", out)

    def test_a_form_that_cannot_be_edited_exactly_is_refused(self):
        self.write(self.cfg, 'model_providers.spark.base_url = "http://h:1/v1"\n')
        os.remove(self.profile)
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 1)
        self.assertIn("its own line", out)

    def test_a_new_server_address_becomes_the_new_original(self):
        self.integrate("codex", "install", local_provider="spark")
        new = "http://127.0.0.1:1/v1"                              # nothing listens there
        for path, text in ((self.cfg, CONFIG), (self.profile, PROFILE)):
            self.write(path, text.format(url=new))
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(self.read(self.shim_conf))["upstream"], new)
        self.integrate("codex", "uninstall")
        self.assertEqual(self.read(self.cfg), CONFIG.format(url=new))
        self.assertEqual(self.read(self.profile), PROFILE.format(url=new))
        self.assertEqual(self.read(self.catalog), CATALOG)

    def test_a_provider_the_user_reverted_is_not_routed_again_without_the_flag(self):
        self.integrate("codex", "install", local_provider="spark")
        self.write(self.cfg, self.originals[self.cfg])
        self.write(self.profile, self.originals[self.profile])
        code, out = self.integrate("codex", "install")
        self.assertEqual(code, 0, out)
        self.assertIn("left alone", out)
        self.assertIn(f'base_url = "{self.url}"', self.read(self.cfg))
        self.integrate("codex", "uninstall")
        self.assertEqual(self.read(self.profile), self.originals[self.profile])
        self.assertEqual(self.read(self.catalog), CATALOG)

    def test_models_are_asked_with_the_token_of_the_providers_auth_command(self):
        token = os.path.join(self.d, "home", "token")
        self.write(token, "s3cret-token\n")

        class Locked(FakeModels):
            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer s3cret-token":
                    self.send_response(401)
                    self.end_headers()
                    return
                super().do_GET()

        self.http.RequestHandlerClass = Locked
        self.write(self.cfg, self.originals[self.cfg].replace(
            "[mcp_servers.other]", f'[model_providers.spark.auth]\ncommand = "cat"\nargs = ["{token}"]\n\n'
                                   "[mcp_servers.other]"))
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.models()["vis"], ["text", "image"])
        self.assertNotIn("s3cret", out)
        self.assertEqual(self.integrate("codex", "uninstall")[0], 0)
        os.remove(token)                                            # a command that fails is reported, not fatal
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 0, out)
        self.assertIn("CalledProcessError", out)
        self.assertEqual(self.read(self.catalog), CATALOG)

    def test_unreachable_server_does_not_fail_the_install(self):
        for path, text in ((self.cfg, CONFIG), (self.profile, PROFILE)):
            self.write(path, text.format(url="http://127.0.0.1:1/v1"))
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 0, out)
        self.assertIn('"input_modalities": ["text", "image"]', out)
        self.assertEqual(self.read(self.catalog), CATALOG)

    def test_a_catalog_changed_since_keeps_that_change_on_uninstall(self):
        self.integrate("codex", "install", local_provider="spark")
        data = json.loads(self.read(self.catalog))
        data["models"].append({"slug": "mine"})
        self.write(self.catalog, json.dumps(data, indent=4))
        self.integrate("codex", "uninstall")
        self.assertEqual(self.models(), {"vis": ["text"], "txt": ["text"], "bare": None, "mine": None})

    def test_a_socket_that_cannot_start_leaves_the_provider_alone(self):
        os.environ.pop("AW_SYSTEMD_UNIT_DIR")
        systemctl = os.path.join(self.d, "bin", "systemctl")
        self.write(systemctl, '#!/bin/sh\necho "systemctl $*" >> "$FAKE_LOG"\n[ "$2" != enable ]\n')
        os.chmod(systemctl, 0o755)
        code, out = self.integrate("codex", "install", local_provider="spark")
        self.assertEqual(code, 1)
        self.assertIn("were not changed", out)
        self.assertIn("systemctl --user enable --now agent-workspaces-codex-shim.socket", self.calls())
        self.assertIn(f'base_url = "{self.url}"', self.read(self.cfg))
        self.assertEqual(self.read(self.catalog), CATALOG)
        self.assertFalse(os.path.exists(self.shim_conf))
        self.assertEqual(os.listdir(os.path.join(os.environ["XDG_CONFIG_HOME"], "systemd", "user")), [])


@unittest.skipUnless(REAL_CODEX, "codex is not installed")
class RealCodex(Home):
    """The installed codex CLI against a temporary CODEX_HOME and HOME."""

    def codex_cli(self, *args):
        r = subprocess.run(["codex", *args], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_round_trip_restores_the_bytes_and_codex_reads_the_result(self):
        os.environ["PATH"] = os.path.dirname(REAL_CODEX) + ":/usr/bin:/bin"
        cfg = os.path.join(self.codex, "config.toml")
        catalog = os.path.join(self.codex, "catalog.json")
        self.write(cfg, "")
        model = json.loads(self.codex_cli("debug", "models"))["models"][0]      # codex's own catalog format
        model.update(slug="vis", display_name="vis", input_modalities=["text"])
        self.write(catalog, json.dumps({"models": [model]}))
        original_catalog = self.read(catalog)
        http = ThreadingHTTPServer(("127.0.0.1", 0), FakeModels)
        threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        before = CONFIG.format(url=f"http://127.0.0.1:{http.server_address[1]}/v1").replace(
            '"catalog.json"', json.dumps(catalog)) + "\n# a closing comment\n"
        self.write(cfg, before)
        for _ in range(2):
            code, out = self.integrate("codex", "install", local_provider="spark")
            self.assertEqual(code, 0, out)
        got = self.codex_cli("mcp", "get", "agent-workspaces")
        self.assertIn("default_tools_approval_mode: approve", got)
        self.assertIn("tool_timeout_sec: 3600", got)
        self.assertEqual(json.loads(self.codex_cli("debug", "models"))["models"][0]["input_modalities"],
                         ["text", "image"])
        self.assertEqual(self.integrate("codex", "uninstall")[0], 0)
        self.assertEqual(self.read(cfg), before)
        self.assertEqual(self.read(catalog), original_catalog)


class Cli(Home):
    def run_cli(self, argv, reply):
        calls = []

        class Fake:
            def call(self, method, **p):
                calls.append((method, p))
                return reply

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Client", Fake), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, calls, err.getvalue()

    def test_create_sends_no_environment_options(self):
        reply = {"name": "a", "id": "w1", "state": "running"}
        code, calls, err = self.run_cli(["create", "--name", "a"], reply)
        self.assertEqual(code, 0)
        params = calls[0][1]
        for key in ("env", "env_mounts", "env_net", "home", "audio", "sandbox", "xwayland", "memory_max"):
            self.assertNotIn(key, params)
        self.assertEqual(err, "")

    def test_removed_commands_and_options(self):
        for argv in (["approvals", "list"], ["create", "--name", "a", "--sandbox"], ["viewer"], ["env", "status"],
                     ["token", "list", "a"], ["grants", "list"], ["audit"], ["audio-info", "a"], ["browsers"],
                     ["integrate", "codex", "install", "--no-env"], ["integrate", "codex", "install", "--no-guard"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cli.build_parser().parse_args(argv)

    def test_codex_shim_gets_its_own_options(self):
        with mock.patch("aw.codex_shim.main", return_value=7) as shim:
            self.assertEqual(cli.main(["codex-shim", "--listen", "127.0.0.1:0", "--idle", "1"]), 7)
        shim.assert_called_once_with(["--listen", "127.0.0.1:0", "--idle", "1"])

    def test_integrate_options(self):
        a = cli.build_parser().parse_args(["integrate", "codex", "install", "--local-provider", "spark",
                                           "--no-auto-approve"])
        self.assertEqual((a.local_provider, a.no_auto_approve), ("spark", True))


if __name__ == "__main__":
    unittest.main()
