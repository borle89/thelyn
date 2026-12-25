"""Actual overview HTTP route, evidence-only messages and browser-scoped filters."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import re
import unittest

from homelab_commander import history, web_dashboard
from homelab_commander.history_store import Store
from homelab_commander.web_ui import OperatorAuth, make_server


class Approvals:
    def pending_count(self):
        return 2


class Turnback:
    def read(self):
        return {"last_success": {"day": "2026-12-22"}, "status": "backup_confirmed"}


class DashboardTest(unittest.TestCase):
    def test_served_overview_and_persistent_browser_filter(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            token = root / "operator"
            token.write_text("test-dashboard-token")
            store = Store(root / "history.sqlite")
            now = datetime.now(timezone.utc)
            rows = [
                history.record((now-timedelta(seconds=i)).isoformat(), "commander", "audit", "normal-tool-private", None, "raw-payload-secret", "ok") for i in range(1,25)
            ] + [
                history.record((now-timedelta(seconds=30+i)).isoformat(), "diagnosis", "diagnosis", f"diagnosis-{i}", None, "raw-diagnosis-secret", "healthy")
                for i in range(15)
            ] + [history.record((now-timedelta(seconds=29)).isoformat(), "commander", "audit", "broken-node", None, "raw-error-secret", "failed")]
            store.save_events(rows)
            before = store.path.stat().st_mtime_ns
            cached = {"status": "checked_cached", "evidence_state": "fresh", "report": {"packages": [{"name": "sample"}]}}
            snap = {"release_status": "fresh", "items": [
                {"connection":"connected","newer":True}, {"connection":"offline","newer":False}, {"connection":"unknown","newer":None}
            ]}
            release = {"status":"fresh","channel":"stable","installed":"v0.9.9","versions":{"stable":{"version":"v0.10.0"}}}
            def no_mutation(*_):
                raise AssertionError("Overview must never run a check or modify evidence")
            with make_server("127.0.0.1", 0, {"operations":[]}, operator=OperatorAuth(token),
                    policy_pages=Approvals(), agent_overview=lambda:snap, history_store_path=store.path,
                    tune_actions=(lambda:["node"],lambda _:cached,no_mutation), turnback=Turnback(),
                    release_actions={}, channel_actions={"status":lambda:release}, read=no_mutation) as server:
                thread=Thread(target=server.serve_forever)
                thread.start()
                try:
                    def get(path="/", cookie=None, signed=True):
                        headers = {"Authorization":"Bearer test-dashboard-token"} if signed else {}
                        if cookie:
                            headers["Cookie"]=cookie
                        with closing(HTTPConnection("127.0.0.1",server.server_port,timeout=8)) as conn:
                            conn.request("GET",path,headers=headers)
                            response=conn.getresponse()
                            self.assertEqual(response.status,200)
                            return response.read().decode(), response.getheader("Set-Cookie")
                    body,_=get()
                    main=body[body.index('<section class="overview-summary"'):]
                    self.assertIn("1/3 connected",main)
                    self.assertIn("1 unreachable",main)
                    self.assertIn("1 unknown",main)
                    self.assertIn("1 known package updates",main)
                    self.assertIn("2 open approvals",main)
                    self.assertIn("MCP update available",main)
                    self.assertIn("Last confirmed backup",main)
                    self.assertIn("broken-node",main)
                    self.assertNotIn("raw-error-secret",main)
                    self.assertNotIn("raw-diagnosis-secret",main)
                    self.assertNotIn("normal-tool-private",main)
                    self.assertNotIn("raw-payload-secret",main)
                    self.assertNotIn('href="/inventory"',main)
                    self.assertNotIn('href="/webhooks"',main)
                    self.assertIn('href="/operator/host-agents"',main)
                    self.assertIn('href="/operator/tune"',main)
                    self.assertEqual(len(re.findall(r'<li data-category=',main)),10)
                    self.assertIn('<li data-category="diagnoses">',main)
                    filtered,cookie=get("/?dashboard_filter=1&category=diagnoses")
                    self.assertTrue(cookie.startswith("thelyn_overview_categories=diagnoses;"))
                    self.assertNotIn('<li data-category="approvals">',filtered)
                    self.assertEqual(len(re.findall(r'<li data-category="diagnoses">',filtered)),10)
                    restored,_=get(cookie=cookie.split(";")[0])
                    self.assertEqual(len(re.findall(r'<li data-category="diagnoses">',restored)),10)
                    empty,cookie=get("/?dashboard_filter=1")
                    self.assertIn("No matching messages",empty)
                    self.assertIn("thelyn_overview_categories=-",cookie)
                    anonymous,_=get(signed=False)
                    self.assertNotIn("broken-node",anonymous)
                    self.assertNotIn("open approvals",anonymous)
                    self.assertNotIn("MCP update available",anonymous)
                finally:
                    server.shutdown();thread.join(3)
            self.assertEqual(store.path.stat().st_mtime_ns,before)

    def test_unknown_not_reported_current(self):
        body=web_dashboard.render(lambda en,de: en,signed=True,snap={"release_status":"unavailable","items":None})
        self.assertIn("Connection status unknown",body)
        self.assertIn("Not checked",body)
        self.assertIn("History unavailable",body)
        self.assertNotIn("All up to date",body)

