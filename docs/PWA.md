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

The standard Commander image includes `pywebpush` and the standard Web UI
composition stores the automatically generated VAPID key and subscriptions in
its persistent `commander-state` volume. An optional `COMMANDER_WEB_PUSH_SUBJECT`
may be a `mailto:` or HTTPS contact URI; it is not required. No notification
permission is requested until the operator explicitly enables it. The optional
Web Push overlay remains available for an independently managed state directory.

For remote browsers, use a trusted HTTPS reverse proxy. The notification card
links directly to the Web UI HTTPS setup page, including a private Caddy local CA
example, Android trust and renewal guidance. Keep the existing loopback binding
and restrict the proxy to your private network unless public access is intended.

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

The standard Web UI startup binds the worker when the operator, push state, and
policy runtime are configured; it starts and stops with the Web UI HTTP server. It reads the same queue with the existing controller's
trusted operator actor every ten seconds; this catches jobs parked by the MCP
process and jobs present after restart. A same-process caller may also invoke
`push_runtime.notify_pending()` immediately after durable parking, without doing
network work on the request thread. The worker does not make browser requests
and cannot extend the operator's idle session. It uses the actual
`SemanticApprovalQueue.waiting(operator)` contract, accepts only waiting
unexpired requests, never creates/claims/approves/replays a request, and records
only delivery receipts. The approved-operation continuation worker remains
completely separate. No worker starts unless both existing components are supplied. The standard
startup binds the shared policy queue and operator; this adapter is not a
parallel queue or policy activation.

Notifications include the verified integration label where available, localized
action, target, and a conservative command preview that redacts arguments. They
contain no approval credentials. The library encrypts the payload. The TTL is at
most five minutes and never extends approval expiry. Receipts reduce repeat
sends; expired endpoints are removed. Push acceptance is not device delivery.

Where a browser exposes notification actions, Approve and Deny use the existing
authenticated operator session, CSRF check, approval decision and queue. The
standard HTTPS continuation worker checks approved jobs every second; execution
also depends on the original client remaining eligible. Replayed or expired jobs
are rejected by the same queue. If a button cannot make the decision, or the
notification itself is opened, the browser goes to the exact approval card and
through normal login when needed. No approval credential is in the notification.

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
An isolated Android HTTPS test instance received real push notifications, and Approve and Deny were verified end to end against disposable containers. Browser and operating-system support for notification buttons can vary; the exact approval card remains the fallback.
