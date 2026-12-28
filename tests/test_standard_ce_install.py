"""The fresh public installer, including the shipped Compose entry point."""
from contextlib import redirect_stdout, redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander.full_uninstall import manifest

SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("install_ce", SOURCE / "scripts/install_ce.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def configuration(project, mode="http"):
    services = {name: {} for name in installer.SERVICES}
    services["web-ui"] = {"environment": {"HOMELAB_COMMANDER_WEB_ACCESS_MODE": mode}}
    return {"name": project, "services": services,
            "volumes": {"commander-state": {"name": project + "_commander-state"},
                        "history-state": {"name": project + "_history-state"}},
            "networks": {"default": {"name": project + "_default"}}}


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="thelyn-setup-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "install"

    def prepare(self, path=None, *, address="127.0.0.1", web_mode="http"):
        with patch.object(installer.os, "chown"):
            installer.prepare(self.root, self.root.with_name("uninstall"), "fixture-ce",
                              "local/core:fixture", "local/http:fixture", 28544, 28543, path, address=address, web_mode=web_mode)

    def test_prepare_private_files_and_ownership(self):
        self.prepare()
        self.assertEqual(json.loads((self.root / "config/credentials.json").read_text()),
                         {"credentials": {}})
        self.assertEqual((self.root / "http-credential").stat().st_mode & 0o777, 0o600)
        credential = (self.root / "http-credential").read_text().strip()
        self.assertGreaterEqual(len(credential), 32)
        self.assertNotIn(credential, (self.root / ".env").read_text())
        self.assertIn("COMMANDER_WEB_ACCESS_MODE='http'", (self.root / ".env").read_text())
        self.assertTrue((self.root / "stack/compose.standard-ce.yaml").is_file())
        self.assertFalse((self.root / "stack/compose.local-docker.yaml").exists())
        data = configuration("fixture-ce")
        owner = installer.ownership(self.root, data, "fixture-ce")
        value = manifest(json.loads(owner.read_text()))
        self.assertEqual(set(value["services"]["main"]), installer.SERVICES)
        self.assertIsNone(value["gateway_service"])
        self.assertIn({"name": "fixture-ce_history-state", "kind": "history"}, value["volumes"])
        self.assertIn({"name": "fixture-ce_commander-state", "kind": "data"}, value["volumes"])
        self.assertTrue(all(Path(entry["path"]).is_relative_to(self.root) for entry in value["files"]))
        self.assertNotIn(str(SOURCE), json.dumps(value))

    def test_explicit_https_is_persisted_and_invalid_mode_rejected(self):
        self.prepare(web_mode="https")
        self.assertIn("COMMANDER_WEB_ACCESS_MODE='https'", (self.root / ".env").read_text())
        with self.assertRaises(ValueError):
            installer.prepare(self.root.with_name("invalid"), self.root.with_name("state"),
                              "fixture", "core", "http", 1, 2, web_mode="invalid")
        self.assertFalse(self.root.with_name("invalid").exists())

    def test_compose_legacy_fallback_and_explicit_modes(self):
        if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
            self.skipTest("Compose plugin unavailable")
        self.prepare(web_mode="https")
        dotenv = self.root / ".env"
        original = dotenv.read_text()
        for setting, expected in (("https", "https"), ("http", "http"), (None, "https")):
            lines = [line for line in original.splitlines(keepends=True) if not line.startswith("COMMANDER_WEB_ACCESS_MODE=")]
            if setting is not None:
                lines.append(installer.env_line("COMMANDER_WEB_ACCESS_MODE", setting))
            dotenv.write_text("".join(lines))
            config = json.loads(installer.compose(self.root, "config", "--format", "json", capture=True).stdout)
            self.assertEqual(config["services"]["web-ui"]["environment"]["HOMELAB_COMMANDER_WEB_ACCESS_MODE"], expected)

    def test_existing_directory_refused_without_mutation(self):
        self.root.mkdir()
        sentinel = self.root / "existing"
        sentinel.write_text("unchanged")
        with patch.object(installer.os, "geteuid", return_value=0), patch.object(installer, "run") as run:
            with redirect_stderr(io.StringIO()):
                self.assertEqual(installer.main([str(self.root)]), 1)
        run.assert_not_called()
        self.assertEqual(sentinel.read_text(), "unchanged")

    def test_external_volume_rejected(self):
        self.prepare()
        data = configuration("fixture-ce")
        data["volumes"]["commander-state"]["external"] = True
        with self.assertRaises(ValueError):
            installer.ownership(self.root, data, "fixture-ce")

    def test_standard_entry_point_orders_provisioning_readiness_and_bootstrap(self):
        commands = []

        def run(args, **kwargs):
            args = list(map(str, args))
            commands.append(args)
            stdout = ""
            if args[:2] == ["docker", "compose"] and "config" in args:
                stdout = json.dumps(configuration("fixture-ce"))
            return subprocess.CompletedProcess(args, 0, stdout, "")

        def verify(*args, **kwargs):
            commands.append(["verified"])

        with patch.object(installer.os, "geteuid", return_value=0), patch.object(installer.os, "chown"), \
                patch.object(installer, "run", side_effect=run), patch.object(installer, "detect_address", return_value="192.168.1.25"), \
                patch.object(installer, "capture_inventory"), patch.object(installer, "verify_services", side_effect=verify), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(installer.main([str(self.root), "--project", "fixture-ce"]), 0)
        owner = next(i for i, args in enumerate(commands) if "full_uninstall.py" in " ".join(args))
        self.assertIn("--systemd", commands[owner])
        start = next(i for i, args in enumerate(commands) if "up" in args and args[:2] == ["docker", "compose"])
        prep = next(i for i, args in enumerate(commands) if "0:0" in args)
        verified = commands.index(["verified"])
        setup = next(i for i, args in enumerate(commands) if any("WebBootstrap" in value for value in args))
        self.assertLess(owner, prep)
        self.assertLess(prep, start)
        self.assertLess(start, verified)
        self.assertLess(verified, setup)
        self.assertTrue((self.root / "uninstall-ownership.json").is_file())
        self.assertIn("COMMANDER_HTTP_AUTHORITY='192.168.1.25:18543'", (self.root / ".env").read_text())
        self.assertEqual(sum(args[:2] == ["docker", "build"] for args in commands), 2)

    def test_https_selection_and_mismatch_before_start(self):
        def run(args, **kwargs):
            args = list(map(str, args))
            output = json.dumps(configuration("fixture-ce", "https")) if "config" in args else ""
            return subprocess.CompletedProcess(args, 0, output, "")

        with patch.object(installer.os, "geteuid", return_value=0), patch.object(installer.os, "chown"), \
                patch.object(installer, "run", side_effect=run), patch.object(installer, "capture_inventory"), \
                patch.object(installer, "verify_services") as verify, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(installer.main([str(self.root), "--project", "fixture-ce", "--address", "127.0.0.1",
                                             "--web-mode", "https", "--core-image", "core:verified",
                                             "--http-image", "http:verified"]), 0)
        self.assertIn("COMMANDER_WEB_ACCESS_MODE='https'", (self.root / ".env").read_text())
        self.assertEqual(verify.call_args.kwargs["web_mode"], "https")
        self.assertIn("configure your HTTPS reverse proxy", output.getvalue())
        self.assertNotIn("Web setup: http://", output.getvalue())

        other = self.root.with_name("mismatch")
        def mismatch(args, **kwargs):
            args = list(map(str, args))
            output = json.dumps(configuration("fixture-ce", "http")) if "config" in args else ""
            return subprocess.CompletedProcess(args, 0, output, "")
        with patch.object(installer.os, "geteuid", return_value=0), patch.object(installer.os, "chown"), \
                patch.object(installer, "run", side_effect=mismatch), patch.object(installer, "start_services") as start, \
                redirect_stderr(io.StringIO()) as error:
            self.assertEqual(installer.main([str(other), "--project", "fixture-ce", "--address", "127.0.0.1",
                                             "--web-mode", "https"]), 1)
        start.assert_not_called()
        self.assertIn("does not match", error.getvalue())

    def test_detect_lan_and_reject_ambiguous_or_public_addresses(self):
        def output(value):
            return subprocess.CompletedProcess([], 0, json.dumps(value), "")
        routes = [{"dev": "eth0"}]
        addresses = [{"ifname": "eth0", "addr_info": [{"local": "192.168.5.7", "scope": "global"}]}]
        with patch.object(installer, "run", side_effect=[output(routes), output(addresses)]):
            self.assertEqual(installer.detect_address(), "192.168.5.7")
        addresses[0]["addr_info"].append({"local": "10.1.2.3", "scope": "global"})
        with patch.object(installer, "run", side_effect=[output(routes), output(addresses)]):
            with self.assertRaisesRegex(ValueError, "--address"):
                installer.detect_address()
        for value in ("0.0.0.0", "8.8.8.8", "localhost", "::1"):
            with self.assertRaises(ValueError):
                installer.bind_address(value)
        self.assertEqual(installer.bind_address("127.0.0.1"), "127.0.0.1")

    def test_lan_compose_config(self):
        if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
            self.skipTest("Compose plugin unavailable")
        self.prepare(address="192.168.5.7")
        config = json.loads(installer.compose(self.root, "config", "--format", "json", capture=True).stdout)
        services = config["services"]
        for service, port in (("mcp", "28543"), ("web-ui", "28544")):
            self.assertEqual(services[service]["ports"][0]["host_ip"], "192.168.5.7")
            self.assertEqual(str(services[service]["ports"][0]["published"]), port)
            self.assertEqual(services[service]["environment"]["HOMELAB_COMMANDER_POLICY_STATE_DIR"], "/var/lib/commander/policy")
            self.assertTrue(any(v["source"] == "commander-state" for v in services[service]["volumes"]))
        self.assertEqual(services["web-ui"]["environment"]["HOMELAB_COMMANDER_WEB_ACCESS_MODE"], "http")
        self.assertEqual(services["mcp"]["environment"]["COMMANDER_HTTP_AUTHORITY"], "192.168.5.7:28543")
        self.assertEqual(services["web-ui"]["environment"]["HOMELAB_COMMANDER_AI_LOCAL_MCP_URL"], "http://192.168.5.7:28543/mcp")

    def test_project_collision_does_not_adopt_resources(self):
        data = configuration("fixture-ce")
        with patch.object(installer, "run", return_value=subprocess.CompletedProcess([], 0, "existing-id\n", "")):
            with self.assertRaises(ValueError):
                installer.check_new_project("fixture-ce", data)

    def test_real_compose_entry_point(self):
        if not shutil.which("docker"):
            self.skipTest("Docker CLI unavailable")
        result = subprocess.run(["docker", "compose", "version"], capture_output=True)
        if result.returncode:
            self.skipTest("Compose plugin unavailable")
        socket_path = Path(self.temp.name) / "docker.sock"
        # Compose config only needs a path; it does not connect to the socket.
        socket_path.touch()
        self.prepare(socket_path)
        config = json.loads(installer.compose(self.root, "config", "--format", "json", capture=True).stdout)
        direct = installer.run(["docker", "compose", "config", "--format", "json"], cwd=self.root,
                               env=installer.clean_environment(), capture=True)
        self.assertEqual(config, json.loads(direct.stdout))
        services = config["services"]
        self.assertEqual(set(services), installer.SERVICES)
        self.assertEqual(config["name"], "fixture-ce")
        self.assertEqual(services["mcp"]["image"], "local/http:fixture")
        self.assertEqual(services["web-ui"]["image"], "local/core:fixture")
        for service in ("mcp", "web-ui"):
            self.assertEqual(services[service]["environment"]["HOMELAB_COMMANDER_WEB_CORE_SOCKET"],
                             "/var/lib/commander/web-core.sock")
            self.assertEqual(services[service]["ports"][0]["host_ip"], "127.0.0.1")
        for service in ("mcp", "web-ui", "history"):
            self.assertTrue(any(v["source"] == "history-state" and v["target"] == "/var/lib/commander/history"
                                for v in services[service]["volumes"]))
            self.assertEqual(services[service]["environment"]["HOMELAB_COMMANDER_HISTORY_DB"],
                             "/var/lib/commander/history/history.sqlite")
        for service in ("mcp", "web-ui", "history", "webhook-out"):
            self.assertTrue(any(v["source"] == "commander-state" for v in services[service]["volumes"]))
        self.assertEqual(services["mcp"]["environment"]["HOMELAB_COMMANDER_AUDIT_FILE"],
                         "/var/lib/commander/history/audit.jsonl")
        self.assertEqual(services["web-ui"]["environment"]["HOMELAB_COMMANDER_WEB_AUDIT_FILE"],
                         "/var/lib/commander/history/audit.jsonl")
        web_env = services["web-ui"]["environment"]
        self.assertEqual(web_env["HOMELAB_COMMANDER_AUDIT_FILE"], web_env["HOMELAB_COMMANDER_WEB_AUDIT_FILE"])
        self.assertFalse(web_env.get("HOMELAB_COMMANDER_AUDIT_STDERR"))

        profiles = lambda name: next(v for v in services[name]["volumes"]
                                     if v["target"] == "/commander-target-profiles")
        self.assertTrue(profiles("mcp")["read_only"])
        self.assertFalse(profiles("web-ui").get("read_only", False))
        self.assertEqual(profiles("mcp")["source"], profiles("web-ui")["source"])
        self.assertEqual(services["mcp"]["depends_on"]["api-target-profiles"]["condition"],
                         "service_completed_successfully")
        self.assertEqual(services["mcp"]["environment"]["HOMELAB_COMMANDER_DOCKER_SOCKET"],
                         "/run/commander-docker.sock")
        self.assertFalse(any(v["target"] == "/run/commander-docker.sock"
                             for v in services["web-ui"]["volumes"]))
        self.assertFalse(any(v["target"] == "/run/commander-docker.sock"
                             for v in services["history"]["volumes"]))
        self.assertNotIn((self.root / "http-credential").read_text().strip(), json.dumps(config))
        manifest(json.loads(installer.ownership(self.root, config, "fixture-ce").read_text()))


class Reply(io.BytesIO):
    def __init__(self, value=None, *, status=200, session=None):
        super().__init__(json.dumps(value).encode() if value is not None else b"")
        self.status = status
        self.headers = {"Content-Type": "application/json"}
        if session:
            self.headers["Mcp-Session-Id"] = session


class MCPProbeTest(unittest.TestCase):
    def test_authenticated_query_includes_negotiated_headers(self):
        requests = []
        urls = []
        tool_names = ("operation_discover", "operation_query", "operation_execute", "operation_job",
                      "operation_transfer", "operation_configure")

        class Transport:
            def open(self, request, timeout):
                urls.append(request.full_url)
                msg = json.loads(request.data)
                requests.append((msg, request.headers))
                method = msg["method"]
                if method == "initialize":
                    return Reply({"jsonrpc": "2.0", "id": 1,
                                  "result": {"protocolVersion": "2025-03-26"}}, session="fixture-session")
                if method == "notifications/initialized":
                    return Reply(status=202)
                if method == "tools/list":
                    return Reply({"jsonrpc": "2.0", "id": 2,
                                  "result": {"tools": [{"name": t} for t in tool_names]}})
                return Reply({"jsonrpc": "2.0", "id": 3,
                              "result": {"content": [{"type": "text", "text": "fixture"}]}})

        installer.probe_mcp(Transport(), 28543, "fixture-credential", address="192.168.5.7")
        self.assertEqual(set(urls), {"http://192.168.5.7:28543/mcp"})
        self.assertEqual([x[0]["method"] for x in requests],
                         ["initialize", "notifications/initialized", "tools/list", "tools/call"])
        self.assertEqual(requests[-1][0]["params"]["arguments"]["operation"], "core.commander_info")
        self.assertEqual(requests[-1][1]["Mcp-session-id"], "fixture-session")
        self.assertEqual(requests[-1][1]["Mcp-protocol-version"], "2025-03-26")


if __name__ == "__main__":
    unittest.main()
