# Inbound monitoring and external event templates (CE)

Use one named ingress route per sender instance. The existing authenticated webhook
inbox records receipts; template projection is read-only. No receipt is a command,
an instruction to deploy/install, proof of a functioning backup restore, or an
automatic diagnosis.

## Operator configuration and History

With the existing protected incoming webhook configuration enabled, open
**Webhooks → Incoming routes** in the authenticated web UI. The route editor
uses the existing route name, provider template, optional bearer/HMAC
credential reference, delivery and signature header names, maximum body size,
and optional static generic JSON mapping. Do not enter actual secret values;
the receiver resolves its preconfigured credential reference. Existing
references are not reflected in the page; blank input preserves the reference
when authentication is selected. Each typed route links to
`/operator/history?route=<route>` (the unified History implementation is a
separate dependency). Legacy routes link to the same History page with an
explicit format. No raw incoming payload or request headers are shown.

Initialize the protected JSON configuration with the existing absolute inbox
path and an empty `routes` object if no routes exist. The web service needs
write access to the config directory; share that directory (not a single-file
bind mount) with the receiver and reader so atomic file replacements are
visible. The standalone and embedded receivers reload complete route settings
on each request; the deployment itself and the inbox path still require their
normal startup configuration. The embedded receiver still exposes only
authenticated routes. Invalid candidate edits are rejected before replacing
the existing file; route changes do not execute commands or change the
sender. Old raw receipts remain stored after route deletion; the existing
projection uses the currently configured template, so use a separate route
name when changing providers to avoid reinterpreting prior history.

## Selecting a template

Existing routes and calls remain compatible. Use `operation_query` with
`monitoring.events` or `monitoring.incidents`, a `route`, and an explicit
`source_format`. An operator can also pin the template in the existing webhook
configuration (see [WEBHOOKS.md](WEBHOOKS.md)):

```json
{
  "inbox": "/var/lib/commander/webhooks/inbox.sqlite",
  "routes": {
    "prometheus": {
      "auth": {"kind": "bearer", "credential_ref": "alertmanager-webhook"},
      "monitoring": {"source_format": "alertmanager"}
    },
    "github-ci": {
      "auth": {"kind": "hmac-sha256", "credential_ref": "github-webhook",
               "signature_header": "X-Hub-Signature-256"},
      "delivery_header": "X-GitHub-Delivery",
      "monitoring": {"source_format": "github"}
    }
  }
}
```

With a pinned template, `source_format` can be omitted from queries; an explicit
different format is rejected so the route is not silently reinterpreted. Routes
without a pinned template still require an explicit format. Receipt authentication,
size limits and delivery-ID deduplication are unchanged.

Every projected event includes the existing `check_id`, `name`, `state`,
`received_at`, `starts_at`, `ends_at` and `reason`, plus `source`, `family`,
`target`, `observed_at`, `observed_at_basis`, `severity`, `event_identity`,
`reference` and a bounded message where available. Unknown values remain null.
Untrusted free-form data is not rendered as commands or links; raw body, headers,
credentials, annotations, repository descriptions, and provider metadata are not
returned. Source timestamps require an explicit timezone; otherwise receipt time
is used and marked as such. Stable event identity is scoped by route/source and
is distinct from the receipt ID.

### Uptime Kuma and Grafana (existing)

Kuma monitor ID and heartbeat status 0/1 represent down/up. Known diagnostic
reasons are categorized. A heartbeat timestamp without timezone is not guessed.

```json
{"monitor":{"id":34,"name":"Secondary DNS"},"heartbeat":{"status":0,"msg":"timeout"}}
```

Grafana uses individual alert status, organization and fingerprint. An alert
firing/resolved is not necessarily a service outage or recovery:

```json
{"orgId":2,"alerts":[{"status":"firing","fingerprint":"cpu-a","labels":{"alertname":"High CPU","instance":"server-a","severity":"warning"},"startsAt":"2026-01-02T10:00:00Z"}]}
```

### Prometheus Alertmanager

