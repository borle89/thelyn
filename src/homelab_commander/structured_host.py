"""Structured, policy-classified operations over the existing host transport."""
from dataclasses import replace
import json

from . import host_client


def host_tool(tool, hosts, argv_for, *, proxmox=False, new_guest=False):
    """Keep the existing operation and validator; require an explicit host alias."""
    schema = dict(tool.input_schema)
    schema['properties'] = {**schema['properties'], 'target': {
        'type': 'string', 'enum': sorted(hosts), 'x-host-agent': True}}
    schema['required'] = [*schema.get('required', []), 'target']

    def validate(args):
        if not isinstance(args, dict) or not isinstance(args.get('target'), str) or args['target'] not in hosts:
            return False
        remaining = {k: v for k, v in args.items() if k != 'target'}
        return tool.validate_arguments(remaining)

    def execute(args):
        if not validate(args):
            raise host_client.HostClientError('Invalid structured host action')
        route = hosts[args['target']]
        target = route.get('target', args['target'])
        transport = route.get('transport')
        explicit = {'transport': transport} if transport in ('managed-ssh', 'outbound-agent') else {}
        def run(argv):
            return host_client.host_exec(target, argv, **explicit)
        params = {k: v for k, v in args.items() if k != 'target'}
        if tool.name in ('docker_create_container', 'docker_rename_container', 'docker_start_container',
                         'docker_stop_container', 'docker_restart_container', 'docker_pause_container',
                         'docker_unpause_container', 'docker_remove_container', 'docker_create_volume',
                         'docker_remove_volume', 'docker_create_network', 'docker_remove_network',
                         'docker_change_network'):
            return docker_local_action(target, transport, tool.name, params)
        if tool.name == 'docker_update_container_resources':
            return docker_resource_update(run, params)
        if proxmox:
            identity = run(['hostname', '-s'])
            if (identity.get('exit_code') != 0 or identity.get('stdout_truncated')
                    or identity.get('stdout', identity.get('output', '')).strip() != params['node']):
                raise host_client.HostClientError('Proxmox host identity does not match node')
            if not new_guest and tool.name not in ('proxmox_task_status', 'proxmox_restore_status', 'proxmox_verify_clone'):
                directory = 'qemu-server' if params.get('kind', 'vm') == 'vm' else 'lxc'
                path = f"/etc/pve/nodes/{params['node']}/{directory}/{params['vmid']}.conf"
                check = run(['test', '-f', path])
                if check.get('exit_code') != 0:
                    raise host_client.HostClientError('Proxmox guest is not present on selected node')
        if proxmox:
            from .proxmox_local import _HANDLERS, execute as execute_local
            if tool.name in _HANDLERS:
                return execute_local(run, tool.name, params)
        if proxmox and tool.name == 'proxmox_qemu_pause':
            return proxmox_pause(run, params)
        if proxmox and tool.name in ('proxmox_guest_resources', 'proxmox_guest_rename', 'proxmox_guest_startup'):
            return proxmox_config(run, tool.name, params)
        result = run(argv_for(params))
        return json.dumps(result)

    return replace(tool, input_schema=schema, handler=execute, validate_arguments=validate,
                   description=tool.description + ' Uses the explicitly selected managed SSH host or outbound agent.')


