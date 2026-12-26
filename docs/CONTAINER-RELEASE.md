# Thelyn Community: container releases and installation

## Choose a supported release source

Thelyn Community is publicly distributed through GitHub Releases and GitHub Container Registry. Use the matching verified release for your platform. You can also build from a trusted source checkout using the [Quickstart](QUICKSTART.md#build-from-source).

The Core and its network service are distributed as versioned package
images under the Thelyn GitHub Container Registry namespace:

- `ghcr.io/borle89/thelyn:v1.0.1` (Core/stdio).
- `ghcr.io/borle89/thelyn:v1.0.1-https` (HTTP MCP and Web service).

Use the corresponding published release's verified immutable digests.
The published v1.0.1 images support Linux amd64; anonymous downloads are supported. A tag alone is not a verification result.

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
