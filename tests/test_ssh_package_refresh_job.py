import base64
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from homelab_commander import host_client, ssh_package_jobs


class SSHRefreshTests(unittest.TestCase):
    def test_detached_refresh_target_isolation_and_idempotence(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'apt-get').write_text('#!/bin/sh\nprintf "run\\n" >> "$HOME/calls"\nexit 0\n')
            (bin_dir / 'apt-get').chmod(0o700)
            release = root / 'release'
            release.write_text('ID=ubuntu\n')
            homes = {}
            for name in ('one', 'two'):
                homes[name] = root / name
                homes[name].mkdir()
            profiles = {name: {'directory': homes[name], 'host': name, 'user': 'test', 'port': 22} for name in homes}
            job = 'a' * 32
            def exchange(argv, data, **kwargs):
                alias, script = argv
                env = dict(os.environ, HOME=str(homes[alias]), PATH=str(bin_dir) + os.pathsep + os.environ['PATH'])
                script = script.replace('/etc/os-release', str(release))
                return subprocess.check_output(['sh', '-c', script], env=env, timeout=5)
            encode = base64.b64encode
            def fixture_encode(data):
                return encode(data.replace(b'/etc/os-release', str(release).encode()))
            with patch.object(ssh_package_jobs.base64, 'b64encode', side_effect=fixture_encode), patch.object(host_client, '_managed_profiles', return_value=profiles), patch.object(host_client, '_resolve_outbound', return_value=None), patch.object(host_client, '_managed_argv', side_effect=lambda a, p, s: (a, s)), patch.object(host_client, '_exchange', side_effect=exchange):
                args = ('ssh:one', job, 'refresh', False, [])
                self.assertEqual(host_client.package_job(*args)['status'], 'accepted')
                self.assertEqual(host_client.package_job(*args)['status'], 'accepted')
                for _ in range(100):
                    result = host_client.package_job_status('ssh:one', job)
                    if result['status'] == 'refreshed':
                        break
                    time.sleep(.02)
                self.assertEqual(result['status'], 'refreshed')
                self.assertEqual(result['request_digest'], ssh_package_jobs._digest({'job_id': job, 'action': 'refresh', 'all': False, 'packages': []}))
                self.assertEqual((homes['one'] / 'calls').read_text(), 'run\n')
                with self.assertRaises((host_client.HostClientError, subprocess.CalledProcessError)):
                    host_client.package_job_status('ssh:two', job)
                with self.assertRaises(host_client.HostClientError):
                    host_client.package_job('ssh:one', job, 'apply', False, ['x'])
                (homes['one'] / '.local/state/homelab-commander/package-jobs' / job / 'digest').write_text('b' * 64)
                with self.assertRaises((host_client.HostClientError, subprocess.CalledProcessError)):
                    host_client.package_job(*args)
                self.assertEqual((homes['one'] / 'calls').read_text(), 'run\n')
                (bin_dir / 'apt-get').write_text('#!/bin/sh\nexit 17\n')
                failed_job = 'c' * 32
                host_client.package_job('ssh:two', failed_job, 'refresh', False, [])
                for _ in range(100):
                    failure = host_client.package_job_status('ssh:two', failed_job)
                    if failure['status'] == 'failed':
                        break
                    time.sleep(.02)
                self.assertEqual((failure['status'], failure['exit_code']), ('failed', 17))
                release.write_text('ID=unknown\n')
                unsupported_job = 'd' * 32
                host_client.package_job('ssh:two', unsupported_job, 'refresh', False, [])
                for _ in range(100):
                    unsupported = host_client.package_job_status('ssh:two', unsupported_job)
                    if unsupported['status'] == 'unsupported':
                        break
                    time.sleep(.02)
                self.assertEqual(unsupported['status'], 'unsupported')

    def test_contract(self):
        self.assertTrue(host_client._package_job_args({'target': 'ssh:one', 'job_id': 'a'*32, 'action': 'refresh', 'all': False, 'packages': []}))
        self.assertFalse(host_client._package_job_args({'target': 'ssh:../bad', 'job_id': 'a'*32, 'action': 'refresh', 'all': False, 'packages': []}))


if __name__ == '__main__':
    unittest.main()
