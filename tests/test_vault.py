import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander.credentials import resolve_token
from homelab_commander.proxmox import ProxmoxError


class VaultFixture(unittest.TestCase):
    def test_file_compatibility_and_vault_reply(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            auth = folder / "auth"
            auth.write_text("synthetic-vault-auth")
            auth.chmod(0o600)
            mapping = folder / "mapping.json"
            data = {"credentials": {"old": str(auth)}}
            mapping.write_text(json.dumps(data))
            mapping.chmod(0o600)
            with patch.dict(os.environ, {"HOMELAB_COMMANDER_CREDENTIALS_CONFIG": str(mapping)}):
                self.assertEqual(resolve_token("old"), "synthetic-vault-auth")
                data["vault"] = {"url": "https://vault.example.invalid", "mount": "secret",
                                 "auth_token_file": str(auth), "references": {"new": "commander/gitea"}}
                mapping.write_text(json.dumps(data))
                with patch("homelab_commander.vault.build_opener") as opener:
                    opener.return_value.open.return_value = io.BytesIO(
                        b'{"data":{"data":{"token":"synthetic-target-token"}}}')
                    self.assertEqual(resolve_token("new"), "synthetic-target-token")
                    request = opener.return_value.open.call_args.args[0]
                    self.assertEqual(request.full_url, "https://vault.example.invalid/v1/secret/data/commander/gitea")
                    self.assertEqual(request.get_header("X-vault-token"), "synthetic-vault-auth")
                    self.assertEqual(resolve_token("old"), "synthetic-vault-auth")
                    opener.return_value.open.side_effect = OSError("synthetic-vault-auth")
                    with self.assertRaisesRegex(ProxmoxError, "^vault credential unavailable$"):
                        resolve_token("new")
                data["vault"]["references"]["old"] = "commander/old"
                mapping.write_text(json.dumps(data))
                with self.assertRaisesRegex(ProxmoxError, "mapping invalid"):
                    resolve_token("old")
