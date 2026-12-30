from pathlib import Path
import tempfile
import unittest

from homelab_commander.agent_enrollment import issuer_from_env
from homelab_commander.host_client import AgentRegistry


class InstallerIssuerTest(unittest.TestCase):
    def test_not_enabled_without_gateway(self):
        self.assertIsNone(issuer_from_env({}))

    def test_fixed_configuration_and_single_pairing(self):
        with tempfile.TemporaryDirectory() as work:
            database = Path(work) / "agents.sqlite3"
            registry = AgentRegistry(database)
            try:
                env = {
                    "HOMELAB_COMMANDER_AGENT_GATEWAY_STATE": work,
                    "HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN": "http://thelyn.example",
                    "HOMELAB_COMMANDER_AGENT_BINARY_URL": "https://packages.example/agent",
                    "HOMELAB_COMMANDER_AGENT_BINARY_SHA256": "a" * 64,
                    "HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_URL": "https://packages.example/updater",
                    "HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_SHA256": "b" * 64,
                    "HOMELAB_COMMANDER_AGENT_SERVICE_USER": "agent",
                }
                command = issuer_from_env(env)("new-host")
                self.assertIn("http://thelyn.example", command)
                self.assertIn("https://packages.example/agent", command)
                self.assertEqual(registry.db.execute("SELECT agent_id FROM pairing").fetchall(),
                                 [("new-host",)])
                env["HOMELAB_COMMANDER_AGENT_BINARY_URL"] = "http://untrusted.example/agent"
                with self.assertRaises(ValueError):
                    issuer_from_env(env)("another-host")
                self.assertEqual(registry.db.execute("SELECT agent_id FROM pairing").fetchall(),
                                 [("new-host",)])
            finally:
                registry.db.close()

    def test_commander_operation_uses_shared_issuer_and_keeps_secret_out_of_audit(self):
        import json
        from io import StringIO

        from homelab_commander.api_tools import public_tools
        from homelab_commander.server import Server, configured_registry

        with tempfile.TemporaryDirectory() as work:
            database = Path(work) / "agents.sqlite3"
            registry = AgentRegistry(database)
            self.addCleanup(registry.db.close)
            env = {
                "HOMELAB_COMMANDER_AGENT_GATEWAY_STATE": work,
                "HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN": "https://thelyn.example",
                "HOMELAB_COMMANDER_AGENT_BINARY_URL": "https://packages.example/agent",
                "HOMELAB_COMMANDER_AGENT_BINARY_SHA256": "a" * 64,
                "HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_URL": "https://packages.example/updater",
                "HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_SHA256": "b" * 64,
                "HOMELAB_COMMANDER_AGENT_SERVICE_USER": "agent",
            }
            tools = configured_registry(env)
            audit = StringIO()
            server = Server(None, "local-operator", registry=tools, audit=audit,
                            local_tools=frozenset(tools), local_writes=frozenset({"api_write"}))
            self.assertEqual(len(public_tools()), 6)
            found = server._call({"name": "operation_discover", "arguments": {"module": "host-agent"}})
            operations = json.loads(found["content"][0]["text"])["operations"]
            self.assertEqual([op["id"] for op in operations], ["host-agent.install_command"])
            self.assertFalse(operations[0]["web_read"])
            rejected = server._call({"name": "operation_execute", "arguments": {
                "operation": "host-agent.install_command", "parameters": {
                    "agent_id": "test-host", "bundle_url": "https://user.example/agent",
                },
            }})
            self.assertTrue(rejected["isError"])
            self.assertEqual(registry.db.execute("SELECT agent_id FROM pairing").fetchall(), [])
            result = server._call({"name": "operation_execute", "arguments": {
                "operation": "host-agent.install_command", "parameters": {"agent_id": "test-host"},
            }})
            self.assertFalse(result["isError"])
            command = json.loads(result["content"][0]["text"])["install_command"]
            self.assertIn("https://packages.example/agent", command)
            self.assertNotIn("https://packages.example/agent", audit.getvalue())
            self.assertNotIn("test-host", audit.getvalue())
            self.assertEqual(registry.db.execute("SELECT agent_id FROM pairing").fetchall(), [("test-host",)])

    def test_onboarding_keeps_existing_host_and_guest_ssh_operations(self):
        import json
        from unittest.mock import patch

        from homelab_commander.api_tools import configured_api_providers

        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "links.json"
            config.write_text(json.dumps({"my-agent": "my-agent"}))
            env = {"HOMELAB_COMMANDER_AGENT_GATEWAY_STATE": work,
                   "HOMELAB_COMMANDER_AGENT_LINKS": str(config)}
            with patch("homelab_commander.host_client._managed_profiles", return_value={"ssh": {}}):
                mode = configured_api_providers(env)["host-agent"]
            self.assertIn("health", {operation[0] for operation in mode["read"]})
            self.assertEqual({operation[0] for operation in mode["write"]},
                             {"install_command", "guest_exec", "host_exec", "observation_start", "file_write", "package_job"})

    def test_updater_configuration_required_before_pairing(self):
        with tempfile.TemporaryDirectory() as work:
            registry = AgentRegistry(Path(work) / "agents.sqlite3")
            try:
                env = {
                    "HOMELAB_COMMANDER_AGENT_GATEWAY_STATE": work,
                    "HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN": "https://thelyn.example",
                    "HOMELAB_COMMANDER_AGENT_BINARY_URL": "https://packages.example/agent",
                    "HOMELAB_COMMANDER_AGENT_BINARY_SHA256": "a" * 64,
                    "HOMELAB_COMMANDER_AGENT_SERVICE_USER": "agent",
                }
                with self.assertRaises(ValueError):
                    issuer_from_env(env)("lab")
                self.assertEqual(registry.db.execute("SELECT agent_id FROM pairing").fetchall(), [])
            finally:
                registry.db.close()

    def test_embedded_unit_definitions_match_distribution(self):
        import shlex
        from homelab_commander.host_client import _encode_link, render_agent_install

        cmd = render_agent_install(server="http://thelyn.example", bundle_url="https://packages.example/agent",
                                   digest="a" * 64, updater_url="https://packages.example/updater",
                                   updater_digest="b" * 64, user="agent", ca_pem=None,
                                   code=_encode_link(bytes(32)))
        beginning = cmd.split("\nset -eu", 1)[0].split("\n", 1)[1]
        settings = dict(v.split("=", 1) for v in shlex.split(beginning))
        units = Path(__file__).resolve().parents[1] / "hostagent/systemd/system"
        for key, file in (("updater_unit_template", "homelab-commander-agent-update.service"),
                          ("updater_path_template", "homelab-commander-agent-update.path"),
                          ("package_unit_template", "homelab-commander-agent-packages.service"),
                          ("package_path_template", "homelab-commander-agent-packages.path")):
            self.assertEqual(settings[key] + "\n", (units / file).read_text())


