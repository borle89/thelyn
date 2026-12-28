"""Fixture-based policy and transport tests; no Docker daemon is contacted."""
import json
import os
import shlex
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from homelab_commander.policy_resolver import configured_resolver
from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
from homelab_commander.semantic_approvals import SemanticApprovalQueue
from homelab_commander.server import Server, configured_registry
from test_structured_host_policy import report

CID = 'a' * 64
OLD = {'Memory': 16777216, 'MemorySwap': 67108864, 'MemoryReservation': 0,
       'NanoCpus': 0, 'CpuQuota': 0, 'CpuPeriod': 0, 'CpuShares': 0}
NEW = 33554432


class ResourceHostTest(TestCase):
    def test_transports_policy_and_mutation(self):
        for transport in ('agent', 'ssh'):
            with self.subTest(transport=transport), TemporaryDirectory() as tmp:
                links = Path(tmp) / 'links.json'
                links.write_text(json.dumps({'lab': 'fixture-agent'}))
                env = {'HOMELAB_COMMANDER_AGENT_LINKS': str(links)} if transport == 'agent' else {'HOMELAB_COMMANDER_SSH_STATE': tmp}
                state = dict(OLD)
                commands = []
                def execute(argv):
                    commands.append(argv)
                    if argv[1] == 'inspect':
                        return json.dumps([{'Id': CID, 'HostConfig': state.copy()}])
                    self.assertEqual(argv, ['docker', 'update', '--memory', str(NEW), '--memory-swap', str(OLD['MemorySwap']), '--cpus', '0.500000000', '--', CID])
                    state.update(Memory=NEW, NanoCpus=500000000)
                    return CID
                def gateway(identity, request):
                    return report(execute(request['argv']))
                def exchange(argv, data, **kwargs):
                    command = shlex.split(argv[0])
                    idx = command.index('docker')
                    return (execute(command[idx:]) + '\n__COMMANDER_GUEST_EXIT__=0\n').encode()
                with patch.dict(os.environ, env, clear=True), \
                     patch('homelab_commander.host_client._managed_profiles', return_value={'lab': {}} if transport == 'ssh' else {}), \
                     patch('homelab_commander.host_client._managed_argv', side_effect=lambda alias, profile, cmd: [cmd]), \
                     patch('homelab_commander.host_client._gateway_call', side_effect=gateway), \
                     patch('homelab_commander.host_client._exchange', side_effect=exchange):
                    registry = configured_registry(os.environ)
                    store = PolicyStore(Path(tmp) / 'policy.sqlite')
                    operator = Actor('operator:fixture', Role.OPERATOR)
                    guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                    queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                    server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry), local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                    server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                    server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                    binding = next(b for b in server.operation_bindings.values() if b.id == 'docker.docker_update_container_resources')
                    params = {'target':'lab', 'container_id':CID, 'memory_bytes':NEW, 'nano_cpus':500000000}
                    def call(p):
                        return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':binding.tool,'arguments':{'operation':binding.id,'parameters':p}}})['result']
                    invalid = call({**params, 'nano_cpus': True})
                    self.assertTrue(invalid['isError'])
                    pending = json.loads(call(params)['content'][0]['text'])
                    self.assertEqual(pending['status'], 'approval required')
                    self.assertEqual(commands, [])
                    self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                    result = server.resume_semantic_approval(pending['job_id'])
                    self.assertFalse(result['isError'], result)
                    self.assertEqual(state['Memory'], NEW)
                    self.assertEqual(state['NanoCpus'], 500000000)
                    self.assertEqual([x[1] for x in commands], ['inspect', 'update', 'inspect'])
                    commands.clear()
                    store.set_action(operator, 0, 'container.change', forbidden=True)
                    self.assertIn('operation forbidden', call(params)['content'][0]['text'])
                    self.assertEqual(commands, [])

    def test_provider_failure_on_each_transport(self):
        from homelab_commander.docker import DockerError
        for transport in ('agent', 'ssh'):
            with self.subTest(transport=transport), TemporaryDirectory() as tmp:
                links = Path(tmp) / 'links.json'
                links.write_text(json.dumps({'lab': 'fixture-agent'}))
                env = {'HOMELAB_COMMANDER_AGENT_LINKS': str(links)} if transport == 'agent' else {'HOMELAB_COMMANDER_SSH_STATE': tmp}
                with patch.dict(os.environ, env, clear=True), \
                     patch('homelab_commander.host_client._managed_profiles', return_value={'lab': {}} if transport == 'ssh' else {}), \
                     patch('homelab_commander.host_client._managed_argv', side_effect=lambda alias, profile, cmd: [cmd]), \
                     patch('homelab_commander.host_client._gateway_call', return_value={**report(), 'exit_code': 1}), \
                     patch('homelab_commander.host_client._exchange', return_value=b'failure\n__COMMANDER_GUEST_EXIT__=1\n'):
                    tool = configured_registry(os.environ)['docker_update_container_resources']
                    with self.assertRaises(DockerError):
                        tool.handler({'target':'lab', 'container_id':CID, 'memory_bytes':NEW})

    def test_conflicts_and_provider_failures(self):
        from homelab_commander.structured_host import docker_resource_update
        from homelab_commander.docker import DockerError
        params = {'container_id':CID, 'memory_bytes':NEW, 'nano_cpus':500000000}
        for overrides in ({'MemorySwap':0}, {'MemoryReservation':NEW+1}, {'CpuQuota':1}, {'CpuPeriod':1}):
            commands = []
            def run(argv):
                commands.append(argv)
                return {'exit_code':0, 'stdout':json.dumps([{'Id':CID, 'HostConfig':OLD | overrides}])}
            with self.subTest(overrides=overrides), self.assertRaises(DockerError):
                docker_resource_update(run, params)
            self.assertEqual(len(commands), 1)
        for replies in ([{'exit_code':1}],
                        [{'exit_code':0, 'stdout':json.dumps([{'Id':CID, 'HostConfig':OLD}])}, {'exit_code':1}, {'exit_code':0, 'stdout':json.dumps([{'Id':CID, 'HostConfig':OLD}])}],
                        [{'exit_code':0, 'stdout':json.dumps([{'Id':CID, 'HostConfig':OLD}])}, {'exit_code':0}, {'exit_code':0, 'stdout':json.dumps([{'Id':CID, 'HostConfig':OLD}])}]):
            with self.subTest(replies=replies), self.assertRaises(DockerError):
                docker_resource_update(lambda argv: replies.pop(0), params)
