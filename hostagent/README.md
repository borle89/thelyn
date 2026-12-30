# Thelyn Host Agent (Go)

This optional standalone executable connects out to the Python agent gateway.
The existing typed operations, including read-only `health` (protocol 1),
remain available. SSH and Python-agent compatibility are retained. The Python
gateway provides the Linux installer, explicit update jobs and general
native command execution through the central Thelyn action policy.

Build on Linux with `go build -trimpath .` in this directory. The binary
supports `enroll --server <origin> --state <path>` and
`connect --state <path>`, and accepts `--ca-file` for a privately trusted CA.
Enrollment expects the one-time pairing code on stdin. The identity file
contains a private key; use a private agent state directory. HTTP uses WS;
HTTPS uses WSS without downgrading.

From the repository root, an already-built binary can be exercised against
the Python gateway's loopback integration suite:

```sh
THELYN_TEST_AGENT_BINARY=/absolute/path/to/hostagent PYTHONPATH=src \
  python3 -m unittest discover -s tests -p test_host_agent_tls_integration.py
```

This checks enrollment, read-only requests, and reconnects. A native Linux
service, one-command installation, and Windows support require separate
verification.

## General native command and shell execution

Use `operation_discover` with `{"operation":"host-agent.host_exec"}` and select
the advertised callable Agent alias. `operation_execute` calls the same
registered `host-agent.host_exec` operation for native Agent or managed SSH
targets.

For example, after discovering the appropriate target:

```json
{"operation":"host-agent.host_exec","parameters":{"target":"agent.example","argv":["/bin/echo","literal; not shell"]}}
```

```json
{"operation":"host-agent.host_exec","parameters":{"target":"agent.example","shell":"printf '%s' \"$EXAMPLE\" | tr a-z A-Z; pwd","cwd":"/tmp","env":{"EXAMPLE":"fixture"},"timeout_seconds":10}}
```

Supply exactly one of `argv` or `shell`. The latter runs through the selected
host's `/bin/sh -c`, not a shell on the Thelyn host. `cwd` is optional;
`env` overrides the child's inherited environment (including PATH lookup).
The native Agent uses its existing OS service account and permissions;
there is no separate per-command ACL, local approval, implicit sudo, or
elevation. The existing central policy, approval and audit decisions apply
before the command is sent over the authenticated Agent channel.

For native results, `status: exited` reports the real `exit_code` or
`signal`; a nonzero exit is still a confirmed command result. Stdout and
stderr are separate UTF-8 text views (non-UTF-8 bytes use replacement
characters). Each stream is bounded at 16 KiB by the existing message
channel, with explicit `stdout_truncated` and `stderr_truncated` flags; use
the existing file-transfer operation for file bytes. A native command may
run for 30 seconds by default, configurable from 1 to 35 seconds to fit
the gateway's existing request deadline. On timeout, the command process
group is cancelled and `timed_out` is returned, not a normal exit code.
A process that could not start is `start_failed`, while interrupted or
unconfirmed execution is distinct. A lost connection provides no proof of
command completion; do not assume no effect or retry automatically.

Managed SSH retains its combined-output result and its existing identity.
An explicit SSH timeout limits the transport wait and cannot prove that
the remote command stopped. A disconnected native Agent is not retried
through SSH, and unknown aliases are not routed to another host.

## Independent agent updates

The Host Agent is versioned independently from the Thelyn server. Compatible installations can update the agent without reinstalling or restarting the server. Verify that the updated agent reconnects and reports its version; the updater retains the previous known-good agent for rollback.

## One-command Linux install

The Python gateway's `pair` command renders one shell command for the
selected, versioned agent **and** updater binaries. Pass the matching HTTPS
URLs and SHA-256 values from the same platform entry in `install_pairs` in
the release manifest:

