"""Named external client metadata and authenticated operator management."""
from http.client import HTTPConnection
from pathlib import Path
import re
import html
import json
import shlex
import tomllib
import tempfile
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.ai_clients import AiClients,ClientRegistryError
from homelab_commander.policy_runtime import Actor,Role
from homelab_commander.policy_startup import PolicyRuntime,child_context
from homelab_commander.web_ui import OperatorAuth,make_server


OPERATOR=Actor("operator:fixture",Role.OPERATOR)
EXTERNAL=Actor("client:fixture",Role.EXTERNAL)


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.runtime=PolicyRuntime(self.root/"state")
        self.clients=self.runtime.clients

    def test_endpoint_address_defaults_and_optional_public(self):
        from homelab_commander.web_ai_clients import endpoint_defaults, normalize_endpoint
        self.assertEqual(endpoint_defaults({"COMMANDER_HTTP_AUTHORITY":"192.168.10.5:18449"}),
                         ("https://192.168.10.5:18449/mcp",""))
        self.assertEqual(endpoint_defaults({"COMMANDER_HTTP_AUTHORITY":"public.example.com"}),("",""))
        self.assertEqual(endpoint_defaults({"HOMELAB_COMMANDER_AI_LOCAL_MCP_URL":"http://192.0.2.3:8080",
                                            "HOMELAB_COMMANDER_AI_PUBLIC_MCP_URL":"https://public.example.com"}),
                         ("http://192.0.2.3:8080/mcp","https://public.example.com/mcp"))
        for bad in ("https://user:password@example.com", "https://example.com/other", "https://example.com/mcp?q=x"):
            with self.assertRaises(ValueError):
                normalize_endpoint(bad)

    def test_endpoint_metadata_validation_and_defaults(self):
        from homelab_commander.web_ai_clients import endpoint_defaults, normalize_endpoint
        self.assertEqual(normalize_endpoint("https://[2001:db8::1]:8443/"),
                         "https://[2001:db8::1]:8443/mcp")
        self.assertEqual(normalize_endpoint("http://localhost:8080/mcp/"),
                         "http://localhost:8080/mcp")
        for bad in ("ftp://example.com/mcp", "https://example.com:invalid/mcp",
                    "https://example.com/mcp#fragment", "https://example.com/mcp extra"):
            with self.subTest(address=bad), self.assertRaises(ValueError):
                normalize_endpoint(bad)
        self.assertEqual(endpoint_defaults({"HOMELAB_COMMANDER_AI_LOCAL_MCP_URL":"invalid",
                                            "HOMELAB_COMMANDER_AI_PUBLIC_MCP_URL":"https://remote.example/mcp/"}),
                         ("", "https://remote.example/mcp"))
        self.assertEqual(endpoint_defaults({"COMMANDER_HTTP_AUTHORITY":"localhost:8443"}),
                         ("https://localhost:8443/mcp", ""))

    def test_cli_setup_examples_use_configured_addresses_and_no_token(self):
        from homelab_commander.web_ai_clients import AiClientPages
        local = "http://localhost:18449/mcp"
        public = "https://remote.example.invalid/mcp"
        self.clients.save_endpoints(OPERATOR, local, public)
        pages = AiClientPages(self.clients, OPERATOR)
        _, token = self.clients.create_token(OPERATOR, "fixture")
        page = pages.page("csrf", "en", section="command-line")
        self.assertNotIn(token, page)
        self.assertIn("Localhost refers to the client machine", page)
        self.assertIn("Saved addresses do not verify connectivity", page)
        for name, url in (("local", local), ("public", public)):
            def value(client):
                match = re.search(r'<textarea readonly id="' + name + '-' + client
                                  + r'" rows="4">(.*?)</textarea>', page, re.S)
                self.assertIsNotNone(match)
                return html.unescape(match.group(1))
            config = tomllib.loads(value("codex"))["mcp_servers"]["thelyn"]
            self.assertEqual(config, {"url": url, "bearer_token_env_var": "THELYN_CODEX_TOKEN"})
            args = shlex.split(value("claude"))
            self.assertEqual(args[:4], ["claude", "mcp", "add-json", "thelyn"])
            self.assertEqual(json.loads(args[4]), {"type": "http", "url": url,
                             "headers": {"Authorization": "Bearer ${THELYN_CLAUDE_TOKEN}"}})
            self.assertEqual(args[5:], ["--scope", "user"])
        self.assertIn('data-copy-input="local-codex"', page)
        self.assertIn('value="create-token"', page)
        german = pages.page("csrf", "de", section="command-line")
        self.assertIn("Gespeicherte Adressen bestätigen keine Verbindung", german)
        self.assertIn("CLI-Einrichtung", german)
        self.clients.save_endpoints(OPERATOR, local, "")
        local_page = pages.page("csrf", "en", section="command-line")
        self.assertIn('id="local-codex"', local_page)
        self.assertNotIn('id="public-codex"', local_page)
        self.clients.save_endpoints(OPERATOR, "", "")
        empty_page = pages.page("csrf", "en", section="command-line")
        self.assertNotIn('id="local-codex"', empty_page)
        self.assertIn("Local MCP address not configured", empty_page)

    def test_hash_only_stable_identity_rotate_revoke_restart(self):
        client_id,token=self.clients.create_token(OPERATOR,"Codex CLI")
        actor=self.clients.authenticate_token(token)
        self.assertEqual(actor,Actor("ai:"+client_id,Role.EXTERNAL))
        self.assertNotIn(token.encode(),self.clients.path.read_bytes())
        self.assertNotIn("verifier",self.clients.list(OPERATOR)[0])
        reopened=AiClients(self.clients.path)
        self.assertEqual(reopened.authenticate_token(token),actor)
        new=reopened.rotate_token(OPERATOR,client_id)
        self.assertIsNone(self.clients.authenticate_token(token))
        self.assertEqual(self.clients.authenticate_token(new),actor)
        self.assertNotIn(new.encode(),self.clients.path.read_bytes())
        self.assertEqual(self.clients.active_tokens(),[actor])
        data=self.runtime.child_env({},actor,registered_client=True)
        self.assertEqual(child_context(data)[1],actor)
        self.assertTrue(reopened.revoke(OPERATOR,client_id))
        self.assertFalse(reopened.revoke(OPERATOR,client_id))
        self.assertFalse(self.clients.active(actor))
        self.assertIsNone(self.clients.authenticate_token(new))
        with self.assertRaises(ValueError):
            child_context(self.runtime.child_env({},actor,registered_client=True))
        with self.assertRaises(ClientRegistryError):
            reopened.rotate_token(OPERATOR,client_id)

    def test_explicit_oidc_mapping_and_revocation(self):
        class Verified:
            claims={"iss":"https://issuer.example"}
            client_id="app"
            subject="sub"
        self.assertIsNone(self.clients.resolve_oidc(Verified()))
        cid=self.clients.register_oidc(OPERATOR,"Remote",issuer="https://issuer.example",
                                      oauth_client="app",subject="sub")
        actor=self.clients.resolve_oidc(Verified())
        self.assertEqual(actor,Actor("ai:"+cid,Role.EXTERNAL))
        with self.assertRaises(ClientRegistryError):
            self.clients.register_oidc(OPERATOR,"duplicate",issuer="https://issuer.example",
                                       oauth_client="app",subject="sub")
        self.assertTrue(self.clients.revoke(OPERATOR,cid))
        self.assertIsNone(self.clients.resolve_oidc(Verified()))
        replacement=self.clients.register_oidc(OPERATOR,"Remote new",issuer="https://issuer.example",
                                      oauth_client="app",subject="sub")
        self.assertNotEqual(replacement,cid)
        self.assertFalse(self.clients.active(actor))

    def test_external_actor_cannot_manage(self):
        for call in (lambda:self.clients.create_token(EXTERNAL,"test"),
                     lambda:self.clients.list(EXTERNAL),
                     lambda:self.clients.revoke(EXTERNAL,"a"*32),
                     lambda:self.clients.rotate_token(EXTERNAL,"a"*32),
                     lambda:self.clients.register_oidc(EXTERNAL,"test",issuer="x",oauth_client="y",subject="z")):
            with self.assertRaises(ClientRegistryError):call()
        self.assertEqual(self.clients.list(OPERATOR),[])

    def test_real_existing_web_auth_and_one_time_display(self):
        config=self.root/"operator";config.write_text("test-operator-key")
        operator=OperatorAuth(config)
        with make_server("127.0.0.1",0,{"operations":[]},operator=operator,
                         **self.runtime.web_kwargs(OPERATOR,manage_clients=True)) as server:
            thread=threading.Thread(target=server.serve_forever);thread.start()
            try:
                def web(fields=None,auth=True,csrf=True,path="/operator/ai-clients",location=False):
                    headers={"Authorization":"Bearer test-operator-key"} if auth else {}
                    if fields is not None:
                        headers["Content-Type"]="application/x-www-form-urlencoded"
                        fields={"csrf":operator.csrf if csrf else "wrong",**fields}
                    conn=HTTPConnection("127.0.0.1",server.server_port,timeout=3)
                    try:
                        conn.request("GET" if fields is None else "POST",path,
                                     headers=headers,body=urlencode(fields) if fields else None)
                        res=conn.getresponse();result=(res.status,res.read().decode(),res.getheader("Cache-Control"))
                        return (*result,res.getheader("Location")) if location else result
                    finally:conn.close()
                self.assertEqual(web(auth=False)[0],401)
                self.assertEqual(web({"command":"create-token","label":"Codex"},csrf=False)[0],403)
                status,body,cache=web({"command":"create-token","label":"Codex"})
                self.assertEqual(status,200)
                self.assertEqual(cache,"no-store")
                token=re.search(r"thelyn_[0-9a-f]{32}\.[A-Za-z0-9_-]{43}",body).group()
                actor=self.clients.authenticate_token(token)
                self.assertIsNotNone(actor)
                self.assertNotIn(token,web()[1])
                self.assertIn("Codex",web()[1])
                _,body,_=web({"command":"rotate","client_id":actor.identity[3:]})
                new=re.search(r"thelyn_[0-9a-f]{32}\.[A-Za-z0-9_-]{43}",body).group()
                self.assertIsNone(self.clients.authenticate_token(token))
                self.assertEqual(self.clients.authenticate_token(new),actor)
                self.assertEqual(web({"command":"revoke","client_id":actor.identity[3:]})[0],303)
                self.assertIsNone(self.clients.authenticate_token(new))
                self.assertIn("Revoked",web()[1])
                self.assertEqual(web({"command":"register-oidc","label":"Remote",
                                      "issuer":"https://issuer.example","oauth_client":"app","subject":"sub"})[0],303)
                self.assertIn("Remote",web()[1])
                page=web()[1]
                self.assertIn("Public MCP address not configured", page)
                self.assertNotIn("New token client", page)
                settings_path="/operator/mcp-settings"
                settings=web(path=settings_path)[1]
                for marker in ('id="endpoint-settings"', 'id="system"',
                               'href="/operator/audit"', 'href="/operator/history"', 'href="/operator/system/uninstall"'):
                    self.assertIn(marker,settings)
                # Account and language controls moved from system settings
                # into the operator menu and the dedicated personal page.
                self.assertNotIn('id="language"', settings)
                self.assertNotIn('id="users"', settings)
                account_menu=re.search(r'<details class="account-menu".*?</details>', settings, re.S)
                self.assertIsNotNone(account_menu)
                for marker in ('href="/operator/account"', 'href="/language?lang=de"',
                               'href="/language?lang=en" aria-current="true"', 'id="thelyn-theme"'):
                    self.assertIn(marker, account_menu.group())
                self.assertEqual(web(path="/operator/account",auth=False)[0],401)
                account_status,account,_=web(path="/operator/account")
                self.assertEqual(account_status,200)
                self.assertIn('id="account"', account)
                self.assertIn("The existing operator access is active.", account)
                self.assertNotIn('id="endpoint-settings"', account)
                self.assertIn('action="/operator/mcp-settings"',settings)
                self.assertIn('name="local"',settings)
                self.assertIn('name="public"',settings)
                self.assertNotIn('href="/operator/settings"', settings)
                alias=web(path="/operator/settings")[1]
                self.assertIn('action="/operator/mcp-settings"',alias)
                self.assertEqual(web(path=settings_path,auth=False)[0],401)
                self.assertIn('href="/operator/mcp-settings#endpoint-settings"',page)
                self.assertNotIn('name="local"',page)
                self.assertNotIn('name="public"',page)
                self.assertNotIn('value="save-endpoints"',page)
                save={"command":"save-endpoints","local":"https://192.0.2.10:18449","public":""}
                before=self.clients.endpoints(OPERATOR)
                self.assertEqual(web(save,location=True)[3],"/operator/mcp-settings#endpoint-settings")
                self.assertEqual(self.clients.endpoints(OPERATOR),before)
                self.assertEqual(web(save,csrf=False,path=settings_path)[0],403)
                self.assertEqual(web({"command":"create-token","label":"Wrong form"},path=settings_path)[0],400)
                status,_,_,location=web(save,path=settings_path,location=True)
                self.assertEqual((status,location),(303,"/operator/mcp-settings#endpoint-settings"))
                self.assertIn("https://192.0.2.10:18449/mcp",web()[1])
                self.assertEqual(web({"command":"save-endpoints","local":"https://192.0.2.10:18449/mcp",
                                      "public":"https://mcp.example.com"},path=settings_path)[0],303)
                self.assertEqual(AiClients(self.clients.path).endpoints(OPERATOR),
                                 ("https://192.0.2.10:18449/mcp", "https://mcp.example.com/mcp"))
                self.assertIn('value="https://mcp.example.com/mcp"',web(path=settings_path)[1])
                for section in ("chat-applications","command-line","api"):
                    status,page,cache=web(path="/operator/ai-clients/"+section)
                    self.assertEqual(status,200)
                    self.assertEqual(cache,"no-store")
                    self.assertIn("https://192.0.2.10:18449/mcp",page)
                    self.assertIn("https://mcp.example.com/mcp",page)
                    self.assertIn("New token client",page)
                    self.assertNotIn('name="local"',page)
                    self.assertNotIn('name="public"',page)
                    self.assertIn('href="/operator/mcp-settings#endpoint-settings"',page)
                    self.assertNotIn(new,page)
                self.assertEqual(web(path="/operator/ai-clients/api",auth=False)[0],401)
                self.assertEqual(web({"command":"save-endpoints","local":"https://name:secret@example.com",
                                      "public":""},path=settings_path)[0],400)
                self.assertIn("https://mcp.example.com/mcp",web()[1])
                self.assertEqual(web(path="/operator/ai-clients/copy.js")[0],200)

                status,page,cache=web()
                self.assertEqual((status,cache),(200,"no-store"))
                self.assertIn("Type: token &middot; Status: Revoked",page)
                self.assertIn("Type: oidc &middot; Status: Active",page)
                self.assertIn("<summary>Client details</summary>",page)
                self.assertIn("Client ID: "+actor.identity[3:],page)
                self.assertIn("Fixed-token clients do not need this form.",web(path="/operator/ai-clients/chat-applications")[1])
                self.assertIn("Active means registered, not necessarily connected.",page)
                self.assertIn('class="danger-button"',page)
                self.assertNotIn(new,page)
                self.assertNotIn(token,page)

            finally:server.shutdown();thread.join(3)


