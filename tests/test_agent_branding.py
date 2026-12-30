"""Current product names and compatibility contracts for previously installed agents."""
import subprocess
import unittest
import shutil
import tempfile
from pathlib import Path
import tomllib

from homelab_commander.agent_release_naming import agent_asset_names, select_agent_asset, AGENT_RUNTIME_NAME
from homelab_commander.host_client import _encode_link, render_agent_install
from homelab_commander.agent_update import build_update_request
from homelab_commander.release_check import normalize_releases

class AgentBrandingTests(unittest.TestCase):
    def render(self, user, repair=False):
        return render_agent_install(server="https://thelyn.example", bundle_url="https://thelyn.example/agent",
            digest="a"*64, updater_url="https://thelyn.example/updater", updater_digest="b"*64,
            user=user, ca_pem=None, code=None if repair else _encode_link(bytes(32)), repair=repair)

    def test_fresh_old_default_account_and_new_heredoc(self):
        command = self.render("rootine-agent")
        self.assertIn("agent_user=thelyn-agent", command)
        self.assertIn("sudo sh <<'THELYN_AGENT_INSTALL'", command)
        self.assertNotIn("Rootine Host Agent", command)
        self.assertNotIn("agent_user=rootine-agent", command)
        self.assertIn("Description=Thelyn Host Agent", command)
        self.assertIn("Alias=thelyn-agent.service", command)
        self.assertIn("agent_user=custom-agent", self.render("custom-agent"))
        subprocess.run(["sh", "-n"], input=command, text=True, check=True)

    def test_repair_legacy_account_and_inventory_remain_exact(self):
        command = self.render("rootine-agent", repair=True)
        self.assertIn("agent_user=rootine-agent", command)
        self.assertNotIn(" enroll ", command)
        self.assertIn("rootine-agent-updater", command)
        subprocess.run(["sh", "-n"], input=command, text=True, check=True)
        request = build_update_request({"version":"v0.2.2", "artifact_url":"https://thelyn.example/agent",
            "sha256":"a"*64}, "v0.2.2", "linux-amd64")
        self.assertEqual(request["inventory"]["files"], [{"path": AGENT_RUNTIME_NAME, "sha256":"a"*64}])
        self.assertEqual(AGENT_RUNTIME_NAME, "rootine-host-agent")

    @unittest.skipUnless(shutil.which("systemctl"), "systemctl required for isolated alias test")
    def test_service_alias_and_legacy_disable(self):
        # No running system manager, host service or account is touched.
        command = self.render("rootine-agent")
        unit = command.split('cat > "$unit_tmp" <<UNIT\n', 1)[1].split("\nUNIT", 1)[0]
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            units = root / "etc/systemd/system"
            units.mkdir(parents=True)
            legacy = units / "homelab-commander-agent.service"
            legacy.write_text(unit+"\n")
            target = root / "usr/lib/systemd/system/multi-user.target"
            target.parent.mkdir(parents=True)
            target.write_text("[Unit]\nDescription=Test target\n")
            subprocess.run(["systemctl", "--root="+work, "enable", legacy.name], check=True, capture_output=True)
            alias = units / "thelyn-agent.service"
            self.assertTrue(alias.is_symlink())
            self.assertEqual(Path(alias.readlink()).name, legacy.name)
            subprocess.run(["systemctl", "--root="+work, "disable", legacy.name], check=True, capture_output=True)
            self.assertFalse(alias.is_symlink())
            self.assertTrue(legacy.is_file())

    def test_branded_cli_aliases_preserve_legacy_entry_points(self):
        root = Path(__file__).resolve().parents[1]
        scripts = tomllib.loads((root / "pyproject.toml").read_text())["project"]["scripts"]
        for old, target in scripts.items():
            if old.startswith(("commander-", "homelab-commander-")):
                new = old.replace("homelab-commander-", "thelyn-", 1) if old.startswith("homelab-commander-") else old.replace("commander-", "thelyn-", 1)
                self.assertEqual(scripts[new], target)

    def test_asset_aliases_remain_exact_and_discoverable(self):
        for updater in (False, True):
            canonical, historical = agent_asset_names("linux-amd64", updater)
            for name in (canonical, historical):
                self.assertEqual(select_agent_asset({name}, "linux-amd64", updater), name)
            with self.assertRaises(ValueError):
                select_agent_asset({canonical, historical}, "linux-amd64", updater)
            with self.assertRaises(ValueError):
                select_agent_asset({"unrelated"}, "linux-amd64", updater)
        for canonical_or_old in agent_asset_names("linux-amd64"):
            row = {"tag_name":"host-agent-v0.2.2", "assets":[{"name":canonical_or_old}]}
            self.assertEqual(normalize_releases([row])[0]["platforms"], ["linux-amd64"])

if __name__ == "__main__":
    unittest.main()
