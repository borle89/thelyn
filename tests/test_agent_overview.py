import asyncio
import http.client
import json
import sqlite3
import threading
import unittest
from types import SimpleNamespace
from urllib.parse import urlencode

from homelab_commander.agent_overview import AgentOverview, gateway_catalog_fetch
from unittest.mock import patch
from homelab_commander.web_ui import make_server


def release(version, *, preview=False, platforms=("linux-amd64",)):
    return {"component": "agent", "tag": "host-agent-" + version, "version": version,
            "preview": preview, "platforms": platforms}


class Operator:
    csrf = "fixture-csrf"

    def valid(self, values):
        return values == ["Bearer fixture"]


class OverviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_versions_availability_and_offline_without_alias(self):
        class Gateway:
            def __init__(self):
                self.registry = SimpleNamespace(db=sqlite3.connect(":memory:"))
                self.registry.db.executescript(
                    "CREATE TABLE agent (agent_id TEXT PRIMARY KEY, public_key BLOB NOT NULL);"
                    "INSERT INTO agent VALUES ('agent-fixture-a', X'01'), ('agent-pi', X'02'), ('offline', X'03');"
                )
                self.sessions = {"agent-fixture-a": object(), "agent-pi": object()}

            async def request(self, agent_id, request, *, expected):
                assert self.sessions[agent_id] is expected
                if request == {"operation": "package_worker"}:
                    return {"available": False}
                assert request == {"operation": "health"}
                return {"status": "ok", "protocol": 1, "version": "v0.1.0",
                        "platform": "linux/arm64" if agent_id == "agent-pi" else "linux/amd64"}

        g = Gateway()
        self.addCleanup(g.registry.db.close)
        clock = [1000]
        calls = []

        def fetch():
            calls.append(1)
            if len(calls) > 1:
                raise OSError("repo unavailable")
            return [release("v0.1.1"),
                    release("v0.2.0-rc.2", preview=True, platforms=("linux-amd64", "linux-arm64"))]

        view = AgentOverview(g, fetch, preview=False, clock=lambda: clock[0])
        await view.refresh()
        s = await view.snapshot()
        self.assertEqual(s["items"][0]["installation"], "incomplete")
        self.assertEqual(len(calls), 1)
        self.assertEqual([(i["agent_id"], i["connection"], i["installed"], i["available"], i["newer"])
                          for i in s["items"]], [
            ("agent-fixture-a", "connected", "v0.1.0", "v0.1.1", True),
            ("agent-pi", "connected", "v0.1.0", None, None),
            ("offline", "offline", None, None, None),
        ])
        del g.sessions["agent-fixture-a"]
        s = await view.snapshot()
        self.assertEqual(len(calls), 1)
        self.assertEqual(s["items"][0]["installed"], "v0.1.0")
        self.assertIsNone(s["items"][0]["newer"])
        clock[0] += 3600
        self.assertEqual((await view.snapshot())["release_status"], "stale")
        await view.refresh()
        s = await view.snapshot()
        self.assertEqual(s["release_status"], "unavailable")
        self.assertTrue(all(i["newer"] is None for i in s["items"]))

    async def test_current_equal_version_is_not_an_update(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE agent (agent_id TEXT); INSERT INTO agent VALUES ('already');")

        async def health(*_, **__):
            return {"status": "ok", "protocol": 1, "version": "v0.1.1-rc.2", "platform": "linux/amd64"}

        gateway = SimpleNamespace(registry=SimpleNamespace(db=db), sessions={"already": object()}, request=health)
        view = AgentOverview(gateway, lambda: [release("v0.1.1-rc.2", preview=True)], preview=True)
        await view.refresh()
        self.assertIs((await view.snapshot())["items"][0]["newer"], False)


class CatalogSourceWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from unittest.mock import patch
        source = patch("homelab_commander.release_channels.PUBLIC_RELEASE_REPOSITORY", None)
        source.start()
        self.addCleanup(source.stop)

    async def test_one_shared_connected_source_for_manual_and_hourly_checks(self):
        clock = [1000]
        calls = []
        def fetch():
            calls.append(1)
            return [release("v0.1.0" if len(calls) == 1 else "v0.2.1")]
        source = SimpleNamespace(release_catalog=fetch)
        cache = SimpleNamespace(resolve_ref=source)
        self.assertIs(gateway_catalog_fetch({"HOMELAB_COMMANDER_RELEASE_CATALOG_URL": "https://public.example.invalid/releases"}, cache), fetch)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE agent (agent_id TEXT); INSERT INTO agent VALUES ('fixture');")
        async def health(*_, **__):
            return {"status": "ok", "protocol": 1, "version": "v0.2.0", "platform": "linux/amd64"}
        gateway = SimpleNamespace(registry=SimpleNamespace(db=db), sessions={"fixture": object()}, request=health)
        view = AgentOverview(gateway, gateway_catalog_fetch({}, cache), clock=lambda: clock[0])
        await view.refresh(force=True)
        initial = await view.snapshot()
        self.assertTrue(initial["release_configured"])
        self.assertFalse(initial["items"][0]["newer"])
        self.assertEqual(initial["items"][0]["available"], "v0.1.0")
        await view.refresh()
        self.assertEqual(len(calls), 1)
        clock[0] += 3600
        self.assertEqual((await view.snapshot())["release_status"], "stale")
        await view.refresh()
        later = await view.snapshot()
        self.assertEqual(len(calls), 2)
        self.assertTrue(later["items"][0]["newer"])
        self.assertEqual(later["items"][0]["available"], "v0.2.1")

    async def test_explicit_metadata_only_fallback_has_no_guessed_public_default(self):
        self.assertIsNone(gateway_catalog_fetch({}))
        with patch("homelab_commander.agent_release_source.connected_release_source") as connected:
            connected.return_value.release_catalog.return_value = [release("v0.1.0")]
            env = {"HOMELAB_COMMANDER_AGENT_RELEASE_REPOSITORY": "owner/repo",
                   "HOMELAB_COMMANDER_AGENT_RELEASE_TARGET": "repository-target"}
            fetch = gateway_catalog_fetch(env)
            self.assertEqual(fetch(), [release("v0.1.0")])
            connected.assert_called_once_with({"repository": "owner/repo", "target": "repository-target"}, env)
        with patch("homelab_commander.release_check.fetch_releases", return_value=[]) as public:
            fetch = gateway_catalog_fetch({"HOMELAB_COMMANDER_RELEASE_CATALOG_URL": "https://public.example.invalid/releases"})
            self.assertEqual(fetch(), [])
            public.assert_called_once_with("https://public.example.invalid/releases")


class ProfileRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_and_explicit_recollection_reuse_authenticated_stored_evidence(self):
        from homelab_commander.host_profile import HostProfiles, PROFILE_REFRESH_INTERVAL
        from homelab_commander.host_client import HostClientError

        clock = [1000.0000006]
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE agent (agent_id TEXT PRIMARY KEY); "
                         "INSERT INTO agent VALUES ('new'), ('old');")
        profiles = HostProfiles(db, clock=lambda: clock[0])
        def profile(runtimes):
            return {
                "schema_version": 1, "agent_version": "v0.2.0", "platform": "linux/amd64",
                "os": {"status": "observed", "source": "os-release", "distribution": "debian",
                       "version": "13", "name": "Debian"},
                "cpu": {"status": "observed", "source": "runtime-and-proc-cpuinfo",
                        "logical_cpus": 4, "model": "fixture"},
                "memory": {"status": "observed", "source": "proc-meminfo", "total_bytes": 1000},
                "disks": {"status": "observed", "source": "sysfs-block-and-statfs", "items": [],
                          "root_total_bytes": 10000},
                "network": {"status": "observed", "source": "net-interfaces", "interfaces": []},
                "package_managers": {"status": "observed", "source": "standard-linux-executable-paths",
                                     "detected": ["apt-get"]},
                "runtimes": {"status": "observed" if runtimes else "not_detected",
                             "source": "standard-linux-executable-paths", "detected": runtimes},
            }
        self.assertTrue(profiles.accept("new", profile([])))
        self.assertTrue(profiles.accept("old", profile([])))
        sessions = {"new": object(), "old": object()}
        calls = []
        async def request(identity, arguments, *, expected):
            self.assertIs(expected, sessions[identity])
            self.assertEqual(arguments, {"operation": "host_profile"})
            calls.append(identity)
            if identity == "old":
                raise HostClientError("Installed agent does not support profile refresh")
            return profile(["docker"])
        gateway = SimpleNamespace(registry=SimpleNamespace(db=db, profiles=profiles),
                                  sessions=sessions, profile_sessions=dict(sessions), request=request)
        view = AgentOverview(gateway, None, clock=lambda: clock[0])
        self.assertEqual((await view.refresh_profiles())["attempted"], 0)
        self.assertEqual(calls, [])
        self.assertEqual(view.profile_inventory()["items"][0]["runtimes"], [])
        clock[0] += PROFILE_REFRESH_INTERVAL
        self.assertEqual(view.profile_inventory()["items"][0]["profile_status"], "stale")
        result = await view.refresh_profiles()
        self.assertEqual((result["attempted"], result["updated"], result["unconfirmed"]), (2, 1, 1))
        rows = view.profile_inventory()["items"]
        self.assertEqual(rows[0]["runtimes"], ["docker"])
        self.assertEqual(rows[0]["profile_status"], "observed")
        self.assertEqual(rows[1]["profile_status"], "stale")
        self.assertEqual((await view.refresh_profiles())["attempted"], 0)
        self.assertEqual((await view.refresh_profiles(force=True))["attempted"], 2)
        del sessions["new"]
        self.assertEqual(view.profile_inventory()["items"][0]["profile_status"], "stale")


