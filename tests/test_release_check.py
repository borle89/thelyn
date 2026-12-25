import io
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver
from threading import Thread
from urllib.parse import urlencode
import json
from pathlib import Path
import tempfile
import unittest

from homelab_commander.release_check import ReleaseCheck, agents_status, choose, fetch_releases, installed_commander, normalize_releases, operations, seconds_until_next_check
from homelab_commander.web_ui import OperatorAuth, make_server


def release(tag, *, draft=False, preview=False, assets=()):
    return {"tag_name": tag, "draft": draft, "prerelease": preview, "assets": [{"name": a} for a in assets]}


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        # Use the explicit test catalog instead of the real distribution endpoint.
        from unittest.mock import patch
        source = patch("homelab_commander.release_channels.PUBLIC_RELEASE_REPOSITORY", None)
        source.start()
        self.addCleanup(source.stop)
        self.data = [
            release("host-agent-v0.1.9", assets=["rootine-host-agent-linux-amd64"]),
            release("host-agent-v0.1.10", assets=["rootine-host-agent-linux-arm64"]),
            release("host-agent-v0.2.0-rc.2", assets=["rootine-host-agent-linux-amd64"]),
            release("host-agent-v0.2.0-rc.10", assets=["rootine-host-agent-linux-amd64"]),
            release("v0.5.0"), release("v0.7.0", draft=True), release("unrelated"),
        ]
        self.catalog = normalize_releases(self.data)

    def test_select_independent_versions_and_platforms(self):
        self.assertEqual(choose(self.catalog, "commander", "0.4.0")["latest"]["tag"], "v0.5.0")
        selected = choose(self.catalog, "agent", "v0.1.8", platform="linux-amd64")
        self.assertTrue(selected["newer"])
        self.assertEqual(selected["latest"]["tag"], "host-agent-v0.1.9")
        self.assertFalse(choose(self.catalog, "agent", "v0.1.10", platform="linux-amd64")["newer"])
        self.assertEqual(choose(self.catalog, "agent", "v0.1.8", platform="linux-arm64")["latest"]["tag"],
                         "host-agent-v0.1.10")

    def test_preview_requires_opt_in_and_sorts_semantically(self):
        value = choose(self.catalog, "agent", "v0.2.0-rc.2", preview=True, platform="linux-amd64")
        self.assertEqual(value["latest"]["tag"], "host-agent-v0.2.0-rc.10")
        self.assertTrue(value["newer"])

    def test_installed_commander_uses_actual_versioned_image_reference(self):
        image = "HOMELAB_COMMANDER_RUNNING_IMAGE"
        self.assertEqual(installed_commander({image: "registry.test:3000/rootine/core:v0.5.0-https"}, "0.0.1"), "v0.5.0")
        self.assertIsNone(installed_commander({image: "registry.test/rootine/core:latest"}, "0.0.1"))
        self.assertIsNone(installed_commander({image: "registry.test/rootine/core:v0.5.0@sha256:" + "0" * 64}, "0.0.1"))
        self.assertEqual(installed_commander({}, "0.0.1"), "0.0.1")

    def test_hourly_cache_manual_refresh_and_stale_result(self):
        events = []
        now = [100_000]

        def fetch(source):
            events.append(source)
            if len(events) >= 3:
                raise OSError("offline")
            return self.catalog

        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "check.db"
            checker = ReleaseCheck(path, "https://example.test/releases", fetch=fetch, clock=lambda: now[0])
            self.assertEqual(checker.status()["status"], "unchecked")
            self.assertEqual(checker.refresh()["status"], "fresh")
            now[0] += 1
            self.assertEqual(checker.refresh()["status"], "fresh")
            self.assertEqual(len(events), 1)
            refreshed = checker.refresh(force=True)
            self.assertEqual(seconds_until_next_check(refreshed, now[0] + 3590), 10)
            now[0] += 3600
            self.assertEqual(checker.status()["status"], "stale")
            status = checker.refresh()
            self.assertEqual(status["status"], "stale")
            self.assertEqual(status["releases"], self.catalog)
            self.assertNotEqual(status["last_attempt"], status["last_success"])
            self.assertEqual(len(events), 3)
            other = ReleaseCheck(path, "https://different.test/releases", fetch=fetch, clock=lambda: now[0])
            self.assertEqual(other.status()["status"], "unchecked")

    def test_release_source_reads_metadata_only(self):
        urls = []

        def opener(request, timeout):
            urls.append(request.full_url)
            return io.BytesIO(json.dumps(self.data).encode())

        self.assertEqual(fetch_releases("https://example.test/releases", opener), self.catalog)
        self.assertEqual(urls, ["https://example.test/releases?per_page=100&page=1"])
        with self.assertRaises(ValueError):
            fetch_releases("https://example.test/releases?unexpected=1", opener)

    def test_real_agent_health_socket_per_platform_and_unknown_report(self):
        class Gateway(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                if req["request"] != {"operation": "health"}:
                    raise ValueError("The release checker must only request health")
                platform = {"agent1": "linux/amd64", "agent2": "linux/arm64"}.get(req["agent_id"])
                response = ({"result": {"status": "ok", "protocol": 1, "version": "v0.1.8", "platform": platform}}
                            if platform else {"error": "Agent not connected"})
                self.wfile.write(json.dumps(response).encode() + b"\n")

        with tempfile.TemporaryDirectory() as work:
            path = str(Path(work) / "g.sock")
            links = Path(work) / "links.json"
            links.write_text(json.dumps({"a": "agent1", "b": "agent2", "c": "offline"}))
            try:
                native = socketserver.ThreadingUnixStreamServer(path, Gateway)
            except PermissionError:
                self.skipTest("Unix domain sockets unavailable in this test sandbox")
            with native as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    result = agents_status({"HOMELAB_COMMANDER_AGENT_LINKS": str(links),
                                            "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": path}, self.catalog)
                finally:
                    server.shutdown()
                    thread.join()
        a, b, c = result["items"]
        self.assertEqual(a["latest"]["version"], "v0.1.9")
        self.assertEqual(b["latest"]["version"], "v0.1.10")
        self.assertEqual(c["status"], "unavailable")
        self.assertIsNone(c["newer"])

    def test_agent_rows_compare_the_right_platform_and_keep_unknowns(self):
        def health(path, identity):
            if identity == "offline":
                raise OSError("offline")
            platform = "linux/amd64" if identity == "agent1" else "linux/arm64"
            return {"status": "ok", "protocol": 1, "version": "v0.1.8", "platform": platform}
        with tempfile.TemporaryDirectory() as work:
            links = Path(work) / "links.json"
            links.write_text(json.dumps({"a": "agent1", "b": "agent2", "c": "offline"}))
            result = agents_status({"HOMELAB_COMMANDER_AGENT_LINKS": str(links),
                                    "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/unused.sock"},
                                   self.catalog, health=health)
        a, b, c = result["items"]
        self.assertEqual(a["latest"]["version"], "v0.1.9")
        self.assertEqual(b["latest"]["version"], "v0.1.10")
        self.assertEqual(c["status"], "unavailable")
        self.assertIsNone(c["newer"])

    def test_operator_web_page_refreshes_same_state_without_installing(self):
        releases = self.data
        class Catalog(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                self.server.calls.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(releases).encode())
        servers = []
        def start(server):
            thread = Thread(target=server.serve_forever)
            thread.start()
            servers.append((server, thread))

        with tempfile.TemporaryDirectory() as work:
            token = Path(work) / "token"
            token.write_text("test-operator-key")
            op = OperatorAuth(token)
            try:
                vendor = ThreadingHTTPServer(("127.0.0.1", 0), Catalog)
                vendor.calls = []
                start(vendor)
                env = {"HOMELAB_COMMANDER_RELEASE_CATALOG_URL": f"http://127.0.0.1:{vendor.server_port}/releases",
                       "HOMELAB_COMMANDER_RELEASE_CATALOG_DB": str(Path(work) / "release.db")}
                actions = {row[0]: row[2] for row in operations(env)["read"]}
                web = make_server("127.0.0.1", 0, {"operations": []}, operator=op, release_actions=actions)
                start(web)
                def request(method, path, *, auth=False, form=None):
                    conn = HTTPConnection("127.0.0.1", web.server_port, timeout=3)
                    headers = {"Authorization": "Bearer test-operator-key"} if auth else {}
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                    try:
                        conn.request(method, path, body=urlencode(form) if form else None, headers=headers)
                        response = conn.getresponse()
                        return response.status, response.read().decode()
                    finally:
                        conn.close()
                self.assertEqual(request("GET", "/operator/releases")[0], 401)
                self.assertEqual(request("POST", "/operator/releases/refresh", auth=True, form={"csrf": "wrong"})[0], 403)
                self.assertEqual(vendor.calls, [])
                self.assertEqual(request("POST", "/operator/releases/refresh", auth=True, form={"csrf": op.csrf})[0], 303)
                code, html = request("GET", "/operator/releases", auth=True)
                self.assertEqual(code, 200)
                self.assertIn("v0.5.0", html)
                self.assertIn("v0.1.10", html)
                self.assertEqual(request("GET", "/operator/tune/thelyn")[0], 401)
                self.assertEqual(request("POST", "/operator/tune/thelyn/refresh", auth=True, form={"csrf":"wrong"})[0],403)
                code, tune_html = request("GET", "/operator/tune/thelyn", auth=True)
                self.assertEqual(code,200)
                self.assertIn("Thelyn updates",tune_html)
                self.assertIn("v0.5.0",tune_html)
                self.assertIn("data-local-time",tune_html)
                self.assertEqual(vendor.calls, ["/releases?per_page=100&page=1"])
                separate_mcp = {row[0]: row[2] for row in operations(env)["read"]}
                self.assertEqual(separate_mcp["status"]()["commander"]["latest"]["version"], "v0.5.0")
            finally:
                for server, thread in reversed(servers):
                    server.shutdown()
                    thread.join()
                    server.server_close()


    def test_companion_worker_status_does_not_claim_complete_update(self):
        from homelab_commander.web_tune_releases import render
        core={"status":"healthy","companions":{"webhook-out":{"status":"unconfirmed","reason":"recreate_failed"},
                                               "history":{"status":"updated","image_id":"sha256:"+"a"*64}}}
        page=render(None,"fixture",lambda en,de:en,self_update=core)
        self.assertIn("Core image and health confirmed",page)
        self.assertIn("Outgoing webhook worker: Worker update unconfirmed",page)
        self.assertIn("Worker recreation failed",page)
        self.assertIn("History worker: Running package image confirmed",page)
        self.assertNotIn("All updated",page)
        german=render(None,"fixture",lambda en,de:de,self_update=core)
        self.assertIn("Kern-Image und Zustand bestätigt",german)
        self.assertIn("Dienstupdate unbestätigt",german)
    def test_thelyn_page_reads_actual_core_job_status_separately_from_catalog(self):
        calls=[]
        result={"status":"healthy","companions":{"webhook-out":{"status":"unconfirmed","reason":"running_image_unconfirmed"},
                                                "history":{"status":"updated","image_id":"sha256:"+"a"*64}}}
        def read(params):
            calls.append(params)
            return result
        catalog={"operations":[{"id":"self-update.status","tool":"operation_query","read_only":True,"web_read":True}]}
        with tempfile.TemporaryDirectory() as work:
            token=Path(work)/"token"
            token.write_text("test-operator-key")
            op=OperatorAuth(token)
            ui=make_server("127.0.0.1",0,catalog,read=read,operator=op)
            thread=Thread(target=ui.serve_forever)
            thread.start()
            try:
                def get(auth=False):
                    conn=HTTPConnection("127.0.0.1",ui.server_port,timeout=3)
                    try:
                        conn.request("GET","/operator/tune/thelyn",headers={"Authorization":"Bearer test-operator-key"} if auth else {})
                        response=conn.getresponse()
                        return response.status,response.read().decode()
                    finally: conn.close()
                self.assertEqual(get()[0],401)
                self.assertEqual(calls,[])
                status,page=get(True)
                self.assertEqual(status,200)
                self.assertIn("Core image and health confirmed",page)
                self.assertIn("Running image not confirmed",page)
                self.assertIn("History worker: Running package image confirmed",page)
                self.assertEqual(calls,[{"operation":"self-update.status","parameters":{}}])
            finally:
                ui.shutdown();thread.join();ui.server_close()

    def test_not_configured_not_exposed_and_bad_request_rejected(self):
        self.assertIsNone(operations({}))
        with tempfile.TemporaryDirectory() as work:
            actions = operations({"HOMELAB_COMMANDER_RELEASE_CATALOG_URL": "https://example.test/releases",
                                  "HOMELAB_COMMANDER_RELEASE_CATALOG_DB": str(Path(work) / "check.db")})
            status = actions["read"][0]
            self.assertFalse(status[5]({"platform": []}))
            self.assertFalse(status[5]({"agent_version": "v01.0.0"}))
            self.assertEqual(status[2]()["status"], "unchecked")
            self.assertIsNone(status[2]()["commander"]["newer"])

class ConnectedCatalogTests(unittest.TestCase):
    def test_authenticated_connected_source_lists_both_components_without_download(self):
        from unittest.mock import patch
        from homelab_commander.agent_release_source import connected_release_source
        rows = [release("v0.9.0"), release("v0.10.0", draft=True),
                release("host-agent-v0.1.0", assets=["manifest.json", "SHA256SUMS",
                                                     "rootine-host-agent-linux-amd64"]),
                release("host-agent-v0.2.0", assets=["rootine-host-agent-linux-amd64"])]
        for row in rows:
            for asset in row["assets"]:
                asset["size"] = 1
        env = {"HOMELAB_COMMANDER_GITEA_URL": "https://repository.example.invalid",
               "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "fixture"}
        with patch("homelab_commander.gitea._get", return_value=rows) as get, \
             patch("homelab_commander.agent_release_source._private_release_response") as download:
            source = connected_release_source({"repository": "owner/repo"}, env)
            catalog = source.release_catalog()
            get.assert_called_once_with("/repos/owner/repo/releases?limit=50&page=1")
            download.assert_not_called()
        self.assertEqual([x["tag"] for x in catalog], ["v0.9.0", "host-agent-v0.1.0"])

    def test_gateway_hourly_snapshot_serves_core_and_agent_over_existing_mcp_and_web_reads(self):
        import asyncio
        import os
        import sqlite3
        from types import SimpleNamespace
        from unittest.mock import patch
        from homelab_commander.agent_overview import AgentOverview
        from homelab_commander.api_tools import configured_api_providers

        with sqlite3.connect(":memory:") as db:
            db.executescript("CREATE TABLE agent (agent_id TEXT); INSERT INTO agent VALUES ('offline');")
            gateway = SimpleNamespace(registry=SimpleNamespace(db=db), sessions={})
            now = [1000]
            calls = []
            data = normalize_releases([release("v0.9.0"),
                release("host-agent-v0.1.0", assets=["rootine-host-agent-linux-amd64"]),
                release("host-agent-v0.2.0", assets=["rootine-host-agent-linux-arm64"])])
            def fetch():
                calls.append(1)
                if len(calls) > 1:
                    raise OSError("repo unavailable")
                return data
            async def make_snapshots():
                view = AgentOverview(gateway, fetch, clock=lambda: now[0])
                await view.refresh()
                await view.refresh()
                fresh = await view.snapshot()
                now[0] += 3600
                await view.refresh()
                stale = await view.snapshot()
                return fresh, stale
            fresh, stale = asyncio.run(make_snapshots())
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(fresh["release_candidates"]), 3)
            self.assertEqual(stale["release_candidates"], fresh["release_candidates"])

        class Gateway(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                self.server.calls.append(req)
                if req["request"]["operation"] == "agent_overview_refresh":
                    self.server.snapshot = stale
                self.wfile.write(json.dumps({"result": self.server.snapshot}).encode() + b"\n")

        with tempfile.TemporaryDirectory() as work:
            path = str(Path(work) / "g.sock")
            try:
                native = socketserver.ThreadingUnixStreamServer(path, Gateway)
            except PermissionError:
                self.skipTest("Unix domain sockets unavailable in this test sandbox")
            with native as server:
                server.calls, server.snapshot = [], fresh
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    env = {"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": path,
                           "HOMELAB_COMMANDER_RUNNING_IMAGE": "registry.example/core:v0.8.0-https"}
                    with patch.dict(os.environ, env, clear=True):
                        providers = configured_api_providers(env)
                        mcp = {r[0]: r[2] for r in providers["release-check"]["read"]}
                        web = {r[0]: r[2] for r in operations(env)["read"]}
                        report = mcp["status"](agent_version="v0.0.1", platform="linux-amd64")
                        self.assertTrue(report["commander"]["newer"])
                        self.assertEqual(report["commander"]["latest"]["version"], "v0.9.0")
                        self.assertEqual(report["agent"]["latest"]["version"], "v0.1.0")
                        self.assertIsNone(report["agents"]["items"][0]["newer"])
                        self.assertEqual(web["status"]()["last_success"], report["last_success"])
                        self.assertTrue(all(r["request"]["operation"] == "agent_overview" for r in server.calls))
                        web["refresh"]()
                        report = mcp["status"]()
                        self.assertEqual(report["status"], "stale")
                        self.assertEqual(report["commander"]["latest"]["version"], "v0.9.0")
                        self.assertIsNone(report["commander"]["newer"])
                        self.assertEqual(sum(r["request"]["operation"] == "agent_overview_refresh"
                                             for r in server.calls), 1)
                finally:
                    server.shutdown()
                    thread.join()


if __name__ == "__main__":
    unittest.main()
