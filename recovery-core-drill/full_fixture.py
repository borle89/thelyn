"""Disposable exact-image Core/Web and credential/database restore fixture."""
import argparse
import base64
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

from homelab_commander.web_bootstrap import WebBootstrap

STATE = Path("/fixture/state")
TOKEN = "fixture@pve!test=synthetic-not-a-real-token"
PASSWORD = "fixture-web-operator-password"
PROXMOX_PORT = 18765
WEB_PORT = 18766


class FixtureProxmox(BaseHTTPRequestHandler):
    reads = 0

    def log_message(self, *_):
        pass

    def do_GET(self):
        if (self.path != "/api2/json/cluster/resources?type=vm"
                or self.headers.get("Authorization") != "PVEAPIToken=" + TOKEN):
            self.send_response(401)
            self.end_headers()
            return
        FixtureProxmox.reads += 1
        payload = json.dumps({"data": [{"type": "qemu", "vmid": 101, "node": "fixture",
                                         "name": "turnback-fixture-vm", "status": "running"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def env():
    return {**os.environ,
            "HOMELAB_COMMANDER_PROXMOX_CONFIG": str(STATE / "config/proxmox.json"),
            "HOMELAB_COMMANDER_CREDENTIALS_CONFIG": str(STATE / "config/credentials.json"),
            "HOMELAB_COMMANDER_AUDIT_FILE": str(STATE / "audit.jsonl"),
            "HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR": str(STATE / "web"),
            "HOMELAB_COMMANDER_WEB_HOST": "127.0.0.1",
            "HOMELAB_COMMANDER_WEB_PORT": str(WEB_PORT),
            "NO_PROXY": "127.0.0.1,localhost"}


def core_read():
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
            "capabilities": {}, "clientInfo": {"name": "turnback-full-fixture", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": {"name": "operation_query",
            "arguments": {"operation": "proxmox.proxmox_list_guests", "parameters": {"kind": "vm"}}}},
    ]
    wire = "".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages)
    result = subprocess.run(["homelab-commander-mcp"], input=wire, text=True, capture_output=True,
                            env=env(), timeout=20, check=True)
    records = {row["id"]: row["result"] for row in map(json.loads, result.stdout.splitlines())}
    assert not records[2]["isError"], "fixture authenticated MCP query failed"
    assert "turnback-fixture-vm" in json.dumps(records[2]), "restored target data missing"
    assert TOKEN not in result.stdout, "fixture token leaked in MCP reply"
    assert FixtureProxmox.reads == 1, "actual authenticated endpoint was not contacted"


def web_request(path, password=None):
    headers = {}
    if password is not None:
        headers["Authorization"] = "Basic " + base64.b64encode(("operator:" + password).encode()).decode()
    conn = HTTPConnection("127.0.0.1", WEB_PORT, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


def real_read_and_login():
    FixtureProxmox.reads = 0
    with ThreadingHTTPServer(("127.0.0.1", PROXMOX_PORT), FixtureProxmox) as target:
        thread = threading.Thread(target=target.serve_forever)
        thread.start()
        try:
            core_read()
            # Run the actual installed web entrypoint against the same restored
            # application DB. Fixture-only existing local operator auth; no
            # production or new login mechanism is configured.
            with subprocess.Popen(["commander-web-ui"], env=env(),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as web:
                try:
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        if web.poll() is not None:
                            raise RuntimeError("installed web entrypoint exited")
                        try:
                            if web_request("/health")[0] == 200:
                                break
                        except OSError:
                            time.sleep(.1)
                    else:
                        raise RuntimeError("installed web entrypoint not ready")
                    assert web_request("/operator/audit")[0] == 401
                    assert web_request("/operator/audit", "incorrect-fixture-password")[0] == 401
                    status, body = web_request("/operator/audit", PASSWORD)
                    assert status == 200, "restored operator credential did not work"
                    assert TOKEN.encode() not in body and PASSWORD.encode() not in body
                    assert web_request("/operator/settings", PASSWORD)[0] == 200
                finally:
                    web.terminate()
                    _, stderr = web.communicate(timeout=10)
                    assert TOKEN.encode() not in stderr and PASSWORD.encode() not in stderr
        finally:
            target.shutdown()
            thread.join(5)


def image_metadata():
    return {"image_id": os.environ["DRILL_IMAGE_ID"], "revision": os.environ["DRILL_REVISION"]}


def prepare():
    # Deliberately use the ordinary process umask; private app modes must
    # survive the complete snapshot/seal/decrypt/restore process regardless.
    os.umask(0o022)
    STATE.mkdir(mode=0o700)
    config = STATE / "config"
    config.mkdir(mode=0o700)
    (config / "proxmox.json").write_text(json.dumps({
        "url": f"http://127.0.0.1:{PROXMOX_PORT}", "credential_ref": "fixture-pve"}))
    (config / "credentials.json").write_text(json.dumps({"credentials": {"fixture-pve": str(config / "token")}}))
    (config / "token").write_text(TOKEN)
    for file in config.iterdir():
        file.chmod(0o600)
    (STATE / "version.json").write_text(json.dumps(image_metadata()))
    store = WebBootstrap(STATE / "web")
    start = store.initialize()
    anchor = sqlite3.connect(store.database)
    try:
        assert anchor.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        anchor.execute("PRAGMA wal_autocheckpoint=0")
        # Keep a reader transaction on the original setup row so the committed
        # replacement cannot be checkpointed away before the native backup.
        anchor.execute("BEGIN")
        assert anchor.execute("SELECT stage FROM web_operator").fetchone()[0] == "setup"
        assert store.complete_setup(start, PASSWORD)
        assert (store.database.parent / (store.database.name + "-wal")).exists()
        real_read_and_login()
        # Existing packaged sender uses a native SQLite snapshot while the
        # committed WAL remains open. Sender sees only recipient certificate.
        sys.path.insert(0, "/usr/local/lib/turnback")
        import backup_delivery
        import encrypted_recovery
        with tempfile.TemporaryDirectory() as work:
            snapshot = Path(work) / "snapshot"
            backup_delivery.snapshot(STATE, snapshot, ["web/web-operator.sqlite3"])
            checksum = encrypted_recovery.seal(snapshot, Path("/handoff/recipient.pem"), Path("/handoff/full.cms"))
        Path("/handoff/full.sha256").write_text(checksum)
        assert TOKEN.encode() not in Path("/handoff/full.cms").read_bytes()
    finally:
        anchor.close()
    print("Original exact-package Core/Web authenticated read and native WAL snapshot passed.")


def verify():
    assert json.loads((STATE / "version.json").read_text()) == image_metadata(), "image identity mismatch"
    assert (STATE / "web").stat().st_mode & 0o777 == 0o700
    assert (STATE / "config").stat().st_mode & 0o777 == 0o700
    assert (STATE / "config/token").stat().st_mode & 0o777 == 0o600
    db = STATE / "web/web-operator.sqlite3"
    assert not db.with_name(db.name + "-wal").exists(), "live WAL copied instead of native snapshot"
    assert WebBootstrap(STATE / "web").verify_operator(PASSWORD)
    real_read_and_login()
    print("Fresh exact-package Core/Web restored configuration, protected fixture credential and SQLite operator login.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage", choices=("prepare", "verify"))
    args = cli.parse_args()
    globals()[args.stage]()
