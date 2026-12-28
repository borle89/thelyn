"""Header version evidence, personal settings and the native browser account menu."""
from contextlib import closing
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
import re
import shutil
import subprocess
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander import web_shell
from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server
from homelab_commander.web_header import versions


class HeaderBrowserTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = WebBootstrap(self.temp.name)
        start = self.store.initialize()
        self.assertTrue(self.store.complete_setup(start, "fixture-password", "operator"))
        self.operator = BootstrapOperatorAuth(self.store)
        self.cookie = self.operator.sessions.begin("operator").split(";",1)[0]
        self.channel = {"installed":"0.10.0","status":"fresh","channel":"stable",
                        "versions":{"stable":{"version":"0.11.0"},"beta":None}}
        self.snapshot = {"release_status":"fresh","items":[
            {"agent_id":"one","installed":"0.2.0","available":"0.2.0","newer":False,"connection":"connected"},
            {"agent_id":"two","installed":"0.1.0","available":"0.2.0","newer":True,"connection":"connected"}]}
        self.server = make_server("127.0.0.1",0,{"operations":[]},
            operator=self.operator,bootstrap=self.store,
            catalog_reader=lambda: {"operations":[]},channel_actions={"status": lambda:self.channel},
            release_actions={},agent_overview=lambda:self.snapshot)
        worker = threading.Thread(target=self.server.serve_forever)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join,3)
        self.addCleanup(self.server.shutdown)

    def call(self,path,form=None,*,auth=True,de=True):
        headers={"Accept":"text/html","Sec-Fetch-Mode":"navigate","Sec-Fetch-Dest":"document"}
        cookie=(self.cookie+"; " if auth else "")+("commander_web_lang=de" if de else "commander_web_lang=en")
        headers["Cookie"]=cookie
        if form is not None:
            headers["Content-Type"]="application/x-www-form-urlencoded"
        with closing(HTTPConnection("127.0.0.1",self.server.server_port,timeout=4)) as conn:
            conn.request("GET" if form is None else "POST",path,urlencode(form) if form is not None else None,headers)
            reply=conn.getresponse()
            return reply.status,reply.read().decode(),dict(reply.getheaders())

    def test_account_menu_and_system_split(self):
        status, html, _=self.call("/operator/mcp-settings")
        self.assertEqual(status,200)
        account=re.search(r'<details class="account-menu".*?</details>',html,re.S).group()
        self.assertIn("operator",account)
        self.assertIn('href="/operator/account"',account)
        self.assertIn("Einstellungen",account)
        self.assertIn("Darstellung",account)
        self.assertIn("Sprache",account)
        self.assertIn('href="/language?lang=en"',account)
        self.assertIn('href="/language?lang=de" aria-current="true"',account)
        self.assertIn('id="thelyn-theme"',account)
        self.assertIn('action="/logout"',account)
        self.assertIn('class="account-logout"',account)
        self.assertIn("Abmelden",account)
        self.assertNotIn('id="language"',html)
        self.assertNotIn('id="users"',html)
        self.assertEqual(html.count('id="thelyn-theme"'),1)
        self.assertIn('src="/account-menu.js"',html)
        self.assertIn('id="endpoint-settings"',html)
        self.assertEqual(self.call("/operator/account",auth=False)[0],303)
        status, html, _=self.call("/operator/account")
        self.assertEqual(status,200)
        self.assertIn("Persönliche Einstellungen",html)
        self.assertIn('id="account"',html)
        self.assertNotIn('id="endpoint-settings"',html)
        self.assertEqual(self.call("/logout", {"csrf":"bad"})[0],403)
        self.assertEqual(self.call("/logout", {"csrf":self.operator.csrf})[0],303)
        self.assertEqual(self.call("/operator/account")[0],303)

    def test_version_evidence_and_menu_behavior(self):
        _, html, _=self.call("/operator/mcp-settings")
        header=re.search(r'<div class="header-versions">.*?</div>',html,re.S).group()
        self.assertIn("MCP 0.10.0",header)
        self.assertIn("Host-Agent Gemischt",header)
        self.assertIn("0.11.0",header)
        self.assertIn("0.1.0",header)
        self.assertEqual(header.count('class="version-dot update"'),2)
        self.assertIn('href="/operator/tune/thelyn"',header)
        self.assertIn('href="/operator/host-agents"',header)
        self.channel["versions"]["stable"]["version"]="0.10.0"
        self.snapshot["items"]=self.snapshot["items"][:1]
        _, html, _=self.call("/operator/mcp-settings")
        header=re.search(r'<div class="header-versions">.*?</div>',html,re.S).group()
        self.assertEqual(header.count('class="version-dot current"'),1)
        self.assertEqual(header.count('class="version-dot unknown"'),1)
        self.snapshot["items"][0]["installation"] = "complete"
        _, html, _=self.call("/operator/mcp-settings")
        header=re.search(r'<div class="header-versions">.*?</div>',html,re.S).group()
        self.assertEqual(header.count('class="version-dot current"'),2)
        self.channel["status"]="not_configured"
        self.snapshot["items"]=[]
        _, html, _=self.call("/operator/mcp-settings")
        header=re.search(r'<div class="header-versions">.*?</div>',html,re.S).group()
        self.assertEqual(header.count('class="version-dot unknown"'),2)
        self.assertIn("Host-Agent Keine",header)
        _, html, _=self.call("/",auth=False)
        self.assertNotIn('class="header-versions"',html)
        self.assertNotIn('id="account-menu"',html)
        _, script, _=self.call("/account-menu.js",auth=False)
        self.assertIn("menu.contains(event.target)",script)
        self.assertIn("event.key === 'Escape'",script)
        css=self.call("/style.css",auth=False)[1]
        self.assertIn(".account-popover",css)
        self.assertIn(".account-menu:not([open]) .account-popover { display:none; }",css)
        if shutil.which("node"):
            harness = r"""
const assert = require('node:assert/strict');
const inside = {}, outside = {}, listeners = {};
let focused = 0;
const menu = {open:true, contains: target => target === inside, querySelector: () => ({focus: () => focused++})};
global.document = {getElementById: () => menu, addEventListener: (name, fn) => {listeners[name] = fn;}};
eval(process.argv[1]);
listeners.click({target:inside}); assert.equal(menu.open,true);
listeners.click({target:outside}); assert.equal(menu.open,false);
menu.open=true; listeners.keydown({key:'Escape'}); assert.equal(menu.open,false); assert.equal(focused,1);
"""
            subprocess.run(["node","-e",harness,script],check=True,capture_output=True,timeout=10)

    def test_menu_icons_are_distinct(self):
        glyphs=("home","api","settings","chip","network","stethoscope","refresh","timeline","restore")
        self.assertEqual(len(set(web_shell.icon(g) for g in glyphs)),len(glyphs))


class HeaderEvidenceTest(unittest.TestCase):
    def test_partial_and_stale_agent_evidence_is_not_current(self):
        t=lambda en,de:en
        snap={"release_status":"fresh","items":[
            {"installed":"0.2.0","available":"0.2.0","newer":False,"connection":"connected"},
            {"installed":None,"available":None,"newer":None,"connection":"offline"}]}
        result=versions({},snap,"0.10.0",t,commander_route="/test")
        self.assertEqual(result[1][1:3],("0.2.0 + ?","unknown"))
        snap["items"]=[{"installed":"0.1.0","available":"0.2.0","newer":True,"connection":"connected"}]
        snap["release_status"]="stale"
        self.assertEqual(versions({},snap,"0.10.0",t,commander_route="/test")[1][2],"unknown")

