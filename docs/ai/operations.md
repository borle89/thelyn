# Operations and target names

Start with [the short guide](README.md). Six public tools exist:

- `operation_discover`: read-only catalog; optional `module`, `operation`.
  Empty arguments discover all configured operations. Narrow the request to
  one module or exact operation once known.
- `operation_query`: registered reads and manual diagnostics.
- `operation_execute`: registered actions, including centrally authorized host command execution through `host-agent.host_exec`.
- `operation_job`: registered job/status operations.
- `operation_transfer`: registered file/data transfer operations.
- `operation_configure`: registered configuration operations.

Except discovery, every envelope is exactly `{"operation":"module.resource",
"parameters":{...}}`. Use discovery's `id`, `tool`, `parameters` and
`read_only`; job/transfer/configure may include reads, so do not infer safety
from the name alone. Do not invent separate Docker/Proxmox MCP tools.

Search discovery for a structured operation that matches the requested effect and use
it when available. Generic command and shell execution are separate actions
governed by the existing `shell.command` policy; they can exercise all
privileges of the target execution identity. Shell text and arbitrary argv are
not reliably interpreted as the structured effects they may perform. An
explicit argv beginning with sudo also invokes `sudo.execute` policy.

Illustrative client call descriptions (tool name and arguments):

```json
{"tool":"operation_discover","arguments":{"module":"host-agent"}}
```

```json
{"tool":"operation_discover","arguments":{"operation":"host-agent.health"}}
```

The catalog can include `targets`, and for host operations
`target_details` and `target_discovery`. Select the returned callable
`target`; never guess an internal Agent ID, display name, hostname or IP.
Check the returned transport and availability. Dynamic Agent names and
configured names may coexist; use exactly the alias offered for the specific
operation, not an alias from a different operation. If discovery is
unavailable, do not treat an empty result as proof that no targets exist.

```json
{"tool":"operation_query","arguments":{"operation":"host-agent.health","parameters":{"target":"linux-test"}}}
```

```json
{"tool":"operation_query","arguments":{"operation":"host-agent.service_status","parameters":{"target":"linux-test","unit":"example.service"}}}
```

These example targets/services must first be discovered or confirmed. Health
does not prove a specific service or action works.

Choose the transport advertised for the operation: native outbound Agent
for Agent file transfer/observations and native host execution; managed SSH for host/guest
execution or log routes; configured API targets for Proxmox, Docker and
other providers. SSH host access does not imply Agent connectivity. For
Proxmox guest API status, kind is `vm`/`container`; the registered SSH
guest execution route uses `qemu`/`lxc`. Do not interchange them.

For arbitrary native commands, discover `host-agent.host_exec` and use the
same `operation_execute` tool. Supply either an exact argument vector
`argv` or an explicit `shell` script; optionally add `cwd`, `env` and
`timeout_seconds`. Do not choose an SSH alias if the selected native target
is unavailable. The Agent's operating-system permissions are unchanged,
and the existing central policy decides whether the operation is sent.

```json
{"tool":"operation_execute","arguments":{"operation":"host-agent.host_exec","parameters":{"target":"agent.example","shell":"printf '%s' \"$EXAMPLE\" | tr a-z A-Z","env":{"EXAMPLE":"fixture"},"cwd":"/tmp","timeout_seconds":10}}}
```

The example alias must be discovered first. Check the returned `status` and
confirmed exit code or signal, as well as truncation flags, before
reasoning about results. Nonzero exit is a command result, not a connection
failure. Never replay a command automatically after an unconfirmed outcome.
See [native Agent execution semantics](../../hostagent/README.md#general-native-command-and-shell-execution).

The existing Host-Agent update operations are different: discover
`host-agent.update` and `host-agent.update_status` and use the exact
enrolled `agent_id` from `agent_ids`/`agent_details`, not a callable
`target` alias. Use the exact version from the release catalogue and
preserve the returned update job ID. `host-agent.install_command` instead
takes a proposed new enrollment name; `ssh.prepare` takes a proposed
new managed alias. Do not select an arbitrary existing identity.

See [integration examples](../INTEGRATIONS-AND-MCP.md). Re-discover when a
module, target or version changes or a schema validation error occurs.
