import json
import unittest
from unittest.mock import Mock

from homelab_commander.host_client import HostClientError
from homelab_commander.structured_host import proxmox_pause


class HostPauseTests(unittest.TestCase):
    def test_suspend_submits_matching_task(self):
        task = 'UPID:lab:000AA:000BC:000DD:qmpause:101:operator@pve:'
        run = Mock(side_effect=[{'exit_code': 0, 'stdout': json.dumps({'status': 'running', 'qmpstatus': 'running'})},
                                {'exit_code': 0, 'stdout': json.dumps(task)}])
        self.assertEqual(json.loads(proxmox_pause(run, {'node': 'lab', 'vmid': 101, 'action': 'suspend'}))['task'], task)
        self.assertEqual(run.call_args_list[1].args[0], ['pvesh', 'create', '/nodes/lab/qemu/101/status/suspend', '--output-format', 'json'])

    def test_stopped_guest_does_not_submit(self):
        run = Mock(return_value={'exit_code': 0, 'stdout': '{"status":"stopped"}'})
        with self.assertRaises(HostClientError):
            proxmox_pause(run, {'node': 'lab', 'vmid': 101, 'action': 'resume'})
        self.assertEqual(run.call_count, 1)

    def test_wrong_task_is_unconfirmed(self):
        run = Mock(side_effect=[{'exit_code': 0, 'stdout': '{"status":"running","qmpstatus":"paused"}'},
                                {'exit_code': 0, 'stdout': json.dumps('UPID:lab:000AA:000BC:000DD:qmresume:102:operator@pve:')}])
        with self.assertRaises(HostClientError):
            proxmox_pause(run, {'node': 'lab', 'vmid': 101, 'action': 'resume'})

    def test_registered_host_routes_use_selected_transport(self):
        import os
        from unittest.mock import patch
        from homelab_commander.server import configured_registry
        task = 'UPID:lab:000AA:000BC:000DD:qmpause:101:operator@pve:'
        for transport in ('managed-ssh', 'outbound-agent'):
            with self.subTest(transport=transport), patch.dict(os.environ, {}, clear=True), \
                    patch('homelab_commander.host_client._outbound_catalog', return_value=({'host1': {'transport': transport}}, {})), \
                    patch('homelab_commander.host_client._managed_profiles', return_value={}), \
                    patch('homelab_commander.host_client.host_exec') as execute:
                execute.side_effect = [
                    {'exit_code': 0, 'stdout': 'lab\n'}, {'exit_code': 0},
                    {'exit_code': 0, 'stdout': '{"status":"running","qmpstatus":"running"}'},
                    {'exit_code': 0, 'stdout': json.dumps(task)}]
                tool = configured_registry(os.environ)['proxmox_qemu_pause']
                args = {'target': 'host1', 'node': 'lab', 'vmid': 101, 'action': 'suspend'}
                self.assertTrue(tool.validate_arguments(args))
                self.assertEqual(json.loads(tool.handler(args))['task'], task)
                self.assertTrue(all(call.kwargs['transport'] == transport for call in execute.call_args_list))
