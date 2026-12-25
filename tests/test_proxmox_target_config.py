import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander import proxmox, proxmox_admin
from homelab_commander.targets import target_context


class ProxmoxTargetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "proxmox.json"

    def write(self, data):
        self.path.write_text(data if isinstance(data, str) else json.dumps(data))
        self.path.chmod(0o600)
        return str(self.path)

    def test_many_named_targets_have_no_legacy_file_size_ceiling(self):
        entries = {
            f"cluster-{i}": {"url": f"https://proxmox-{i}.example:8006/", "credential_ref": f"pve-{i}"}
            for i in range(500)
        }
        with patch.dict(os.environ, {"HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG": self.write(entries)}, clear=True):
            result = proxmox.configured_proxmox_targets()
            self.assertEqual(len(result), 500)
            self.assertEqual(result["cluster-499"]["url"], "https://proxmox-499.example:8006")
            with self.assertRaisesRegex(proxmox.ProxmoxError, "selection required"):
                proxmox._configuration()

    def test_legacy_config_remains_available(self):
        entry = {"url": "https://legacy.example:8006/", "credential_ref": "old"}
        with patch.dict(os.environ, {"HOMELAB_COMMANDER_PROXMOX_CONFIG": self.write(entry)}, clear=True):
            self.assertEqual(proxmox._configuration(), ("https://legacy.example:8006", "old"))
            self.assertEqual(set(proxmox.configured_proxmox_targets()), {"default"})

    def test_selected_mapping_is_used_by_both_adapters(self):
        selected = {"url": "https://selected.example:8006", "credential_ref": "specific"}
        with target_context("proxmox", selected), patch("homelab_commander.credentials.resolve_token", return_value="token") as resolve:
            with patch.object(proxmox, "_request", return_value=b'{"data": []}') as request:
                self.assertEqual(proxmox.cluster_guest_rows(), [])
                request.assert_called_once_with("https://selected.example:8006", "token")
            with patch.object(proxmox_admin.urllib.request, "build_opener") as build_opener:
                response = build_opener.return_value.open.return_value.__enter__.return_value
                response.read.return_value = b'{"data": {"status": "running"}}'
                proxmox_admin.guest_status({"node": "host", "kind": "vm", "vmid": 101})
                req = build_opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, "https://selected.example:8006/api2/json/nodes/host/qemu/101/status/current")
                self.assertEqual(req.get_header("Authorization"), "PVEAPIToken=token")
            self.assertEqual([call.args for call in resolve.call_args_list], [("specific",), ("specific",)])

    def test_duplicate_keys_and_insecure_files_are_rejected(self):
        with patch.dict(os.environ, {"HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG": self.write('{"x": {}, "x": {}}')}, clear=True):
            with self.assertRaisesRegex(proxmox.ProxmoxError, "configuration invalid"):
                proxmox.configured_proxmox_targets()
            self.path.chmod(0o644)
            with self.assertRaisesRegex(proxmox.ProxmoxError, "protected file rejected"):
                proxmox.configured_proxmox_targets()

    def test_empty_named_configuration_takes_precedence(self):
        with patch.dict(os.environ, {
            "HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG": self.write({}),
            "HOMELAB_COMMANDER_PROXMOX_CONFIG": "/not/read",
        }, clear=True):
            self.assertEqual(proxmox.configured_proxmox_targets(), {})
