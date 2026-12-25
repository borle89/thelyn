# Outgoing platform webhook catalogue (CE)

Outgoing platform events are independent of incoming webhook routes and of the
legacy explicit one-shot webhook sender. The event contract is versioned. Actual emitters are identified in the event catalogue below. Agent, approval, update,
Triage, Turnback, and observed platform-component transitions have production
sources. Integrity events are emitted only by an explicitly configured read-only
signed-runtime observer with actual verification evidence (see below). No
selectable entry alone proves a source is configured or a notification was sent.

## Destination configuration and delivery

Use the existing protected JSON file designated by
`HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG`; each key is its own destination name.
For durable automatic events and test sends, also set
`HOMELAB_COMMANDER_WEBHOOK_OUTPUT_STATE` to an absolute, writable SQLite file in
an operator-owned state directory. New files are created with mode 0600.
Use the same file and destination configuration for the event-producing
gateway, the Thelyn instance exposing the outgoing operations, and a
separate worker running `commander-webhook-out` (or
`python -m homelab_commander.platform_webhooks`). Starting or configuring
that worker is an explicit deployment step; nothing is sent by merely
installing Thelyn. `--once` drains currently due events and exits.
The optional worker can continue delivery when another component is down;
the independent Turnback watchdog and worker can report the configured
endpoint outage independently of Thelyn if provisioned on a separate host. Configure destinations explicitly.

Example (fictional endpoints, no credentials):

```json
{
  "destinations": {
    "operations": {
      "url": "https://receiver.example.invalid/thelyn",
      "enabled": true,
      "headers": {"X-Application": "thelyn"},
      "credential_ref": "operations-webhook",
      "events": ["agent.paired", "agent.unreachable", "agent.reachable"]
    },
    "updates": {
      "url": "https://receiver.example.invalid/updates",
      "enabled": true,
      "events": ["agent.update_available"],
      "payload": {
        "id": {"$field": "event_id"},
        "topic": {"$field": "event_type"},
        "agent": {"$field": "data.agent_id"},
        "version": {"$field": "data.candidate_version"}
      }
    }
  }
}
```

- Existing `url`/optional `credential_ref` configurations remain compatible
  with the legacy one-shot sender. Automatic events require explicit
  `events` selection; omitted selections mean no automatic notifications.
  `enabled` defaults to true. A disabled destination is not dispatched for a
  normal event, but can receive an explicit marked test.
- Optional custom headers are configured per destination; the reserved
  `X-Thelyn-Event-ID` header always carries the actual stable event ID.
  The optional credential reference supplies the bearer Authorization header;
  alternatively configure Authorization explicitly, not both. Header values
  and credentials do not enter event payloads, delivery result or history.
- The default JSON envelope carries schema version, stable event ID, event
  type, UTC occurrence timestamp and a typed data object. An optional
  `payload` is a JSON object of literal values and exact field references
  `{"$field": "data.field_name"}` (or an envelope field). Missing optional
  fields become null; a reference outside a particular event's documented
  fields is a permanent configuration error. No expression or script is
  executed. For a test event, the standard recognizable envelope is used;
  testing checks connection/delivery and headers, not custom event rendering.
- Each matching destination receives its own durable delivery record and an
  HTTP POST. No redirects are followed. HTTP 2xx is delivered, 408/425/429,
  5xx and unconfirmed network failures are transient; other HTTP failures
  and invalid/changed destination configuration are permanent. If the
  configured destination changes before a retry, an old event is not sent
  to a new address or with a different template/header configuration.
- On a transient failure retry after 30 seconds, then 2 minutes, then
  10 minutes after the respective failure. The initial attempt plus three
  retries is the maximum. All attempts have the same event ID and payload
  by default; receivers should deduplicate by that ID (also sent in the
  reserved header). A worker interrupted before recording its result is
  treated as an uncertain delivery, not proof that the receiver never
  received it. A retry never repeats the underlying platform operation.
