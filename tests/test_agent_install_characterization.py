"""Pin the accepted 1.1.1 installer shell templates before structural refactoring."""
import hashlib
import unittest
from homelab_commander import host_client, host_agent_install

class InstallerCharacterization(unittest.TestCase):
    def test_exact_shell_bytes(self):
        self.assertEqual(hashlib.sha256(host_agent_install._AGENT_BOOTSTRAP.encode()).hexdigest(), "bc81a5007a30cc8e6720c85cafcf0d66a506e3d2a7a328922796e294f1357881")
        self.assertEqual(hashlib.sha256(host_agent_install._AGENT_REPAIR.encode()).hexdigest(), "16606768f4bfb3c2cea344c117a2bca051cefbaf219a153013dac2d1fe35177d")
        self.assertIs(host_client.render_agent_install, host_agent_install.render_agent_install)
