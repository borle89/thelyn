# Tune: native host package updates (CE)

Use the existing generic discovery/query tools with the configured host-agent
target and the discovered `host-agent.package_check` operation. This native
outbound request reads Linux distribution metadata and the local package cache
(APT, DNF or APK), without SSH fallback. It does not refresh indexes, install
packages, change repositories, perform distribution upgrades or reboot.

A report contains the manager, `metadata: local_cache`, status, up to 100
candidate names and installed/available versions, and a truncation flag.
An empty `checked_cached` report only means there were no candidates in the
current local cache; it does not prove upstream freshness. Unknown versions
are empty strings. Unsupported profiles and unavailable agent/package manager
responses are explicitly separate. An older agent may not support this request.

Cached checks remain independent of deliberate package jobs. A connected
host must use the automatically discovered outbound alias (for example
`agent.lab`); no SSH or arbitrary shell fallback is used by Tune.

## Candidate cache and schedule

The agent gateway checks connected enrolled agents' local package metadata every
six hours by default. Change the interval in seconds with
`HOMELAB_COMMANDER_TUNE_CHECK_INTERVAL_SECONDS`; the process checks for due
hosts once per minute. A manual `host-agent.package_check` triggers the same
read immediately. It never refreshes package repositories, installs packages,
or restarts a machine. The durable per-agent finding is stored in the gateway's
existing SQLite state and keyed by stable enrollment identity.

The `host-agent.package_candidates` generic read returns the last attempt,
last successful check, next due time (Unix timestamps), configured interval,
connection and evidence state, and last successful candidate report. Failed
or offline checks do not discard prior evidence; the old report becomes stale.
A fresh check is only fresh evidence of the **local** package cache, never proof
that upstream repositories are current. Unknown/disconnected hosts are not
treated as fully updated. This operation is available to the existing generic
operator interface; the Tune page shows these findings. Explicit repository refresh is a separate job.

## Operator Update Center

Open **Infrastructure → Tune** in the existing authenticated Web UI. Select an
enrolled host, then view its persisted package candidates and installed/available
versions, last attempt and success, next due time, connection and stale status.
**Check now** performs a deliberate cached package read for the selected host
only; merely opening the page never checks packages or applies changes. The
existing Thelyn and Host Agent software release views remain linked separately.
With a compatible installed package worker, **Refresh repositories** explicitly
runs the native package-manager refresh. Select one or more listed updates and
choose **Update selected**, or select **Update all**. Either action creates a
unique asynchronous job; acceptance is not update success. The result page
shows status, actual installed versions before and after, any unconfirmed
changes, and the APT reboot-required marker when reported. Refresh the job's
result to see completion. Use Check now to re-read cached candidates afterwards.
No automatic package installation, release/distro upgrade or automatic reboot is
performed. Docker service image updates are a separate Tune page.

## Native package job contract

Discover `host-agent.package_job` and `host-agent.package_job_status` through
the existing six MCP operations; both use `operation_job`. For example:

```json
{"operation":"host-agent.package_job","parameters":{"target":"agent.lab","job_id":"0123456789abcdef0123456789abcdef","action":"apply","all":false,"packages":["example-package"]}}
```

For repository refresh use `action: "refresh"`, `all: false`, and an empty
`packages` array. For all candidate updates use `action: "apply"`,
`all: true`, and an empty array. Supply a fresh 32-character lowercase
hexadecimal job ID for each distinct job. A retry of the same ID and exact
request is idempotent while its durable local receipt remains. A changed
request must use a different ID. Read the result using the same target and
`job_id`; never treat accepted, queued, running, or unknown as success.

The action uses the existing central `package.update` policy. A deliberate
authenticated Web action uses the existing operator path. Native APT, DNF and
APK use fixed package-manager arguments, never user-provided shell commands.
The worker uses installed-package readback; incomplete readback or interrupted
work remains unconfirmed. Selected packages must still be update candidates
when the job runs. A result can be partial or truncated; it is not a blanket
certificate for every installed package.

The normal one-command installer provisions a dedicated on-demand systemd
package worker only when the bundled updater supports it. The Agent stays
non-root. The worker's service and path are included in the existing installer
ownership inventory and removed by the ordinary Agent uninstall. Existing
installations whose updater predates this capability cannot use the feature
through an Agent binary-only update; use a compatible full installation in a
test environment or plan an explicit installer migration. There is no silent
migration or privilege grant to existing running agents.

## Supported package managers

Native package refresh and selected updates support APT. DNF and APK support is covered by automated tests; verify on the target distribution before relying on installation.