class ConnectedInstallerTest(unittest.TestCase):
    def test_release_channel_completeness_and_exact_inventory(self):
        import hashlib
        import io
        import json
        from unittest.mock import patch

        from homelab_commander.agent_release_source import connected_release_source

        origin = "https://repo.example"
        files = {}
        def release(version, *, complete=True, prerelease=False, branded=False):
            tag = "host-agent-" + version
            summaries, rows = [], []
            def put(name, data, summarize=True):
                url = f"{origin}/{tag}/{name}"
                files[url] = data
                rows.append({"name": name, "size": len(data), "browser_download_url": url})
                digest = hashlib.sha256(data).hexdigest()
                if summarize:
                    summaries.append(f"{digest}  {name}")
                return digest
            manifest = {"version": version, "release_tag": tag, "artifacts": [], "updaters": []}
            for platform in ("linux-amd64", "linux-arm64"):
                for key, prefix in (("artifacts", "rootine-host-agent-"), ("updaters", "rootine-agent-updater-")):
                    name = (prefix.replace("rootine-", "thelyn-") if branded else prefix) + platform
                    data = f"{version}/{name}".encode()
                    digest = put(name, data)
                    manifest[key].append({"platform": platform, "asset": name,
                                          "sha256": digest, "size_bytes": len(data)})
                    if key == "artifacts" and (complete or platform == "linux-amd64"):
                        inventory = {"schema_version": 1, "version": version, "platform": platform,
                                     "files": [{"path": "rootine-host-agent", "sha256": digest}]}
                        put(f"owned-files-{platform}.json", json.dumps(inventory).encode())
            put("manifest.json", json.dumps(manifest).encode())
            put("SHA256SUMS", ("\n".join(summaries) + "\n").encode(), summarize=False)
            return {"tag_name": tag, "draft": False, "prerelease": prerelease, "assets": rows}

        releases = [release("v0.1.0"), release("v0.2.0-rc.1", prerelease=True),
                    release("v0.2.0-rc.2", prerelease=True, branded=True),
                    release("v0.2.0-rc.3", complete=False, prerelease=True)]
        def get(path):
            if "/releases?" in path:
                return releases
            return next(row for row in releases if path.endswith(row["tag_name"]))

        target = {"url": origin, "credential_ref": "fixture"}
        with (patch("homelab_commander.agent_release_source.gitea.configured_gitea_targets", return_value={"private": target}),
              patch("homelab_commander.agent_release_source.gitea._get", side_effect=get),
              patch("homelab_commander.agent_release_source._private_release_response",
                    side_effect=lambda ref, **_: io.BytesIO(files[ref.release_url]))):
            source = connected_release_source({"repository": "owner/repo", "target": "private"}, {})
            stable = source.latest_installation()
            preview = source.latest_installation(preview=True)
        self.assertEqual({row[0].version for row in stable.values()}, {"v0.1.0"})
        self.assertEqual({row[0].version for row in preview.values()}, {"v0.2.0-rc.2"})
        self.assertIn("rootine-host-agent-", stable["linux-amd64"][0].release_url)
        for platform, (agent, updater, inventory) in preview.items():
            self.assertIn("thelyn-host-agent-", agent.release_url)
            self.assertIn("thelyn-agent-updater-", updater.release_url)
            self.assertEqual(updater.platform, platform + "-updater")
            self.assertEqual(agent.platform, platform)
            self.assertEqual(inventory["files"][0]["sha256"], agent.sha256)

    def test_shell_selects_architecture_without_issuing_second_pairing(self):
        import shlex
        import subprocess
        from unittest.mock import patch

        bundles = {}
        for platform, digest in (("linux-amd64", "a" * 64), ("linux-arm64", "b" * 64)):
            base = f"https://gateway.example/agent/artifacts/v0.1.0-rc.2/{platform}"
            bundles[platform] = {"bundle_url": base, "updater_url": base + "-updater",
                                 "digest": digest, "updater_digest": "c" * 64,
                                 "inventory": {"version": "v0.1.0-rc.2", "platform": platform,
                                               "schema_version": 1, "files": [
                                                   {"path": "rootine-host-agent", "sha256": digest}]}}
        def renderer(**options):
            return "printf '%s' " + shlex.quote(options["bundle_url"]) + "\n"

        with (patch("homelab_commander.agent_enrollment.Path") as path,
              patch("homelab_commander.agent_enrollment.AgentRegistry") as registry,
              patch("homelab_commander.agent_enrollment._gateway_call", return_value={"configured": True, "bundles": bundles}),
              patch("homelab_commander.agent_enrollment.render_agent_install", side_effect=renderer)):
            import os
            import stat
            info = path.return_value.lstat.return_value
            info.st_mode, info.st_uid = stat.S_IFDIR | 0o700, os.geteuid()
            db = path.return_value.__truediv__.return_value.lstat.return_value
            db.st_mode, db.st_uid = stat.S_IFREG | 0o600, os.geteuid()
            command = issuer_from_env({"HOMELAB_COMMANDER_AGENT_GATEWAY_STATE": "/fixture",
                                       "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/fixture/gateway"})("new-host")
            registry.return_value.issue.assert_called_once_with("new-host")
        for machine, platform in (("x86_64", "linux-amd64"), ("aarch64", "linux-arm64")):
            fixture = f"uname() {{ printf %s {machine}; }}\n"
            run = subprocess.run(["sh", "-c", fixture + command], capture_output=True, text=True, check=True)
            self.assertEqual(run.stdout, bundles[platform]["bundle_url"])
        run = subprocess.run(["sh", "-c", "uname() { printf %s armv7l; }\n" + command],
                             capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Unsupported agent architecture", run.stderr)

    def test_gateway_outage_does_not_issue_legacy_pairing(self):
        import os
        import stat
        from unittest.mock import patch
        from homelab_commander.host_client import HostClientError

        with (patch("homelab_commander.agent_enrollment.Path") as path,
              patch("homelab_commander.agent_enrollment.AgentRegistry") as registry,
              patch("homelab_commander.agent_enrollment._gateway_call",
                    side_effect=HostClientError("No complete connected agent installation release could be confirmed"))):
            info = path.return_value.lstat.return_value
            info.st_mode, info.st_uid = stat.S_IFDIR | 0o700, os.geteuid()
            db = path.return_value.__truediv__.return_value.lstat.return_value
            db.st_mode, db.st_uid = stat.S_IFREG | 0o600, os.geteuid()
            issuer = issuer_from_env({"HOMELAB_COMMANDER_AGENT_GATEWAY_STATE": "/fixture",
                                      "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/fixture/gateway",
                                      "HOMELAB_COMMANDER_AGENT_BINARY_URL": "https://legacy.example/rc1"})
            with self.assertRaisesRegex(HostClientError, "No complete connected"):
                issuer("new-host")
            registry.assert_not_called()
