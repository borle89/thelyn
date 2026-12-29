import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander import host_client


class SSHPackageCheckTests(unittest.TestCase):
    def test_real_ssh_route_and_cached_selected_host(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            state = root / "state"
            state.mkdir(mode=0o700)
            for alias in ("one", "two"):
                directory = state / alias
                directory.mkdir(mode=0o700)
                (directory / "target.json").write_text(json.dumps({"host": alias, "user": "test", "port": 22}))
                for name in ("target.json", "identity", "known_hosts"):
                    path = directory / name
                    path.touch(exist_ok=True)
                    path.chmod(0o600)
            ssh = root / "ssh"
            ssh.write_text('''#!/bin/sh
case "$*" in
  *"cat /etc/os-release"*) printf 'ID=ubuntu\\n\\n__HC_EXIT_0\\n' ;;
  *"apt list --upgradable"*) printf 'Listing...\\nopenssl/stable 2 amd64 [upgradable from: 1]\\n\\n__HC_EXIT_0\\n' ;;
  *) exit 1 ;;
esac
''')
            ssh.chmod(0o700)
            env = {"HOMELAB_COMMANDER_SSH_STATE": str(state), "PATH": str(root) + os.pathsep + os.environ["PATH"]}
            with patch.dict(os.environ, env, clear=True):
                ops = host_client.host_agent_api_operations()
                self.assertIn("package_check", [x[0] for x in ops["read"]])
                self.assertIn("package_job", [x[0] for x in ops.get("write", ())])
                report = host_client.package_check("ssh:one")
                self.assertEqual(report["packages"], [{"name": "openssl", "installed_version": "1", "available_version": "2"}])
                self.assertEqual(host_client.package_candidates("one")["report"]["packages"], report["packages"])
                self.assertEqual(host_client.package_candidates("two")["status"], "unchecked")
                ssh.unlink()
                self.assertEqual(host_client.package_check("one")["status"], "unavailable")
                self.assertEqual(host_client.package_candidates("one")["evidence_state"], "stale")

    def test_dnf_and_apk_ssh_commands_and_failures(self):
        from homelab_commander import ssh_packages
        with tempfile.TemporaryDirectory() as root:
            profile = {"directory": Path(root), "host": "box", "user": "test", "port": 22}
            fixtures = [
                ([b"ID=fedora\n\n__HC_EXIT_0\n", b"vim.x86_64 2 repo\n\n__HC_EXIT_100\n", b"0:1-1\n__HC_EXIT_0\n"], "dnf", "0:1-1"),
                ([b"ID=alpine\n\n__HC_EXIT_0\n", b"busybox-1-r0 < 2-r0\n\n__HC_EXIT_0\n"], "apk", "1-r0"),
            ]
            for outputs, name, installed in fixtures:
                with self.subTest(manager=name), patch.object(host_client, "_exchange", side_effect=outputs) as exchange:
                    report = ssh_packages.check("box", profile)
                    self.assertEqual(report["status"], "checked_cached")
                    self.assertEqual(report["manager"], name)
                    self.assertEqual(report["packages"][0]["installed_version"], installed)
                    commands = [call.args[0][-1] for call in exchange.call_args_list]
                    self.assertTrue(any("--cacheonly" in c if name == "dnf" else "--no-network" in c for c in commands))
            with patch.object(host_client, "_exchange", side_effect=[b"ID=fedora\n\n__HC_EXIT_0\n", b"bad output\n\n__HC_EXIT_100\n"]):
                self.assertEqual(ssh_packages.check("box", profile)["status"], "unavailable")
            with patch.object(host_client, "_exchange", return_value=b"ID=unknown\n\n__HC_EXIT_0\n"):
                self.assertEqual(ssh_packages.check("box", profile)["status"], "unsupported")

    def test_display_truncation_does_not_limit_full_discovery(self):
        from homelab_commander import ssh_packages
        rows = ''.join(f'pkg{i}/stable 2 amd64 [upgradable from: 1]\n' for i in range(120))
        responses = [b'ID=ubuntu\n\n__HC_EXIT_0\n', (rows + '\n__HC_EXIT_0\n').encode()]
        with patch.object(host_client, '_managed_argv', return_value=[]), patch.object(host_client, '_exchange', side_effect=responses + [b'\n__HC_EXIT_1\n'] + responses + [b'\n__HC_EXIT_1\n'] * 2):
            display = ssh_packages.check('box', {})
            full = ssh_packages.check('box', {}, full=True)
        self.assertTrue(display['truncated'])
        self.assertEqual(len(display['packages']), 100)
        self.assertFalse(full['truncated'])
        self.assertEqual(len(full['packages']), 120)

    def test_manager_semantics(self):
        from homelab_commander import ssh_packages
        self.assertEqual(ssh_packages.manager('ID=rocky\nID_LIKE="rhel fedora"'), "dnf")
        self.assertEqual(ssh_packages.parse("dnf", "vim.x86_64 2 repo"), [{"name": "vim.x86_64", "installed_version": "", "available_version": "2"}])
        self.assertEqual(ssh_packages.parse("apk", "busybox-1.0-r0 < 1.1-r0"), [{"name": "busybox", "installed_version": "1.0-r0", "available_version": "1.1-r0"}])


if __name__ == "__main__":
    unittest.main()
