# Thelyn Turnback: offline file bundles

This independent Linux CLI can run without Thelyn, MCP, Git, an API credential,
or a Docker socket. Start with the [recovery guide](../docs/PACKAGE-RECOVERY.md)
to choose the appropriate path. Offline file recovery is not image rollback
or a complete service recovery. The image is optional; the
stdlib-only CLI also runs directly on Linux with Python 3.11 or later.

1. Prepare a quiescent directory containing the files you explicitly want to
   recover. Export any databases with their native tools first. Use a protected
   destination; files may contain secrets even though the CLI report does not.
2. Create and verify a bundle, then copy the entire bundle to independent storage.
3. Restore into a new staging directory and manually validate application state
   before putting it back into service.

```sh
python3 recovery/rootine_recovery.py create /offline/source /backups/example
python3 recovery/rootine_recovery.py verify /backups/example
python3 recovery/rootine_recovery.py restore /backups/example /restore/example
```

The destinations must not exist. Use a Linux filesystem supporting atomic
no-replace directory rename; otherwise the operation reports an error without
publishing the output. A failed operation does not replace the target. An abrupt
process or power loss can leave a hidden staging directory and is not a guarantee
of power-loss durability. Restrict changes to the source, bundle and destination
parents while commands operate; they are trusted paths controlled by the operator.

The manifest records relative paths, directories, file sizes and SHA-256 digests
to check ordinary corruption or accidental changes, not authenticity. A restore
compares the exact bytes staged for publication. Symlinks and special files are
not accepted. The output is private and does not preserve owner, original mode,
ACLs, timestamps, hardlink relationships, or xattrs. Account for these when
preparing service-specific restores. This version does not write into live
volumes, automatically recreate workloads, encrypt storage, or back up live
databases. Deploy a tested independent copy before depending on it during an
outage. No changes to existing policy, login, approvals, or audit routing.

Optional separate container (use explicit protected local mounts). The following
example uses standard rootful Docker without user-namespace remapping. Run as the
host account that can already read the source and write the mounted destinations.
Matching its UID/GID ensures that account can read the private output afterwards.
For rootless or remapped runtimes, use the appropriate mapped account, or have the
existing privileged backup account manage the output; do not broaden permissions
to share it.

```sh
docker build -t rootine-recovery:local recovery
docker run --rm --network none --user "$(id -u):$(id -g)" \
  --mount type=bind,src=/offline/source,dst=/source,readonly \
  --mount type=bind,src=/backups,dst=/backups \
  rootine-recovery:local create /source /backups/example

docker run --rm --network none --user "$(id -u):$(id -g)" \
  --mount type=bind,src=/backups,dst=/backups,readonly \
  rootine-recovery:local verify /backups/example

docker run --rm --network none --user "$(id -u):$(id -g)" \
  --mount type=bind,src=/backups,dst=/backups,readonly \
  --mount type=bind,src=/restore,dst=/restore \
  rootine-recovery:local restore /backups/example /restore/example
```

The command only prints operation status and entry count, or a fixed reason code.
Tests from the repo root: python3 -m unittest discover -s recovery -v.

## Encrypted independent generations (Turnback)

The independent CLI can stage and restore a **quiesced file-state export**. It is
not a live database snapshot or a complete automatic deployment. Native SQLite
backup/export and real Core drill are tested separately.

Run `python3 encrypted_recovery.py init /persistent/turnback/keys` on the
independent recovery host, where the parent already exists. Enter the chosen
recovery passphrase (not a Thelyn login). Keep the encrypted private PEM
there; retain a separate recovery copy of the keypair and passphrase. Copy
**only** the public `recipient.pem` to the backup sender.

* `seal SOURCE PUBLIC_CERT NEW_ARCHIVE` creates a verified file-state bundle,
  then encrypts it with OpenSSL CMS authenticated AES-256-GCM and recipient
  public-key encryption. The printed SHA-256 is for transfer verification.
* Transfer the completed encrypted archive and its expected checksum using the
  configured authenticated host connection, then run
  `publish RECEIVED_ARCHIVE EXPECTED_SHA256 EXISTING_GENERATIONS_DIR` on the
  independent host. Two successful generations are retained; a mismatch does
  not replace a prior generation. Encryption alone does not authenticate sender
  identity; the existing authenticated transfer must provide that property.
* `restore GENERATION KEYPAIR NEW_DESTINATION` prompts for the passphrase,
  authenticates/decrypts, verifies the bundle and publishes a new destination.
  It never overwrites an active Core or restores automatically. Ordinary file and directory
  mode bits are retained by the base copy path; full owner/ACL restoration and
  application-specific state require an explicit deployment drill.

These commands may run in the independent Recovery image with
`--entrypoint python3 IMAGE /usr/local/lib/encrypted_recovery.py ...`.
Do not copy the passphrase into command-line arguments or a normal backup job.
The on-disk generation is encrypted; temporary data on the sender and during
operator restore remains local in a mode-0700 staging directory.

### Remaining release work

