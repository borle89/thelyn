"""The browser crosses actual Web listener and MCP Unix listener restarts."""
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import sys
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_core_reads import actions, SOCKET_ENV
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server
from homelab_commander.web_oidc import SESSION_SECONDS


CORE = """
import asyncio
import os
from homelab_commander.web_core_reads import web_reads
async def run():
    async with web_reads(None, os.environ):
        print('ready', flush=True)
        await asyncio.to_thread(input)
asyncio.run(run())
"""


class SessionRestartTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.socket = Path(self.temp.name) / "core.sock"
        self.now = 100.0
        self.store = WebBootstrap(self.temp.name, clock=lambda:self.now)
        token = self.store.initialize()
        self.password = "fixture-browser-password"
        self.assertTrue(self.store.complete_setup(token, self.password, "operator"))
        self.env = {**os.environ, SOCKET_ENV: str(self.socket)}
        self.core = None
        self.server = None
        self.addCleanup(self.stop_core)
        self.addCleanup(self.stop_web)

    def start_core(self):
        self.core = subprocess.Popen([sys.executable, "-c", CORE], env=self.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        self.assertEqual(self.core.stdout.readline().strip(), "ready")

    def stop_core(self):
        if self.core:
            try:
                if self.core.poll() is None:
                    self.core.stdin.write("\n")
                    self.core.stdin.flush()
                    self.core.wait(5)
            finally:
                if self.core.poll() is None:
                    self.core.kill()
                    self.core.wait(5)
                for stream in (self.core.stdin, self.core.stdout, self.core.stderr):
                    stream.close()
                self.core = None

    def start_web(self):
        self.operator = BootstrapOperatorAuth(self.store)
        _, request = actions(self.env)
        self.operator.sessions.generation = lambda: request({"session_generation": True})["generation"]
        self.server = make_server("127.0.0.1", 0, {"operations": []},
                                   operator=self.operator, bootstrap=self.store,
                                   catalog_reader=lambda: {"operations": []})
        self.worker = threading.Thread(target=self.server.serve_forever)
        self.worker.start()

    def stop_web(self):
        if self.server:
            self.server.shutdown()
            self.worker.join(3)
            self.server.server_close()
            self.server = None

    def call(self, path, *, cookie=None, form=None):
        headers={"Accept":"text/html","Sec-Fetch-Mode":"navigate","Sec-Fetch-Dest":"document"}
        if cookie:
            headers["Cookie"]=cookie
        if form is not None:
            headers["Content-Type"]="application/x-www-form-urlencoded"
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)) as conn:
            conn.request("GET" if form is None else "POST",path,urlencode(form) if form is not None else None,headers)
            reply=conn.getresponse()
            reply.read()
            return reply.status,dict(reply.getheaders())

    def login(self, remember=False):
        form={"csrf":self.operator.setup_csrf,"username":"operator","password":self.password}
        if remember:
            form["remember"]="1"
        status, headers = self.call("/login",form=form)
        self.assertEqual(status,303)
        return headers["Set-Cookie"].split(";",1)[0]

    def test_core_web_restart_logout_and_expiry(self):
        self.start_core()
        self.start_web()
        normal=self.login()
        remembered=self.login(True)
        for cookie in (normal, remembered):
            self.assertEqual(self.call("/operator/mcp-settings",cookie=cookie)[0],200)
        # Repeated navigation does not change the core generation.
        self.assertEqual(self.call("/operator/mcp-settings",cookie=normal)[0],200)
        self.stop_core()
        self.start_core()
        status, headers=self.call("/operator/mcp-settings",cookie=normal)
        self.assertEqual((status,headers["Location"]),(303,"/login"))
        self.assertEqual(self.call("/operator/mcp-settings",cookie=remembered)[0],200)
        normal=self.login()
        self.stop_web()
        self.start_web()
        status, headers=self.call("/operator/mcp-settings",cookie=normal)
        self.assertEqual((status,headers["Location"]),(303,"/login"))
        self.assertEqual(self.call("/operator/mcp-settings",cookie=remembered)[0],200)
        digest=remembered.split("=",1)[1]
        self.assertNotIn(digest.encode(),self.store.database.read_bytes())
        self.assertEqual(self.call("/logout",cookie=remembered,form={"csrf":self.operator.csrf})[0],303)
        self.stop_web()
        self.start_web()
        self.assertEqual(self.call("/operator/mcp-settings",cookie=remembered)[0],303)
        new=self.login(True)
        self.now += SESSION_SECONDS+1
        self.assertEqual(self.call("/operator/mcp-settings",cookie=new)[0],303)

