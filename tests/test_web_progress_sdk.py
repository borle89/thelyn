"""Actual MCP stdio -> existing Web/Core Unix socket -> authenticated HTTP SSE fixture."""
import asyncio
from datetime import datetime,timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from uuid import uuid4

try:
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
except ImportError:
    ClientSession=None

from homelab_commander.web_core_reads import web_reads,actions,SOCKET_ENV
from homelab_commander.web_ui import make_server,OperatorAuth

@unittest.skipIf(ClientSession is None,"MCP SDK is installed in the packaged HTTP Core image")
class LiveScanTransport(unittest.IsolatedAsyncioTestCase):
    async def test_real_scan_staged_counts_over_stdio_and_sse(self):
        with tempfile.TemporaryDirectory() as work:
            root=Path(work)
            profile=root/"host.json"
            profile.write_text(json.dumps({"schema_version":1,"scope":"installation-os",
                "observed_at":datetime.now(timezone.utc).isoformat(),"hostname":"fixture-host",
                "operating_system":"Debian","platform":"x86_64","logical_cpus":4,
                "memory_bytes":1000,"root_total_bytes":10000,"runtimes":["docker"],"package_managers":["apt-get"]}))
            entered,release=asyncio.Event(),asyncio.Event()
            refreshes=[]
            async def delay_gateway(reader,writer):
                raw=await reader.readline()
                request=json.loads(raw)
                if request.get("request",{}).get("operation")=="agent_profiles_refresh":
                    refreshes.append(True)
                    entered.set()
                    await release.wait()
                writer.write(b'{"error":"fixture unavailable"}\n')
                await writer.drain()
                writer.close()
                await writer.wait_closed()
            gateway=await asyncio.start_unix_server(delay_gateway,path=root/"gateway.sock")
            env={k:v for k,v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
            env.update(HOMELAB_COMMANDER_INSTALL_HOST_PROFILE=str(profile),
                       HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET=str(root/"gateway.sock"),
                       HOMELAB_COMMANDER_AUDIT_FILE=str(root/"audit.jsonl"))
            web_env={SOCKET_ENV:str(root/"web.sock")}
            credential=root/"credential";credential.write_text("test-key")
            async with gateway, stdio_client(StdioServerParameters(command="python3",
                    args=["-B","-m","homelab_commander.server"],env=env,cwd=work)) as (read,write):
                async with ClientSession(read,write) as client:
                    await client.initialize()
                    async with web_reads(client,web_env):
                        catalog,dispatch=actions(web_env)
                        ui=make_server("127.0.0.1",0,{},catalog_reader=catalog,read=dispatch,operator=OperatorAuth(credential))
                        worker=Thread(target=ui.serve_forever);worker.start()
                        job=str(uuid4())
                        def submit():
                            conn=HTTPConnection("127.0.0.1",ui.server_port,timeout=10)
                            try:
                                conn.request("GET","/inventory?refresh=1",headers={"Authorization":"Bearer test-key","X-Thelyn-Operation":job})
                                response=conn.getresponse();return response.status,response.read()
                            finally:conn.close()
                        running=asyncio.create_task(asyncio.to_thread(submit))
                        stream=HTTPConnection("127.0.0.1",ui.server_port,timeout=5)
                        def opening():
                            stream.request("GET","/operator/operations/events?job="+job,headers={"Authorization":"Bearer test-key"})
                            response=stream.getresponse()
                            self.assertEqual(response.status,200)
                            while True:
                                line=response.readline().decode()
                                if line.startswith("data: "):
                                    frame=json.loads(line[6:])
                                    if frame.get("counts"):return response,frame
                        try:
                            await asyncio.wait_for(entered.wait(),5)
                            response,first=await asyncio.to_thread(opening)
                            self.assertEqual(first["state"],"running")
                            self.assertEqual(first["counts"],{"host":1})
                            self.assertFalse(first["incomplete"])
                            self.assertNotIn("fixture-host",json.dumps(first))
                            self.assertNotIn("retained_prefix",first)
                            release.set()
                            rest=await asyncio.to_thread(response.read)
                            self.assertIn(b'"incomplete": true',rest)
                            self.assertIn(b'"state": "completed"',rest)
                            self.assertNotIn(b"retained_prefix",rest)
                            status,body=await running
                            self.assertEqual(status,200)
                            self.assertIn(b"Start scan",body)
                            self.assertIn(b"Hosts: 1",body)
                            profile.unlink()  # current passive discovery can now no longer see that host
                            def reload():
                                conn=HTTPConnection("127.0.0.1",ui.server_port,timeout=10)
                                try:
                                    conn.request("GET","/inventory",headers={"Authorization":"Bearer test-key"})
                                    response=conn.getresponse();return response.status,response.read()
                                finally:conn.close()
                            status,body=await asyncio.to_thread(reload)
                            self.assertEqual(status,200)
                            self.assertIn(b"Last completed scan",body)
                            self.assertIn(b"Hosts: 1",body)
                            self.assertEqual(len(refreshes),1)
                        finally:
                            release.set()
                            stream.close()
                            await asyncio.to_thread(ui.shutdown)
                            worker.join(3);ui.server_close()