class WebOverviewTests(unittest.TestCase):
    def setUp(self):
        self.started = []
        self.release_configured = True
        self.release_status = "fresh"
        self.updates_configured = True
        self.rows = [
            {"agent_id": "agent-fixture-a", "connection": "connected", "installed": "v0.1.0",
             "available": "v0.1.1", "newer": True, "update": None, "installation": "complete"},
            {"agent_id": "agent-pi", "connection": "connected", "installed": "v0.1.1",
             "available": "v0.1.1", "newer": False, "update": None, "installation": "complete"},
            {"agent_id": "offline", "connection": "offline", "installed": None,
             "available": None, "newer": None, "update": None},
        ]
        def start(agent_id, version):
            self.started.append((agent_id, version))
            return {"status": "queued"}
        self.server = make_server("127.0.0.1", 0, {"operations": []}, operator=Operator(),
                                  agent_updates=(start, lambda a,b: {}),
                                  agent_overview=lambda: {"release_status": self.release_status, "last_success": None,
                                                          "release_configured": self.release_configured, "updates_configured": self.updates_configured, "items": self.rows})
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, method="GET", data=None, signed=True, path="/operator/host-agents"):
        hc = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        headers = {"Authorization": "Bearer fixture"} if signed else {}
        if data:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            hc.request(method, path, body=urlencode(data) if data else None, headers=headers)
            r = hc.getresponse()
            return r.status, r.read().decode()
        finally:
            hc.close()

    def test_dashboard_combines_agent_updates_and_distinguishes_unknown(self):
        def dashboard():
            code, page = self.request(path="/")
            self.assertEqual(code, 200)
            self.assertNotIn("<strong>Updates</strong>", page)
            return page
        self.assertIn("Updates not checked", dashboard())
        self.rows.pop()
        self.assertIn("1 update available", dashboard())
        self.rows[0]["newer"] = False
        self.assertIn("All up to date", dashboard())
        self.rows.clear()
        self.assertIn("No Host Agents", dashboard())

    def test_one_button_and_no_typing(self):
        self.assertEqual(self.request(signed=False)[0], 401)
        code, page = self.request()
        self.assertEqual(code, 200)
        self.assertIn("agent-fixture-a", page)
        self.assertIn('class="agent-card"', page)
        self.assertIn('class="agent-version-pair"', page)
        self.assertIn("Installed version", page)
        self.assertIn("Latest version", page)
        self.assertIn("Update status", page)
        self.assertNotIn('class="agent-grid"', page)
        self.assertIn("agent-pi", page)
        self.assertIn("Up to date", page)
        self.assertIn("Not checked", page)
        self.assertEqual(page.count('name="version"'), 1)
        self.assertIn('type="hidden" name="version" value="v0.1.1"', page)
        self.assertFalse(self.started)

    def test_equal_version_with_missing_worker_is_incomplete(self):
        self.rows[1]["installation"] = "incomplete"
        page = self.request()[1]
        self.assertIn("Installation incomplete: native package worker unavailable", page)
        self.assertNotIn("Up to date", page)
        self.rows[0]["newer"] = False
        self.rows.pop()
        self.assertNotIn("All up to date", self.request(path="/")[1])

    def test_unconfigured_release_source_does_not_claim_up_to_date(self):
        self.release_configured = False
        self.release_status = "unchecked"
        for row in self.rows:
            row["newer"] = None
            row["available"] = None
        self.assertIn("Release source is not configured.", self.request()[1])
        self.assertIn("Update status: Release source not configured", self.request()[1])
        self.assertNotIn("Up to date", self.request()[1])
        self.assertIn("Update source not configured", self.request(path="/")[1])
        self.release_configured = True
        self.release_status = "unavailable"
        self.assertIn("Release source is unavailable.", self.request()[1])
        self.release_status = "stale"
        self.assertIn("Last release check is stale.", self.request()[1])

    def test_metadata_only_update_does_not_offer_unconfigured_execution(self):
        self.updates_configured = False
        page = self.request()[1]
        self.assertIn("Update status: Update available", page)
        self.assertIn("Update execution source not configured.", page)
        self.assertNotIn('name="version"', page)
        self.assertFalse(self.started)

    def test_click_only_starts_displayed_update_for_that_agent(self):
        data = {"csrf": "fixture-csrf", "agent_id": "agent-pi", "version": "v0.1.1"}
        self.assertIn("no longer available", self.request("POST", data)[1])
        self.assertFalse(self.started)
        data["agent_id"] = "agent-fixture-a"
        self.assertIn("Update queued", self.request("POST", data)[1])
        self.assertEqual(self.started, [("agent-fixture-a", "v0.1.1")])
