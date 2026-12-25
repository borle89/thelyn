import asyncio
import json
import time
import unittest

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from homelab_commander.http_oidc import OidcSettings, OidcTokenVerifier
from homelab_commander.http_oidc_bridge import CatalogGate

ISSUER = "https://issuer.example"
RESOURCE = "https://mcp.example/mcp"
CLIENT = "private-site"


class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.key = key
        pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        pub.update(kid="sample",use="sig",alg="RS256")
        def fetch(url):
            if url == ISSUER + "/.well-known/openid-configuration":
                return {"issuer":ISSUER,"id_token_signing_alg_values_supported":["RS256"],"jwks_uri":ISSUER+"/jwks"}
            self.assertEqual(url,ISSUER+"/jwks")
            return {"keys":[pub]}
        self.verifier = OidcTokenVerifier(OidcSettings(ISSUER,RESOURCE,("read:catalog",),CLIENT),fetch_json=fetch)

    def signed(self, typ="at+jwt", **overrides):
        now=int(time.time())
        claims=dict(iss=ISSUER,aud=[RESOURCE],exp=now+120,iat=now,sub=CLIENT,client_id=CLIENT,scope="read:catalog",jti="test")
        claims.update(overrides)
        return jwt.encode(claims,self.key,algorithm="RS256",headers={"kid":"sample","typ":typ})

    async def test_token_claims(self):
        self.assertIsNotNone(await self.verifier.verify_token(self.signed()))
        for params in ({"typ":"JWT"},{"iss":"https://other.example"},{"aud":"https://other.example"},
                       {"client_id":"some-other-client"},{"scope":"write:catalog"},{"exp":0}):
            self.assertIsNone(await self.verifier.verify_token(self.signed(**params)))
        self.assertIsNone(await self.verifier.verify_token("foobar"))

    async def test_execution_permission_is_explicit(self):
        async def handler(scope, receive, send):
            from starlette.responses import Response
            return await Response("dispatched")(scope, receive, send)
        gate = CatalogGate(self.verifier, "operator", handler, handler, "commander:invoke")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate.dispatch),
                                     base_url="https://mcp.example") as http:
            body = {"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"fictional_write"}}
            async def post(token, payload):
                return await http.post("/mcp", headers={"Authorization":"Bearer "+token}, json=payload)
            self.assertEqual((await post(self.signed(), body)).status_code,403)
            token = self.signed(scope="read:catalog commander:invoke")
            self.assertEqual((await post(token,body)).text,"dispatched")
            self.assertEqual((await post(token,{**body, "method":"anything"})).status_code,403)
            self.assertEqual((await post(self.signed(scope="commander:invoke"),body)).status_code,401)

    async def test_catalog_isolated_from_operator(self):
        seen=[]
        async def operator(scope,receive,send):
            seen.append("operator")
            from starlette.responses import Response
            return await Response("operator")(scope,receive,send)
        async def catalog(scope,receive,send):
            seen.append("catalog")
            self.assertFalse(any(k in (b"authorization", b"mcp-session-id") for k,v in scope["headers"]))
            body=await receive()
            self.assertIn(json.loads(body["body"])["method"],("tools/list","tools/call"))
            from starlette.responses import Response
            return await Response("catalog")(scope,receive,send)
        gate=CatalogGate(self.verifier,"old-operator-token",operator,catalog)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate.dispatch),base_url="https://mcp.example") as http:
            def message(method, **params):
                return {"jsonrpc":"2.0","id":1,"method":method,"params":params}
            sid={"Authorization":"Bearer "+self.signed(),"Mcp-Session-Id":"old-operator-session"}
            self.assertEqual((await http.post("/mcp",json=message("tools/list"))).status_code,401)
            self.assertEqual((await http.post("/mcp",headers=sid,json=message("tools/list"))).text,"catalog")
            self.assertEqual((await http.post("/mcp",headers=sid,json=message("tools/call",name="operation_discover"))).text,"catalog")
            for denied in ("operation_query", "operation_execute", "api_catalog"):
                self.assertEqual((await http.post("/mcp",headers=sid,json=message("tools/call",name=denied))).status_code,403)
            self.assertEqual((await http.post("/mcp",headers=sid,json=[message("tools/list")])).status_code,403)
            self.assertEqual((await http.delete("/mcp",headers=sid)).status_code,405)
            self.assertEqual((await http.post("/mcp",headers={"Authorization":"Bearer old-operator-token"},json=message("tools/call",name="operation_execute"))).text,"operator")
        self.assertEqual(seen,["catalog","catalog","operator"])



class EmbeddedWebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_configured_kuma_inbox_auth_receipt_and_deduplication(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from homelab_commander.webhooks import Inbox, Route, Settings, embedded_receiver

        with TemporaryDirectory() as work:
            settings = Settings(Path(work) / "inbox.sqlite", {
                "kuma": Route(4096, "bearer", "test-ref", "X-Commander-Signature", "X-Commander-Delivery"),
                "not-public": Route(4096, None, None, "X-Commander-Signature", "X-Commander-Delivery"),
            })
            app = embedded_receiver(settings, "mcp.example", resolve=lambda ref: "fixture-webhook-secret")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="https://mcp.example") as http:
                body = {"monitor": {"name": "Private test service"}, "heartbeat": {"status": 0}, "msg": "down"}
                self.assertEqual((await http.post("/webhooks/kuma", json=body)).status_code, 401)
                self.assertEqual((await http.post("/webhooks/not-public", json=body)).status_code, 404)
                headers = {"Authorization": "Bearer fixture-webhook-secret", "X-Commander-Delivery": "fixture-1"}
                self.assertEqual((await http.post("/webhooks/kuma", json=body,
                                                headers={**headers, "Host": "wrong.example"})).status_code, 404)
                self.assertEqual((await http.get("/webhooks/kuma", headers=headers)).status_code, 405)
                self.assertEqual((await http.post("/webhooks/kuma", content=b"a" * 4097,
                                                headers=headers)).status_code, 413)
                accepted = await http.post("/webhooks/kuma", json=body, headers=headers)
                self.assertEqual(accepted.status_code, 202)
                second = await http.post("/webhooks/kuma", json=body, headers=headers)
                self.assertEqual(second.status_code, 200)
                self.assertEqual(second.json()["receipt"], accepted.json()["receipt"])
                self.assertEqual((await http.post("/webhooks/kuma", json={"msg": "changed"},
                                                headers=headers)).status_code, 409)
                result = Inbox(settings.inbox).list("kuma", 0, 10)
                self.assertEqual(len(result["events"]), 1)
                self.assertNotIn("Private test service", str(result))
                self.assertNotIn("fixture-webhook-secret", accepted.text)


    async def test_saved_routes_reload_without_restarting_embedded_receiver(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from homelab_commander.webhooks import CONFIG, load_settings, embedded_receiver

        with TemporaryDirectory() as work:
            config = Path(work) / "routes.json"
            inbox = str(Path(work) / "inbox.sqlite")
            env = {CONFIG: str(config)}
            def write(routes):
                candidate = config.with_suffix(".new")
                candidate.write_text(json.dumps({"inbox": inbox, "routes": routes}))
                candidate.chmod(0o600)
                candidate.replace(config)
            write({})
            read = lambda: load_settings(env, allow_empty=True)
            app = embedded_receiver(read(), "mcp.example", reload_settings=read,
                                    resolve=lambda ref: "fixture-webhook-secret")
            headers = {"Authorization": "Bearer fixture-webhook-secret"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="https://mcp.example") as http:
                self.assertEqual((await http.post("/webhooks/new", json={}, headers=headers)).status_code, 404)
                write({"new":{"auth":{"kind":"bearer","credential_ref":"fixture-ref"},
                              "monitoring":{"source_format":"generic"}}})
                self.assertEqual((await http.post("/webhooks/new", json={})).status_code, 401)
                self.assertEqual((await http.post("/webhooks/new", json={}, headers=headers)).status_code, 202)
                write({"new":{}})
                self.assertEqual((await http.post("/webhooks/new", json={}, headers=headers)).status_code, 404)
                write({})
                self.assertEqual((await http.post("/webhooks/new", json={}, headers=headers)).status_code, 404)


if __name__ == "__main__":
    unittest.main()
