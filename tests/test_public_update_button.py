import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from threading import Thread
from http.client import HTTPConnection
from urllib.parse import urlencode

from homelab_commander import release_channels, public_update, web_tune_releases
from homelab_commander.web_ui import make_server, OperatorAuth
from homelab_commander.package_cli import self_update_operations


class PublicUpdateButtonTests(unittest.TestCase):
    def setUp(self):
        self.repo=patch.object(release_channels,"PUBLIC_RELEASE_REPOSITORY","example/thelyn")
        self.registry=patch.object(release_channels,"PUBLIC_REGISTRY_REPOSITORY","ghcr.io/example/thelyn")
        self.repo.start(); self.registry.start()
        self.addCleanup(self.repo.stop); self.addCleanup(self.registry.stop)
        self.latest={"tag":"v1.1.1-rc.2","version":"v1.1.1-rc.2"}
        self.status={"status":"fresh","commander":{"installed":"v1.1.1-rc.1","latest":self.latest,"newer":True}}
        self.channel={"status":"fresh","channel":"beta","versions":{"beta":self.latest,"stable":{"tag":"v1.1.0","version":"v1.1.0"}}}

    def render(self, status=None, channel=None, job=None, enabled=True):
        return web_tune_releases.render(status or self.status,"fixture",lambda en,de:en,
                channel_status=channel or self.channel,self_update=job,update_enabled=enabled)

    def test_exact_release_link_button_and_pending_status(self):
        page=self.render()
        self.assertIn('href="https://github.com/example/thelyn/releases/tag/v1.1.1-rc.2"',page)
        self.assertIn('action="/operator/tune/thelyn/update"',page)
        self.assertIn('name="version" value="v1.1.1-rc.2"',page)
        self.assertLess(page.index('release-update-inline'),page.index('Changelog'))
        for job in ("queued","running","busy"):
            page=self.render(job={"status":job})
            self.assertNotIn('release-update-inline',page)
            self.assertIn('Changelog',page)
        for channel in ({**self.channel,"status":"stale"},{**self.channel,"channel":"stable"}):
            self.assertNotIn('release-update-inline',self.render(channel=channel))
        self.assertNotIn('release-update-inline',self.render(enabled=False))
        self.assertNotIn('release-update-inline',self.render(status={**self.status,"commander":{**self.status["commander"],"newer":False}}))

    def test_authenticated_http_entry_point_no_action_on_read_or_channel_change(self):
        with tempfile.TemporaryDirectory() as work:
            secret=Path(work)/"key";secret.write_text("test-key")
            op=OperatorAuth(secret); calls=[]
            catalog={"operations":[{"id":"self-update.status","tool":"operation_job","read_only":True,"web_read":True}]}
            server=make_server("127.0.0.1",0,catalog,read=lambda args:{"status":"idle"},operator=op,
                    release_actions={"status":lambda:self.status,"refresh":lambda:None},
                    channel_actions={"status":lambda:self.channel,"save":lambda c:None},
                    core_update_action=lambda ch,ver:(calls.append((ch,ver)) or {"status":"queued"}))
            thread=Thread(target=server.serve_forever);thread.start()
            try:
                def request(method,path,form=None,auth=True):
                    c=HTTPConnection("127.0.0.1",server.server_port,timeout=4)
                    try:
                        headers={"Authorization":"Bearer test-key"} if auth else {}
                        if form:headers["Content-Type"]="application/x-www-form-urlencoded"
                        c.request(method,path,urlencode(form) if form else None,headers)
                        r=c.getresponse();return r.status,r.read().decode()
                    finally:c.close()
                path=web_tune_releases.UPDATE_PATH
                page=request("GET",web_tune_releases.PATH)[1]
                self.assertIn('release-update-inline',page)
                form={"csrf":op.csrf,"channel":"beta","version":self.latest["version"]}
                self.assertEqual(request("POST",path,form,auth=False)[0],401)
                self.assertEqual(request("POST",path,{**form,"csrf":"bad"})[0],403)
                self.assertEqual(request("POST","/operator/mcp-settings/channel",{"csrf":op.csrf,"channel":"beta"})[0],303)
                self.assertEqual(calls,[])
                self.assertEqual(request("POST",path,form)[0],303)
                self.assertEqual(calls,[("beta",self.latest["version"])])
            finally:
                server.shutdown();thread.join();server.server_close()

    def test_standard_queue_does_not_need_docker_socket_and_never_uses_browser_reference(self):
        with tempfile.TemporaryDirectory() as work:
            queue=Path(work)/"update.request"
            digest="sha256:"+"a"*64
            env={"HOMELAB_COMMANDER_SELF_UPDATE_QUEUE":str(queue),
                 "HOMELAB_COMMANDER_SELF_UPDATE_MODE":"standard-ce",
                 "HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY":"ghcr.io/example/thelyn"}
            submit=self_update_operations(env)["write"][0][2]
            with patch.object(public_update,"selected",return_value=("beta","v1.1.1-rc.2")), patch.object(public_update,"evidence",return_value={"http":{"digest":digest}}):
                self.assertEqual(submit("sha256:"+"b"*64)["status"],"failed_before_switch")
                self.assertFalse(queue.exists())
                self.assertEqual(submit(digest)["status"],"queued")
                self.assertEqual(json.loads(queue.read_text())["image"],"ghcr.io/example/thelyn@"+digest)
                self.assertEqual(submit(digest)["status"],"busy")
