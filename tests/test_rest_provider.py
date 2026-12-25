import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from homelab_commander.api_tools import api_tools
from homelab_commander.rest_provider import RestError, configured_rest_providers
from homelab_commander.tools import Tool


class RestTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "rest.json"
        self.cfg = {"example": {"url": "https://service.example.invalid/api", "credential_ref": "svc",
                                "resources": {"list": {"method": "GET", "path": "/objects", "query": ["q"]},
                                              "create": {"method": "POST", "path": "/objects", "body": True}}}}

    def providers(self):
        self.file.write_text(json.dumps(self.cfg))
        return configured_rest_providers({"HOMELAB_COMMANDER_REST_CONFIG": str(self.file)})

    def test_generic_catalog_read_write_and_no_caller_url(self):
        catalog, read, write = api_tools(Tool, self.providers())
        self.assertIn("create", json.loads(catalog.handler({}))["providers"]["example"]["write"])
        args = {"provider": "example", "resource": "list", "parameters": {"query": {"q": "/x?a=b"}}}
        self.assertTrue(read.validate_arguments(args))
        self.assertFalse(read.validate_arguments({**args, "parameters": {"url": "https://other.invalid"}}))
        self.assertFalse(read.validate_arguments({**args, "parameters": {"query": {"unknown": "x"}}}))
        self.assertFalse(read.validate_arguments({**args, "resource": "create"}))
        with patch("homelab_commander.rest_provider.resolve_token", return_value="fixture-secret"), \
             patch("homelab_commander.rest_provider.build_opener") as opener:
            response = io.BytesIO(b'{"items":[]}')
            response.status = 200
            opener.return_value.open.return_value = response
            self.assertEqual(json.loads(read.handler(args)), {"status": 200, "data": {"items": []}})
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://service.example.invalid/api/objects?q=%2Fx%3Fa%3Db")
            self.assertEqual(req.get_header("Authorization"), "Bearer fixture-secret")
            response = io.BytesIO()
            response.status = 204
            opener.return_value.open.return_value = response
            result = write.handler({"provider": "example", "resource": "create", "parameters": {"body": {"foo": 1}}})
            self.assertEqual(json.loads(result), {"status": 204, "data": None})
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(json.loads(req.data), {"foo": 1})

    def test_unsafe_config_and_no_config(self):
        self.assertEqual(configured_rest_providers({}), {})
        for url in ["file:///tmp/x", "ftp://host", "https://u:pw@host", "https://host/a/../b"]:
            self.cfg["example"]["url"] = url
            with self.assertRaisesRegex(RestError, "^REST provider configuration invalid$"):
                self.providers()

    def test_no_redirect_or_reflected_token(self):
        _, read, _ = api_tools(Tool, self.providers())
        args = {"provider": "example", "resource": "list", "parameters": {}}
        with patch("homelab_commander.rest_provider.resolve_token", return_value="fixture-secret"), \
             patch("homelab_commander.rest_provider.build_opener") as opener:
            response = io.BytesIO(b'{"nested":["fixture-secret"]}')
            response.status = 200
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(RestError, "^REST request failed or response not confirmed$"):
                read.handler(args)
            self.assertIsNone(opener.call_args.args[0].redirect_request(None, None, 302, "", None, "https://other.invalid"))
            opener.return_value.open.side_effect = HTTPError("https://other.invalid", 302, "fixture-secret", {}, None)
            with self.assertRaisesRegex(RestError, "^REST request failed or response not confirmed$"):
                read.handler(args)

    def test_path_slot_builds_only_one_configured_segment(self):
        self.cfg["example"]["resources"]["list"]["path"] = "/objects/{id}"
        _, read, _ = api_tools(Tool, self.providers())
        args = {"provider": "example", "resource": "list", "parameters": {"path": {"id": "space ü"}}}
        self.assertTrue(read.validate_arguments(args))
        with patch("homelab_commander.rest_provider.resolve_token", return_value="fixture-secret"), \
             patch("homelab_commander.rest_provider.build_opener") as opener:
            response = io.BytesIO(b'{}')
            response.status = 200
            opener.return_value.open.return_value = response
            read.handler(args)
            self.assertTrue(opener.return_value.open.call_args.args[0].full_url.endswith("/objects/space%20%C3%BC"))
        for bad in ("..", "../another", "encoded%2fother"):
            args["parameters"]["path"]["id"] = bad
            self.assertFalse(read.validate_arguments(args))

    def test_api_key_auth_uses_stirling_header_and_keeps_secret_out_of_result(self):
        self.cfg["example"]["auth"] = "api_key"
        self.cfg["example"]["url"] = "https://pdf.example.invalid"
        self.cfg["example"]["resources"]["list"]["path"] = "/api/v1/info/uptime"
        _, read, _ = api_tools(Tool, self.providers())
        args = {"provider": "example", "resource": "list", "parameters": {}}
        self.assertTrue(read.validate_arguments(args))
        with patch("homelab_commander.rest_provider.resolve_token", return_value="fixture-secret"), \
             patch("homelab_commander.rest_provider.build_opener") as opener:
            response = io.BytesIO(b'{"uptime":60}')
            response.status = 200
            opener.return_value.open.return_value = response
            self.assertEqual(json.loads(read.handler(args)), {"status": 200, "data": {"uptime": 60}})
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://pdf.example.invalid/api/v1/info/uptime")
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.get_header("X-api-key"), "fixture-secret")
            self.assertIsNone(req.get_header("Authorization"))
            response = io.BytesIO(b'{"echo":"fixture-secret"}')
            response.status = 200
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(RestError, "^REST request failed or response not confirmed$"):
                read.handler(args)