- CE delivery history is retained for seven days, covering timestamp, type,
  event ID, destination, delivery status, attempt, HTTP status or concise
  error. Result and status are not the platform event's outcome. Durable
  deduplication retains only transition/candidate fingerprints and event
  IDs after the history has expired. This retention applies to delivery receipts, not unified History.

## Triage completion source

When both the outgoing worker and the existing Triage result archive
(`HOMELAB_COMMANDER_TRIAGE_STATE`, from the completed results implementation)
are configured, the outgoing worker checks the **stored result summaries**
via the ordinary authorized `diagnosis.history` read operation every thirty
seconds. It never runs a diagnosis. At first source activation, it records a
durable time boundary so it will not replay old results that predate this
integration. After activation it catches up persisted completed results after
worker interruption; the existing outbox uses the stable result UUID as the
deduplication key. It rescans newest-first pages until the activation
boundary; overlapping pages and restarts do not create duplicate events.
Large archives may need a future stable cursor optimization. Source failures
are logged without result contents and do not prevent queued deliveries of
other event types. `--once` returns failure if the configured Triage source
cannot be read.

The payload uses the stored report UUID as `diagnosis_ref`, original
completion time, target and actual component, and outcome (`failing`
maps to `issue_detected`, other statuses unchanged). The separate stable
outbox event ID identifies retries for that same event. The UI reference is
the completed report's existing Triage route. No raw report, actor, secrets,
or repair action is sent. A diagnosis outcome alone does not prove that
intervention is required; `action_required` is optional and is omitted
when unknown (or null for custom field references). Explicitly established
true and false values remain supported. The current CE manual results do not
make such a decision.

This adapter requires the Triage result API and web-readable archived
summaries from the corresponding Triage stack. It does not impose any
diagnostic report retention or change outgoing seven-day delivery history.

## Approval lifecycle source

Configure `HOMELAB_COMMANDER_APPROVAL_TRANSITION_DB` in the
outgoing worker with the absolute path to the **existing** semantic policy
runtime's `approvals.sqlite3` (shared existing queue directory). It uses
a read-only SQLite connection and selects only the additive
`semantic_transitions` evidence ledger, not the private request table.
There is no second approval queue, no approval creation or decision, no
execution callback, no additional grant. The existing queue commits
requested/granted/denied/expired evidence together with the actual
transition, so a quickly consumed approval is still reported. Existing
mutable queue state is never reinterpreted as a past transition.

The worker scans new ledger sequence numbers every five seconds. Its
first activation establishes a durable sequence boundary without old
replay; later restarts catch up actual transitions. Cursor and enqueue
commit in one outbox transaction. Stable request ID + transition kind
deduplicate overlapping collectors. A replaced or rolled-back source
file establishes a new boundary without replay and logs the replacement;
unavailable configured evidence is logged without private data and does
not stop unrelated queued deliveries. The event includes request ID,
actual transition timestamp, the original expiry deadline, operation ID
when known, and the pending approval UI anchor for a newly requested
approval. Actor, target, private arguments, digests and approval tokens
are not read or sent. The event is not itself an authorization to act.
Expired is emitted when the existing semantic queue commits expiry on
ordinary access, not inferred from the scheduled deadline; an idle
queue can therefore delay the event. Approval pause start/end uses the additive `policy_pause_evidence` ledger
in the existing `policy.sqlite3`. Set `HOMELAB_COMMANDER_POLICY_PAUSE_DB`
to its absolute path on the outgoing worker (or share the existing
`HOMELAB_COMMANDER_POLICY_STATE_DIR`). The start and deliberate stop are
committed with policy changes. Natural expiry is the authoritative stored
deadline; a separately enabled read-only worker reports it at or after
that deadline without changing policy. The first collection skips prior
pauses; restarts and overlapping scans deduplicate the same pause ID.
Only the pause ID and relevant timestamp are sent. No access is granted
by an event.

## Current operator entry points

