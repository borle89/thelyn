"""Runtime catalogue tests through the existing six MCP tools."""
import io
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from homelab_commander import error_catalog
from homelab_commander.error_catalog_data import ENTRIES
from homelab_commander.rest_provider import _operation
from homelab_commander.server import Server
from homelab_commander.tools import Tool
from homelab_commander.api_tools import api_tools


class ErrorCatalogueTest(unittest.TestCase):
    def make_server(self, registry=None):
        log = io.StringIO()
        server = Server(policy=None, registry=registry, audit=log,
                        **({"local_tools": frozenset(registry)} if registry else {}))
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                       "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "fixture", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return server, log

    def call(self, server, name, args):
        return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": name, "arguments": args}})["result"]

    def query(self, server, arguments):
        return self.call(server, "operation_query",
                         {"operation": "core.commander_error_lookup", "parameters": arguments})

    def test_all_agreed_codes_and_localizations_present(self):
        self.assertEqual(len(ENTRIES), 102)
        self.assertEqual(len({code.split("/")[1] for code in ENTRIES}), 23)
        for code, languages in ENTRIES.items():
            self.assertRegex(code, r"^-t/[A-Z]+/\d{3}$")
            self.assertEqual(set(languages), {"en", "de"})
            for language in languages:
                entry = error_catalog.lookup(code, language)
                self.assertEqual(entry["code"], code)
                self.assertTrue(entry["known"])
                self.assertEqual(entry["catalog_version"], 1)
                self.assertTrue(entry["message"])
                self.assertTrue(entry["guidance"])
        self.assertEqual(error_catalog.lookup("-t/SIG/001", "de")["message"],
                         "Dieses Update enthält keine prüfbare Signatur und wurde nicht aktiviert.")

    def test_discovered_query_and_unknown_fallback_without_echo(self):
        server, _ = self.make_server()
        listing = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]
        self.assertEqual(len(listing["tools"]), 6)
        discovered = self.call(server, "operation_discover", {"operation": "core.commander_error_lookup"})
        self.assertEqual(len(json.loads(discovered["content"][0]["text"])["operations"]), 1)
        for lang in ("en", "de"):
            result = self.query(server, {"code": "-t/API/003", "language": lang})
            self.assertFalse(result["isError"])
            item = json.loads(result["content"][0]["text"])
            self.assertEqual(item["language"], lang)
            self.assertEqual(item["code"], "-t/API/003")
        unknown = self.query(server, {"code": "private-token-placeholder"})
        self.assertNotIn("private-token-placeholder", json.dumps(unknown))
        self.assertEqual(json.loads(unknown["content"][0]["text"])["code"], "-t/CORE/999")
        self.assertFalse(json.loads(unknown["content"][0]["text"])["known"])

    def test_invalid_args_and_unclassified_exception(self):
        server, log = self.make_server()
        malformed = self.query(server, {"code": "x", "language": ["en"]})
        self.assertEqual(malformed["content"][0]["text"], "unexpected arguments")
        self.assertEqual(malformed["structuredContent"]["error"]["code"], "-t/CORE/004")
        self.assertIn("-t/CORE/004", log.getvalue())
        def fail(_):
            raise RuntimeError("private-token-placeholder")
        server, log = self.make_server({"commander_info": Tool("commander_info", "test", {}, fail)})
        result = self.call(server, "operation_query", {"operation": "core.commander_info", "parameters": {}})
        self.assertEqual(result["content"][0]["text"], "tool failed")
        self.assertEqual(result["structuredContent"]["error"]["code"], "-t/CORE/999")
        self.assertNotIn("private-token-placeholder", json.dumps(result) + log.getvalue())

    def test_rest_confirmed_status_mapping_preserves_legacy_text(self):
        mode, action = _operation("https://fixture.invalid", None, None, "status",
                                  {"method": "GET", "path": "/status"}, {}, None)
        registry = {tool.name: tool for tool in api_tools(Tool, {"fixture": {mode: [action]}})}
        server, log = self.make_server(registry)
        for status, expected in ((403, "-t/API/001"), (429, "-t/API/003"), (503, "-t/API/004")):
            exc = HTTPError("https://fixture.invalid/private-token-placeholder", status,
                            "private-token-placeholder", {}, None)
            with patch("homelab_commander.rest_provider.build_opener") as opener:
                opener.return_value.open.side_effect = exc
                result = self.call(server, "operation_query",
                                   {"operation": "fixture.status", "parameters": {}})
            self.assertEqual(result["content"][0]["text"], "REST request failed or response not confirmed")
            self.assertEqual(result["structuredContent"]["error"]["code"], expected)
            self.assertNotIn("private-token-placeholder", json.dumps(result) + log.getvalue())
            self.assertIn(expected, log.getvalue())
        with patch("homelab_commander.rest_provider.build_opener") as opener:
            opener.return_value.open.side_effect = OSError("private-token-placeholder")
            result = self.call(server, "operation_query", {"operation": "fixture.status", "parameters": {}})
        self.assertTrue(result["isError"])
        self.assertNotIn("structuredContent", result)  # ambiguous transport result is not a rejection
