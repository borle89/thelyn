"""Exercise browser OIDC with a fake provider. No real identity provider is contacted."""
import base64
from contextlib import closing
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_oidc import WebOIDC
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class WebOIDCTest(unittest.TestCase):
    def test_browser_flow_only_after_setup_and_only_for_linked_operator(self):
        issuer = "https://provider.invalid"
        callback = "https://commander.invalid/oidc/callback"
        seen = []

        def upstream(url, fields=None, credentials=None):
            if url.endswith("/.well-known/openid-configuration"):
                return dict(issuer=issuer, authorization_endpoint=issuer + "/authorize",
                            token_endpoint=issuer + "/token", jwks_uri=issuer + "/keys")
            if url.endswith("/keys"):
                return {"keys": []}
            seen.append((fields, credentials))
            return {"id_token": "fixture-" + fields["code"], "access_token": "fixture"}

        def validate(token, keys, actual_issuer, client, nonce, access):
            self.assertEqual((actual_issuer, client, access), (issuer, "web-client", "fixture"))
            self.assertEqual(nonce, nonces[-1])
            return {"iss": issuer, "sub": token.removeprefix("fixture-")}

        nonces = []
        oidc = WebOIDC(issuer, "web-client", "linked", callback, "test-secret",
                       request=upstream, validate=validate)
        with TemporaryDirectory() as work:
            store = WebBootstrap(work)
            first = store.initialize()
            auth = BootstrapOperatorAuth(store)
            with make_server("127.0.0.1", 0, {"operations": []}, operator=auth, bootstrap=store, oidc=oidc) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()

                def call(path, *, cookie=None, fields=None, password=None):
                    headers = {}
                    if cookie:
                        headers["Cookie"] = cookie
                    if password:
                        headers["Authorization"] = "Basic " + base64.b64encode(("operator:" + password).encode()).decode()
                    if fields:
                        headers["Content-Type"] = "application/x-www-form-urlencoded"
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                        conn.request("POST" if fields else "GET", path,
                                     urlencode(fields) if fields else None, headers)
                        response = conn.getresponse()
                        return response.status, response.getheaders(), response.read()

                def begin(code):
                    status, headers, _ = call("/oidc/login")
                    self.assertEqual(status, 303)
                    heads = dict(headers)
                    flow_cookie = heads["Set-Cookie"].split(";", 1)[0]
                    params = parse_qs(urlsplit(heads["Location"]).query)
                    self.assertEqual(params["redirect_uri"], [callback])
                    self.assertEqual(params["code_challenge_method"], ["S256"])
                    nonces.append(params["nonce"][0])
                    return "/oidc/callback?" + urlencode(dict(state=params["state"][0], code=code)), flow_cookie

                try:
                    self.assertEqual(call("/oidc/login")[0], 404)
                    self.assertNotIn(b"/oidc/login", call("/")[2])
                    self.assertTrue(store.complete_setup(first, "fresh-local-password"))
                    self.assertIn(b"/oidc/login", call("/")[2])
                    path, flow = begin("linked")
                    self.assertEqual(call(path)[0], 403)
                    status, headers, _ = call(path, cookie=flow)
                    self.assertEqual(status, 303)
                    session = next(v for k, v in headers if k == "Set-Cookie" and "commander_web" in v)
                    for attr in ("Secure", "HttpOnly", "SameSite=Lax"):
                        self.assertIn(attr, session)
                    value = session.split(";", 1)[0]
                    self.assertEqual(call("/operator/audit", cookie=value)[0], 200)
                    self.assertEqual(call(path, cookie=flow)[0], 403)
                    # Pocket ID echoes the granted scope along with the authorization code.
                    pocket, pocket_flow = begin("linked")
                    pocket += "&" + urlencode(dict(iss=issuer, scope="openid"))
                    exchanges = len(seen)
                    self.assertEqual(call(pocket + "&scope=profile", cookie=pocket_flow)[0], 403)
                    self.assertEqual(call(pocket + "&scope=", cookie=pocket_flow)[0], 403)
                    self.assertEqual(call(pocket.replace("scope=openid", "scope=openid&extra=1"),
                                          cookie=pocket_flow)[0], 403)
                    self.assertEqual(call(pocket.replace("iss=" + urlencode({"x": issuer})[2:],
                                                        "iss=https%3A%2F%2Fwrong.invalid"),
                                          cookie=pocket_flow)[0], 403)
                    self.assertEqual(len(seen), exchanges)
                    self.assertEqual(call(pocket, cookie=pocket_flow)[0], 303)
                    self.assertNotIn("scope", seen[-1][0])
                    self.assertEqual(seen[-1][1], ("web-client", "test-secret"))
                    self.assertIn("code_verifier", seen[-1][0])
                    wrong, wrong_flow = begin("unlinked")
                    self.assertEqual(call(wrong, cookie=wrong_flow)[0], 403)
                    self.assertEqual(call("/oidc/logout", cookie=value, fields={"csrf":"wrong"})[0], 403)
                    self.assertEqual(call("/oidc/logout", cookie=value, fields={"csrf":auth.csrf})[0], 303)
                    self.assertEqual(call("/operator/audit", cookie=value)[0], 401)
                    self.assertEqual(call("/operator/audit", password="fresh-local-password")[0], 200)
                finally:
                    server.shutdown()
                    thread.join(3)


    def test_signed_id_token_rejects_wrong_audience_nonce_and_authorized_party(self):
        try:
            import jwt
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError:
            self.skipTest("Optional web-oidc package is not installed")
        import json
        from time import time
        from homelab_commander.web_oidc import _claims

        issuer = "https://provider.invalid"
        key = ec.generate_private_key(ec.SECP256R1())
        jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
        jwk.update(kid="test-key", use="sig", alg="ES256")
        keys = {"keys": [jwk]}
        base = dict(iss=issuer, aud="web-client", sub="linked", nonce="matching-nonce",
                    iat=int(time()) - 1, exp=int(time()) + 60)
        def sign(extra, signer=key):
            return jwt.encode(dict(base, **extra), signer, algorithm="ES256", headers={"kid": "test-key"})
        def validate(token):
            return _claims(token, keys, issuer, "web-client", "matching-nonce", None)
        self.assertEqual(validate(sign({}))["sub"], "linked")
        for extra in ({"aud": "wrong"}, {"nonce": "wrong"}, {"aud": ["web-client", "other"]},
                      {"azp": "other"}, {"iss": "https://other.invalid"}):
            with self.subTest(extra=extra), self.assertRaises((jwt.InvalidTokenError, ValueError)):
                validate(sign(extra))
        with self.assertRaises(jwt.InvalidSignatureError):
            validate(sign({}, ec.generate_private_key(ec.SECP256R1())))
