"""Pin the published 1.1.0 installer shell templates through structural refactoring."""
import hashlib
import unittest
from homelab_commander import host_client, host_agent_install

class InstallerCharacterization(unittest.TestCase):
    def test_exact_shell_bytes(self):
        self.assertEqual(hashlib.sha256(host_agent_install._AGENT_BOOTSTRAP.encode()).hexdigest(), "10e30a941036d4030d53c9ec788ce6db06ffb7cc1c08c56f0096673d4f0a6b17")
        self.assertEqual(hashlib.sha256(host_agent_install._AGENT_REPAIR.encode()).hexdigest(), "8a8d29634d83e97193421bc63b377db1314d817fc800e925fcc7e8259545f6aa")
        self.assertIs(host_client.render_agent_install, host_agent_install.render_agent_install)