Registration-driven provisioning of the independent one-minute watchdog and
stopped-container activation is not implemented by this CLI. Tested standalone watchdog and Web UI primitives are below.
The watchdog must start only the Recovery UI, never perform restore; direct
Recovery URL must remain available, with optional operator-configured reverse
proxy for web UI only. Complete Core data/credential key export and restore,
version-specific deployment and official signature verification still need
end-to-end proof. No production recovery has been performed.

### Independent availability check

`watchdog.py` is a one-shot check intended for an independent host's systemd
timer (`OnBootSec=1min`, `OnUnitActiveSec=1min`). A local JSON configuration
selects the endpoint, its expected status, durable state location and an
operator-provided command that starts **only** the independent Recovery UI.
For example (replace all paths and address with the registered host settings):

```json
{
  "url": "https://commander.example.invalid/health",
  "expected_status": 200,
  "state_path": "/persistent/turnback/watchdog.json",
  "start_argv": ["docker", "compose", "-f", "/persistent/turnback/compose.yaml", "start", "recovery"]
}
```

A successful probe clears the failure count. Three consecutive unsuccessful
checks trigger the start command; a failed activation retries next minute.
A successful start is not repeated until Thelyn becomes reachable again.
This check never invokes restore. The operator must install the separate timer
with `ExecStart=/usr/bin/python3 /path/to/watchdog.py /path/to/watchdog.json`.
A standalone Recovery UI is provided below; registration-driven provisioning
still needs integration. This example does not provision timers or alter a live host.

### Standalone Recovery Web UI

The image also contains a standalone HTTPS interface for selecting one of the
two retained generations, verifying it with the recovery passphrase or
explicitly restoring its verified files into a newly named staging directory.
It runs without Thelyn, MCP, OIDC or a running database. A verification
produces no restored files; a restore never overwrites an active installation,
starts a service, modifies DNS or changes the live reverse proxy. The page
reports only success/failure, entry count and the relative staging name.

On the independent host, create the persistent generations, keypair and restore
directories during setup, and obtain a TLS certificate/key for the direct
Recovery URL. The example `compose.example.yaml` has the same independent CLI
image with the Web entrypoint. Set the documented environment variables to the
actual configured paths, bind address, port and previously verified image.
Run `docker compose -f compose.example.yaml create recovery` to prepare an
initially stopped container; start it for the initial independent access test,
then stop it. Configure the external watchdog's static start command to
`docker compose -f /path/to/compose.example.yaml start recovery`. No
registration or deployment is performed by these examples.

For direct HTTPS use the actual certificate for the selected hostname or IP.
The optional existing web reverse proxy may route the web interface to the
Recovery host after the operator detects a Core outage; leave MCP, API and
agent routes unchanged. Preserve direct Recovery HTTPS even when a proxy is
available. If an operator instead terminates TLS at a trusted proxy, omit the
CLI TLS arguments and privately bind the backend so the passphrase never crosses
an unencrypted public connection. No second login is introduced; only the
recovery passphrase is needed for verification and staging.

The UI currently validates and restores encrypted **file-state**, not a
complete signed-version application deployment. Full application-wide consistent snapshots, independent watchdog provisioning, full credential-key recovery
and installation of the exactly matching officially signed artifact remain
release-blocking integration work. The UI does not claim that staged files are
already a running restored Thelyn.

### Registration and daily encrypted backup delivery

The sender is packaged in the Core image under `/usr/local/lib/turnback/`
with OpenSSL and the existing OpenSSH client. The sender and receiver share
`backup_delivery.py`; the receiver does not
require the Recovery UI to run. This implements the transport foundation for a
one-time registration. The independent host first prepares its persistent root
with `generations/` and the passphrase-protected `keys/` from the existing
initialization step. The operator selects an already-authorized Thelyn
managed SSH target and the receiver script's actual location on that host.
The sender discovers the independent root, generation directory and public
recipient certificate over that **existing authenticated channel**, and saves
this association. The private key and passphrase stay on the independent host.
No new login, network service, grant or separate credential is created.

In the Thelyn runtime, where the existing managed SSH configuration and
consistent source files are available, register once (paths are examples,
replace with the operator-selected deployment paths):

```sh
python3 /usr/local/lib/turnback/backup_delivery.py register \
  /var/lib/commander/turnback /var/lib/commander/export \
  --target RECOVERY_TARGET --remote-root /persistent/turnback \
  --remote-script /path/to/backup_delivery.py --sqlite core.db
```

The state directory must already exist and must be outside the exported source.
The receiver script and its two recovery modules must be available to the
existing SSH account on the independent host; they are also shipped in the
Recovery image. Existing host SSH configuration may alternatively be used
explicitly via `--transport ssh`; the default `commander-ssh` selects
Thelyn's managed target and identity without copying any credentials.
An outbound-only Host-Agent transfer adapter is not yet available: the current
agent file operation is frame-limited, whereas backup delivery streams bytes
over SSH stdin (not as a command argument or into MCP responses).

