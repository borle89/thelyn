"""Loopback transport smoke, with a disposable stdio MCP. Requires requirements.txt."""

import asyncio
from contextlib import ExitStack
from pathlib import Path
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def check(base, credential, *, tls=True, authority=None):
    headers = {"Authorization": "Bearer " + credential}
    if authority:
        headers["Host"] = authority
    async with httpx.AsyncClient(headers=headers, verify=tls, timeout=5, trust_env=False) as client:
        async with streamable_http_client(base + "/mcp", http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert [tool.name for tool in (await session.list_tools()).tools] == ["fixture_ping"]
                result = await session.call_tool("fixture_ping", {})
                assert not result.isError and result.content[0].text == "fixture-pong"


async def check_over_tls(root, backend_port, authority, credential):
    key, cert = root / "tls-key.pem", root / "tls-cert.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tls_server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_server.load_cert_chain(cert, key)
    tls_client = ssl.create_default_context(cafile=str(cert))

    async def pump(reader, writer):
        while data := await reader.read(16384):
            writer.write(data)
            await writer.drain()

    async def accept(client_reader, client_writer):
        peer_writer = None
        tasks = set()
        try:
            peer_reader, peer_writer = await asyncio.open_connection("127.0.0.1", backend_port)
            tasks = {asyncio.create_task(pump(client_reader, peer_writer)),
                     asyncio.create_task(pump(peer_reader, client_writer))}
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for writer in (peer_writer, client_writer):
                if writer:
                    writer.close()

    async with await asyncio.start_server(accept, "127.0.0.1", 0, ssl=tls_server) as proxy:
        address = f"https://127.0.0.1:{proxy.sockets[0].getsockname()[1]}"
        async with httpx.AsyncClient(verify=tls_client, trust_env=False, timeout=5) as client:
            response = await client.post(address + "/mcp", headers={"Host": authority}, json={})
            assert response.status_code == 401, response.status_code
        await check(address, credential, tls=tls_client, authority=authority)


with ExitStack() as cleanup, tempfile.TemporaryDirectory() as work:
    root = Path(work)
    launcher = Path(__file__).resolve().parents[1] / "start.py"
    executable = root / "homelab-commander-mcp"
    executable.write_text(f"#!{sys.executable}\n" + """from mcp.server.fastmcp import FastMCP
import os
assert "MCP_PROXY_AUTH_TOKEN" not in os.environ
app = FastMCP("disposable-stdio")
@app.tool()
def fixture_ping() -> str:
    return "fixture-pong"
app.run()
""")
    executable.chmod(0o700)
    credential = secrets.token_urlsafe(32)
    tokenfile = root / "credential"
    tokenfile.write_text(credential + "\n")
    tokenfile.chmod(0o600)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    authority = f"127.0.0.1:{port}"
    base = f"http://{authority}"
    env = {**os.environ, "PATH": f"{root}:{Path(sys.executable).parent}:{os.environ['PATH']}",
           "COMMANDER_HTTP_AUTHORITY": authority,
           "COMMANDER_HTTP_PORT": str(port), "COMMANDER_HTTP_CREDENTIAL_FILE": str(tokenfile)}
    invalid_env = {**env, "COMMANDER_HTTP_CREDENTIAL_FILE": str(root / "missing")}
    assert subprocess.run([sys.executable, str(launcher)], env=invalid_env,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 2
    with (root / "log").open("wb") as log:
        proc = subprocess.Popen([sys.executable, str(launcher)], env=env, stdout=log, stderr=log)
        cleanup.callback(proc.wait, 6)
        cleanup.callback(proc.terminate)
        for _ in range(80):
            if proc.poll() is not None:
                raise RuntimeError((root / "log").read_text())
            try:
                reply = httpx.get(base + "/healthz", timeout=1, trust_env=False)
                break
            except httpx.ConnectError:
                time.sleep(0.1)
        else:
            raise TimeoutError("local bridge did not bind")
        assert reply.status_code == 401, reply.status_code
        assert httpx.get(base + "/healthz", timeout=1, trust_env=False,
                         headers={"Authorization": "Bearer incorrect"}).status_code == 401
        assert httpx.post(base + "/mcp", json={}, timeout=1, trust_env=False).status_code == 401
        asyncio.run(check(base, credential))
        asyncio.run(check_over_tls(root, port, authority, credential))
        assert credential not in (root / "log").read_text()
        print("HTTP and trusted HTTPS fixture: auth, MCP handshake, list and call passed")
