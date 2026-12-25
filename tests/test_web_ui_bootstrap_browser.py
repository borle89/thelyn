import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class BrowserBootstrapTest(unittest.TestCase):
    def test_setup_secret_is_never_an_operator_password(self):
        with TemporaryDirectory() as work:
            store=WebBootstrap(work)
            start=store.initialize()
            self.assertTrue(start)
            operator=BootstrapOperatorAuth(store)
            with make_server("127.0.0.1", 0, {"operations":[]}, operator=operator, bootstrap=store) as server:
                thread=threading.Thread(target=server.serve_forever)
                thread.start()
                def call(path, fields=None, password=None, *, language=None, with_headers=False):
                    headers={}
                    if language is not None:
                        headers['Cookie'] = language
                    if fields is not None:
                        headers["Content-Type"]="application/x-www-form-urlencoded"
                    if password is not None:
                        headers["Authorization"]="Basic "+base64.b64encode(("operator:"+password).encode()).decode()
                    with closing(HTTPConnection("127.0.0.1",server.server_port,timeout=4)) as c:
                        c.request("POST" if fields is not None else "GET",path,
                                  urlencode(fields) if fields is not None else None,headers)
                        r=c.getresponse()
                        result = (r.status, r.read())
                        return (*result, dict(r.getheaders())) if with_headers else result
                try:
                    self.assertIn(b'href="/setup"',call("/")[1])
                    code,page=call("/setup")
                    self.assertEqual(code,200)
                    self.assertNotIn(start.encode(),page)
                    self.assertIn(b'<html lang="en" data-theme="dark">', page)
                    self.assertIn(b'Set up operator', page)
                    self.assertIn(b'/language?lang=de&amp;view=setup', page)
                    status, _, headers = call("/language?lang=de&view=setup", with_headers=True)
                    self.assertEqual((status, headers['Location']), (303, "/setup"))
                    german = headers['Set-Cookie'].partition(";")[0]
                    self.assertIn(b'Betreiber einrichten', call("/setup", language=german)[1])
                    self.assertEqual(call("/language?lang=fr")[0], 400)
                    self.assertEqual(call("/operator/audit",password=start)[0],401)
                    fields={"start":start,"new":"operator-fixture-new","repeat":"operator-fixture-new","csrf":operator.setup_csrf}
                    self.assertEqual(call("/setup",dict(fields,csrf="other"))[0],403)
                    self.assertEqual(call("/setup",dict(fields,repeat="mismatch"))[0],400)
                    self.assertEqual(call("/setup",fields,language=german)[0],303)
                    dashboard = call("/", language=german)[1]
                    self.assertIn(b'<html lang="de" data-theme="dark">', dashboard)
                    self.assertIn(b'href="/operator/mcp-settings"', dashboard)
                    settings = call("/operator/settings", password="operator-fixture-new", language=german)[1]
                    self.assertIn(b'/language?lang=en', settings)
                    self.assertNotIn(b'id="language"', settings)
                    self.assertNotIn(b'id="users"', settings)
                    status, _, headers = call("/language?lang=en&view=settings", with_headers=True)
                    self.assertEqual((status, headers['Location']), (303, "/operator/mcp-settings"))
                    self.assertIn(b'<h1>Overview</h1>', call("/")[1])
                    status, _, headers = call("/language?lang=en", language=german, with_headers=True)
                    self.assertEqual((status, headers['Location']), (303, "/"))
                    english = headers['Set-Cookie'].partition(";")[0]
                    self.assertIn(b'<h1>Overview</h1>', call("/", language=english)[1])
                    self.assertNotIn(b'href="/setup"',call("/")[1])
                    self.assertEqual(call("/setup")[0],404)
                    self.assertEqual(call("/setup",fields)[0],403)
                    self.assertEqual(call("/operator/audit",password=start)[0],401)
                    self.assertEqual(call("/operator/audit",password="operator-fixture-new")[0],200)
                    self.assertIsNone(store.initialize())
                finally:
                    server.shutdown()
                    thread.join(3)



    def test_only_one_http_setup_wins_and_password_survives_restart(self):
        def request(server, path, fields=None, password=None):
            headers = {}
            if fields is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            if password is not None:
                headers["Authorization"] = "Basic " + base64.b64encode(("operator:" + password).encode()).decode()
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                conn.request("POST" if fields is not None else "GET", path,
                             urlencode(fields) if fields is not None else None, headers)
                response = conn.getresponse()
                response.read()
                return response.status

        with TemporaryDirectory() as work:
            store = WebBootstrap(work)
            start = store.initialize()
            gate = threading.Barrier(2)
            passwords = ("fixture-password-first", "fixture-password-second")
            auth = BootstrapOperatorAuth(store)
            with make_server("127.0.0.1", 0, {"operations": []}, operator=auth, bootstrap=store) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def submit(password):
                        gate.wait(timeout=4)
                        return request(server, "/setup", {"start": start, "new": password,
                                       "repeat": password, "csrf": auth.setup_csrf})
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        statuses = list(pool.map(submit, passwords))
                    self.assertCountEqual(statuses, (303, 403))
                finally:
                    server.shutdown()
                    thread.join(3)

            reopened = WebBootstrap(work)
            self.assertIsNone(reopened.initialize())
            with make_server("127.0.0.1", 0, {"operations": []},
                             operator=BootstrapOperatorAuth(reopened), bootstrap=reopened) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    self.assertEqual(request(server, "/setup"), 404)
                    self.assertEqual(request(server, "/operator/audit", password=start), 401)
                    for password, status in zip(passwords, statuses):
                        self.assertEqual(request(server, "/operator/audit", password=password),
                                         200 if status == 303 else 401)
                finally:
                    server.shutdown()
                    thread.join(3)
