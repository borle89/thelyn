# History (CE)

History is a read-only operator view in Settings. It distinguishes audit and
approval records, observed agent service states and normalized external monitoring
events. The source, kind, target, actor, outcome and ISO-8601 time filters apply
to the combined view. An unknown actor or target is not invented. Raw tool
arguments, webhook bodies and credentials are not returned. An inventory
snapshot does not prove a change and is not converted into historical events.

Opening History shows **All events**, newest first, from every collected
discrete event type. Select an event type, source, target or additional filter,
or use **Reset to all events** to clear the selection. Existing direct
source links and stable pagination remain available. Trace changes and completed
Triage results appear together with audit entries, job events when explicitly
identified by their source, agent observations and incoming normalized events.

The direct-source fallback reads recent audit records plus configured agent
targets and typed webhook routes when available (within their bounded windows);
an explicit configured agent or external webhook route narrows the source view. For legacy untyped routes, specify the
monitoring format (for instance `kuma`, `grafana` or `generic`); typed routes
use the configured template without an extra format. This uses the
existing normalized monitoring operation, not a second provider decoder.
Source availability and bounded results are displayed separately.

The default query window is 90 days; enter an earlier timestamp to inspect older
retained information. This is not a storage expiry rule. No editions limit access
to retained History data. Existing source stores and their limits are unchanged.

The separate outgoing webhook delivery log and retained measurement series
have their own retention policies and are linked from History when configured;
they are not duplicated as discrete events. No measurements are converted
into synthetic event rows. The actual semantic approval ledger contributes
granted, denied and expired decision records when the common policy state is
configured. The existing audit source retains request-side admission records;
the ledger's requested transition is not projected a second time. No raw
queue arguments, actor or target guesses, or synthetic job completion events
are added.

## Persistent projection (standard full CE setup)

For a fresh combined CE deployment, include the shipped
`packaging/compose.history.yaml` alongside the existing core, HTTPS and
Web UI manifests in **one Compose project**. The normal full Web UI
quickstart includes this overlay. It configures the same
`commander-state` volume, `/var/lib/commander/history.sqlite` database
and `/var/lib/commander/audit.jsonl` core audit source for the three
services. One `history` service runs the existing collector; it uses the
existing shared policy and Triage state, not a second registry or queue.
The core continues writing its existing audit records; the Web UI reads
them and the collected database. The internal passive collector's child
MCP reads use the existing stderr audit mode, avoiding self-feeding its
own periodic reads into the collected core audit source.

For an existing split/custom installation, keep the same existing audit
file and History database. If switching to the shipped collector, stop the
previous collector for that database before starting the new service.
Set `COMMANDER_HISTORY_DB` and `COMMANDER_HISTORY_AUDIT_FILE` only if
the existing shared container paths differ; mount those same existing
locations into all relevant services. The audit path setting points the
reader and collector at the existing source; it does not change the core
audit writer's sink. Never replace or reset the existing
state. Optional provider/Agent/webhook overlays need their existing
configuration and mounts shared with this read-only collector as well;
their absence does not prevent audit collection. Standalone stdio or Web
deployments can continue with the existing explicit/direct-source setup.

The collection interval defaults to 60 seconds; persistent source coverage
distinguishes not-yet-collected/unavailable from an empty matching history.

### Custom persistent setup

A dedicated SQLite store collects sanitized History records from existing
sources. It does not modify, prune or replace the audit JSONL, webhook inbox or
agent observation store. Configure an absolute path for the Web UI using
`HOMELAB_COMMANDER_HISTORY_DB`, and make the same database available to the
separate maintenance process. The Web UI opens it read-only and uses a stable
cursor to page through retained records, including rows with identical
timestamps. Without the persistent store the direct-source view continues
working. The persistent view only shows collected data, not a live or exhaustive
view of upstream sources.

Run an initial collection in the configured Thelyn runtime, where normal
read-only MCP operations can access the selected sources:

```sh
python -m homelab_commander.history_store --db /var/lib/commander/history/history.sqlite \
  collect --audit /var/lib/commander/audit/events.jsonl \
  --agent server-a --route monitoring kuma --route typed-monitoring -
```

