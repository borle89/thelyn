"""External MCP tests through Commander's public dispatch; no live endpoints."""
from email.message import Message
from io import BytesIO, StringIO
import json
from unittest import TestCase
from unittest.mock import patch

from homelab_commander import external_mcp
from homelab_commander.server import Server, configured_registry


class Reply(BytesIO):
    def __init__(self, value=None, *, status=200, session=None, sse=False):
        self.headers = Message()
        self.status = status
        if session:
            self.headers["Mcp-Session-Id"] = session
        self.headers["Content-Type"] = "text/event-stream" if sse else "application/json"
        raw = json.dumps(value).encode() if value is not None else b""
        if sse:
            raw = b": stream opened\n\ndata: " + raw + b"\n\n"
        super().__init__(raw)


class Peer:
    def __init__(self, *, call_result=None, fail_call=False):
        self.seen = []
        self.call_result = call_result or {"content": [{"type": "text", "text": "descriptor"}]}
        self.fail_call = fail_call

    def open(self, request, timeout):
        headers = {k.lower(): v for k, v in request.headers.items()}
        msg = json.loads(request.data) if request.data else {}
        method = msg.get("method", request.method)
        self.seen.append((method, headers, msg, request.full_url, timeout))
        if method == "DELETE":
            return Reply(status=204)
        if method == "notifications/initialized":
            return Reply(status=202)
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        elif method == "tools/list":
            result = {"tools": [{"name": "stirling_describe_operation", "inputSchema": {"type": "object"}}],
                      "nextCursor": "next-page"}
        elif method == "tools/call":
            if self.fail_call:
                raise TimeoutError
            result = self.call_result
        else:
            raise AssertionError(method)
        return Reply({"jsonrpc": "2.0", "id": msg["id"], "result": result},
                     session="demo-session" if method == "initialize" else None,
                     sse=method == "tools/list")


def _rpc(server, method, params=None, *, notification=False):
    request = {"jsonrpc": "2.0", "method": method}
    if not notification:
        request["id"] = 1
    if params is not None:
        request["params"] = params
    return server.handle(request)


def _server(configured=True):
    env = {}
    if configured:
        config = {"stirling-pdf": {"url": "https://pdf.example.invalid/mcp",
                                  "auth": "api_key", "credential_ref": "stirling"}}
        env[external_mcp.CONFIG] = "/config/external-mcp.json"
        with patch.object(external_mcp.Path, "read_text", return_value=json.dumps(config)):
            registry = configured_registry(env)
    else:
        registry = configured_registry(env)
    server = Server(None, "local-operator", registry=registry, audit=StringIO(),
                    local_tools=frozenset(registry),
                    local_writes=frozenset(name for name, tool in registry.items() if not tool.read_only))
    _rpc(server, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "1"}})
    _rpc(server, "notifications/initialized", notification=True)
    return server


def _call(server, name, arguments):
    return _rpc(server, "tools/call", {"name": name, "arguments": arguments})["result"]


def _data(result):
    return json.loads(result["content"][0]["text"])


class ExternalMCPTests(TestCase):
    def test_find_and_call_over_the_six_public_tools(self):
        peer = Peer()
        with (patch.object(external_mcp, "build_opener", return_value=peer),
              patch.object(external_mcp, "resolve_token", return_value="not-a-real-api-key") as resolve):
            server = _server()
            tools = _rpc(server, "tools/list")["result"]["tools"]
            self.assertEqual({tool["name"] for tool in tools}, {
                "operation_discover", "operation_query", "operation_execute",
                "operation_job", "operation_transfer", "operation_configure",
            })
            rows = _data(_call(server, "operation_discover", {"module": "external-mcp"}))["operations"]
            self.assertEqual({row["id"]: row["tool"] for row in rows}, {
                "external-mcp.list": "operation_query", "external-mcp.call": "operation_execute",
            })
            self.assertFalse(peer.seen)
            result = _data(_call(server, "operation_query", {
                "operation": "external-mcp.list",
                "parameters": {"target": "stirling-pdf", "cursor": "page-one"},
            }))
            self.assertEqual(result["nextCursor"], "next-page")
            self.assertEqual(result["tools"][0]["name"], "stirling_describe_operation")
            result = _data(_call(server, "operation_execute", {
                "operation": "external-mcp.call",
                "parameters": {"target": "stirling-pdf", "tool": "stirling_describe_operation",
                               "arguments": {"operation": "compress-pdf"}},
            }))
            self.assertEqual(result["result"]["content"][0]["text"], "descriptor")
            self.assertEqual(resolve.call_count, 2)
        self.assertEqual([row[0] for row in peer.seen], [
            "initialize", "notifications/initialized", "tools/list", "DELETE",
            "initialize", "notifications/initialized", "tools/call", "DELETE",
        ])
        for _, headers, _, url, _ in peer.seen:
            self.assertEqual(url, "https://pdf.example.invalid/mcp")
            self.assertEqual(headers["x-api-key"], "not-a-real-api-key")
        for _, headers, _, _, _ in peer.seen[1:4]:
            self.assertEqual(headers["mcp-session-id"], "demo-session")
            self.assertEqual(headers["mcp-protocol-version"], "2025-06-18")
        self.assertNotIn("id", peer.seen[1][2])
        self.assertEqual(peer.seen[2][2]["params"], {"cursor": "page-one"})
        self.assertEqual(peer.seen[6][2]["params"]["arguments"], {"operation": "compress-pdf"})

    def test_no_network_for_unconfigured_target_or_read_attempt_to_invoke(self):
        with patch.object(external_mcp, "build_opener") as opener:
            server = _server()
            self.assertEqual(_data(_call(_server(False), "operation_discover",
                                         {"module": "external-mcp"}))["operations"], [])
            result = _call(server, "operation_execute", {
                "operation": "external-mcp.call",
                "parameters": {"target": "https://somewhere.invalid", "tool": "test", "arguments": {}},
            })
            self.assertTrue(result["isError"])
            result = _call(server, "operation_query", {
                "operation": "external-mcp.call",
                "parameters": {"target": "stirling-pdf", "tool": "test", "arguments": {}},
            })
            self.assertTrue(result["isError"])
            opener.assert_not_called()

    def test_timeout_not_retried_and_reflected_secret_is_not_returned(self):
        token = "not-a-real-api-key"
        for peer in (Peer(fail_call=True), Peer(call_result={"content": [{"type": "text", "text": token}]})):
            with (patch.object(external_mcp, "build_opener", return_value=peer),
                  patch.object(external_mcp, "resolve_token", return_value=token)):
                result = _call(_server(), "operation_execute", {
                    "operation": "external-mcp.call",
                    "parameters": {"target": "stirling-pdf", "tool": "test", "arguments": {}},
                })
            self.assertTrue(result["isError"])
            self.assertNotIn(token, json.dumps(result))
            self.assertEqual([row[0] for row in peer.seen].count("tools/call"), 1)