The authenticated operator can open **Webhooks → Outgoing destinations**
(`/operator/webhooks/outgoing`) when both outgoing configuration and state
are configured. No separate login or API credential is required. Initialize
the existing protected configuration file with `{"destinations": {}}` and
mode 0600; make the containing directory writable by the web UI process
and share the directory with the worker and gateway. Mount the directory
rather than the file itself so atomic replacements are visible to readers.
Existing URL, header values and custom payload literals are not reflected
in edit forms; blank input preserves each existing value, and explicit
checkboxes reset custom headers or payloads. A protected credential
reference, if preconfigured, is preserved. Changes affect future queued
events, and the worker rejects stale queued configuration changes as before.
The test button queues an explicit standard synthetic event; it does not
send immediately from the web request or activate any real event source.
Delivery status and seven-day attempt history omit sensitive request and
response content. Reserved event entries can be selected but are marked
as not emitted yet. The independent worker still must be configured and
running for actual deliveries.


No additional generic MCP tools are introduced. With the outgoing config
and state enabled, use `operation_discover` with module `webhook-out`.

- `operation_query`, operation `webhook-out.event_catalogue`, parameters
  `{}`: all contracted event entries, fields, trigger, edition, example
  and whether a source is wired.
- `operation_execute`, operation `webhook-out.test_send`, parameters
  `{"destination":"operations"}`: queues a marked test and returns its
  event ID. The worker performs the send. The existing approval/permission
  flow applies; this never grants approval through a receiver.
- `operation_query`, operation `webhook-out.delivery_status`, parameters
  `{"destination":"operations"}`: latest queued or completed result, enabled flag and configuration status (valid/invalid/unavailable/removed).
- `operation_query`, operation `webhook-out.delivery_history`, parameters
  `{}` or `{"destination":"operations","limit":100,"offset":0}`: redacted
  seven-day history, including retained records for removed destinations,
  with `next_offset` for subsequent pages.
- The old `webhook-out.send` remains a deliberate single POST without
  automatic retry or template substitution. It is not a platform event.

All catalogue types now have an actual source; optional components and
compatible native versions determine which are available in an installation.
An update-available event for Host
Agents is already wired and is the single canonical event for that case;
there is no duplicate update-group copy. The gateway records terminal Agent update outcomes from actual evidence.
For the receipt-capable path the existing verified replacement-session
confirmation is necessary but not terminal; the native updater records the
exact job only after its local commit or observed rollback result. Legacy
Agent/updater combinations retain the previous confirmation behavior, without
claiming post-switch rollback from a timeout. A missing receipt, wrong
identity, interrupted connection or gateway restart remains unconfirmed until
matching evidence is available. Thelyn update outcomes now come from separate redacted package-worker receipts, including confirmed rollback and rollback failure. The candidate and known previous image are identified by immutable digest (unknown when unavailable, not guessed version). Configure the same shared self-update queue on the webhook worker. No registry URLs or credentials are included; receipts are read-only to the worker and outbox deduplication prevents replay.
Tune package availability is emitted from the current successful local-cache candidate report for a connected agent; this is not a guarantee of upstream metadata freshness. Each package/candidate version is deduplicated. Accepted native apply jobs are tracked across gateway restart and polled for authoritative terminal package readback. Confirmed per-package success and not-applied failures publish independently; unknown results are not mislabeled, metadata-only refreshes and no-change jobs do not emit update outcomes. CE does not claim rollback. Exact image-only Compose applies publish success only after confirmed recreation with preserved mounts/unrelated services, and failure only when pull failed before any recreation. Already-running and unconfirmed results do not publish false outcomes. The registry digest (not repository URL) is included. Docker availability is also emitted for exact single-platform old/new manifest digest comparisons with verified matching installed OS/architecture/variant. Ambiguous index or missing platform evidence stays unconfirmed instead of generating an update notice. A same-version replacement alone does not establish a rollback. Thelyn availability uses the same fresh
hourly release selection and installed version as the existing catalog;
unknown installed versions, stale catalogs and non-newer candidates
do not emit. The same candidate is deduplicated across manual and hourly
checks. There is no separate release checker. Agent reachability observes the
authenticated session being absent, not a synthetic application-health check.
It starts a 30-second observed grace period, suppresses earlier transient
disconnects, emits recovery only for a prior recorded outage event and does
not infer unobserved downtime across gateway restarts. The catalog is checked
on existing release refreshes and newly connected agents.

