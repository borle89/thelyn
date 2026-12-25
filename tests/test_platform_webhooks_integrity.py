"""Real signed marker and executing package bytes reach the outgoing worker."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from homelab_commander import __version__
from homelab_commander.webhook_integrity import canonical

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40


@unittest.skipUnless(shutil.which("openssl"), "Ed25519 openssl fixture required")
class IntegrityDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.received = []
        events = self.received
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                events.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
            def log_message(self, *_):
                pass
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        dst = self.root / "source" / "homelab_commander"
        shutil.copytree(ROOT / "src" / "homelab_commander", dst, ignore=shutil.ignore_patterns("__pycache__"))
        self.probe = dst / "integrity_fixture.py"
        self.original = b"value = 'original'\n"
        self.probe.write_bytes(self.original)
        self.private, self.public = self.root / "test-private.pem", self.root / "test-public.pem"
        # Test-only ephemeral signer; no deployment key generation or access.
        self.openssl("genpkey", "-algorithm", "Ed25519", "-out", str(self.private))
        self.openssl("pkey", "-in", str(self.private), "-pubout", "-out", str(self.public))
        self.marker = self.root / "signed.json"
        config = self.root / "config.json"
        config.write_text(json.dumps({"destinations": {"sink": {
            "url": f"http://127.0.0.1:{self.httpd.server_port}/sink",
            "events": ["integrity.signature_failed", "integrity.runtime_changed", "integrity.resolved"]}}}))
        config.chmod(0o600)
        self.env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "PYTHONPATH": str(dst.parent),
            "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_STATE": str(self.root / "outbox.sqlite"),
            "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG": str(config),
            "HOMELAB_COMMANDER_INTEGRITY_MANIFEST": str(self.marker),
            "HOMELAB_COMMANDER_INTEGRITY_PUBLIC_KEY": str(self.public),
            "HOMELAB_COMMANDER_INTEGRITY_SOURCE_SHA": SHA,
        }
        try:
            self.version = importlib.metadata.version("homelab-commander")
        except importlib.metadata.PackageNotFoundError:
            self.version = __version__

    def openssl(self, *args):
        return subprocess.check_output(["openssl", *args], stderr=subprocess.DEVNULL, timeout=10)

    def signed(self, expected, *, source=SHA, include_runtime=True, revision="first"):
        manifest = {"schema": 1, "state": "verified-private-fixture", "source_sha": source,
                    "candidate_id": "rc-" + source, "intended_versions": {"commander": "v" + self.version},
                    "build_run_id": revision}
        if include_runtime:
            manifest["runtime_files"] = [{"path": self.probe.name, "sha256": hashlib.sha256(expected).hexdigest()}]
        payload = self.root / "payload"
        payload.write_bytes(canonical(manifest))
        der = self.openssl("pkey", "-pubin", "-in", str(self.public), "-outform", "DER")
        signature = self.openssl("pkeyutl", "-sign", "-rawin", "-inkey", str(self.private), "-in", str(payload))
        return {"manifest": manifest, "algorithm": "Ed25519", "key_sha256": hashlib.sha256(der).hexdigest(),
                "signature": base64.b64encode(signature).decode()}

    def write(self, marker):
        self.marker.write_bytes(canonical(marker))

    def worker(self, code=0):
        result = subprocess.run([sys.executable, "-m", "homelab_commander.platform_webhooks", "--once"],
                                env=self.env, cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertNotIn(str(self.root), json.dumps(self.received))

    def test_signature_runtime_incident_and_same_baseline_resolution_via_worker(self):
        marker = self.signed(self.original)
        self.write(marker)
        self.worker()
        self.assertEqual(self.received, [])
        # A real cryptographic verification failure suppresses all runtime comparisons.
        self.probe.write_bytes(b"modified\n")
        broken = dict(marker)
        raw = base64.b64decode(broken["signature"])
        broken["signature"] = base64.b64encode(bytes([raw[0] ^ 1]) + raw[1:]).decode()
        self.write(broken)
        self.worker(1)
        self.worker(1)
        self.assertEqual([x["event_type"] for x in self.received], ["integrity.signature_failed"])
        self.assertEqual(self.received[0]["data"]["reason"], "signature_verification_failed")
        self.write(marker)
        self.worker()
        self.worker()
        self.assertEqual([x["event_type"] for x in self.received],
                         ["integrity.signature_failed", "integrity.runtime_changed"])
        changed = self.received[-1]["data"]
        self.assertEqual(changed["path"], "homelab_commander/integrity_fixture.py")
        self.assertEqual(changed["category"], "outgoing-worker.runtime_digest_mismatch")

        # A different valid signed baseline does not close an older incident.
        self.write(self.signed(b"modified\n", revision="different"))
        self.worker()
        self.assertEqual(len(self.received), 2)
        self.write(marker)
        self.probe.write_bytes(self.original)
        self.worker()
        self.worker()
        self.assertEqual(len(self.received), 3)
        resolved = self.received[-1]
        self.assertEqual(resolved["event_type"], "integrity.resolved")
        self.assertEqual(resolved["data"]["incident_id"], changed["incident_id"])
        self.assertEqual(resolved["data"]["category"], changed["category"])
        # A distinct failure after confirmed verifier recovery produces a new event.
        self.write(broken)
        self.worker(1)
        self.assertEqual(len(self.received), 4)
        self.assertEqual(self.received[-1]["event_type"], "integrity.signature_failed")
        self.assertNotEqual(self.received[-1]["event_id"], self.received[0]["event_id"])

    def test_valid_older_marker_is_not_an_invalid_signature(self):
        self.write(self.signed(self.original, include_runtime=False))
        self.worker(1)
        self.assertEqual(self.received, [])
        # Valid signature, but not the explicitly selected release source.
        self.write(self.signed(self.original, source="b" * 40))
        self.worker(1)
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0]["event_type"], "integrity.signature_failed")
        self.assertEqual(self.received[0]["data"]["reason"], "signed_artifact_identity_mismatch")

    def test_missing_runtime_file_is_not_healthy_or_a_signature_failure(self):
        self.write(self.signed(self.original))
        self.probe.unlink()
        self.worker()
        self.worker()
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0]["event_type"], "integrity.runtime_changed")
        initial = self.received[0]["data"]
        self.assertEqual(initial["category"], "outgoing-worker.runtime_file_unavailable")
        self.probe.write_bytes(self.original)
        self.worker()
        self.assertEqual(len(self.received), 2)
        self.assertEqual(self.received[1]["data"]["incident_id"], initial["incident_id"])
        self.assertEqual(self.received[1]["event_type"], "integrity.resolved")
