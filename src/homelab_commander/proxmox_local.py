"""Run the existing Proxmox operation contracts against a host's local API."""
import json
from urllib.parse import parse_qsl, unquote, urlsplit

from . import host_client, proxmox_admin as admin, proxmox_guest_backup as backup, proxmox_guest_restore as restore

_HANDLERS = {
    'proxmox_guest_power': admin.guest_power,
    'proxmox_guest_migrate': admin.guest_migrate,
    'proxmox_guest_delete': admin.guest_delete,
    'proxmox_create_snapshot': admin.snapshot_create,
    'proxmox_rollback_snapshot': admin.snapshot_rollback,
    'proxmox_clone_guest': admin.guest_clone,
    'proxmox_verify_clone': admin.guest_clone_check,
    'proxmox_guest_backup': backup.guest_backup,
    'proxmox_guest_restore': restore.guest_restore,
    'proxmox_restore_status': restore.guest_restore_status,
    'proxmox_task_status': admin.task_status,
    'proxmox_guest_config': admin.guest_config,
}


def execute(run, name, params):
    def api(path, *, submit=False, form=None, update=False, delete=False):
        parts = urlsplit(path)
        verb = 'delete' if delete else 'set' if update else 'create' if submit else 'get'
        argv = ['pvesh', verb, unquote(parts.path)]
        for key, value in [*parse_qsl(parts.query), *(form or {}).items()]:
            argv.extend(['--' + key, str(value)])
        argv.extend(['--output-format', 'json'])
        try:
            result = run(argv)
            if result.get('exit_code') != 0 or result.get('stdout_truncated'):
                raise ValueError
            return json.loads(result.get('stdout', result.get('output', '')))
        except (ValueError, TypeError, host_client.HostClientError):
            if submit or update or delete:
                raise admin.ProxmoxAdminError('Proxmox did not confirm the submission; inspect before retrying') from None
            raise admin.ProxmoxAdminError('Proxmox request failed') from None

    return _HANDLERS[name](params, api=api)