## Version 1 event entries

Every entry below is individually selectable except the explicit test.
Field sets describe the `data` object; the same typed envelope is used
throughout. The event type itself expresses the status transition; update
and Turnback data also carry the corresponding outcome value. No entry
permits passwords, recovery passphrases, authorization tokens, raw logs or
file contents.

## Independent Turnback lifecycle notifications

The backup scheduler, independent watchdog and staged Recovery Web UI write
only redacted per-transition receipts into an existing directory selected by
`HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS`. No source archive, private key,
passphrase, receiver URL or file contents is included. A verified delivery
receipt confirms a backup; a failed/uncertain delivery is reported as failure
to confirm, not proof the remote copy is absent. Repeated daily failures are
deduplicated. The independent watchdog records an incident after its existing
three failed checks and emits activation only when the configured UI start
command succeeds. Three consecutive actual failed configured HTTP checks also create
one platform incident, independent of successful Recovery UI activation. Its scope is
only `commander.endpoint`, not proof of a universal platform outage. A later actual
matching HTTP status resolves that same incident. Durable pending transition evidence
is retried on later ticks if writing a receipt is unavailable; the occurrence time and
incident ID are retained. The independent worker delivers both kinds even if Core is
unreachable. Staged restore success means verified files extracted to a
new directory, NOT that the Thelyn deployment has been restarted. A verify-only
action is not a restore event.

On the independent recovery host, use `recovery/compose.webhooks.yaml`
alongside `recovery/compose.example.yaml`, with the same existing operator-owned
receipt directory accessible to the watchdog, Recovery UI, and separate
notification worker. Copy a verified core image containing the outgoing
worker there in advance. The worker runs `commander-webhook-out` with its own
persistent outbox and protected destination configuration; it runs even when
Thelyn is unreachable. The watchdog uses its existing one-minute timer,
with the receipt directory set in that timer's environment. Keep
`watchdog.py` and `turnback_events.py` together. The Recovery UI reads the
existing watchdog state if supplied at `HOMELAB_COMMANDER_TURNBACK_WATCHDOG_STATE`,
otherwise a manual recovery has its own identifier. Configure credential
references through the existing protected credentials config if the selected
destinations require them. Use the same retry, event filters, and 7-day CE
delivery history; the source receipt collector is read-only and deduplicated.

On the backup sender, use `packaging/web-ui/compose.turnback-webhooks.yaml`
alongside the existing Turnback overlay. Configure the separate outgoing
worker with the same receipt directory read-only and the environment variable
above. The worker is independent of the MCP process; it cannot report a backup
attempt that did not occur because the entire backup sender was offline.
None of these optional deployment settings changes an existing live instance
automatically.

### `agent.paired`

- **Group:** agent
- **Trigger:** A newly enrolled agent is recorded; existing agents are not replayed on initial enablement.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** gateway
- **Required data:** `agent_id` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "agent.paired",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "agent_id": "example-agent-id"
  }
}
```

### `agent.unreachable`

- **Group:** agent
- **Trigger:** No authenticated gateway session for 30 continuous seconds; once per incident.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** gateway
- **Required data:** `agent_id` (string), `incident_id` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "agent.unreachable",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "agent_id": "example-agent-id",
    "incident_id": "example-incident-id"
  }
}
```

### `agent.reachable`

- **Group:** agent
- **Trigger:** An authenticated session returns after an unreachable event for the same incident.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** gateway
- **Required data:** `agent_id` (string), `incident_id` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "agent.reachable",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "agent_id": "example-agent-id",
    "incident_id": "example-incident-id"
  }
}
```

### `agent.update_available`

- **Group:** agent
- **Trigger:** A real connected-agent version comparison finds a new candidate; once per candidate.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** gateway-overview
- **Required data:** `agent_id` (string), `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "agent.update_available",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "agent_id": "example-agent-id",
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "available"
  }
}
```

### `approval.requested`

- **Group:** approval
- **Trigger:** A new operator approval remains pending.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** approval-worker
- **Required data:** `request_id` (string)
- **Optional data:** `target` (string), `action` (string), `expires_at` (string), `ui_path` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "approval.requested",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "request_id": "example-request-id"
  }
}
```

