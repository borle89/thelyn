"""Existing Web operator gates and shared update operations."""
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.web_ui import OperatorAuth, make_server


class AgentUpdateWebTests(unittest.TestCase):
    def test_operator_explicit_exact_version_and_status(self):
        with TemporaryDirectory() as work:
            token = Path(work) / "credential"
            token.write_text("test-operator-key")
            calls = []
            job = "a" * 32

            def start(agent_id, version):
                calls.append(("start", agent_id, version))
                return {"status": "queued", "job_id": job}

            def status(agent_id, job_id):
                calls.append(("status", agent_id, job_id))
                return {"status": "awaiting_reconnect"}

            operator = OperatorAuth(token)
            path = "/operator/host-agents/update"
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                             agent_updates=(start, status)) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def call(method, *, authorized=False, fields=None):
                        headers = {"Authorization": "Bearer test-operator-key"} if authorized else {}
                        if fields is not None:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        try:
                            conn.request(method, path, body=urlencode(fields) if fields else None, headers=headers)
                            response = conn.getresponse()
                            return response.status, response.read().decode()
                        finally:
                            conn.close()

                    fields = {"csrf": operator.csrf, "agent_id": "lab-agent", "version": "v1.1.0"}
                    self.assertEqual(call("GET")[0], 401)
                    self.assertEqual(call("POST", fields=fields)[0], 401)
                    self.assertEqual(call("GET", authorized=True)[0], 200)
                    self.assertEqual(call("POST", authorized=True, fields=dict(fields, csrf="bad"))[0], 403)
                    self.assertEqual(call("POST", authorized=True, fields=dict(fields, version="latest"))[0], 400)
                    self.assertEqual(call("POST", authorized=True, fields=dict(fields, agent_id="a,b"))[0], 400)
                    self.assertEqual(calls, [])
                    self.assertIn(job, call("POST", authorized=True, fields=fields)[1])
                    self.assertIn("awaiting_reconnect", call("POST", authorized=True, fields={
                        "csrf": operator.csrf, "agent_id": "lab-agent", "job_id": job,
                    })[1])
                    self.assertEqual(calls, [("start", "lab-agent", "v1.1.0"), ("status", "lab-agent", job)])
                finally:
                    server.shutdown()
                    thread.join(3)
