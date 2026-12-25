from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from homelab_commander import triage_results
from homelab_commander.diagnosis_targets import authorized_probes, _allowed
from homelab_commander.server import Server, configured_registry


class Fixture(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.server.calls += 1
        self.send_response(self.server.code)
        self.end_headers()

    def do_POST(self):
        raise AssertionError("Manual diagnosis must never POST")

    def log_message(self, *_):
        pass


class ManualTriageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        listener = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        listener.code = 204
        listener.calls = 0
        worker = Thread(target=listener.serve_forever)
        worker.start()
        self.addCleanup(listener.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(listener.shutdown)
        self.listener = listener
        config = self.root / "endpoints.json"
        config.write_text(json.dumps({"http":{"fixture":f"http://127.0.0.1:{listener.server_port}/private-fixture"}}))
        config.chmod(0o600)
        self.env = {"HOMELAB_COMMANDER_DIAGNOSIS_ENDPOINTS_CONFIG": str(config),
                    triage_results.STATE_ENV: str(self.root / "triage.sqlite")}

    def server(self, env=None, actor="operator-1"):
        registry = configured_registry(env or self.env)
        return Server(None, actor, registry=registry, audit=StringIO(),
                      local_tools=frozenset(registry), local_writes=frozenset({"api_write"}))

    def call(self, server, operation, **parameters):
        value = server._call({"name":"operation_query",
                              "arguments":{"operation":operation,"parameters":parameters}})
        self.assertFalse(value.get("isError"), value)
        return json.loads(value["content"][0]["text"])

    def test_native_mcp_diagnosis_and_retrieval_after_new_server(self):
        server = self.server()
        report = self.call(server, "diagnosis.http_service", target="fixture")
        self.assertEqual(report["result_status"], "healthy")
        self.assertEqual(report["actor"], "operator-1")
        self.assertEqual(report["history_status"], "stored")
        self.assertEqual(self.listener.calls, 1)
        self.listener.code = 503
        failed = self.call(server, "diagnosis.http_service", target="fixture")
        self.assertEqual(failed["result_status"], "failing")
        self.assertEqual(failed["first_failure"]["http_status"], 503)
        self.listener.code = 405
        unknown = self.call(server, "diagnosis.http_service", target="fixture")
        self.assertEqual(unknown["result_status"], "incomplete")
        self.assertIsNone(unknown["first_failure"])
        # The next server instance opens the same durable state; no more
        # outgoing probe requests are performed by result/history retrieval.
        restarted = self.server()
        stored = self.call(restarted, "diagnosis.result", result_id=failed["result_id"])["result"]
        self.assertEqual(stored["result_id"], failed["result_id"])
        self.assertEqual(stored["checks"], failed["checks"])
        self.assertNotIn("private-fixture", json.dumps(stored))
        self.assertEqual(self.listener.calls, 3)
        page = self.call(restarted, "diagnosis.history", target="fixture", limit=1)
        self.assertEqual(page["results"][0]["result_id"], unknown["result_id"])
        second = self.call(restarted, "diagnosis.history", target="fixture", limit=1,
                           offset=page["next_offset"])
        self.assertEqual(second["results"][0]["result_id"], failed["result_id"])
        self.assertEqual(len(self.call(restarted, "diagnosis.history", status="failing")["results"]), 1)
        self.assertEqual(self.listener.calls, 3)
        self.assertEqual((self.root / "triage.sqlite").stat().st_mode & 0o777, 0o600)

    def test_archive_failure_report_still_completes(self):
        broken = self.env | {triage_results.STATE_ENV: str(self.root / "no-directory" / "state")}
        server = self.server(broken)
        result = self.call(server, "diagnosis.http_service", target="fixture")
        self.assertEqual(result["result_status"], "healthy")
        self.assertEqual(result["history_status"], "unavailable")
        self.assertEqual(self.listener.calls, 1)

    def test_existing_probe_access_and_no_unapproved_pruning(self):
        now = [1760000000.0]
        store = triage_results.ResultStore(self.root / "permission.sqlite")
        def report():
            self.assertTrue(_allowed("docker_engine_info"))
            return {"system":"compose","target":"sample","service":"test","report":"summary",
                    "sampled_replica":None,"checks":[{"check":"engine","status":"works","checked":True,
                    "evidence":"safe","secret":"not-for-history"}],"next_step":"none","first_failure":None}
        with authorized_probes(lambda permission: permission=="docker_engine_info"):
            result = triage_results.run_manual(report, store, clock=lambda: now[0])
        self.assertEqual(result["history_status"], "stored")
        self.assertIsNone(store.get(result["result_id"], allows=lambda p:False))
        self.assertEqual(store.list(allows=lambda p:False)["results"], [])
        good = store.get(result["result_id"], allows=lambda p:True)
        self.assertNotIn("not-for-history", json.dumps(good))
        self.assertIsNone(good["actor"])
        now[0] += 7 * 86400 + 1
        # No automatic deletion until Triage retention is agreed.
        self.assertEqual(store.get(result["result_id"], allows=lambda p:True)["result_id"], result["result_id"])
        self.assertEqual(len(store.list(allows=lambda p:True)["results"]), 1)