def proxmox_pause(run, p):
    """Use the local Proxmox API and verify the submitted task identity."""
    from .proxmox_qemu_pause import _ACTIONS, _UPID
    path = f"/nodes/{p['node']}/qemu/{p['vmid']}/status"
    current = run(['pvesh', 'get', path + '/current', '--output-format', 'json'])
    try:
        if current.get('exit_code') != 0 or current.get('stdout_truncated'):
            raise ValueError
        state = json.loads(current.get('stdout', current.get('output', '')))
        if (not isinstance(state, dict) or state.get('status') != 'running'
                or state.get('qmpstatus') != _ACTIONS[p['action']][0] or state.get('lock')):
            raise ValueError
    except (ValueError, TypeError):
        raise host_client.HostClientError('QEMU guest is not in the expected unlocked in-memory state') from None
    result = run(['pvesh', 'create', path + '/' + p['action'], '--output-format', 'json'])
    try:
        if result.get('exit_code') != 0 or result.get('stdout_truncated'):
            raise ValueError
        task = json.loads(result.get('stdout', result.get('output', '')))
        match = _UPID.fullmatch(task) if isinstance(task, str) else None
        if (not match or match['node'] != p['node'] or match['worker'] != _ACTIONS[p['action']][1]
                or int(match['vmid']) != p['vmid']):
            raise ValueError
    except (ValueError, TypeError):
        raise host_client.HostClientError('Proxmox did not return a matching QEMU task; check before retrying') from None
    return json.dumps({'state': 'submitted', 'node': p['node'], 'task': task})


def proxmox_config(run, name, p):
    """Use the local Proxmox API so the digest is checked by the write itself."""
    from .proxmox_guest_startup import _parse_startup
    kind = 'qemu' if p['kind'] == 'vm' else 'lxc'
    path = f"/nodes/{p['node']}/{kind}/{p['vmid']}/config"
    values = {}
    if name == 'proxmox_guest_resources':
        values = {key: p[key] for key in ('cores', 'memory') if key in p}
    elif name == 'proxmox_guest_rename':
        values['name' if p['kind'] == 'vm' else 'hostname'] = p['name']
    else:
        if 'onboot' in p:
            values['onboot'] = int(p['onboot'])
        if 'startup' in p:
            values['startup'] = p['startup']
    argv = ['pvesh', 'set', path, '--digest', p['digest']]
    for key, value in values.items():
        if key == 'startup':
            if value is None:
                argv.extend(['--delete', 'startup'])
                continue
            value = ','.join(f'{k}={value[k]}' for k in ('order', 'up', 'down') if k in value)
        argv.extend(['--' + key, str(value)])
    result = run(argv)
    if result.get('exit_code') != 0:
        raise host_client.HostClientError('Proxmox configuration update failed; inspect before retrying')
    result = run(['pvesh', 'get', path, '--output-format', 'json'])
    try:
        if result.get('exit_code') != 0 or result.get('stdout_truncated'):
            raise ValueError
        observed = json.loads(result.get('stdout', result.get('output', '')))
        import re
        if not isinstance(observed, dict) or not re.fullmatch(r'[0-9a-f]{40}', observed.get('digest', '')):
            raise ValueError
        for key, value in values.items():
            actual = observed.get(key, 0 if key == 'onboot' else None)
            if key == 'startup':
                actual = _parse_startup(actual) if actual is not None else None
            elif key == 'onboot':
                if str(actual).lower() not in ('0', '1', 'true', 'false'):
                    raise ValueError
                actual = int(str(actual).lower() in ('1', 'true'))
            elif key in ('cores', 'memory'):
                actual = int(actual)
            if actual != value:
                raise ValueError
    except (ValueError, TypeError, json.JSONDecodeError):
        raise host_client.HostClientError('Proxmox did not confirm configuration; inspect before retrying') from None
    return json.dumps({'state': 'configured', **values, 'digest': observed['digest']})


def proxmox_argv(args):
    command = 'qm' if args['kind'] == 'vm' else 'pct'
    return [command, args['action'], str(args['vmid'])]


def docker_argv(verb):
    return lambda args: ['docker', verb, args['container']]


