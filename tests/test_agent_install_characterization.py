"""Pin the branding-adjusted installer templates; functional tests cover behavior."""
import hashlib
import unittest
from homelab_commander import host_client, host_agent_install

class InstallerCharacterization(unittest.TestCase):
    def test_exact_shell_bytes(self):
        self.assertEqual(hashlib.sha256(host_agent_install._AGENT_BOOTSTRAP.encode()).hexdigest(), "7e0081a0483bcebc0b1f50c28d905bc26ae51bbbcc2d6f5e2ef4b876b53942d7")
        self.assertEqual(hashlib.sha256(host_agent_install._AGENT_REPAIR.encode()).hexdigest(), "8a8d29634d83e97193421bc63b377db1314d817fc800e925fcc7e8259545f6aa")
        self.assertIs(host_client.render_agent_install, host_agent_install.render_agent_install)