### `approval.granted`

- **Group:** approval
- **Trigger:** The request is granted, once per transition.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** approval-worker
- **Required data:** `request_id` (string)
- **Optional data:** `target` (string), `action` (string), `expires_at` (string), `ui_path` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "approval.granted",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "request_id": "example-request-id"
  }
}
```

### `approval.denied`

- **Group:** approval
- **Trigger:** The request is denied, once per transition.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** approval-worker
- **Required data:** `request_id` (string)
- **Optional data:** `target` (string), `action` (string), `expires_at` (string), `ui_path` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "approval.denied",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "request_id": "example-request-id"
  }
}
```

### `approval.expired`

- **Group:** approval
- **Trigger:** The request expires, once per transition.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** approval-worker
- **Required data:** `request_id` (string)
- **Optional data:** `target` (string), `action` (string), `expires_at` (string), `ui_path` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "approval.expired",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "request_id": "example-request-id"
  }
}
```

### `approval.pause_started`

- **Group:** approval
- **Trigger:** An explicitly approved pause begins.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** policy-pause-worker
- **Required data:** `pause_id` (string), `ends_at` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "approval.pause_started",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "pause_id": "example-pause-id",
    "ends_at": "2026-01-01T00:00:00Z"
  }
}
```

### `approval.pause_ended`

- **Group:** approval
- **Trigger:** The pause ends; once per pause.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** policy-pause-worker
- **Required data:** `pause_id` (string), `ended_at` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "approval.pause_ended",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "pause_id": "example-pause-id",
    "ended_at": "2026-01-01T00:00:00Z"
  }
}
```

### `update.commander.available`

- **Group:** update
- **Trigger:** A newly available Thelyn release is confirmed; once per candidate.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** release-catalog
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.commander.available",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "available"
  }
}
```

### `update.commander.succeeded`

- **Group:** update
- **Trigger:** The selected Thelyn update is confirmed successful.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** package-update-receipts
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.commander.succeeded",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "succeeded"
  }
}
```

### `update.commander.failed`

- **Group:** update
- **Trigger:** The Thelyn update failed; rollback is not success.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** package-update-receipts
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** `reason` (string), `rollback` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.commander.failed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "failed"
  }
}
```

### `update.agent.succeeded`

- **Group:** update
- **Trigger:** The selected Host Agent update is confirmed successful.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** gateway-update-outcomes
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.agent.succeeded",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "succeeded"
  }
}
```

### `update.agent.failed`

- **Group:** update
- **Trigger:** The Host Agent update failed; report actual rollback outcome if applicable.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** gateway-update-outcomes
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** `reason` (string), `rollback` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.agent.failed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "failed"
  }
}
```

### `update.tune.available`

- **Group:** update
- **Trigger:** A newly available managed workload/package update is confirmed.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** tune-update-candidates
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.tune.available",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "available"
  }
}
```

### `update.tune.succeeded`

- **Group:** update
- **Trigger:** The selected managed update is confirmed successful.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** tune-update-outcomes
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.tune.succeeded",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "succeeded"
  }
}
```

### `update.tune.failed`

- **Group:** update
- **Trigger:** The managed update failed; report actual rollback outcome if applicable.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** tune-update-outcomes
- **Required data:** `component` (string), `target` (string), `old_version` (string), `candidate_version` (string), `outcome` (string)
- **Optional data:** `reason` (string), `rollback` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "update.tune.failed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "component": "example-component",
    "target": "example-target",
    "old_version": "example-old-version",
    "candidate_version": "example-candidate-version",
    "outcome": "failed"
  }
}
```

### `triage.completed`

- **Group:** triage
- **Trigger:** A diagnosis completes; missing evidence is incomplete, not healthy.
- **Edition:** CE manual; **Selectable:** yes
- **Emitter:** triage-worker
- **Required data:** `diagnosis_ref` (string), `target` (string), `component` (string), `outcome` (string)
- **Optional data:** `summary` (string), `ui_path` (string), `action_required` (boolean)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "triage.completed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "diagnosis_ref": "example-diagnosis-ref",
    "target": "example-target",
    "component": "example-component",
    "outcome": "incomplete"
  }
}
```

