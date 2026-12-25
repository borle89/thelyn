# Installing Thelyn on mobile

Open the existing HTTPS Web UI in your browser and sign in normally. Use the
browser's Install app or Add to Home Screen menu. On supporting Chromium browsers
the existing page header also shows an Install app button when the browser says
installation is available. The install flow never requests notification permission.
The installed app uses the same server origin and normal operator login; there is
no second application account. The same responsive left-hand navigation remains
available in standalone mode. Browser installation UX varies by browser and OS.

The manifest serves the Thelyn branding with 192/512 PNG icons, maskable
512 PNG and Apple touch icon. The root service worker only handles the start page
GET navigation to show a neutral offline message; all other navigation,
authentication, API requests and operator actions go directly to the network.
No pages, credentials, data or operator actions are cached or replayed.

## Optional browser notifications

The optional Web Push image adds the standard `pywebpush` encryption/VAPID
library (see [upstream](https://github.com/web-push-libs/pywebpush)).
Build `packaging/web-ui/Dockerfile.web-push` from the existing chosen Web UI
image and use `compose.web-push.yaml` alongside the existing Web UI composition.
Configure a dedicated writable state directory and a VAPID contact URI
(`mailto:` or HTTPS). Ordinary installations without these settings behave
exactly as before; no notification permission prompt is shown.

The same existing signed-in operator opens Settings → Browser notifications and
chooses Enable notifications. The browser asks for its own standard permission
only at this explicit click, then subscribes with the public VAPID key. The
existing operator session and CSRF contract save this browser's subscription to
the state database; there is no separate login, provider whitelist or additional
approval requirement. Disable notifications removes that endpoint and unsubscribes
the browser. If a browser permission is denied, the normal approval center still
works. The private key and browser endpoint/key material are in the dedicated
state SQLite database and should be included in protected backups; they are not
displayed or logged.

### Delivery adapter for the existing approval queue

The trusted Web UI startup can bind notifications to its existing single-account
policy controller without an additional queue, account or browser polling:

```python
from homelab_commander.web_push_runtime import bind_web_push

# Both values are already configured by trusted startup; never derive the actor
# from client headers or a browser settings request.
push_runtime = bind_web_push(push_service, policy_pages)
# Pass push_service=push_service, push_runtime=push_runtime to make_server(...)
```

The optional worker starts and stops with the Web UI HTTP server (only when
explicitly injected). It reads the same queue with the existing controller's
trusted operator actor every ten seconds; this catches jobs parked by the MCP
process and jobs present after restart. A same-process caller may also invoke
`push_runtime.notify_pending()` immediately after durable parking, without doing
network work on the request thread. The worker does not make browser requests
and cannot extend the operator's idle session. It uses the actual
`SemanticApprovalQueue.waiting(operator)` contract, accepts only waiting
unexpired requests, never creates/claims/approves/replays a request, and records
only delivery receipts. The approved-operation continuation worker remains
completely separate. No runtime starts unless both existing components are supplied.
Production activation still requires the unified trusted startup/identity/queue
binding; this adapter is not a parallel queue or policy activation.

The only delivered fields are `type: approval_request`, browser language and the
queue-generated 32-character hexadecimal job ID. No target, arguments, operator
identity or credentials go into notification text. The library encrypts the
payload and signs the VAPID header. Time-to-live is limited to five minutes and
never extends the approval expiry. Per-subscription/job receipts prevent normal
repeated sends; transient or unknown responses may retry after 60 seconds with
the same job notification tag. An expired endpoint (404/410) is removed. A push
service acceptance is not proof of device delivery. A decision made before a
pending notification arrives is handled by the normal current approval state.

Clicking the notification opens the same-origin, authenticated
`/operator/approvals#approval-<job_id>` card anchor, falling back
to the center for malformed or older payloads. Arbitrary URLs, titles, body text
and credentials are never used. No approval action is performed by a notification.
The ordinary Pocket ID / local operator flow is unchanged.

## Acceptance

Automated tests cover manifest/icons/CSP/no-store and the existing authentication
boundary over real loopback HTTP. Node fixtures execute the served install,
subscription and worker scripts with synthetic browser events: network-only
behavior, explicit install and permission clicks, subscribe/unsubscribe, no
interception of login/POST, payload reduction and same-origin job anchor.
Temporary fixture keys and a fake push HTTP transport exercise actual VAPID and
encrypted payload generation/decryption without a real subscription or send.
The actual semantic queue can also be exercised in an isolated combined test.
The injected HTTP server lifecycle and real MCP-parked queue can be exercised
together with a fake push endpoint; the same approval card anchor is checked.
Real Android HTTPS install, standard browser subscription, external push delivery
and unified startup activation remain to be accepted on a test instance.
