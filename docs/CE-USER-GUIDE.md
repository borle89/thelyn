# Thelyn Community: operator user guide

Thelyn manages infrastructure from a single operator interface. CE
provides manual administration, observation, diagnosis and explicitly
selected updates. It does not automatically repair failures or perform
automatic maintenance. The operator makes changes deliberately; an AI
client connects through the same six generic MCP tools and the central
policy.

## First installation and sign-in

Follow the [installation quickstart](QUICKSTART.md). Start with a Linux
machine, Docker Engine and Compose, a trusted source or a verified release
image, and persistent operator data. Use the documented standard installation with shared operator state.
Isolated development examples are not a full target-capable deployment.
Use the exact source or public image for your selected release.

1. On the machine where Thelyn is installed, run the installer/Compose
   instructions for your exact release. Save the first-time setup
   password privately. Do not copy it into chat, screenshots or a
   source-controlled environment file.
2. Open the installation's displayed local web address. A browser on
   another machine needs network reachability. If necessary use an
   already authorized private SSH tunnel or HTTPS operator proxy.
3. At first setup, enter the initial one-time password, choose the
   operator username (the form proposes `Admin`), enter and repeat
   the new password, and submit. The initial password is consumed.
   Remember the username you chose, not a hardcoded test username;
   use it and the selected password for subsequent sign-in. Existing
   accounts keep their existing credentials.
4. Sign in with the native operator account. Existing configured
   Pocket ID deployments may use their supported linked sign-in,
   but the ordinary fresh CE operator setup does not require Pocket ID
   or a second administrator account.
5. The top-level page is the Dashboard. Start with read-only checks to
   distinguish an installed working application from an attached target.

**Address:** the Web UI and MCP service are different routes. The Web UI
loads a browser page; MCP clients use the configured server address
including the exact `/mcp` path. A public MCP address is optional.
Expose only routes you intentionally configure. See
[HTTPS network access](HTTPS.md), [Web configuration](WEB-UI.md)
and [policy startup](CE-POLICY-STARTUP.md).

If sign-in fails, check the exact address, existing operator credentials
and whether first-time setup has already been consumed. If the page will
not load, inspect Compose service status and the bounded Web logs on the
installation host. A health response does not prove a target is reachable.

## Navigation and appearance

Use the sidebar on desktop or the menu icon on a narrow/mobile viewport.
Expand a group and select its subpage; the current page is indicated in
the menu. Use **Appearance** to choose Light or Dark. The existing
operator settings provide the language selection (English/German).
The browser may offer **Install app** for the progressive Web app; that
does not install a Host Agent or grant a system permission.

The final candidate menu is organized by what the operator wants to do:

- Home / Dashboard
- Connections: Host Agents, SSH, External MCP Servers, APIs, Webhooks
- MCP: Rules, Approvals, Settings
- AI Clients: Overview, Chat applications, Command line, API
- Infrastructure: InfraScan, optional Turnback where installed
- Triage: Start diagnosis, Results
- Tune: Host packages, Docker containers, Thelyn updates
- Settings: Language, Users, Operations (Audit Log/History), and System

Connections is for Thelyn's connections **to** managed machines, services and
event endpoints. AI Clients is for clients connecting **to** Thelyn.
MCP contains only policy, approvals and settings, not a generic connection or tool-test console.

A protected page requires the existing operator session. Use **Sign out**
when done; sign-in/access errors and empty configured lists are distinct
states. Do not assume a page with no entries is broken.

## Dashboard

The Dashboard is an at-a-glance overview of the installation and attached
infrastructure. Open a tile to see the associated module records
and act there, rather than assuming an overview count is live proof of
an action. No configured targets, unavailability, and unknown status are
different outcomes.

The Host Agents tile combines connected/total
agents and their update state. A confirmed empty roster displays **No Host Agents**; over a successfully compared roster it reports **n updates available** or **All up to date**; **Updates not checked** reflects an unchecked/unavailable release catalogue, not zero updates. This is agent software, not host packages, container updates or
the Thelyn installation update. There is no separate duplicate Updates
tile.

