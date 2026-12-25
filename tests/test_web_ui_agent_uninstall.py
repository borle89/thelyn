from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.web_ui import OperatorAuth, make_server

class AgentUninstallWebTests(unittest.TestCase):
    def test_operator_uninstall_action_and_offline_command(self):
        with TemporaryDirectory() as work:
            token=Path(work)/"credential"; token.write_text("test-key")
            calls=[]
            def start(aid):
                calls.append(aid)
                return {"status":"pending","local_command":"sudo fixture-updater --system-uninstall abc"}
            def overview():
                return {"items":[{"agent_id":"fixture","connection":"offline","installed":None,"available":None,"newer":None}]}
            op=OperatorAuth(token)
            with make_server("127.0.0.1",0,{"operations":[]},operator=op,agent_overview=overview,
                             agent_uninstalls=(start,None)) as server:
                thread=threading.Thread(target=server.serve_forever);thread.start()
                try:
                    def call(method,path,fields=None,auth=True):
                        conn=HTTPConnection("127.0.0.1",server.server_port,timeout=3)
                        headers={"Authorization":"Bearer test-key"} if auth else {}
                        if fields:
                            headers["Content-Type"]="application/x-www-form-urlencoded"
                        try:
                            conn.request(method,path,body=urlencode(fields) if fields else None,headers=headers)
                            response=conn.getresponse();return response.status,response.read().decode()
                        finally:
                            conn.close()
                    path="/operator/host-agents"
                    status, overview_html = call("GET",path)
                    self.assertEqual(status,200)
                    self.assertIn('data-agent-uninstall-open', overview_html)
                    self.assertIn('<dialog aria-labelledby="agent-uninstall-title-fixture"', overview_html)
                    self.assertIn('Uninstall Host Agent: fixture', overview_html)
                    self.assertIn('data-agent-uninstall-cancel autofocus', overview_html)
                    self.assertIn('src="/operator/host-agents/uninstall.js"', overview_html)
                    self.assertNotIn('<dialog open', overview_html)
                    self.assertEqual(calls, [])
                    self.assertEqual(call("GET",path+"/uninstall.js",auth=False)[0],401)
                    self.assertIn("dialog.showModal()",call("GET",path+"/uninstall.js")[1])
                    form={"csrf":op.csrf,"agent_id":"fixture"}
                    self.assertEqual(call("POST",path+"/uninstall",form,False)[0],401)
                    self.assertEqual(call("POST",path+"/uninstall",dict(form,csrf="bad"))[0],403)
                    self.assertEqual(calls,[])
                    code,body=call("POST",path+"/uninstall",form)
                    self.assertEqual(code,200);self.assertEqual(calls,["fixture"])
                    self.assertIn("sudo fixture-updater",body)
                    self.assertIn("completion still pending",body)
                finally:
                    server.shutdown();thread.join(3)
