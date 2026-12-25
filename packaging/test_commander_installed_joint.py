"""Joint wheel-installed MCP with Proxmox TLS and Docker loopback fixture.

Only UnixHTTPConnection.connect is replaced to accommodate restricted runners.
"""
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
class InstalledJointProvider(unittest.TestCase):
    def test_one_installed_session_routes_both_providers(self):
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
            ("GET", prefix + "/qemu/102/pending", {}, [
                {"key": "memory", "value": "2048", "pending": "4096"},
                {"key": "description", "pending": token},
                {"key": "ide2", "value": "private-volume", "delete": 1},
                {"key": "net1", "value": "private-bridge", "delete": 2},
                {"key": "cores", "value": 2},
            ]),
            ("GET", prefix + "/lxc/103/pending", {}, [
                {"key": "memory", "value": 512, "pending": 1024},
                {"key": "memory", "pending": token},
            ]),
            ("GET", "/api2/json/cluster/nextid", {}, "104"),
            ("GET", "/api2/json/cluster/nextid?vmid=105", {}, 105),
            ("GET", "/api2/json/cluster/nextid?vmid=106", {}, 107),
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

        docker_calls = []
        docker_id = "a" * 64
        running = False
        docker_payloads = []
        memory = 16 * 1024**2
        desired_memory = 32 * 1024**2
        resources = {"Memory": memory, "MemorySwap": -1, "MemoryReservation": 0,
                     "NanoCpus": 0, "CpuPeriod": 0, "CpuQuota": 0, "CpuShares": 0}

        class DockerFixture(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def answer(self, data):
                encoded = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self):
                docker_calls.append(("GET", self.path))
                state = "running" if running else "exited"
                if self.path == "/containers/json?all=1":
                    self.answer([{"Id": docker_id, "Names": ["/fixture"], "State": state}])
                elif self.path in ("/containers/fixture/json", f"/containers/{docker_id}/json"):
                    self.answer({"Id": docker_id, "Name": "/fixture", "State": {"Status": state, "Running": running},
                                 "HostConfig": resources})
                else:
                    self.send_error(404)

            def do_POST(self):
                nonlocal running
                docker_calls.append(("POST", self.path))
                if self.path == f"/containers/{docker_id}/update":
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    docker_payloads.append(body)
                    if body != {"Memory": desired_memory, "MemorySwap": -1, "NanoCpus": 500_000_000}:
                        self.send_error(400)
                        return
                    resources.update(body)
                    self.answer({"Warnings": []})
                    return
                if self.path != f"/containers/{docker_id}/start":
                    self.send_error(404)
                    return
                running = True
                self.send_response(204)
                self.end_headers()

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            pem, key = folder / "cert.pem", folder / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(key), "-out", str(pem)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            injection = folder / "test-only-path"
            injection.mkdir()
            (injection / "sitecustomize.py").write_text(
                "import os,socket\n"
                "from homelab_commander.docker import UnixHTTPConnection\n"
                "def test_connect(self):\n"
                "    self.sock = socket.create_connection(('127.0.0.1',"
                " int(os.environ['COMMANDER_FIXTURE_TCP_PORT'])), self.timeout)\n"
                "UnixHTTPConnection.connect = test_connect\n"
            )
            with (ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server,
                  ThreadingHTTPServer(("127.0.0.1", 0), DockerFixture) as docker_server):
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(pem, key)
                server.socket = tls.wrap_socket(server.socket, server_side=True)
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                docker_thread = threading.Thread(target=docker_server.serve_forever)
                docker_thread.start()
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
                               SSL_CERT_FILE=str(pem), NO_PROXY="127.0.0.1",
                               PYTHONPATH=str(injection),
                               HOMELAB_COMMANDER_DOCKER_SOCKET="/fixture/not-real.sock",
                               COMMANDER_FIXTURE_TCP_PORT=str(docker_server.server_port))
                    def call(idx, name, args):
                        return {"id": idx, "method": "tools/call", "params": {"name": name, "arguments": args}}
                    name_restore, name_status = "proxmox_guest_restore", "proxmox_restore_status"
                    payload = [
                        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                    "clientInfo": {"name": "restore-fixture", "version": "1"}}},
                        {"method": "notifications/initialized"},
                        {"id": 2, "method": "tools/list"},
                        call(3, name_restore, dst | {"storage": "labdisk", "volume": source}),
                        call(9, "docker_list_containers", {}),
                        call(10, "docker_start_container", {"container": "fixture"}),
                        call(14, "docker_update_container_resources", {"container_id": docker_id,
                             "memory_bytes": desired_memory, "nano_cpus": 500_000_000}),
                        call(15, "docker_update_container_resources", {"container_id": docker_id,
                             "memory_bytes": desired_memory, "nano_cpus": 500_000_000}),
                        call(16, "docker_update_container_resources", {"container_id": docker_id,
                             "memory_bytes": True}),
                        call(4, name_status, dst | {"task": task}),
                        call(5, name_status, dst | {"task": task}),
                        call(6, "proxmox_guest_status", dst),
                        call(7, name_status, dst | {"task": task.replace(":102:", ":103:")}),
                        call(8, name_status, dst | {"task": task}),
                        call(11, "proxmox_guest_pending", dst),
                        call(12, "proxmox_guest_pending", {"node": "lab", "kind": "container", "vmid": 103}),
                        call(13, "proxmox_guest_pending", dst | {"vmid": True}),
                        call(20, "proxmox_guest_id", {}),
                        call(21, "proxmox_guest_id", {"vmid": 105}),
                        call(22, "proxmox_guest_id", {"vmid": 106}),
                        call(23, "proxmox_guest_id", {"vmid": True}),
                        call(24, "proxmox_guest_id", {"vmid": 108, "reserve": True}),
                    ]
                    run = subprocess.run([os.environ["COMMANDER_INSTALLED"]], cwd=folder, env=env,
                                         text=True, capture_output=True, timeout=15, input="".join(
                                             json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in payload))
                finally:
                    server.shutdown()
                    thread.join()
                    docker_server.shutdown()
                    docker_thread.join()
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
        self.assertIs(schema["docker_list_containers"], True)
        self.assertIs(schema["docker_start_container"], False)
        self.assertEqual(output(9), [{"id": docker_id, "names": ["fixture"], "state": "exited"}])
        self.assertTrue(output(10)["running"])
        self.assertIs(schema["docker_update_container_resources"], False)
        expected = {"id": docker_id, "memory_bytes": desired_memory, "memory_swap_bytes": -1,
                    "nano_cpus": 500_000_000}
        self.assertEqual(output(14), expected | {"changed": True})
        self.assertEqual(output(15), expected | {"changed": False})
        self.assertIs(replies[16]["isError"], True)
        self.assertEqual(docker_payloads, [{"Memory": desired_memory, "MemorySwap": -1, "NanoCpus": 500_000_000}])
        self.assertEqual(docker_calls, [
            ("GET", "/containers/json?all=1"),
            ("GET", "/containers/fixture/json"),
            ("POST", f"/containers/{docker_id}/start"),
            ("GET", f"/containers/{docker_id}/json"),
            ("GET", f"/containers/{docker_id}/json"),
            ("POST", f"/containers/{docker_id}/update"),
            ("GET", f"/containers/{docker_id}/json"),
            ("GET", f"/containers/{docker_id}/json"),
        ])
        self.assertIs(replies[7]["isError"], True)
        self.assertIs(replies[8]["isError"], True)
        self.assertIs(schema["proxmox_guest_pending"], True)
        self.assertEqual(output(11), dst | {"pending": [
            {"property": "description", "change": "add"},
            {"property": "ide2", "change": "delete"},
            {"property": "memory", "change": "change"},
            {"property": "net1", "change": "force_delete"},
        ]})
        self.assertNotIn("private-volume", run.stdout + run.stderr)
        self.assertNotIn("private-bridge", run.stdout + run.stderr)
        self.assertIs(replies[12]["isError"], True)
        self.assertIs(replies[13]["isError"], True)
        self.assertIs(schema["proxmox_guest_id"], True)
        self.assertEqual(output(20), {"vmid": 104, "state": "available_at_query", "reserved": False})
        self.assertEqual(output(21), {"vmid": 105, "state": "available_at_query", "reserved": False})
        self.assertIs(replies[22]["isError"], True)
        self.assertIs(replies[23]["isError"], True)
        self.assertIs(replies[24]["isError"], True)
