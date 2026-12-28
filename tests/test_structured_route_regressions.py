"""Regression cases for independently reproduced 1.0.2 findings."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from homelab_commander.api_tools import bindings, discover
from homelab_commander.server import configured_registry


class P0ReviewFollowupTest(TestCase):
    def test_isolated_transport_validators_and_discovery(self):
        for kind in ('ssh', 'agent'):
            with self.subTest(kind=kind), TemporaryDirectory() as tmp:
                links = Path(tmp) / 'links.json'
                links.write_text(json.dumps({'lab': 'fixture-agent'}))
                env = ({'HOMELAB_COMMANDER_SSH_STATE': tmp} if kind == 'ssh'
                       else {'HOMELAB_COMMANDER_AGENT_LINKS': str(links)})
                profiles = {'lab': {}} if kind == 'ssh' else {}
                with patch.dict(os.environ, env, clear=True), \
                     patch('homelab_commander.host_client._managed_profiles', return_value=profiles):
                    registry = configured_registry(os.environ)
                    install = registry['commander_linux_package_install'].validate_arguments
                    remove = registry['commander_linux_package_remove'].validate_arguments
                    args = {'target': 'lab', 'manager': 'apt-get'}
                    self.assertTrue(install({**args, 'package': 'xz-utils'}))
                    self.assertFalse(install({**args, 'package': 'xz-utils-'}))
                    self.assertTrue(remove({**args, 'package': 'xz-utils'}))
                    self.assertFalse(remove({**args, 'package': 'xz-utils+'}))
                    self.assertTrue(remove({**args, 'package': 'g++:native'}))
                    self.assertTrue(install({**args, 'package': 'g++'}))
                    volume = registry['docker_remove_volume'].validate_arguments
                    self.assertTrue(volume({'target': 'lab', 'name': 'data'}))
                    self.assertFalse(volume({'target': 'lab', 'name': 'invalid name'}))

                    ops = {x['id']: x for x in discover(bindings(registry), {}, lambda _: True)['operations']}
                    for name in ('file_read', 'file_write'):
                        self.assertIn('lab', ops['host-agent.' + name]['targets'])
                    op = ops['host-agent.package_candidates']
                    self.assertEqual(op['parameters']['properties']['offset'], {'type': 'integer', 'minimum': 0})
                    call = {'provider': 'host-agent', 'resource': 'package_candidates',
                            'parameters': {'target': 'lab', 'offset': 100}}
                    reader = registry['api_read']
                    self.assertTrue(reader.validate_arguments(call))
                    for invalid in (-1, True, '100'):
                        self.assertFalse(reader.validate_arguments({**call, 'parameters': {
                            'target': 'lab', 'offset': invalid}}))
                    if kind == 'ssh':
                        rows = [{'name': f'pkg{i}'} for i in range(120)]
                        with patch('homelab_commander.ssh_packages.snapshot', return_value={
                            'report': {'packages': rows, 'truncated': False}}):
                            page = json.loads(reader.handler(call))['report']
                        self.assertEqual(page['packages'], rows[100:])
                        self.assertEqual(page['total'], 120)
                        self.assertIsNone(page['next_offset'])
                    else:
                        with patch('homelab_commander.host_client._gateway_call', return_value={
                            'report': {'packages': [{'name': 'pkg100'}]}}) as gateway:
                            page = json.loads(reader.handler(call))
                        gateway.assert_called_once_with('fixture-agent', {
                            'operation': 'package_candidates', 'offset': 100})
                        self.assertEqual(page['report']['packages'], [{'name': 'pkg100'}])
