"""HTTP identity seam exercised with signed tokens and actual MCP dispatcher."""
import io
import json
from pathlib import Path
import tempfile
import time
import unittest

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.responses import JSONResponse, Response

from homelab_commander.http_oidc import OidcSettings, OidcTokenVerifier
from homelab_commander.http_oidc_bridge import CatalogGate
from homelab_commander.policy_runtime import (
    Actor, DecisionAdapter, InvocationPolicy, PolicyStateError, PolicyStore, Role, Scope,
)
from homelab_commander.policy_resolver import configured_resolver, host_alias_resolver
from homelab_commander.server import Server
from homelab_commander.targets import current_target, target_tool
from homelab_commander.tools import Tool
from homelab_commander.api_tools import bindings


ISSUER = "https://issuer.example"
RESOURCE = "https://mcp.example/mcp"
CLIENT = "test-client"
OPERATOR = Actor("operator:fixture", Role.OPERATOR)


class AuthenticatedHttpMcpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        pub.update(kid="sample",use="sig",alg="RS256")
        def fetch(url):
            if url == ISSUER+"/.well-known/openid-configuration":
                return {"issuer":ISSUER,"id_token_signing_alg_values_supported":["RS256"],
                        "jwks_uri":ISSUER+"/jwks"}
            self.assertEqual(url,ISSUER+"/jwks")
            return {"keys":[pub]}
        self.verifier = OidcTokenVerifier(
            OidcSettings(ISSUER,RESOURCE,("read:catalog",),CLIENT),fetch_json=fetch)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = PolicyStore(Path(self.temp.name)/"policy.sqlite")
        self.seen = []
        self.calls = []
        self.legacy = []
        def effect(args):
            self.calls.append(current_target("proxmox")["node"])
            return json.dumps({"executed":True})
        tool = Tool("proxmox_guest_power","Fixture",{
            "type":"object","properties":{"action":{"enum":["start"]}},
            "required":["action"],"additionalProperties":False},effect,read_only=False,
            validate_arguments=lambda args: args == {"action":"start"})
        self.tool = target_tool(tool,"proxmox",{"alpha":{"node":"one"},"beta":{"node":"two"}})
        self.registry = {self.tool.name:self.tool}

    def signed(self, **overrides):
        now=int(time.time())
        claims=dict(iss=ISSUER,aud=[RESOURCE],exp=now+120,iat=now,sub="first",
                    client_id=CLIENT,scope="read:catalog commander:invoke",jti="fixture")
        claims.update(overrides)
        return jwt.encode(claims,self.key,algorithm="RS256",headers={"kid":"sample","typ":"at+jwt"})

    async def test_verified_identity_and_actual_mcp(self):
        async def legacy(scope,receive,send):
            self.legacy.append("legacy")
            await Response("legacy")(scope,receive,send)

        async def authenticated(actor,scope,receive,send):
            self.seen.append(actor)
            self.assertEqual(actor.role,Role.EXTERNAL)
            self.assertFalse(any(k==b"authorization" for k,v in scope["headers"]))
            # Disposable real MCP Server using the actual canonical binding.
            # The live bridge will need a per-identity session/process factory.
            guard=InvocationPolicy(DecisionAdapter(self.store),actor,configured_resolver())
            server=Server(None,registry=self.registry,audit=io.StringIO(),
                          local_tools=frozenset(self.registry),local_writes=frozenset(self.registry),
                          invocation_policy=guard)
            server.handle({"jsonrpc":"2.0","id":0,"method":"initialize","params":{
                "protocolVersion":"2025-06-18","capabilities":{},
                "clientInfo":{"name":"fixture","version":"1"}}})
            server.handle({"jsonrpc":"2.0","method":"notifications/initialized"})
            payload=json.loads((await receive())["body"])
            await JSONResponse(server.handle(payload))(scope,receive,send)

        gate=CatalogGate(self.verifier,"old-operator",legacy,legacy,"commander:invoke",
                         identity_handler=authenticated)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate.dispatch),
                                     base_url="https://mcp.example") as http:
            body={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                "name":next(iter(bindings(self.registry).values())).tool,"arguments":{"operation":"proxmox.proxmox_guest_power",
                "parameters":{"action":"start","target":"beta"}}}}
            async def post(token,payload=body):
                return await http.post("/mcp",json=payload,headers={"Authorization":"Bearer "+token,
                      "X-Commander-Identity":"operator:spoof","X-Commander-Role":"operator"})
            self.assertEqual((await post(self.signed(iss="https://evil.example"))).status_code,401)
            self.assertEqual((await post(self.signed(aud="https://evil.example"))).status_code,401)
            self.assertEqual((await post(self.signed(scope="read:catalog"))).status_code,403)
            self.assertEqual(self.seen,[])
            first=await post(self.signed(role="operator"))
            self.assertIn("approval required",first.json()["result"]["content"][0]["text"])
            self.assertEqual(self.calls,[])
            second=await post(self.signed(sub="second"))
            self.assertNotEqual(self.seen[0],self.seen[1])
            self.assertEqual(second.status_code,200)
            state=self.store.set_action(OPERATOR,0,"guest.start",ask=False)
            allow=await post(self.signed())
            self.assertFalse(allow.json()["result"]["isError"])
            self.assertEqual(self.calls,["two"])
            self.assertEqual(self.seen[0],self.seen[2])
            self.store.set_action(OPERATOR,state.revision,"guest.start",forbidden=True)
            deny=await post(self.signed())
            self.assertIn("operation forbidden",deny.json()["result"]["content"][0]["text"])
            self.assertEqual(self.calls,["two"])
            self.assertEqual((await post("old-operator")).text,"legacy")
            self.assertEqual(self.legacy,["legacy"])


if __name__=="__main__":
    unittest.main()
