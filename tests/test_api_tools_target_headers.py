"""Verify configured REST/MCP headers at the outbound request boundary."""
from contextlib import contextmanager
from email.message import Message
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from homelab_commander import external_mcp, rest_provider
from homelab_commander.server import Server, configured_registry


class Reply(BytesIO):
    def __init__(self, value=None, status=200):
        super().__init__(json.dumps(value).encode() if value is not None else b"")
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"


class Outbound:
    def __init__(self, value="normal-response"):
        self.headers = []
        self.value = value

    def open(self, request, timeout):
        self.headers.append({name.lower(): value for name, value in request.header_items()})
        if request.method == "GET":
            return Reply({"value": self.value})
        payload = json.loads(request.data)
        if payload["method"] == "notifications/initialized":
            return Reply(status=202)
        if payload["method"] == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {}}
        else:
            result = {"tools": [{"name": "description", "inputSchema": {"type": "object"},
                                 "description": self.value}]}
        return Reply({"jsonrpc": "2.0", "id": payload["id"], "result": result})


def _rpc(server, method, params=None, *, notification=False):
    request = {"jsonrpc": "2.0", "method": method}
    if not notification:
        request["id"] = 1
    if params is not None:
        request["params"] = params
    return server.handle(request)


@contextmanager
def _configured(kind, config, outbound):
    module = rest_provider if kind == "rest" else external_mcp
    env_var = "HOMELAB_COMMANDER_REST_CONFIG" if kind == "rest" else external_mcp.CONFIG
    name = "stirling-pdf"
    spec = {"url": "https://pdf.example.invalid/mcp", **config}
    if kind == "rest":
        spec["resources"] = {"status": {"method": "GET", "path": "/status"}}
    def resolve(ref):
        return {"stirling": "fictional-main-secret", "other": "fictional-second-secret"}[ref]
    with TemporaryDirectory() as work:
        path = Path(work) / "targets.json"
        path.write_text(json.dumps({name: spec}))
        registry = configured_registry({env_var: str(path)})
        server = Server(None, "local-operator", registry=registry, audit=StringIO(),
                        local_tools=frozenset(registry),
                        local_writes=frozenset(k for k, tool in registry.items() if not tool.read_only))
        _rpc(server, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "tests", "version": "1"}})
        _rpc(server, "notifications/initialized", notification=True)
        args = ({"operation": f"{name}.status", "parameters": {}} if kind == "rest" else
                {"operation": "external-mcp.list", "parameters": {"target": name}})
        with (patch.object(module, "resolve_token", side_effect=resolve) as resolver,
              patch.object(module, "build_opener", return_value=outbound)):
            yield server, args, resolver


def _query(server, args):
    return _rpc(server, "tools/call", {"name": "operation_query", "arguments": args})["result"]


class ConfiguredHeaderTests(TestCase):
    def test_api_key_default_custom_and_no_ref_on_both_transports(self):
        for kind in ("rest", "mcp"):
            for name in (None, "", "X-Pdf-Key"):
                for credential in (None, "stirling"):
                    with self.subTest(kind=kind, name=name, credential=credential):
                        outbound = Outbound()
                        config = {"auth": "api_key", "headers": {
                            "X-Workspace": "docs", "X-Second": {"credential_ref": "other", "prefix": "Key "},
                        }}
                        if name is not None:
                            config["api_key_header"] = name
                        if credential:
                            config["credential_ref"] = credential
                        with _configured(kind, config, outbound) as (server, args, _):
                            self.assertFalse(_query(server, args)["isError"])
                        self.assertTrue(outbound.headers)
                        for headers in outbound.headers:
                            actual = (name or "X-API-KEY").lower()
                            self.assertEqual(headers.get(actual), "fictional-main-secret" if credential else None)
                            if name:
                                self.assertNotIn("x-api-key", headers)
                            self.assertEqual(headers["x-workspace"], "docs")
                            self.assertEqual(headers["x-second"], "Key fictional-second-secret")
                            self.assertNotIn("authorization", headers)

    def test_bearer_unchanged_and_secondary_secret_not_returned(self):
        for kind, auth in (("rest", "Bearer"), ("mcp", "bearer")):
            outbound = Outbound("fictional-second-secret")
            config = {"auth": auth, "credential_ref": "stirling",
                      "headers": {"X-Second": {"credential_ref": "other"}}}
            with _configured(kind, config, outbound) as (server, args, resolver):
                discovered = _rpc(server, "tools/call", {"name": "operation_discover", "arguments": {}})
                resolver.assert_not_called()
                self.assertNotIn("fictional", json.dumps(discovered))
                result = _query(server, args)
            self.assertTrue(result["isError"])
            self.assertNotIn("fictional", json.dumps(result))
            self.assertTrue(all(h["authorization"] == "Bearer fictional-main-secret" for h in outbound.headers))

    def test_invalid_framing_duplicate_and_generated_collision_never_send(self):
        for kind in ("rest", "mcp"):
            for headers in ({"Transfer-Encoding": "chunked"}, {"X-Name": "a", "x-name": "b"},
                            {"X-API-KEY": "duplicate"}, {"X-Header": "a\r\nb"}):
                outbound = Outbound()
                config = {"auth": "api_key", "credential_ref": "stirling", "headers": headers}
                with self.assertRaises((rest_provider.RestError, ValueError)):
                    with _configured(kind, config, outbound):
                        pass
                self.assertEqual(outbound.headers, [])
