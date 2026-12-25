import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homelab_commander.policy import parse_policy
from homelab_commander.server import Server
from homelab_commander import audit
from homelab_commander.proxmox import ProxmoxError, list_guests
from homelab_commander.tools import REGISTRY


class Response:
    status = 200

    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _limit):
        return self.value


class ProxmoxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.token = root / "token"
        self.token.write_text("user@pam!reader=synthetic-secret\n")
        self.token.chmod(0o600)
        self.config = root / "proxmox.json"
        self.config.write_text(json.dumps({"url": "https://pve.invalid:8006", "credential_ref": "reader"}))
        self.config.chmod(0o600)
        self.mapping = root / "credentials.json"
        self.mapping.write_text(json.dumps({"credentials": {"reader": str(self.token)}}))
        self.mapping.chmod(0o600)
        self.env = patch.dict(os.environ, HOMELAB_COMMANDER_PROXMOX_CONFIG=str(self.config))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.credentials_env = patch.dict(os.environ, HOMELAB_COMMANDER_CREDENTIALS_CONFIG=str(self.mapping))
        self.credentials_env.start()
        self.addCleanup(self.credentials_env.stop)
        self.addCleanup(self.temp.cleanup)

    def test_fixed_read_only_request_filters_synthetic_guest_types(self):
        body = json.dumps({"data": [
            {"type": "qemu", "vmid": 101, "name": "fixture-vm", "node": "n1", "status": "running", "irrelevant": "drop"},
            {"type": "lxc", "vmid": 102, "name": "fixture-ct", "node": "n1", "status": "stopped"},
            {"type": "storage", "vmid": 999, "name": "ignore"},
        ]}).encode()
        class FakeOpener:
            def open(_self, req, *, timeout):
                self.assertEqual(req.full_url, "https://pve.invalid:8006/api2/json/cluster/resources?type=vm")
                self.assertEqual(req.method, "GET")
                self.assertEqual(req.get_header("Authorization"), "PVEAPIToken=user@pam!reader=synthetic-secret")
                self.assertEqual(timeout, 10)
                return Response(body)

        def fake_build_opener(*handlers):
            redirect_handler = handlers[0]
            self.assertIsNone(redirect_handler().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.invalid/"))
            self.assertTrue(handlers[1]._context.check_hostname)
            self.assertTrue(handlers[1]._context.verify_mode)
            return FakeOpener()

        with patch("homelab_commander.proxmox.urllib.request.build_opener", fake_build_opener):
            self.assertEqual(json.loads(list_guests("vm")), [{"vmid": 101, "name": "fixture-vm", "node": "n1", "status": "running"}])
            self.assertEqual(json.loads(list_guests("container")), [{"vmid": 102, "name": "fixture-ct", "node": "n1", "status": "stopped"}])

    def test_token_rotation_keeps_target_and_adapter_reference_unchanged(self):
        from homelab_commander.credentials import resolve_token
        original_target = self.config.read_bytes()
        self.assertEqual(resolve_token("reader"), "user@pam!reader=synthetic-secret")
        self.token.write_text("user@pam!reader=rotated-synthetic-secret\n")
        self.token.chmod(0o600)
        self.assertEqual(self.config.read_bytes(), original_target)
        self.assertEqual(resolve_token("reader"), "user@pam!reader=rotated-synthetic-secret")

    def test_redirect_is_not_followed(self):
        from urllib.error import HTTPError
        class RedirectOpener:
            def open(_self, req, *, timeout):
                self.assertEqual(req.full_url, "https://pve.invalid:8006/api2/json/cluster/resources?type=vm")
                self.assertEqual(req.get_header("Authorization"), "PVEAPIToken=user@pam!reader=synthetic-secret")
                raise HTTPError(req.full_url, 302, "Found", {}, None)
        with patch("homelab_commander.proxmox.urllib.request.build_opener", return_value=RedirectOpener()):
            with self.assertRaises(ProxmoxError):
                list_guests("vm")

    def test_bad_kind_and_unprotected_token_are_rejected(self):
        with self.assertRaises(ProxmoxError):
            list_guests("arbitrary")
        self.token.chmod(0o644)
        with self.assertRaises(ProxmoxError):
            list_guests("vm")

    def test_mcp_tool_uses_registry_policy_and_typed_arguments(self):
        policy = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info", "proxmox_list_guests"]}}})
        server = Server(policy, "alice", audit=audit.DiscardSink())
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertEqual({tool["name"] for tool in listed}, PUBLIC_NAMES)
        bad = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "operation_query", "arguments": {"operation": "proxmox.proxmox_list_guests", "parameters": {"kind": "anything"}}}})["result"]
        self.assertTrue(bad["isError"])
        self.assertIn("commander_info", REGISTRY)

    def test_selected_targets_keep_their_own_ca_and_default(self):
        from homelab_commander.proxmox import configured_proxmox_targets
        targets = {
            "one": {"url": "https://one.invalid:8006", "credential_ref": "reader", "ca_file": "/run/one.pem"},
            "two": {"url": "https://two.invalid:8006", "credential_ref": "reader", "ca_file": "/run/two.pem"},
            "default": {"url": "https://default.invalid:8006", "credential_ref": "reader"},
        }
        self.config.write_text(json.dumps(targets))
        self.assertEqual(configured_proxmox_targets({"HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG": str(self.config)}), targets)
        with patch("homelab_commander.proxmox.ssl.create_default_context") as context:
            from homelab_commander.proxmox import _https_context
            for name in ("one", "two", "default"):
                with patch("homelab_commander.proxmox.current_target", return_value=targets[name]):
                    from homelab_commander.proxmox import _configuration
                    _https_context(_configuration(include_ca=True)[2])
            self.assertEqual([x.kwargs for x in context.call_args_list], [
                {"cafile": "/run/one.pem"}, {"cafile": "/run/two.pem"}, {},
            ])

    def test_invalid_custom_ca_fails_before_network_request(self):
        invalid = Path(self.temp.name) / "invalid-ca.pem"
        invalid.write_text("not a certificate")
        self.config.write_text(json.dumps({
            "url": "https://pve.invalid:8006", "credential_ref": "reader", "ca_file": str(invalid),
        }))
        with patch("homelab_commander.proxmox.urllib.request.build_opener") as opener:
            with self.assertRaisesRegex(ProxmoxError, "CA file unavailable or invalid"):
                list_guests("vm")
            opener.assert_not_called()


