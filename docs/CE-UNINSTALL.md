# Complete installation removal (deployment owner)

The Settings → System → Uninstall route is a danger zone, with an explicit
confirmation of the current list of enrolled agents and the owner-declared
installation inventory. The Web UI never needs the host Docker socket, shell
access, or a new privileged account. It only writes a bounded request to an
owner-provisioned mailbox. On the host, a temporary worker performs the removal
using the deployment owner's existing Docker access, independently of Thelyn.

## Standard Compose installation

While installing a new Compose deployment, decide which Compose project,
services, bind resources and named volumes this deployment **owns**. The project
name must match `docker compose ls`. Confirm that all listed services belong to
that project. Do not list external/shared credentials, a Docker socket, common
configuration, external volumes, network mounts or data belonging to another
project. Docker Compose labels are verified before removal of containers,
volumes and networks. The worker does not delete container images (they may
be used by other installations), arbitrary Docker resources, externally hosted
infrastructure, or a remote deployment it does not own.

Save an ownership manifest on the deployment host (a sample follows this guide).
List every service under exactly one phase: `external`, `turnback` (optional),
or `main`. If agents are enabled, `gateway_service` must be a main service with
the existing gateway socket and native Agent lifecycle API available from its
own environment. Only use null if Agent Gateway is not part of this deployment.
List all dedicated roots and exact paths of owned files/directories. Do not
list overlapping paths, symlinks or mountpoints. For a state volume that mixes
configuration and History or backup contents, classify it as `history` or
`backup` so it is preserved unless selected. The worker cannot delete one
SQLite table independently of an entire volume. Turnback-only resources
should be classified as `turnback` and backed-up data as `backup`. If keeping
Turnback, declare its independent dependencies accordingly.

On a systemd Docker host, use the existing deployment owner on the host
(root when the deployment is root-owned). Run the setup step from the same
source checkout used to install Thelyn. The state directory must be separate
from the installation resources, and must not exist yet:

```sh
python3 src/homelab_commander/full_uninstall.py setup \
  --state /var/lib/thelyn-uninstall \
  --manifest /path/to/installation-ownership.json \
  --ui-uid 10001 --ui-gid 10001 --systemd
```

This explicitly installs an owner-managed systemd path watching the request
mailbox, plus a temporary one-shot service; no removal happens at setup. The
worker is copied outside the installation roots. Use the existing Web UI UID
and GID (the standard image uses 10001). Add the
`packaging/web-ui/compose.uninstall.yaml` overlay when starting the ordinary
Web UI, with `COMMANDER_UNINSTALL_STATE_DIR=/var/lib/thelyn-uninstall`. The
overlay exposes the public inventory and status read-only, with just the
dedicated request mailbox writable. No changes to the authentication model.

Once confirmed, the worker enumerates the actual project and agent roster,
rejects undeclared project services or new agents not shown in the confirmation,
then performs these phases:

1. Ask every enrolled Agent to uninstall itself and its updater using the
   native lifecycle API, and require completed receipts and empty registry;
   offline agents or incomplete removals block the remaining phases. See
   [Host Agent uninstall](CE-AGENT-UNINSTALL.md) for the local command and signed receipt retry.
2. Remove the explicitly owned external components and, if selected, Turnback.
3. Stop and remove the Thelyn containers.
4. Remove selected owned data and unused owned networks. Backups and History
   are retained by default.
5. Remove the worker and its systemd path/service, retaining the final
   `status.json` receipt in the independent state directory for inspection.

A failed phase stops rather than pretending success. The durable owner
`active.json` state records the confirmed choices, phase and agent jobs. To
retry after an error, as the deployment owner (even if the main container has
already been removed), run:

```sh
python3 /var/lib/thelyn-uninstall/worker.py run \
  --state /var/lib/thelyn-uninstall --retry
```

For a non-systemd host, omit `--systemd` at setup and invoke the worker from
the source checkout with the same `run --state ...` command after the UI
confirmation. To initiate locally instead of using the UI, invoke
`local-request --state ...` with optional `--history`, `--backup`, or
`--turnback`; it previews ownership and requires explicit confirmation. With
no automatic systemd worker it runs directly. A local retry can continue after
the main container disappears. A stopped/missing Agent Gateway with enrolled
agents cannot establish authenticated uninstall receipts; restore that
gateway or complete the host-local Agent uninstall workflow before continuing.
Do not declare success based on a network disconnect.

Before requesting removal, if the deployment has changed, refresh the exact ownership manifest with the owner command:

```sh
python3 src/homelab_commander/full_uninstall.py refresh --state /var/lib/thelyn-uninstall --manifest /path/to/updated-ownership.json
```

Do not refresh while an uninstall is running or after a request has been accepted.

## Arbitrary existing deployments

An installation not provisioned with the ownership manifest and owner worker
does not silently receive host privileges. The UI shows that no owner worker
is configured. A custom installation must identify its ownership and adapt
the documented manifest first. This implementation targets Linux/Docker
Compose and systemd for automatic host execution, not arbitrary package
managers, remote Docker hosts, scaled Compose services or external volumes.

The retained receipt intentionally survives removal, so that success or failure
remains observable. The operator may remove the receipt directory manually
after checking it. The source checkout and third-party Docker installation
are not automatically removed: they are not Thelyn-owned runtime resources.
