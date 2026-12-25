"""Authenticated HTTP policy UI with real semantic queue and continuation."""
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import io
import json
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.api_tools import bindings
from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
from homelab_commander.policy_resolver import configured_resolver
from homelab_commander.semantic_approvals import ContinuationError, SemanticApprovalQueue
from homelab_commander.server import Server
from homelab_commander.targets import target_tool
from homelab_commander.tools import Tool
from homelab_commander.web_policy import PolicyPages
from homelab_commander.web_ui import OperatorAuth, make_server


OPERATOR=Actor("operator:fixture",Role.OPERATOR)
CLIENT=Actor("client:fixture",Role.EXTERNAL)


class PolicyWebTests(unittest.TestCase):
    def test_complete_category_apply_is_atomic_and_preserves_forbidden_preference(self):
        from homelab_commander.action_policy import CATEGORIES
        from homelab_commander.web_policy import RULES
        category, actions = next((key, rows) for key, rows in CATEGORIES.items() if len(rows) >= 2)
        actions = tuple(actions)
        first, second = actions[:2]
        before = self.store.snapshot()
        initial = {action: before.policy.preference(action).ask for action in actions}

        def form(revision):
            result = {"command": "category-preferences", "category": category, "revision": str(revision)}
            for action in actions:
                result["row:" + action] = "1"
                result["ask:" + action] = "1" if initial[action] else "0"
            return result

        candidate = form(before.revision)
        # Even if a client supplies an ask value while forbidding an action,
        # ordinary approval preference must remain the previous saved value.
        candidate["ask:" + first] = "0" if initial[first] else "1"
        candidate["forbid:" + first] = "1"
        candidate["ask:" + second] = "0" if initial[second] else "1"
        self.assertEqual(self.web(RULES, candidate, csrf=False)[0], 403)
        self.assertEqual(self.web(RULES, candidate)[0], 303)
        applied = self.store.snapshot()
        self.assertEqual(applied.revision, before.revision + 1)
        self.assertTrue(applied.policy.preference(first).forbidden)
        self.assertEqual(applied.policy.preference(first).ask, initial[first])
        self.assertEqual(applied.policy.preference(second).ask, not initial[second])
        self.assertEqual(applied.pause_until, before.pause_until)

        self.assertEqual(self.web(RULES, candidate)[0], 409)
        invalid = form(applied.revision)
        del invalid["row:" + first]
        self.assertEqual(self.web(RULES, invalid)[0], 400)
        self.assertEqual(self.store.snapshot().revision, applied.revision)
        restore = form(applied.revision)
        del restore["ask:" + first]
        self.assertEqual(self.web(RULES, restore)[0], 303)
        restored = self.store.snapshot()
        self.assertFalse(restored.policy.preference(first).forbidden)
        self.assertEqual(restored.policy.preference(first).ask, initial[first])

        rendered = self.pages.rules("fixture", "en")
        self.assertEqual(rendered.count("data-policy-category"), len(CATEGORIES))
        self.assertIn('data-policy-ask type="radio"', rendered)
        self.assertIn('data-policy-prohibition type="checkbox"', rendered)
        self.assertLess(rendered.index('id="approval-pause"'), rendered.index('class="policy-category"'))
        self.assertNotIn("Forbidden overrides every ordinary approval", rendered)

    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder=Path(self.temp.name)
        self.now=100
        self.store=PolicyStore(folder/"policy.sqlite",clock=lambda:self.now)
        self.queue=SemanticApprovalQueue(folder/"approval.sqlite",clock=lambda:self.now)
        self.calls=[]
        def execute(args):
            self.calls.append(args["action"])
            return json.dumps({"executed":True})
        tool=Tool("proxmox_guest_power","Fixture",{
            "type":"object","properties":{"action":{"enum":["start"]},"token":{"type":"string"}},
            "required":["action","token"],"additionalProperties":False},execute,read_only=False,
            validate_arguments=lambda args:args=={"action":"start","token":"fixture-secret"})
        tool=target_tool(tool,"proxmox",{"lab":{"endpoint":"not-used"}})
        self.registry={tool.name:tool}
        self.binding=next(iter(bindings(self.registry).values()))
        self.operator_file=folder/"operator"
        self.operator_file.write_text("test-operator-key")
        self.operator=OperatorAuth(self.operator_file)
        self.guard=InvocationPolicy(DecisionAdapter(self.store),CLIENT,configured_resolver())
        self.mcp=Server(None,registry=self.registry,audit=io.StringIO(),
                        local_tools=frozenset(self.registry),local_writes=frozenset(self.registry),
                        invocation_policy=self.guard,semantic_approval_queue=self.queue)
        self.mcp.handle({"jsonrpc":"2.0","id":0,"method":"initialize","params":{
            "protocolVersion":"2025-06-18","capabilities":{},
            "clientInfo":{"name":"fixture","version":"1"}}})
        self.mcp.handle({"jsonrpc":"2.0","method":"notifications/initialized"})
        self.pages=PolicyPages(self.store,self.queue,OPERATOR,
                               continue_job=self.mcp.resume_semantic_approval)
        self.server=make_server("127.0.0.1",0,{"operations":[]},operator=self.operator,
                                policy_pages=self.pages)
        self.thread=threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown(); self.thread.join(3); self.server.server_close()

    def web(self,path,fields=None,*,auth=True,de=False,csrf=True):
        headers={"Authorization":"Bearer test-operator-key"} if auth else {}
        if de:
            headers["Cookie"]="commander_web_lang=de"
        if fields is not None:
            headers["Content-Type"]="application/x-www-form-urlencoded"
            fields={"csrf":self.operator.csrf if csrf else "wrong",**fields}
        conn=HTTPConnection("127.0.0.1",self.server.server_port,timeout=3)
        try:
            conn.request("GET" if fields is None else "POST",path,
                         body=urlencode(fields) if fields is not None else None,headers=headers)
            response=conn.getresponse()
            return response.status,response.read().decode(),response.getheader("Location")
        finally:
            conn.close()

    def park(self):
        result=self.mcp.handle({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
            "name":self.binding.tool,"arguments":{"operation":self.binding.id,
            "parameters":{"target":"lab","action":"start","token":"fixture-secret"}}}})["result"]
        return json.loads(result["content"][0]["text"])["job_id"]

    def test_rules_auth_csrf_bulk_individual_and_labels(self):
        path="/operator/policy"
        self.assertEqual(self.web(path,auth=False)[0],401)
        self.assertEqual(self.web(path,{"command":"category-ask","revision":0,"category":"containers","ask":"0"},auth=False)[0],401)
        self.assertEqual(self.web(path,{"command":"category-ask","revision":0,"category":"containers","ask":"0"},csrf=False)[0],403)
        status,body,_=self.web(path,de=True)
        self.assertEqual(status,200)
        for label in ("Mit Rückfrage","Ohne Rückfrage","Verboten","Regeln","Freigaben","Shell &amp; Skripte"):
            self.assertIn(label,body)
        self.assertEqual(body.count('<details class="policy-category" id="policy-'),10)
        fields={"command":"category-ask","revision":0,"category":"containers","ask":"0"}
        self.assertEqual(self.web(path,fields)[0],303)
        self.assertFalse(self.store.snapshot().policy.preference("container.start").ask)
        self.assertEqual(self.web(path,fields)[0],409)
        self.assertEqual(self.web(path,{"command":"action-ask","revision":1,"action":"container.start","ask":"1"})[0],303)
        self.assertIn("Benutzerdefiniert",self.web(path,de=True)[1])
        self.assertEqual(self.web(path,{"command":"action-forbidden","revision":2,
                                       "action":"container.stop","forbidden":"1"})[0],303)
        body=self.web(path,de=True)[1].split('id="policy-action-container.stop"')[1].split('<div class="policy-action"')[0]
        self.assertIn("disabled",body)
        self.assertIn(" checked",body)
        self.assertEqual(self.web(path,{"command":"action-forbidden","revision":3,"action":"container.stop"})[0],303)
        pref=self.store.snapshot().policy.preference("container.stop")
        self.assertFalse(pref.ask); self.assertFalse(pref.forbidden)

    def test_reset_restores_canonical_defaults_only(self):
        from homelab_commander.action_policy import ActionPolicy, ACTIONS, Decision
        path = "/operator/policy"
        job = self.park()
        original = self.store.snapshot()
        custom = self.store.set_action(OPERATOR, original.revision, "container.start", ask=False)
        custom = self.store.set_action(OPERATOR, custom.revision, "container.stop", forbidden=True)
        custom = self.store.start_pause(OPERATOR, custom.revision, 900)
        fields = {"command":"reset-preferences", "revision":str(custom.revision)}
        self.assertIn("Reset to defaults", self.web(path)[1])
        self.assertIn("Auf Standard zurücksetzen", self.web(path, de=True)[1])
        self.assertEqual(self.web(path, fields, auth=False)[0],401)
        self.assertEqual(self.web(path, fields, csrf=False)[0],403)
        self.assertEqual(self.web(path, {**fields,"revision":str(original.revision)})[0],409)
        self.assertEqual(self.web(path, {**fields,"ask":"0"})[0],400)
        with self.assertRaises(PermissionError):
            self.store.reset_preferences(CLIENT, custom.revision)
        self.assertEqual(self.store.snapshot(),custom)
        self.assertEqual(self.web(path, fields)[0],303)
        result = self.store.snapshot()
        self.assertEqual(result.revision, custom.revision+1)
        self.assertEqual(result.policy.to_json(), ActionPolicy().to_json())
        self.assertEqual(result.pause_until, custom.pause_until)
        self.assertEqual(result.policy.decide(()), Decision.WITHOUT_ASKING)
        self.assertEqual(result.policy.decide(("container.start",)), Decision.ASK_FIRST)
        self.assertTrue(all(not result.policy.preference(action).forbidden for action in ACTIONS))
        self.assertEqual(self.queue.status(CLIENT, job)["state"],"waiting")
        self.assertEqual(self.calls,[])
        self.assertEqual(self.web(path, fields)[0],409)

    def test_pause_preview_confirm_stop(self):
        path="/operator/policy"
        self.assertEqual(self.web(path,{"command":"pause-preview","revision":0,"custom":"00:00"})[0],400)
        status,body,_=self.web(path,{"command":"pause-preview","revision":0,"custom":"00:30"})
        self.assertEqual(status,200)
        self.assertIn("Calculated end time",body)
        self.assertIn('value="1800"',body)
        self.assertIsNone(self.store.snapshot().pause_until)
        preset_form = body.split('class="policy-pause-presets"')[1].split('</form>')[0]
        for value in ("15", "60", "240"):
            self.assertIn(f'name="preset" value="{value}"', preset_form)
        css = self.web("/style.css")[1]
        self.assertIn(".policy-pause-presets { display:flex; flex-wrap:wrap; gap:.55rem; }", css)
        self.assertEqual(self.web(path,{"command":"pause-start","revision":0,"duration":"1800"})[0],303)
        self.assertEqual(self.store.snapshot().pause_until,1900)
        self.assertIn("Active until",self.web(path)[1])
        self.assertEqual(self.web(path,{"command":"pause-stop","revision":1})[0],303)
        self.assertIsNone(self.store.snapshot().pause_until)
        self.assertIn("No active pause",self.web(path)[1])

    def test_pending_card_authenticated_approve_deny_continuation(self):
        job=self.park()
        path="/operator/approvals"
        self.assertEqual(self.web(path,auth=False)[0],401)
        status,body,_=self.web(path,de=True)
        self.assertEqual(status,200)
        self.assertIn('id="approval-'+job+'"',body)
        self.assertIn("Freigaben (1)",body)
        self.assertIn("proxmox:lab",body)
        self.assertIn("Freigeben",body)
        self.assertIn("Ablehnen",body)
        self.assertIn("[redacted]",body)
        self.assertNotIn("fixture-secret",body)
        with self.assertRaises(ContinuationError):
            self.queue.details(CLIENT,job)
        fields={"command":"decide","job_id":job,"decision":"approve"}
        self.assertEqual(self.web(path,fields,csrf=False)[0],403)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.web(path,fields)[0],303)
        self.assertEqual(self.calls,["start"])
        self.assertEqual(self.queue.status(CLIENT,job)["state"],"completed")
        self.assertNotIn("Freigaben (1)",self.web(path,de=True)[1])
        self.assertEqual(self.web(path,fields)[0],409)
        job2=self.park()
        self.assertEqual(self.web(path,{"command":"decide","job_id":job2,"decision":"deny"})[0],303)
        self.assertEqual(self.queue.status(CLIENT,job2)["state"],"denied")
        self.assertEqual(self.calls,["start"])


if __name__=="__main__":
    unittest.main()
