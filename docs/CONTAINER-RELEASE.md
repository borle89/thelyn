# Thelyn Community: container releases and installation

## Choose a supported release source

Before public distribution is available, the documented source-build
installation in the [Quickstart](QUICKSTART.md) is the way to evaluate a
candidate. Do not use a private build or a floating image tag as proof of
an official public release.

A public CE release will have an explicit repository and registry
identity, a release version, verified image and Agent artifacts and
published installation instructions. The public source identifies the
versioned images and their immutable digests; the release must include
the applicable signature verification instructions. There is no moving
`latest` tag requirement. Use only a release that you can verify for
your selected channel and platform.

The Core and its network service are distributed as versioned package
images under the Thelyn GitHub Container Registry namespace:

- `ghcr.io/borle89/thelyn:v1.0.0` (Core/stdio).
- `ghcr.io/borle89/thelyn:v1.0.0-https` (HTTP MCP and Web service).

Use the corresponding published release's verified immutable digests.
During private acceptance, obtain repository and package access separately;
once the package is public, anonymous downloads are supported. A tag alone
is not a verification result.

For an image-only standard installation, pull each release image by its
published digest, check the release signature and checksum evidence, and
ensure the local versioned tags refer to the verified images. Then use the
same source checkout's installer with `--core-image` and `--http-image`
and a fresh deployment directory as described by `scripts/install_ce.py --help`.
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
