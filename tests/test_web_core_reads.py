import asyncio
import json
from pathlib import Path
import tempfile
import socket
from types import SimpleNamespace
import unittest

from homelab_commander.web_core_reads import SOCKET_ENV, actions, core_result, triage_actions, web_reads


class PreviewSession:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if name == "operation_discover":
            value = {"operations": [
                {"id": "infrascan.snapshot", "tool": "operation_query", "read_only": True, "web_read": True},
                {"id": "mock.update", "tool": "operation_execute", "read_only": False, "web_read": False},
            ]}
        else:
            assert name == "operation_query"
            value = {"sources": [{"target": "one-existing-proxmox-target"}]}
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps(value))])


class WebCoreReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_dispatch_reuses_the_existing_web_read_filter(self):
        session = PreviewSession()
        result = await core_result(session, {"operation": "infrascan.snapshot", "parameters": {}})
        self.assertEqual(result["sources"][0]["target"], "one-existing-proxmox-target")
        with self.assertRaises(ValueError):
            await core_result(session, {"operation": "mock.update", "parameters": {}})
        self.assertNotIn("operation_execute", [name for name, _ in session.calls])

    async def test_manual_triage_dedicated_socket_route_does_not_expand_generic_web_reads(self):
        session = PreviewSession()
        calls = []
        def catalog():
            return {"operations":[{"id":"diagnosis.commander", "tool":"operation_query",
                                   "read_only":True,"web_read":False}]}
        def operate(args):
            calls.append(args)
            return {"result_id":"fixture", "history_status":"stored"}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "read.sock"
            env = {SOCKET_ENV: str(path)}
            async with web_reads(session, env, triage=(catalog,operate)):
                list_probes, run = triage_actions(env)
                self.assertEqual(await asyncio.to_thread(list_probes), catalog())
                _, generic_read = actions(env)
                with self.assertRaises(OSError):
                    await asyncio.to_thread(generic_read, {"operation":"diagnosis.commander","parameters":{"target":"local"}})
                with self.assertRaises(OSError):
                    await asyncio.to_thread(run, {"operation":"mock.update","parameters":{}})
                self.assertEqual(calls, [])
                result = await asyncio.to_thread(run, {"operation":"diagnosis.commander","parameters":{"target":"local"}})
                self.assertEqual(result["result_id"], "fixture")
                self.assertEqual(calls, [{"operation":"diagnosis.commander","parameters":{"target":"local"}}])
    async def test_live_triage_frames_cross_actual_unix_socket(self):
        from homelab_commander.web_progress import observe
        from homelab_commander.diagnosis_targets import http_check
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        from urllib.parse import urlsplit
        from threading import Thread
        class Endpoint(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(204)
                self.end_headers()
            def log_message(self,*_): pass
        endpoint=ThreadingHTTPServer(("127.0.0.1",0),Endpoint)
        worker=Thread(target=endpoint.serve_forever)
        worker.start()
        self.addCleanup(endpoint.server_close)
        self.addCleanup(worker.join,3)
        self.addCleanup(endpoint.shutdown)
        with tempfile.TemporaryDirectory() as work:
            env={SOCKET_ENV:str(Path(work)/"read.sock")}
            probe=lambda _:http_check(urlsplit(f"http://127.0.0.1:{endpoint.server_port}/health"))
            events=[]
            async with web_reads(PreviewSession(),env,triage=(lambda:{},probe)):
                _,run=triage_actions(env)
                def perform():
                    with observe(events.append):
                        return run({"operation":"diagnosis.http_service","parameters":{"target":"fixture"}})
                result=await asyncio.to_thread(perform)
                self.assertEqual(result["status"],"works")
                self.assertEqual(events,[{"step":"endpoint","status":"running"},{"step":"endpoint","status":"works"}])

    async def test_real_unix_socket_reuses_core_and_does_not_dispatch_writes(self):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM):
                pass
        except PermissionError:
            self.skipTest("Unix sockets are unavailable in this sandbox")
        session = PreviewSession()
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "read.sock"
            env = {SOCKET_ENV: str(path)}
            async with web_reads(session, env):
                catalog, read = actions(env)
                self.assertEqual(await asyncio.to_thread(catalog), {
                    "operations": [
                        {"id": "infrascan.snapshot", "tool": "operation_query", "read_only": True, "web_read": True},
                        {"id": "mock.update", "tool": "operation_execute", "read_only": False, "web_read": False},
                    ],
                })
                data = await asyncio.to_thread(read, {"operation": "infrascan.snapshot", "parameters": {}})
                self.assertEqual(data, {"sources": [{"target": "one-existing-proxmox-target"}]})
                with self.assertRaises(OSError):
                    await asyncio.to_thread(read, {"operation": "mock.update", "parameters": {}})
                self.assertNotIn("operation_execute", [name for name, _ in session.calls])
            self.assertFalse(path.exists())