class ClientAttributionTests(unittest.TestCase):
    def setUp(self):
        import json
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.runtime=PolicyRuntime(self.root/"state")
        self.cid,self.token=self.runtime.clients.create_token(OPERATOR,"Codex CLI")
        self.actor=self.runtime.clients.authenticate_token(self.token)
        self.audit=self.root/"audit.jsonl"
        self.history=self.root/"history.sqlite"
        access=self.root/"operator"
        access.write_text("test-operator-key")
        self.web=make_server("127.0.0.1",0,{"operations":[]},operator=OperatorAuth(access),
                             audit_path=self.audit,history_store_path=self.history,
                             **self.runtime.web_kwargs(OPERATOR,manage_clients=True))
        thread=threading.Thread(target=self.web.serve_forever)
        thread.start()
        self.addCleanup(self.web.server_close)
        self.addCleanup(thread.join,3)
        self.addCleanup(self.web.shutdown)

    def request(self, path, *, auth=True):
        conn=HTTPConnection("127.0.0.1",self.web.server_port,timeout=5)
        try:
            conn.request("GET",path,headers={"Authorization":"Bearer test-operator-key"} if auth else {})
            res=conn.getresponse()
            return res.status,res.read().decode(),res.getheader("Cache-Control")
        finally:
            conn.close()

    def test_real_mcp_audit_reaches_history_and_named_filter(self):
        from homelab_commander.audit import FileSink
        from homelab_commander.server import Server, configured_registry
        from homelab_commander.history_store import Store
        from homelab_commander.history_worker import cycle
        reg=configured_registry({})
        sink=FileSink(str(self.audit))
        server=Server(None,self.actor.identity,registry=reg,audit=sink,
                      local_tools=frozenset(reg),invocation_policy=self.runtime.bind(self.actor,{}),
                      semantic_approval_queue=self.runtime.queue)
        try:
            server.handle({"jsonrpc":"2.0","id":0,"method":"initialize","params":{
                "protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}})
            server.handle({"jsonrpc":"2.0","method":"notifications/initialized"})
            reply=server.handle({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                "name":"operation_query","arguments":{"operation":"core.commander_info","parameters":{}}}})
            self.assertFalse(reply["result"]["isError"],reply)
            # Older retained audit fixture whose client is no longer in the registry.
            sink.emit({"event":"tools/call","identity":"ai:"+"f"*32,
                       "tool":"operation_query","outcome":"ok"})
        finally:
            sink.close()
        store=Store(self.history)
        env={"HOMELAB_COMMANDER_AUDIT_FILE":str(self.audit)}
        report=cycle(store,environ=env,read=lambda _:self.fail("Unexpected infrastructure call"))
        self.assertEqual(report["sources"]["audit"],"available")
        rows,_=store.page({})
        self.assertTrue(any(row["actor"]==self.actor.identity and row["outcome"]=="ok" for row in rows),rows)
        self.assertEqual(cycle(store,environ=env,read=lambda _:self.fail("Unexpected infrastructure call"))["inserted"],0)
        self.assertIn("Codex CLI",self.request("/operator/audit")[1])
        unknown=self.request("/operator/history?actor=ai%3A"+"f"*32)[1]
        self.assertIn("Unidentified connection",unknown)
        self.assertNotIn("ai:"+"f"*32,unknown)
        status,body,cache=self.request("/operator/history?actor=Codex%20CLI")
        self.assertEqual((status,cache),(200,"no-store"))
        self.assertIn("Codex CLI",body)
        self.assertNotIn(self.actor.identity,body)
        from html import escape
        event = next(row["event"] for row in rows if row["actor"]==self.actor.identity and row["outcome"]=="ok")
        self.assertIn(escape(event),body)
        self.assertNotIn(self.token,body)
        self.assertNotIn(self.token,self.audit.read_text())
        self.assertEqual(self.request("/operator/history",auth=False)[0],401)
        # Fixture simulates a registry name change; persisted History keeps the stable ID.
        with self.runtime.clients._connect() as db:
            db.execute("UPDATE ai_clients SET label=? WHERE id=?",("Renamed Client",self.cid))
        self.runtime.clients.revoke(OPERATOR,self.cid)
        body=self.request("/operator/history?actor=Renamed%20Client")[1]
        self.assertIn("Renamed Client (revoked)",body)
        self.assertNotIn(self.actor.identity,body)
        self.assertTrue(any(row["actor"]==self.actor.identity for row in store.page({})[0]))

    def test_history_filter_resolves_both_oidc_actor_aliases(self):
        from types import SimpleNamespace
        from homelab_commander.http_mcp_identity import external_actor
        from homelab_commander.audit import FileSink
        from homelab_commander.history_store import Store
        from homelab_commander.history_worker import cycle
        identity = SimpleNamespace(claims={"iss":"https://issuer.example"}, client_id="client", subject="subject")
        legacy = external_actor(identity).identity
        registered = self.runtime.clients.register_oidc(OPERATOR, "Shared OIDC", issuer=identity.claims["iss"],
                                                       oauth_client="client", subject="subject")
        canonical = "ai:" + registered
        sink = FileSink(str(self.audit))
        try:
            for actor,event in ((canonical,"canonical-fixture"),(legacy,"legacy-fixture"),(self.actor.identity,"other-fixture")):
                sink.emit({"event":event,"identity":actor,"tool":"operation_query","outcome":"ok"})
        finally:
            sink.close()
        store=Store(self.history)
        cycle(store,environ={"HOMELAB_COMMANDER_AUDIT_FILE":str(self.audit)},read=lambda _:self.fail("Unexpected read"))
        result, cursor = store.page({"actor":"Shared OIDC"},actor_ids=(canonical,legacy),limit=1)
        self.assertEqual(len(result),1)
        self.assertIsNotNone(cursor)
        second, _ = store.page({"actor":"Shared OIDC"},actor_ids=(canonical,legacy),limit=1,cursor=cursor)
        self.assertEqual({result[0]["actor"],second[0]["actor"]},{canonical,legacy})
        from homelab_commander.history import select
        rows,_=store.page({})
        direct,_=select(rows,{"actor":"Shared OIDC"},actor_ids=(canonical,legacy))
        self.assertEqual({row["actor"] for row in direct},{canonical,legacy})
        status,body,_=self.request("/operator/history?actor=Shared%20OIDC")
        self.assertEqual(status,200)
        self.assertIn("canonical-fixture",body)
        self.assertIn("legacy-fixture",body)
        self.assertNotIn("other-fixture",body)
        self.assertNotIn(canonical,body)
        self.assertNotIn(legacy,body)

    def queue_file(self, raw):
        from base64 import b64encode
        from homelab_commander.approvals import params_digest
        from homelab_commander.policy_runtime import Request,Scope
        params={"target":"agent.fixture","path":"/tmp/fixture",
                "content_base64":b64encode(raw).decode("ascii")}
        req=Request(self.actor,Scope.CONNECTED_SYSTEM,"host-agent.file_write","agent.fixture",
                    params_digest(params),("file.change",))
        return self.runtime.queue.park(req,params),params

    def test_approval_disclosure_exact_pending_file_only(self):
        raw=b"<script>fixture</script>\nsecret-example"
        job,params=self.queue_file(raw)
        uri="/operator/approvals/content?job="+job
        status,page,_=self.request("/operator/approvals")
        self.assertEqual(status,200)
        self.assertIn("Codex CLI",page)
        self.assertNotIn(self.actor.identity,page)
        self.assertIn("Show content",page)
        self.assertNotIn("content_base64",page)
        self.assertNotIn("secret-example",page)
        self.assertNotIn(params["content_base64"],page)
        self.assertEqual(self.request(uri,auth=False)[0],401)
        status,page,cache=self.request(uri)
        self.assertEqual((status,cache),(200,"no-store"))
        self.assertIn("&lt;script&gt;fixture&lt;/script&gt;",page)
        self.assertNotIn("<script>fixture</script>",page)
        self.assertIn("secret-example",page)
        self.assertIn(f"{len(raw)} bytes",page)
        self.runtime.queue.decide(OPERATOR,job,approve=True)
        self.assertEqual(self.request(uri)[0],404)
        binary_job,_=self.queue_file(b"\x00\xff")
        status,page,_=self.request("/operator/approvals/content?job="+binary_job)
        self.assertEqual(status,200)
        self.assertIn("Binary or non-text content",page)
        self.assertIn("2 bytes",page)
        self.runtime.queue.decide(OPERATOR,binary_job,approve=False)
        self.assertEqual(self.request("/operator/approvals/content?job="+binary_job)[0],404)


if __name__=="__main__":
    unittest.main()
