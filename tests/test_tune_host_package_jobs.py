"""Native package job bindings and authenticated Web admission."""
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import threading
import unittest
from unittest.mock import patch, Mock
from urllib.parse import urlencode

from homelab_commander import host_client, web_tune
from homelab_commander.api_tools import binding_category, bindings, discover
from homelab_commander.server import configured_registry
from homelab_commander.web_ui import OperatorAuth, make_server

JOB="0123456789abcdef0123456789abcdef"

class HostPackageJobsTests(unittest.TestCase):
    def test_gateway_exact_requests(self):
        params={"target":"agent.host","job_id":JOB,"action":"apply","all":False,"packages":["fixture"]}
        wire={"operation":"package_job",**{k:v for k,v in params.items() if k!="target"}}
        self.assertTrue(host_client._package_job_args(params))
        for bad in (dict(params, packages=["--option"]),dict(params,packages=["x","x"]),dict(params,all=True),dict(params,action="refresh"),dict(params,job_id="bad"),dict(params,operation="package_job_status")):
            self.assertFalse(host_client._package_job_args(bad))
        host_client._agent_operation(wire)
        with patch.object(host_client,"_resolve_outbound",return_value="host"), patch.object(host_client,"_gateway_call",side_effect=[{"status":"accepted","job_id":JOB},{"status":"applied","job_id":JOB}]) as gateway:
            self.assertEqual(host_client.package_job(**params)["status"],"accepted")
            self.assertEqual(host_client.package_job_status("agent.host",JOB)["status"],"applied")
            self.assertEqual(gateway.call_args_list[0].args,("host",wire))
        self.assertEqual(binding_category("host-agent","package_job",read_only=False),"operation_job")
        self.assertEqual(binding_category("host-agent","package_job_status",read_only=True),"operation_job")

    def test_native_paging_and_large_selected(self):
        names = [f"pkg{i:03}" for i in range(125)]
        params = {"target": "agent.host", "job_id": JOB, "action": "apply", "all": False, "packages": names}
        self.assertTrue(host_client._package_job_args(params))
        with patch.object(host_client, "_resolve_outbound", return_value="host"), \
             patch.object(host_client, "_gateway_call", return_value={"job_id": JOB, "status": "applied", "changes": [], "next_offset": None}) as gateway:
            host_client.package_job_status("agent.host", JOB)
            self.assertEqual(gateway.call_args.args[1], {"operation": "package_job_status", "job_id": JOB})
            host_client.package_job_status("agent.host", JOB, 100)
            self.assertEqual(gateway.call_args.args[1]["offset"], 100)
            web_tune.job_status("host", JOB, 100)
            self.assertEqual(gateway.call_args.args[1]["offset"], 100)
            for invalid in (-1, True, 1.5):
                with self.assertRaises(ValueError):
                    host_client.package_job_status("agent.host", JOB, invalid)

    def test_web_dispatch_never_direct_privilege(self):
        server=Mock()
        server.invoke_operator.return_value={"isError":False,"content":[{"type":"text","text":json.dumps({"status":"accepted","job_id":JOB})}]}
        # agent.host is explicitly assigned to another enrolled identity.
        # The Web selector must resolve the advertised collision fallback.
        rows = {"agent.host": {"target":"agent.host","transport":"outbound-agent","agent_id":"other"},
                "agent.host.fallback": {"target":"agent.host.fallback","transport":"outbound-agent","agent_id":"host"},
                "manual": {"target":"manual","transport":"outbound-agent","agent_id":"host"}}
        with patch.object(host_client,"_outbound_catalog",return_value=(rows,"available")):
            web_tune.start_package_job(server,"host",JOB,"selected",["fixture"])
            server.invoke_operator.assert_called_once_with("host-agent.package_job",{"target":"agent.host.fallback","job_id":JOB,"action":"apply","all":False,"packages":["fixture"]})
            with self.assertRaises(ValueError):
                web_tune.start_package_job(server,"host",JOB,"selected",[])
            server.invoke_operator.return_value={"isError":True}
            with self.assertRaises(ValueError):
                web_tune.start_package_job(server,"host",JOB,"all",[])
            with self.assertRaises(host_client.HostClientError):
                web_tune.start_package_job(server,"missing",JOB,"all",[])

    def test_package_discovery_offers_managed_ssh_and_native_targets(self):
        rows={"native":{"target":"native","transport":"outbound-agent","agent_id":"host","connection":"connected"},
              "ssh":{"target":"ssh","transport":"ssh"},
              "managed":{"target":"managed","transport":"managed-ssh"}}
        with TemporaryDirectory() as work:
            catalog=bindings(configured_registry({"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET":str(Path(work)/"fake.sock")}))
            with patch.object(host_client,"_outbound_catalog",return_value=(rows,"available")):
                for resource in ("package_check","package_candidates","package_job","package_job_status"):
                    result=discover(catalog,{"operation":"host-agent."+resource},lambda _:True)["operations"][0]
                    self.assertEqual(result["targets"],["managed", "native"])
                    self.assertEqual(result["target_details"],[rows["managed"], rows["native"]])

    def test_http_operator_and_exact_job(self):
        with TemporaryDirectory() as work:
            token=Path(work)/"credential";token.write_text("test-operator-key")
            operator=OperatorAuth(token)
            apply=Mock()
            worker=Mock(return_value=True)
            report={"status":"checked_cached","connection":"connected","evidence_state":"fresh",
                    "report":{"manager":"apt","packages":[{"name":"fixture","installed_version":"1","available_version":"2"}]}}
            with make_server("127.0.0.1",0,{"operations":[]},operator=operator,tune_actions=(lambda:["host"],lambda _ :report,lambda _:None),tune_package_apply=apply,tune_package_worker=worker) as server:
                thread=threading.Thread(target=server.serve_forever);thread.start()
                try:
                    def call(method,path,fields=None,auth=True):
                        headers={"Authorization":"Bearer test-operator-key"} if auth else {}
                        if fields is not None:headers["Content-Type"]="application/x-www-form-urlencoded"
                        c=HTTPConnection("127.0.0.1",server.server_port,timeout=3)
                        try:
                            c.request(method,path,body=urlencode(fields,doseq=True) if fields else None,headers=headers)
                            r=c.getresponse();return r.status,r.read().decode(),r.getheader("Location")
                        finally:c.close()
                    route="/operator/tune/job"
                    params={"csrf":operator.csrf,"target":"host","job":JOB,"mode":"selected","package":["fixture"]}
                    self.assertEqual(call("POST",route,params,auth=False)[0],401)
                    self.assertEqual(call("POST",route,dict(params,csrf="bad"))[0],403)
                    self.assertEqual(call("POST",route,dict(params,package=["--bad"]))[0],400)
                    apply.assert_not_called()
                    status, html, _=call("GET","/operator/tune?target=host")
                    self.assertEqual(status,200)
                    self.assertIn("Install selected updates",html)
                    self.assertIn("Check now",html)
                    self.assertIn('value="refresh"',html)
                    self.assertIn("Does not install updates",html)
                    worker.return_value=False
                    _,html,_=call("GET","/operator/tune?target=host")
                    self.assertIn("Native package worker unavailable",html)
                    self.assertNotIn("Install selected updates",html)
                    worker.return_value=True
                    status,_,location=call("POST",route,params)
                    self.assertEqual(status,303)
                    apply.assert_called_once_with("host",JOB,"selected",["fixture"])
                    with patch.object(web_tune,"job_status",return_value={"job_id":JOB,"status":"applied","changed":1,"changes":[{"name":"fixture","before":"1","after":"2","status":"applied"}]}):
                        status,html,_=call("GET",location)
                    self.assertEqual(status,200)
                    self.assertIn("Installed versions verified",html)
                    self.assertIn("fixture",html)
                finally:server.shutdown();thread.join(3)