## Infrastructure

### InfraScan (inventory)

InfraScan is the inventory/read view, not a connection manager.
It shows the components reported by configured sources. For details,
see [InfraScan](INFRASCAN.md). A fresh installation need not have Docker
or Proxmox API targets. Use the existing supported target setup to attach
them; a nonconfigured provider is not an error. When a report is missing,
distinguish unavailable data from an empty inventory.

The installation OS (not the underlying hypervisor or a container
hostname) is additional inventory evidence. Capture its actual profile
before starting Core on the installation machine using the packaged
quickstart's host-capture command. The existing configuration mount
reads `installation-host.json`; no extra Agent, privileged mount or host
access is assumed. The timestamp is the observation time; after 24 hours it
is last known/stale. Rerun the capture on the installation OS to refresh it.
A missing capture reports an unavailable source.

Enrolled Linux Agents contribute their stored authenticated profiles.
**Refresh Host Agent profiles** explicitly requests new observations from
connected compatible Agents; a due profile is also checked every 24 hours.
An offline/older Agent retains its real last-known time rather than
claiming a refresh. This is passive inventory, not scheduled diagnosis or
updates. See [installation and capture](QUICKSTART.md).

## Connections

### Host Agents

Host Agents execute operations in the target OS via the registered agent
connection. They are distinct from the Core/MCP container and from the
QEMU Guest Agent. Their job is to provide a connection, host profile and
the supported actions for an enrolled machine.

Open the Host Agents overview ([shared data and agents](WEB-CORE-READS.md)).

- **Agent name/ID:** choose a unique, recognizable identifier for the
  intended target and match it with its displayed target alias.
- **Connection/profile:** connected means authenticated agent communication,
  not proof that all OS services are healthy. A stale/unknown profile or
  disconnected host is not a successful operation.
- **Installed version and available version:** compare the reported native
  agent software with the existing release catalogue. Unknown means it
  has not been verified. A refresh checks available releases; it does not
  automatically install an update.
- **Install:** generates a one-time installer command. Keep it private.
  The command pairs exactly the agent you intend. Do not execute it
  until you have identified the correct target operating system.
- **Update:** select the existing agent and exact compatible offered
  version, start its update, and inspect its terminal outcome and the
  version reported after reconnect. A disconnected agent or missing
  candidate is not an update success.
- **Uninstall:** remove only the selected installation through the
  documented [agent removal workflow](CE-AGENT-UNINSTALL.md). Removal
  of the main Thelyn installation is a separate Settings action.
  Keep all unrelated services and agents untouched.

#### Install a Host Agent

Use the installation dialog's generated copyable command and run it
with the documented privileges **inside the intended target OS**.
An ordinary application Docker container is not the Linux host on
which to install an agent as a system service.

The install dialog's **Run on** dropdown offers three execution paths:

