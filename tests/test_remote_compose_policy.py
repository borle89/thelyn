import json
import os
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from homelab_commander.compose import Compose
from homelab_commander.docker import DOCKER_TARGETS_ENV
from homelab_commander.policy_resolver import configured_resolver
from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
from homelab_commander.semantic_approvals import SemanticApprovalQueue
from homelab_commander.server import Server, configured_registry

CLIENT = Actor('client:fixture', Role.EXTERNAL)
OPERATOR = Actor('operator:fixture', Role.OPERATOR)
IMAGE = 'sha256:' + 'a' * 64


class RemoteComposePolicy(unittest.TestCase):
    def test_controller_apply_and_receipt_rechecks(self):
        for kind in ('ssh', 'agent'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'targets.json'
                config = {'host': kind + ':box', 'remote_socket': '/run/docker.sock',
                          'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
                path.write_text(json.dumps({'remote': config}))
                env = {DOCKER_TARGETS_ENV: str(path)}
                route = 'host:box' if kind == 'ssh' else 'agent:identity'
                with patch.dict(os.environ, env), patch('homelab_commander.policy_resolver.structured_host_identity', return_value=route) as resolve:
                    registry = configured_registry(env)
                    store = PolicyStore(Path(tmp) / 'policy.sqlite')
                    queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                    policy = InvocationPolicy(DecisionAdapter(store), CLIENT, configured_resolver())
                    server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                    local_writes=frozenset(registry), invocation_policy=policy,
                                    semantic_approval_queue=queue)
                    binding = next(b for b in server.operation_bindings.values() if b.id == 'compose.compose_apply_stack')
                    calls = []
                    def run(target, argv):
                        calls.append((target, argv))
                        return json.dumps({'services': {'web': {}}}) if 'config' in argv else ''
                    def invoke():
                        return server._call_registered(binding.legacy_name, binding.canonical({'target': 'remote'}),
                                                       binding=binding, parameters={'target': 'remote'})
                    with patch('homelab_commander.remote_compose.run', side_effect=run), patch.object(Compose, '_running_images', return_value={'web': IMAGE}):
                        response = invoke()
                        job = json.loads(response['content'][0]['text'])['job_id']
                        self.assertEqual(calls, [])
                        queue.decide(OPERATOR, job, approve=True)
                        self.assertFalse(server.resume_semantic_approval(job)['isError'])
                        self.assertTrue(any('up' in argv for _, argv in calls))
                        self.assertEqual(calls[-1][0], config)
                        calls.clear()
                        job = json.loads(invoke()['content'][0]['text'])['job_id']
                        queue.decide(OPERATOR, job, approve=True)
                        resolve.return_value = 'host:other' if kind == 'ssh' else 'agent:other'
                        self.assertTrue(server.resume_semantic_approval(job)['isError'])
                        self.assertFalse(calls)
                        resolve.return_value = route
                        job = json.loads(invoke()['content'][0]['text'])['job_id']
                        queue.decide(OPERATOR, job, approve=True)
                        path.write_text(json.dumps({'remote': {**config, 'compose_file': '/srv/other.yml'}}))
                        self.assertTrue(server.resume_semantic_approval(job)['isError'])
                        self.assertFalse(calls)
                        path.write_text(json.dumps({'remote': config}))
                        state = store.set_action(OPERATOR, 0, 'container.update', ask=False)
                        self.assertFalse(invoke()['isError'])
                        calls.clear()
                        resolve.side_effect = [route, 'host:other' if kind == 'ssh' else 'agent:other']
                        self.assertTrue(invoke()['isError'])
                        self.assertFalse(calls)
                        resolve.side_effect = None
                        resolve.return_value = route
                        store.set_action(OPERATOR, state.revision, 'container.update', forbidden=True)
                        self.assertIn('operation forbidden', invoke()['content'][0]['text'])
                        self.assertFalse(calls)

    def test_update_and_lifecycle_policy_dispatch_and_receipts(self):
        cases = (
            ('compose_update_service', 'container.update', {'project': 'example', 'service': 'web',
             'expected_containers': ['a' * 64], 'expected_image_id': IMAGE,
             'reference': 'registry.example/web@sha256:' + 'b' * 64}, 'update_service'),
            ('compose_change_service_running', 'container.start', {'service': 'web', 'action': 'start'}, 'change_service_running'),
            ('compose_change_service_running', 'container.stop', {'service': 'web', 'action': 'stop'}, 'change_service_running'),
            ('compose_restart_service', 'container.restart', {'service': 'web'}, 'restart_service'),
            ('compose_remove_stack', 'container.remove', {}, 'remove_stack'),
        )
        for kind in ('ssh', 'agent'):
            for name, action, args, method in cases:
                with self.subTest(kind=kind, action=action), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'targets.json'
                    config = {'host': kind + ':box', 'remote_socket': '/run/docker.sock',
                              'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
                    path.write_text(json.dumps({'remote': config}))
                    env = {DOCKER_TARGETS_ENV: str(path)}
                    route = 'host:box' if kind == 'ssh' else 'agent:identity'
                    with patch.dict(os.environ, env), patch('homelab_commander.policy_resolver.structured_host_identity', return_value=route) as resolve:
                        registry = configured_registry(env)
                        store = PolicyStore(Path(tmp) / 'policy.sqlite')
                        queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                        server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                        local_writes=frozenset(registry),
                                        invocation_policy=InvocationPolicy(DecisionAdapter(store), CLIENT, configured_resolver()),
                                        semantic_approval_queue=queue)
                        binding = next(b for b in server.operation_bindings.values() if b.id == 'compose.' + name)
                        params = {'target': 'remote', **args}
                        def invoke():
                            return server._call_registered(binding.legacy_name, binding.canonical(params),
                                                           binding=binding, parameters=params)
                        with patch.object(Compose, method, return_value={'outcome': 'fixture'}) as dispatch:
                            job = json.loads(invoke()['content'][0]['text'])['job_id']
                            dispatch.assert_not_called()
                            queue.decide(OPERATOR, job, approve=False)
                            self.assertIsNone(server.resume_semantic_approval(job))
                            dispatch.assert_not_called()
                            job = json.loads(invoke()['content'][0]['text'])['job_id']
                            queue.decide(OPERATOR, job, approve=True)
                            self.assertFalse(server.resume_semantic_approval(job)['isError'])
                            self.assertEqual(dispatch.call_count, 1)
                            dispatch.reset_mock()
                            job = json.loads(invoke()['content'][0]['text'])['job_id']
                            queue.decide(OPERATOR, job, approve=True)
                            resolve.return_value = 'host:other' if kind == 'ssh' else 'agent:other'
                            self.assertTrue(server.resume_semantic_approval(job)['isError'])
                            dispatch.assert_not_called()
                            resolve.return_value = route
                            job = json.loads(invoke()['content'][0]['text'])['job_id']
                            queue.decide(OPERATOR, job, approve=True)
                            path.write_text(json.dumps({'remote': {**config, 'remote_socket': '/run/other.sock'}}))
                            self.assertTrue(server.resume_semantic_approval(job)['isError'])
                            dispatch.assert_not_called()
                            path.write_text(json.dumps({'remote': config}))
                            store.set_action(OPERATOR, 0, action, forbidden=True)
                            self.assertIn('operation forbidden', invoke()['content'][0]['text'])
                            dispatch.assert_not_called()
