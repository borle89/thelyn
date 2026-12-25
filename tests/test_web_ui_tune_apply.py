"""HTTP deliberate operation submits a prepared exact receipt only."""
from http.client import HTTPConnection
from pathlib import Path
import re
import json
from uuid import uuid4
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from homelab_commander.compose import Compose
from homelab_commander.tune_apply_jobs import TuneApplyJobs
from homelab_commander.web_ui import OperatorAuth, make_server
from homelab_commander.web_tune_docker import OPERATIONS
from test_tune_apply_jobs import FixturePolicy, fixture_server, wait_result, ID, OLD_IMAGE, DIGEST, PARAMS


class TuneApplyWebTests(unittest.TestCase):
    def test_actual_http_prepare_submit_status_and_no_repeat(self):
        with TemporaryDirectory() as temp:
            token = Path(temp) / "credential"
            token.write_text("test-operator-key")
            operator = OperatorAuth(token)
            central = fixture_server(temp, FixturePolicy())
            jobs = TuneApplyJobs.for_operator_server(Path(temp) / "receipts.sqlite", central)
            self.addCleanup(jobs.close)
            catalog = {"operations": [{"id": op, "module": "docker", "tool": "operation_query",
                                       "web_read": True, "read_only": True} for op in OPERATIONS]}
            def read(request):
                if request["operation"] == "docker.hosts":
                    return {"hosts": [{"target": "engine"}]}
                if request["operation"] == "docker.update_inventory":
                    return {"items": [{"id": ID, "names": ["web"], "state": "running", "project": "lab",
                                       "service": "web", "kind": "compose_service"}]}
                if request["operation"] == "docker.check_container_update":
                    return {"container_id": ID, "project": "lab", "service": "web", "kind": "compose_service",
                            "status": "digest_differs", "reference": "docker.io/library/nginx:stable",
                            "installed_image_id": OLD_IMAGE, "installed_digests": [], "registry_digest": DIGEST}
                self.fail(request)

            calls = []
            started, release = threading.Event(), threading.Event()

            def apply(compose, **args):
                calls.append(args)
                from homelab_commander.web_progress import emit
                emit(phase="download",bytes=42,total=100)
                started.set()
                release.wait(5)
                return {"outcome": "applied", "service": "web", "reference": PARAMS["reference"]}

            with patch.object(Compose, "update_service", apply), \
                 make_server("127.0.0.1", 0, catalog, read=read, operator=operator, tune_apply=jobs) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def call(method, path, authorized=False, fields=None, job=None):
                        headers = {"Authorization": "Bearer test-operator-key"} if authorized else {}
                        if job:
                            headers["X-Thelyn-Operation"]=job
                        if fields:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        try:
                            conn.request(method, path, body=urlencode(fields) if fields else None, headers=headers)
                            response = conn.getresponse()
                            return response.status, response.read().decode(), response.getheader("Location")
                        finally:
                            conn.close()
                    page = "/operator/tune/docker"
                    status, html, _ = call("POST", page + "/check", True,
                                           {"target": "engine", "container_id": ID, "csrf": operator.csrf})
                    self.assertEqual(status, 200)
                    self.assertIn("Apply exact image", html)
                    receipt = re.search(r'name="receipt" value="([a-f0-9]{32})"', html).group(1)
                    self.assertEqual(jobs.status(receipt)["status"], "prepared")
                    self.assertEqual(calls, [])
                    fields = {"csrf": operator.csrf, "receipt": receipt}
                    self.assertEqual(call("POST", page + "/apply", fields=fields)[0], 401)
                    self.assertEqual(call("POST", page + "/apply", True, dict(fields, csrf="bad"))[0], 403)
                    self.assertEqual(call("POST", page + "/apply", True, dict(fields, target="forged"))[0], 400)
                    job=str(uuid4())
                    submitted=[]
                    submit=threading.Thread(target=lambda:submitted.append(call("POST",page+"/apply",True,fields,job=job)))
                    submit.start()
                    self.assertTrue(started.wait(3))
                    location=page+"/receipt?receipt="+receipt
                    self.assertEqual(call("POST", page + "/apply", True, fields)[0], 303)
                    self.assertEqual(call("GET", location)[0], 401)
                    self.assertIn("running", call("GET", location, True)[1])
                    stream=HTTPConnection("127.0.0.1",server.server_port,timeout=4)
                    try:
                        stream.request("GET","/operator/operations/events?job="+job,
                                       headers={"Authorization":"Bearer test-operator-key"})
                        response=stream.getresponse()
                        while True:
                            line=response.readline().decode()
                            if line.startswith("data: "):
                                event=json.loads(line[6:])
                                if event.get("phase")=="download":
                                    self.assertEqual((event["bytes"],event["total"]),(42,100))
                                    break
                        release.set()
                        self.assertIn('"state": "completed"',response.read().decode())
                    finally:
                        release.set()
                        stream.close()
                        submit.join(5)
                    self.assertEqual(submitted[0][0],303)
                    self.assertEqual(submitted[0][2],location)
                    self.assertEqual(wait_result(jobs, receipt)["status"], "applied")
                    self.assertIn("applied", call("GET", location, True)[1])
                    self.assertEqual(call("POST", page + "/apply", True, fields)[0], 303)
                    self.assertEqual(calls, [{key: value for key, value in PARAMS.items() if key != "target"}])
                finally:
                    release.set()
                    server.shutdown()
                    thread.join(3)
