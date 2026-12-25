import json
from pathlib import Path
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch

from homelab_commander import webhook_out


class WebhookOutputTests(unittest.TestCase):
    def test_delivery_is_one_post_no_redirect_and_never_prints_response_body(self):
        requests = []
        class Server(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                requests.append((self.path, self.headers.get("Authorization"),
                                 json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(307 if self.path == "/redirect" else 202)
                if self.path == "/redirect":
                    self.send_header("Location", "/must-not-follow")
                self.end_headers()
                self.wfile.write(b"remote body")

        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Server) as srv:
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            path = Path(work) / "output.json"
            path.write_text(json.dumps({"destinations": {
                "accepted": {"url": base + "/test", "credential_ref": "fixture"},
                "redirect": {"url": base + "/redirect"},
            }}))
            path.chmod(0o600)
            with patch.dict(os.environ, {webhook_out.ENV: str(path)}), \
                 patch.object(webhook_out, "resolve_token", return_value="synthetic") as token:
                try:
                    self.assertEqual(webhook_out.list_destinations(), {"destinations": ["accepted", "redirect"]})
                    self.assertEqual(webhook_out.send("accepted", {"item": 1}),
                                     {"destination": "accepted", "http_status": 202, "state": "delivered"})
                    token.assert_called_once_with("fixture")
                    with self.assertRaisesRegex(webhook_out.WebhookError, "HTTP 307"):
                        webhook_out.send("redirect", {"item": 2})
                    with self.assertRaisesRegex(webhook_out.WebhookError, "destination"):
                        webhook_out.send("not-configured", {})
                finally:
                    srv.shutdown()
                    t.join(timeout=3)
        self.assertEqual(requests, [("/test", "Bearer synthetic", {"item": 1}),
                                    ("/redirect", None, {"item": 2})])