Pass `--sqlite RELATIVE_PATH` once for each known SQLite database in the
export. Native SQLite online backup includes committed WAL transactions and
does not copy live WAL/SHM/journal sidecars; other source files must be stable
or a consistent application export. Multiple databases are not made a single
cross-database transaction by this operation. The production database and
credential-store path inventory, native export of any other stores, consistent
application-wide snapshot and exact officially signed version metadata are
still to be integrated; no production paths are guessed here.

For recurring delivery, invoke:

```sh
python3 /usr/local/lib/turnback/backup_delivery.py daily /var/lib/commander/turnback
```

This command runs at most one confirmed backup per UTC day, retains a pending
encrypted archive until an authenticated receipt matches the checksum, and
retries the same bytes if a transfer or receipt was interrupted. The receiver
publishes only after byte verification, deduplicates a previously received
identical generation and retains the two newest successful generations. The
operator may explicitly use `--force` for an additional backup. Use an
operator-managed systemd timer or equivalent scheduler on the sender;
an example is an hourly invocation (one confirmed backup per day, with failed
attempts retried on subsequent invocations). For a specific daily time use
`OnCalendar=*-*-* 03:00:00 UTC` or the time selected by the operator. A timer
can use `Persistent=true` to catch a missed invocation. A typical one-shot
unit runs the CLI inside the already-configured Thelyn runtime (for example
`ExecStart=/usr/bin/docker exec COMMANDER_CONTAINER python3 /usr/local/lib/turnback/backup_delivery.py daily /var/lib/commander/turnback`).
No timer is automatically installed or enabled by the example.

The automated fixture proves native SQLite backup including committed WAL data,
streamed receiver process, three successive generations, loss of a receipt and
safe retry, rejected corruption and complete restoration. The opt-in
`PYTHONPATH=src python3 recovery/ssh_delivery_fixture.py` additionally starts
a disposable SSH daemon bound only to localhost using fixture keys and its own
temporary config. It verifies the actual managed SSH transport for a backup
larger than the current Agent frame limit. Run this only in an authorized test
environment with OpenSSH server available; it requires root to start the
temporary daemon and removes its fixture files afterwards. It does not modify
the installed daemon, host accounts or SSH configuration.

Remaining before release: provisioning the independent timer/watchdog, making the real application
snapshot complete with credentials and its verified signed version, and
end-to-end full recovery to a running replacement. No active production timer or transfer has been configured as part of this change.

### Optional Thelyn UI and backup worker integration

Combine the existing operator Web UI Compose overlays with
`packaging/web-ui/compose.turnback.yaml`. Set:

- `COMMANDER_TURNBACK_STATE_DIR`: persistent private sender state.
- `COMMANDER_TURNBACK_SOURCE_DIR`: prepared consistent application export.
- `COMMANDER_TURNBACK_SQLITE`: JSON array of relative SQLite database filenames
  (for example `["core.db"]` only if that is the actual database).
- `COMMANDER_TURNBACK_SSH_STATE_DIR`: the already configured Thelyn managed
  SSH profile directory. Reuse its existing access and identity, without copying
  keys or changing permissions.

The optional worker uses the same Thelyn image and polls the shared control
state once a minute. It alone mounts the selected source export and existing
SSH profiles; the Web UI receives only the shared sender state, never the
recovery host's private key or passphrase. No new port is published. In the
existing Thelyn session, open Infrastructure → Turnback, choose a
previously configured SSH target, enter the independent root and receiver
script path and the direct HTTPS Recovery URL. The worker discovers the public
certificate over that existing authenticated SSH connection. A confirmed
registration enables daily backup; the UI reports the latest confirmed
generation, allows pausing/resuming the daily schedule and explicitly queuing a
backup now. Registration is intentionally once per configured receiver; no
silent re-binding of an existing sender or erasure of backups occurs.

The existing opt-in host-side Thelyn self-update worker can also request a
fresh backup before switching the MCP service. Add these arguments to the
existing `commander-package ... process-update` invocation **only when the
operator has configured the shared state and wants the pre-update backup**:

```sh
--turnback-state /absolute/host/path/to/turnback-state --turnback-timeout 3600
```

This existing update-job contract waits for a successful receipt for its own
new backup request, not the last daily backup. If the opt-in backup is
unconfirmed, the existing job reports `failed_before_switch` with phase
`turnback_backup`, leaving the current version active. Without the option,
or before a receiver has been registered, the established update path is
unchanged. No new update condition is applied to unconfigured installations.
This is not a general managed-host update or automatic recovery trigger.
A queued manual or pre-update backup may run even while the periodic schedule
is paused, because it is an explicit request.

This integration is still conditional on the actual consistent export,
independent receiver setup and exact deployment metadata provided by the
operator. It does not configure the independent watchdog timer automatically,
restore credentials or install signed versions. Those are separate remaining
release requirements. The UI, worker and pre-update integration use disposable
test data and never automatically perform a restore.

The exact-image packaged Core drill now also tests a synthetic protected credential, actual SQLite operator state and real read/login after encrypted restore. See [the full fixture and its limits](../recovery-core-drill/README.md). Local immutable OCI image identity is not official signature verification.
