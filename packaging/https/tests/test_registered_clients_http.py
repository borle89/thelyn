"""Registered token and signed OIDC routes through the real HTTP proxy/Core child."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import Response

from homelab_commander.api_tools import bindings
from homelab_commander.http_oidc import OidcSettings,OidcTokenVerifier
from homelab_commander.http_oidc_bridge import CatalogGate
from homelab_commander.policy_http_runtime import IdentityRuntimeRoute
from homelab_commander.policy_startup import PolicyRuntime
from homelab_commander.policy_runtime import Actor,Role
from homelab_commander.server import configured_registry


class RegisteredHTTPTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_named_clients_revocation_and_worker(self):
        issuer="https://issuer.example";resource="https://mcp.example/mcp";client_id="fixture-app"
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        pub=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        pub.update(kid="sample",use="sig",alg="RS256")
        def fetch(url):
            if url==issuer+"/.well-known/openid-configuration":
                return {"issuer":issuer,"id_token_signing_alg_values_supported":["RS256"],
                        "jwks_uri":issuer+"/jwks"}
            return {"keys":[pub]}
        verifier=OidcTokenVerifier(OidcSettings(issuer,resource,("read:catalog",),client_id),fetch_json=fetch)
        def signed(subject="first",**override):
            now=int(time.time())
            claims=dict(iss=issuer,aud=[resource],exp=now+120,iat=now,sub=subject,
                        client_id=client_id,scope="read:catalog commander:invoke",jti="fixture")
            claims.update(override)
            return jwt.encode(claims,key,algorithm="RS256",headers={"kid":"sample","typ":"at+jwt"})
        effects=[]
        class Provider(BaseHTTPRequestHandler):
            def log_message(self,*_):pass
            def do_POST(self):
                effects.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                payload=b'{"ok":true}';self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(payload)));self.end_headers();self.wfile.write(payload)
        with tempfile.TemporaryDirectory() as work:
            folder=Path(work)
            runtime=PolicyRuntime(folder/"state")
            registry=runtime.clients
            operator=Actor("operator:fixture",Role.OPERATOR)
            cid,token=registry.create_token(operator,"Codex fixture")
            cli=registry.authenticate_token(token)
            remote_id=registry.register_oidc(operator,"Remote fixture",issuer=issuer,oauth_client=client_id,subject="first")
            remote=Actor("ai:"+remote_id,Role.EXTERNAL)
            server=ThreadingHTTPServer(("127.0.0.1",0),Provider)
            thread=threading.Thread(target=server.serve_forever);thread.start()
            try:
                cfg=folder/"rest.json"
                cfg.write_text(json.dumps({"fixture":{"url":f"http://127.0.0.1:{server.server_port}",
                    "resources":{"create":{"method":"POST","path":"/objects","body":True}}}}))
                env={k:v for k,v in os.environ.items()
                     if not k.startswith(("HOMELAB_COMMANDER_","COMMANDER_","_COMMANDER_"))}
                env["HOMELAB_COMMANDER_REST_CONFIG"]=str(cfg)
                binding=next(b for b in bindings(configured_registry(env)).values() if b.id=="fixture.create")
                security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                    allowed_hosts=["mcp.example"],allowed_origins=["https://mcp.example"])
                route=IdentityRuntimeRoute(runtime,env,security,client_registry=registry)
                async def legacy(scope,receive,send):
                    await Response("legacy")(scope,receive,send)
                gate=CatalogGate(verifier,"legacy-credential",legacy,legacy,"commander:invoke",
                         identity_handler=route.dispatch,identity_observer=route.observe,client_registry=registry)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate.dispatch),
                                             base_url="https://mcp.example") as http:
                    request={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                        "name":binding.tool,"arguments":{"operation":binding.id,
                        "parameters":{"body":{"number":1}}}}}
                    async def post(credential,payload=request):
                        return await http.post("/mcp",json=payload,headers={"Authorization":"Bearer "+credential,
                            "X-Commander-Role":"operator","Accept":"application/json, text/event-stream",
                            "MCP-Protocol-Version":"2025-06-18"})
                    self.assertEqual((await post(signed(iss="https://invalid.example"))).status_code,401)
                    self.assertEqual((await post(signed("unregistered"))).status_code,401)
                    self.assertEqual((await post(signed(scope="read:catalog"))).status_code,403)
                    self.assertEqual((await post("legacy-credential")).text,"legacy")
                    asked=await post(token)
                    self.assertEqual(asked.status_code,200,asked.text)
                    self.assertTrue(asked.json()["result"]["isError"])
                    job=json.loads(asked.json()["result"]["content"][0]["text"])["job_id"]
                    self.assertEqual(runtime.queue.status(cli,job)["state"],"waiting")
                    self.assertIsNone(runtime.queue.status(remote,job))
                    self.assertTrue(runtime.queue.decide(operator,job,approve=True))
                    # New bridge/worker instance, no remembered request lease.
                    restarted=IdentityRuntimeRoute(PolicyRuntime(folder/"state"),env,security,
                                                  client_registry=registry)
                    await restarted.continue_once()
                    self.assertEqual(effects,[{"number":1}])
                    self.assertEqual(runtime.queue.status(cli,job)["state"],"completed")
                    other=await post(signed(role="operator"))
                    remote_job=json.loads(other.json()["result"]["content"][0]["text"])["job_id"]
                    self.assertEqual(runtime.queue.status(remote,remote_job)["state"],"waiting")
                    self.assertTrue(runtime.queue.decide(operator,remote_job,approve=True))
                    self.assertTrue(registry.revoke(operator,remote_id))
                    await route.continue_once()
                    self.assertEqual(effects,[{"number":1}])
                    self.assertEqual((await post(signed())).status_code,401)
                    self.assertEqual(runtime.queue.status(remote,remote_job)["state"],"approved")
                    token2=registry.rotate_token(operator,cid)
                    self.assertEqual((await post(token)).status_code,401)
                    asked=await post(token2)
                    cli_job=json.loads(asked.json()["result"]["content"][0]["text"])["job_id"]
                    self.assertTrue(runtime.queue.decide(operator,cli_job,approve=True))
                    registry.revoke(operator,cid)
                    self.assertEqual((await post(token2)).status_code,401)
                    await restarted.continue_once()
                    self.assertEqual(effects,[{"number":1}])
                    self.assertEqual(runtime.queue.status(cli,cli_job)["state"],"approved")
            finally:
                server.shutdown();thread.join(3);server.server_close()
