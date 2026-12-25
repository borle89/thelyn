# CE semantic action-policy foundation

The semantic action policy defines the shared backend classification and decision interface. Existing identity, tool admission and approval mechanisms remain compatible; policy activation depends on the configured runtime.

## Model

The ten vendor-neutral groups are: system/services, files/storage,
containers, virtualization, updates/packages, network, backup/recovery,
users/permissions, external interfaces and shell/scripts. The source of truth
is `action_policy.CATEGORIES`. Each child has an independent approval
preference (ask first / without asking) and a separate forbidden setting.
Bulk edits operate on each child; prohibition overrides all ordinary consent,
including an operator click, a pause and a one-off approval. Clearing the
prohibition restores the previous approval preference. Category summaries
reflect the effective mixture and independent prohibition state.

All external changes default to ask first. No action defaults to forbidden.
Authorized reads, read-only diagnostics and internal platform approval scope
need no additional prompt. That does NOT grant an external identity write
access to internal platform data. Authentication, admission and runtime
identity are separate.

Policy is a versioned action-preference document, separate from the existing
identity admission document. Invalid or unknown preferences raise a validation
error instead of silently applying part of a document. The policy model is
immutable; individual and category edits return a replacement. The configured runtime persists accepted policy preferences in platform state.

## Classification

Use trusted resolved operation bindings, after canonical resolution and typed
argument validation, not arbitrary labels provided by callers. Equivalent
structured operations share a semantic action across adapters. The initial
mapping covers the existing Docker/Compose and Proxmox writes, native agent
file writes, updates and execution. Unknown external writes fall into generic
API/MCP actions; explicitly registered read-only operations need no prompt.
The mapping is intentionally explicit rather than matching operation-name
keywords. For additional structured adapters, map their operations to the
same action ids. The independent script and sudo actions are available in
the model.

Raw commands are classified as shell commands, never as known service or
other structured actions based on a binary name. Explicit argv invocation
of sudo adds the sudo action; arbitrary shell and scripts may conceal their
effects and privilege use. An operator allowing unrestricted commands must
understand that they carry more authority than structured actions. The
model does not claim that argv inspection detects every use of sudo, and
does not add local execution restrictions to the Host Agent.

## Runtime integration

The shared action decision must be evaluated at the actual provider invocation (MCP, HTTP, Web, structured Agent or SSH), not merely at discovery. The trusted server supplies caller identity, operator consent, grant consumption and pause state. Policy preferences and pending approvals are persisted by the configured runtime; approvals remain bound to the original action and target. Per-target restrictions are only available where explicitly supported by the configured policy.
