"""Managed SSH profile state and precise local/remote cleanup regression tests."""
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander import host_client, managed_ssh_state as state


@unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen not installed")
class ManagedSSHStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "managed"
        self.env = {host_client._MANAGED_ENV: str(self.root)}
        self.home = Path(self.temp.name) / "target-home"
        (self.home / ".ssh").mkdir(parents=True)
        self.keys = self.home / ".ssh" / "authorized_keys"
        self.user = pwd.getpwuid(os.geteuid()).pw_name
        self.pin = "SHA256:" + "A" * 43

    def prepare(self, target, name):
        with patch.object(host_client, "_verified_host_key", return_value=b"ssh-ed25519 TEST\n"):
            command = host_client._prepare_managed(self.root, target, "127.0.0.1", self.user, 2222,
                                                   self.pin, name=name)
        self.assertIn("ssh-ed25519", command)
        self.assertNotIn("PRIVATE KEY", command)
        return (self.root / target / "identity.pub").read_text().strip()

    def fixture_exchange(self, argv, request, *, decode=True):
        self.assertEqual(request, b"")
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("IdentitiesOnly=yes", argv)
        result = subprocess.run(["sh", "-c", argv[-1]], env={**os.environ, "HOME": str(self.home)},
                                capture_output=True, check=True)
        return result.stdout

    def test_free_name_status_and_confirmed_exact_revoke(self):
        self.assertEqual(state.list_profiles(self.env), {"items": [], "revoked": []})
        first = state.alias_for_name("Lab – Arbeitszimmer")
        second = state.alias_for_name("Lab – Arbeitszimmer")
        self.assertNotEqual(first, second)
        public = self.prepare(first, "Lab – Arbeitszimmer")
        other = self.prepare(second, "Other connection")
        self.keys.write_text(other + "\n" + public + "\n" + "# preserved comment\n")
        self.keys.chmod(0o600)
        items = state.list_profiles(self.env)["items"]
        self.assertEqual({row["name"] for row in items}, {"Lab – Arbeitszimmer", "Other connection"})
        self.assertTrue(all(row["status"] == "not_tested" for row in items))
        with patch.object(host_client, "_exchange", side_effect=self.fixture_exchange), \
                patch.object(state, "_authentication_denied", return_value=True):
            self.assertEqual(state.test(self.env, first)["status"], "ok")
            row = next(row for row in state.list_profiles(self.env)["items"] if row["target"] == first)
            self.assertEqual(row["status"], "ok")
            self.assertTrue(row["tested_at"])
            result = state.revoke(self.env, first)
        self.assertEqual(result["remote_cleanup"], "confirmed_absent")
        self.assertEqual(result["verification"], "denied")
        self.assertEqual(result["local_cleanup"], "complete")
        self.assertNotIn("cleanup_command", result)
        self.assertEqual(self.keys.read_text(), other + "\n# preserved comment\n")
        self.assertEqual(self.keys.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.root / first).exists())
        self.assertTrue((self.root / second / "identity").is_file())
        hidden = list(self.root.glob(".revoked-*"))
        self.assertEqual(len(hidden), 1)
        self.assertFalse((hidden[0] / "identity").exists())
        self.assertNotIn("PRIVATE KEY", json.dumps(state.list_profiles(self.env)))

    def test_altered_key_entry_is_not_mislabeled_as_removed(self):
        public = self.prepare("altered", "Altered public entry")
        altered = " ".join(public.split()[:2]) + " operator-edited"
        self.keys.write_text(altered + "\n")
        with patch.object(host_client, "_exchange", side_effect=self.fixture_exchange):
            result = state.revoke(self.env, "altered")
        self.assertEqual(result["remote_cleanup"], "pending")
        self.assertEqual(self.keys.read_text(), altered + "\n")
        self.assertNotIn("altered", host_client._managed_profiles(self.env))

    def test_offline_revoke_retains_private_key_and_retries(self):
        public = self.prepare("offline", "Offline")
        other = self.prepare("other", "Other")
        self.keys.write_text(public + "\n" + other + "\n")
        with patch.object(host_client, "_exchange", side_effect=TimeoutError()):
            with self.assertRaises(host_client.HostClientError):
                state.test(self.env, "offline")
            self.assertEqual(next(row for row in state.list_profiles(self.env)["items"]
                                  if row["target"] == "offline")["status"], "unconfirmed")
            result = state.revoke(self.env, "offline")
        self.assertEqual(result["remote_cleanup"], "pending")
        self.assertEqual(self.keys.read_text(), public + "\n" + other + "\n")
        self.assertNotIn("offline", host_client._managed_profiles(self.env))
        hidden = next(self.root.glob(".revoked-*"))
        self.assertTrue((hidden / "identity").exists())
        self.assertEqual(result["status"], "pending")
        repeated = state.list_profiles(self.env)["revoked"][0]
        self.assertEqual(repeated["remote_cleanup"], "pending")
        self.assertEqual(repeated["cleanup_command"], result["cleanup_command"])
        # Remote removal succeeds, but a network failure during the new login
        # must retain the private key and the confirmed cleanup receipt.
        with patch.object(host_client, "_exchange", side_effect=self.fixture_exchange), \
                patch.object(state, "_authentication_denied", side_effect=TimeoutError()):
            result = state.revoke(self.env, "offline")
        self.assertEqual(result["remote_cleanup"], "confirmed_absent")
        self.assertEqual(result["status"], "pending")
        self.assertTrue((hidden / "identity").exists())
        self.assertEqual(self.keys.read_text(), other + "\n")
        # A fresh successful login is not rejection either.
        with patch.object(host_client, "_exchange") as exchange, \
                patch.object(state, "_authentication_denied", return_value=False):
            result = state.revoke(self.env, "offline")
        exchange.assert_not_called()
        self.assertEqual(result["status"], "pending")
        self.assertTrue((hidden / "identity").exists())
        with patch.object(host_client, "_exchange") as exchange, \
                patch.object(state, "_authentication_denied", return_value=True):
            result = state.revoke(self.env, "offline")
        exchange.assert_not_called()
        self.assertEqual(result["status"], "revoked")
        self.assertEqual(result["local_cleanup"], "complete")
        self.assertFalse((hidden / "identity").exists())
        self.assertEqual(state.revoke(self.env, "offline"), result)
        self.assertTrue((self.root / "other" / "identity").exists())

    def test_authentication_rejection_requires_specific_ssh_error(self):
        target = "probe"
        self.prepare(target, "Probe")
        profile = host_client._managed_profiles(self.env)[target]
        prefix = f"{self.user}@127.0.0.1: ".encode()
        for code, err, accepted in (
            (255, prefix + b"Permission denied (publickey).", True),
            (255, b"ssh: connect to host 127.0.0.1 port 2222: Connection refused", False),
            (255, b"Host key verification failed.", False),
            (255, b"Connection timed out", False),
            (0, prefix + b"Permission denied (publickey).", False),
        ):
            with self.subTest(err=err, code=code), patch.object(subprocess, "run",
                    return_value=subprocess.CompletedProcess([], code, b"", err)) as call:
                self.assertEqual(state._authentication_denied(target, profile), accepted)
                argv = call.call_args.args[0]
                self.assertIn("IdentitiesOnly=yes", argv)
                self.assertIn("IdentityAgent=none", argv)
                self.assertIn("PreferredAuthentications=publickey", argv)
                self.assertIn("ControlPath=none", argv)
