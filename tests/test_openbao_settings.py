import base64
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from homelab_commander.credentials import resolve_token
from homelab_commander.openbao_settings import actions
from homelab_commander.secret_mask import mask_payload
from homelab_commander.server import Server
from homelab_commander.audit import DiscardSink
from homelab_commander.policy import parse_policy
from homelab_commander.tools import Tool


class ManagedOpenBao(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.directory = Path(self.work.name)
        self.env = {"HOMELAB_COMMANDER_TARGET_PROFILES_DIR": self.work.name}
        self.act = actions(self.env)

    def test_disabled_default_and_write_only_settings(self):
        self.assertFalse(self.act["status"]()["enabled"])
        self.assertFalse(self.act["store"]("gitea", "fixture-token")["ok"])
        self.assertFalse(self.act["test"]()["ok"])
        view = self.act["save"](enabled=True, address="https://bao.invalid", mount="secret",
                                path="thelyn", token="fixture-bao-token")
        self.assertTrue(view["token_configured"])
        self.assertNotIn("fixture-bao-token", json.dumps(view))
        self.assertEqual((self.directory / "openbao-settings.json").stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.act["save"](enabled=True, address="https://bao.invalid", mount="secret",
                                         path="thelyn")["token_configured"])

    def test_legacy_config_and_optional_certificate_validation(self):
        old = {"enabled": False, "address": "", "mount": "secret", "path": "thelyn", "token": ""}
        path = self.directory / "openbao-settings.json"
        path.write_text(json.dumps(old))
        path.chmod(0o600)
        self.assertEqual(self.act["status"]()["ca_certificate"], "")
        with self.assertRaises(ValueError):
            self.act["save"](enabled=False, address="", mount="secret", path="thelyn",
                             ca_certificate="-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----")
        self.assertEqual(self.act["status"]()["ca_certificate"], "")

    @unittest.skipUnless(__import__("shutil").which("openssl"), "requires openssl")
    def test_real_private_tls_verification_and_rotation(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import ssl
        import subprocess
        import threading
        cert = self.directory / "fixture.crt"
        key = self.directory / "fixture.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=fixture", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        received = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                received.append(self.headers.get("X-Vault-Token"))
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                reply = json.dumps({"data": {data["paths"][0]: ["read", "create", "update"]}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            th = threading.Thread(target=server.serve_forever)
            th.start()
            try:
                fields = dict(enabled=True, address=f"https://127.0.0.1:{server.server_port}",
                              mount="secret", path="thelyn", token="fixture-tls-token")
                self.act["save"](**fields)
                self.assertEqual(self.act["test"]()["reason"], "tls_certificate")
                self.assertFalse(received, "no token sent before HTTPS verification succeeds")
                self.act["save"](**fields, ca_certificate=cert.read_text())
                self.assertTrue(self.act["test"]()["ok"])
                self.assertEqual(received, ["fixture-tls-token"])
                self.assertTrue(actions(self.env)["test"]()["ok"])
                # Unrelated form changes preserve the certificate; no-token save preserves the token.
                self.act["save"](**dict(fields, token=None))
                self.assertEqual(self.act["status"]()["ca_certificate"], cert.read_text().strip())
                self.act["save"](**dict(fields, token=None, address=f"https://localhost:{server.server_port}"),
                                 ca_certificate=cert.read_text())
                self.assertEqual(self.act["test"]()["reason"], "tls_certificate")
                self.assertEqual(len(received), 2)
                self.act["save"](**dict(fields, token=None), ca_certificate="")
                self.assertEqual(self.act["status"]()["ca_certificate"], "")
                self.assertEqual(self.act["test"]()["reason"], "tls_certificate")
                self.assertEqual(len(received), 2)
                # Equivalent to a publicly trusted proxy: certificate is already
                # present in the usual system trust store, with the UI field empty.
                with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                    self.assertTrue(self.act["test"]()["ok"])
                self.assertEqual(len(received), 3)
            finally:
                server.shutdown()
                th.join(3)

    def test_scoped_create_update_capabilities_and_resolve(self):
        self.act["save"](enabled=True, address="https://bao.invalid", mount="secret",
                         path="thelyn", token="fixture-bao-token")
        route = "secret/data/thelyn/gitea"
        state = {}
        def request(config, actual_route, payload=None):
            self.assertEqual(config["token"], "fixture-bao-token")
            if actual_route == "sys/capabilities-self":
                return {"data": {payload["paths"][0]: ["read", "create", "update"]}}
            self.assertEqual(actual_route, route)
            if payload is None:
                if not state:
                    raise HTTPError("https://bao.invalid", 404, "not found", {}, None)
                return {"data": {"data": dict(state["data"]), "metadata": {"version": state["version"]}}}
            self.assertEqual(payload["options"]["cas"], state.get("version", 0))
            state.update(data=payload["data"], version=state.get("version", 0)+1)
            return {}
        with patch("homelab_commander.openbao_settings._request", side_effect=request), patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(self.act["test"]()["ok"])
            self.assertTrue(self.act["store"]("gitea", "synthetic-token-one")["ok"])
            self.assertEqual(resolve_token("gitea"), "synthetic-token-one")
            state["data"]["unrelated"] = "untouched"
            self.assertTrue(self.act["store"]("gitea", "synthetic-token-two")["ok"])
            self.assertEqual(resolve_token("gitea"), "synthetic-token-two")
            self.assertEqual(state["data"]["unrelated"], "untouched")
            self.assertFalse(self.act["store"]("../unscoped", "fixture-token")["ok"])

    def test_failure_messages_never_echo_secrets(self):
        self.act["save"](enabled=True, address="https://bao.invalid", mount="secret",
                         path="thelyn", token="fixture-bao-token")
        with patch("homelab_commander.openbao_settings._request", side_effect=OSError("fixture-bao-token")):
            for outcome in (self.act["test"](), self.act["store"]("gitea", "fixture-bao-token")):
                self.assertFalse(outcome["ok"])
                self.assertNotIn("fixture-bao-token", json.dumps(outcome))


class Masking(unittest.TestCase):
    def test_actual_mcp_dispatch_redacts_known_values(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            token_file = folder / "token"
            token_file.write_text("fixture-secret-α")
            token_file.chmod(0o600)
            mapping = folder / "mapping.json"
            mapping.write_text(json.dumps({"credentials": {"demo": str(token_file)}}))
            mapping.chmod(0o600)
            policy = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info"]}}})
            output = json.dumps({"stdout": "hello fixture-secret-α", "error": ["fixture-secret-α"],
                                 "content_base64": base64.b64encode(b"fixture-secret-\xce\xb1").decode()})
            from homelab_commander.gitea import GiteaError
            calls = []
            def handler(args):
                calls.append(args)
                if len(calls) > 1:
                    raise GiteaError("upstream failure fixture-secret-α")
                return output
            registry = {"commander_info": Tool("commander_info", "fixture", {"type": "object"}, handler)}
            audit_log = io.StringIO()
            server = Server(policy, "alice", registry=registry, audit=audit_log)
            def rpc(method, params=None):
                return server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
            with patch.dict(os.environ, {"HOMELAB_COMMANDER_CREDENTIALS_CONFIG": str(mapping)}, clear=True):
                rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}})
                server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
                reply = rpc("tools/call", {"name": "operation_query", "arguments": {"operation": "core.commander_info", "parameters": {}}})
                failure = rpc("tools/call", {"name": "operation_query", "arguments": {"operation": "core.commander_info", "parameters": {}}})
            self.assertTrue(failure["result"]["isError"])
            self.assertIn("upstream failure", json.dumps(failure))
            self.assertNotIn("fixture-secret", json.dumps(failure))
            self.assertIn("[REDACTED]", json.dumps(failure))
            audit_wire = audit_log.getvalue()
            self.assertNotIn("fixture-secret", audit_wire)
            self.assertIn('"identity":"alice"', audit_wire.replace(" ", ""))
            self.assertIn('"outcome":"error"', audit_wire.replace(" ", ""))
            self.assertIn('"outcome":"ok"', audit_wire.replace(" ", ""))
            wire = json.dumps(reply)
            self.assertNotIn("fixture-secret", wire)
            self.assertNotIn(base64.b64encode(b"fixture-secret-\xce\xb1").decode(), wire)
            self.assertIn("[REDACTED]", wire)
            self.assertIn("hello", wire)

    def test_no_values_leaves_normal_payload_unchanged(self):
        content = {"result": [{"text": '{"ok": true}'}]}
        self.assertIs(mask_payload(content, set()), content)

