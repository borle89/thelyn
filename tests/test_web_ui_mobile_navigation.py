"""Check both desktop and mobile use the same served navigation."""
from contextlib import closing
from html.parser import HTMLParser
from http.client import HTTPConnection
from threading import Thread
import unittest
import shutil
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path
import re

from homelab_commander.web_ui import make_server


class Navigation(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nav_count = 0
        self.in_nav = False
        self.links = []
        self.buttons = {}
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        info = dict(attrs)
        ident = info.get("id")
        if tag == "nav":
            self.in_nav = ident == "primary-navigation"
            self.nav_count += 1
        if tag == "a" and self.in_nav:
            self.links.append(info["href"])
        if tag == "button" and ident:
            self.buttons[ident] = info
        if tag == "script":
            self.scripts.append(info.get("src"))

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = False


class MobileNavigationTest(unittest.TestCase):
    def test_trace_and_turnback_have_their_own_navigation(self):
        class ExistingOperator:
            csrf = "fixture-csrf"
            def valid(self, values):
                return values == ["Basic fixture"]

        from homelab_commander import web_turnback
        from homelab_commander.history_store import Store
        with TemporaryDirectory() as work:
            folder = Path(work)
            history = folder / "history.sqlite"
            Store(history).save_events([])
            with make_server("127.0.0.1", 0, {"operations": []},
                             operator=ExistingOperator(), history_store_path=str(history),
                             turnback=object()) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    def get(path):
                        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                            conn.request("GET", path, headers={"Authorization": "Basic fixture"})
                            response = conn.getresponse()
                            self.assertEqual(response.status, 200)
                            return response.read().decode()
                    for path in ("/operator/history/trace", "/operator/audit", "/operator/history"):
                        html = get(path)
                        nav = re.search(r'<nav id="primary-navigation".*?</nav>', html, re.S).group()
                        groups = re.findall(r'<details(?: open)?>.*?</details>', nav, re.S)
                        trace, = [group for group in groups if "<span>Trace</span>" in group]
                        self.assertTrue(trace.startswith("<details open>"))
                        self.assertEqual(re.findall(r'href="([^"]+)"', trace), [
                            "/operator/history/trace", "/operator/audit", "/operator/history"])
                        self.assertIn(f'href="{path}" aria-current="page"', trace)
                        for label in ("Analysis", "Audit-Log", "History"):
                            self.assertIn(f"<span>{label}</span>", trace)
                        infrastructure, = [g for g in groups if "<span>Infrastructure</span>" in g]
                        self.assertEqual(re.findall(r'href="([^"]+)"', infrastructure), ["/inventory"])
                        turnback, = [g for g in groups if "<span>Turnback</span>" in g]
                        self.assertEqual(re.findall(r'href="([^"]+)"', turnback), [
                            web_turnback.PATH + "#backups", web_turnback.PATH + "#recovery"])
                        self.assertIn("<span>Backups</span>", turnback)
                        self.assertIn("<span>Recovery</span>", turnback)
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_dashboard_links_and_responsive_assets(self):
        class ExistingOperator:
            def valid(self, values):
                return False

        with make_server("127.0.0.1", 0, {"operations": []}, operator=ExistingOperator(),
                         issue_agent_install=lambda name: "fixture only",
                         agent_updates=(lambda *_: {}, lambda *_: {}),
                         release_actions={}) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                def get(path):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                        conn.request("GET", path)
                        result = conn.getresponse()
                        return result.status, dict(result.getheaders()), result.read().decode()

                status, headers, body = get("/")
                self.assertEqual(status, 200)
                self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
                parsed = Navigation()
                parsed.feed(body)
                self.assertEqual(parsed.nav_count, 1)
                self.assertEqual(parsed.links, [
                    "/", "/operator/host-agents", "/operator/connections/ssh", "/operator/connections/external-mcp",
                    "/operator/connections/apis", "/webhooks", "/operator/approvals", "/operator/mcp-settings",
                    "/inventory", "/operator/audit", "/operator/history",
                    "/operator/triage/start", "/operator/triage", "/operator/tune/thelyn",
                ])
                self.assertNotIn("/operator/mcp-connections", parsed.links)
                self.assertEqual(parsed.buttons["mobile-nav-toggle"]["aria-controls"], "primary-navigation")
                self.assertEqual(parsed.buttons["mobile-nav-toggle"]["aria-expanded"], "false")
                self.assertEqual(parsed.buttons["mobile-nav-close"]["type"], "button")
                self.assertEqual(parsed.scripts, ["/theme.js", "/navigation.js", "/pwa/install.js"])
                status, headers, css = get("/style.css")
                self.assertEqual((status, headers["Content-Type"]), (200, "text/css; charset=utf-8"))
                self.assertIn(".mobile-nav-control { display: none; }", css)
                rules = css[css.index(".mobile-nav-control { display: none; }"):]
                self.assertIn("@media (max-width: 700px)", rules)
                self.assertIn("transform: translateX(-105%)", rules)
                self.assertIn(".sidebar #primary-navigation { display:grid; position:fixed", rules)
                self.assertIn("visibility:hidden; pointer-events:none; transition:none", rules)
                self.assertIn(".sidebar #primary-navigation[data-user-toggle] { transition:transform", rules)
                self.assertNotIn("[data-mobile-nav] #primary-navigation {", rules)
                self.assertIn("#primary-navigation[data-open] { transform:translateX(0)", rules)
                self.assertIn("prefers-reduced-motion: reduce", rules)
                self.assertIn("--paper:#18232c", rules)
                self.assertIn("background:var(--paper); color:var(--ink);", rules)
                self.assertNotIn('[data-theme="dark"] [data-mobile-nav] #primary-navigation', rules)
                status, headers, script = get("/navigation.js")
                self.assertEqual((status, headers["Content-Type"]), (200, "application/javascript; charset=utf-8"))
                self.assertIn("setOpen(false, true, true)", script)
                self.assertIn("link.getAttribute('href')", script)
                self.assertIn("time[data-local-time]", script)
                self.assertIn("second: '2-digit'", script)
                if shutil.which("node"):
                    harness = """
const assert=require('assert'), fs=require('fs'), vm=require('vm');
const events={}, windowEvents={};
function element(attributes={}) {
  const values=new Map(Object.entries(attributes));
  const local={};
  return {
    setAttribute:(name,value)=>values.set(name,String(value)),
    getAttribute:name=>values.get(name),
    hasAttribute:name=>values.has(name),
    toggleAttribute:(name,force)=>force?values.set(name,''):values.delete(name),
    addEventListener:(name,fn)=>{local[name]=fn;},
    fire:(name,arg)=>local[name](arg),
    focus:()=>{},
    querySelector:()=>null,
    hidden:true
  };
}
const opener=element({'aria-expanded':'false'}), nav=element(), closer=element(), scrim=element();
const root=element(); root.lang='en';
const narrow={matches:true,addEventListener:(name,fn)=>{events.resize=fn;}};
global.document={documentElement:root, querySelectorAll:()=>[],
 getElementById:id=>({'mobile-nav-toggle':opener,'primary-navigation':nav,'mobile-nav-close':closer,'nav-scrim':scrim}[id]),
 addEventListener:(name,fn)=>{events[name]=fn;}};
global.window={matchMedia:()=>narrow,addEventListener:(name,fn)=>{windowEvents[name]=fn;}};
vm.runInThisContext(fs.readFileSync(0,'utf8'));
assert.strictEqual(nav.hasAttribute('data-open'),false);
assert.strictEqual(nav.hasAttribute('data-user-toggle'),false);
assert.strictEqual(opener.getAttribute('aria-expanded'),'false');
opener.fire('click');
assert.strictEqual(nav.hasAttribute('data-open'),true);
assert.strictEqual(nav.hasAttribute('data-user-toggle'),true);
events.keydown({key:'Escape',preventDefault:()=>{}});
assert.strictEqual(nav.hasAttribute('data-open'),false);
assert.strictEqual(nav.hasAttribute('data-user-toggle'),true);
opener.fire('click');
nav.fire('click',{target:{closest:()=>({getAttribute:()=>'/inventory'})}});
assert.strictEqual(nav.hasAttribute('data-open'),false);
assert.strictEqual(nav.hasAttribute('data-user-toggle'),false);
opener.fire('click');
windowEvents.pageshow({persisted:true});
assert.strictEqual(nav.hasAttribute('data-open'),false);
assert.strictEqual(nav.hasAttribute('data-user-toggle'),false);
"""
                    result = subprocess.run(["node", "-e", harness], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

                status, _, _ = get("/operator/mcp-connections")
                self.assertEqual(status, 404)
                status, headers, _ = get("/operator/host-agents/install")
                self.assertEqual(status, 401)
                self.assertNotIn("WWW-Authenticate", headers)
            finally:
                server.shutdown()
                thread.join(3)
