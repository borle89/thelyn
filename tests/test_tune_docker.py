"""Docker Tune exercises real GET requests against an isolated Engine fixture."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import patch

from homelab_commander.docker import Docker
from homelab_commander import tune_docker
from homelab_commander.api_tools import docker_host_api_operations

ID = "a" * 64
IMAGE = "sha256:" + "b" * 64
LOCAL = "sha256:" + "c" * 64
REMOTE = "sha256:" + "d" * 64
LABELS = {"com.docker.compose.project": "lab", "com.docker.compose.service": "web",
          "com.docker.compose.oneoff": "False"}


class DockerTuneTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.remote = REMOTE
        self.reference = "nginx:stable"
        self.registry_status = 200
        self.single_platform = False
        self.old_platform = "amd64"
        self.local = ["nginx@" + LOCAL]
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                test.calls.append((self.command, self.path, self.headers.get("X-Registry-Auth")))
                status = 200
                if self.path == "/containers/json?all=1":
                    body = [{"Id": ID, "Names": ["/lab-web-1"], "State": "running", "Labels": LABELS}]
                elif self.path == "/containers/" + ID + "/json":
                    body = {"Id": ID, "Name": "/lab-web-1", "State": {"Status": "running", "Running": True},
                            "Image": IMAGE, "Config": {"Image": test.reference, "Labels": LABELS}}
                elif self.path == "/images/" + IMAGE + "/json":
                    body = {"Id": IMAGE, "RepoDigests": test.local, "Os":"linux","Architecture":"amd64"}
                elif self.path == "/distribution/docker.io/library/nginx:stable/json":
                    body = {"Descriptor": {"digest": test.remote, "mediaType": (
                        "application/vnd.oci.image.manifest.v1+json" if test.single_platform else "application/vnd.oci.image.index.v1+json")},
                        "Platforms": [{"os":"linux","architecture":"amd64"}]}
                    status = test.registry_status
                elif self.path == "/distribution/docker.io/library/nginx@" + LOCAL + "/json":
                    body = {"Descriptor":{"digest":LOCAL,"mediaType":"application/vnd.oci.image.manifest.v1+json"},
                            "Platforms":[{"os":"linux","architecture":test.old_platform}]}
                else:
                    body, status = {}, 404
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

        class FixtureDocker(Docker):
            def __init__(self):
                self._remote = None

            def connection(self, timeout=5):
                return HTTPConnection("127.0.0.1", test.server.server_port, timeout=timeout)

        self.docker = FixtureDocker()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(3)
        self.server.server_close()

    def test_exact_container_and_registry_digest_evidence(self):
        self.assertEqual(tune_docker.inventory(self.docker)["items"][0]["kind"], "compose_service")
        self.assertEqual(len(self.calls), 1)
        with patch.object(tune_docker, "_registry_header", return_value="fixture-registry-header") as auth:
            report = tune_docker.check_container(self.docker, ID)
            auth.assert_called_once_with("docker.io")
        self.assertEqual(report["status"], "digest_differs")
        self.assertEqual(report["installed_digests"], [LOCAL])
        self.assertEqual(report["registry_digest"], REMOTE)
        self.assertFalse(report["apply_supported"])
        self.assertEqual(report["service"], "web")
        self.assertEqual(self.calls[-1], ("GET", "/distribution/docker.io/library/nginx:stable/json", "fixture-registry-header"))
        self.assertTrue(all(call[0] == "GET" for call in self.calls))

    def test_matching_pinned_missing_digest_and_unavailable(self):
        self.remote = LOCAL
        self.assertEqual(tune_docker.check_container(self.docker, ID)["status"], "same_digest")
        self.local = []
        self.assertEqual(tune_docker.check_container(self.docker, ID)["status"], "local_digest_unknown")
        self.registry_status = 503
        self.assertEqual(tune_docker.check_container(self.docker, ID)["status"], "unavailable")
        self.reference = "nginx@" + LOCAL
        before = len(self.calls)
        self.assertEqual(tune_docker.check_container(self.docker, ID)["status"], "pinned")
        self.assertEqual(len(self.calls), before + 1)

    def test_registered_read_only_operations(self):
        provider = docker_host_api_operations({"HOMELAB_COMMANDER_DOCKER_SOCKET": "/tmp/fixture.sock"})
        self.assertIn("check_container_update", [entry[0] for entry in provider["read"]])
        self.assertIn("update_inventory", [entry[0] for entry in provider["read"]])
        self.assertNotIn("write", provider)

    def test_confirmed_single_platform_candidate_webhook_excludes_index_ambiguity(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from homelab_commander.platform_webhooks import WebhookOutbox
        from homelab_commander.webhook_tune_compose import observe
        received=[]
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self,*_):
                pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
        with TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1",0),Receiver) as srv:
            thread=threading.Thread(target=srv.serve_forever,daemon=True)
            thread.start()
            box=WebhookOutbox(Path(work)/"outbox",config=lambda:{"test":{
                "url":f"http://127.0.0.1:{srv.server_port}/","events":["update.tune.available"]}})
            binding=SimpleNamespace(id="docker.check_container_update",parameters={"properties":{"target":{"enum":["fixture"]}}})
            try:
                ambiguous=tune_docker.check_container(self.docker,ID)
                self.assertNotIn("confirmed_candidate",ambiguous)
                observe(box,binding,{},json.dumps(ambiguous))
                self.assertFalse(box.deliver_one())
                self.single_platform=True
                self.old_platform="arm64"
                wrong=tune_docker.check_container(self.docker,ID)
                self.assertNotIn("confirmed_candidate",wrong)
                observe(box,binding,{},json.dumps(wrong))
                self.assertFalse(box.deliver_one())
                self.old_platform="amd64"
                proven=tune_docker.check_container(self.docker,ID)
                self.assertEqual(proven["confirmed_candidate"],{"old_digest":LOCAL,"candidate_digest":REMOTE,"platform":"linux/amd64"})
                observe(box,binding,{},json.dumps(proven))
                observe(box,binding,{},json.dumps(proven))
                self.assertTrue(box.deliver_one())
                self.assertFalse(box.deliver_one())
                self.assertEqual(received[0]["data"],{"component":"compose:lab/web","target":"fixture",
                    "old_version":LOCAL,"candidate_version":REMOTE,"outcome":"available"})
            finally:
                srv.shutdown()
                thread.join(timeout=3)
