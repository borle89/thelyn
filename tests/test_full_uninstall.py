import json
import os
from pathlib import Path
import tempfile
import unittest
from http.client import HTTPConnection
from urllib.parse import urlencode
import threading

from homelab_commander.full_uninstall import Worker, manifest, inventory, fingerprint, write_json, read_json, setup, refresh
from homelab_commander.web_uninstall import Page


def tr(en, de):
    return en


class DockerFixture:
    def __init__(self):
        self.events = []
        self.agents = {"test-agent": "connected"}
        self.services = {"gateway": "1", "web": "2", "turnback": "3", "outside": "4"}
        self.fail = False

    def resources(self):
        return dict(self.services)

    def roster(self):
        return dict(self.agents)

    def agent_call(self, action, agent, *args):
        self.events.append((action, agent))
        if action == "start":
            return {"status": "pending", "job_id": "job1"}
        if self.fail:
            return {"status": "pending", "reason": "agent_offline"}
        self.agents.pop(agent)
        return {"status": "completed"}

    def remove_services(self, services):
        self.events.append(("services", tuple(services)))
        for service in services:
            self.services.pop(service, None)

    def remove_volume(self, name):
        self.events.append(("volume", name))

    def remove_network(self, name):
        self.events.append(("network", name))
        return not self.services


class UninstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "requests").mkdir()
        install = self.root / "install"
        install.mkdir()
        self.history = install / "history"
        self.history.mkdir()
        self.backup = install / "backup"
        self.backup.mkdir()
        self.config = install / "config"
        self.config.write_text("test")
        self.foreign = install / "foreign"
        self.foreign.write_text("unowned")
        self.install = install
        self.value = {
            "project": "test", "services": {"external": ["outside"], "turnback": ["turnback"], "main": ["gateway", "web"]},
            "gateway_service": "gateway", "roots": [str(install)],
            "files": [{"root": str(install), "path": str(path), "kind": kind}
                      for path, kind in [(self.config, "configuration"), (self.history, "history"), (self.backup, "backup")]],
            "volumes": [{"name": "core", "kind": "data"}, {"name": "history", "kind": "history"}],
            "networks": ["test"]
        }
        self.docker = DockerFixture()
        self.worker = Worker(self.state, self.value, self.docker, lambda _: None)

    def test_order_and_data_retention(self):
        self.assertTrue(self.worker.execute(set(), {"test-agent"}))
        self.assertEqual(self.docker.events, [
            ("start", "test-agent"), ("status", "test-agent"), ("services", ("outside",)),
            ("services", ("gateway", "web")), ("volume", "core"), ("network", "test")])
        self.assertFalse(self.config.exists())
        self.assertTrue(self.history.exists())
        self.assertTrue(self.backup.exists())
        self.assertTrue(self.foreign.exists())
        self.assertEqual(self.docker.services, {"turnback": "3"})
        self.assertEqual(read_json(self.state / "active.json")["phase"], "finished")

    def test_full_selection(self):
        self.assertTrue(self.worker.execute({"turnback", "history", "backup"}, {"test-agent"}))
        self.assertFalse(self.history.exists())
        self.assertFalse(self.backup.exists())
        self.assertTrue(self.foreign.exists())
        self.assertEqual(self.docker.services, {})
        self.assertIn(("volume", "history"), self.docker.events)

    def test_offline_keeps_main_and_retry(self):
        self.docker.fail = True
        self.assertFalse(self.worker.execute(set(), {"test-agent"}))
        self.assertEqual(set(self.docker.services), {"gateway", "web", "turnback", "outside"})
        self.assertEqual(read_json(self.state / "status.json")["status"], "failed")
        self.assertTrue(self.config.exists())
        self.docker.fail = False
        self.assertTrue(self.worker.execute(set(), {"test-agent"}))

    def test_unknown_services_and_agents(self):
        self.docker.services["foreign"] = "5"
        self.assertFalse(self.worker.execute(set(), {"test-agent"}))
        self.assertFalse(self.docker.events)
        self.docker.services.pop("foreign")
        self.docker.agents["new"] = "connected"
        self.assertFalse(self.worker.execute(set(), {"test-agent"}))
        self.assertFalse(self.docker.events)

    def test_manifest_symlink_and_cross_root_rejected(self):
        path = self.install / "link"
        path.symlink_to(self.foreign)
        self.value["files"].append({"root": str(self.install), "path": str(path), "kind": "configuration"})
        with self.assertRaises(ValueError):
            manifest(self.value)

    def test_web_preview_and_confirmation(self):
        write_json(self.state / "inventory.json", inventory(self.value))
        write_json(self.state / "available.json", {"automatic": True})
        write_json(self.state / "status.json", {"status": "ready", "message": "Ready"})
        page = Page(self.state, roster=self.docker.roster)
        rendered = page.render("csrf", tr)
        self.assertIn("Danger zone", rendered)
        self.assertIn("test-agent", rendered)
        confirmation = page.action({"action": "preview", "history": "yes"}, "csrf", tr)
        self.assertIn("Are you sure?", confirmation)
        self.assertIn("Yes, permanently uninstall", confirmation)
        self.assertFalse((self.state / "requests" / "request.json").exists())
        form = {"action": "confirm", "inventory": fingerprint(inventory(self.value)),
                "agents": json.dumps(["test-agent"]), "options": json.dumps(["history"])}
        self.docker.agents["new"] = "connected"
        with self.assertRaises(ValueError):
            page.action(form, "csrf", tr)
        self.docker.agents.pop("new")
        page.action(form, "csrf", tr)
        self.assertEqual(read_json(self.state / "requests" / "request.json")["options"], ["history"])
        with self.assertRaises(FileExistsError):
            page.action(form, "csrf", tr)

    def test_real_operator_ui(self):
        from homelab_commander.web_ui import OperatorAuth, make_server
        write_json(self.state / "inventory.json", inventory(self.value))
        write_json(self.state / "available.json", {"automatic": True})
        write_json(self.state / "status.json", {"status": "ready", "message": "Ready"})
        token = self.root / "operator"
        token.write_text("test-key")
        operator = OperatorAuth(token)
        page = Page(self.state, roster=self.docker.roster)
        route = "/operator/system/uninstall"
        with make_server("127.0.0.1", 0, {"operations": []}, operator=operator, uninstall=page) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def call(method, route, fields=None, authorized=True):
                    headers = {"Authorization": "Bearer test-key"} if authorized else {}
                    if fields is not None:
                        headers["Content-Type"] = "application/x-www-form-urlencoded"
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    try:
                        conn.request(method, route, body=urlencode(fields) if fields else None, headers=headers)
                        response = conn.getresponse()
                        return response.status, response.read().decode()
                    finally:
                        conn.close()
                self.assertEqual(call("GET", route, authorized=False)[0], 401)
                self.assertEqual(call("GET", route)[0], 200)
                self.assertIn('href="/operator/system/uninstall"', call("GET", "/operator/settings")[1])
                self.assertIn('a[href="/operator/system/uninstall"]', call("GET", "/style.css")[1])
                self.assertEqual(call("POST", route, {"action":"preview","csrf":"bad"})[0], 403)
                status, html = call("POST", route, {"action":"preview","csrf":operator.csrf})
                self.assertEqual(status, 200)
                self.assertIn("<dialog open", html)
                self.assertIn("Are you sure?", html)
                self.assertFalse((self.state / "requests" / "request.json").exists())
                form = {"action":"confirm","csrf":operator.csrf,"inventory":fingerprint(inventory(self.value)),
                        "agents":json.dumps(["test-agent"]),"options":json.dumps([])}
                self.assertEqual(call("POST", route, form)[0], 200)
                self.assertEqual(read_json(self.state / "requests" / "request.json")["agents"], ["test-agent"])
            finally:
                server.shutdown()
                thread.join(3)

    def test_owner_setup_and_refresh(self):
        manifest_path = self.root / "manifest.json"
        write_json(manifest_path, self.value)
        state = self.root / "new-state"
        setup(state, manifest_path, os.getuid(), os.getgid(), False)
        self.assertEqual(read_json(state / "status.json")["status"], "ready")
        self.value["services"]["main"].append("extra")
        write_json(manifest_path, self.value)
        refresh(state, manifest_path)
        self.assertIn("extra", read_json(state / "inventory.json")["services"]["main"])
        write_json(state / "requests" / "request.json", {})
        with self.assertRaises(ValueError):
            refresh(state, manifest_path)

    def test_unconfigured_has_no_button(self):
        self.assertIn("No deployment-owner uninstall worker", Page().render("csrf", tr))
        with self.assertRaises(OSError):
            Page().action({"action": "preview"}, "csrf", tr)


if __name__ == "__main__":
    unittest.main()