# Cross-provider MCP contract. In-memory fixtures only.
import io
import json
import unittest
from unittest.mock import Mock

from homelab_commander.api_tools import api_tools
from homelab_commander.approvals import KNOWN_CLASSES
from homelab_commander.server import Server, configured_registry
from homelab_commander.tools import Tool


PUBLIC_NAMES = {
    "operation_discover", "operation_query", "operation_execute",
    "operation_job", "operation_transfer", "operation_configure",
}
STR = {"type": "string"}


def _schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def _request(id_, method, params=None):
    msg = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        msg["id"] = id_
    if params is not None:
        msg["params"] = params
    return msg


class PublicOperationsTest(unittest.TestCase):
    def _server(self, registry, *, policy=None, approvals=None):
        server = Server(policy, "synthetic-operator", registry=registry, audit=io.StringIO(),
                        approvals=approvals, local_tools=frozenset(registry),
                        local_writes=frozenset(name for name, tool in registry.items()
                                               if not tool.read_only))
        init = server.handle(_request(1, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "contract-test", "version": "1"},
        }))
        self.assertIn("result", init)
        self.assertIsNone(server.handle(_request(None, "notifications/initialized")))
        return server

    def _tool(self, server, name, args):
        response = server.handle(_request(2, "tools/call", {"name": name, "arguments": args}))
        self.assertIn("result", response, response)
        return response["result"]

    def _json(self, result):
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def _list(self, server):
        return server.handle(_request(2, "tools/list"))["result"]["tools"]

    def _discover(self, server, **filters):
        return {item["id"]: item for item in self._json(
            self._tool(server, "operation_discover", filters))["operations"]}

    def _make_fixture(self, *, requires_restart_approval=False):
        self.calls = []
        self.ops = {}

        def effect(id_, args):
            self.calls.append((id_, args.copy()))
            return {"operation": id_, "observed": args, "result": "synthetic"}

        def add_tool(name, id_, properties, *, read_only=True, approval=None):
            self.ops[id_] = (name, _schema(properties))
            registry[name] = Tool(name=name, description="Fixture " + name,
                                  input_schema=_schema(properties), read_only=read_only,
                                  approval_class=approval,
                                  validate_arguments=lambda args: set(args) == set(properties),
                                  handler=lambda args: json.dumps(effect(id_, args)))

        def api_operation(id_, name, properties):
            mode = "write" if name in {"pull_request_create", "prepare"} else "read"
            self.ops[id_] = ("api_" + mode, _schema(properties))
            return (name, "Fixture " + name, lambda **args: effect(id_, args),
                    properties, {}, lambda args: set(args) == set(properties))

        registry = {}
        add_tool("docker_list_containers", "docker.docker_list_containers", {"target": STR})
        add_tool("docker_container_logs", "docker.docker_container_logs",
                 {"target": STR, "container": STR})
        add_tool("docker_pull_image", "docker.docker_pull_image", {"target": STR, "reference": STR}, read_only=False)
        add_tool("docker_restart_container", "docker.docker_restart_container",
                 {"target": STR, "container": STR}, read_only=False,
                 approval=sorted(KNOWN_CLASSES)[0] if requires_restart_approval else None)
        add_tool("proxmox_list_nodes", "proxmox.proxmox_list_nodes", {"target": STR})
        add_tool("proxmox_guest_power", "proxmox.proxmox_guest_power",
                 {"target": STR, "action": STR}, read_only=False)
        providers = {
            "gitea": {
                "read": (api_operation("gitea.pr_checks", "pr_checks", {"repository": STR}),),
                "write": (api_operation("gitea.pull_request_create", "pull_request_create",
                                        {"repository": STR, "title": STR}),),
            },
            "ssh": {
                "read": (api_operation("ssh.test", "test", {"target": STR}),),
                "write": (api_operation("ssh.prepare", "prepare",
                                        {"target": STR, "fingerprint": STR}),),
            },
        }
        registry.update({t.name: t for t in api_tools(Tool, providers)})
        return registry

    def test_catalog_exact_six_and_no_legacy_call_bypass(self):
        registry = self._make_fixture()
        server = self._server(registry)
        listed = self._list(server)
        self.assertEqual(len(listed), 6)
        self.assertEqual({tool["name"] for tool in listed}, PUBLIC_NAMES)
        for old in registry:
            with self.subTest(old=old):
                self.assertTrue(self._tool(server, old, {}).get("isError"))
        self.assertEqual(self.calls, [])

    def test_discovery_replaces_api_catalog_and_lists_schemas_per_module(self):
        registry = self._make_fixture()
        server = self._server(registry)
        listing = self._discover(server)
        self.assertEqual(set(listing), set(self.ops))
        self.assertEqual(set(self._discover(server, module="gitea")),
                         {"gitea.pr_checks", "gitea.pull_request_create"})
        for id_, (_, schema) in self.ops.items():
            with self.subTest(operation=id_):
                item = listing[id_]
                self.assertIn(item["tool"], PUBLIC_NAMES - {"operation_discover"})
                self.assertEqual(set(item["parameters"]["properties"]), set(schema["properties"]))
                self.assertEqual(set(item["parameters"]["required"]), set(schema["required"]))
        self.assertEqual(self.calls, [])

    def test_configured_registry_does_not_invent_unconnected_actions(self):
        self._make_fixture()
        server = self._server(configured_registry({}, legacy=False))
        self.assertEqual({tool["name"] for tool in self._list(server)}, PUBLIC_NAMES)
        self.assertFalse({"docker", "proxmox", "gitea", "ssh"} &
                         {row["module"] for row in self._discover(server).values()})

    def test_operations_reach_original_handler_with_unchanged_parameters(self):
        server = self._server(self._make_fixture())
        listing = self._discover(server)
        for id_, (_, schema) in self.ops.items():
            with self.subTest(operation=id_):
                args = {name: "synthetic-value" for name in schema["required"]}
                self.assertEqual(self._json(self._tool(server, listing[id_]["tool"], {
                    "operation": id_, "parameters": args,
                })), {"operation": id_, "observed": args, "result": "synthetic"})
                self.assertEqual(self.calls[-1], (id_, args))
        for read in ("docker.docker_list_containers", "docker.docker_container_logs",
                     "proxmox.proxmox_list_nodes", "gitea.pr_checks", "ssh.test"):
            self.assertEqual(listing[read]["tool"], "operation_query")
        for id_, route in {
            "docker.docker_restart_container": "operation_execute",
            "docker.docker_pull_image": "operation_transfer",
            "proxmox.proxmox_guest_power": "operation_job",
            "gitea.pull_request_create": "operation_execute",
            "ssh.prepare": "operation_configure",
        }.items():
            self.assertEqual(listing[id_]["tool"], route)

    def test_invalid_operation_cannot_reach_a_handler(self):
        server = self._server(self._make_fixture())
        cases = [
            ("operation_query", {"operation": "docker.docker_restart_container",
                                 "parameters": {"target": "fake", "container": "sample"}}),
            ("operation_query", {"operation": "docker.docker_list_containers", "parameters": []}),
            ("operation_query", {"operation": "docker.docker_list_containers",
                                 "parameters": {"target": "fake", "unknown": "invalid"}}),
            ("operation_query", {"operation": "docker.docker_list_containers",
                                 "parameters": {"target": "fake"}, "identity": "forged"}),
            ("operation_execute", {"operation": "core.arbitrary_shell", "parameters": {}}),
            ("operation_query", {"operation": "api_read", "parameters": {}}),
        ]
        for tool, args in cases:
            with self.subTest(tool=tool, args=args):
                self.assertTrue(self._tool(server, tool, args).get("isError"))
        self.assertEqual(self.calls, [])

    def test_existing_policy_applies_to_original_read_write_actions(self):
        registry = self._make_fixture()
        policy = Mock()
        policy.allows.side_effect = lambda identity, name: name in {
            "api_catalog", "api_read", *PUBLIC_NAMES,
        }
        permitted = self._server(registry, policy=policy)
        query = self._tool(permitted, "operation_query", {
            "operation": "gitea.pr_checks", "parameters": {"repository": "example/demo"},
        })
        self.assertFalse(query.get("isError"), query)
        # Try every plausible route that could be used to circumvent a denial.
        for endpoint in PUBLIC_NAMES - {"operation_discover"}:
            denied = self._tool(permitted, endpoint, {
                "operation": "gitea.pull_request_create",
                "parameters": {"repository": "example/demo", "title": "Synthetic"},
            })
            self.assertTrue(denied.get("isError"), denied)
        self.assertEqual(self.calls, [("gitea.pr_checks", {"repository": "example/demo"})])

    def test_approval_is_checked_against_original_tool_and_original_arguments(self):
        registry = self._make_fixture(requires_restart_approval=True)
        policy = Mock()
        policy.allows.return_value = True
        approvals = Mock()
        approvals.find.return_value = None
        server = self._server(registry, policy=policy, approvals=approvals)
        original = {"target": "fixture-local", "container": "fixture-app"}
        result = self._tool(server, "operation_execute", {
            "operation": "docker.docker_restart_container", "parameters": original,
        })
        self.assertTrue(result.get("isError"), result)
        approvals.find.assert_called_once_with("synthetic-operator", "docker_restart_container",
                                               sorted(KNOWN_CLASSES)[0], original)
        approvals.consume.assert_not_called()
        self.assertEqual(self.calls, [])