def routed_tool(api, host, hosts):
    """Add explicit host routes without changing legacy API target selection."""
    schema = dict(api.input_schema)
    props = dict(schema.get('properties', {}))
    api_selector = props.get('target', {})
    api_labels = list(api_selector.get('enum', []))
    legacy_api = 'target' not in props
    legacy_label = 'api:configured' if legacy_api else None
    if legacy_api:
        api_labels.append(legacy_label)
    routes = {}
    for alias in sorted(hosts):
        label = 'host:' + alias
        while label in api_labels or label in routes:
            label = 'host:' + label
        routes[label] = alias
    props['target'] = {'type': 'string', 'enum': api_labels + list(routes),
                       'x-structured-host-routes': routes,
                       'x-api-targets': api_labels}
    if legacy_api:
        props['target']['x-legacy-api-target'] = legacy_label
    schema['properties'] = props

    def selected(args):
        return routes.get(args.get('target'))

    def validate(args):
        if not isinstance(args, dict):
            return False
        alias = selected(args)
        if alias is not None:
            return host.validate_arguments({**args, 'target': alias})
        if legacy_api:
            if 'target' in args and args['target'] != legacy_label:
                return False
            args = {k: v for k, v in args.items() if k != 'target'}
        if not api_labels and 'target' in args:
            return False
        return api.validate_arguments(args) if api.validate_arguments else not args

    def invoke(args):
        alias = selected(args)
        if alias is not None:
            return host.handler({**args, 'target': alias})
        if legacy_api:
            args = {k: v for k, v in args.items() if k != 'target'}
        return api.handler(args)

    return replace(api, input_schema=schema, handler=invoke, validate_arguments=validate)


def docker_local_action(target, transport, name, params):
    from .docker import Docker, DockerError

    class HostDocker(Docker):
        def _request(self, method, path, expected, *, decode=True, payload=None):
            try:
                result = host_client.docker_local_request(target, method, path, payload, transport=transport)
                if result['status'] not in expected:
                    raise DockerError(f"Docker returned HTTP {result['status']}")
                if decode is None:
                    return result['body'].encode()
                return json.loads(result['body']) if decode else None
            except (host_client.HostClientError, ValueError, TypeError):
                raise DockerError('Docker host response not confirmed; inspect before retrying') from None

    from . import docker_images

    engine = HostDocker()
    method = {'docker_create_container': engine.create_container, 'docker_rename_container': engine.rename,
              'docker_start_container': engine.start, 'docker_stop_container': engine.stop,
              'docker_restart_container': engine.restart, 'docker_pause_container': engine.pause,
              'docker_unpause_container': engine.unpause, 'docker_remove_container': engine.remove_container,
              'docker_create_volume': engine.create_volume, 'docker_create_network': engine.create_network,
              'docker_change_network': engine.change_network,
              'docker_remove_volume': lambda **p: docker_images.remove_volume(engine, **p),
              'docker_remove_network': lambda **p: docker_images.remove_network(engine, **p)}[name]
    return json.dumps(method(**params))


def docker_resource_update(run, params):
    """Apply the API resource checks using Docker CLI on the selected host."""
    from .docker import Docker, DockerError

    class HostDocker(Docker):
        def _inspect(self, container):
            try:
                result = run(['docker', 'inspect', '--', container])
                if result.get('exit_code') != 0 or result.get('stdout_truncated'):
                    raise ValueError
                rows = json.loads(result.get('stdout', result.get('output', '')))
                if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                    raise ValueError
                return {'id': rows[0].get('Id')}, rows[0]
            except (TypeError, ValueError, host_client.HostClientError):
                raise DockerError('Docker resource configuration unavailable') from None

        def _request(self, method, path, expected, *, payload=None, **kwargs):
            argv = ['docker', 'update']
            for field, flag in (('Memory', '--memory'), ('MemorySwap', '--memory-swap'),
                                ('NanoCpus', '--cpus')):
                if field in payload:
                    value = payload[field]
                    if field == 'NanoCpus':
                        value = f'{value // 1_000_000_000}.{value % 1_000_000_000:09d}'
                    argv.extend([flag, str(value)])
            argv.extend(['--', params['container_id']])
            try:
                result = run(argv)
                if result.get('exit_code') != 0:
                    raise DockerError('Docker resource update failed')
            except host_client.HostClientError:
                raise DockerError('Docker resource update failed') from None

    return json.dumps(HostDocker().update_resources(**params))


