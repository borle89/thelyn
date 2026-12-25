"""Loopback HTTPS fixture through Commander without mocking its transport."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest


_SHA = "a" * 40
_FIXTURE = "loopback-ci-synthetic-value"
_ROUTE = "/api/v1/repos/example/repo"


def rpc(i, method, params):
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}


@unittest.skipUnless(shutil.which("openssl"), "requires openssl for the loopback certificate")
class GiteaTLS(unittest.TestCase):
    def test_real_https_credentials_commit_binding_and_log(self):
        requests = []
        writes = []
        write_replies = {
            ("POST", f"{_ROUTE}/issues"): (201, {"number": 43, "title": "New ticket"}),
            ("PATCH", f"{_ROUTE}/issues/43"): (201, {"number": 43, "state": "closed"}),
            ("POST", f"{_ROUTE}/issues/43/comments"): (201, {"id": 13, "body": "Completed"}),
            ("POST", f"{_ROUTE}/milestones"): (201, {"id": 4, "title": "Second release"}),
            ("PATCH", f"{_ROUTE}/milestones/4"): (200, {"id": 4, "state": "closed"}),
        }
        replies = {
            f"{_ROUTE}/issues?page=1&limit=30&state=open&type=issues": [
                {"number": 42, "title": "Fix the backup", "state": "open",
                 "labels": [{"id": 2, "name": "ops"}], "milestone": {"id": 3, "title": "First release"},
                 "assignees": [{"login": "someone"}]}],
            f"{_ROUTE}/issues/42": {"number": 42, "body": "Existing fixture"},
            f"{_ROUTE}/issues/42/comments?page=1&limit=30": [
                {"id": 11, "body": "Checked backup", "user": {"login": "reviewer"}}],
            f"{_ROUTE}/milestones?page=1&limit=30&state=all": [
                {"id": 3, "title": "First release", "open_issues": 1, "closed_issues": 2}],
            f"{_ROUTE}/milestones/3": {"id": 3, "title": "First release", "closed_issues": 2},
            f"{_ROUTE}/labels?page=1&limit=30": [{"id": 2, "name": "ops"}],
            f"{_ROUTE}/pulls/7": {"number": 7, "state": "open", "base": {"sha": "b" * 40},
                                  "head": {"sha": _SHA}},
            f"{_ROUTE}/commits/{_SHA}/status?page=1&limit=30": {
                "sha": _SHA, "state": "failure",
                "statuses": [{"context": "tests / gitea", "status": "failure"}]},
            f"{_ROUTE}/actions/runs?page=1&limit=30&head_sha={_SHA}": {
                "workflow_runs": [{"id": 19, "name": "tests", "head_sha": _SHA,
                                   "status": "completed", "conclusion": "failure"}]},
            f"{_ROUTE}/actions/runs/19": {"id": 19, "head_sha": _SHA},
            f"{_ROUTE}/actions/runs/19/jobs?page=1&limit=30": {
                "jobs": [{"id": 21, "run_id": 19, "head_sha": _SHA, "name": "gitea",
                          "status": "completed", "conclusion": "failure",
                          "steps": [{"name": "assertions", "conclusion": "failure"}]}]},
            f"{_ROUTE}/actions/jobs/21": {"id": 21, "head_sha": _SHA},
            f"{_ROUTE}/actions/jobs/21/logs": (f"{_FIXTURE}\nAssertionError: expected 4, got 3\n").encode(),
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def write_response(self):
                if self.headers.get("Authorization") != "token " + _FIXTURE:
                    self.send_error(403)
                    return
                key = (self.command, self.path)
                size = int(self.headers["Content-Length"])
                writes.append((*key, json.loads(self.rfile.read(size))))
                code, payload = write_replies.get(key, (404, {}))
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = write_response
            do_PATCH = write_response

            def do_GET(self):
                requests.append(self.path)
                if self.headers.get("Authorization") != "token " + _FIXTURE:
                    self.send_error(403)
                    return
                if self.path not in replies:
                    self.send_error(404)
                    return
                result = replies[self.path]
                body = result if isinstance(result, bytes) else json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            pem, key = folder / "cert.pem", folder / "key.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                 "-keyout", str(key), "-out", str(pem)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(pem, key)
                http.socket = context.wrap_socket(http.socket, server_side=True)
                worker = threading.Thread(target=http.serve_forever, daemon=True)
                worker.start()
                try:
                    token, mapping = folder / "credential", folder / "credentials.json"
                    token.write_text(_FIXTURE + "\n")
                    mapping.write_text(json.dumps({"credentials": {"ci-fixture": str(token)}}))
                    token.chmod(0o600)
                    mapping.chmod(0o600)
                    env = {k: v for k, v in os.environ.items()
                           if not k.startswith("HOMELAB_COMMANDER_") and k.lower() not in ("http_proxy", "https_proxy",
                                                                                         "all_proxy", "no_proxy")}
                    env.update(HOMELAB_COMMANDER_GITEA_URL=f"https://127.0.0.1:{http.server_port}",
                               HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF="ci-fixture",
                               HOMELAB_COMMANDER_CREDENTIALS_CONFIG=str(mapping),
                               SSL_CERT_FILE=str(pem), NO_PROXY="127.0.0.1")
                    repo = "example/repo"
                    def tool(i, name, **args):
                        resource = name.removeprefix("gitea_")
                        route = "operation_job" if resource in {"ci_runs", "ci_jobs"} else "operation_query"
                        return rpc(i, "tools/call", {"name": route, "arguments": {
                            "operation": "gitea." + resource,
                            "parameters": {"repository": repo, **args}}})
                    def write(i, resource, **args):
                        return rpc(i, "tools/call", {"name": "operation_execute", "arguments": {
                            "operation": "gitea." + resource,
                            "parameters": {"repository": repo, **args}}})
                    lines = [
                        rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "fixture", "version": "1"}}),
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        tool(2, "gitea_pull_request", number=7),
                        tool(3, "gitea_ci_runs", sha=_SHA),
                        tool(4, "gitea_ci_jobs", run_id=19, sha=_SHA),
                        tool(5, "gitea_ci_job_log", job_id=21, sha=_SHA),
                        tool(6, "gitea_pr_checks", number=7),
                        tool(7, "issues"),
                        tool(8, "issue", number=42),
                        tool(9, "issue_comments", number=42),
                        tool(10, "milestones"),
                        tool(11, "milestone", milestone_id=3),
                        tool(12, "labels"),
                        write(13, "issue_create", title="New ticket", assignees=["someone"], labels=[2], milestone=3),
                        write(14, "issue_update", number=43, state="closed"),
                        write(15, "issue_comment_create", number=43, body="Completed"),
                        write(16, "milestone_create", title="Second release"),
                        write(17, "milestone_update", milestone_id=4, state="closed"),
                        write(18, "issue_create", title="Invalid", labels=[True]),
                        write(19, "issue_update", number=43),
                    ]
                    run = subprocess.run(
                        [sys.executable, "-m", "homelab_commander.server"], env=env,
                        input="".join(json.dumps(line) + "\n" for line in lines), text=True,
                        capture_output=True, timeout=18,
                    )
                finally:
                    http.shutdown()
                    worker.join(3)
            self.assertEqual(run.returncode, 0)
            self.assertNotIn(_FIXTURE, run.stdout + run.stderr)
            actual = {row["id"]: row["result"] for row in map(json.loads, run.stdout.splitlines())}
            data = {}
            for i in range(2, 18):
                self.assertFalse(actual[i]["isError"], actual[i]["content"])
                data[i] = json.loads(actual[i]["content"][0]["text"])
            self.assertEqual(data[2]["head_sha"], _SHA)
            self.assertEqual(data[3]["runs"][0]["id"], 19)
            self.assertEqual(data[4]["jobs"][0]["steps"][0]["conclusion"], "failure")
            self.assertIn("AssertionError: expected 4, got 3", data[5]["text"])
            self.assertEqual(data[6]["pull_request"]["head_sha"], _SHA)
            self.assertEqual(data[6]["status"]["state"], "failure")
            self.assertEqual(data[6]["runs"]["runs"][0]["id"], 19)
            status = f"{_ROUTE}/commits/{_SHA}/status?page=1&limit=30"
            pr = f"{_ROUTE}/pulls/7"
            runs = f"{_ROUTE}/actions/runs?page=1&limit=30&head_sha={_SHA}"
            self.assertEqual(data[7]["issues"][0]["assignees"], ["someone"])
            self.assertEqual(data[7]["issues"][0]["milestone"]["id"], 3)
            self.assertEqual(data[8]["body"], "Existing fixture")
            self.assertEqual(data[9]["comments"][0]["author"], "reviewer")
            self.assertEqual(data[10]["milestones"][0]["open_issues"], 1)
            self.assertEqual(data[11]["closed_issues"], 2)
            self.assertEqual(data[12]["labels"][0]["name"], "ops")
            self.assertEqual(data[13]["number"], 43)
            self.assertEqual(data[14]["state"], "closed")
            self.assertEqual(data[15]["id"], 13)
            self.assertEqual(data[16]["id"], 4)
            self.assertEqual(data[17]["state"], "closed")
            self.assertTrue(actual[18]["isError"])
            self.assertTrue(actual[19]["isError"])
            self.assertEqual(writes, [
                ("POST", f"{_ROUTE}/issues", {"title": "New ticket", "assignees": ["someone"],
                                             "labels": [2], "milestone": 3}),
                ("PATCH", f"{_ROUTE}/issues/43", {"state": "closed"}),
                ("POST", f"{_ROUTE}/issues/43/comments", {"body": "Completed"}),
                ("POST", f"{_ROUTE}/milestones", {"title": "Second release"}),
                ("PATCH", f"{_ROUTE}/milestones/4", {"state": "closed"}),
            ])
            issue_routes = [route for route in replies if "/issues" in route or "/milestones" in route
                            or "/labels" in route]
            self.assertEqual(requests, [route for route in replies if route != status and route not in issue_routes]
                             + [pr, status, runs, pr] + issue_routes)
