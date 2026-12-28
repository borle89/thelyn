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