```sh
thelyn-agent-gateway --state-dir /state/agent-link pair linux-host \
  --server https://thelyn.example:18444 \
  --bundle-url <agent-https-asset> --bundle-sha256 <agent-digest> \
  --updater-url <updater-https-asset> --updater-sha256 <updater-digest> \
  --inventory-file <owned-files-linux-ARCH.json> --user <non-root-account>
```

For Web/MCP onboarding configure the existing agent URL/digest and also
`HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_URL` and
`HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_SHA256` for the same selected
release/platform. Both use the same issuer. The resulting command
downloads and checks both staged binaries, verifies their platform and
matching exact version, and only then enrolls the agent.

The installer starts the existing non-root agent and enables a passive
systemd path watcher. It does not start the one-shot worker during normal
install, schedule updates, or use SSH. The watcher only starts the fixed
updater when an explicit platform/MCP update publishes a staged request.
The worker owns the exact agent binary swap and existing local rollback;
the live VM test is still outstanding.

## Stage an independent Linux release

Use the repository's Go toolchain and a new output directory. The following
stages only local artifacts; it doesn't upload or create a release:

```sh
python3 packaging/build_go_agent_release.py --version v0.1.0-rc.1 \
  --output /tmp/thelyn-agent-v0.1.0-rc.1
(cd /tmp/thelyn-agent-v0.1.0-rc.1 && sha256sum -c SHA256SUMS)
```

The version above is an example release candidate. Agent release tags use an
independent namespace, e.g. `host-agent-v0.1.0-rc.1` or `host-agent-v0.1.0`.
The executable reports the unprefixed semantic tag `v0.1.0-rc.1`. Each
release contains raw Linux amd64 and arm64 assets named by platform, a
SHA-256 file, and a JSON manifest. Supply the selected raw asset's HTTPS
download URL and its exact SHA-256 to the agent installer. The target needs
neither a repository checkout nor a Go toolchain. Build verification of a
non-native architecture is not evidence that the binary ran on it.

The release build includes the separate updater by default. The manifest
lists raw platform assets under `artifacts` and `updaters` and pairs them
under `install_pairs`. The update cache only serves replacement agent
binaries; the worker artifact is installed alongside the agent initially.

The controller may be reached over HTTP on a trusted network, but the
installer and update worker still require HTTPS for artifact bytes. An HTTP
artifact URL is rejected before the controller dispatches a host update.

### On-demand SYSTEM one-shot

The installer-managed path unit activates a Type=oneshot worker when an
explicitly approved update has staged its local request. The non-root agent
fetches the exact HTTPS asset and checks its SHA-256. The root-owned,
non-networked one-shot opens regular staged bytes in a fixed state
directory, checks the architecture and digest again, updates only the fixed
executable, and restarts only `homelab-commander-agent.service` under its
non-root account. It cannot run caller-provided commands. The prior binary
and its managed inventory are restored if matching confirmation is absent.
The stop hook is recovery-only; it never reapplies a request. Real systemd
activation/rollback and recovery after abrupt power loss are distinct VM
acceptance scenarios.

### Managed release inventory

Use the matching `owned-files-linux-ARCH.json` from the exact selected Agent
release with the gateway `pair --inventory-file` option, or configure
`HOMELAB_COMMANDER_AGENT_BINARY_INVENTORY_FILE` for Web/MCP onboarding.
The installer verifies the selected binary, version and platform before
enrolling, then writes a local `owned-files.json` under the install directory.
Older callers without the extra option retain compatibility by recording the
verified binary's own release version and digest.

Each manual update is bound to the exact selected version/platform/digest.
The fixed worker records the new inventory only after replacement health
and matching confirmation; a failed activation restores the prior inventory.
The v1 update inventory lists only `rootine-host-agent`, the stable installed
executable basename used by previous signed agents and system workers. The
downloaded assets for new releases are named `thelyn-host-agent-linux-*` and
`thelyn-agent-updater-linux-*`; the resolver also accepts historical assets
without modifying their published release metadata. New installations using the
previous default service account name receive `thelyn-agent` and expose the
`thelyn-agent.service` systemd alias. Repair retains
the existing service account, state, unit names and internal executable paths.

