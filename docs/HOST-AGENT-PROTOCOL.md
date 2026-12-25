# Thelyn host-agent protocol 1

One UTF-8 JSON request (up to 8192 bytes), then EOF; one JSON reply and exit.
Successful replies use `{"result": ...}`; errors use `{"error": "..."}`
and a nonzero exit status.

- `{"operation":"health"}` returns `{"result":{"status":"ok","protocol":1}}`.
  It proves the entry point and parser respond, not host reachability or
  permission to read systemd.
- `{"operation":"version"}` returns the agent name, agent component version and
  protocol version. The agent version is independent of the MCP release version.
- Existing `{"operation":"service","unit":"example.service","action":"status"}`
  is unchanged. It queries systemd for that exact unit's three state fields.
  Health and version never invoke systemd and don't take any parameters.

The installed wheel command `homelab-commander-host-agent` calls
`homelab_commander.host_agent:main`. The agent Dockerfile copies that same
source file and invokes it as a script via `python3 -I -B`; both paths use
the same dispatcher and version constants. A standalone image health/version
probe does not need a host mount or privileged mode.

## Automatically reported host profile (additive v1 frame)

The authenticated gateway may advertise `host_profiles: true` in its existing
challenge. An updated Linux agent sends one `{"type":"host_profile","profile":…}`
frame after authentication is confirmed and before processing requests. This is
not a new MCP tool or a permission grant. Old agents ignore the optional
challenge field; updated agents omit the profile frame when the gateway does
not advertise it. Health replies remain unchanged.

The gateway associates a validated, bounded profile (schema version 1) with
the authenticated agent identity, never an identity supplied in profile data.
The last accepted profile is stored in the gateway registry with a server-side
UTC observation timestamp. An overview row shows `profile`,
`profile_observed_at`, and `profile_status` (`observed` for the responsive
session that supplied the profile, `stale` for retained prior evidence, or
`unknown` when no profile was reported). Each report is refreshed on
reconnection. Unsupported agents remain usable and report unknown or stale
profile evidence.

The report includes Linux distribution/version/name (os-release), architecture
and agent version, logical CPU count/model, total RAM, block-device capacity and
rotational indicator, root filesystem capacity, network interface names and
addresses, and known package-manager/runtime executable detection. Missing
facts are null or explicit unknown/partial evidence. Executable detection
checks standard local paths; it is not proof of API access, runtime health, or
package-manager operability. No commands are executed, and no credentials,
serial numbers, application configuration, process arguments, or environment
variables are collected. Existing operator overview access is unchanged.

## Outbound native Agent update evidence (additive)

The gateway may probe the private `update_receipt` request with the exact
32-hex gateway job ID. Only a capable installed native Agent **and** its
one-shot updater answer the unused ID with `{"status":"not_found"}`.
Otherwise the gateway uses the unchanged legacy update frame. On the extended
path the existing update request adds optional `job_id`; the fixed legacy
root worker request marker remains unchanged, with the correlation recorded
separately. No new public tool, arbitrary command or policy is exposed.

Receipt status is one of `succeeded`, `rolled_back`, `rollback_failed` or
`failed_before_switch`, bound to the original job, candidate version and
candidate SHA256. A confirmed rollback includes the verified prior binary
SHA256. The native reader checks the actual executing executable bytes when
claiming success or restoration; the gateway additionally checks authenticated
session health for the installed version/platform and the durable job identity.
Missing/unknown, mismatched, lost or unavailable evidence never becomes a
terminal outcome. Pending receipt-capable jobs can be read after gateway restart
without repeating an update. Existing update/confirm messages remain available
for older installations. See [outgoing event evidence](OUTGOING-WEBHOOKS.md#native-agent-terminal-update-receipts).
