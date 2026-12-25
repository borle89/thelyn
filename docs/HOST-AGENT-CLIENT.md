# Thelyn SSH host-agent client

The optional host-agent reader connects to another Linux system over regular
SSH. A local Docker or Proxmox API connection does not require installing a
host agent on the system running Thelyn.

Set `HOMELAB_COMMANDER_HOSTS_CONFIG` to an operator-managed JSON file, e.g.:

```json
{"lab-node":"commander-agent@lab-node"}
```

The account, SSH key and known-hosts setup belong to the existing operating
environment. The named endpoint can use an SSH configuration alias; Thelyn
requires the host key to be known, disables forwarding, and calls only the
fixed `homelab-commander-host-agent` command with a JSON request over stdin.
For a dedicated reader on another host, give the SSH identity only the Linux
permissions it needs to read service state. It does not need sudo. Do not copy
production SSH private keys into an image.

With the matching separate Agent package installed there, `api_read` provider
`host-agent` supports `health` (target) and `service_status` (target and exact
systemd unit). Health reports the supported protocol; service status reports
systemd state from that remote system. The Thelyn reader exposes no shell
or remote service actions. No agent is started or enrolled automatically.


### Paired outbound targets

After enrollment, an agent is automatically available as an outbound target.
Use `operation_discover` with module `host-agent` to obtain callable target
names for the existing health, service status, file and observation operations.
The returned `targets` and `target_details` identify the callable target, the
transport, and (for an outbound agent) its enrolled ID and session state. The
automatic alias ordinarily has the form `agent.<enrolled-id>`. Explicit
configured aliases and existing SSH names remain authoritative; an automatic
alias receives a deterministic disambiguating suffix if necessary. Always use
the discovered alias, not a guessed host name or the raw enrolled ID.

A paired agent remains discoverable while offline. Native operations do not
fall back to SSH when its outbound connection is absent. An unknown target
requires renewed discovery; an unavailable gateway is a transport failure;
a disconnected agent is a known target without an active session. An unknown
operation outcome is not safe to retry automatically. Older agent builds may
lack a particular operation even when their session is connected.

## Resuming a bounded manual observation

The existing observation start response confirms the original absolute expiry,
which is now persisted with the watch ID, unit and most recent recorded state
in the agent's bounded observation spool. A restarted agent resumes only
watches whose expiry is still in the future, including while its gateway is
unreachable. Unchanged state does not emit a duplicate sample; a genuine state
change is recorded with its actual local observation timestamp and stable
event ID. The last state and event are committed together before transmission,
and acknowledging or discarding a queued event does not reset that state.

There is no reconstruction of changes while the agent process was stopped.
Expiry does not remove queued events; those retain their original timestamps
and replay when connected. Repeating an active watch ID cannot extend the
deadline or silently change its unit. Expired watch definitions are pruned on
startup and before accepting another watch. The bounded spool retains no
credentials or command output; when its watch store is full a new watch is not
accepted. The existing operator-started CE observation, acknowledgement and
query operations remain operator-initiated.