### `turnback.backup_succeeded`

- **Group:** turnback
- **Trigger:** A backup was verified successful.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** turnback-receipts
- **Required data:** `backup_ref` (string), `outcome` (string)
- **Optional data:** `target` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "turnback.backup_succeeded",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "backup_ref": "example-backup-ref",
    "outcome": "succeeded"
  }
}
```

### `turnback.backup_failed`

- **Group:** turnback
- **Trigger:** A backup failed.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** turnback-receipts
- **Required data:** `backup_ref` (string), `outcome` (string)
- **Optional data:** `target` (string), `reason` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "turnback.backup_failed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "backup_ref": "example-backup-ref",
    "outcome": "failed"
  }
}
```

### `turnback.recovery_activated`

- **Group:** turnback
- **Trigger:** Independent watchdog records successful Recovery UI activation after repeated failed checks; once per incident.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** turnback-receipts
- **Required data:** `incident_id` (string), `recovery_ref` (string), `outcome` (string)
- **Optional data:** `target` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "turnback.recovery_activated",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "incident_id": "example-incident-id",
    "recovery_ref": "example-recovery-ref",
    "outcome": "activated"
  }
}
```

### `turnback.recovery_succeeded`

- **Group:** turnback
- **Trigger:** Recovery was verified successful.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** turnback-receipts
- **Required data:** `incident_id` (string), `recovery_ref` (string), `outcome` (string)
- **Optional data:** `target` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "turnback.recovery_succeeded",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "incident_id": "example-incident-id",
    "recovery_ref": "example-recovery-ref",
    "outcome": "succeeded"
  }
}
```

### `turnback.recovery_failed`

