import json
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from homelab_commander.api_tools import api_tools
from homelab_commander.monitoring_events import monitoring_operations
from homelab_commander.server import Server
from homelab_commander.tools import Tool
from homelab_commander.webhooks import CONFIG, Inbox


class MonitoringTest(unittest.TestCase):
    def test_public_query_adapters_and_grouping(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            box = Inbox(folder / "events.sqlite")
            box.initialize()
            cfg = folder / "webhook.json"
            cfg.write_text(json.dumps({"inbox": str(box.path), "routes": {"kuma": {}, "grafana": {}, "other": {}}}))
            cfg.chmod(0o600)
            def send(route, data):
                box.append(route, None, json.dumps(data).encode())
            graph = {"fingerprint": "cpu-a", "startsAt": "2026-01-02T10:00:00Z",
                     "labels": {"alertname": "High CPU"}, "annotations": {"summary": "private-value"}}
            send("grafana", {"orgId": 2, "alerts": [dict(graph, status="firing"), dict(graph, fingerprint="cpu-b", status="firing")]})
            send("grafana", {"orgId": 2, "alerts": [dict(graph, status="firing")]})
            send("grafana", {"orgId": 2, "alerts": [dict(graph, status="resolved", endsAt="2026-01-02T10:05:00Z")]})
            for status in (0, 1):
                send("kuma", {"monitor": {"id": 34, "name": "Secondary DNS", "password": "private-value"},
                              "heartbeat": {"status": status, "msg": "timeout"}})
            send("other", {"version":1,"check_id":"service-1","name":"API","state":"down","secret":"private-value"})
            registry = {t.name: t for t in api_tools(Tool, {"monitoring": monitoring_operations()})}
            s = Server(None, "local-operator", registry=registry, audit=StringIO(), local_tools=frozenset(registry))
            s.handle({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}})
            s.handle({"jsonrpc":"2.0","method":"notifications/initialized"})
            def query(operation, route, kind, **additional):
                response = s.handle({"jsonrpc":"2.0","id":2,"method":"tools/call","params":{
                    "name":"operation_query","arguments":{"operation":"monitoring."+operation,
                    "parameters":{"route":route,"source_format":kind,**additional}}}})
                self.assertFalse(response["result"]["isError"], response)
                value = response["result"]["content"][0]["text"]
                self.assertNotIn("private-value", value)
                return json.loads(value)
            with patch.dict(os.environ,{CONFIG:str(cfg)}):
                data = query("incidents","grafana","grafana")["incidents"]
                self.assertEqual([(i["kind"],i["state"]) for i in data],[("alert","closed"),("alert","open-at-page-end")])
                self.assertEqual(data[0]["seconds"], 300)
                self.assertEqual(data[0]["repeat_notifications"], 1)
                self.assertEqual(query("events","kuma","kuma",state="down")["events"][0]["reason"],"timeout")
                self.assertEqual(query("incidents","kuma","kuma")["incidents"][0]["state"],"closed")
                self.assertEqual(query("events","other","generic")["events"][0]["check_id"],"service-1")

