# CE live operation status

Long-running operator forms on Triage, InfraScan and supported Tune/Host Agent
pages use the same authenticated Web session and existing operation handlers.
The browser receives event snapshots over Server-Sent Events, without another
port, authentication system or execution route. A normal form submission remains
available without JavaScript.

- Triage: while a probe is actually active, its step has a spinner. Completed,
  failed and unconfirmed checks are based on the probe evidence, not an estimated
  percentage. Results use the original stored diagnosis; reconnect never repeats it.
- InfraScan: counts update when an existing inventory provider delivers evidence,
  one line per category, deduplicated by the existing provider-native inventory
  identity. No discovered names or IDs are sent in the live progress events.
  Partial and unavailable sources remain indicated; counts are not estimates
  of unobserved resources. The detailed inventory remains accessible after scanning.
- Docker selected-service update: actual daemon layer download byte counts,
  excluding cached layers and extraction bytes, can show a determinate bar when
  totals are reported for the observed layers. Otherwise it is indeterminate.
  Image activation and verification are separate phases from actual existing
  Compose execution and running/image readback. The original update receipt is
  reused; reconnect never applies again.
- Agent and native host package updates: the existing receipt status is followed
  without starting a second job. Agent reconnect verification is a distinct
  real phase. Their currently exposed status does not contain download byte
  totals, so no download percentage is manufactured.
- Thelyn release checks/status update without reloading. The existing browser
  page does not itself start an installation of a new Core package; the
  package update's durable status is still read through the existing interface.

Transient SSE state survives browser reload/reconnect while the Web process
continues. If that process restarts, the transient state may be unavailable;
the existing persisted diagnostic and update receipts remain the source of
truth. An unavailable or disconnected result is not grounds to repeat a job.
