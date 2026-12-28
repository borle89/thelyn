# Diagnosis and errors

Collect facts before suggesting changes. For a service problem:
1. Discover the target and current read-only diagnostic operations.
2. Check host/agent health, then the affected component or service.
3. Run the available manual Triage operation for that component.
4. Read the resulting diagnosis, evidence and History/Trace context.
5. Explain the confirmed first failure, what is still unknown, and an
   appropriate next action. Do not report a guess as a confirmed root cause.

For Linux service Triage, systemd state describes the selected unit, not
application health. Review any separately configured endpoint and journal
evidence; an unavailable observation does not negate a confirmed unit state.

Example discovery, followed by a read only if the schema and target match:

```json
{"tool":"operation_discover","arguments":{"module":"diagnosis"}}
```

```json
{"tool":"operation_query","arguments":{"operation":"diagnosis.proxmox_api","parameters":{"target":"pve-test"}}}
```

When a call fails, distinguish:
- Invalid operation, schema or target: rediscover the correct binding and
  callable target name; a typo is not downtime.
- Agent unavailable: compare the specific Agent connection and host health.
  An Agent issue is not proof that the MCP server or whole network is down.
- MCP transport unavailable (connection error, gateway error, timeout):
  record time and exact stage; compare independent read-only paths if
  available, without bypassing the operator's configuration.
- Authentication (401/403): verify the client is using the configured
  Thelyn token/identity and correct endpoint. A browser page is not the MCP
  API; an unauthenticated 401 demonstrates a response, not successful login.
- Pending policy/approval, denial or expiry: handle according to
  [actions and approvals](actions.md).
- Uncertain write: a lost response does not imply failure. Verify actual
  target state, job status and available History before any repeat. Report
  uncertain outcome if the evidence is insufficient.

For a reproducible connection investigation, compare timestamped independent
checks of HTTP reachability, authenticated MCP discovery/read and a harmless
read against a known target. Record response duration, status and exact error.
Community Edition does not perform correlated automatic long-duration diagnosis.

Use [runtime error catalogue](../ERROR-CATALOG-RUNTIME.md) for emitted codes;
keep the original code and contextual evidence. Do not guess missing codes.
