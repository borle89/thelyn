"""Exercise installed startup entrypoints, not optional runtime injection."""
import json
from http.client import HTTPConnection
from contextlib import closing
from urllib.parse import urlsplit
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from homelab_commander.policy_startup import PolicyRuntime, LEGACY_HTTP, CE_OPERATOR, STATE_ENV


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class PackagedPolicyStartupTest(unittest.TestCase):
    def test_existing_http_bearer_and_web_share_one_queue(self):
        effects = []
        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                payload = b'{"value":"isolated-read-fixture"}'
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(payload)))
                self.end_headers(); self.wfile.write(payload)
            def do_POST(self):
                effects.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers(); self.wfile.write(payload)

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
            thread = threading.Thread(target=provider.serve_forever)
            thread.start()
            processes = []
            logs = []
            proxy = proxy_thread = None
            try:
                config = folder / "rest.json"
                config.write_text(json.dumps({"fixture":{"url":f"http://127.0.0.1:{provider.server_port}",
                    "resources":{"create":{"method":"POST","path":"/objects","body":True},
                                 "list":{"method":"GET","path":"/objects"}}}}))
                secret = folder / "credential"
                secret.write_text("test-only-shared-key")
                web_port, mcp_port = port(), port()
                class SharedProxy(BaseHTTPRequestHandler):
                    # Disposable reverse proxy mirroring the exact-path split
                    # for the actual Web and HTTP MCP startup entrypoints.
                    def log_message(self, *_): pass
                    def forward(self):
                        upstream = mcp_port if urlsplit(self.path).path == "/mcp" else web_port
                        hops = {"connection", "transfer-encoding", "keep-alive", "content-length",
                                "proxy-authenticate", "proxy-authorization", "upgrade", "te", "trailer"}
                        request_headers = {k: v for k,v in self.headers.items()
                                           if k.lower() not in hops}
                        length = int(self.headers.get("Content-Length", "0"))
                        payload = self.rfile.read(length) if length else None
                        with closing(HTTPConnection("127.0.0.1", upstream, timeout=12)) as connection:
                            connection.request(self.command, self.path, body=payload, headers=request_headers)
                            response = connection.getresponse()
                            content = response.read()
                            self.send_response(response.status)
                            for key,value in response.getheaders():
                                if key.lower() not in hops:
                                    self.send_header(key,value)
                            self.send_header("Content-Length",str(len(content)))
                            self.end_headers(); self.wfile.write(content)
                    do_GET = do_POST = forward
                proxy = ThreadingHTTPServer(("127.0.0.1",0),SharedProxy)
                proxy_thread = threading.Thread(target=proxy.serve_forever)
                proxy_thread.start()
                from homelab_commander.web_bootstrap import WebBootstrap
                account = WebBootstrap(folder / "web-state")
                self.assertTrue(account.complete_setup(account.initialize(),"test-only-browser-password","Example-Tester"))
                state = folder / "policy"
                env = {k:v for k,v in os.environ.items()
                       if not k.startswith(("HOMELAB_COMMANDER_", "COMMANDER_", "_COMMANDER_"))}
                env.update({STATE_ENV:str(state), "HOMELAB_COMMANDER_REST_CONFIG":str(config),
                       "HOMELAB_COMMANDER_WEB_HOST":"127.0.0.1", "HOMELAB_COMMANDER_WEB_PORT":str(web_port),
                       "HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR":str(folder / "web-state"),
                       "COMMANDER_HTTP_BIND":"127.0.0.1", "COMMANDER_HTTP_PORT":str(mcp_port),
                       "COMMANDER_HTTP_AUTHORITY":f"127.0.0.1:{proxy.server_port}",
                       "COMMANDER_HTTP_CREDENTIAL_FILE":str(secret)})
                # Standard Web command and exact packaging/https/start.py sequence.
                source = Path(os.environ.get("TEST_COMMANDER_HTTP_START", "/usr/local/lib/commander-http.py"))
                source_tree = Path(__file__).resolve().parents[1] / "start.py" if "__file__" in globals() and __file__ != "<stdin>" else None
                if source_tree is not None and source_tree.is_file():
                    source = source_tree
                for argv in ([sys.executable, "-m", "homelab_commander.web_ui"],
                             [sys.executable, str(source)]):
                    log = tempfile.TemporaryFile(mode="w+")
                    logs.append(log)
                    processes.append(subprocess.Popen(argv, env=env, stdout=log, stderr=log))
                base = web = f"http://127.0.0.1:{proxy.server_port}"
                headers = {"Authorization":"Bearer test-only-shared-key", "Accept":"application/json, text/event-stream",
                           "MCP-Protocol-Version":"2025-06-18"}
                def until(check):
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        try:
                            result = check()
                            if result:
                                return result
                        except (OSError, httpx.TransportError):
                            pass
                        time.sleep(.2)
                    for log in logs:
                        log.seek(0)
                    self.fail("Startup or completion timed out: " + "\n".join(log.read() for log in logs))
                def result(response):
                    self.assertEqual(response.status_code, 200, response.text)
                    if "text/event-stream" in response.headers.get("content-type",""):
                        return json.loads(next(v[6:] for v in response.text.splitlines() if v.startswith("data: ")))
                    return response.json()
                with httpx.Client(timeout=5) as client:
                    until(lambda: client.get(f"http://127.0.0.1:{web_port}/health").status_code == 200 and
                          client.get(f"http://127.0.0.1:{mcp_port}/mcp").status_code == 401)
                    self.assertEqual(client.get(web+"/health").status_code,200)
                    self.assertEqual(client.get(base+"/mcp").status_code,401)
                    unauthorized = client.get(web+"/operator/policy")
                    self.assertEqual(unauthorized.status_code, 401)
                    login = client.get(web+"/login")
                    self.assertEqual(login.status_code,200)
                    login_csrf = re.search(r'name="csrf" value="([^"]+)"',login.text).group(1)
                    signed = client.post(web+"/login",data={"csrf":login_csrf,
                         "username":"Example-Tester","password":"test-only-browser-password"},
                         follow_redirects=False)
                    self.assertEqual(signed.status_code,303)
                    # Preserve the secure browser cookie for this isolated
                    # loopback HTTP proxy fixture (production uses HTTPS).
                    auth = {"Cookie":signed.headers["Set-Cookie"].partition(";")[0]}
                    policy = client.get(web+"/operator/policy", headers=auth)
                    self.assertEqual(policy.status_code, 200, policy.text)
                    self.assertEqual(client.get(web+"/operator/ai-clients", headers=auth).status_code, 200)
                    # Follow the browser menu through the very same proxy
                    # hostname where /mcp still belongs to the transport.
                    home = client.get(web+"/", headers=auth)
                    self.assertEqual(home.status_code,200)
                    self.assertIn('href="/operator/mcp-connections"',home.text)
                    self.assertNotIn('href="/mcp"',home.text)
                    connections = client.get(web+"/operator/mcp-connections",headers=auth)
                    self.assertEqual(connections.status_code,200,connections.text)
                    self.assertIn('action="/api/read"',connections.text)
                    self.assertEqual(client.get(base+"/mcp").status_code,401)

                    ai = client.get(web+"/operator/ai-clients",headers=auth)
                    self.assertEqual(ai.status_code,200)
                    create_csrf = re.search(r'name="csrf" value="([^"]+)"',ai.text).group(1)
                    token_form = {"csrf":create_csrf,"command":"create-token","label":"isolated-cli"}
                    self.assertEqual(client.post(web+"/operator/ai-clients",headers=auth,
                                                 data={**token_form,"csrf":"wrong"}).status_code,403)
                    created = client.post(web+"/operator/ai-clients",headers=auth,data=token_form)
                    self.assertEqual(created.status_code,200)
                    self.assertEqual(created.headers.get("Cache-Control"),"no-store")
                    pattern = r"thelyn_([0-9a-f]{32})\.[A-Za-z0-9_-]{43}"
                    match = re.search(pattern,created.text)
                    self.assertIsNotNone(match)
                    token, client_id = match.group(),match.group(1)
                    self.assertNotIn(token,client.get(web+"/operator/ai-clients",headers=auth).text)
                    def named_call(value, method, params=None):
                        named_headers = {"Authorization":"Bearer "+value,
                            "Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-06-18"}
                        message = {"jsonrpc":"2.0","id":9,"method":method}
                        if params is not None: message["params"] = params
                        return client.post(base+"/mcp",headers=named_headers,json=message)
                    self.assertIn("result",result(named_call(token,"initialize",{
                        "protocolVersion":"2025-06-18","capabilities":{},
                        "clientInfo":{"name":"isolated-cli","version":"1"}})))
                    tools = result(named_call(token,"tools/list"))["result"]["tools"]
                    self.assertEqual({tool["name"] for tool in tools},{
                        "operation_discover","operation_query","operation_execute","operation_job",
                        "operation_transfer","operation_configure"})
                    def named_read(value):
                        return named_call(value,"tools/call",{"name":"operation_query",
                               "arguments":{"operation":"fixture.list","parameters":{}}})
                    read = result(named_read(token))["result"]
                    self.assertFalse(read["isError"],read)
                    self.assertIn("isolated-read-fixture",read["content"][0]["text"])
                    rotated = client.post(web+"/operator/ai-clients",headers=auth,
                           data={"csrf":create_csrf,"command":"rotate","client_id":client_id})
                    self.assertEqual(rotated.status_code,200)
                    new = re.search(pattern,rotated.text)
                    self.assertIsNotNone(new)
                    self.assertEqual(new.group(1),client_id)
                    self.assertEqual(named_read(token).status_code,401)
                    self.assertFalse(result(named_read(new.group()))["result"]["isError"])
                    revoked = client.post(web+"/operator/ai-clients",headers=auth,
                         data={"csrf":create_csrf,"command":"revoke","client_id":client_id},
                         follow_redirects=False)
                    self.assertEqual(revoked.status_code,303)
                    self.assertEqual(named_read(new.group()).status_code,401)

                    init = client.post(base+"/mcp", headers=headers, json={"jsonrpc":"2.0","id":1,
                        "method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},
                        "clientInfo":{"name":"operator-spoof","version":"1"}}})
                    self.assertIn("result", result(init))
                    if init.headers.get("mcp-session-id"):
                        headers["Mcp-Session-Id"] = init.headers["mcp-session-id"]
                    self.assertEqual(client.post(base+"/mcp", headers=headers,
                        json={"jsonrpc":"2.0","method":"notifications/initialized"}).status_code,202)
                    ask = result(client.post(base+"/mcp", headers=headers, json={"jsonrpc":"2.0","id":2,
                        "method":"tools/call","params":{"name":"operation_execute","arguments":{
                          "operation":"fixture.create","parameters":{"body":{"number":1}}}}}))["result"]
                    self.assertTrue(ask["isError"], ask)
                    job = json.loads(ask["content"][0]["text"])["job_id"]
                    self.assertEqual(effects, [])
                    runtime = PolicyRuntime(state)
                    self.assertIsNotNone(runtime.queue.status(LEGACY_HTTP,job))
                    approvals = client.get(web+"/operator/approvals", headers=auth)
                    self.assertEqual(approvals.status_code,200)
                    self.assertIn(job,approvals.text)
                    csrf = re.search(r'name="csrf" value="([^"]+)"',approvals.text)
                    self.assertIsNotNone(csrf, approvals.text)
                    accepted = client.post(web+"/operator/approvals",headers=auth,
                       data={"csrf":csrf.group(1),"command":"decide","job_id":job,"decision":"approve"},
                       follow_redirects=False)
                    self.assertEqual(accepted.status_code,303,accepted.text)
                    until(lambda: runtime.queue.status(LEGACY_HTTP,job)["state"]=="completed")
                    self.assertEqual(effects,[{"number":1}])
                    time.sleep(1.2)
                    self.assertEqual(len(effects),1)
                    self.assertEqual(runtime.queue.approved_for(CE_OPERATOR),[])
            finally:
                if proxy is not None:
                    proxy.shutdown(); proxy_thread.join(3); proxy.server_close()
                for process in processes:
                    process.terminate()
                    try: process.wait(5)
                    except subprocess.TimeoutExpired:
                        process.kill(); process.wait()
                for log in logs: log.close()
                provider.shutdown(); thread.join(3); provider.server_close()



if __name__ == "__main__":
    unittest.main()