Use the [webhook receiver](https://prometheus.io/docs/alerting/latest/configuration/)
with resolved notifications enabled if recovery events are desired. Example body
with two individual states (group-level status is not applied to each alert):

```json
{"status":"firing","truncatedAlerts":0,"alerts":[
  {"fingerprint":"abcd","status":"resolved","labels":{"alertname":"Disk pressure","instance":"server-a","severity":"warning"},"startsAt":"2026-01-02T10:00:00Z","endsAt":"2026-01-02T10:05:00Z"},
  {"fingerprint":"ef01","status":"firing","labels":{"alertname":"High CPU","instance":"server-b"},"startsAt":"2026-01-02T10:04:00Z"}
]}
```

Each fingerprint is separate. Original start time distinguishes repeat alert
incidents. Invalid individual alerts and receiver-declared truncation are counted.
Only alert states are projected, never inferred up/down.

### Zabbix

Zabbix media types have configurable parameters; there is no universal payload.
Create a [custom webhook media type](https://www.zabbix.com/documentation/7.4/en/manual/config/notifications/media/webhook)
for trigger problem/recovery operations matching this example:

```json
{"event_id":"501","event_source":"0","event_value":"1","host":"server-a","name":"Disk pressure","severity":"3"}
```

Set media parameters `event_id` = `{EVENT.ID}` (original problem ID in both
problem/recovery notifications), `event_source` = `{EVENT.SOURCE}`,
`event_value` = `{EVENT.VALUE}`, `host` = `{HOST.HOST}`, `name` = `{EVENT.NAME}`,
`severity` = `{EVENT.NSEVERITY}`. Also set `recovery_id` = `{EVENT.RECOVERY.ID}`, `recovery_value` = `{EVENT.RECOVERY.VALUE}`,
`event_timestamp` = `{EVENT.TIMESTAMP}`, and `recovery_timestamp` = `{EVENT.RECOVERY.TIMESTAMP}`
([macro reference](https://www.zabbix.com/documentation/7.4/en/manual/appendix/macros/supported_by_location)).
The original problem value may remain 1 in a recovery notification; the example
script explicitly uses the recovery value/ID when present. Send the original
problem ID with value 0 for recovery. Send an optional `observed_at` only if
you can supply ISO 8601 with timezone;
otherwise Thelyn uses receipt time. Zabbix trigger problem/recovery remains
firing/resolved, not down/up. Other event sources are unrecognized.

Example media script (set the URL and bearer-token parameters separately using
the installation's normal Zabbix secret handling):

```javascript
var p = JSON.parse(value);
var request = new HttpRequest();
request.addHeader('Content-Type: application/json');
request.addHeader('Authorization: Bearer ' + p.token);
var body = {event_id:p.event_id,event_source:p.event_source,event_value:p.event_value,
            host:p.host,name:p.name,severity:p.severity};
var recovering = p.recovery_value === '0' && /^\d+$/.test(p.recovery_id) && p.recovery_id !== p.event_id;
if (recovering) { body.event_value = '0'; body.recovery_id = p.recovery_id; }
var timestamp = recovering ? p.recovery_timestamp : p.event_timestamp;
if (/^\d{1,10}$/.test(timestamp)) body.observed_at = new Date(Number(timestamp) * 1000).toISOString();
request.post(p.url, JSON.stringify(body));
if (request.getStatus() !== 200 && request.getStatus() !== 202) throw 'Webhook delivery failed';
return JSON.stringify({tags:{}});
```

### GitHub and Gitea

Use JSON repository webhooks and a route for each provider instance. See
[GitHub event payloads](https://docs.github.com/en/webhooks/webhook-events-and-payloads)
and [Gitea event payloads](https://docs.gitea.com/usage/repository/webhooks/).
Supported events: published non-draft release, completed workflow run/job or
check run with success/failure/timed-out conclusion, and terminal commit status
(success/failure/error). Unpublished/draft/edit/delete, pending, skipped,
cancelled or unknown outcomes are not guessed as failures.

```json
{"action":"published","repository":{"id":17,"full_name":"team/project"},"release":{"id":48,"tag_name":"v1.2.0","draft":false,"published_at":"2026-01-02T10:00:00Z"}}
```

```json
{"action":"completed","repository":{"id":17,"full_name":"team/project"},"workflow_run":{"id":72,"run_attempt":1,"name":"CI","conclusion":"success","updated_at":"2026-01-02T10:01:00Z"}}
```

```json
{"id":11,"repository":{"id":17,"full_name":"team/project"},"sha":"123abc","context":"ci/build","state":"failure","created_at":"2026-01-02T10:02:00Z"}
```

### Backup notifications

For a sender with no predefined backup webhook format, send the following
explicit versioned contract. `status` is completed or failed. The reference
identifies a particular backup; the target identifies its protected resource.
A reported completion is not validation of the backup or of recovery.

```json
{"version":1,"backup_id":"backup-20260102","target":"server-a","status":"completed","observed_at":"2026-01-02T10:03:00Z"}
```

### DIUN (optional)

Configure [DIUN webhook notifications](https://crazymax.dev/diun/notif/webhook/)
to POST JSON to a separate route. Its documented new-image payload includes:

```json
{"hostname":"server-a","status":"new","image":"docker.io/team/app:latest","digest":"sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","platform":"linux/amd64"}
```

The event preserves image, digest, platform, and host. Image creation time is
not notification time. The same host/image/digest/platform has a stable event
identity. This is informational input for Tune inventory/history; Tune remains
independent of DIUN and no image is pulled, installed or considered updated on
receipt.

### Generic JSON, Home Assistant and n8n

The original version-1 JSON contract remains valid:

```json
{"version":1,"check_id":"api","name":"API","state":"down","starts_at":"2026-01-02T10:00:00Z"}
```

Alternatively configure a static nested field and status mapping on a generic
route. No expressions, code, regex execution, or templated commands are evaluated.
The keys check_id and state are required; other supported fields are name, target,
observed_at, starts_at, ends_at, severity, event_identity, reference and message.
Paths refer to nested JSON object keys separated by dots. String, integer and
boolean status values map by their exact string representation (true/false for
booleans). Unknown statuses or missing IDs are unrecognized, not inferred.

```json
{
  "source_format":"generic",
  "mapping":{
    "fields":{"check_id":"event.id","state":"event.status","target":"event.entity","observed_at":"time"},
    "states":{"unavailable":"down","available":"up","notice":"info"}
  }
}
```

The above is the value of the route's `monitoring` property, and accepts a body
such as `{"event":{"id":"entity-1","status":"unavailable","entity":"sensor-a"},"time":"2026-01-02T10:00:00Z"}`.
Home Assistant automations or n8n workflows may send a deliberately constructed
JSON body like this instead of adding a provider-specific integration.

Canonical states are down/up, firing/resolved, release-published,
build-succeeded/build-failed, backup-completed/backup-failed, image-available,
and info. The incident summary considers only health transitions and alerts;
all other families are historical information.

## Querying history

Optional filters: `since`, `until` (timezone-qualified ISO 8601 receipt time),
`check_id`, and event `state`. `limit` counts receipts (maximum 100);
`next_after` is the next-page cursor. The alert projection reads at most 100
alerts per receipt. `unrecognized_receipts`, `unrecognized_items` and
`truncated_alerts` distinguish unknown messages, invalid individual alerts and
omitted alerts. Incident summaries only correlate within the receipt page;
open-at-page-end does not assert live state. Nothing here triggers an automated
diagnosis, repair, deployment, backup validation or update.
