"""Compose operations through an explicitly selected host."""
import base64
from contextlib import contextmanager
import json
import re

from . import host_client
from .docker import DockerError

_ENGINE_LIST = '''import http.client,json,socket,sys
class Connection(http.client.HTTPConnection):
 def connect(self):
  self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
  self.sock.settimeout(30)
  self.sock.connect(sys.argv[1])
c=Connection('localhost',timeout=30)
try:
 c.request(sys.argv[3] if len(sys.argv)>3 else 'GET',sys.argv[2])
 r=c.getresponse()
 body=r.read(1048577)
 if len(body)>1048576: raise ValueError('response too large')
 print(json.dumps({'status':r.status,'body':body.decode('utf-8')}))
finally: c.close()
'''


def run(target, argv):
    kind, alias = target['host'].split(':', 1)
    transport = {'ssh': 'managed-ssh', 'agent': 'outbound-agent'}[kind]
    try:
        result = host_client.host_exec(alias, argv, transport=transport)
        if result.get('exit_code') != 0 or result.get('stdout_truncated'):
            raise DockerError('Remote Compose read failed')
        return result['stdout'] if 'stdout' in result else result['output']
    except (host_client.HostClientError, KeyError, TypeError):
        raise DockerError('Remote Compose read failed') from None


def engine_list(target, path, expected, decode, *, method="GET"):
    try:
        response = json.loads(run(target, ['python3', '-c', _ENGINE_LIST, target['remote_socket'], path, *([] if method == 'GET' else [method])]))
        if response['status'] not in expected or not isinstance(response['body'], str):
            raise ValueError
        raw = response['body'].encode()
        return raw if decode is None else json.loads(raw) if decode else None
    except (ValueError, KeyError, TypeError):
        raise DockerError('Remote Docker response invalid') from None


@contextmanager
def staged_override(target, override):
    """Stage a JSON override on the selected host for the lifetime of the context."""
    try:
        kind, alias = target['host'].split(':', 1)
        if kind == 'ssh':
            transfer_target, expected = 'ssh:' + alias, 'host:' + alias
        elif kind == 'agent':
            identity = host_client._resolve_outbound(alias)
            if identity is None:
                raise host_client.HostClientError('Outbound host agent is not configured')
            transfer_target, expected = alias, 'agent:' + identity
        else:
            raise ValueError
        parent_expected = host_client._file_expected_target.get()
        if parent_expected is not None and expected != parent_expected:
            raise host_client.HostClientError('Remote Compose target changed')
        content = json.dumps(override, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    except (KeyError, TypeError, ValueError, host_client.HostClientError):
        raise DockerError('Remote Compose override staging failed') from None

    token = host_client._file_expected_target.set(expected)
    route_token = host_client._host_exec_pinned_agent.set(identity if kind == 'agent' else None)
    directory = None
    try:
        output = run(target, ['mktemp', '-d', '/tmp/commander-compose.XXXXXXXXXX'])
        directory = output.removesuffix('\n')
        if not re.fullmatch(r'/tmp/commander-compose\.[A-Za-z0-9]{10}', directory):
            directory = None
            raise DockerError('Remote Compose temporary directory not confirmed')
        path = directory + '/override.json'
        report = host_client._file_transfer(
            transfer_target, 'file_create_guarded', path=path,
            content_base64=base64.b64encode(content).decode('ascii'))
        if report.get('status') != 'ok' or report.get('bytes') != len(content):
            raise DockerError('Remote Compose override staging failed')
        yield path
    except host_client.HostClientError:
        raise DockerError('Remote Compose override staging failed') from None
    finally:
        try:
            if directory is not None:
                run(target, ['rm', '-rf', '--', directory])
        finally:
            host_client._host_exec_pinned_agent.reset(route_token)
            host_client._file_expected_target.reset(token)

# Pull on the mapped Engine without exposing registry authentication in argv.
_PULL = '''import http.client,json,socket,sys
from urllib.parse import urlencode
class Connection(http.client.HTTPConnection):
 def connect(self):
  self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
  self.sock.settimeout(30)
  self.sock.connect(sys.argv[1])
c=Connection('localhost',timeout=30)
try:
 with open(sys.argv[3],encoding='utf-8') as f: auth=json.load(f)['auth']
 headers={'X-Registry-Auth':auth} if auth is not None else {}
 c.request('POST','/images/create?'+urlencode({'fromImage':sys.argv[2]}),headers=headers)
 r=c.getresponse()
 if r.status != 200: raise ValueError('pull failed')
 seen=False
 while True:
  line=r.readline(1048577)
  if not line: break
  if len(line)>1048576: raise ValueError('record too large')
  if not line.strip(): continue
  record=json.loads(line)
  if not isinstance(record,dict) or 'error' in record or 'errorDetail' in record: raise ValueError('pull failed')
  seen=True
 if not seen: raise ValueError('empty pull')
 print('ok')
finally: c.close()
'''


def pull_remote_image(target, reference):
    """Pull and verify an immutable image through the selected remote socket."""
    from urllib.parse import quote
    from .docker_images import _registry_header, reference_for, _ID, _REF
    expected, pinned = reference_for(reference)
    if not pinned:
        raise DockerError('Select an immutable repository digest for this service update')
    auth = _registry_header(expected.split('/', 1)[0])
    with staged_override(target, {'auth': auth}) as auth_path:
        if run(target, ['python3', '-c', _PULL, target['remote_socket'], expected, auth_path]).strip() != 'ok':
            raise DockerError('Remote Docker image pull not confirmed')
    result = engine_list(target, '/images/' + quote(expected, safe='/:@') + '/json', (200,), True)
    actual = result.get('Id') if isinstance(result, dict) else None
    names = result.get('RepoDigests') if isinstance(result, dict) else None
    if (not isinstance(actual, str) or not _ID.fullmatch(actual) or not isinstance(names, list)
            or not any(isinstance(name, str) and _REF.fullmatch(name) and reference_for(name)[0] == expected
                       for name in names)):
        raise DockerError('Local image identity could not be verified')
    return {'reference': expected, 'image_id': actual}
