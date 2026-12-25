import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from homelab_commander.package_cli import Packages
from homelab_commander.package_recovery import Recovery


CURRENT, PREVIOUS, AGENT = ("sha256:" + digit * 64 for digit in "123")
INIT = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18",
                                           "serverInfo": {"name": "homelab-commander"}}}
TOOLS = {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.state = self.root / "versions.json"
        self.packages = Packages(self.state, [self.root / "base.yaml", self.root / "override.yaml"])
        self.seed = {
            "mcp": {"current": "example/mcp:v2", "current_id": CURRENT,
                    "previous": "example/mcp:v1", "previous_id": PREVIOUS},
            "agent": {"current": "example/agent:v1", "current_id": AGENT, "previous": None},
        }
        self.state.write_text(json.dumps(self.seed))
        self.images = {CURRENT, PREVIOUS, AGENT}
        self.probes = {}
        self.actions = []
        self.daemon = True
        self.config_ok = True
        self.override_image = None
        self.compose_build = None
        self.cleanup_id = "abcdef123456"
        self.cleanup_returncode = 0

    def fake_docker(self, args, **opts):
        self.actions.append((args, opts))
        if args[1] == "info":
            return subprocess.CompletedProcess(args, 0 if self.daemon else 1, "28")
        if args[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(args, 0 if args[-1] in self.images else 1, args[-1] + "\n")
        if args[1:3] == ["container", "ls"]:
            self.assertRegex(args[-1], r"^label=io\.homelab\.commander\.recovery=[a-f0-9]{32}$")
            return subprocess.CompletedProcess(args, 0, self.cleanup_id)
        if args[1:3] == ["container", "rm"]:
            self.assertEqual(args[-2:], ["-f", self.cleanup_id])
            return subprocess.CompletedProcess(args, self.cleanup_returncode, "")
        self.assertEqual(args[:6], ["docker", "compose", "-f", str(self.root / "base.yaml"),
                                   "-f", str(self.root / "override.yaml")])
        image = opts["env"]["COMMANDER_MCP_IMAGE"]
        if args[6] == "config":
            return subprocess.CompletedProcess(args, 0 if self.config_ok else 1,
                                               json.dumps({"services": {
                                                   "mcp": {"image": self.override_image or image, "build": self.compose_build}}}))
        self.assertEqual(args[6:13], ["run", "--rm", "-T", "--no-deps", "--pull", "never", "--name"])
        self.assertEqual(args[-1], "mcp")
        self.assertRegex(args[13], r"^commander-recovery-[a-f0-9]{32}$")
        self.assertEqual(args[14:16], ["--label", args[13].replace(
            "commander-recovery-", "io.homelab.commander.recovery=")])
        self.assertEqual([json.loads(line)["method"] for line in opts["input"].splitlines()],
                         ["initialize", "notifications/initialized", "tools/list"])
        mode = self.probes.get(image)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(args, 15)
        result = [INIT, TOOLS] if mode != "bad-mcp" else [INIT, dict(TOOLS, result={})]
        return subprocess.CompletedProcess(args, 1 if mode == "exit" else 0,
                                           "".join(json.dumps(frame) + "\n" for frame in result))

    def recovery(self, repair=True):
        return Recovery(self.packages, run=self.fake_docker).run_check(repair=repair)

    def test_healthy_does_not_probe_previous_or_change_selection(self):
        before = self.state.read_bytes()
        result = self.recovery()
        self.assertEqual(result["status"], "healthy")
        self.assertFalse(result["changed"])
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue(all(PREVIOUS not in args and opts.get("env", {}).get("COMMANDER_MCP_IMAGE") != PREVIOUS
                            for args, opts in self.actions))

    def test_previous_is_verified_before_select_and_not_bounced_back(self):
        self.probes[CURRENT] = "bad-mcp"
        before = self.state.read_bytes()
        diagnosed = self.recovery(repair=False)
        self.assertEqual(diagnosed["status"], "unhealthy")
        self.assertEqual(diagnosed["diagnosis"], "mcp-protocol-failed")
        self.assertEqual(self.state.read_bytes(), before)
        repaired = self.recovery()
        self.assertEqual(repaired["status"], "rolled-back")
        self.assertEqual(repaired["selected_id"], PREVIOUS)
        actual = self.packages.status()
        self.assertEqual(actual["agent"], self.seed["agent"])
        self.assertEqual(actual["mcp"], {"current": "example/mcp:v1", "current_id": PREVIOUS,
                                         "previous": None, "previous_id": None})
        self.probes[PREVIOUS] = "exit"
        self.assertEqual(self.recovery()["status"], "no-recorded-rollback")
        self.assertEqual(self.packages.status(), actual)

    def test_failed_fallback_and_invalid_compose_leave_existing_selection(self):
        self.probes[CURRENT] = self.probes[PREVIOUS] = "exit"
        self.assertEqual(self.recovery()["status"], "rollback-unavailable")
        self.assertEqual(self.packages.status(), self.seed)
        self.config_ok = False
        self.assertEqual(self.recovery()["diagnosis"], "invalid-compose")
        self.config_ok = True
        self.override_image = "example/mcp:wrong"
        self.assertEqual(self.recovery()["diagnosis"], "compose-image-mismatch")
        self.override_image = None
        self.compose_build = {"context": "dev"}
        self.assertEqual(self.recovery()["diagnosis"], "compose-not-image-only")
        self.assertEqual(self.packages.status(), self.seed)

    def test_legacy_unpinned_or_engine_outage_cannot_select_or_pull(self):
        self.daemon = False
        self.assertEqual(self.recovery()["status"], "docker-unavailable")
        self.assertEqual(len(self.actions), 1)
        self.daemon = True
        del self.seed["mcp"]["current_id"]
        self.state.write_text(json.dumps(self.seed))
        self.assertEqual(self.recovery()["diagnosis"], "unpinned")
        self.assertEqual(self.packages.status(), self.seed)

    def test_timeout_removes_only_labeled_probe_and_failed_cleanup_stops(self):
        self.probes[CURRENT] = "timeout"
        self.cleanup_returncode = 1
        self.assertEqual(self.recovery()["diagnosis"], "probe-cleanup-unverified")
        self.assertEqual(self.packages.status(), self.seed)
        self.cleanup_returncode = 0
        self.assertEqual(self.recovery()["status"], "rolled-back")

    def test_missing_current_recovers_offline_but_missing_previous_never_pulls(self):
        self.images.remove(CURRENT)
        self.images.remove(PREVIOUS)
        self.assertEqual(self.recovery()["fallback"], "image-unavailable")
        self.assertEqual(self.packages.status(), self.seed)
        self.assertFalse(any("pull" in args for args, _ in self.actions))
        self.images.add(PREVIOUS)
        self.assertEqual(self.recovery()["status"], "rolled-back")

    def test_cli_repairs_with_real_mcp_protocol_on_previous_image(self):
        docker = self.root / "docker"
        docker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "image = os.environ.get('COMMANDER_MCP_IMAGE')\n"
            "if args[0] == 'info': print('fixture')\n"
            "elif args[:2] == ['image', 'inspect']: print(args[-1])\n"
            "elif 'config' in args: print(json.dumps({'services': {'mcp': {'image': image}}}))\n"
            "elif 'run' in args:\n"
            f"    if image == {CURRENT!r}: sys.exit(1)\n"
            f"    if image != {PREVIOUS!r}: sys.exit(9)\n"
            "    os.execv(sys.executable, [sys.executable, '-m', 'homelab_commander.server'])\n"
            "else: sys.exit(9)\n",
            encoding="utf-8",
        )
        docker.chmod(0o700)
        env = {"PATH": str(self.root), "HOME": str(self.root), "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        inv = subprocess.run([sys.executable, "-B", "-m", "homelab_commander.package_recovery",
                              "--state", str(self.state), "--compose", str(self.root / "base.yaml"),
                              "repair"], env=env, text=True, capture_output=True, timeout=5)
        self.assertEqual(inv.returncode, 0, inv.stdout)
        self.assertEqual(json.loads(inv.stdout)["selected_id"], PREVIOUS)
        self.assertEqual(self.packages.status()["mcp"]["current_id"], PREVIOUS)

    def test_host_cli_without_docker_or_mcp_remains_available(self):
        env = {**os.environ, "PATH": str(self.root), "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        inv = subprocess.run([sys.executable, "-B", "-m", "homelab_commander.package_recovery",
                              "--state", str(self.state), "--compose", str(self.root / "base.yaml"),
                              "diagnose"], env=env, text=True, capture_output=True, timeout=5)
        self.assertEqual(inv.returncode, 1)
        self.assertEqual(json.loads(inv.stdout)["status"], "docker-unavailable")
        self.assertNotIn("Traceback", inv.stderr)
        self.assertEqual(self.packages.status(), self.seed)


class StartupRecoveryTests(unittest.TestCase):
    def test_package_mcp_start_checks_recovery_but_agent_and_explicit_skip_do_not(self):
        from unittest.mock import patch, call
        from homelab_commander import package_cli

        base = ["--state", "/fixture/state.json", "--compose", "/fixture/compose.yaml", "run"]
        with patch.object(package_cli, "Packages") as create, \
             patch.object(Recovery, "run_check", return_value={"status": "rolled-back"}) as check, \
             patch("sys.stderr"):
            create.return_value.run.side_effect = lambda _: self.assertTrue(check.called)
            self.assertEqual(package_cli.main(base + ["mcp"]), 0)
            check.assert_called_once_with(repair=True)
            create.return_value.run.side_effect = None
            self.assertEqual(package_cli.main(base + ["agent"]), 0)
            self.assertEqual(package_cli.main(base + ["mcp", "--without-recovery"]), 0)
            check.assert_called_once_with(repair=True)
            self.assertEqual(create.return_value.run.call_args_list, [call("mcp"), call("agent"), call("mcp")])