- **Group:** turnback
- **Trigger:** Recovery failed.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** turnback-receipts
- **Required data:** `incident_id` (string), `recovery_ref` (string), `outcome` (string)
- **Optional data:** `target` (string), `reason` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "turnback.recovery_failed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "incident_id": "example-incident-id",
    "recovery_ref": "example-recovery-ref",
    "outcome": "failed"
  }
}
```

## Native Agent terminal update receipts

A capable native Agent and installed one-shot updater support an internal
read-only receipt query for a fixed previously issued job ID. The gateway
uses a probe to detect actual capability before adding optional correlation to
an update. Old Agent/updater versions use the unchanged legacy update frame
and confirmation flow. No additional public MCP operation is introduced.
The root updater's legacy request file format is unchanged; a separate
bounded local job reference is bound to the exact candidate version/digest.

A receipt-capable successful update is reported only when the root updater's
existing transaction completed and its actual executing candidate bytes and
authenticated session version are subsequently verified. A failed-after-switch
update produces a native rollback receipt only after an observed prior binary
restore and service restart; receipt query verifies the currently running old
binary digest and gateway checks its previously recorded exact old version and
platform. A restart failure while the preserved source remains defers the
terminal observation to the independent existing supervisor recovery attempt.
That attempt can confirm restore or report rollback failure. Only an observed
switch and matching old binary can produce confirmed rollback. A known failure
before any switch is distinguished. No timeout or reappearing old-version
session is used as proof. In particular:

- `update.agent.succeeded`: confirmed terminal install on receipt-capable
  combinations; verified replacement confirmation on compatible legacy agents.
- `update.agent.failed` with `rollback: confirmed`: matching native restore,
  restart, prior running digest and authenticated prior version/platform.
- `update.agent.failed` with `rollback: failed`: actual failed native restore/
  restart outcome, not proof the old service was restored.
- `update.agent.failed` with `rollback: not_needed`: known before-switch failure.
- Unknown/missing receipts remain unconfirmed; they do not produce a terminal
  event. If the restored Agent cannot connect, its result is not yet remotely
  observable. Previously emitted terminal evidence is not rewritten as a later
  manual recovery's result.

Expected receipt/candidate/old-version identity is persisted by the gateway
before dispatch. It reads only those pending jobs after a gateway restart,
never resends an update, and records the terminal evidence once per original
job. The existing outgoing worker consumes committed evidence and deduplicates
by job. This is additive for updated native Agent **and** updater installations;
legacy updaters may not have this feature. No credential, artifact URL or raw
binary content is sent in the event.

## Observed platform-component incidents

The independent watchdog records `commander.endpoint` after three consecutive
failed configured HTTP checks. A successful response matching the configured
expected status resolves that same incident; it does not prove that the entire
MCP, a particular tool or the underlying machines are healthy. Activation of
the Recovery UI is a separate Turnback event and requires its actual start
command to succeed. Its independent receipts preserve an incident ID and
observation time; pending receipt writes retry on subsequent watchdog ticks.

Two material in-process sources share the configured outgoing outbox:
`audit` for the actual Audit sink's write failure, resolved only when a
subsequent write to the same configured source succeeds; `history` for
a failed History worker storage/collection cycle or initialization failure,
resolved only after the actual worker completes a successful collection
cycle. An unconfigured optional source is not an incident. These observations
do not assert infrastructure-wide failure or that all prior missing evidence
was recovered. Sources are identified internally by a fingerprint; outgoing
payloads contain the fixed component name, incident ID, severity and static
summary, no raw error string, path, client, token or record contents.

Each component/source has one durable active incident in the outbox; repeated
failures do not issue another notification. Confirmation resolves that same
incident atomically. Further failures after resolution begin a new incident.
The existing outgoing worker delivers the events with its normal filters,
retry and history. Component emission is best-effort if its outbox cannot
be written; it does not change policy admission, delay the underlying action
for HTTP delivery or claim an unrecorded failure/resolution. No additional
access control or independent polling is introduced for these components.
To emit them, the existing outgoing configuration and state paths must be
available to the Core and History worker. No live destination is configured
by this feature.

### `platform.incident`

- **Group:** incident
- **Trigger:** Observed failure of a monitored platform component; once per component incident.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** turnback-watchdog+component-evidence
- **Required data:** `incident_id` (string), `scope` (string), `severity` (string)
- **Optional data:** `code` (string), `summary` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "platform.incident",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "incident_id": "example-incident-id",
    "scope": "example-scope",
    "severity": "warning"
  }
}
```

### `platform.resolved`

