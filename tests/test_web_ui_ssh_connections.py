"""Exercise the authenticated SSH operator page and real generic MCP dispatcher."""
import base64
from contextlib import closing
from html import unescape
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from homelab_commander import host_client, managed_ssh_state, web_ssh
from homelab_commander.policy_startup import CE_OPERATOR, PolicyRuntime
from homelab_commander.web_ui import OperatorAuth, make_server


class SSHWebFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.root = self.folder / "ssh"
        self.env = {host_client._MANAGED_ENV: str(self.root),
                    "HOMELAB_COMMANDER_AUDIT_FILE": str(self.folder / "audit.jsonl")}
        authfile = self.folder / "operator"
        authfile.write_text("test-only-key")
        self.operator = OperatorAuth(authfile)
        self.runtime = PolicyRuntime(self.folder / "policy")
        self.pages, self.sink = web_ssh.operator_pages(self.runtime, CE_OPERATOR, self.env)
        self.addCleanup(self.sink.close)
        self.web = make_server("127.0.0.1", 0, {"operations": []}, operator=self.operator, ssh_pages=self.pages)
        thread = threading.Thread(target=self.web.serve_forever)
        thread.start()
        self.addCleanup(self.web.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.web.shutdown)
        self.home = self.folder / "target-home"
        (self.home / ".ssh").mkdir(parents=True)
        self.keys = self.home / ".ssh" / "authorized_keys"
        self.user = pwd.getpwuid(os.geteuid()).pw_name
        self.pin = "SHA256:" + "A" * 43

    def request(self, form=None, login=True, path=web_ssh.PATH):
        headers = {}
        if login:
            headers["Authorization"] = "Basic " + base64.b64encode(b"operator:test-only-key").decode()
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        with closing(HTTPConnection("127.0.0.1", self.web.server_port, timeout=16)) as conn:
            conn.request("GET" if form is None else "POST", path,
                         urlencode(form) if form is not None else None, headers)
            reply = conn.getresponse()
            return reply.status, reply.read().decode()

    def prepare_form(self, name, nonce, port=2222):
        return {"intent": "prepare", "csrf": self.operator.csrf, "name": name, "host": "127.0.0.1",
                "user": self.user, "port": str(port), "fingerprint": self.pin, "nonce": nonce}

    def action(self, intent, target):
        return self.request({"intent": intent, "csrf": self.operator.csrf, "target": target})

    def copy_and_install(self, body):
        match = re.search(r'<textarea[^>]*id="ssh-install-command"[^>]*>(.*?)</textarea>', body, re.S)
        self.assertIsNotNone(match)
        self.assertIn('data-copy-ssh="ssh-install-command"', body)
        command = unescape(match.group(1))
        self.assertNotIn("PRIVATE KEY", command)
        subprocess.run(["sh", "-c", command], env={**os.environ, "HOME": str(self.home)},
                       capture_output=True, check=True)

    def fake_exchange(self, argv, request, *, decode=True):
        self.assertEqual(request, b"")
        result = subprocess.run(["sh", "-c", argv[-1]], env={**os.environ, "HOME": str(self.home)},
                                capture_output=True, check=True)
        return result.stdout

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen not installed")
    def test_operator_web_auth_name_test_revoke_and_offline_cleanup(self):
        self.assertEqual(self.request(login=False)[0], 401)
        self.assertIn("Connections", self.request()[1])
        prepare = self.prepare_form("Lab – Office", "111111111111")
        self.assertEqual(self.request(dict(prepare, csrf="wrong"))[0], 403)
        with patch.object(host_client, "_verified_host_key", return_value=b"ssh-ed25519 TEST\n"):
            status, body = self.request(prepare)
        self.assertEqual(status, 200)
        self.copy_and_install(body)
        profile = managed_ssh_state.list_profiles(self.env)["items"][0]
        self.assertEqual(profile["name"], "Lab – Office")
        self.assertIn("Configured", body)
        self.assertIn("<details>", body)
        self.assertNotIn("PRIVATE KEY", body)
        with patch.object(host_client, "_exchange", side_effect=self.fake_exchange), \
                patch.object(managed_ssh_state, "_authentication_denied", return_value=True):
            status, body = self.action("test", profile["target"])
            self.assertEqual(status, 200)
            self.assertIn("Last test successful", body)
            self.assertIn("data-local-time", body)
            status, body = self.action("revoke", profile["target"])
        self.assertEqual(status, 200)
        self.assertIn("SSH login rejected; private key deleted", body)
        self.assertFalse(managed_ssh_state.list_profiles(self.env)["items"])
        self.assertNotIn("PRIVATE KEY", (self.folder / "audit.jsonl").read_text())

    @unittest.skipUnless(shutil.which("sshd") and shutil.which("ssh-keygen") and os.geteuid() == 0,
                         "optional isolated real SSH daemon needs root and ssh tools")
    def test_actual_loopback_ssh_prepare_login_revoke_and_offline_cleanup(self):
        # A separate loopback-only process, disposable host key and authorized_keys.
        # No production SSH files, listeners, or accounts are changed.
        if not Path("/run/sshd").is_dir():
            self.skipTest("local SSH daemon runtime directory unavailable")
        hostkey = self.folder / "hostkey"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(hostkey)], check=True)
        self.pin = subprocess.check_output(["ssh-keygen", "-lf", str(hostkey) + ".pub"], text=True).split()[1]
        foreign = self.folder / "foreign"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(foreign)], check=True)
        foreign_key = Path(str(foreign) + ".pub").read_text()
        self.keys.write_text(foreign_key)
        self.keys.chmod(0o600)
        allowed = self.folder / "allowed-command"
        allowed.write_text("")
        force = self.folder / "fixture-command"
        force.write_text(f'''#!/bin/sh
export HOME="{self.home}"
if [ "$SSH_ORIGINAL_COMMAND" = "id -un" ]; then exec id -un; fi
if [ "$SSH_ORIGINAL_COMMAND" = "$(cat "{allowed}")" ]; then exec sh -c "$SSH_ORIGINAL_COMMAND"; fi
exit 1
''')
        force.chmod(0o700)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        config = self.folder / "sshd_config"
        config.write_text(f"""Port {port}
ListenAddress 127.0.0.1
HostKey {hostkey}
PidFile {self.folder / "fixture.pid"}
AuthorizedKeysFile {self.keys}
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM yes
PubkeyAuthentication yes
PermitRootLogin yes
StrictModes no
AllowUsers {self.user}
ForceCommand {force}
LogLevel INFO
""")
        log = (self.folder / "sshd.log").open("wb")
        self.addCleanup(log.close)
        daemon = subprocess.Popen([shutil.which("sshd"), "-D", "-e", "-f", str(config)], stdout=log, stderr=log)
        def stop():
            if daemon.poll() is None:
                daemon.terminate()
                daemon.wait(timeout=5)
        self.addCleanup(stop)
        for _ in range(50):
            if daemon.poll() is not None:
                self.skipTest("isolated SSH daemon unavailable on this test host")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.1):
                    break
            except OSError:
                time.sleep(.05)
        else:
            self.fail("isolated SSH listener never became ready")
        status, body = self.request(self.prepare_form("Lab – Online", "222222222222", port))
        self.assertEqual(status, 200)
        self.copy_and_install(body)
        item = managed_ssh_state.list_profiles(self.env)["items"][0]
        first = item["target"]
        allowed.write_text(managed_ssh_state.cleanup_command(self.user, managed_ssh_state._public_identity(self.root / first, first)))
        status, body = self.action("test", first)
        self.assertEqual(status, 200)
        if "Last test successful" not in body:
            self.fail("Isolated SSH test not confirmed: " + (self.folder / "sshd.log").read_text(errors="replace")[-1400:])
        status, body = self.request(self.prepare_form("Lab – Offline", "333333333333", port))
        self.assertEqual(status, 200)
        self.copy_and_install(body)
        second = next(row["target"] for row in managed_ssh_state.list_profiles(self.env)["items"] if row["target"] != first)
        preserved_key = (self.root / second / "identity.pub").read_text().strip()
        status, body = self.action("revoke", first)
        self.assertEqual(status, 200)
        self.assertIn("SSH login rejected; private key deleted", body)
        self.assertEqual(set(self.keys.read_text().splitlines()) - {""}, {foreign_key.strip(), preserved_key})
        self.assertFalse((self.root / first).exists())
        stop()
        status, body = self.action("revoke", second)
        self.assertEqual(status, 200)
        self.assertIn("Remote cleanup pending", body)
        self.assertIn("Retry revocation", body)
        self.assertFalse(managed_ssh_state.list_profiles(self.env)["items"])
        self.assertIn(preserved_key, self.keys.read_text())
        record = next(row for row in managed_ssh_state.list_profiles(self.env)["revoked"] if row["target"] == second)
        self.assertEqual(record["remote_cleanup"], "pending")
        hidden = next(p for p in self.root.glob(".revoked-*")
                      if managed_ssh_state._read_record(p / "revoke.json").get("target") == second)
        self.assertTrue((hidden / "identity").exists())
        allowed.write_text(record["cleanup_command"])
        daemon = subprocess.Popen([shutil.which("sshd"), "-D", "-e", "-f", str(config)], stdout=log, stderr=log)
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.1):
                    break
            except OSError:
                time.sleep(.05)
        else:
            self.fail("isolated SSH listener never became ready after restart")
        status, body = self.action("revoke", second)
        self.assertEqual(status, 200)
        self.assertIn("SSH login rejected; private key deleted", body)
        self.assertFalse((hidden / "identity").exists())
        self.assertEqual(self.keys.read_text().strip(), foreign_key.strip())
        self.assertNotIn("PRIVATE KEY", (self.folder / "audit.jsonl").read_text())
