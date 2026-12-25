# CE operator Policy and Approvals views

The trusted Web controller uses the existing authenticated operator session and CSRF validation. It does not introduce a second login.

The first-level Policy navigation contains Rules and Approvals, including
the signed-in pending count. Ten native expandable categories show the
agreed Without asking / Ask first / Custom labels in English and German.
Each category has bulk controls, each action is individually configurable,
and a separate Forbidden checkbox visibly disables that action's approval
buttons. Clearing prohibition restores the stored approval preference.
The persistent store uses its existing revision checks to avoid silently
overwriting another edit. The settings route is not a new identity
admission or agent-side policy.

The pause section offers 15 minutes, 1 hour, 4 hours and custom HH:MM,
previewing the calculated end timestamp before explicit confirmation.
The browser displays local time and ongoing remaining seconds; Stop
ends the pause. The backend retains finite expiry and operator-only
activation; explicit forbidden still overrides ordinary pause.

The Approvals page lists durable pending jobs by initiating identity,
operation, resolved target and semantic actions. The operator may expand
the original request details (credential-like fields/file content redacted)
and approve or deny with the existing authenticated POST/CSRF path.
Raw pending arguments are accessible to the trusted operator controller
only and are not sent in notifications or audit output. Each pending card
uses `/operator/approvals#approval-<32-lowercase-hex-id>` for Web Push
deep links. Approving records the durable decision and invokes an optional
trusted continuation signal; without a connected worker, the UI accurately
shows approved/waiting for continuation, not execution. Denial prevents
continuation. When the semantic controller is configured, its approval center replaces the legacy issuer route. Existing Web behavior without this controller stays unchanged.

Notification delivery and continuation are separate integrations. Background polling must not extend the normal one-hour operator inactivity expiry. The approval center supplies the persistent cards, direct decisions, details, count and deep-link anchor. Actual delivery and execution depend on the configured worker, routing and runtime policy.
