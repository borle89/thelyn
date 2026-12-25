from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander import proxmox


class ProxmoxURLConfig(unittest.TestCase):
    def config(self, url):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "proxmox.json"
            path.write_text(json.dumps({"url": url, "credential_ref": "fixture"}))
            path.chmod(0o600)
            with patch.dict("os.environ", {"HOMELAB_COMMANDER_PROXMOX_CONFIG": str(path)}):
                return proxmox._configuration()

    def test_bad_authority_returns_adapter_error(self):
        for url in ("https://[::1", "https://proxy:bad", "https://proxy:70000", "https://proxy:0",
                    "https://@proxy", "https://:secret@proxy"):
            with self.subTest(case=url.split(":")[0]), self.assertRaisesRegex(
                proxmox.ProxmoxError, "^Proxmox target invalid$"
            ):
                self.config(url)

    def test_ipv6_dns_and_explicit_ports_still_work(self):
        for url in ("https://[::1]:8006/", "https://proxmox.example:8006/", "https://proxmox.example"):
            with self.subTest(url=url):
                self.assertEqual(self.config(url), (url.rstrip("/"), "fixture"))
