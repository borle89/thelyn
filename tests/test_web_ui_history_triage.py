from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4

from homelab_commander.history_store import Store
from homelab_commander.history_worker import cycle
from homelab_commander.web_ui import OperatorAuth, make_server


class TriageHistoryAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "history.sqlite")
        self.now = datetime.now(timezone.utc)
        self.rows = [{"result_id":str(uuid4()), "completed_at":(self.now-timedelta(minutes=i)).isoformat(),
                      "target":"fixture", "system":"http_service", "service":"fixture",
                      "actor":None if i else "operator-fixture", "result_status":"failing" if i else "incomplete",
                      "raw":"not-for-history"} for i in range(101)]
        self.calls = []
        self.env = {"HOMELAB_COMMANDER_TRIAGE_STATE":str(self.root / "triage.sqlite")}

    def read(self, request):
        self.calls.append(request["operation"])
        self.assertEqual(request["operation"], "diagnosis.history")
        offset = request["parameters"]["offset"]
        limit = request["parameters"]["limit"]
        return {"results":self.rows[offset:offset+limit],
                "next_offset":offset+limit if len(self.rows)>offset+limit else None}

    def test_collection_dedup_and_operator_detail(self):
        first = cycle(self.store, environ=self.env, read=self.read, now=self.now)
        self.assertEqual(first["inserted"], 101)
        self.assertEqual(first["sources"]["diagnosis"], "available")
        self.assertEqual(self.calls, ["diagnosis.history","diagnosis.history"])
        again = cycle(self.store, environ=self.env, read=self.read, now=self.now)
        self.assertEqual(again["inserted"], 0)
        self.assertEqual(len(self.calls), 4)
        token = self.root / "token"
        token.write_text("test-key")
        ui = make_server("127.0.0.1", 0, {"operations":[]}, operator=OperatorAuth(token),
                         history_store_path=self.store.path)
        worker = Thread(target=ui.serve_forever)
        worker.start()
        self.addCleanup(ui.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(ui.shutdown)
        def get(path):
            conn = HTTPConnection("127.0.0.1", ui.server_port, timeout=3)
            try:
                conn.request("GET", path, headers={"Authorization":"Bearer test-key"})
                resp = conn.getresponse()
                return resp.status, resp.read().decode()
            finally:
                conn.close()
        status, page = get("/operator/history?source=diagnosis")
        self.assertEqual(status, 200)
        result_id = self.rows[0]["result_id"]
        self.assertIn(result_id, page)
        status, detail = get("/operator/history/detail?source=diagnosis&key="+result_id)
        self.assertEqual(status, 200)
        self.assertIn("/operator/triage?result_id="+result_id, detail)
        self.assertNotIn("not-for-history", detail)
        self.assertIn("incomplete", detail)
        self.assertIn("operator-fixture", detail)
        self.assertIsNone(self.store.event_detail("diagnosis", self.rows[1]["result_id"])["actor"])

    def test_unavailable_source_and_no_unconfigured_query(self):
        result = cycle(self.store, environ={}, read=lambda _: self.fail("unexpected query"), now=self.now)
        self.assertEqual(result["sources"]["diagnosis"], "not configured")
        def unavailable(_):
            raise OSError("private-error")
        result = cycle(self.store, environ=self.env, read=unavailable, now=self.now)
        self.assertEqual(result["sources"]["diagnosis"], "incomplete or unavailable")
        self.assertEqual(result["inserted"], 0)
