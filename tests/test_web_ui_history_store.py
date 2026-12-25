"""Persistent History entry point, retention and weighted measurement rollups."""
from datetime import datetime, timedelta, timezone
from html import unescape
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from homelab_commander import history
from homelab_commander.history_store import Retention, Store, collect
from homelab_commander.web_ui import OperatorAuth, make_server
from homelab_commander.webhooks import CONFIG, Inbox


NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)


def at(days, minute=0):
    return (NOW - timedelta(days=days) + timedelta(minutes=minute)).isoformat()


class HistoryStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = Store(self.folder / "history.sqlite")

    def test_collection_via_real_mcp_and_audit_source_remains_intact(self):
        box = Inbox(self.folder / "inbox.sqlite")
        box.initialize()
        cfg = self.folder / "webhook.json"
        cfg.write_text(json.dumps({"inbox": str(box.path), "routes": {"fixture": {}}}))
        cfg.chmod(0o600)
        box.append("fixture", None, json.dumps({"monitor": {"id": 34, "name": "DNS", "password": "private-value"},
                                               "heartbeat": {"status": 0, "msg": "timeout"}}).encode())
        now = datetime.now(timezone.utc)
        audit = self.folder / "events.jsonl"
        common = dict(v=1, run="run", seq=1, ts=now.isoformat(), event="tools/call",
                      tool="operation_query", identity="operator", outcome="ok", secret="raw-private")
        audit.write_text(json.dumps(common) + "\n" + json.dumps(dict(common, seq=2, ts=(now - timedelta(days=95)).isoformat())) + "\n{")
        original = audit.read_bytes()
        with patch.dict(os.environ, {CONFIG: str(cfg)}):
            first = collect(self.store, audit_path=audit, routes=[("fixture", "kuma")], now=now)
            second = collect(self.store, audit_path=audit, routes=[("fixture", "kuma")], now=now)
        self.assertEqual(first["inserted"], 2, first)
        self.assertEqual(second["inserted"], 0, second)
        self.assertEqual(audit.read_bytes(), original)
        rows, cursor = self.store.page({})
        self.assertIsNone(cursor)
        self.assertEqual({r["kind"] for r in rows}, {"audit", "external"})
        webhook = next(r for r in rows if r["kind"] == "external")
        self.assertIsNone(webhook["actor"])
        self.assertEqual(webhook["outcome"], "down")
        self.assertNotIn("private", repr(rows))

    def test_operator_maintenance_cli_and_configurable_retention(self):
        now = datetime.now(timezone.utc)
        audit = self.folder / "older.jsonl"
        audit.write_text(json.dumps(dict(v=1, run="run", seq=1,
            ts=(now - timedelta(days=95)).isoformat(), event="tools/call",
            tool="operation_query", identity="operator", outcome="ok")) + "\n")
        original = audit.read_bytes()
        cmd = [sys.executable, "-m", "homelab_commander.history_store", "--db", str(self.store.path)]
        collected = subprocess.run(cmd + ["--event-days", "120", "collect", "--audit", str(audit)],
                                   check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(collected.stdout)["inserted"], 1)
        self.assertEqual(len(self.store.page({})[0]), 1)
        maintained = subprocess.run(cmd + ["maintain"], check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(maintained.stdout)["expired_events"], 1)
        self.assertEqual(self.store.page({})[0], [])
        self.assertEqual(audit.read_bytes(), original)

    def test_retention_and_stable_paging_with_identical_timestamps(self):
        rows = [history.record(at(1), "commander", "audit", "server", "operator", "event-" + str(i), "ok")
                for i in range(205)]
        old = history.record(at(95), "commander", "audit", None, None, "old", "ok")
        self.assertEqual(self.store.save_events(rows + [old]), 206)
        self.assertEqual(self.store.save_events(rows), 0)
        self.assertEqual(self.store.maintain(Retention(events=100), now=NOW)["expired_events"], 0)
        self.assertEqual(self.store.maintain(now=NOW)["expired_events"], 1)
        first, cursor = self.store.page({"actor": "operator"}, limit=100)
        second, second_cursor = self.store.page({"actor": "operator"}, limit=100, cursor=cursor)
        last, end = self.store.page({"actor": "operator"}, limit=100, cursor=second_cursor)
        self.assertIsNone(end)
        self.assertEqual(len({r["event"] for r in first + second + last}), 205)
        self.assertEqual(self.store.page({"actor": "unknown"})[0], [])

    def test_weighted_rollups_tiers_and_replay(self):
        def sample(key, days, value, minute=0):
            return self.store.save_measurement("agent", "host", "load", "ratio", key, at(days, minute), value)
        sample("raw", 1, 100)
        sample("5a", 4, 2)
        sample("5b", 4, 4, 1)
        sample("ha", 10, 10)
        sample("hb", 10, 20, 1)
        sample("hc", 10, 30, 8)
        sample("da", 40, 4)
        sample("db", 40, 8, 1)
        sample("dc", 40, 20, 70)
        sample("expired", 95, 50)
        self.store.maintain(now=NOW)
        buckets = self.store.metric_buckets("agent", "host", "load", "ratio")
        self.assertEqual([(r["seconds"], r["count"], r["average"], r["minimum"], r["maximum"]) for r in buckets],
                         [(86400, 3, 32/3, 4, 20), (3600, 3, 20, 10, 30),
                          (300, 2, 3, 2, 4), (0, 1, 100, 100, 100)])
        self.assertFalse(sample("hb", 10, 20, 1))
        self.store.maintain(now=NOW)
        self.assertEqual(self.store.metric_buckets("agent", "host", "load", "ratio"), buckets)

    def test_default_history_mixes_event_types_newest_first_and_filters_all(self):
        token = self.folder / "operator"
        token.write_text("test-operator-key")
        now = datetime.now(timezone.utc)
        entries = (
            ("commander","audit","host-a","commander-fixture"),
            ("policy-approvals","approval","host-a","approval-fixture"),
            ("agent:node","observation","host-a","agent-fixture"),
            ("webhook:monitor","external","host-b","inbound-fixture"),
            ("inventory:proxmox:node","inventory_change","host-b","trace-fixture"),
            ("diagnosis","diagnosis","host-a","triage-fixture"),
            ("commander","job","host-b","job-fixture"),
            ("future-source","future-kind","host-a","additional-fixture"),
        )
        self.store.save_events([history.record((now-timedelta(seconds=i)).isoformat(),
                            source,kind,target,None,event,"ok")
                            for i,(source,kind,target,event) in enumerate(entries)])
        # Raw measurements remain separate; this is not a discrete event.
        self.store.save_measurement("agent","host-a","test-metric","count","sample",now.isoformat(),123)
        before = self.store.path.stat().st_mtime_ns
        def unexpected_read(args):
            raise AssertionError("Persistent view must not query live sources")
        with make_server("127.0.0.1",0,{"operations":[]},read=unexpected_read,
                         operator=OperatorAuth(token),history_store_path=self.store.path) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def get(uri):
                    conn=HTTPConnection("127.0.0.1",server.server_port,timeout=5)
                    try:
                        conn.request("GET",uri,headers={"Authorization":"Bearer test-operator-key"})
                        result=conn.getresponse()
                        self.assertEqual(result.status,200)
                        return result.read().decode()
                    finally:
                        conn.close()
                page=get("/operator/history")
                self.assertIn('<option value="" selected>All events</option>',page)
                self.assertIn('Reset to all events',page)
                self.assertIn('href="/operator/history/measurements"',page)
                self.assertIn('href="/operator/history/trace"',page)
                matches=[page.index(event) for _,_,_,event in entries]
                self.assertEqual(matches,sorted(matches))
                self.assertNotIn("test-metric",page)
                self.assertIn('<option value="future-kind">future-kind</option>',page)
                inbound=get("/operator/history?kind=external&target=host-b")
                self.assertIn('<option value="external" selected>',inbound)
                self.assertIn("inbound-fixture",inbound)
                for _,_,_,event in entries:
                    if event != "inbound-fixture":
                        self.assertNotIn(event,inbound)
                self.assertNotIn("inbound-fixture",get("/operator/history?kind=external&target=host-a"))
                # The reset link really returns the same mixed event view.
                for _,_,_,event in entries:
                    self.assertIn(event,get("/operator/history"))
            finally:
                server.shutdown();thread.join(3)
        self.assertEqual(self.store.path.stat().st_mtime_ns,before)

    def test_real_http_pagination_reads_persistent_store_without_writes(self):
        token = self.folder / "operator"
        token.write_text("test-operator-key")
        now = datetime.now(timezone.utc).isoformat()
        self.store.save_events([history.record(now, "commander", "audit", "server", "operator",
                                                "record-" + str(i), "ok") for i in range(205)])
        before = self.store.path.stat().st_mtime_ns
        def unexpected_read(args):
            raise AssertionError("Persistent view must not query live sources")
        server = make_server("127.0.0.1", 0, {"operations": []}, read=unexpected_read,
                             operator=OperatorAuth(token), history_store_path=self.store.path)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        def get(uri, auth=True):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET", uri, headers={"Authorization": "Bearer test-operator-key"} if auth else {})
                r = conn.getresponse()
                return r.status, r.read().decode()
            finally:
                conn.close()
        self.assertEqual(get("/operator/history", auth=False)[0], 401)
        status, first = get("/operator/history?actor=operator")
        self.assertEqual(status, 200)
        link = unescape(re.search(r'<a href="([^"]+)">Next page</a>', first).group(1))
        status, second = get(link)
        self.assertEqual(status, 200)
        self.assertEqual(len(set(re.findall(r"record-\d+", first))), 200)
        self.assertEqual(len(set(re.findall(r"record-\d+", second))), 5)
        self.assertFalse(set(re.findall(r"record-\d+", first)) & set(re.findall(r"record-\d+", second)))
        self.assertNotIn("Next page", second)
        self.assertEqual(get("/operator/history?cursor=invalid")[0], 400)
        self.assertEqual(self.store.path.stat().st_mtime_ns, before)
