# Thelyn Community: container releases and installation

## Choose a supported release source

Thelyn Community is publicly distributed through GitHub Releases and GitHub Container Registry. Use the matching verified release for your platform. You can also build from a trusted source checkout using the [Quickstart](QUICKSTART.md#build-from-source).

The Core and its network service are distributed as versioned package
images under the Thelyn GitHub Container Registry namespace:

- `ghcr.io/borle89/thelyn:v1.1.0` (Core/stdio).
- `ghcr.io/borle89/thelyn:v1.1.0-https` (HTTP MCP and Web service).

Use the corresponding published release's verified immutable digests.
The published v1.1.0 images support Linux amd64; anonymous downloads are supported. A tag alone is not a verification result.

For an image-only standard installation, pull each release image by its
published digest after checking the release signature and checksum evidence. Then use the
same source checkout's installer with `--core-image` and `--http-image`
and a fresh deployment directory as described by the [GHCR quickstart](QUICKSTART.md#install-from-ghcr-recommended).
The two image references must belong to the same release. Existing deployments
must follow their update and recovery instructions, not the fresh installer.

## Release channels and updating

For existing installations without an Update button, follow the [manual upgrade guide](UPGRADE.md). It covers both matching images, signature and digest verification, backups and recovery.

Stable contains final public releases. Beta contains explicitly published
public prereleases. The [release discovery guide](RELEASE-CHECK.md)
explains missing sources, current and stale catalogue results. A private
candidate is not a published release.

Before updating, preserve your deployment manifests and verified state
backup. Select the verified image from the release information and follow
the installation-specific update instructions. For an existing stdio
Compose deployment, pull the selected version of the service and start
the next client session using the same mounted configuration and
credential references. For the combined Web/MCP installation, follow
its update workflow instead of treating a one-off stdio launch as a
replacement for the running service.

### Upgrade a standard installation to 1.1

When upgrading from 1.0.x, changing only the image references is insufficient:
the installed Web Compose file must also gain the Web Push state and access-mode
environment mappings. The 1.1 source includes an upgrade helper for the existing
standard installation. It preserves the project, state volumes, operator
accounts, credentials and policy. Do not run the fresh installer again.

1. Back up the deployment and persistent state using the recovery guide below.
2. Verify the signed 1.1 release, use its matching source checkout and pull the
   two immutable image references as described in the [Quickstart](QUICKSTART.md).
3. From that verified checkout, run the helper against the installation directory
   with the same Docker context and account used to install Thelyn.

```sh
sudo python3 scripts/upgrade_ce.py /opt/thelyn --core-image "$CORE" --http-image "$HTTP"
```

The helper adds only the missing 1.1 Web mappings and updates the existing image
references, checks the resolved Compose configuration, and recreates the same
services. Existing installations without a selected Web mode retain HTTPS.
For a direct HTTP deployment, explicitly add `--web-mode http`; for a trusted
HTTPS proxy, use `--web-mode https`. The chosen mode can also be changed later
using the [Web setup guide](WEB-UI.md).

Check the displayed version, existing operator sign-in, MCP connection, and
notification settings. The helper prints the retained private manifest backup
directory. To roll back, restore its `.env` and `web-compose.yaml` (to
`stack/web-ui/compose.yaml`) and recreate the prior images; restore the verified
state backup if a migration requires it. For custom Compose deployments, add
the three Web environment mappings from the 1.1
`packaging/web-ui/compose.yaml` to the actual Web service, retain its existing
persistent `commander-state` volume, and update the matching image references.

See the [recovery guide](PACKAGE-RECOVERY.md) for rollback and staged
restoration. An image rollback does not by itself undo a state migration
or restore a missing database.

## Updating 1.0.1 to 1.0.2 when self-update is denied

The 1.0.1 MCP self-update operation can be denied before a job is queued when
the Policy integration is active. The operation's Policy mapping was corrected
in 1.0.2. An authorized deployment administrator can update the existing
installation directly using Docker Compose. Do not disable Policy, change
its rules, reinstall the application, or remove existing volumes.

1. Back up the existing deployment manifests, configuration and persistent
   state using the [recovery guide](PACKAGE-RECOVERY.md). Verify the backup.
2. Follow the [signed release verification instructions](QUICKSTART.md#verify-the-published-release).
   Both image references below are from the signed 1.0.2 release.
3. For an installation created by the standard CE installer, use the same
   installation directory and Docker context/account as the original install.
   The following example assumes the directory is `/opt/thelyn`. The existing
   `.env` selects the Compose project and its ordered configuration files.
   Do not run these commands against a different installation.

```sh
cd /opt/thelyn
set -e
test -f .env
grep -q '^COMMANDER_MCP_IMAGE=' .env
grep -q '^COMMANDER_HTTP_IMAGE=' .env
CORE=ghcr.io/borle89/thelyn@sha256:059f6eef1b499831bdbac93dd8ff0642d96e1ddc51b0b7d3f307b8e68da95ad0
HTTP=ghcr.io/borle89/thelyn@sha256:e480f6ee688ef084f37f0e5aaa00c57fb8e278ebcd927eb6ae40f44b02272e63
docker pull "$CORE"
docker pull "$HTTP"
test ! -e .env.before-1.0.2
cp -p .env .env.before-1.0.2
sed -i "s|^COMMANDER_MCP_IMAGE=.*|COMMANDER_MCP_IMAGE='$CORE'|;s|^COMMANDER_HTTP_IMAGE=.*|COMMANDER_HTTP_IMAGE='$HTTP'|" .env
env -u COMPOSE_FILE -u COMPOSE_PROJECT_NAME -u COMMANDER_MCP_IMAGE -u COMMANDER_HTTP_IMAGE docker compose --env-file .env config --images
env -u COMPOSE_FILE -u COMPOSE_PROJECT_NAME -u COMMANDER_MCP_IMAGE -u COMMANDER_HTTP_IMAGE docker compose --env-file .env up -d --pull never
```

Check the Web and MCP runtime version, existing operator login, connected
targets, and any pending approvals. If your deployment uses custom or separate
Compose projects, preserve its actual manifests and use the equivalent
image-reference update for each Thelyn component, including the gateway if it
is separately deployed. Do not substitute the fresh installer or copy another
installation's configuration.

For image rollback in a standard installation, restore the saved `.env` and
recreate the same Compose project with the previous images:

```sh
cd /opt/thelyn
cp -p .env.before-1.0.2 .env
env -u COMPOSE_FILE -u COMPOSE_PROJECT_NAME -u COMMANDER_MCP_IMAGE -u COMMANDER_HTTP_IMAGE docker compose --env-file .env up -d --pull never
```

If state or configuration also needs restoration, use the verified backup
procedure rather than assuming an image rollback restores data. The matching
Host Agent upgrade/repair is documented in [Tune package checks](TUNE-PACKAGE-CHECK.md).

## Public release acceptance

Public distribution is not established by a successful test of a local
source build. Before advertising a public beta, verify the actual public
source tree and its tests, pull and verify the official image and Agent
artifacts without a private registry login, complete the full standard
installation and authenticate to both Web and MCP, connect a real test
target, and prove a documented manual recovery procedure in an isolated
environment. Record which exact versions and digests were tested.

For a stable release, also exercise upgrading while preserving data and
configuration, recovery from a failed service, normal operator workflows
and the actual desktop and mobile user experience.
A version label alone is not an acceptance result.
## Update from the Thelyn Web interface

A standard public Community installation using the matching public Core and
HTTP image pair has an independent host update worker. The Thelyn updates page
shows an Update button beside the selected channel's genuinely newer published
version and a direct link to its release notes. Choosing Stable or Beta does
not start an update. The deliberate Web action uses the existing operator
policy and self-update queue.

The standard worker consumes that queue on the installation host rather than
granting the Web container access to the Docker socket. It resolves the published
release's signed evidence, pulls both exact image digests, uses the existing
standard upgrade manifest procedure, verifies the Web/Core/MCP services and
restores the previous image references and manifests if the switch is not
confirmed. The existing update result states remain visible on the updates page;
a Core restart may require signing in again.

A manual or customized installation does not assume ownership of its services.
For an existing **standard public CE** installation, use the matching release
source and the existing owner account to enable its independent update worker:

```sh
sudo python3 scripts/self_update_ce.py enable /absolute/path/to/thelyn
```

This does not install an update. Existing standard upgrades also provision the
worker when the public image pair is selected. If managing the worker manually
on a non-systemd host, pass `--manual` to enable and run
`sudo python3 scripts/self_update_ce.py run /absolute/path/to/thelyn` to process
a queued job. Continue using the established manual deployment procedure for
custom/non-public image pairs.
