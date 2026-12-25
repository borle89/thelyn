# AI client guide — Thelyn Community

**Read this page first.** Use only the chapter relevant to the current task.
This is the guide for an AI acting as an external MCP client, not a second API
or an instruction to change the operator's policy.

1. Establish the user's intended goal, target and permitted scope.
2. Discover the registered operations and their current parameter schemas.
3. Resolve the exact target using discovery; prefer the native read/diagnosis
   operation over an arbitrary command.
4. Choose the exact tool named by discovery. Read current state before changing it.
5. Follow the central policy, including operator approval if required.
6. Verify the resulting state and report evidence, uncertainty and next steps.

| Topic | Read when |
| --- | --- |
| [Operations and target names](operations.md) | Selecting any tool, operation, target or transport |
| [Actions, jobs and approvals](actions.md) | A change, transfer, job, or approval is involved |
| [Diagnosis and errors](diagnosis.md) | A request fails, appears slow, or needs diagnosis |
| [Client connection](../CE-AI-CLIENTS.md) | Connecting a named external client |

Claude/Codex subscription login and provider API billing are independent of
Thelyn authentication. Connect with a Thelyn-issued client token or the
configured verified OAuth identity; Thelyn does not need the AI provider API
key. Actual provider-specific login and direct API interoperability are still
release acceptance checks.

Discovery is authoritative for the running release and configured modules.
Examples use fictional aliases and inputs, not default targets. Do not copy
credentials or private infrastructure into prompts, commands or documentation.
CE can be operated manually without AI. Automated correlated diagnosis and
automated remediation are not CE features.
