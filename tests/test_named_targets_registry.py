from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander import infrascan, proxmox, proxmox_admin
from homelab_commander.server import Server, configured_registry
from homelab_commander.targets import current_target


class NamedTargets(unittest.TestCase):
    def config(self, data):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return str(path)

    def test_empty_modules_do_not_register_tools(self):
        env = {
            "HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG": self.config({}),
            "HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG": self.config({}),
            "HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG": self.config({}),
            "HOMELAB_COMMANDER_HOSTS_CONFIG": self.config({}),
            "HOMELAB_COMMANDER_REST_CONFIG": self.config({}),
            "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG": self.config({"destinations": {}}),
            "HOMELAB_COMMANDER_WEBHOOKS_CONFIG": self.config({"inbox": "/tmp/inbox", "routes": {}}),
            "HOMELAB_COMMANDER_DOCKER_SOCKET": "/legacy/socket",
            "HOMELAB_COMMANDER_PROXMOX_CONFIG": "/legacy/config",
            "HOMELAB_COMMANDER_GITEA_URL": "https://legacy.example",
            "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "legacy",
        }
        registry = configured_registry(env)
        self.assertEqual(set(registry), {"commander_info", "commander_error_lookup", "commander_owned_files", "api_catalog", "api_read"})
        self.assertEqual([(provider, resource) for provider, resource, *_ in registry["api_read"].operation_descriptors],
                         [("release-check", "status"), ("release-check", "refresh"), ("diagnosis", "commander")])

    def test_routes_from_the_same_registry_without_new_tool_names(self):
        env = {
            "HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG": self.config({
                "dock1": {"socket": "/one.sock"},
                "dock2": {"socket": "/two.sock", "compose_project": "two"},
            }),
            "HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG": self.config({
                "pve1": {"url": "http://one.example", "credential_ref": "one"},
                "pve2": {"url": "https://two.example", "credential_ref": "two"},
            }),
            "HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG": self.config({
                "git1": {"url": "http://one.example", "credential_ref": "one"},
                "git2": {"url": "https://two.example", "credential_ref": "two",
                         "git_checkouts": {"owner/repo": "/two/checkout"}},
            }),
        }
        registry = configured_registry(env)
        self.assertEqual(registry["compose_list_services"].input_schema["properties"]["target"]["enum"], ["dock2"])
        server = Server(None, "local-operator", registry=registry, audit=StringIO(),
                        local_tools=frozenset(registry),
                        local_writes=frozenset(k for k, v in registry.items() if not v.read_only))
        def req(n, method, params=None):
            return server.handle({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}})
        req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "fixture", "version": "1"}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        def call(n, name, args):
            return req(n, "tools/call", {"name": name, "arguments": args})["result"]

        def query(n, operation, parameters):
            return call(n, "operation_query", {"operation": operation, "parameters": parameters})

        self.assertEqual(registry["proxmox_list_nodes"].input_schema["properties"]["target"]["enum"], ["pve1", "pve2"])
        with patch.object(proxmox_admin, "_api", side_effect=lambda _: [{"node": proxmox._configuration()[0]}]), \
             patch("homelab_commander.docker.Docker.list_containers",
                   lambda client: [{"socket": client.socket_path}]), \
             patch("homelab_commander.gitea.resolve_token", side_effect=lambda ref: "fixture-token-" + ref):
            for name in ("proxmox.proxmox_list_nodes", "docker.docker_list_containers"):
                self.assertTrue(query(2, name, {})["isError"])
                self.assertTrue(query(3, name, {"target": "missing"})["isError"])
            for name, target, wanted in (("proxmox.proxmox_list_nodes", "pve1", "http://one.example"),
                                           ("proxmox.proxmox_list_nodes", "pve2", "https://two.example"),
                                           ("docker.docker_list_containers", "dock2", "/two.sock")):
                response = query(4, name, {"target": target})
                self.assertFalse(response["isError"], response)
                self.assertIn(wanted, response["content"][0]["text"])
        self.assertIsNone(current_target("proxmox"))
        self.assertIsNone(current_target("docker"))
        self.assertIsNone(current_target("gitea"))

        discovered = call(5, "operation_discover", {"module": "gitea", "operation": "gitea.pull_request"})
        entries = json.loads(discovered["content"][0]["text"])["operations"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["targets"], ["git1", "git2"])
        params = entries[0]["parameters"]
        self.assertEqual(params["properties"]["target"]["enum"], ["git1", "git2"])
        self.assertIn("target", params["required"])
        args = {"repository": "owner/repo", "number": 12}
        self.assertTrue(query(6, "gitea.pull_request", args)["isError"])
        from homelab_commander import gitea
        observed = []
        def read_pr(_):
            observed.append(gitea._config())
            return {"number": 12, "state": "open", "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}
        with patch.object(gitea, "_get", side_effect=read_pr) as get, patch.object(
            gitea, "resolve_token", side_effect=lambda ref: "fixture-token-" + ref
        ):
            for target in ("git1", "git2"):
                reply = query(7, "gitea.pull_request", {**args, "target": target})
                self.assertFalse(reply["isError"], reply)
            self.assertEqual(get.call_count, 2)
        self.assertEqual(observed, [("http://one.example/api/v1", "fixture-token-one"),
                                    ("https://two.example/api/v1", "fixture-token-two")])
        self.assertIsNone(current_target("gitea"))


    def test_inventory_id_namespaces_do_not_collapse_multiple_hosts(self):
        env = {"HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG": self.config({
            "a": {"socket": "/one.sock"}, "b": {"socket": "/two.sock"},
        })}
        rows = [{"id": "a" * 64, "names": ["/same"], "state": "running"}]
        with patch.object(infrascan.Docker, "list_containers", return_value=rows):
            result = infrascan.snapshot(env)
        self.assertEqual([source["target"] for source in result["sources"]], ["a", "b"])
        self.assertNotEqual(*[source["items"][0]["id"] for source in result["sources"]])
