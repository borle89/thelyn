"""Real private Core startup, shared policy/queue and authenticated Web fixture."""
import io
import json
from pathlib import Path
import tempfile
import threading
import subprocess
import sys
import os
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlencode

from homelab_commander.policy_runtime import Actor,Role
from homelab_commander.policy_startup import PolicyRuntime
from homelab_commander.server import configured_registry
from homelab_commander.api_tools import bindings
from homelab_commander.web_ui import OperatorAuth,make_server


CLIENT=Actor("client:fixture",Role.EXTERNAL)
OPERATOR=Actor("operator:fixture",Role.OPERATOR)


class RealStartupTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.runtime=PolicyRuntime(self.root/"state")
        self.effects=[]
        effects=self.effects
        class Provider(BaseHTTPRequestHandler):
            def log_message(self,*_): pass
            def do_POST(self):
                effects.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200);self.send_header("Content-Type","application/json")
                payload=b'{"ok":true}';self.send_header("Content-Length",str(len(payload)))
                self.end_headers();self.wfile.write(payload)
            def do_GET(self):
                self.send_response(200);self.send_header("Content-Type","application/json")
                payload=b'{"list":[]}';self.send_header("Content-Length",str(len(payload)))
                self.end_headers();self.wfile.write(payload)
        self.provider=ThreadingHTTPServer(("127.0.0.1",0),Provider)
        self.provider_thread=threading.Thread(target=self.provider.serve_forever)
        self.provider_thread.start()
        self.addCleanup(self.stop_provider)
        cfg=self.root/"rest.json"
        cfg.write_text(json.dumps({"fixture":{"url":f"http://127.0.0.1:{self.provider.server_port}",
            "resources":{"create":{"method":"POST","path":"/objects","body":True},
                         "list":{"method":"GET","path":"/objects"}}}}))
        self.env={k:v for k,v in os.environ.items()
                  if not k.startswith(("HOMELAB_COMMANDER_","COMMANDER_","_COMMANDER_"))}
        self.env["HOMELAB_COMMANDER_REST_CONFIG"]=str(cfg)
        self.binding=next(b for b in bindings(configured_registry(self.env)).values()
                          if b.id=="fixture.create")

    def stop_provider(self):
        self.provider.shutdown();self.provider_thread.join(3);self.provider.server_close()

    def call(self, operation="fixture.create", parameters=None, actor=CLIENT, *, role_claim=None):
        binding=next(b for b in bindings(configured_registry(self.env)).values()
                     if b.id==operation)
        messages=[
            {"jsonrpc":"2.0","id":0,"method":"initialize","params":{
                "protocolVersion":"2025-06-18","capabilities":{},
                "clientInfo":{"name":"operator:spoof","version":"1"}}},
            {"jsonrpc":"2.0","method":"notifications/initialized"},
            {"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                "name":binding.tool,"arguments":{"operation":operation,
                "parameters":parameters if parameters is not None else {"body":{"hello":"world"}}}}},
        ]
        run=subprocess.run([sys.executable,"-m","homelab_commander.policy_child"],
            env=self.runtime.child_env(self.env,actor),input="".join(json.dumps(m)+"\n" for m in messages),
            text=True,capture_output=True,timeout=12)
        self.assertEqual(run.returncode,0,run.stderr)
        return next(json.loads(l)["result"] for l in run.stdout.splitlines()
                    if json.loads(l).get("id")==1)

    def test_ordinary_entry_point_uses_configured_shared_state(self):
        from homelab_commander.policy_startup import STATE_ENV, LOCAL_STDIO
        env={**self.env, STATE_ENV:str(self.runtime.directory)}
        messages=[
            {"jsonrpc":"2.0","id":0,"method":"initialize","params":{
                "protocolVersion":"2025-06-18","capabilities":{},
                "clientInfo":{"name":"operator:spoof","version":"1"}}},
            {"jsonrpc":"2.0","method":"notifications/initialized"},
            {"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                "name":self.binding.tool,"arguments":{"operation":self.binding.id,
                "parameters":{"body":{"hello":"world"}}}}},
        ]
        run=subprocess.run([sys.executable,"-m","homelab_commander.server"],
            env=env,input="".join(json.dumps(m)+"\n" for m in messages),
            text=True,capture_output=True,timeout=12)
        self.assertEqual(run.returncode,0,run.stderr)
        result=next(json.loads(l)["result"] for l in run.stdout.splitlines()
                    if json.loads(l).get("id")==1)
        self.assertTrue(result["isError"])
        job=json.loads(result["content"][0]["text"])["job_id"]
        self.assertEqual(self.effects,[])
        self.assertIsNotNone(self.runtime.queue.status(LOCAL_STDIO,job))

    def test_real_private_child_and_web_approval_restart(self):
        read=self.call("fixture.list",{})
        self.assertFalse(read["isError"])
        ask=self.call()
        self.assertTrue(ask["isError"])
        job=json.loads(ask["content"][0]["text"])["job_id"]
        self.assertEqual(self.effects,[])
        # Re-open same runtime as separate Web process would; actual existing
        # HTTP operator auth and CSRF are checked by the production factory.
        web_runtime=PolicyRuntime(self.root/"state")
        config=self.root/"operator"
        config.write_text("test-operator-key")
        operator=OperatorAuth(config)
        with make_server("127.0.0.1",0,{"operations":[]},operator=operator,
                         **web_runtime.web_kwargs(OPERATOR,self.env)) as web:
            t=threading.Thread(target=web.serve_forever);t.start()
            try:
                def post(auth):
                    headers={"Content-Type":"application/x-www-form-urlencoded"}
                    if auth:headers["Authorization"]="Bearer test-operator-key"
                    conn=HTTPConnection("127.0.0.1",web.server_port,timeout=3)
                    try:
                        conn.request("POST","/operator/approvals",headers=headers,body=urlencode({
                            "csrf":operator.csrf,"command":"decide","job_id":job,"decision":"approve"}))
                        res=conn.getresponse();res.read();return res.status
                    finally:conn.close()
                self.assertEqual(post(False),401)
                self.assertEqual(post(True),303)
            finally:web.shutdown();t.join(3)
        self.assertEqual(web_runtime.queue.approved_for(CLIENT),[job])
        self.assertEqual(web_runtime.queue.approved_for(Actor("client:other",Role.EXTERNAL)),[])
        run=subprocess.run([sys.executable,"-m","homelab_commander.policy_child"],
            env=self.runtime.child_env(self.env,CLIENT,resume_job=job),text=True,
            input="",capture_output=True,timeout=12)
        self.assertEqual(run.returncode,0,run.stderr)
        self.assertEqual(self.effects,[{"hello":"world"}])
        self.assertEqual(self.runtime.queue.status(CLIENT,job)["state"],"completed")
        run=subprocess.run([sys.executable,"-m","homelab_commander.policy_child"],
            env=self.runtime.child_env(self.env,CLIENT,resume_job=job),text=True,
            input="",capture_output=True,timeout=12)
        self.assertEqual(run.returncode,1)
        self.assertEqual(len(self.effects),1)
        self.runtime.store.set_action(OPERATOR,0,"external.api",forbidden=True)
        self.assertIn("operation forbidden",self.call()["content"][0]["text"])
        self.assertEqual(len(self.effects),1)

    def test_trusted_operator_invocation_matches_registered_binding(self):
        from unittest.mock import patch
        from homelab_commander.server import Server
        registry=configured_registry(self.env)
        def bound(actor):
            return Server(None,registry=registry,audit=io.StringIO(),
                local_tools=frozenset(registry),local_writes=frozenset(registry),
                invocation_policy=self.runtime.bind(actor,self.env),
                semantic_approval_queue=self.runtime.queue)
        with patch.dict(os.environ,self.env,clear=True):
            self.assertIsNone(bound(CLIENT).invoke_operator(self.binding.id,{"body":{"a":1}}))
            self.assertFalse(bound(OPERATOR).invoke_operator(self.binding.id,{"body":{"a":1}})["isError"])
            self.assertEqual(self.effects,[{"a":1}])
            self.runtime.store.set_action(OPERATOR,0,"external.api",forbidden=True)
            self.assertTrue(bound(OPERATOR).invoke_operator(self.binding.id,{"body":{"a":2}})["isError"])
            self.assertEqual(self.effects,[{"a":1}])

    def test_ordinary_startup_does_not_consume_private_context(self):
        # Without the explicit policy-child entry point normal startup
        # does not activate the new policy by looking at environment markers.
        env=self.runtime.child_env(self.env,CLIENT)
        msg={"jsonrpc":"2.0","id":1,"method":"initialize","params":{
            "protocolVersion":"2025-06-18","capabilities":{},
            "clientInfo":{"name":"fixture","version":"1"}}}
        run=subprocess.run([sys.executable,"-m","homelab_commander.server"],env=env,
            input=json.dumps(msg)+"\n",text=True,capture_output=True,timeout=12)
        self.assertEqual(run.returncode,0)
        self.assertIn('"result"',run.stdout)
        self.assertEqual(self.runtime.queue.waiting(OPERATOR),[])


if __name__=="__main__":
    unittest.main()
