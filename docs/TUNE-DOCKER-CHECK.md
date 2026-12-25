# Tune CE Docker image discovery

Use **Infrastructure → Tune → Docker image checks** to select a configured
Docker Engine and list its deployed containers. Select the exact container's
**Check image** action to contact the registry through that Engine's
Distribution Inspect API. The existing generic read operations
`docker.update_inventory` and `docker.check_container_update` use the
configured target; they do not pull images or mutate containers. The action
uses existing credentials scoped to the image's registry when configured.

The result includes full container and installed image IDs, Compose project
and service (when present), canonical tag, locally recorded repository digests
and the registry descriptor digest. An equal digest is positive evidence for
that tag. A different digest is a finding, **not** proof that a platform image
has changed: a local platform manifest can differ from a registry manifest
index. Missing metadata, registry errors, unresolved local images and pinned
digest references are distinguished. This checks only the deployed tag; new
version/tag discovery, platform manifest comparison, and durable Docker
findings are not implemented here.

## Exact Compose service application (local configured Engine)

The existing generic execute tool exposes `compose.compose_update_service` for
a configured local Docker socket and Compose file. Explicit parameters are
the exact configured project, service, full observed replica container IDs,
previous image ID and selected immutable repository digest. The ordinary
central operation policy remains in effect; no new credential or extra login
is introduced.

The action confirms project membership, image identity, matching repository,
and deployed configuration hash before pulling the immutable digest using the
existing registry credential path. It checks the source again after pulling.
It uses only the configured project and Compose file, with a temporary
image-only override and `up --no-deps ... --pull never --scale service=N service`.
Replica count is retained. It does not write the Compose file, run a
project-wide apply, or auto-retry/roll back on an unconfirmed outcome.
Host-mounted/volume identities and unrelated services are checked after
activation; only verified running image IDs are reported as applied.
An already-running exact image does not cause a recreation.
Configuration drift, stale membership or unverified identities are not an
image-only update; inspect and recheck instead.

## Deliberate Web submission and result receipt (optional trusted runtime)

The dedicated Docker page can present **Apply exact image** when an injected
trusted operator execution controller is available, a registered local Compose
service was found, and its registry digest differs. The server stores the exact
checked target/project/service, complete replica IDs, prior image ID and requested
digest as a prepared SQLite receipt; the browser POST carries only that receipt
identifier and the existing CSRF token. Merely checking an image prepares no
execution. The deliberate Apply action queues the single registered operation,
returns a status location immediately, and does not block the browser on image
downloads or Compose startup. A repeat click/POST returns the same receipt.
The worker commits `running` before invoking; after restart, abandoned queued
or running receipts become unconfirmed and are never automatically replayed.

`TuneApplyJobs.for_operator_server` requires the existing trusted runtime's
operator-bound Server, its registered `compose.compose_update_service` binding,
and private `Server.invoke_operator(operation_id, parameters)` entry point.
The existing semantic resolver must classify this binding as `container.update`;
the central dispatcher handles the deliberate operator decision exactly once
and explicit Forbidden remains effective. The controller checks that mapping
before preparing/dispatching and never accepts public role/confirmation hints,
opens the generic Web read transport to writes, calls Docker directly from the
browser handler or starts a second approval queue. Inject the controller into
`make_server(..., tune_apply=controller)` only from shared trusted runtime startup
and close it with that runtime. CE uses one controller for the existing single
operator; the receipt database must have one worker owner. Without the runtime
injection the Web remains read-only. For write operations, deploy the complete authenticated runtime with its configured policy.

Standalone recreation still needs full runtime configuration preservation.
Remote Docker Engines without a configured local Compose lifecycle are not
supported for this action.

## Persistent image intent remains open

The existing Docker target configuration contains `compose_project`,
`compose_file` and optionally an operator-generated `compose_rendered`
projection. Normal Compose operations always use that configured source and
temporary overrides; they do not manage a persistent per-service override
state. The exact action does **not** rewrite the file or silently introduce a
state overlay normal operations do not understand. A later ordinary Compose
apply can consequently reselect the old mutable tag/local image if its desired
reference has not been updated. Resolve an intentional desired-state model
before release: explicitly update a managed source under the existing operator
workflow, or introduce a reversible operator-owned override consumed consistently
by status/plan/apply and export/recovery. The selected lifecycle's verified
runtime outcome is not persistent desired image intent.

References: Docker Engine [Distribution Inspect](https://docs.docker.com/reference/api/engine/version/v1.57/operations/DistributionInspect/)
and [Compose selected service update](https://docs.docker.com/compose/how-tos/production/).