All examples use placeholder paths and names. The database parent directory
must already exist and be accessible to the collector and Web UI. Each agent and
route can be repeated; use the actual configured target names. Use `-` as
the format for a typed route. The collector streams complete audit records,
walks normalized webhook receipt pages, and imports the latest available agent
observations. Replays are deduplicated. Agent observations are currently limited
by the existing source's recent event window; retention cannot recreate records
the source has dropped. Collection reports availability and returns a nonzero
exit code for incomplete or unavailable sources.

Explicit maintenance applies the agreed defaults to the persistent projection:

```sh
python -m homelab_commander.history_store --db /var/lib/commander/history/history.sqlite maintain
```

The operator can override retention in days before `collect` or `maintain`:

```sh
python -m homelab_commander.history_store --db /var/lib/commander/history/history.sqlite \
  --event-days 90 --raw-days 3 --five-minute-days 7 --hourly-days 30 --daily-days 90 maintain
```

These settings are not edition limits. Event records default to 90 days;
measurement samples compact from raw to five-minute, hourly and daily buckets
using sample counts, sums, minimum and maximum, so averages remain correctly
weighted. Whole UTC buckets compact or expire only after their boundary passes
the configured age. Repeated maintenance does not double-count samples.
Changing to longer retention cannot recover details already expired or
compacted. The original source storage retention is unaffected.

## Periodic collection and compaction

The History worker can run as a separate process in the configured Thelyn
runtime. It collects immediately and waits 60 seconds after each cycle by
default (configurable with `--interval-seconds`). It exits on SIGTERM or
SIGINT; `--once` runs one cycle and exits, and `--status` only reads the last
source coverage/check timestamps.

```sh
python -m homelab_commander.history_worker --db /var/lib/commander/history/history.sqlite \
  --interval-seconds 60 --route legacy-monitoring kuma
```

The same `--event-days`, `--raw-days`, `--five-minute-days`, `--hourly-days`
and `--daily-days` options configure retention. Use one worker for the database
and the agreed configuration. No edition-specific caps apply.

Existing runtime configuration is re-read each cycle:

- The audit path is discovered from `HOMELAB_COMMANDER_AUDIT_FILE` or
  `HOMELAB_COMMANDER_WEB_AUDIT_FILE`; an explicit `--audit` overrides it.
- Configured agent link aliases are discovered using Thelyn's existing target
  reader; repeated `--agent` arguments can explicitly add selected targets.
- Typed webhook routes from the existing webhook configuration are discovered
  and read using their pinned templates. Untyped legacy routes are
  reported as not selected unless a `--route ROUTE FORMAT` argument supplies
  their known format. The worker does not guess formats.

The worker persists source progress and checked/last-success timestamps. An audit
checkpoint tracks the file identity and last complete line offset, restarting at
zero when the file rotates or truncates. An unfinished line is retried rather
than interpreted prematurely. A rotated file containing records not yet
collected is not implicitly discovered: retain it and explicitly import it
before disposal, or rotate after collection has caught up. A webhook checkpoint advances only after the
normalized page has been saved; inbox file replacement resets it. Unknown
unrecognized final receipts may be re-read because older providers do not
return the final scanned sequence. Interrupted or failed reads retain the last
proven cursor. All event writes are idempotent and only the dedicated projection
is subject to retention or compaction. Operator-visible source status is
available with:

```sh
python -m homelab_commander.history_worker --db /var/lib/commander/history/history.sqlite --status
```

The agent API still exposes a bounded recent source window, not complete
cursor-based history. Source coverage timestamps help distinguish stale data
from current collection. The worker's measurement API is a storage foundation,
not a claim that every runtime probe is recording samples.

## Inventory changes and monitoring incident details

The worker calls the existing passive `infrascan.snapshot` operation only when
infrastructure is configured. Each configured source has a current complete
baseline and last-checked/source-availability metadata in the persistent
projection. The first complete snapshot establishes a baseline without
inventing additions. Later complete snapshots can prove additions, removals,
or changes between two observations using stable inventory ID and known
kind/name/state/node/native ID fields. Partial, truncated, duplicate, unavailable,
stale or missing sources do not replace the baseline or imply removals.
Missing field values do not prove a transition. A renamed or removed configured
source is not interpreted as deletion of its entities.