def docker_structured(name):
    commands = {
        'docker_create_container': lambda p: [],
        'docker_rename_container': lambda p: [],
        'docker_update_container_resources': lambda p: [],
        'docker_remove_container': lambda p: ['docker', 'rm', p['container_id']],
        'docker_create_volume': lambda p: ['docker', 'volume', 'create', p['name']],
        'docker_remove_volume': lambda p: ['docker', 'volume', 'rm', p['name']],
        'docker_change_network': lambda p: ['docker', 'network', p['action'], p['network'], p['container']],
        'docker_create_network': lambda p: ['docker', 'network', 'create', '--driver', 'bridge', *(['--internal'] if p['internal'] else []), p['name']],
        'docker_remove_network': lambda p: ['docker', 'network', 'rm', p['network_id']],
        'docker_pull_image': lambda p: ['docker', 'image', 'pull', p['reference']],
        'docker_tag_image': lambda p: ['docker', 'image', 'tag', p['image_id'], p['reference']],
        'docker_remove_image': lambda p: ['docker', 'image', 'rm', '--no-prune', p['image_id']],
    }
    return commands.get(name)


def proxmox_operation(name):
    def argv(p):
        cmd = 'qm' if p['kind'] == 'vm' else 'pct'
        guest = str(p['vmid'])
        if name == 'proxmox_guest_backup':
            return ['vzdump', guest, '--storage', p['storage'], '--mode', 'snapshot', '--compress', 'zstd', '--remove', '0']
        if name == 'proxmox_guest_restore':
            return (['qmrestore', p['volume'], guest, '--storage', p['storage'], '--force', '0'] if p['kind'] == 'vm'
                    else ['pct', 'restore', guest, p['volume'], '--storage', p['storage'], '--force', '0'])
        if name == 'proxmox_guest_power':
            return [cmd, p['action'], guest]
        if name == 'proxmox_guest_migrate':
            return [cmd, 'migrate', guest, p['destination_node']]
        if name == 'proxmox_guest_delete':
            return [cmd, 'destroy', guest]
        if name in ('proxmox_create_snapshot', 'proxmox_rollback_snapshot'):
            return [cmd, 'snapshot' if name == 'proxmox_create_snapshot' else 'rollback', guest, p['snapshot']]
        if name == 'proxmox_clone_guest':
            flag = '--name' if p['kind'] == 'vm' else '--hostname'
            return [cmd, 'clone', guest, str(p['newid']), '--full', '1', '--storage', p['storage'], flag, p['name']]
        raise ValueError('unknown structured operation')
    return argv


