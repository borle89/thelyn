"""Exercise the actual HTTP operator page and manual check route."""
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
import json
import os
from unittest.mock import patch
from urllib.parse import urlencode

from homelab_commander import host_client, web_tune
from homelab_commander.web_ui import OperatorAuth, make_server


class TuneWebTests(unittest.TestCase):
    def test_first_ssh_profile_appears_and_dispatches_without_restart(self):
        from homelab_commander import ssh_package_jobs
        from homelab_commander.policy_startup import CE_OPERATOR, PolicyRuntime

        with TemporaryDirectory() as work:
            root = Path(work)
            state = root / 'ssh'
            state.mkdir(mode=0o700)
            token = root / 'credential'
            token.write_text('test-operator-key')
            operator = OperatorAuth(token)
            env = {'HOMELAB_COMMANDER_SSH_STATE': str(state)}
            report = {'status': 'checked_cached', 'connection': 'connected', 'evidence_state': 'fresh',
                      'report': {'manager': 'apt', 'packages': [{'name': 'demo', 'installed_version': '1', 'available_version': '2'}]}}
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(host_client, 'package_candidates', return_value=report), \
                 patch.object(host_client, 'package_check', return_value=report) as check, \
                 patch.object(ssh_package_jobs, 'start', side_effect=lambda alias, profile, request: {'status': 'accepted', 'job_id': request['job_id']}) as start:
                runtime = PolicyRuntime(root / 'policy')
                apply, sink = runtime.tune_package_operator(CE_OPERATOR, env)
                self.addCleanup(sink.close)
                with make_server('127.0.0.1', 0, {'operations': []}, operator=operator,
                                 tune_actions=web_tune.actions(env), tune_package_apply=apply,
                                 tune_package_worker=web_tune.worker_available) as server:
                    thread = threading.Thread(target=server.serve_forever)
                    thread.start()
                    try:
                        def call(method, path, fields=None):
                            headers = {'Authorization': 'Bearer test-operator-key'}
                            if fields is not None:
                                headers['Content-Type'] = 'application/x-www-form-urlencoded'
                            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                            try:
                                conn.request(method, path, body=urlencode(fields, doseq=True) if fields is not None else None, headers=headers)
                                response = conn.getresponse()
                                return response.status, response.read().decode()
                            finally:
                                conn.close()
                        status, html = call('GET', '/operator/tune')
                        self.assertEqual(status, 200)
                        self.assertIn('No hosts available', html)
                        self.assertNotIn('<select name="target">', html)
                        profile = state / 'box'
                        profile.mkdir(mode=0o700)
                        for name, value in {'target.json': json.dumps({'host': 'example.test', 'user': 'operator', 'port': 22}),
                                            'identity': 'fixture', 'known_hosts': 'fixture'}.items():
                            path = profile / name
                            path.write_text(value)
                            os.chmod(path, 0o600)
                        status, html = call('GET', '/operator/tune')
                        self.assertEqual(status, 200)
                        for expected in ('ssh:box', 'value="refresh"', 'value="selected"', 'value="all"'):
                            self.assertIn(expected, html)
                        self.assertEqual(call('POST', '/operator/tune/check', {'csrf': operator.csrf, 'target': 'ssh:box'})[0], 303)
                        check.assert_called_once_with('ssh:box')
                        for index, mode in enumerate(('refresh', 'selected', 'all')):
                            fields = {'csrf': operator.csrf, 'target': 'ssh:box', 'job': str(index) * 32, 'mode': mode}
                            if mode == 'selected':
                                fields['package'] = ['demo']
                            self.assertEqual(call('POST', '/operator/tune/job', fields)[0], 303)
                        self.assertEqual(start.call_count, 3)
                        self.assertEqual([c.args[2]['action'] for c in start.call_args_list], ['refresh', 'apply', 'apply'])
                        runtime.store.set_action(CE_OPERATOR, 0, 'package.update', forbidden=True)
                        call('POST', '/operator/tune/job', {'csrf': operator.csrf, 'target': 'ssh:box', 'job': 'f' * 32, 'mode': 'all'})
                        self.assertEqual(start.call_count, 3)
                    finally:
                        server.shutdown()
                        thread.join(3)

    def test_ssh_only_entry_and_policy_dispatch(self):
        from unittest.mock import Mock
        profile = {'box': {}}
        report = {'status': 'checked_cached', 'connection': 'connected', 'evidence_state': 'fresh',
                  'report': {'manager': 'apt', 'packages': [{'name': 'demo', 'installed_version': '1', 'available_version': '2'}]}}
        with patch.object(host_client, '_managed_profiles', return_value=profile), \
             patch.object(host_client, 'package_candidates', return_value=report), \
             patch.object(host_client, 'package_check', return_value={'status': 'checked_cached'}) as check:
            actions = web_tune.actions({'HOMELAB_COMMANDER_SSH_STATE': '/fixture'})
            self.assertEqual(actions[0](), ['ssh:box'])
            html = web_tune.render(actions[0](), 'ssh:box', actions[1]('ssh:box'), 'csrf', lambda en, de: en,
                                   package_apply=True, worker_available=web_tune.worker_available('ssh:box'))
            for expected in ('local cache only', 'value="refresh"', 'value="selected"', 'value="all"'):
                self.assertIn(expected, html)
            actions[2]('ssh:box')
            check.assert_called_once_with('ssh:box')
        server = Mock()
        server.invoke_operator.return_value = {'isError': False, 'content': [{'text': '{"status":"accepted","job_id":"' + 'a' * 32 + '"}'}]}
        web_tune.start_package_job(server, 'ssh:box', 'a' * 32, 'all', [])
        self.assertEqual(server.invoke_operator.call_args.args[1]['target'], 'ssh:box')

    def test_package_ui_distinguishes_check_install_and_cached_evidence(self):
        report = {"status": "checked_cached", "connection": "connected",
                  "evidence_state": "fresh", "last_success": 1766476800,
                  "report": {"manager": "apt", "packages": []}}
        def page(data, german=False, worker=True):
            return web_tune.render(["host"], "host", data, "fixture", lambda en,de: de if german else en,
                                   package_apply=True, worker_available=worker)
        empty = page(report, True)
        self.assertIn("Jetzt prüfen", empty)
        self.assertIn("Installiert keine Updates.", empty)
        self.assertIn("Keine Updates verfügbar", empty)
        self.assertIn('value="refresh"', empty)
        self.assertIn("data-local-time", empty)
        self.assertNotIn('value="all"', empty)
        row = {"name":"demo", "installed_version":"1", "available_version":"2"}
        available = dict(report, report={"manager":"apt", "packages":[row]})
        self.assertIn('value="selected"', page(available))
        self.assertIn('value="all"', page(available))
        self.assertNotIn('value="all"', page(dict(available, evidence_state="stale")))
        self.assertNotIn('value="all"', page(dict(available, connection="offline")))
        self.assertNotIn('value="all"', page(available, worker=False))
        self.assertNotIn('value="refresh"', page(available, worker=False))
        self.assertIn("local cache only", page(available, worker=False))
        self.assertIn("Select host", page(dict(report,status="unchecked")))

    def test_operator_reads_stale_candidates_and_explicit_check(self):
        with TemporaryDirectory() as work:
            token = Path(work) / "credential"
            token.write_text("test-operator-key")
            operator = OperatorAuth(token)
            checked = []
            report = {"status": "unavailable", "connection": "offline", "evidence_state": "stale",
                      "last_attempt": 200, "last_success": 100, "next_due": 21700,
                      "report": {"manager": "apt", "metadata": "local_cache", "truncated": True,
                                 "packages": [{"name": "<fixture>", "installed_version": "1.0", "available_version": "2.0"}]}}

            def targets():
                return ["alpha", "beta"]

            def snapshot(identity):
                self.assertEqual(identity, "beta")
                return report

            def check(identity):
                checked.append(identity)
                report.update(status="checked_cached", connection="connected", evidence_state="fresh")
                return report["report"]

            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                             tune_actions=(targets, snapshot, check)) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def call(method, path, *, authorized=False, fields=None):
                        headers = {"Authorization": "Bearer test-operator-key"} if authorized else {}
                        if fields is not None:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        try:
                            conn.request(method, path, body=urlencode(fields) if fields is not None else None, headers=headers)
                            response = conn.getresponse()
                            return response.status, response.read().decode(), response.getheader("Location")
                        finally:
                            conn.close()

                    page = "/operator/tune?target=beta"
                    trigger = "/operator/tune/check"
                    fields = {"csrf": operator.csrf, "target": "beta"}
                    self.assertEqual(call("GET", page)[0], 401)
                    self.assertEqual(call("POST", trigger, fields=fields)[0], 401)
                    self.assertEqual(call("GET", "/operator/tune?target=wrong", authorized=True)[0], 400)
                    self.assertEqual(call("POST", trigger, authorized=True, fields=dict(fields, csrf="bad"))[0], 403)
                    self.assertEqual(call("POST", trigger, authorized=True, fields=dict(fields, target="wrong"))[0], 400)
                    status, html, _ = call("GET", page, authorized=True)
                    self.assertEqual(status, 200)
                    for text in ("Host package updates", "Stale findings", "Check unavailable",
                                 "Offline", "Reboot required", "Not checked", "Check now", "&lt;fixture&gt;",
                                 "1.0", "2.0", "Candidate list is incomplete.", "not available in this page"):
                        self.assertIn(text, html)
                    self.assertNotIn("<fixture>", html)
                    self.assertEqual(checked, [])
                    status, _, location = call("POST", trigger, authorized=True, fields=fields)
                    self.assertEqual((status, location), (303, page))
                    self.assertEqual(checked, ["beta"])
                    _, html, _ = call("GET", location, authorized=True)
                    self.assertIn("Recent cached findings", html)
                    self.assertNotIn("Stale findings", html)
                    self.assertEqual(checked, ["beta"])
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_web_actions_use_existing_agent_gateway(self):
        self.assertIsNone(web_tune.actions({}))
        with patch.object(host_client, "_gateway_call", side_effect=[{"items": ["host"]}, {"status": "unchecked"},
                                                                      {"status": "checked_cached"}]) as call:
            targets, snapshot, check = web_tune.actions({"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/tmp/fixture"})
            self.assertEqual(targets(), ["host"])
            self.assertEqual(snapshot("host"), {"status": "unchecked"})
            self.assertEqual(check("host"), {"status": "checked_cached"})
            self.assertEqual([x.args for x in call.call_args_list],
                             [("overview", {"operation": "package_targets"}),
                              ("host", {"operation": "package_candidates"}),
                              ("host", {"operation": "package_check"})])

    @unittest.skipUnless(__import__("importlib").util.find_spec("aiohttp"), "aiohttp gateway fixture unavailable")
    def test_isolated_http_view_reads_actual_gateway_socket_and_offline_result(self):
        import asyncio
        import os
        import time

        with TemporaryDirectory() as work:
            socket_path = Path(work) / "agent.sock"
            token = Path(work) / "credential"
            token.write_text("test-operator-key")
            operator = OperatorAuth(token)
            state = {}
            failures = []

            def run_gateway():
                async def run():
                    registry = host_client.AgentRegistry(Path(work) / "registry.sqlite")
                    registry.db.execute("INSERT INTO agent VALUES (?,?)", ("isolated-host", b"fixture"))
                    registry.db.commit()
                    state["loop"] = asyncio.get_running_loop()
                    state["task"] = asyncio.current_task()
                    try:
                        await host_client.serve_agent_gateway(registry, bind="127.0.0.1", port=0,
                                                               tls=None, socket_path=socket_path)
                    finally:
                        registry.db.close()
                try:
                    asyncio.run(run())
                except asyncio.CancelledError:
                    pass
                except BaseException as error:
                    failures.append(error)

            gateway_thread = threading.Thread(target=run_gateway, daemon=True)
            gateway_thread.start()
            try:
                for _ in range(100):
                    if socket_path.exists():
                        break
                    time.sleep(0.02)
                self.assertTrue(socket_path.exists(), failures)
                with patch.dict(os.environ, {"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(socket_path)}):
                    actions = web_tune.actions(os.environ)
                    with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                                     tune_actions=actions) as server:
                        thread = threading.Thread(target=server.serve_forever)
                        thread.start()

                        def request(method, path, fields=None):
                            headers = {"Authorization": "Bearer test-operator-key"}
                            if fields:
                                headers["Content-Type"] = "application/x-www-form-urlencoded"
                            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                            try:
                                conn.request(method, path, body=urlencode(fields) if fields else None, headers=headers)
                                response = conn.getresponse()
                                return response.status, response.read().decode()
                            finally:
                                conn.close()

                        try:
                            status, html = request("GET", "/operator/tune")
                            self.assertEqual(status, 200)
                            self.assertIn("isolated-host", html)
                            self.assertIn("Not checked", html)
                            fields = {"csrf": operator.csrf, "target": "isolated-host"}
                            self.assertEqual(request("POST", "/operator/tune/check", fields)[0], 303)
                            status, html = request("GET", "/operator/tune?target=isolated-host")
                            self.assertEqual(status, 200)
                            self.assertIn("Check unavailable", html)
                            self.assertIn("Offline", html)
                            self.assertIn("No confirmed findings", html)
                        finally:
                            server.shutdown()
                            thread.join(3)
            finally:
                if "loop" in state and "task" in state:
                    state["loop"].call_soon_threadsafe(state["task"].cancel)
                gateway_thread.join(5)
            self.assertFalse(failures)
            self.assertFalse(gateway_thread.is_alive())
