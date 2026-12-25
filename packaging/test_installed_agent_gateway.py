"""Exercise the actual installed Agent Gateway entrypoint on disposable loopback."""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

import aiohttp
import websockets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from homelab_commander.agent_uninstall import _DOMAIN, uninstall_actions
from homelab_commander.host_client import _agent_roster, _encode_link


def post(url, body):
    # This fixture is entirely local; ignore any inherited proxy settings.
    opener = build_opener(ProxyHandler({}))
    request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with opener.open(request, timeout=3) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def main():
    with tempfile.TemporaryDirectory(prefix="agent-gateway-image-") as work:
        state = Path(work)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        entry = ["commander-agent-gateway", "--state-dir", str(state)]
        command = entry + ["serve", "--http", "--bind", "127.0.0.1", "--port", str(port)]
        env = dict(os.environ, HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET=str(state / "gateway.sock"))
        identity = "installed-gateway-fixture"
        proc = subprocess.Popen(command, env=env)
        try:
            url = f"http://127.0.0.1:{port}/agent/enroll"
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError(f"Installed gateway exited with {proc.returncode}")
                try:
                    status, _ = post(url, {})
                    if status == 400 and _agent_roster(env) == {}:
                        break
                except (OSError, RuntimeError):
                    time.sleep(0.1)
            else:
                raise TimeoutError("Installed gateway did not expose both HTTP and Unix routes")
            # The normal CLI creates a one-time pairing; application API checks it.
            code = subprocess.check_output(entry + ["pair", identity], text=True, timeout=10).strip()
            key = Ed25519PrivateKey.generate()
            public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            body = {"code": code, "public_key": _encode_link(public)}
            assert post(url, body) == (201, {"agent_id": identity})
            assert post(url, body)[0] == 400, "Enrollment code must be consumed exactly once"
            assert _agent_roster(env) == {identity: "offline"}
            start, status = uninstall_actions(env)
            job = start(identity)
            assert job["status"] == "pending" and job["reason"] == "agent_offline"
            assert _agent_roster(env) == {identity: "offline"}

            def receipt(signing_key):
                message = _DOMAIN + identity.encode() + b"\x00" + job["job_id"].encode() + b"\x00completed"
                return {"agent_id": identity, "uninstall_job": job["job_id"], "status": "completed",
                        "signature": _encode_link(signing_key.sign(message))}

            assert post(url, receipt(Ed25519PrivateKey.generate()))[0] == 400
            assert status(identity, job["job_id"])["status"] == "pending"
            signed = receipt(key)
            assert post(url, signed) == (200, {"status": "completed"})
            assert post(url, signed) == (200, {"status": "completed"})
            assert status(identity, job["job_id"])["status"] == "completed"
            assert _agent_roster(env) == {}
            print("Installed Agent Gateway: HTTP enrollment, one-time code, Unix roster, forged receipt rejection, signed receipt and retirement passed")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    main()
