import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from homelab_commander import infrascan, proxmox
from homelab_commander.api_tools import api_tools
from homelab_commander.infrascan_tools import infrascan_api_operations
from homelab_commander.tools import Tool


class InfraScanTests(unittest.TestCase):
    def test_not_configured_has_no_reads(self):
        with patch.object(infrascan, "Docker") as docker, patch.object(proxmox, "cluster_guest_rows") as guests:
            self.assertEqual(infrascan.snapshot({}), {"version": 1, "sources": []})
            docker.assert_not_called()
            guests.assert_not_called()

    def test_exact_passive_reads_and_migration_stable_id(self):
        env = {"HOMELAB_COMMANDER_DOCKER_SOCKET": "/configured.sock",
               "HOMELAB_COMMANDER_PROXMOX_CONFIG": "/configured.json"}
        guest = {"type": "qemu", "vmid": 101, "node": "arbitrary-1", "name": "same", "status": "running",
                 "env": "not-public"}
        other = {"type": "lxc", "vmid": 102, "node": "arbitrary-2", "name": "same"}
        with patch.object(infrascan.Docker, "_request", return_value=[
            {"Id": "a" * 64, "Names": ["/same"], "State": "running", "env": "not-public"},
        ]) as docker, patch.object(proxmox, "_configuration", return_value=("https://configured.example", "ref", None)) as configuration, \
                patch("homelab_commander.credentials.resolve_token", return_value="not-public"), \
                patch.object(proxmox, "_request") as guests, \
                patch.object(infrascan.proxmox_admin, "_api", return_value=[{"node": "arbitrary-1"}]) as nodes:
            guests.return_value = json.dumps({"data": [other, guest]})
            before = infrascan.snapshot(env)
            guest["node"] = "arbitrary-2"
            guests.return_value = json.dumps({"data": [guest, other]})
            after = infrascan.snapshot(env)
            self.assertEqual(docker.call_count, 2)
            docker.assert_called_with("GET", "/containers/json?all=1", (200,))
            configuration.assert_called_with(include_ca=True)
            self.assertEqual(guests.call_count, 2)
            guests.assert_called_with("https://configured.example", "not-public")
            self.assertEqual(nodes.call_count, 2)
            nodes.assert_called_with("/nodes")
        self.assertEqual([x["status"] for x in before["sources"]], ["complete"] * 3)
        old, new = (x["sources"][2]["items"] for x in (before, after))
        self.assertEqual([x["id"] for x in old], [x["id"] for x in new])
        self.assertEqual([x["kind"] for x in new], ["container", "vm"])
        self.assertNotEqual(old[1]["node"], new[1]["node"])
        self.assertNotIn("not-public", json.dumps(after))

    def test_isolated_failures_and_partial_deterministic(self):
        nodes = [{"node": key} for key in ["b", "c", "a", "dup", "dup"]] + [None]
        env = {"HOMELAB_COMMANDER_DOCKER_SOCKET": "/configured.sock",
               "HOMELAB_COMMANDER_PROXMOX_CONFIG": "/configured.json"}
        with patch.object(infrascan, "MAX_PER_SOURCE", 2), \
                patch.object(infrascan.Docker, "_request", side_effect=infrascan.DockerError("credential-value")), \
                patch.object(infrascan.proxmox_admin, "list_nodes", side_effect=[
                    json.dumps(nodes), json.dumps(list(reversed(nodes)))]), \
                patch.object(proxmox, "cluster_guest_rows", return_value=[]):
            before, after = infrascan.snapshot(env), infrascan.snapshot(env)
        self.assertEqual(before, after)
        docker, nodes, guests = before["sources"]
        self.assertEqual(docker["status"], "unavailable")
        self.assertEqual(nodes["status"], "partial")
        self.assertTrue(nodes["truncated"])
        self.assertEqual([item["name"] for item in nodes["items"]], ["a", "b"])
        self.assertEqual(guests["status"], "complete")
        self.assertEqual(guests["items"], [])
        self.assertNotIn("credential-value", json.dumps(before))

    def test_docker_inventory_aliases_group_only_matching_connections(self):
        targets = {
            "a-compose": {"socket": "/docker.sock", "compose_project": "diun"},
            "b-compose": {"socket": "/docker.sock", "compose_project": "other"},
            "system": {"socket": "/docker.sock"},
            "separate": {"socket": "/other.sock"},
            "tls-a": {"url": "https://docker.example", "ca_file": "/a.pem"},
            "tls-b": {"url": "https://docker.example", "ca_file": "/b.pem"},
        }
        original = {name: cfg.copy() for name, cfg in targets.items()}
        with patch.object(infrascan, "read_docker_targets", return_value=targets), \
                patch.object(infrascan.Docker, "_request", return_value=[
                    {"Id": "a" * 64, "Names": ["/same"], "State": "running"},
                ]) as docker:
            sources = infrascan.snapshot({infrascan.DOCKER_TARGETS_ENV: "/targets.json"})["sources"]
        self.assertEqual(docker.call_count, 4)
        self.assertEqual([src["target"] for src in sources], ["separate", "system", "tls-a", "tls-b"])
        self.assertEqual(sources[1]["aliases"], ["a-compose", "b-compose"])
        self.assertEqual(len({src["items"][0]["id"] for src in sources}), 4)
        self.assertEqual(targets, original)
        self.assertNotIn("/docker.sock", json.dumps(sources))
        self.assertNotIn("/a.pem", json.dumps(sources))

    def test_installation_and_agent_profiles_without_docker_or_proxmox(self):
        from homelab_commander.api_tools import infrastructure_configured
        with TemporaryDirectory() as folder:
            path = Path(folder) / "host.json"
            evidence = {"schema_version": 1, "scope": "installation-os",
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                        "hostname": "installation-fixture", "operating_system": "Debian",
                        "platform": "x86_64", "logical_cpus": 4, "memory_bytes": 1000,
                        "root_total_bytes": 10000, "runtimes": ["docker"], "package_managers": ["apt-get"]}
            path.write_text(json.dumps(evidence))
            env = {"HOMELAB_COMMANDER_INSTALL_HOST_PROFILE": str(path),
                   "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/configured.sock"}
            self.assertTrue(infrastructure_configured(env))
            reply = {"items": [{"agent_id": "connected-host", "session": "connected",
                                "observed_at": evidence["observed_at"], "profile_status": "observed",
                                "runtimes": ["podman"]},
                               {"agent_id": "offline-host", "session": "offline", "profile_status": "stale",
                                "observed_at": evidence["observed_at"]}],
                     "truncated": False}
            with patch("homelab_commander.host_client._gateway_call", return_value=reply) as gateway, \
                    patch.object(infrascan, "Docker") as docker, patch.object(proxmox, "cluster_guest_rows") as guests:
                local, agents = infrascan.snapshot(env)["sources"]
                gateway.assert_called_once_with("overview", {"operation": "agent_profiles"}, environ=env)
                self.assertEqual(local["items"][0]["scope"], "installation-os")
                self.assertEqual(local["items"][0]["name"], "installation-fixture")
                self.assertEqual(agents["status"], "partial")
                self.assertEqual(agents["items"][0]["evidence"]["runtimes"], ["podman"])
                self.assertEqual(agents["items"][1]["state"], "stale")
                infrascan.snapshot(env, refresh_profiles=True)
                gateway.assert_called_with("overview", {"operation": "agent_profiles_refresh"}, environ=env)
                docker.assert_not_called()
                guests.assert_not_called()

    def test_no_host_evidence_does_not_invent_container_as_installation_host(self):
        env = {"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/configured.sock"}
        with patch("homelab_commander.host_client._gateway_call",
                   return_value={"items": [], "truncated": False}):
            local, agents = infrascan.snapshot(env)["sources"]
        self.assertEqual(local["status"], "unavailable")
        self.assertEqual(local["reason"], "installation_host_evidence_unavailable")
        self.assertEqual(local["items"], [])
        self.assertEqual(agents["items"], [])
        from homelab_commander.api_tools import bindings
        from homelab_commander.server import configured_registry
        registry = configured_registry(env)
        self.assertIn(("operation_query", "infrascan.snapshot"), bindings(registry))


    def test_installation_capture_refuses_application_container_and_keeps_stale_evidence_truthful(self):
        from datetime import timedelta
        from homelab_commander import installation_inventory
        with patch.object(installation_inventory.Path, "exists", return_value=True):
            with self.assertRaisesRegex(ValueError, "installation OS"):
                installation_inventory.collect()
        with TemporaryDirectory() as work:
            folder = Path(work)
            path = folder / "installation-host.json"
            observed = datetime.now(timezone.utc)
            fixture = {"schema_version": 1, "scope": "installation-os", "observed_at": observed.isoformat(),
                       "hostname": "fixture", "operating_system": "Debian", "platform": "amd64",
                       "logical_cpus": 4, "memory_bytes": 1000, "root_total_bytes": 10000,
                       "runtimes": [], "package_managers": ["apt-get"]}
            with patch.object(installation_inventory, "collect", return_value=fixture):
                installation_inventory.write(path)
            self.assertEqual(installation_inventory.read(str(path), clock=lambda: observed)[1], "observed")
            self.assertEqual(installation_inventory.read(str(path), clock=lambda: observed + timedelta(hours=25))[1], "stale")
            path.write_text(json.dumps({**fixture, "unexpected": "not-evidence"}))
            self.assertIsNone(installation_inventory.read(str(path)))

    def test_generic_api_catalog_read_only(self):
        catalog, read = api_tools(Tool, {"infrascan": infrascan_api_operations()})
        self.assertTrue(read.read_only)
        self.assertNotIn("write", json.loads(catalog.handler({}))["providers"]["infrascan"])
        self.assertFalse(read.validate_arguments({"provider": "infrascan", "resource": "snapshot",
                                                   "parameters": {"address": "somewhere"}}))
        self.assertTrue(read.validate_arguments({"provider": "infrascan", "resource": "snapshot",
                                                 "parameters": {"refresh_profiles": True}}))
        self.assertFalse(read.validate_arguments({"provider": "infrascan", "resource": "snapshot",
                                                   "parameters": {"refresh_profiles": "true"}}))
