# CE shared policy runtime startup

The standard packaged Compose definitions now use one named persistent
`commander-state` volume for MCP and the Web UI. Each process receives
`HOMELAB_COMMANDER_POLICY_STATE_DIR=/var/lib/commander/policy`; this directory
holds the existing semantic policy, approvals and named AI-client databases.
The standard full CE History overlay adds one collector using the same
persistent volume, audit source and History database; it does not create
another policy or client registry. The existing Web account state and
Pocket ID login remain unchanged. The
single CE operator is bound to the stable internal identity `ce-operator:1`
(not a client-provided username or role). The standalone Web quickstart
uses the existing private bootstrap directory's `policy` subdirectory
when it has no shared MCP state configured.

For custom split-container Compose installations, mount the *same* writable,
persistent directory for both services and set the above variable to the same
container path. Preserve the existing operator account, target configuration,
and legacy v1 admission policy/consent. Do not copy tokens or create a second
operator password. Back up the shared state together with existing Web state.
Neither container needs a separate policy document or approval queue.

The standard HTTPS entrypoint selects the shared runtime when that state
directory is configured. The existing shared HTTP bearer remains admitted
through its existing HTTP session transport, with one distinct external
actor `legacy-http-client`. It now obeys the central CE policy; it is not
the human operator. Authenticated named token clients use their existing
stable registry identity. Existing verified OAuth subjects not yet registered
continue to use their existing verified external identity; an explicitly
registered and revoked OAuth mapping is not allowed to fall back. The
standard bridge resumes approved jobs for the original authenticated actor
through the existing single queue; no public consent flag or extra password.

Ordinary stdio configured with this same state also identifies itself as
a distinct external client. It cannot bypass the policy by supplying client
metadata. The HTTPS continuation worker owns automatic continuation of HTTP
clients; a standalone stdio-only deployment does not run that worker, so
the automatic continuation behavior must not be inferred there. Ordinary
legacy deployments without a shared state environment value retain their
existing behavior; the packaged shared-state Compose is the migration
path.

The existing authenticated Web and CSRF checks guard policy pages and
AI-client management. Deliberate direct Web operations use their registered
operator policy path rather than impersonating an external client. Agent
aliases resolve using the actual gateway roster; unknown or unavailable
target resolution is not treated as an authorized identity.

### Durable approval lifecycle evidence

The existing semantic queue database (`approvals.sqlite3` in the shared
policy runtime directory) now includes an additive `semantic_transitions`
table. It is an evidence ledger, not a second decision queue. On a new
request, an actual approval/denial, or an observed expiry, the ledger row
and the original queue mutation commit together. Existing requests are
not backfilled from their current state; new transitions on them are
recorded truthfully. Consumers use the monotonic sequence and stable
request ID plus transition kind, actual recorded time, expiration deadline
and canonical operation ID if known. No argument content, digest, actor,
target, approval token, or credentials are duplicated to this ledger.
The outgoing consumer may read only this projection; no further approval
or command execution is implied. Expiry is recorded when the existing
queue observes and commits the transition, not inferred from elapsed
wall-clock time; when the queue is idle the event can be delayed until
its next ordinary access. Pause state currently has only the active
deadline, not a retained transition ledger; pause start/end emitters
remain unwired. Existing authorization, claim and continuation behavior
is unchanged.