Do not rename the v1 installed executables or their system units in place:
historical agents, updater binaries, repair scripts, ownership inventories,
rollback and uninstall depend on them. A future filesystem rename needs an
explicit coordinated installation-format migration, including downgrade tests.
The previous system-updater environment variable is accepted for deployed
systemd drop-ins.
The installed updater and unit checksums are recorded separately in
`installer-files.json`; ordinary agent updates never overwrite those files.
Identity, CA, configuration and persistent state are outside either list. Future releases may add validated package files only after the
installer explicitly knows it owns and installs those paths.

## Manual service observation

On Community Edition, start an observation deliberately through the existing
`operation_execute` tool, for example:

```json
{"operation":"host-agent.observation_start","parameters":{"target":"linux-test","unit":"example.service","duration_seconds":900}}
```

Record the returned `watch_id`. Read the observations through
`operation_query` with `host-agent.observation_events` and that `target` and
`watch_id`. The start defaults to 900 seconds. This observes the local
systemd status, not application-level HTTP or DNS reachability.

The first sample and subsequent state changes carry their original UTC
times. The agent continues the observation while disconnected, retains its
latest 512 pending events on disk, and replays them when it reconnects.
Thelyn records each event ID once and acknowledges it after storage.
The result includes the cumulative agent-side discard count. The local
buffer and active watch state survive an agent process restart. An unexpired
watch resumes with its original deadline and last recorded state; it does not
invent samples or reconstruct transitions that happened while the process was
not running. Expired watches are not restarted. Nothing is scheduled
automatically.

### Native host package worker

The full installer of a compatible release installs the on-demand package
worker and path alongside the existing Agent updater. It runs only explicit
repository-refresh or selected/all native Linux package update jobs admitted
through the platform's existing policy; it is not a general root command
executor. Package jobs have durable, read-back-verified receipts and an
interrupted claim is never automatically replayed. Older binary-only Agent
updates do not install these worker units; a compatible full installation or
explicit migration is needed. The installer ownership inventory and the existing
uninstall path cover both worker units. See the [Tune package guide](../docs/TUNE-PACKAGE-CHECK.md).

## Shared Agent release source in a standard gateway installation

A gateway using an already configured HTTPS Gitea connection can discover
Thelyn and Agent releases and stage verified Agent artifacts without a
separate manually maintained artifact JSON. The installation supplies the
release repository's actual identity through
`HOMELAB_COMMANDER_AGENT_RELEASE_REPOSITORY` (for example
`owner/repository`) and, if multiple Gitea targets are configured, its
existing named target through `HOMELAB_COMMANDER_AGENT_RELEASE_TARGET`.
Use the already configured repository credential reference; do not copy a
token to the Agent or browser. The gateway also uses the existing
`HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN` for its artifact delivery origin.
The default bounded cache (128 MiB) lives under the existing gateway state
directory. No new mount, service, network port or credential is required.
An explicitly configured `HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG` still
takes precedence and is not overwritten.

The gateway refreshes its one shared release catalogue hourly and when
the operator deliberately selects Check now. Candidate comparison uses
the currently observed installed version, channel and architecture;
an unavailable, stale or unconfigured source is reported explicitly and
does not imply that Agents are up to date. A release deployment can provide its selected official `HOMELAB_COMMANDER_RELEASE_CATALOG_URL` where appropriate; a URL
alone enables metadata comparison, not unverified artifact execution.
If update artifacts are not configured, no update action is offered for
a metadata-only candidate. The existing verified artifact source is
required for on-demand execution.

The source-build Web-only quickstart does not include a native Agent
gateway. Set deployment-specific repository and origin values in the
existing native gateway service environment when that service is installed;
no product-wide default external repository is assumed.
