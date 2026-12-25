# Actions, jobs and approvals

Do not change a target until the requested scope and current state are clear.
Use the exact binding from discovery, including the correct tool and
parameter schema. A change to Thelyn itself is not the same as a change on
a connected host.

- The packaged shared policy runtime evaluates external identities
  independently of the signed-in human operator. No client-supplied role,
  header or clientInfo can make an external AI the operator.
- If the request is allowed, inspect the result and verify the resulting
  state with a read. If denied, report the reason; do not route around it.
- If the request requires approval, tell the user what is pending and
  preserve the returned job identifier. The operator decides through the
  existing approval UI. Do not submit a second request to force execution.
- The packaged HTTPS runtime resumes an approved request for its original
  actor, once only. Standalone stdio does not run that continuation worker.
  A pending or submitted job is not success; a started job with a lost
  response may have applied the action. Read state before retrying.
- A disconnected host, invalid target or changed policy is not approval.

Example: first discover `proxmox.proxmox_guest_status`; the following assumes
the fictional target and guest exist.

```json
{"tool":"operation_query","arguments":{"operation":"proxmox.proxmox_guest_status","parameters":{"target":"pve-test","node":"test-node","kind":"vm","vmid":101}}}
```

For an explicitly requested power action, discover
`proxmox.proxmox_guest_power` and use the registered job schema; do not
infer a task completed from submission. Discover
`proxmox.proxmox_task_status` and pass the returned task identifier and
target/node until it finishes. Then re-read the guest status.

## Host package updates (Tune)

Discover `host-agent.package_check` to read cached candidates on a configured
outbound host. For an explicitly requested repository refresh or regular
package update, discover `host-agent.package_job`, use the existing
`package.update` policy and supply a fresh 32-character lowercase hex job ID.
Do not use a remote shell as a fallback. The installed native package worker
must be available; older binary-only Agent installations may not have it.

```json
{"tool":"operation_job","arguments":{"operation":"host-agent.package_job","parameters":{"target":"agent.lab","job_id":"0123456789abcdef0123456789abcdef","action":"apply","all":false,"packages":["example-package"]}}}
```

For repository metadata refresh use `action: "refresh"`, `all: false`, and
an empty package array. For all available ordinary package updates use
`action: "apply"`, `all: true`, and an empty array. An accepted, queued or
running job is not completion. Preserve the package job ID separately from
any approval request ID, read its result, and check installed versions.
Do not retry uncertain requests with a different ID.

```json
{"tool":"operation_job","arguments":{"operation":"host-agent.package_job_status","parameters":{"target":"agent.lab","job_id":"0123456789abcdef0123456789abcdef"}}}
```

Report partial, failed or unconfirmed outcomes accurately; never infer a
reboot or distribution upgrade. See [Tune host packages](../TUNE-PACKAGE-CHECK.md).

For file transfer, use discovery, not guessed shell commands. Native Agent
regular-file reads are base64 bytes. Writes carry base64 content, use
the configured host permissions and are not crash-atomic on overwrite.
Check path, byte count and content as appropriate; never log secrets.

```json
{"tool":"operation_transfer","arguments":{"operation":"host-agent.file_read","parameters":{"target":"linux-test","path":"/tmp/example.txt"}}}
```

For operation-specific examples see [integrations](../INTEGRATIONS-AND-MCP.md).
For the current shared runtime and approval lifecycle see
[policy startup](../CE-POLICY-STARTUP.md). Do not use any older draft's
separate approval queue as a shortcut.