class ProviderTemplatesTest(unittest.TestCase):
    def setUp(self):
        self.work = TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        folder = Path(self.work.name)
        self.inbox = Inbox(folder / "inbox.sqlite")
        self.inbox.initialize()
        self.config = folder / "webhook.json"
        self.routes = {kind: {"monitoring": {"source_format": kind}} for kind in
                       ("alertmanager", "zabbix", "github", "gitea", "backup", "diun", "generic")}
        self.routes["home-assistant"] = {"monitoring": {
            "source_format": "generic", "mapping": {
                "fields": {"check_id": "event.id", "state": "event.status", "target": "event.entity",
                           "observed_at": "time", "event_identity": "event.seq"},
                "states": {"false": "down", "true": "up", "1": "info"}}}}
        self.routes["n8n"] = {"monitoring": {
            "source_format": "generic", "mapping": {
                "fields": {"check_id": "id", "state": "outcome", "reference": "task"},
                "states": {"success": "backup-completed", "error": "backup-failed"}}}}
        self.config.write_text(json.dumps({"inbox": str(self.inbox.path), "routes": self.routes}))
        self.config.chmod(0o600)
        self.env = patch.dict(os.environ, {CONFIG: str(self.config)})
        self.env.start()
        self.addCleanup(self.env.stop)
        registry = {t.name: t for t in api_tools(Tool, {"monitoring": monitoring_operations()})}
        self.server = Server(None, "local-operator", registry=registry, audit=StringIO(),
                             local_tools=frozenset(registry))
        self.server.handle({"jsonrpc":"2.0","id":1,"method":"initialize","params":{
            "protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}})
        self.server.handle({"jsonrpc":"2.0","method":"notifications/initialized"})

    def send(self, route, body):
        self.inbox.append(route, None, json.dumps(body).encode())

    def result(self, route, operation="events", **params):
        return self.server.handle({"jsonrpc":"2.0","id":2,"method":"tools/call","params":{
            "name":"operation_query","arguments":{"operation":"monitoring."+operation,
            "parameters":{"route":route,**params}}}})["result"]

    def query(self, route, operation="events", **params):
        response = self.result(route, operation, **params)
        self.assertFalse(response["isError"], response)
        value = response["content"][0]["text"]
        self.assertNotIn("private-value", value)
        return json.loads(value)

    def test_alertmanager_per_alert_state_identity_and_invalid_items(self):
        a = {"fingerprint":"alert-a", "startsAt":"2026-01-02T10:00:00Z",
             "labels":{"instance":"server-a:9100","alertname":"Disk pressure","severity":"warning"},
             "annotations":{"summary":"private-value"}}
        b = {"fingerprint":"alert-b","startsAt":"2026-01-02T10:01:00Z",
             "labels":{"instance":"server-b","alertname":"High CPU"}}
        self.send("alertmanager", {"status":"firing","alerts":[dict(a,status="firing")]})
        self.send("alertmanager", {"status":"firing","truncatedAlerts":3,"alerts":[
            dict(a,status="resolved",endsAt="2026-01-02T10:05:00Z"),dict(b,status="firing"),
            {"fingerprint":"bad","status":"DOWN"}]})
        page = self.query("alertmanager")
        first, recovery, second = page["events"]
        self.assertEqual([x["state"] for x in page["events"]], ["firing","resolved","firing"])
        self.assertEqual(first["event_identity"], recovery["event_identity"])
        self.assertNotEqual(first["event_identity"], second["event_identity"])
        self.assertEqual(recovery["observed_at"], "2026-01-02T10:05:00+00:00")
        self.assertEqual(first["target"], "server-a:9100")
        self.assertEqual(first["severity"], "warning")
        self.assertEqual(page["truncated_alerts"], 3)
        self.assertEqual(page["unrecognized_items"], 1)
        self.assertEqual(len(self.query("alertmanager", state="resolved")["events"]), 1)
        summary = self.query("alertmanager", "incidents")["incidents"]
        self.assertEqual([(i["kind"], i["state"]) for i in summary],
                         [("alert","closed"),("alert","open-at-page-end")])
        self.assertEqual(summary[0]["seconds"], 300)

    def test_zabbix_trigger_template_recovery_not_host_availability(self):
        body = {"event_source":"0","event_id":"501","event_value":"1","host":"server-a",
                "name":"Disk pressure","severity":"4","observed_at":"2026-01-02T10:00:00Z"}
        self.send("zabbix", body)
        self.send("zabbix", dict(body,event_value="0",recovery_id="502",observed_at="2026-01-02T10:05:00Z"))
        self.send("zabbix", dict(body,event_source="1"))
        page = self.query("zabbix")
        a,b = page["events"]
        self.assertEqual([a["state"],b["state"]], ["firing","resolved"])
        self.assertEqual(a["check_id"],b["check_id"])
        self.assertEqual(b["reference"],"502")
        self.assertEqual(a["severity"],"high")
        self.assertEqual(page["unrecognized_receipts"],1)
        self.assertEqual(self.query("zabbix","incidents")["incidents"][0]["state"],"closed")

    def test_github_gitea_publication_terminal_build_and_non_incidents(self):
        repo = {"id":17,"full_name":"team/project","description":"private-value"}
        for route in ("github","gitea"):
            release = {"id":48,"tag_name":"v1.2.0","draft":False,"published_at":"2026-01-02T10:00:00Z"}
            self.send(route, {"action":"published","repository":repo,"release":release})
            self.send(route, {"action":"edited","repository":repo,"release":release})
            self.send(route, {"action":"published","repository":repo,"release":dict(release,draft=True)})
            run = {"id":72,"run_attempt":1,"name":"CI","conclusion":"success","updated_at":"2026-01-02T10:01:00Z"}
            self.send(route, {"action":"completed","repository":repo,"workflow_run":run})
            self.send(route, {"action":"completed","repository":repo,"workflow_run":dict(run,conclusion="failure",run_attempt=2)})
            self.send(route, {"action":"completed","repository":repo,"workflow_run":dict(run,conclusion="cancelled")})
            self.send(route, {"repository":repo,"id":12,"sha":"abc123","context":"ci/build","state":"failure"})
            page = self.query(route)
            self.assertEqual([x["state"] for x in page["events"]],
                             ["release-published","build-succeeded","build-failed","build-failed"])
            self.assertEqual(page["unrecognized_receipts"],3)
            self.assertTrue(all(x["target"]=="team/project" and x["source"]==route for x in page["events"]))
            self.assertEqual(page["events"][0]["reference"],"v1.2.0")
            self.assertEqual(page["events"][0]["release_id"],"48")
            self.assertEqual(page["events"][0]["repository_id"],"17")
            self.assertEqual(page["events"][1]["reference"],"72")
            self.assertEqual(page["events"][1]["run_id"],"72")
            self.assertNotEqual(page["events"][1]["event_identity"],page["events"][2]["event_identity"])
            self.assertEqual(self.query(route,"incidents")["incidents"], [])

    def test_backup_and_optional_diun_info_never_incidents(self):
        self.send("backup", {"version":1,"backup_id":"backup-1","target":"server-a","status":"completed"})
        self.send("backup", {"version":1,"backup_id":"backup-2","target":"server-a","status":"failed",
                             "observed_at":"2026-01-02T10:00:00Z"})
        self.send("backup", {"version":1,"backup_id":"backup-3","target":"server-a","status":"pending"})
        b = self.query("backup")
        self.assertEqual([x["state"] for x in b["events"]], ["backup-completed","backup-failed"])
        self.assertEqual(b["events"][0]["observed_at_basis"],"receipt")
        self.assertEqual(b["events"][1]["observed_at_basis"],"source")
        self.assertEqual(b["unrecognized_receipts"],1)
        digest = "sha256:" + "0"*64
        body = {"hostname":"server-a","status":"new","image":"docker.io/team/app:latest","digest":digest,
                "platform":"linux/amd64","created":"2020-03-26T12:23:56Z",
                "metadata":{"ctn_command":"private-value"}}
        self.send("diun",body)
        self.send("diun",body)
        self.send("diun",dict(body,status="unknown"))
        a,b = self.query("diun")["events"]
        self.assertEqual(a["state"],"image-available")
        self.assertEqual(a["image"],body["image"])
        self.assertEqual(a["digest"],digest)
        self.assertEqual(a["platform"],"linux/amd64")
        self.assertEqual(a["event_identity"],b["event_identity"])
        self.assertEqual(a["observed_at_basis"],"receipt")
        self.assertEqual(self.query("diun","incidents")["incidents"],[])
        self.assertEqual(self.query("backup","incidents")["incidents"],[])

    def test_generic_mapping_home_assistant_n8n_and_legacy(self):
        body = {"event":{"id":12,"status":False,"entity":"sensor-a","seq":10},
                "time":"2026-01-02T10:00:00Z","secret":"private-value"}
        self.send("home-assistant",body)
        self.send("home-assistant",{"event":dict(body["event"],status=True)})
        self.send("home-assistant",{"event":dict(body["event"],status="unknown")})
        self.send("home-assistant",{"event":dict(body["event"],status=1)})
        page = self.query("home-assistant")
        self.assertEqual([x["state"] for x in page["events"]],["down","up","info"])
        self.assertEqual(page["events"][0]["check_id"],"12")
        self.assertEqual(page["events"][0]["event_identity"],"10")
        self.assertEqual(page["events"][0]["target"],"sensor-a")
        self.assertEqual(page["unrecognized_receipts"],1)
        self.send("n8n",{"id":"job-1","outcome":"success","task":"backup"})
        self.assertEqual(self.query("n8n")["events"][0]["state"],"backup-completed")
        self.send("generic",{"version":1,"check_id":"api","state":"down"})
        self.assertEqual(self.query("generic",source_format="generic")["events"][0]["state"],"down")
        self.assertTrue(self.result("home-assistant",source_format="kuma")["isError"])

    def test_mapping_configuration_validation(self):
        from homelab_commander.webhooks import load_settings, WebhookError
        self.routes["invalid"] = {"monitoring":{"source_format":"generic","mapping":{
            "fields":{"check_id":"payload.id","state":"payload[0]"},"states":{"ok":"up"}}}}
        self.config.write_text(json.dumps({"inbox":str(self.inbox.path),"routes":self.routes}))
        with self.assertRaises(WebhookError):
            load_settings()
