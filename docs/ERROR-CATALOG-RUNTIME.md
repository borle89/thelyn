# Thelyn shared error catalogue: runtime v1

The runtime catalogue implements 102 identifiers in 23 domains. The packaged
`homelab_commander.error_catalog_data.ENTRIES` is the versioned machine-readable
source for the English and German short messages and separate diagnostic guidance.
Never reassign an identifier; changes must retain published meanings.

## Read-only lookup

Use `operation_discover` with `{"operation":"core.commander_error_lookup"}` and
then the existing `operation_query` with:

```json
{"operation":"core.commander_error_lookup","parameters":{"code":"-t/CON/001","language":"de"}}
```

Omit language for English; German is also available. The response includes
catalogue version, resolved code, language, known flag, message and guidance.
An unknown identifier resolves to `-t/CORE/999` with `known:false`; input is
not echoed. The lookup is local and read-only; existing legacy policy permission
rules apply without changing them. The six-tool public contract is unchanged.

## First runtime emitters

For backward compatibility, the existing isError and content fields remain
unchanged. Mapped MCP failures additionally carry a static localized-English
`structuredContent.error` object containing catalogue version, code, language
and short message. Look up guidance and translations separately.

- Validated invalid argument envelopes: CORE/004.
- Unclassified caught runtime exceptions: CORE/999; no exception details exposed.
- Audit dependency unavailable before dispatch: CORE/003. If the action has already
  run but its result must be withheld: CON/006 (caller outcome unknown).
- Configured REST adapters, confirmed HTTP 4xx rejection: API/001;
  429: API/003; 503: API/004. Unconfirmed transport responses are not mapped to
  rejection. Existing fixed redacted provider error text remains intact.

Existing audit records add a static error code for classified invalid arguments,
uncaught exceptions and confirmed REST statuses where a sink is available.
No logging of request values, target URLs, remote body, headers, raw exception or
credentials is added. Approval requests, pending states, unavailable/unauthorized
tool responses and ordinary offline observations retain their existing semantics;
there is no new approval, allowlist or restriction.

## Host target and agent boundary slice

Existing fixed HostClientError messages (including the automatic-agent-target
discovery path) map to exact catalogue identifiers and static machine metadata.
A syntactically valid but unknown selector is CORE/004 with reason
`unknown_target`, action not dispatched and `operation_discover` as the next
step. Incorrect parameters and target-transport mismatch are similarly distinct
reasons, not connectivity failures. Confirmed disconnected outbound agent is
AGT/001; unavailable or unconfigured local gateway is CORE/003. An interrupted or
unconfirmed response is CON/006 with unknown action outcome, not proof of a mesh
or agent fault. Ambiguous host errors remain unclassified (CORE/999).

The optional details object includes reason, recommended action, action outcome
when known, transport when explicit, and the existing discovery tool name where
useful. The current legacy text and isError remain unchanged. The audit adds only
the static code and reason. No target, argv, path, raw exception or agent identity
is added. The exact fixed-message adapter deliberately matches known protocol
messages, not arbitrary substrings or remote output; typed wire-level errors and
a consistent localized UI remain future integration work.

## Remaining coverage

This is not yet a full platform-wide emitter rollout. AUTH, POL, MCP, AGT, JOB,
SYS, FIL, CTR, VRT, TRC, TOP, TRI, TUN, SIG, TRB, DAT, CRED, WH, PUSH and LIC,
plus remaining CORE, CON, AGT and API contexts need explicit verified emitter mapping.
The Go agent, updater, web/API screens, localized presentation, severity,
redacted expandable detail and consistent correlation/target context remain
separate integration tasks. Do not blanket-classify arbitrary provider failures or
infer success/failure of a write from a lost connection. No new transport status,
security requirement, automated repair or edition-specific behavior is introduced.