History records observed differences, not commands or inferred operator actions.
Its detail view shows the before/after normalized inventory, timestamp of the
last complete baseline, timestamp of the new observation and changed fields.
The exact time and responsible actor are unknown. The Trace page linked from
History shows each source's checked/last complete timestamp; the latest baseline
is a current reference, not a series of historical snapshots.

Normalized monitoring events retain only check identity, source/family,
receipt and observed-time basis, source start/end timestamps and sequence.
No raw payloads or arbitrary provider messages are retained in details. The
read-only Trace page projects availability and alert incidents separately:
DOWN/UP is not the same as FIRING/RESOLVED. Repeated opening notifications
are counted; an isolated recovery or resolution without a retained opening is
shown explicitly, without inventing a start or duration. A stale resolution
whose time precedes the retained opening does not close it. A provider-reported
alert start/end can be displayed as such even if an original opening receipt
is absent. Open incidents mean open within retained History, not a live health
assertion or a new automatic diagnosis. Build/release/backup and other external
event families remain History records, not monitoring incidents.

Event details expire with their retained events using the same configurable
90-day default. Existing older projected records may lack normalized detail;
the UI reports this. Operators may explicitly re-collect data still available
in the original source for detail backfill; expired source data cannot be
recreated. The worker initializes the extended projection schema before the
Web UI uses persistent details. Source stores and current infrastructure are
never changed by the Trace/History worker.

## Retained measurements

When `HOMELAB_COMMANDER_HISTORY_DB` is configured in the core runtime and the
same database is available to the Web UI, successful existing one-shot reads
of `docker.docker_stats_container` and `proxmox.proxmox_guest_usage` retain the
numeric fields already returned by those operations. Capture runs only after
the existing successful audit completion and never changes admission,
authorization or the provider response. It requests no additional telemetry,
does not start a diagnosis, and an unavailable optional History store does not
turn a successful read into a failure.

Docker series use the configured target and exact container ID; Proxmox series
use the configured target and guest kind/ID, so a migration to another node
does not split the guest's observations. A numeric zero returned by the
provider is an observation; an omitted, invalid or unavailable metric is not
stored as zero. Timestamps mark successful read completion because the existing
responses do not provide a trustworthy sample timestamp. Cumulative CPU,
network and uptime counters are retained as reported values, not calculated
rates or utilization. Numeric values use SQLite REAL and aggregates use the
agreed retention tiers and weighted mean/min/max/count.

The operator-only **Retained measurements** link from History lists recorded
series with selection by source, target, metric and unit. The historical point
graph shows discrete values and min/max aggregate ranges, with date filtering,
a bounded page and an older-measurements cursor. It draws no interpolating
lines, fills no gaps, and shows the exact last recorded read and age where
known. Manual read intervals have no assumed sampling cadence, so an empty
period or stale reading is not interpreted as an outage or current value.
This view does not perform continuous sampling or automatic diagnosis.

Monitoring incidents are paginated in groups of 200 retained entries; use Previous and Next to browse all retained incidents. Agent observation pagination remains limited to the source window. Additional telemetry sources require configured producers with known evidence semantics.


### Completed Triage result source

When the worker is configured with the persistent Triage archive
(`HOMELAB_COMMANDER_TRIAGE_STATE`), its ordinary collection cycle reads
`diagnosis.history` through the existing authorized result API. It never
runs a probe. Each summary is stored once, keyed by its stable completed
result UUID, with timestamp, target, actual captured actor, component, and
healthy/failing/incomplete status. The result detail contains only UUID and
system and links to the existing Triage report page; raw evidence stays in
the report archive. The worker starts at the newest summary and scans
pages back to the configured History event retention horizon. Offsets can
shift while a new report is added, so overlapping results are deduplicated
and each cycle rescans from the beginning instead of using a permanent
offset watermark. Unavailable configured sources are reported as such.

This adapter depends on the Triage result/history API and archived
result UI. The History retention policy applies to projected records,
not the underlying Triage reports; report retention remains undecided.
