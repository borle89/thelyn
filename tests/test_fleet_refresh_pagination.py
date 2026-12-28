import json
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from homelab_commander import infrascan
from homelab_commander.gitea_tools import gitea_api_operations


class FleetRefreshPaginationTests(unittest.TestCase):
    def test_api_integer_validator_accepts_unbounded_page(self):
        validator = next(op[-1] for op in gitea_api_operations()["read"] if op[0] == "releases")
        self.assertTrue(validator({"repository": "owner/repo", "page": 1}))
        self.assertTrue(validator({"repository": "owner/repo", "page": 10001}))
        self.assertFalse(validator({"repository": "owner/repo", "page": 0}))

    def test_evidence_revision_detects_state_change(self):
        rows = [{"node": f"node-{i:04}", "status": "online"} for i in range(257)]
        env = {"HOMELAB_COMMANDER_PROXMOX_CONFIG": "/configured"}
        calls = 0
        def nodes(_):
            nonlocal calls
            calls += 1
            return json.dumps(rows if calls == 1 else [{**r, "status": "offline"} for r in rows])
        with patch.object(infrascan.proxmox_admin, "list_nodes", side_effect=nodes), patch.object(infrascan.proxmox, "cluster_guest_rows", return_value=[]):
            result = infrascan.collect_inventory(lambda req: infrascan.snapshot(env, **req["parameters"]))
        self.assertEqual(result["sources"][0]["status"], "partial")
        self.assertEqual(len(result["sources"][0]["items"]), 257)

    def test_many_sources_fit_transport_and_collect_every_row(self):
        targets = {f"source-{i:03}": {"socket": f"/socket-{i}"} for i in range(70)}
        records = [{"id": f"{i:064x}", "names": ["container-" + "x" * 80], "state": "running"} for i in range(257)]
        env = {infrascan.DOCKER_TARGETS_ENV: "/configured"}
        sizes = []
        def read(request):
            sizes.append(len(json.dumps(request).encode()))
            result = infrascan.snapshot(env, **request["parameters"])
            self.assertLess(len(json.dumps(result).encode()), 4 * 1024 * 1024)
            return result
        with patch.object(infrascan, "read_docker_targets", return_value=targets), patch.object(infrascan, "target_context", return_value=nullcontext()), patch.object(infrascan.Docker, "list_containers", return_value=records):
            result = infrascan.collect_inventory(read)
        self.assertLess(max(sizes), 8192)
        self.assertEqual(len(result["sources"]), 70)
        self.assertTrue(all(len(source["items"]) == 257 for source in result["sources"]))

    def test_failed_refresh_batch_retains_counts_and_cursor(self):
        def read(request):
            params = request["parameters"]
            if not params:
                return {"version": 1, "sources": [{"source": "host-agent.profiles", "target": "enrolled", "status": "complete", "truncated": False, "items": []}]}
            if params.get("refresh_cursor"):
                return {"version": 1, "sources": [{"source": "host-agent.profiles", "status": "unavailable", "items": []}]}
            return {"version": 1, "sources": [{"source": "host-agent.profiles", "refresh": {"status": "completed", "attempted": 48, "updated": 40, "unconfirmed": 8, "additional": 282}, "items": []}], "next_refresh_cursor": "agent-0047"}
        source = infrascan.collect_inventory(read, refresh=True)["sources"][0]
        self.assertEqual(source["refresh"]["status"], "incomplete")
        self.assertEqual(source["refresh"]["updated"], 40)
        self.assertEqual(source["refresh"]["next_cursor"], "agent-0047")
        self.assertEqual(source["status"], "partial")

class GatewayHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_overview_rows_do_not_repeat_health_calls(self):
        import sqlite3
        from types import SimpleNamespace
        from homelab_commander.agent_overview import AgentOverview
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE agent (agent_id TEXT PRIMARY KEY)")
        ids = [f"agent-{i:04}" for i in range(330)]
        db.executemany("INSERT INTO agent VALUES (?)", [(identity,) for identity in ids])
        sessions = {identity: object() for identity in ids}
        calls = []
        async def request(identity, arguments, *, expected):
            calls.append((identity, arguments["operation"]))
            if arguments["operation"] == "package_worker":
                return {"available": True}
            return {"status": "ok", "version": "v0.2.0", "platform": "linux/amd64", "protocol": 1}
        profile = {"disks": [{"name": "disk" + str(i), "description": "x" * 240} for i in range(16)]}
        profiles = SimpleNamespace(snapshot=lambda *args, **kwargs: {"profile": profile, "profile_status": "observed", "profile_observed_at": "now"})
        gateway = SimpleNamespace(registry=SimpleNamespace(db=db, profiles=profiles), sessions=sessions, profile_sessions={}, request=request)
        view = AgentOverview(gateway, None)
        cursor, seen = "", []
        while True:
            page = await view.snapshot(cursor=cursor)
            self.assertLess(len(json.dumps(page).encode()), 65536)
            seen.extend(row["agent_id"] for row in page["items"])
            cursor = page.get("next_cursor")
            if cursor is None:
                break
        self.assertEqual(seen, ids)
        self.assertEqual([identity for identity, op in calls if op == "health"], ids)
        self.assertEqual([identity for identity, op in calls if op == "package_worker"], ids)

class ProgressAndProfileTests(unittest.TestCase):
    def test_progress_accumulates_unique_rows_across_pages(self):
        from homelab_commander.web_progress import observe
        rows = [{"node": f"node-{i:04}"} for i in range(330)]
        env = {"HOMELAB_COMMANDER_PROXMOX_CONFIG": "/configured"}
        events = []
        with patch.object(infrascan.proxmox_admin, "list_nodes", return_value=json.dumps(rows)), patch.object(infrascan.proxmox, "cluster_guest_rows", return_value=[]), observe(events.append):
            infrascan.collect_inventory(lambda request: infrascan.snapshot(env, **request["parameters"]))
        counts = [event["counts"].get("node", 0) for event in events if "counts" in event]
        self.assertEqual(counts, [256, 330])
        self.assertFalse(events[-1]["incomplete"])

    def test_profile_cursor_goes_directly_to_gateway(self):
        env = {"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/configured"}
        reply = {"items": [{"agent_id": "agent-b", "profile_status": "observed"}], "truncated": False}
        with patch("homelab_commander.host_client._gateway_call", return_value=reply) as gateway:
            result = infrascan._agent_profile_source(env, cursor="agent-a")
        gateway.assert_called_once_with("overview", {"operation": "agent_profiles", "cursor": "agent-a"}, environ=env)
        self.assertEqual(result["items"][0]["native_id"], "agent-b")

class RemainingWireBudgetTests(unittest.TestCase):
    def test_single_large_source_has_row_continuation(self):
        env={"HOMELAB_COMMANDER_DOCKER_SOCKET":"/configured.sock"}
        rows=[{"id":f"{i:04d}","native_id":f"{i:04d}","kind":"container","details":"x"*15000} for i in range(256)]
        def page(_source,_reader,*,target=None,cursor=""):
            return {"source":"docker","status":"complete","truncated":False,"items":[row for row in rows if row["id"]>cursor],
                    "page_revision":"same"}
        with patch.object(infrascan,"_source",side_effect=page):
            result=infrascan.snapshot(env)
            self.assertLess(len(json.dumps(result).encode()),4*1024*1024)
            self.assertIn("next_global_cursor",result)
            full=infrascan.collect_inventory(lambda request: infrascan.snapshot(env,**request["parameters"]))
        self.assertEqual(len(full["sources"][0]["items"]),256)
        self.assertEqual(full["sources"][0]["status"],"complete")

    def test_global_refresh_summary_attaches_to_actual_agent_source(self):
        first={"version":1,"sources":[{"source":"installation.host","target":"local","status":"complete","items":[],"truncated":False}],
               "next_global_cursor":"profiles","profile_refresh":{"status":"completed","attempted":2,"updated":2,"unconfirmed":0}}
        next_page={"version":1,"sources":[{"source":"host-agent.profiles","target":"enrolled","status":"complete","items":[],"truncated":False}]}
        from unittest.mock import Mock
        read=Mock(side_effect=[first,next_page])
        result=infrascan.collect_inventory(read,refresh=True)
        self.assertEqual(result["sources"][1]["refresh"]["updated"],2)
