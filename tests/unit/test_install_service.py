"""install.sh --enable-service / uninstall.sh against a throw-away HOME and a FAKE systemctl: no real systemd, no real
user unit is touched. The fake records its arguments."""
import glob
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class InstallService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="awinst-")
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "fakebin")
        os.makedirs(self.home)
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp, "calls.log")
        for name in ("systemctl", "labwc", "systemd-run"):
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\nexit 0\n')
            os.chmod(p, 0o755)
        # the runtime and base dirs are temporary too: uninstall.sh must never reach the live daemon from a test
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
                    "XDG_DATA_HOME": os.path.join(self.home, ".local", "share"), "LANG": "C.UTF-8",
                    "XDG_RUNTIME_DIR": os.path.join(self.tmp, "rt"), "AW_BASE_DIR": os.path.join(self.tmp, "base"),
                    "XDG_STATE_HOME": os.path.join(self.home, "state"), "AW_NO_AUTOSTART": "1",
                    "AW_NO_X11_BUILD": "1"}
        self.prefix = os.path.join(self.tmp, "prefix")
        self.unit = os.path.join(self.home, ".config", "systemd", "user", "agent-workspaces.service")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_sh(self, script, *args):
        return subprocess.run(["bash", os.path.join(ROOT, script), "--prefix", self.prefix, "--bin-dir", os.path.join(self.home, "bin"), *args],
                              env=self.env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

    def calls(self):
        return open(self.log).read() if os.path.exists(self.log) else ""

    def test_default_installs_the_unit_but_does_not_enable_it(self):
        r = self.run_sh("install.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(self.unit))
        self.assertNotIn("systemctl --user enable", self.calls())
        self.assertIn("--enable-service", r.stdout)           # tells the person how

    def test_enable_service_enables_and_starts_it(self):
        r = self.run_sh("install.sh", "--enable-service")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("systemctl --user enable --now agent-workspaces.service", self.calls())

    def test_uninstall_disables_it_and_removes_the_unit(self):
        self.run_sh("install.sh", "--enable-service")
        open(self.log, "w").close()
        r = self.run_sh("uninstall.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("systemctl --user disable --now agent-workspaces.service", self.calls())
        self.assertFalse(os.path.exists(self.unit))
        self.assertFalse(os.path.exists(self.prefix))

    def fake(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def files(self, root):
        out = {}
        for path in glob.glob(os.path.join(root, "**"), recursive=True, include_hidden=True):
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    out[path] = f.read()
        return out

    def test_next_steps_name_the_registered_agents_and_no_agent_config_is_edited(self):
        self.fake("claude", f'echo "claude $*" >> "{self.log}"\necho "agent-workspaces: python3 - connected"\n')
        self.fake("codex", f'echo "codex $*" >> "{self.log}"\necho "nothing configured"\n')
        for name in (".claude/settings.json", ".codex/config.toml"):
            os.makedirs(os.path.dirname(os.path.join(self.home, name)), exist_ok=True)
            with open(os.path.join(self.home, name), "w") as f:
                f.write("{}\n" if name.endswith("json") else 'model = "m"\n')
        before = {**self.files(os.path.join(self.home, ".claude")), **self.files(os.path.join(self.home, ".codex"))}
        r = self.run_sh("install.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        steps = r.stdout.split("Required next steps")[1]
        for needle in ("agent-workspaces integrate claude-code install",
                       "keeps prompting", "integrate codex install --local-provider NAME",
                       "systemctl --user restart agent-workspaces.service", "restart running agent sessions",
                       "log out and in"):
            self.assertIn(needle, steps)
        self.assertNotIn("integrate codex install\n", steps)
        self.assertEqual({**self.files(os.path.join(self.home, ".claude")),
                          **self.files(os.path.join(self.home, ".codex"))}, before)
        for line in self.calls().splitlines():
            if line.startswith(("claude", "codex")):
                self.assertEqual(line.split()[1:], ["mcp", "list"])
        for unit in ("socket", "service"):
            self.assertTrue(os.path.exists(os.path.join(self.prefix, "packaging", f"agent-workspaces-codex-shim.{unit}")))

    def test_dry_runs_write_nothing(self):
        before = self.files(self.home)
        r = self.run_sh("install.sh", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.files(self.home), before)
        self.assertFalse(os.path.exists(self.prefix))
        self.run_sh("install.sh")
        before, installed = self.files(self.home), self.files(self.prefix)
        r = self.run_sh("uninstall.sh", "--dry-run", "--stop-workspaces")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.files(self.home), before)
        self.assertEqual({p: c for p, c in self.files(self.prefix).items() if "__pycache__" not in p},
                         {p: c for p, c in installed.items() if "__pycache__" not in p})

    def test_uninstall_restores_a_routed_codex_provider_and_removes_the_shim_units(self):
        self.run_sh("install.sh")
        cfg = os.path.join(self.home, ".codex", "config.toml")
        os.makedirs(os.path.dirname(cfg), exist_ok=True)
        original = '[model_providers.local]\nbase_url = "http://127.0.0.1:1/v1"\n'
        with open(cfg, "w") as f:
            f.write(original)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from aw import integrations as i; "
                "i.apply_provider('local')")
        r = subprocess.run(["python3", "-I", "-B", "-c", code, self.prefix], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        units = os.path.join(self.home, ".config", "systemd", "user")
        socket_unit = os.path.join(units, "agent-workspaces-codex-shim.socket")
        self.assertTrue(os.path.exists(socket_unit))
        with open(os.path.join(units, "agent-workspaces-codex-shim.service")) as f:
            self.assertIn(f'ExecStart="{self.prefix}/bin/agent-workspaces" codex-shim', f.read())
        with open(cfg) as f:
            self.assertIn("127.0.0.1:18787", f.read())
        r = self.run_sh("uninstall.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(cfg) as f:
            self.assertEqual(f.read(), original)
        self.assertEqual(glob.glob(os.path.join(units, "*codex-shim*")), [])
        self.assertIn("systemctl --user disable --now agent-workspaces-codex-shim.socket", self.calls())

    def fake_cli(self):
        """The installed CLI replaced by one that records how it was called and lists one workspace."""
        path = os.path.join(self.prefix, "bin", "agent-workspaces")
        with open(path, "w") as f:
            f.write(f'#!/bin/sh\necho "cli $* autostart-off=${{AW_NO_AUTOSTART:-0}}" >> "{self.log}"\n'
                    'case "$*" in *list*) echo \'{"workspaces": [{"id": "w1"}]}\';; esac\nexit 0\n')
        os.chmod(path, 0o755)
        open(self.log, "w").close()

    def test_stopping_workspaces_stops_them_and_keeps_the_records(self):
        self.run_sh("install.sh")
        self.fake_cli()
        r = self.run_sh("uninstall.sh", "--stop-workspaces")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cli stop w1 ", self.calls())
        self.assertNotIn("cli destroy w1 ", self.calls())

    def test_uninstall_stops_an_on_demand_daemon_and_a_dry_run_starts_none(self):
        self.run_sh("install.sh")
        self.fake_cli()
        del self.env["AW_NO_AUTOSTART"]
        r = self.run_sh("uninstall.sh", "--stop-workspaces", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("autostart-off=0", self.calls())
        self.assertNotIn("cli stop-daemon", self.calls())
        open(self.log, "w").close()
        r = self.run_sh("uninstall.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cli stop-daemon", self.calls())

    def test_a_daemon_that_is_running_but_not_enabled_is_named_in_the_next_steps(self):
        self.fake("systemctl", f'echo "systemctl $*" >> "{self.log}"\ncase "$*" in *is-enabled*) exit 1;; esac\nexit 0\n')
        r = self.run_sh("install.sh")
        self.assertIn("systemctl --user restart agent-workspaces.service", r.stdout)
        # neither enabled nor active, but a daemon that was started on demand
        self.fake("systemctl", f'echo "systemctl $*" >> "{self.log}"\ncase "$*" in *is-*) exit 1;; esac\nexit 0\n')
        self.assertNotIn("stop-daemon", self.run_sh("install.sh").stdout)
        daemon = subprocess.Popen(["bash", "-c", "exec -a aw.daemon sleep 60"])
        self.addCleanup(daemon.wait)
        self.addCleanup(daemon.kill)
        os.makedirs(self.env["AW_BASE_DIR"], exist_ok=True)
        with open(os.path.join(self.env["AW_BASE_DIR"], "daemon.pid"), "w") as f:
            f.write(str(daemon.pid))
        for _ in range(100):
            with open(f"/proc/{daemon.pid}/cmdline", "rb") as f:
                if f.read().startswith(b"aw.daemon"):
                    break
            time.sleep(0.02)
        r = self.run_sh("install.sh")
        self.assertIn("agent-workspaces stop-daemon", r.stdout)

