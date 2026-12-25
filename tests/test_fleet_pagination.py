
"""Regression coverage for fleets larger than old fixed cut-offs."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from homelab_commander.agent_overview import AgentOverview
from homelab_commander.host_client import _gateway_pages
from homelab_commander import infrascan
from homelab_commander.release_check import agents_status

class FleetLimits(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ids = [f"agent-{i:04d}" for i in range(330)]
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE agent (agent_id TEXT PRIMARY KEY)")
        self.db.executemany("INSERT INTO agent VALUES (?)", [(i,) for i in self.ids])
        self.sessions = {i: object() for i in self.ids}
        self.calls = []
        self.active = self.peak = 0

    async def request(self, identity, args, *, expected):
        self.assertIs(expected, self.sessions[identity])
        self.calls.append((identity, args["operation"]))
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        return {"status":"ok","version":"v0.2.0","platform":"linux/amd64","protocol":1}

    def gateway(self):
        profiles = SimpleNamespace(
            snapshot=lambda *args,**kw: {"profile": None,"profile_status":"unknown","profile_observed_at":None},
            accept=lambda *args: True)
        return SimpleNamespace(registry=SimpleNamespace(db=self.db, profiles=profiles),
                               sessions=self.sessions, profile_sessions={}, request=self.request)

    async def test_health_overview_pages_reach_every_agent(self):
        view = AgentOverview(self.gateway(), None)
        after = ""
        seen = []
        while True:
            data = await view.snapshot(cursor=after)
            self.assertLessEqual(len(json.dumps({"result": data}).encode())+1, 65536)
            seen.extend(row["agent_id"] for row in data["items"])
            if "next_cursor" not in data:
                break
            self.assertGreater(data["next_cursor"], after)
            after = data["next_cursor"]
        self.assertEqual(seen, self.ids)
        self.assertEqual([x for x,kind in self.calls if kind=="health"],self.ids)
        self.assertLessEqual(self.peak,16)

    async def test_manual_refresh_batches_reach_every_agent(self):
        view = AgentOverview(self.gateway(), None)
        after = ""
        total = 0
        while True:
            page = await view.refresh_profiles(force=True, cursor=after, paged=True)
            total += page["attempted"]
            if "next_cursor" not in page:
                break
            after = page["next_cursor"]
        self.assertEqual(total,len(self.ids))
        self.assertEqual([i for i,kind in self.calls if kind=="host_profile"],self.ids)
        self.assertLessEqual(self.peak,16)

    async def test_profile_inventory_all_pages(self):
        view = AgentOverview(self.gateway(),None)
        ids, cursor = [], ""
        while True:
            page = view.profile_inventory(cursor=cursor)
            ids.extend(r["agent_id"] for r in page["items"])
            self.assertLessEqual(len(json.dumps({"result":page}).encode())+1,65536)
            if "next_cursor" not in page:
                break
            cursor=page["next_cursor"]
        self.assertEqual(ids,self.ids)

class FleetPublicPagination(unittest.TestCase):
    def test_inventory_all_sources_and_continuation(self):
        nodes = [{"node":f"node-{i:04d}"} for i in range(330)]
        env = {"HOMELAB_COMMANDER_PROXMOX_CONFIG":"/configured.json"}
        with patch.object(infrascan.proxmox_admin, "list_nodes", return_value=json.dumps(nodes)), patch.object(infrascan.proxmox,"cluster_guest_rows",return_value=[]):
            result = infrascan.snapshot(env)
            self.assertEqual(len(result["sources"][0]["items"]),256)
            cursor = result["next_cursor"]
            next_result = infrascan.snapshot(env,cursors=cursor)
            self.assertEqual(len(next_result["sources"][0]["items"]),74)
            self.assertNotIn("next_cursor",next_result)
            full = infrascan.collect_inventory(lambda request: infrascan.snapshot(env, **request["parameters"]))
            self.assertEqual(len(full["sources"][0]["items"]),330)
            self.assertEqual(full["sources"][0]["status"],"complete")
            self.assertFalse(full["sources"][0]["truncated"])

    def test_release_roster_exceeds_old_count_and_file_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"agents.json"
            ids = {f"host-{i:04d}-"+"x"*45:f"agent-{i:04d}-"+"y"*45 for i in range(1100)}
            file.write_text(json.dumps(ids))
            self.assertGreater(file.stat().st_size,102400)
            result=agents_status({"HOMELAB_COMMANDER_AGENT_LINKS":str(file),"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET":"/tmp/gateway.sock"}, [],
                                 health=lambda *_:{"version":"v0.2.0","platform":"linux/amd64","protocol":1})
            self.assertEqual(result["status"],"configured")
            self.assertEqual(len(result["items"]),len(ids))

    def test_gateway_pages_preserve_all_agents_and_removals(self):
        reply=[{"agents":[{"agent_id":"a"}],"removed":["b"],"next_cursor":"b"},
               {"agents":[{"agent_id":"c"}],"removed":["d"]}]
        with patch("homelab_commander.host_client._gateway_call",side_effect=reply) as gateway:
            result = _gateway_pages("agent_targets",item_key="agents",extra_list="removed")
        self.assertEqual(result,{"agents":[{"agent_id":"a"},{"agent_id":"c"}],"removed":["b","d"]})
        self.assertEqual(gateway.call_args_list[1].args[1]["cursor"],"b")

class SmallerArtificialLimits(unittest.TestCase):
    def test_gitea_pagination_and_repository_identity(self):
        from homelab_commander import gitea, gitea_boards
        self.assertIn("page=10001",gitea._page(10001))
        self.assertEqual(gitea_boards._listing([{}]*30,10000,"items")["next_page"],10001)
        self.assertEqual(gitea._repo_path("owner/_"+"r"*120),"/repos/owner/_"+"r"*120)
        for repo in ["owner/..","../repo","owner/a/b","owner/repo?x=1"]:
            with self.assertRaises(gitea.GiteaError):
                gitea._repo_path(repo)

    def test_history_incidents_remain_reachable_after_200(self):
        from homelab_commander import history_trace
        rows=[{"name":f"incident-{i:04d}","kind":"alert","state":"closed","source":"source","check_id":str(i),
               "target":"target","start":"start","start_basis":"evidence","end":"end","end_basis":"evidence","seconds":1,
               "repeat_notifications":0} for i in range(450)]
        with patch.object(history_trace,"inventory_coverage",return_value=[]), patch.object(history_trace,"incidents",return_value=(rows,0)):
            middle=history_trace.render_trace(None,page=2)
            last=history_trace.render_trace(None,page=3)
        self.assertIn("incident-0200",middle)
        self.assertIn("incident-0399",middle)
        self.assertNotIn("incident-0400",middle)
        self.assertIn("incident-0449",last)
        self.assertNotIn("page=4",last)

    def test_inventory_changed_between_pages_is_not_complete(self):
        def read(request):
            params = request["parameters"]
            if not params:
                return {"version":1,"sources":[{"source":"docker","status":"partial","truncated":True,"next_cursor":"a","page_revision":"old","items":[{"id":"a"}]}],"next_cursor":{"docker|":"a"}}
            return {"version":1,"sources":[{"source":"docker","status":"complete","truncated":False,"page_revision":"new","items":[{"id":"b"}]}]}
        result = infrascan.collect_inventory(read)
        self.assertEqual(result["sources"][0]["status"],"partial")
        self.assertEqual([x["id"] for x in result["sources"][0]["items"]],["a","b"])

    def test_collect_refresh_follows_all_batches_before_final_inventory(self):
        calls=[]
        def read(request):
            args=request["parameters"]
            calls.append(args)
            if args.get("refresh_profiles"):
                cursor=args.get("refresh_cursor")
                number = {"a":2,"b":3}.get(cursor,1)
                refresh={"status":"completed","attempted":48,"updated":40,"unconfirmed":8,"additional":96 if number==1 else 48 if number==2 else 0}
                next_cursor = "a" if number==1 else "b" if number==2 else None
                if next_cursor:
                    refresh["next_cursor"]=next_cursor
                result={"version":1,"sources":[{"source":"host-agent.profiles","target":"enrolled","status":"complete","truncated":False,"items":[],"refresh":refresh}]}
                if next_cursor:
                    result["next_refresh_cursor"]=next_cursor
                return result
            return {"version":1,"sources":[{"source":"host-agent.profiles","target":"enrolled","status":"complete","truncated":False,"items":[{"id":"fresh"}]}]}
        result=infrascan.collect_inventory(read,refresh=True)
        self.assertEqual([p.get("refresh_cursor") for p in calls],[None,"a","b",None])
        self.assertEqual(result["sources"][0]["refresh"]["attempted"],144)
        self.assertEqual(result["sources"][0]["refresh"]["updated"],120)
        self.assertEqual(result["sources"][0]["items"],[{"id":"fresh"}])