1. **Direct / Host:** paste the displayed installer into a terminal
   inside the target supported Linux host or VM (for example via that
   target's console/SSH). This path does not depend on Proxmox or QGA.
2. **Proxmox-VM:** enter the numeric VM ID. On the Proxmox node that
   owns the VM, run the generated `qm guest exec` wrapper. This sends
   the existing installer command into the guest. The selected VM must
   have a functioning QEMU Guest Agent; the conditional informational warning links to setup guidance.
3. **Proxmox-LXC:** enter the numeric CT ID. On the Proxmox node that
   owns the container, run the generated `pct exec` wrapper. This
   executes the installer inside the selected supported LXC, not on
   the hypervisor.

Illustrative command shapes (use the actual copied, correctly quoted
installer; do not literally pass the placeholder):

```sh
qm guest exec <VMID> -- /bin/sh -c '<generated installer>'
pct exec <CTID> -- /bin/sh -c '<generated installer>'
```

The installer token is single-use; do not recreate or rerun blindly if
an outcome is uncertain. Check the target service, agent overview,
authenticated health and then a harmless exact read operation (for
example the existing service-status operation) through that agent.
A successful command generation does not establish successful enrollment.
See [Host Agent](HOST-AGENT.md) and [client usage](HOST-AGENT-CLIENT.md).

#### Set up QEMU Guest Agent

Only necessary for the Proxmox-VM wrapper. Native direct installation
does not depend on QGA.

1. In the Proxmox Web UI under the target VM's Options, enable the QEMU
   Guest Agent. If a VM restart is needed for the virtio agent channel,
   schedule a normal guest shutdown and start with the operator; never
   reboot unrelated guests.
2. In the intended Debian/Ubuntu **guest**, with appropriate privileges,
   install and start the distribution's guest-agent package:

   ```sh
   sudo apt update
   sudo apt install qemu-guest-agent
   sudo systemctl start qemu-guest-agent
   sudo systemctl status qemu-guest-agent --no-pager
   ```

   On Fedora/RHEL-family guests use the distribution package manager
   (for example `sudo dnf install qemu-guest-agent`) and the applicable
   systemd service. Auto-start depends on distribution/device activation.
   Do not assume a successful install proves the host channel works.
3. On the correct **Proxmox node**, verify the guest-agent connection
   through a benign command before generating/using the installer:

   ```sh
   qm agent <VMID> ping
   qm guest exec <VMID> -- /bin/hostname
   ```

   Replace the placeholder with the actual VM ID. The hostname should
   be the intended guest's. If no response, check the guest service,
   VM Options, correct node/ID and whether the VM saw the enabled
   channel after a restart. Use direct installation if appropriate
   instead of modifying a guest just for QGA.

   Upstream reference: [Proxmox QEMU Guest Agent](https://pve.proxmox.com/wiki/Qemu-guest-agent)
   and [qm command](https://pve.proxmox.com/pve-docs/qm.1.html).

### SSH

Use this connection type when Thelyn can reach the system over SSH instead
of the native outbound Agent. Choose a recognizable free-form **Name** for the
target, enter **Host**, **SSH user**, **Port** and the target's independently
known trusted SHA256 server-key fingerprint. **Prepare connection**
generates the public-key installation command; copy and execute it on the
intended remote system through existing access. The generated private key
stays with Thelyn. Check the target identity before installing anything.

Use **Test** to perform the actual connection test. The status distinguishes
configured/not tested, successful last check and unconfirmed checks.
**Details** expands the connection information; copy controls are provided
for the applicable command. **Revoke** disables the selected local profile.
Thelyn uses its dedicated key to remove the corresponding public key from
the remote account and records confirmation. A new SSH session must then
explicitly reject the same key before its local private key is deleted.
If the remote is offline, removal fails, or the new login cannot be verified,
the private key remains available only to complete the revocation.
Use **Retry revocation** in the revoked connections section when the target
is reachable again. Timeout, network and host-key failures do not confirm
revocation. Other SSH keys and native Host Agent connections are unchanged.
The normal shared Compose state
is `/var/lib/commander/ssh`; an existing explicit `COMMANDER_SSH_STATE`
is preserved.

### External MCP Servers and APIs

External MCP Servers and APIs are separate Connections pages backed by
the target registry. A server configured here is one Thelyn calls, not
another AI client. See the [target connection workflow](#target-connection-workflow)
below for the exact fields and check semantics.

### Webhook connections

This Connections section groups incoming and outgoing webhooks with links
to their management pages. See [Webhooks](#webhooks) for both directions,
configuration and delivery results.

## MCP

MCP contains exactly **Rules**, **Approvals** and **Settings**.
AI-client registration belongs in its separate menu.

### Rules

The shared central CE policy applies to admitted MCP actions,
independently of which AI client sent them. No second permission system
is installed on a client or on the agent.

See [CE Policy](CE-ACTION-POLICY.md) and
[operator policy views](CE-POLICY-WEB.md).

- **Category** groups related actions. Use the category expand control
  to inspect individual actions rather than assuming **Mixed** (sliders symbol) means all allowed.
- **Without asking (✓):** Thelyn admits that operation without an operator
  approval prompt under the active policy.
- **Ask first (?):** an action needs the operator's decision before it
  continues.
- **Forbidden (⊘):** the action is blocked even with an individual approval.
  Removing the restriction is a policy change; it is not an approval
  of an already blocked request.
- The category has compact aggregate status (without asking, ask first,
  mixed, forbidden). Set all actions without asking or ask first, forbid
  all, or lift all forbiddances using its bulk buttons. For individual
  actions choose the ask/allow radio and prohibition separately.
- **Apply:** commits one category's edited rule settings. Check saved
  values after applying. An unsaved choice is not yet a policy change.
- **Approval pause:** an explicit bounded pause of approval requests
  using the existing supported pause mechanism. Check its displayed
  duration/end and end it deliberately when finished. It does not
  turn forbidden operations into allowed actions.

The compact layout and central policy are covered by candidate tests;
check the visual appearance on the final integrated build. When a
target cannot be reached, changing a rule is not a network fix.

### Approvals

An incoming action that requires approval appears in the shared queue.
Inspect the caller, operation, target, request parameters, time/deadline,
and status before deciding. If the action is not intended, deny it.
Approve only the actual request you recognize. On approval, the existing
continuation attempts that parked operation, and its result is separate
from the approval decision. A denied/expired request does not execute.
Use History for actual terminal evidence, not merely a granted badge.

Approvals display the registered client name and retain its
stable identity in details/audit; for a pending file write a deliberate
**Show content** disclosure renders its requested bytes (text or marked
non-text and size), not the file currently on disk. Contents are not
copied into History or webhooks. The protected disclosure is tested via the actual authenticated HTTP
route, including binary size and no disclosure after decision; the final
visual browser pass is separate. See [CE policy and approvals](CE-POLICY-WEB.md).

### Settings

Use the actual exposed server settings for your installation; avoid
inventing server fields. The local MCP URL is distinct from the optional
operator-configured public MCP URL. DNS/reverse proxy configuration is
an operator responsibility. Do not make public connectivity mandatory
for a local token client.

MCP Settings links to the endpoint configuration in AI Clients Overview.
See [MCP and integration configuration](INTEGRATIONS-AND-MCP.md) for
existing server configuration. The endpoint metadata settings do not
expose a socket, create DNS records or configure a reverse proxy. The user-facing manual operation catalogue is kept
separately in the AI documentation under [docs/ai](ai/), not a Web action
console.


#### Optional OpenBao credential storage

Open **MCP → Settings → Credential storage**. **Built-in** is the default:
credentials for connected services are read from protected local credential
files using file permissions, without an additional secret vault. Protect
the host and credential backups. Only the explanation and settings for the
selected storage mode are shown. Switching back to built-in storage
preserves the OpenBao configuration; it does not migrate or delete secrets.

Select **OpenBao** to use an independent encrypted KV v2 vault, then enter the
HTTPS server address (without `/ui` or `/v1`), a dedicated access token,
the KV v2 mount and a secret path. The token must have read, create and update
access within that path. Do not use the initial OpenBao root token. Creating
new credentials in OpenBao does not automatically migrate existing local
credential references.

Choose the certificate setup that matches your installation:

- **Trusted HTTPS / reverse proxy:** configure the proxy with a publicly
  trusted certificate for the exact hostname, for example a Let's Encrypt
  certificate. Use the proxy HTTPS address in Thelyn and leave the public
  CA/server certificate field empty. Private services may use a DNS-validated
  certificate and internal DNS without exposing OpenBao to the Internet.
  Configure and verify the proxy's own upstream connection separately.
  The proxy may renew its certificate without a change in Thelyn as long as
  the hostname and trusted certificate chain remain valid.
- **Direct LAN / private CA or self-signed HTTPS:** on the trusted OpenBao
  host, locate the public CA certificate (for a private CA) or the
  self-signed server certificate specified by the OpenBao listener's
  `tls_cert_file` setting. Copy its PEM text, including
  `-----BEGIN CERTIFICATE-----` and `-----END CERTIFICATE-----`, into the
  optional certificate field in Thelyn. The certificate must match the
  server hostname or IP address. Never copy the private key, OpenBao
  unseal keys or root token into this field.

Save, then select **Test connection**. A certificate error means the trust
chain, hostname/IP or validity period must be checked; HTTPS verification
remains enabled. When a self-signed server certificate or private CA is
replaced, update the certificate field with the new public certificate
and test again. A leaf certificate renewed under the same trusted private
CA normally needs no change in Thelyn. Clear the certificate field to
return to the standard system trust configuration.

For OpenBao's server-side installation and TLS options, see the official
[OpenBao operator quick start](https://openbao.org/docs/get-started/operator-qs/).

## AI Clients

First-level AI Clients has **Overview**, **Chat
applications**, **Command line**, and **API**. The account login for an
AI provider is not a Thelyn credential. The same named identity registry
serves all modes.

### Overview

- **Local MCP address:** choose/copy the reachable installation URL
  including `/mcp`, for local clients.
- **Public MCP address:** copy it only if configured; an absent value
  does not prevent LAN/VPN use. Having a configured address is not proof
  that an external provider can reach it.
- **Client name:** recognizable label such as `codex-cli`; use unique
  names for independently attributable clients.
- **Connection/auth type:** fixed Thelyn token or verified OAuth mapping.
  The generated client ID is not a token, nor is the active status an
  assertion of a live connection.
- **Create named token:** selected name/type, create and copy the token
  that is displayed once. Store it privately inside your actual client.
  Never paste it into a public plugin, prompt or issue.
- **Rotate:** issues a new token for the same stable identity and invalidates
  the old token. Update the external client.
- **Revoke:** intentionally disables the named credential; verify the
  displayed revoked result. Previously admitted in-flight operations are
  not automatically cancelled.
- **Register remote OAuth identity:** advanced mapping of a configured
  issuer, client ID and verified subject; not an OAuth setup or extra
  login. A normal named token does not use this form.

### Chat applications / Command line / API

Follow the [AI client connection guide](CE-AI-CLIENTS.md) for each
specific provider. It includes the fixed token Claude Chat procedure,
private ChatGPT Site relay, CLI configuration for Claude Code and Codex,
Google Antigravity and legacy Gemini CLI, regional limitations for
Gemini Chat, and provider API examples. It identifies exactly which
flows were actually tested and which only have provider documentation.
Start with real MCP initialization, six tools, and a read-only discovery
call. A provider API key and a Thelyn named token are not interchangeable.

### Direct command and shell execution

The six generic MCP tools remain the same. From a configured client,
discover `host-agent.host_exec` via `operation_discover`; then use
`operation_execute` with that exact operation and discovered target.
The native Agent supports an argument vector (`argv`) or explicit
`shell` script with optional `cwd`, `env` and `timeout_seconds`. Example
(only use the discovered alias of an intended test host):

```json
{"operation":"host-agent.host_exec","parameters":{"target":"agent.example","argv":["hostname"],"timeout_seconds":10}}
```

This is non-interactive, does not install a separate per-command allowlist,
and retains existing central policy. Agent commands run as the existing
OS service identity with its real OS privileges. Direct sudo is separately
mapped by the central policy, but shell script contents are not recursively
parsed into additional policy operations. Choose the policy accordingly;
there is no hidden privilege escalation or SSH fallback for an unavailable
native target. Inspect confirmed exit or signal, actual stdout/stderr,
timeout and truncation/unknown-result evidence before retrying. Nonzero exit
is a command result, not a connectivity failure. For Proxmox guests use
`host-agent.guest_exec` (kind `qemu` or `lxc`, target/VM or CT ID and argv
from discovery); Docker retains its separate exec operation. See
[integration operations](INTEGRATIONS-AND-MCP.md).

## Target connection workflow

Under Connections, the **APIs** page shows REST and supported optional
FRITZ!Box API targets; **External MCP Servers** shows external MCP targets.
Their shared registry is a single configuration source. Each compact row
shows identity, type, endpoint and last check status. Fresh installation
may present no configured targets. Use **+ Add target** to open the form.

- **REST:** unique name, URL, authentication mode, API-key header name
  where used, protected credential reference and configured resource
  definitions (JSON). During Edit, a blank optional stored credential
  preserves the existing value.
- **External MCP:** unique name, exact MCP endpoint URL, authentication
  mode, API-key header name and protected credential reference as
  applicable. This is the external server that Thelyn calls.
- **FRITZ!Box:** when that provider is available in the configured
  installation, use its URL including the actual port, username and
  protected credential reference. It is not automatically enabled just
  because the form exists.
- **Header Edit:** stored literal credentials are not displayed. Choose
  preserve, replace with a plain value, or use a protected reference as
  applicable to the field.
- **Test:** REST uses an existing parameterless GET/HEAD operation
  (preferably health/status/info); external MCP performs initialize and
  tools/list; FRITZ!Box performs the bounded read-only GetDeviceLog.
  No raw response contents are displayed. **Connection verified** proves
  that check, **Connection not confirmed** is not proof of connectivity,
  **No suitable read operation** is a missing test rather than a failure,
  and **Not tested** means unknown.
- **Edit:** save the selected configuration and re-test; the old check
  state becomes unknown. Running MCP sessions load the profile at startup,
  so reload with the documented controlled Core/session restart and
  rediscover the catalog before claiming the changed configuration is used.
- **Delete:** intentionally removes that configured target (red action),
  not the external machine or service.

See [API and webhooks](API-AND-WEBHOOKS.md), [Web configuration](WEB-UI.md),
[integrations](INTEGRATIONS-AND-MCP.md), [Fritz TR-064](FRITZ-TR064.md).
Docker/Proxmox configuration is distinct. The combined
`packaging/compose.api-targets.yaml` installs the shared configuration
directory/one-shot seed for fresh deployments without replacing existing
operator files.

## Triage

The operator starts diagnosis from **Start diagnosis** and inspects stored completed reports on the separate **Results** subpage. These pages are not background repair automation.

Triage is CE's **manual diagnosis** tool. Select the affected configured
target, supported diagnosis type/component and its service where applicable. A missing target or check prevents that check; it is not a successful diagnosis. Start a diagnosis explicitly.
The result shows observations/evidence and its own completion status,
including unavailable/unknown if it could not establish the fact.
Diagnosis is not automatic repair; the operator interprets the evidence
and chooses any subsequent action.

The Start diagnosis page shows the latest result initiated there, when available. Open a stored completed report from the Triage Results view, newest first.
Check the unique result ID, target, completion time, status and check
details. A failure to archive is different from a failed diagnosis; a
completed diagnosis may detect an actual issue. Example: inspect a
suspected DNS problem with the supported bounded DNS chain, compare each
observed layer, then decide separately whether to modify a service.
A completed diagnosis records a result and can emit a matching
outgoing `triage.completed` event. See
[manual Triage diagnosis](TRIAGE.md).

## Tune

The three separate subpages are **Host packages**, **Docker containers**,
and **Thelyn updates**. Passive package candidate checking uses a six-hour
interval; that is not automatic installation. User-initiated checks perform
only their documented discovery.

Tune checks recognized software updates and lets the operator explicitly
select a supported update. Community Edition does not schedule automatic changes or maintenance workflows.

### Host packages

Select a connected supported Linux agent, view its reported package
candidate/cache state. **Check now** requests package metadata refresh/check; it must not install any package. The **Install updates** action is reserved for verified candidates if supported and shown only after a check. Cache discovery
does not itself establish that upstream metadata is fresh. Compare
installed and candidate values; unavailable/unsupported/stale is not
"all up to date." Select the exact candidate(s), or all verified connected fresh cached
candidates, submit manually and
inspect the asynchronous job's final per-package result. A job that is
accepted, waiting or unknown is not a successful install. Example:
check an isolated Debian target, select one known package candidate
and inspect actual version readback after completion.
See [native package jobs](TUNE-PACKAGE-CHECK.md).

### Docker containers

Choose a configured supported Docker/Compose target. Check actual
recognized image candidates and current image evidence. A changed
manifest digest is not automatically an applied update. For a supported
Compose service, select the exact service/image candidate and apply
deliberately. The existing narrow image-only apply must preserve
unrelated services and mounts. Check the result receipt and actual
running image, particularly if pull/recreation failed or is unconfirmed.
No automatic updates. See [Tune Docker](TUNE-DOCKER-CHECK.md).

### Thelyn updates

Use this separate module view to compare Thelyn/Core and Host Agent software versions and to apply exact offered updates manually. Do not mix host packages or application Docker image updates with Thelyn's own version. Check each update outcome and reconnected version, or an explicit unavailable/unknown state. Agent identity and actual target remain visible. A committed Core update
may also refresh the configured normal History and webhook-out companion
workers using the matching package image. The recorded result distinguishes
the verified running Core from each companion worker; an unconfirmed worker
does not make the Core unhealthy or introduce a rollback rule. Review the
whole result before claiming the deployment update completed. For native
Agent updates, a rollback is confirmed only by the actual previous binary
identity and authenticated old-version reconnect; a timeout, unavailable
receipt, or failed restore is not a successful rollback.

## Turnback

Turnback is optional recovery infrastructure. Its independent recovery
host is useful even when Thelyn itself is down. It is not a promise that
a failed Docker host can recover itself with a container hosted on that
same failed machine.

Review configuration, selected backup destination, last delivery
verification and backup status. Use the existing optional protected
backup/recovery workflow. Preserve the recovery credential/passphrase
separately if your deployment uses encryption; never store it in
unprotected logs. Check results rather than guessing that a file listing
is a valid backup. Recovery supplies verification and staged restoration
to a fresh destination; a verified staged restore is not proof that
production services restarted or every external database/VM was recovered.

The independent watchdog/recovery UI requires its separately provisioned
host and operator-configured routes. Recovery can continue without an
AI provider. Start with the [recovery guide](PACKAGE-RECOVERY.md) to
choose between image rollback, encrypted state backup and a complete
service recovery. For the independent Turnback receiver and verified
staged restoration, see [Turnback recovery](../recovery/README.md).
Final integrated Turnback UI fields and build-specific scope require
entrypoint validation.

## History and Trace

Browser timestamps are rendered in the browser's local time to whole seconds; canonical stored UTC values remain unchanged. Human-facing messages and results should follow the selected English/German locale. Retain the distinction between an observed outcome and a missing/unavailable source.

History is the retained projection of actual operation/diagnosis/
monitoring evidence. The initial view shows all retained event types,
newest first. Use the available filters (target, component,
result/actor or time where supported) to locate a record; open detail
to inspect the observed event and related identifiers. An empty History
may be normal on a fresh instance; an existing audit event with no
History projection is a different issue. Do not treat a request or
approval record as an executed job.

**Trace** links related stored evidence or observations for a selected
record; open the exact trace/detail or measurement link, then check
source timestamps and what was actually observed. Compare records from
the same incident; not every record has a trace or retained
measurements. Triage completed results and retained measurements use
their own stable identifiers. See [History](HISTORY.md) and
[monitoring](MONITORING.md). The named-AI display label and History ingestion were tested via fresh
operator setup, named HTTP MCP read, persisted History and worker restart
without duplicates. The standard same-project overlay
`packaging/compose.history.yaml` uses shared commander-state paths
`/var/lib/commander/audit.jsonl` and `history.sqlite`. Existing custom
`COMMANDER_HISTORY_DB` and `COMMANDER_HISTORY_AUDIT_FILE` must point to the
same shared evidence; never add a second collector for the same normal
History stream. The full signed release fixture remains separate.

## Webhooks

Connections → Webhooks leads to incoming and outgoing management.
Fresh standard installations initialize empty maps, not an active route
or receiver. They use shared `/var/lib/commander/webhooks` state; existing
explicit configured paths remain unchanged. The separate `webhook-out`
worker delivers from the normal outbox; do not start a duplicate worker.
Create a destination without sending an event. Use **Send test** to validate
its configured receiver and inspect the persisted delivery result.

### Incoming routes

Configure a supported incoming event route/integration, using the
actual route name, producer type and existing protected token/secret
configuration if applicable. Give the producer the generated local receiving URL or the optional configured public receive URL, with its path and required authentication. Copy controls do not establish remote reachability. If public address is absent, use only a reachable local network route; do not make a public route mandatory. Supply required authentication, with only the intended access. Test with the
appropriate producer or a labeled synthetic event before enabling
production use. Check actual received event/processing status; a
received notification is not proof of an automatic repair.

CE receives and records supported events. It does not automatically
launch diagnoses just because Kuma or another monitor sent an incident.
See [incoming webhooks](WEBHOOKS.md).

### Outgoing destinations

Configure the destination name, URL, selected event types, optional
headers/protected credential reference and payload template supported by
the actual page. The displayed receiver authority omits stored credential-bearing URL path
and query values; enter a new URL only to replace it. Leave secrets private;
update only the intended destination. Enable/disable controls future deliveries; it does not
perform the underlying infrastructure action. Use the Test action for
a marked synthetic event and open the delivery status/history to see
attempt and actual HTTP outcome. Delivery is not simultaneous with the
user action; a pending retry is not a second infrastructure operation.

CE retains seven days of delivery attempts. The worker's retries,
filters, deduplication, 29 event types and exact schemas are described in
the [outgoing webhook guide](OUTGOING-WEBHOOKS.md). All 29 have corresponding
candidate execution sources and tests: not every producer runs in every
deployment. The independent watchdog reports only its actually scoped
endpoint and observed recovery, Audit/History only their confirmed
component evidence, and optional integrity observation only the existing
signed package baseline it checks. A failed signature observation is not
proof that an unrelated update was blocked. Agent rollback outcome depends
on the native restore receipt and verified old-version reconnect.
Independent outage/recovery delivery requires an independent observer
and worker, not a failed main MCP. The independent Turnback host must
actually be configured.

## Settings and system administration

Settings groups Language, Users, Operations and System in one view.

- **Language/Appearance:** choose the display language and Light/Dark
  appearance. This does not change policy or underlying machine settings.
- **Operator account/session:** inspect currently authenticated operator,
  update the available account/session settings, and sign out. No second
  operator login is required for ordinary native administration.
- **Operations:** open Audit Log and History; History uses newest-first
  events and the available filters, while Audit records the attributable
  underlying operations. A History projection is not a substitute for
  checking an operation's confirmed result.
- **Notifications:** Web Push is a browser-level opt-in for supported
  notifications (including applicable approval notices). Enable from the
  existing page and accept the browser permission; use the test/status
  when available. It needs a secure context and supported browser.
  Installing a PWA alone is not consent to notifications.
  See [Web/PWA](PWA.md).
- **Thelyn release/update:** review the current installed version and
  release comparison. Use the actual offered manual update, if
  supported by your installation, select the exact candidate, then
  verify the result and reported version. Unknown catalogue state does
  not establish there is no update. Do not treat a refresh as an update.
  See [release check](RELEASE-CHECK.md) and [container release](CONTAINER-RELEASE.md).
- **Uninstallation:** this is intentionally a separate destructive
  operation, not a reset or logout. Review the owner-controlled exact
  installation scope, backup/history options and consequences shown by
  the existing uninstall workflow. Do not remove unrelated containers,
  external systems or volumes. See [complete installation removal](CE-UNINSTALL.md).
  The independent uninstall owner/worker completes and records the
  result even after the Web UI stops. A vanished UI is not enough to
  prove completion.

Each optional subpage depends on its existing configuration; the final
release menu must distinguish unavailable capability and empty data.
For an unconfigured feature, follow its linked setup guide rather than
assuming missing permission.
