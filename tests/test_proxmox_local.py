import json
import unittest
from homelab_commander import proxmox_local, proxmox_admin

TASK = 'UPID:pve:00000001:00000002:00000003:qmclone:100:root@pam:'
GUEST = {'node': 'pve', 'kind': 'vm', 'vmid': 100}

class LocalProxmoxTests(unittest.TestCase):
    def run_with(self, name, args, responses):
        calls = []
        def run(argv):
            calls.append(argv)
            item = responses.pop(0)
            return {'exit_code': 0, 'stdout': json.dumps(item)}
        result = json.loads(proxmox_local.execute(run, name, args))
        return result, calls

    def test_power_and_snapshots_submit_tasks(self):
        for name, extra, suffix in [('proxmox_guest_power', {'action': 'start'}, '/status/start'),
                                    ('proxmox_create_snapshot', {'snapshot': 'snap'}, '/snapshot'),
                                    ('proxmox_rollback_snapshot', {'snapshot': 'snap'}, '/snapshot/snap/rollback')]:
            with self.subTest(name=name):
                result, calls = self.run_with(name, {**GUEST, **extra}, [TASK])
                self.assertEqual(result['state'], 'submitted')
                self.assertTrue(calls[0][2].endswith(suffix))

    def test_clone_identity_and_destination_readback(self):
        args = {**GUEST, 'newid': 101, 'name': 'copy', 'storage': 'local'}
        result, calls = self.run_with('proxmox_clone_guest', args, [TASK])
        self.assertEqual(result['task'], TASK)
        self.assertIn('--full', calls[0])
        check = {k: v for k, v in args.items() if k != 'storage'} | {'task': TASK}
        result, _ = self.run_with('proxmox_verify_clone', check,
                                  [{'status': 'stopped', 'exitstatus': 'OK'}, {'name': 'copy'}, {'status': 'stopped'}])
        self.assertEqual(result['state'], 'verified')
        with self.assertRaises(proxmox_admin.ProxmoxAdminError):
            self.run_with('proxmox_clone_guest', args, [TASK.replace('qmclone:100', 'qmclone:200')])

    def test_backup_rejects_inactive_storage(self):
        with self.assertRaises(proxmox_admin.ProxmoxAdminError):
            self.run_with('proxmox_guest_backup', {**GUEST, 'storage': 'local'},
                          [{'status': 'running'}, [{'storage': 'local', 'active': 0}]])

    def test_restore_checks_inventory_and_submits_without_force_or_start(self):
        args = {**GUEST, 'storage': 'local', 'volume': 'local:backup/vzdump-qemu-100-2026_01_01.vma.zst'}
        task = TASK.replace('qmclone', 'qmrestore')
        result, calls = self.run_with('proxmox_guest_restore', args,
            [[{'volid': args['volume']}], [{'storage': 'local', 'active': 1}], '100', task])
        self.assertEqual(result['state'], 'submitted')
        self.assertEqual(calls[-1][calls[-1].index('--force') + 1], '0')
        self.assertEqual(calls[-1][calls[-1].index('--start') + 1], '0')

    def test_failed_or_truncated_response_is_not_success(self):
        for response in ({'exit_code': 1}, {'exit_code': 0, 'stdout_truncated': True, 'stdout': json.dumps(TASK)}):
            with self.assertRaises(proxmox_admin.ProxmoxAdminError):
                proxmox_local.execute(lambda _: response, 'proxmox_guest_delete', GUEST)

class LocalProxmoxEntryPointTests(unittest.TestCase):
    def test_registered_host_action_obeys_policy_and_returns_task(self):
        import os
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from homelab_commander.policy_resolver import configured_resolver
        from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
        from homelab_commander.semantic_approvals import SemanticApprovalQueue
        from homelab_commander.server import Server, configured_registry

        with TemporaryDirectory() as tmp:
            links = Path(tmp) / 'links.json'
            links.write_text(json.dumps({'lab': 'fixture-agent'}))
            with patch.dict(os.environ, {'HOMELAB_COMMANDER_AGENT_LINKS': str(links)}, clear=True):
                registry = configured_registry(os.environ)
                store = PolicyStore(Path(tmp) / 'policy.sqlite')
                operator = Actor('operator:fixture', Role.OPERATOR)
                guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                    'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'fixture', 'version': '1'}}})
                server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
                binding = next(b for b in server.operation_bindings.values() if b.id == 'proxmox.proxmox_guest_power')
                request = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {
                    'name': binding.tool, 'arguments': {'operation': binding.id, 'parameters': {
                        'target': 'lab', **GUEST, 'action': 'start'}}}}
                replies = [{'exit_code': 0, 'stdout': 'pve\n'}, {'exit_code': 0},
                           {'exit_code': 0, 'stdout': json.dumps(TASK)}]
                with patch('homelab_commander.host_client.host_exec', side_effect=replies) as run:
                    pending = json.loads(server.handle(request)['result']['content'][0]['text'])
                    self.assertEqual(pending['status'], 'approval required')
                    run.assert_not_called()
                    self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                    result = server.resume_semantic_approval(pending['job_id'])
                    self.assertFalse(result['isError'])
                    self.assertEqual(json.loads(result['content'][0]['text'])['task'], TASK)
                    self.assertEqual(run.call_args_list[-1].args[1][:3],
                                     ['pvesh', 'create', '/nodes/pve/qemu/100/status/start'])
                store.set_action(operator, 0, 'guest.start', forbidden=True)
                with patch('homelab_commander.host_client.host_exec') as run:
                    denied = server.handle(request)['result']
                    self.assertIn('operation forbidden', denied['content'][0]['text'])
                    run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
