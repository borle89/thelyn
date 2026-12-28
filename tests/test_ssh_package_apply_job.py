"""Exercise detached SSH workers using isolated fake package commands."""
import base64
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from homelab_commander import host_client, ssh_package_jobs, ssh_packages


class SSHApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / 'home'
        self.home.mkdir()
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.release = root / 'release'
        self.release.write_text('ID=ubuntu\n')
        profile = {'directory': self.home, 'host': 'one', 'user': 'test', 'port': 22}
        report = {'status': 'checked_cached', 'manager': 'apt', 'metadata': 'local_cache',
                  'packages': [{'name': n, 'installed_version': '1', 'available_version': '2'}
                               for n in ('alpha', 'beta')], 'truncated': False}
        ssh_packages.record(profile, report)
        for name in ('alpha', 'beta'):
            (self.home / name).write_text('1')
        self.command('dpkg-query', '#!/bin/sh\nfor last do :; done\ncat "$HOME/$last"\n')
        self.command('apt-get', '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/calls"\nprintf 2 > "$HOME/alpha"\nprintf 2 > "$HOME/beta"\n')
        original_encode = base64.b64encode

        def encode(data):
            return original_encode(data.replace(b'/etc/os-release', str(self.release).encode()))

        def exchange(argv, data, **kwargs):
            _, script = argv
            script = script.replace('/etc/os-release', str(self.release))
            env = dict(os.environ, HOME=str(self.home), PATH=str(self.bin) + os.pathsep + os.environ['PATH'])
            return subprocess.check_output(['sh', '-c', script], env=env, timeout=5)

        patches = [patch.object(ssh_package_jobs.base64, 'b64encode', side_effect=encode),
                   patch.object(ssh_packages, 'check', return_value=report),
                   patch.object(host_client, '_managed_profiles', return_value={'one': profile}),
                   patch.object(host_client, '_managed_argv', side_effect=lambda a, p, s: (a, s)),
                   patch.object(host_client, '_exchange', side_effect=exchange)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def command(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o700)

    def start(self, job, all_packages=False, packages=None):
        return host_client.package_job('ssh:one', job, 'apply', all_packages, packages or [])

    def result(self, job):
        for _ in range(250):
            result = host_client.package_job_status('ssh:one', job)
            if result['status'] not in ('queued', 'running'):
                return result
            time.sleep(.02)
        self.fail('worker did not complete')

    def test_selected_apply_and_exact_request_idempotence(self):
        job = 'a' * 32
        self.assertEqual(self.start(job, packages=['alpha'])['status'], 'accepted')
        self.assertEqual(self.start(job, packages=['alpha'])['status'], 'accepted')
        result = self.result(job)
        self.assertEqual(result['request_digest'], ssh_package_jobs._digest(
            {'job_id': job, 'action': 'apply', 'all': False, 'packages': ['alpha']}))
        self.assertEqual((result['status'], result['changed'], result['not_applied'], result['unconfirmed']),
                         ('applied', 1, 0, 0))
        self.assertEqual(result['changes'], [{'name': 'alpha', 'before': '1', 'candidate': '2',
                                              'after': '2', 'status': 'applied'}])
        self.assertEqual((self.home / 'calls').read_text().splitlines(), ['-y --only-upgrade install alpha'])
        with self.assertRaises((host_client.HostClientError, subprocess.CalledProcessError)):
            self.start(job, packages=['beta'])
        self.assertEqual(len((self.home / 'calls').read_text().splitlines()), 1)

    def test_all_apply_reports_partial_from_readback(self):
        self.command('apt-get', '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/calls"\nprintf 2 > "$HOME/alpha"\n')
        job = 'b' * 32
        self.start(job, all_packages=True)
        result = self.result(job)
        self.assertEqual((result['status'], result['changed'], result['not_applied'], result['unconfirmed']),
                         ('partial', 1, 1, 0))
        self.assertEqual({row['name']: row['status'] for row in result['changes']},
                         {'alpha': 'applied', 'beta': 'not_applied'})
        self.assertEqual((self.home / 'calls').read_text().strip(), '-y --only-upgrade install alpha beta')

    def test_more_than_100_candidates_apply_and_read_back_in_pages(self):
        names = [f"pkg{number:03d}" for number in range(120)]
        report = {'status': 'checked_cached', 'manager': 'apt', 'metadata': 'local_cache',
                  'packages': [{'name': name, 'installed_version': '1', 'available_version': '2'}
                               for name in names], 'truncated': False}
        for name in names:
            (self.home / name).write_text('1')
        self.command('apt-get', '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/calls"\nshift 3\nfor name do printf 2 > "$HOME/$name"; done\n')
        with patch.object(ssh_packages, 'check', return_value=report):
            job = 'f' * 32
            self.start(job, all_packages=True)
            result = self.result(job)
            self.assertEqual((result['status'], result['changed'], len(result['changes'])), ('applied', 120, 100))
            self.assertEqual(result['next_offset'], 100)
            second = host_client.package_job_status('ssh:one', job, offset=100)
            self.assertEqual(len(second['changes']), 20)
            self.assertEqual({row['name'] for row in result['changes'] + second['changes']}, set(names))
            self.assertIsNone(second['next_offset'])
            self.assertEqual(len((self.home / 'calls').read_text().splitlines()), 1)
            self.start(job, all_packages=True)
            self.assertEqual(len((self.home / 'calls').read_text().splitlines()), 1)

    def test_more_than_100_selected_are_accepted(self):
        names = [f"pkg{number:03d}" for number in range(120)]
        self.assertTrue(host_client._is_package_job({'operation': 'package_job', 'job_id': 'a' * 32,
                                                    'action': 'apply', 'all': False, 'packages': names}))

    def test_more_than_100_selected_are_applied(self):
        names = [f"sel{number:03d}" for number in range(120)]
        report = {'status': 'checked_cached', 'manager': 'apt', 'metadata': 'local_cache',
                  'packages': [{'name': name, 'installed_version': '1', 'available_version': '2'}
                               for name in names], 'truncated': False}
        for name in names:
            (self.home / name).write_text('1')
        self.command('apt-get', '#!/bin/sh\nshift 3\nfor name do printf 2 > "$HOME/$name"; done\n')
        with patch.object(ssh_packages, 'check', return_value=report):
            job = '1' * 32
            self.start(job, packages=names)
            result = self.result(job)
            self.assertEqual((result['status'], result['changed']), ('applied', 120))
            self.assertEqual(len(host_client.package_job_status('ssh:one', job, offset=100)['changes']), 20)

    def test_non_candidate_never_runs_apply(self):
        job = 'c' * 32
        try:
            self.start(job, packages=['other'])
        except host_client.HostClientError as exc:
            self.assertNotIn('not supported', str(exc))
        else:
            self.assertEqual(self.result(job)['status'], 'not_candidate')
        self.assertFalse((self.home / 'calls').exists())

    def test_unavailable_candidates_never_run_apply(self):
        with patch.object(ssh_packages, 'check', return_value={'status': 'unavailable'}):
            with self.assertRaises(host_client.HostClientError):
                self.start('e' * 32, all_packages=True)
        self.assertFalse((self.home / 'calls').exists())

    def test_corrupt_readback_is_rejected(self):
        lines = ['a' * 64, 'apply_terminal', 'result', 'apt', '0', 'alpha 1 2 bad/version']
        with self.assertRaises(host_client.HostClientError):
            ssh_package_jobs._apply_status('b' * 32, lines)

    def test_failed_command_and_unreadable_after_are_truthful(self):
        self.command('apt-get', '#!/bin/sh\nrm "$HOME/alpha"\nexit 9\n')
        job = 'd' * 32
        self.start(job, packages=['alpha'])
        result = self.result(job)
        self.assertEqual((result['status'], result['exit_code'], result['unconfirmed']), ('unconfirmed', 9, 1))
        self.assertEqual(result['changes'][0]['status'], 'unconfirmed')


if __name__ == '__main__':
    unittest.main()
