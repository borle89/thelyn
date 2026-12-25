"""Use the wheel-installed default registry against a disposable TLS fixture."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, quote


@unittest.skipUnless(os.environ.get("COMMANDER_INSTALLED") and shutil.which("openssl"),
                     "requires installed entrypoint and openssl")
class ProxmoxRestoreInstalled(unittest.TestCase):
    def test_default_registry_restore_task_and_readback(self):
        dst = {"node": "lab", "kind": "vm", "vmid": 102}
        source = "backups:backup/vzdump-qemu-101-2026_12_15-10_00_00.vma.zst"
        task = "UPID:lab:000AA:000BC:000DD:qmrestore:102:operator@pve!api:"
        token = "operator@pve!api=fixture-only"
        prefix = "/api2/json/nodes/lab"
        status = prefix + "/tasks/" + quote(task, safe="") + "/status"
        guest = prefix + "/qemu/102/status/current"
        calls = []
        steps = [
            ("GET", prefix + "/storage/backups/content?content=backup", {}, [{"volid": source}]),
            ("GET", prefix + "/storage?content=images", {}, [{"storage": "labdisk", "active": 1}]),
            ("GET", "/api2/json/cluster/nextid?vmid=102", {}, 102),
            ("POST", prefix + "/qemu", {"archive": [source], "force": ["0"], "start": ["0"],
                                      "vmid": ["102"], "storage": ["labdisk"]}, task),
            ("GET", status, {}, {"upid": task, "status": "running"}),
            ("GET", status, {}, {"upid": task, "status": "stopped", "exitstatus": "OK"}),
            ("GET", guest, {}, {"vmid": 102, "status": "stopped", "private": token}),
            ("GET", guest, {}, {"vmid": 102, "status": "stopped"}),
            ("GET", status, {}, {"upid": task, "status": "stopped", "exitstatus": "OK"}),
            ("GET", guest, {}, {"vmid": 103, "status": "stopped"}),
        ]

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def dispatch(self):
                size = int(self.headers.get("Content-Length", "0"))
                form = parse_qs(self.rfile.read(size).decode("ascii")) if size else {}
                auth = self.headers.get("Authorization") == "PVEAPIToken=" + token
                received = (self.command, self.path, form)
                index = len(calls)
                calls.append((received, auth))
                ok = auth and index < len(steps) and received == steps[index][:3]
                data = json.dumps({"data": steps[index][3]} if ok else {"message": token}).encode()
                self.send_response(200 if ok else 403)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = dispatch
            do_POST = dispatch

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            pem, key = folder / "cert.pem", folder / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(key), "-out", str(pem)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(pem, key)
                server.socket = tls.wrap_socket(server.socket, server_side=True)
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    token_file, config, mapping = (folder / name for name in ("token", "proxmox.json", "credentials.json"))
                    token_file.write_text(token + "\n")
                    config.write_text(json.dumps({"url": f"https://127.0.0.1:{server.server_port}",
                                                  "credential_ref": "fixture"}))
                    mapping.write_text(json.dumps({"credentials": {"fixture": str(token_file)}}))
                    for file in (token_file, config, mapping):
                        file.chmod(0o600)
                    env = {k: v for k, v in os.environ.items()
                           if not k.startswith("HOMELAB_COMMANDER_") and k != "PYTHONPATH"}
                    env.update(HOMELAB_COMMANDER_PROXMOX_CONFIG=str(config),
                               HOMELAB_COMMANDER_CREDENTIALS_CONFIG=str(mapping),
                               SSL_CERT_FILE=str(pem), NO_PROXY="127.0.0.1")
                    def call(idx, name, args):
                        return {"id": idx, "method": "tools/call", "params": {"name": name, "arguments": args}}
                    name_restore, name_status = "proxmox_guest_restore", "proxmox_restore_status"
                    payload = [
                        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                    "clientInfo": {"name": "restore-fixture", "version": "1"}}},
                        {"method": "notifications/initialized"},
                        {"id": 2, "method": "tools/list"},
                        call(3, name_restore, dst | {"storage": "labdisk", "volume": source}),
                        call(4, name_status, dst | {"task": task}),
                        call(5, name_status, dst | {"task": task}),
                        call(6, "proxmox_guest_status", dst),
                        call(7, name_status, dst | {"task": task.replace(":102:", ":103:")}),
                        call(8, name_status, dst | {"task": task}),
                    ]
                    run = subprocess.run([os.environ["COMMANDER_INSTALLED"]], cwd=folder, env=env,
                                         text=True, capture_output=True, timeout=15, input="".join(
                                             json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in payload))
                finally:
                    server.shutdown()
                    thread.join()
        self.assertEqual(run.returncode, 0)
        self.assertNotIn(token, run.stdout + run.stderr)
        self.assertEqual(calls, [(step[:3], True) for step in steps])
        replies = {line["id"]: line["result"] for line in map(json.loads, run.stdout.splitlines())}
        schema = {entry["name"]: entry["annotations"]["readOnlyHint"] for entry in replies[2]["tools"]}
        self.assertIs(schema[name_restore], False)
        self.assertIs(schema[name_status], True)
        def output(idx):
            self.assertIs(replies[idx]["isError"], False)
            return json.loads(replies[idx]["content"][0]["text"])
        self.assertEqual(output(3), dst | {"state": "submitted", "task": task})
        self.assertEqual(output(4), dst | {"state": "running"})
        self.assertEqual(output(5), dst | {"state": "restored", "guest_status": "stopped"})
        self.assertEqual(output(6), dst | {"status": "stopped"})
        self.assertIs(replies[7]["isError"], True)
        self.assertIs(replies[8]["isError"], True)
