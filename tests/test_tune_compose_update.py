"""Exact-service Compose lifecycle fixtures; no real Engine or running containers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from homelab_commander.compose import Compose, PROJECT, SERVICE, ONEOFF
from homelab_commander.compose_update import valid_update
from homelab_commander.docker import DockerError
from homelab_commander.targets import target_context

OLD_ID = "a" * 64
OLD_2 = "b" * 64
OTHER_ID = "c" * 64
NEW_ID = "d" * 64
NEW_2 = "e" * 64
OLD_IMAGE = "sha256:" + "1" * 64
NEW_IMAGE = "sha256:" + "2" * 64
TARGET = "docker.io/library/nginx@sha256:" + "3" * 64
CONFIG_HASH = "4" * 64


class FixtureDocker:
    def __init__(self):
        self.items = {}
        self.add(OLD_ID, "web", "1", OLD_IMAGE)
        self.add(OLD_2, "web", "2", OLD_IMAGE)
        self.add(OTHER_ID, "db", "1", OLD_IMAGE)

    def add(self, identity, service, number, image, *, ref="nginx:stable", mount=None):
        labels = {PROJECT: "lab", SERVICE: service, ONEOFF: "False",
                  "com.docker.compose.container-number": number, "com.docker.compose.config-hash": CONFIG_HASH}
        self.items[identity] = {"Id": identity, "Name": "/" + service + "-" + number,
                                "Config": {"Image": ref, "Labels": labels}, "Image": image,
                                "Mounts": [{"Type": "volume", "Destination": "/data", "Name": mount or service + number,
                                            "Source": "/volumes/" + (mount or service + number), "RW": True}]}

    def _request(self, method, path, expected):
        if method != "GET" or expected != (200,) or not path.startswith("/containers/json?"):
            raise AssertionError((method, path, expected))
        return [{"Id": identity, "State": "running", "Labels": raw["Config"]["Labels"]}
                for identity, raw in self.items.items()]

    def _inspect(self, identity):
        raw = self.items[identity]
        return {"id": identity, "running": True, "state": "running", "health": "healthy"}, raw

    def replace_selected(self, *, change_other=False, change_mount=False):
        del self.items[OLD_ID]
        del self.items[OLD_2]
        self.add(NEW_ID, "web", "1", NEW_IMAGE, ref=TARGET, mount="wrong" if change_mount else None)
        self.add(NEW_2, "web", "2", NEW_IMAGE, ref=TARGET)
        if change_other:
            del self.items[OTHER_ID]
            self.add("f" * 64, "db", "1", OLD_IMAGE)


class ExactComposeUpdateTests(unittest.TestCase):
    def setUp(self):
        self.work = TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.path = Path(self.work.name) / "compose.yaml"
        self.path.write_text("services:\n  web:\n    image: nginx:stable\n  db:\n    image: postgres:17\n")
        self.ctx = target_context("docker", {"socket": "/tmp/fixture-engine.sock",
                                              "compose_file": str(self.path), "compose_project": "lab"})
        self.ctx.__enter__()
        self.addCleanup(self.ctx.__exit__, None, None, None)
        self.docker = FixtureDocker()
        self.compose = Compose(self.docker)
        self.calls = []
        self.failure = False
        self.change_other = self.change_mount = False

        def command(argv, stages, *, capture=False):
            self.calls.append((argv, stages))
            self.assertEqual(argv[:5], ["docker", "--host", "unix:///tmp/fixture-engine.sock", "compose", "--project-name"])
            self.assertEqual(argv[5:8], ["lab", "--file", str(self.path)])
            if stages == ["config", "--format", "json"]:
                self.assertEqual(len(argv), 8)
                return json.dumps({"services": {"web": {}, "db": {}}}).encode()
            self.assertEqual(argv[8], "--file")
            override = json.loads(Path(argv[9]).read_text())
            if stages == ["config", "--hash", "web"]:
                self.assertEqual(override, {"services": {"web": {"image": "nginx:stable"}}})
                return f"web {CONFIG_HASH}\n".encode()
            self.assertEqual(override, {"services": {"web": {"image": TARGET}}})
            self.assertEqual(stages, ["up", "--detach", "--wait", "--wait-timeout", "35",
                                      "--no-deps", "--no-build", "--pull", "never", "--scale", "web=2", "web"])
            if self.failure:
                raise DockerError("fixture failure")
            self.docker.replace_selected(change_other=self.change_other, change_mount=self.change_mount)

        self.compose._run_compose = command

    def args(self, **changes):
        return dict(project="lab", service="web", expected_containers=[OLD_ID, OLD_2],
                    expected_image_id=OLD_IMAGE, reference=TARGET, **changes) if not changes else {
                    **dict(project="lab", service="web", expected_containers=[OLD_ID, OLD_2],
                           expected_image_id=OLD_IMAGE, reference=TARGET), **changes}

    def pull(self, image_id=NEW_IMAGE):
        return patch("homelab_commander.compose_update.pull_image", return_value={"reference": TARGET, "image_id": image_id})

    def test_exact_argv_identity_mounted_data_unrelated_services(self):
        with self.pull() as pull:
            result = self.compose.update_service(**self.args())
            pull.assert_called_once_with(self.docker, TARGET)
        self.assertEqual(result["outcome"], "applied")
        self.assertEqual(result["containers"], [NEW_ID, NEW_2])
        self.assertTrue(result["unrelated_services_unchanged"])
        self.assertTrue(result["mounts_preserved"])
        self.assertIn(OTHER_ID, self.docker.items)
        self.assertEqual(len([s for _, s in self.calls if s[0] == "up"]), 1)

    def test_wrong_project_stale_membership_tag_and_config_drift_no_pull(self):
        for args in (self.args(project="different"), self.args(expected_containers=[OLD_ID]),
                     self.args(reference="nginx:latest"), self.args(expected_image_id=NEW_IMAGE)):
            with self.pull() as pull:
                with self.assertRaises(DockerError):
                    self.compose.update_service(**args)
                pull.assert_not_called()
        self.docker.items[OLD_ID]["Config"]["Labels"]["com.docker.compose.config-hash"] = "0" * 64
        with self.pull() as pull:
            with self.assertRaises(DockerError):
                self.compose.update_service(**self.args())
            pull.assert_not_called()
        self.assertFalse(any(s[0] == "up" for _, s in self.calls))

    def test_failed_command_unconfirmed_no_project_wide_retry(self):
        self.failure = True
        with self.pull():
            result = self.compose.update_service(**self.args())
        self.assertEqual(result["outcome"], "unconfirmed")
        self.assertEqual(result["reason"], "compose_command_unconfirmed")
        self.assertEqual(len([s for _, s in self.calls if s[0] == "up"]), 1)

    def test_pull_failure_never_changes_service(self):
        with patch("homelab_commander.compose_update.pull_image", side_effect=DockerError("pull failure")):
            result = self.compose.update_service(**self.args())
        self.assertEqual(result["outcome"], "not_applied")
        self.assertEqual(result["reason"], "image_pull_unconfirmed")
        self.assertFalse(any(s[0] == "up" for _, s in self.calls))

    def test_readback_detects_unrelated_or_mount_change(self):
        self.change_other = self.change_mount = True
        with self.pull():
            result = self.compose.update_service(**self.args())
        self.assertEqual(result["outcome"], "unconfirmed")
        self.assertFalse(result["unrelated_services_unchanged"])
        self.assertFalse(result["mounts_preserved"])

    def test_same_image_no_restart(self):
        with self.pull(OLD_IMAGE):
            result = self.compose.update_service(**self.args())
        self.assertEqual(result["outcome"], "already_running")
        self.assertFalse(any(s[0] == "up" for _, s in self.calls))

    def test_validator_rejects_duplicate_or_abbreviated_identity(self):
        self.assertTrue(valid_update(self.args()))
        self.assertFalse(valid_update(self.args(expected_containers=[OLD_ID, OLD_ID])))
        self.assertFalse(valid_update(self.args(expected_containers=["aa"])))

    def test_generic_execute_exposed_only_for_local_compose_lifecycle(self):
        from io import StringIO
        from homelab_commander.api_tools import bindings
        from homelab_commander.server import Server, configured_registry
        from homelab_commander.targets import current_target

        path = Path(self.work.name) / "targets.json"
        path.write_text(json.dumps({"local": {"socket": "/tmp/fixture-engine.sock", "compose_project": "lab",
                                               "compose_file": str(self.path)},
                                    "no-file": {"socket": "/tmp/other.sock", "compose_project": "other"}}))
        path.chmod(0o600)
        registry = configured_registry({"HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG": str(path)})
        operation = bindings(registry)[("operation_execute", "compose.compose_update_service")]
        self.assertFalse(operation.read_only)
        self.assertEqual(operation.describe()["targets"], ["local"])
        self.assertFalse(operation.describe()["web_read"])
        server = Server(None, "local-operator", registry=registry, audit=StringIO(),
                        local_tools=frozenset(registry),
                        local_writes=frozenset(name for name, tool in registry.items() if not tool.read_only))
        def req(number, method, params):
            return server.handle({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "fixture", "version": "1"}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def stub(instance, **args):
            self.assertEqual(current_target("docker")["socket"], "/tmp/fixture-engine.sock")
            self.assertEqual(instance.project, "lab")
            self.assertEqual(args, self.args())
            return {"outcome": "fixture-applied"}

        with patch.object(Compose, "update_service", stub):
            result = req(2, "tools/call", {"name": "operation_execute",
                "arguments": {"operation": "compose.compose_update_service", "parameters": {
                    **self.args(), "target": "local"}}})["result"]
            self.assertFalse(result["isError"], result)
            self.assertIn("fixture-applied", result["content"][0]["text"])
            result = req(3, "tools/call", {"name": "operation_execute",
                "arguments": {"operation": "compose.compose_update_service", "parameters": {
                    **self.args(), "target": "no-file"}}})["result"]
            self.assertTrue(result["isError"])

    def test_tune_outcome_webhooks_from_real_compose_lifecycle_results(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from types import SimpleNamespace
        from homelab_commander.platform_webhooks import WebhookOutbox
        from homelab_commander.webhook_tune_compose import observe
        received = []
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
        with ThreadingHTTPServer(("127.0.0.1",0),Receiver) as srv:
            thread=Thread(target=srv.serve_forever,daemon=True)
            thread.start()
            box=WebhookOutbox(Path(self.work.name)/"outbox",config=lambda:{"test":{
                "url":f"http://127.0.0.1:{srv.server_port}/",
                "events":["update.tune.succeeded","update.tune.failed"]}})
            binding=SimpleNamespace(id="compose.compose_update_service",parameters={"properties":{"target":{"enum":["fixture"]}}})
            try:
                with patch("homelab_commander.compose_update.pull_image",side_effect=DockerError("pull failure")):
                    unsuccessful=self.compose.update_service(**self.args())
                observe(box,binding,{},json.dumps(unsuccessful))
                with self.pull():
                    success=self.compose.update_service(**self.args())
                observe(box,binding,{},json.dumps(success))
                observe(box,binding,{},json.dumps(success))
                observe(box,binding,{},json.dumps({**success,"outcome":"unconfirmed"}))
                while box.deliver_one():
                    pass
                self.assertEqual(len(received),2)
                self.assertEqual({e["event_type"] for e in received},{"update.tune.succeeded","update.tune.failed"})
                self.assertTrue(all(e["data"]["target"]=="fixture" and e["data"]["component"]=="compose:lab/web" for e in received))
                self.assertNotIn("docker.io",json.dumps(received))
                self.assertTrue(all(e["data"]["candidate_version"]==TARGET.rsplit("@",1)[1] for e in received))
            finally:
                srv.shutdown()
                thread.join(timeout=3)
