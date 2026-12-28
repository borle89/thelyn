"""Exercise browser POST, trusted operator callback and persisted Triage result."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread, Event
from uuid import uuid4
import unittest
from urllib.parse import urlencode, urlsplit, parse_qs

from homelab_commander import triage_results, web_triage
from homelab_commander.policy_startup import CE_OPERATOR, PolicyRuntime
from homelab_commander.web_ui import OperatorAuth, make_server, _web_routes


class Endpoint(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.server.calls += 1
        if hasattr(self.server, "gate"):
            self.server.entered.set()
            self.server.gate.wait(3)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_):
        pass


class ManualTriageWebTests(unittest.TestCase):
    def start(self, service):
        worker = Thread(target=service.serve_forever)
        worker.start()
        self.addCleanup(service.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(service.shutdown)

    def test_operator_post_invokes_real_probe_once_and_reads_exact_result(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        endpoint = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        endpoint.calls = 0
        self.start(endpoint)
        config = root / "targets.json"
        config.write_text(json.dumps({"http":{"fixture":f"http://127.0.0.1:{endpoint.server_port}/health"}}))
        config.chmod(0o600)
        credential = root / "credential"
        credential.write_text("test-key")
        operator = OperatorAuth(credential)
        env = {"HOMELAB_COMMANDER_DIAGNOSIS_ENDPOINTS_CONFIG":str(config),
               triage_results.STATE_ENV:str(root / "triage.sqlite"),
               "HOMELAB_COMMANDER_AUDIT_FILE":str(root / "audit.jsonl")}
        runtime = PolicyRuntime(root / "policy")
        actions,sink = runtime.triage_operator(CE_OPERATOR,env)
        self.addCleanup(sink.close)
        self.assertIsNotNone(actions)
        catalog = actions[0]()
        self.assertNotIn("diagnosis.http_service", _web_routes(catalog))
        ui = make_server("127.0.0.1",0,catalog,read=lambda _: self.fail("Generic Web reads must not run a manual diagnosis"),
                         operator=operator,triage_actions=actions)
        self.start(ui)

        def call(method,path,fields=None,auth=True,job=None):
            headers = {"Authorization":"Bearer test-key"} if auth else {}
            if job:
                headers["X-Thelyn-Operation"] = job
            data = None
            if fields is not None:
                data = urlencode(fields)
                headers["Content-Type"]="application/x-www-form-urlencoded"
            conn = HTTPConnection("127.0.0.1",ui.server_port,timeout=5)
            try:
                conn.request(method,path,body=data,headers=headers)
                answer=conn.getresponse()
                return answer.status,answer.read().decode(),answer.getheader("Location")
            finally:
                conn.close()

        fields={"csrf":operator.csrf,"operation":"diagnosis.http_service","target":"fixture"}
        self.assertEqual(call("GET",web_triage.START_PATH,auth=False)[0],401)
        self.assertEqual(call("POST",web_triage.START_PATH,fields,auth=False)[0],401)
        self.assertEqual(call("POST",web_triage.START_PATH,dict(fields,csrf="wrong"))[0],403)
        self.assertEqual(call("POST",web_triage.START_PATH,dict(fields,target="unconfigured"))[0],400)
        self.assertEqual(call("POST",web_triage.START_PATH,dict(fields,operation="diagnosis.history"))[0],400)
        code, page, _ = call("GET",web_triage.START_PATH)
        self.assertEqual(code,200)
        self.assertIn("Start diagnosis",page)
        self.assertIn("diagnosis.http_service",page)
        self.assertIn("fixture",page)
        self.assertEqual(endpoint.calls,0)
        job = str(uuid4())
        endpoint.gate,endpoint.entered = Event(),Event()
        result=[]
        worker=Thread(target=lambda:result.append(call("POST",web_triage.START_PATH,fields,job=job)))
        worker.start()
        self.assertTrue(endpoint.entered.wait(2))
        path="/operator/operations/events?job="+job
        self.assertEqual(call("GET",path,auth=False)[0],401)
        stream=HTTPConnection("127.0.0.1",ui.server_port,timeout=5)
        try:
            stream.request("GET",path,headers={"Authorization":"Bearer test-key"})
            answer=stream.getresponse()
            self.assertEqual(answer.status,200)
            self.assertEqual(answer.getheader("Content-Type"),"text/event-stream; charset=utf-8")
            first=json.loads(answer.readline().decode().removeprefix("data: "))
            self.assertEqual(first["state"],"running")
            self.assertEqual(first["steps"],{"reachability":"running"})
            self.assertEqual(call("POST",web_triage.START_PATH,fields,job=job)[0],409)
            endpoint.gate.set()
            final=answer.read().decode()
            self.assertIn('"reachability": "works"',final)
            self.assertIn('"state": "completed"',final)
        finally:
            endpoint.gate.set()
            stream.close()
            worker.join(5)
        code, _, location = result[0]
        self.assertEqual(code,303)
        self.assertEqual(call("GET","/operator/operations/result?job="+job)[2],location)
        self.assertEqual(endpoint.calls,1)
        result_id = parse_qs(urlsplit(location).query)["result_id"][0]
        for _ in range(2):
            code, page, _ = call("GET",location)
            self.assertEqual(code,200)
            self.assertIn("Started diagnosis result",page)
            self.assertIn("data-local-time",page)
            self.assertIn("Healthy",page)
        self.assertEqual(endpoint.calls,1)
        code, page, _ = call("GET",web_triage.PATH)
        self.assertEqual(code,200)
        self.assertIn(result_id,page)
        stored = actions[1]({"operation":"diagnosis.result","parameters":{"result_id":result_id}})["result"]
        self.assertEqual(stored["actor"],CE_OPERATOR.identity)
        self.assertEqual(stored["result_status"],"healthy")
        self.assertEqual(endpoint.calls,1)

    def test_german_presentation_uses_known_evidence_without_changing_machine_result(self):
        report={"target":"agent.demo","system":"linux_host","service":"linux_host",
                "result_status":"incomplete","actor":"operator",
                "started_at":"2026-12-23T07:07:16.123456Z","completed_at":"2026-12-23T07:07:17.123456Z",
                "checks":[{"check":"reachability","status":"works","checked":True,
                           "evidence":"The outbound host agent returned an authenticated health response."},
                          {"check":"logs","status":"not_available","checked":False,
                           "evidence":"The outbound host agent does not expose a journal sample."}],
                "next_step":"No failing check was observed; review the open checks above."}
        german=web_triage.render_result(report,lambda en,de:de)
        self.assertIn("Linux-Host",german)
        self.assertIn("Unvollständige Nachweise",german)
        self.assertIn("Erreichbarkeit: Funktioniert",german)
        self.assertIn("authentifizierte Zustandsantwort",german)
        self.assertIn("Protokolle: Nicht verfügbar",german)
        self.assertIn("Kein Fehler beobachtet",german)
        self.assertIn("data-local-time",german)
        self.assertNotIn("2026-12-23T07:07:16.123456Z",german)
        self.assertEqual(report["checks"][0]["evidence"],"The outbound host agent returned an authenticated health response.")
        self.assertEqual(report["result_status"],"incomplete")
        english=web_triage.render_result(report,lambda en,de:en)
        self.assertIn("Incomplete evidence",english)
        actor="ai:stable-id"
        names=web_triage.actor_display({actor:("Codex CLI",False)},lambda en,de:de)
        archived=dict(report,actor=actor)
        displayed=web_triage.render_result(archived,lambda en,de:de,actor_label=names)
        self.assertIn("Codex CLI (widerrufen)",displayed)
        self.assertIn(actor,displayed)
        self.assertEqual(archived["actor"],actor)
        self.assertEqual(names("ai:unknown"),"Nicht zugeordnete Verbindung")

        self.assertIn("Journal",english.replace("journal","Journal"))

if __name__ == "__main__":
    unittest.main()