def linux_tools(Tool, hosts):
    """Registered Linux actions with typed arguments and server-built argv."""
    import re

    text = {'type': 'string', 'minLength': 1}
    specs = {}
    for verb in ('start', 'stop', 'restart', 'enable', 'disable'):
        specs['service_' + verb] = ({'unit': text},
            lambda p, verb=verb: ['systemctl', verb, '--', p['unit']])
    for verb in ('reboot', 'shutdown'):
        specs['system_' + verb] = ({}, lambda p, verb=verb: ['systemctl', 'poweroff' if verb == 'shutdown' else verb])
    specs.update({
        'process_manage': ({'pid': {'type': 'integer', 'minimum': 1}, 'signal': text},
                           lambda p: ['kill', '-s', p['signal'], '--', str(p['pid'])]),
        'file_create_directory': ({'path': text}, lambda p: ['mkdir', '--', p['path']]),
        'file_move': ({'source': text, 'destination': text}, lambda p: ['mv', '--', p['source'], p['destination']]),
        'file_delete': ({'path': text}, lambda p: ['rm', '--', p['path']]),
        'file_permissions': ({'path': text, 'mode': text}, lambda p: ['chmod', '--', p['mode'], p['path']]),
    })
    def choice(*values):
        return {'type': 'string', 'enum': list(values)}

    specs.update({
        'package_update': ({'manager': choice('apt-get', 'dnf', 'apk')}, lambda p: [p['manager'], *(['upgrade', '-y'] if p['manager'] in ('apt-get', 'dnf') else ['upgrade'])]),
        'package_install': ({'manager': choice('apt-get', 'dnf', 'apk'), 'package': text}, lambda p: [p['manager'], 'add' if p['manager'] == 'apk' else 'install', '--', p['package']]),
        'package_remove': ({'manager': choice('apt-get', 'dnf', 'apk'), 'package': text}, lambda p: [p['manager'], 'del' if p['manager'] == 'apk' else 'remove', '--', p['package']]),
        'package_sources': ({'action': choice('add', 'remove'), 'source': text}, lambda p: ['add-apt-repository', *(['--remove'] if p['action'] == 'remove' else []), '--', p['source']]),
        'account_manage': ({'action': choice('add', 'delete'), 'account': text}, lambda p: ['useradd' if p['action'] == 'add' else 'userdel', '--', p['account']]),
        'group_manage': ({'action': choice('add', 'delete'), 'group': text}, lambda p: ['groupadd' if p['action'] == 'add' else 'groupdel', '--', p['group']]),
        'rights_manage': ({'path': text, 'acl': text}, lambda p: ['setfacl', '-m', p['acl'], '--', p['path']]),
        'network_interface': ({'interface': text, 'state': choice('up', 'down')}, lambda p: ['ip', 'link', 'set', 'dev', p['interface'], p['state']]),
        'network_address': ({'action': choice('add', 'del'), 'address': text, 'interface': text}, lambda p: ['ip', 'address', p['action'], p['address'], 'dev', p['interface']]),
        'network_routing': ({'action': choice('add', 'del'), 'destination': text, 'gateway': text}, lambda p: ['ip', 'route', p['action'], p['destination'], 'via', p['gateway']]),
        'network_dns': ({'interface': text, 'server': text}, lambda p: ['resolvectl', 'dns', p['interface'], p['server']]),
        'network_firewall': ({'action': choice('allow', 'deny'), 'rule': text}, lambda p: ['ufw', p['action'], p['rule']]),
        'storage_mount': ({'device': text, 'mountpoint': text}, lambda p: ['mount', '--', p['device'], p['mountpoint']]),
        'storage_format': ({'filesystem': choice('ext4', 'xfs', 'btrfs'), 'device': text}, lambda p: ['mkfs', '-t', p['filesystem'], '--', p['device']]),
        'backup_delete': ({'path': text}, lambda p: ['rm', '--', p['path']]),
        'shell_script': ({'script': text}, lambda p: ['/bin/sh', '-c', p['script']]),
    })
    result = []
    for name, (fields, argv) in specs.items():
        def validate(args, fields=fields, name=name):
            if not isinstance(args, dict) or set(args) != set(fields):
                return False
            for key, schema in fields.items():
                value = args[key]
                if schema['type'] == 'integer':
                    if type(value) is not int or value < 1:
                        return False
                elif (not isinstance(value, str) or not value or '\x00' in value
                      or ('enum' in schema and value not in schema['enum'])):
                    return False
            if 'signal' in args and not re.fullmatch(r'[A-Za-z0-9]+', args['signal']):
                return False
            # APT interprets a trailing minus/plus as the opposite action,
            # even after --. Keep the existing install/remove policy identity.
            # An ambiguous literal name can be architecture-qualified.
            if args.get('manager') == 'apt-get':
                package = args.get('package', '')
                if ((name == 'package_install' and package.endswith('-'))
                        or (name == 'package_remove' and package.endswith('+'))):
                    return False
            return True
        tool = Tool('commander_linux_' + name, 'Linux ' + name.replace('_', ' ') + '.',
                    {'type': 'object', 'properties': fields, 'required': list(fields), 'additionalProperties': False},
                    lambda _: '', read_only=False, validate_arguments=validate)
        result.append(host_tool(tool, hosts, argv))
    return result
