"""Start the installed launcher and verify the actual installed MCP, on loopback."""
import asyncio
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def check(base, credential):
    headers = {"Authorization": "Bearer " + credential}
    async with httpx.AsyncClient(headers=headers, timeout=5, trust_env=False) as client:
        async with streamable_http_client(base + "/mcp", http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                expected = {
                    "operation_discover", "operation_query", "operation_execute",
                    "operation_job", "operation_transfer", "operation_configure",
                }
                assert names == expected, (names - expected, expected - names)
                result = await session.call_tool("operation_query", {
                    "operation": "core.commander_info", "parameters": {},
                })
                assert not result.isError, result
                assert any(getattr(part, "text", "").startswith("homelab-commander")
                           for part in result.content), result


with tempfile.TemporaryDirectory() as work:
    credential = secrets.token_urlsafe(32)
    path = Path(work) / "credential"
    path.write_text(credential + "\n")
    path.chmod(0o600)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    authority = f"127.0.0.1:{port}"
    base = f"http://{authority}"
    env = {**os.environ, "COMMANDER_HTTP_AUTHORITY": authority,
           "COMMANDER_HTTP_PORT": str(port), "COMMANDER_HTTP_CREDENTIAL_FILE": str(path)}
    proc = subprocess.Popen([sys.executable, "/usr/local/lib/commander-http.py"], env=env)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError(f"Launcher exited with {proc.returncode}")
            try:
                reply = httpx.post(base + "/mcp", json={}, timeout=1, trust_env=False)
            except httpx.ConnectError:
                time.sleep(0.1)
            else:
                break
        else:
            raise TimeoutError("Launcher did not bind")
        assert reply.status_code == 401, reply.status_code
        asyncio.run(asyncio.wait_for(check(base, credential), timeout=20))
        print("Release image: denied anonymous MCP access; installed Commander handshake, list and call passed")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
