# Passive inventory

InfraScan takes one on-demand, read-only snapshot of Thelyn’s existing Docker
socket and Proxmox configuration. The generic API is
`operation_query(operation="infrascan.snapshot", parameters={})`.
It never probes unconfigured targets, starts a scan job, or changes any resource.

Each source reports `complete`, `partial`, or `unavailable`. Empty complete
inventory is not an error. Malformed or duplicate identities are omitted and
mark their source partial. Each sorted page contains up to 256 records per source.
When sources have additional items, the response may contain a
`next_cursor` map, a compact `next_global_cursor` string, or both. Follow
a global cursor first by passing `parameters={"global_cursor": next_global_cursor}`
unchanged until it stops. Preserve any pending map from the original response,
then pass it as `parameters={"cursors": next_cursor}`. Repeat until neither
cursor remains. Do not mix the two cursor types in one request. The Web interface
and History collector follow all continuations automatically. If evidence changes
between pages, the combined inventory is marked partial.
Manual enrolled-agent refresh also uses batches: pass a returned
`next_refresh_cursor` as `refresh_cursor` with `refresh_profiles=true` to continue;
Web follows all refresh batches automatically. Do not infer removals from partial
results. Docker and Proxmox provider responses are subject to their existing
1–2 MiB per-response transport budgets; an oversized upstream response produces
unavailable/incomplete evidence, not an empty successful inventory.
Container IDs are full Docker IDs; guest identifiers are scoped by the configured
Proxmox connection and guest kind, and don't change when a guest moves nodes.
Names are display labels only. No raw fields or transport errors are exported.
