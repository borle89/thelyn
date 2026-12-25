# Thelyn recovery: choose the appropriate path

Thelyn has three related but distinct recovery workflows. Neither a
successful image probe nor a successful file restore alone proves the
whole installation is operational again.

- **Package rollback:** the installed `commander-recovery` command
  checks an existing local image and can select a previously recorded
  healthy package for the next stdio launch. It does not restore data.
  See the host-side commands below.
- **Turnback state recovery:** use [independent encrypted generations](../recovery/README.md#encrypted-independent-generations-turnback)
  to verify and restore backed-up application state into a fresh
  destination. Keep the receiver and any encryption passphrase independent
  of the failed host. Read the [operator guide](CE-USER-GUIDE.md#turnback)
  for the normal backup status and verification workflow.
- **Full service recovery:** restore the recorded Compose deployment,
  configuration, operator state, credential references and the exact
  matching image on a separate working host, then verify the actual
  web sign-in, MCP read and connected service health. The
  [isolated exact-image recovery drill](../recovery-core-drill/README.md)
  demonstrates a protected synthetic state restore; it is not a guarantee
  for a live deployment or an untested official release.

## Manual recovery checklist

Before an incident, identify the installed immutable image, the complete
Compose files and configuration directories, the state volumes and the
separate verified backup. Record the recovery destination and the
credential/passphrase storage location (not the secret itself).

1. Determine whether the problem is a failed image, lost state, or an
   unavailable host. For a stdio image failure, use package rollback below.
2. If state is missing, verify the selected Turnback generation and restore
   into a separate staging destination. Preserve the original backup,
   current installation and any external database backups.
3. Rebuild the deployment using the matching recorded image and Compose
   configuration, with restored state and credential references. Use the
   normal installation instructions for that exact release. Do not equate
   a running container with a successful recovery.
4. Sign in, perform a harmless authenticated MCP read and check the
   intended target, policy, History, agent connection and webhook status.
   Check the external systems separately. Only then consider the recovered
   deployment ready to replace the old service.

A public beta needs a tested, documented manual recovery path on its own
release artifacts. Full automated service recovery and recovery of all
external systems are separate acceptance questions.

## Package recovery without a running MCP

Recovery is a host-side command shipped with Thelyn, not an MCP tool, remote
service, or infrastructure-backup product. Run it from the install environment
that has the `commander-package` CLI and access to the same Docker context. It
needs neither an AI nor a running Thelyn instance. Keep the host-side command, package
state, Compose files and at least one previous image available independently of
the running Thelyn image.

Pass the same package state path and Compose files (including overlay order)
as normal Thelyn startup. Use image-only runtime manifests; the recovery
probe does not build or pull images:

```sh
commander-recovery --state ./versions.json --compose ./compose.mcp.yaml diagnose
commander-recovery --state ./versions.json --compose ./compose.mcp.yaml repair
commander-package  --state ./versions.json --compose ./compose.mcp.yaml run mcp
```

- **Diagnose**: Run a one-off copy with the exact selected local image and the
  configured Compose environment. Confirm MCP initialize and tools/list with
  a deadline; call no MCP tools. Return a fixed JSON status, not logs or
  configuration contents.
- **Repair**: If the selected image is unavailable or fails its probe, check the
  previous recorded image the same way. Select the previous version atomically
  under the same package lock only when its probe succeeds. A missing previous
  image does not trigger a pull; an unhealthy previous image leaves selection
  alone. The failed version is not reinstalled on the next repair.
- **Scope**: This repairs the *next stdio launch* of the packaged Thelyn, not
  an existing long-lived test container. It does not restart another service,
  change the agent image, or restore/delete persistent data. A one-off MCP
  launch can append its ordinary startup audit record; no provider credentials
  or raw logs are returned. This verifies MCP readiness, not provider health or
  compatibility after a data migration.

Packaged MCP startup runs this recovery check automatically before opening
stdio. A successful rollback selects the preceding local image and starts
that version. Otherwise the normal launch runs once so its original error
is visible, without a retry loop. Use `run mcp --without-recovery` to skip
the probe for troubleshooting. The agent launch is unchanged.

This is not a continuous watchdog for already-running persistent containers.
It repairs a subsequent packaged start without requiring the failed MCP or
an AI to respond.

Docker reference: [one-off Compose runs](https://docs.docker.com/reference/cli/docker/compose/run/).