- **Group:** incident
- **Trigger:** A subsequent successful observation resolves its existing component incident.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** turnback-watchdog+component-evidence
- **Required data:** `incident_id` (string), `scope` (string), `severity` (string)
- **Optional data:** `code` (string), `summary` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "platform.resolved",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "incident_id": "example-incident-id",
    "scope": "example-scope",
    "severity": "warning"
  }
}
```

## Optional signed runtime observer

The optional observer compares immutable installed Python package files with
the `runtime_files` inventory in an Ed25519-signed artifact marker. Existing
signed markers without that inventory remain valid markers; they provide no
runtime-file baseline. Use this feature with an exact deployment whose trusted
release source supplies both the inventory and the signed marker. Public
release support for this inventory must be independently verified before
advertising equivalent runtime monitoring for those releases.

To enable actual observations in the existing outgoing worker, provide these
optional feature-specific values on that worker. The files are the
operator-selected **existing trusted** release marker and public key for the
exact deployed candidate, accessible through its existing configuration;
no private key is needed. The observer never generates a key:

- `HOMELAB_COMMANDER_INTEGRITY_MANIFEST`: path to the exact signed candidate
  marker.
- `HOMELAB_COMMANDER_INTEGRITY_PUBLIC_KEY`: path to the already trusted
  release public key (PEM), not a key taken from the marker itself.
- `HOMELAB_COMMANDER_INTEGRITY_SOURCE_SHA`: expected exact candidate source
  SHA, from the operator's selected release. Version must match the installed
  package. If the artifact identity is missing or does not match, no runtime
  comparison is made.
- `HOMELAB_COMMANDER_INTEGRITY_INSTANCE`: optional stable worker instance
  label to distinguish multiple workers sharing an outbox; the ordinary
  single-worker default is `outgoing-worker`. Only its fingerprint is
  stored internally.

Without the manifest setting the observer is disabled. The existing worker
checks only its **own actually executing package's Python source files** at
startup and hourly, using the existing OpenSSL Ed25519 verification format,
matching trusted key fingerprint, signed source and installed version.
The verified inventory contains bounded relative package names, not arbitrary
host files; the observer reads those listed regular files and compares actual
SHA256 bytes with the signed expected values. This checks that same immutable
package copy. It does **not** attest another container's writable layer,
the Python interpreter, any arbitrary shared library, mutable configuration
or a remote host. No extra mounts, access rights, or privileged operations
are created, and no unsigned or mismatched release becomes a baseline.

A genuine cryptographic failure, missing verification evidence, wrong trusted
key or mismatched artifact identity yields `integrity.signature_failed` with
a fixed reason that distinguishes the actual observation. It is not proof that
a different process's update was blocked: this observer does not perform
activation or control updates. Repeated identical signature failure reasons
are deduplicated until verification succeeds or the observed reason changes.
A signed legacy marker without runtime inventory is unavailable, not labeled
a signature failure.

A mismatch or unreadable/missing listed file yields
`integrity.runtime_changed` with an incident ID, safe relative package path
and scope/category identifying the outgoing worker's observation.
Repeated checks of the same monitored instance, signed baseline and path
reuse that incident. Only a later **positive digest match against the same
verified baseline**, not a failed signer or a different signed release,
emits `integrity.resolved` for that same incident. An unrelated valid
release therefore never falsely resolves an earlier discrepancy.
Signature observations never include a runtime incident ID and cannot
resolve unrelated file incidents. No host paths, raw bytes, secrets or
signatures are sent. The existing durable outbox and HTTP worker deliver
these events with ordinary filtering/retry. The worker's explicit `--once`
test returns unavailable status if configured verification is unavailable;
a reported discrepancy is an observed finding, not a startup gate or fix.

### `integrity.signature_failed`

- **Group:** integrity
- **Trigger:** Configured signed runtime marker verification failed or unavailable; observation only.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** signed-runtime-observer
- **Required data:** `artifact` (string), `reason` (string)
- **Optional data:** `release` (string), `code` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "integrity.signature_failed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "artifact": "example-artifact",
    "reason": "example-reason"
  }
}
```

### `integrity.runtime_changed`

- **Group:** integrity
- **Trigger:** Immutable runtime file changed or its integrity check failed; once per incident.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** signed-runtime-observer
- **Required data:** `incident_id` (string), `path` (string), `category` (string)
- **Optional data:** `code` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "integrity.runtime_changed",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "incident_id": "example-incident-id",
    "path": "example-path",
    "category": "example-category"
  }
}
```

### `integrity.resolved`

- **Group:** integrity
- **Trigger:** Verification confirms integrity restored for an existing incident.
- **Edition:** CE; **Selectable:** yes
- **Emitter:** signed-runtime-observer
- **Required data:** `incident_id` (string), `category` (string)
- **Optional data:** `code` (string)

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "integrity.resolved",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "incident_id": "example-incident-id",
    "category": "example-category"
  }
}
```

### `webhook.test`

- **Group:** delivery
- **Trigger:** An operator explicitly queues a marked destination test.
- **Edition:** CE; **Selectable:** no (explicit test only)
- **Emitter:** test
- **Required data:** `destination` (string)
- **Optional data:** none

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "webhook.test",
  "occurred_at": "2026-01-01T00:00:00Z",
  "data": {
    "destination": "example-destination"
  }
}
```
