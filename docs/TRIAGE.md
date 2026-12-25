# Triage CE: manual diagnosis and completed results

An operator explicitly runs one configured, read-only diagnosis using
`operation_query` with an existing `diagnosis.*` operation. The existing
adapter probes return their structured evidence, first confirmed failure,
unknown or unavailable checks, and suggested next step. There is no automatic
repair, long-duration monitoring, AI dependency, new target expansion, or
automatic correlation across hosts in this CE slice.

Each completed report also contains:

- `result_id`: stable unique identifier of this manual execution.
- `started_at`, `completed_at`: UTC timestamps.
- `result_status`: `failing` if a checked failure is observed;
  `incomplete` if any check is unknown, unavailable, or not checked and
  no checked failure exists; `healthy` if every included check is
  checked and works. Healthy applies only to the performed observations.
- `actor`: existing authenticated Thelyn identity, where known.
- `history_status`: `stored` if persistence succeeded, `unconfigured`
  if disabled, or `unavailable` if local result persistence failed.
  A completed but unavailable archive is not represented as recoverable.

For persistence, configure `HOMELAB_COMMANDER_TRIAGE_STATE` as a writable
SQLite file in the existing protected Thelyn state directory. The standard
MCP Compose manifest uses `/var/lib/commander/triage.sqlite`. A separate
browser/MCP service must use the same persistent state file. No network write
is performed by report archival; the local database stores the already
projected evidence, no raw journals, arbitrary adapter data, credentials,
or HTTP response bodies. Record deletion/retention policy for Triage remains
undecided; no automatic deletion is performed. Back up this database with
the rest of Thelyn state.

When persistence is configured, the same six generic tools expose two
additional read-only operations:

- `diagnosis.result` with `{"result_id":"<uuid>"}` returns the archived
  report as `result`, or null when no accessible result exists.
- `diagnosis.history` with optional `target`, `system`, `status`, `limit`
  (default 25, max 100), and `offset` lists result ID, timestamp, target,
  subject, system, actor and status. Follow `next_offset` for another page.

Neither operation repeats network checks. Retrieval respects the existing
probe permissions recorded during execution; it does not grant access to
results based on probes unavailable to the current identity. The result ID
and summary fields are suitable for projection into unified History, which
is a separate integration task. The authenticated operator's **Infrastructure → Triage** page
(`/operator/triage`) lists completed results, filters by target/system/status,
and opens a report by stable result ID. The page uses the existing core read
transport and the same result/history operations, including their probe
permission checks. No fresh diagnostic probe is triggered by displaying
the page; the prior Compose browser diagnosis route is unchanged.

The synthetic deterministic tests exercise the real generic MCP entry point
against one loopback HTTP target, distinguish 204/503/405 outcomes and
verify persistence across fresh server instances. Existing Linux Agent,
SSH, Docker, Proxmox and API diagnosis fixtures continue to validate their
individual adapters.

## Bounded manual DNS chain

An optional protected JSON file at
`HOMELAB_COMMANDER_TRIAGE_DNS_CONFIG` defines a named chain
consisting of a client-facing resolver and an upstream resolver. Example
(fictional addresses; replace with already configured reachable endpoints):

```json
{
  "chains": {
    "example-chain": {
      "query": "canary.example.",
      "type": "A",
      "expected_address": "192.0.2.10",
      "client_resolver": {"address": "192.0.2.53", "port": 53},
      "upstream_resolver": {"address": "192.0.2.54", "port": 53}
    }
  }
}
```

Only configured names are callable with `operation_query`, operation
`diagnosis.dns_chain`, parameters `{"target":"example-chain"}`.
The two independent observations originate in Thelyn and use one
bounded UDP request each (TCP fallback only when the DNS response is
truncated), with a total two-second deadline per resolver. DNS question,
transaction, response state and direct A/AAAA canary records are verified;
an optional expected address detects an incorrect direct answer. DNS
reply errors, transport failures or timeout are distinct from an unknown
or malformed response. No resolver addresses, raw response packet, query
name or returned IP are included in the report.

The actual synthetic fixture forwards the client-facing resolver request
to an upstream socket and verifies both actual requests and deliberate
SERVFAIL, timeout, wrong transaction and wrong canary address; it also
tests TCP fallback. In real operation a direct upstream response from
Thelyn does **not** establish that the client-facing resolver can
reach that upstream or that its cache was bypassed. The forwarding path
remains explicitly not checked even when both endpoint checks succeed;
the report does not claim whole-chain health or assign a causal fault.
There is no scheduled, long-duration, arbitrary endpoint or automatic
cross-target diagnosis. The visual unified History collector adapter
remains a separate integration task; the completed result Triage UI
does not depend on History storage.
