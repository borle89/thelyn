# Host Agent uninstall (CE)

Use the existing operator login, open **Host Agents**, choose **Uninstall**
for the desired identity, and confirm. The gateway records one durable job,
then requests a fixed lifecycle action on the connected Linux system agent.
The existing root updater starts a separate transient uninstall unit; it
stops/disables the agent and update path, stops the updater, verifies its
installer ownership inventory, removes the installed agent executable,
updater, unit files and dedicated local state, and removes only a service
account explicitly created by the installer. Existing service accounts,
other applications and central History are retained.

The agent's existing Ed25519 enrollment signs a completion receipt after
cleanup. A disconnect alone means nothing. Thelyn retires the active
registration and automatic alias only after accepting the receipt; static
alias configuration is left intact but hidden from discovery while the
identity is retired. A fresh enrollment using the same name restores that
name. Failed or pending cleanup remains visible. This action is not a new
public MCP tool and uses no separate password.

Offline: the page supplies the exact local command for the same job. Run
it as root on that host when possible. This requires an installer/updater
build supporting uninstall; an older updater does not magically gain the
root lifecycle command by updating just the unprivileged agent binary.
Migrate old installations through the deployment owner: stop the old
agent/update path, preserve the old identity and installer inventory until the
owner confirms safe removal, follow the version-specific local cleanup
procedure, and run the standard matching agent/updater installer with a new
pairing. Do not copy just the unprivileged agent binary or pretend an old
updater accepted the action. If exact ownership is unclear, stop and inspect
the original installation instead of blanket-deleting it. No automatic SSH fallback is used.
If cleanup completed but the receipt could not reach Thelyn, the host
keeps only a root-owned signed receipt outbox (no private key) with the
explicit retry command printed by the worker and displayed in Thelyn.
Replay it after network restoration; the outbox deletes itself on
acknowledgment. If ownership has changed, cleanup refuses rather than
deleting unrelated files; review the reported host-local condition.

## Isolated release acceptance

Install the signed candidate agent and updater on a sacrificial Linux VM
through the standard one-command flow; confirm real service-status
operations. Put an unrelated sentinel outside the agent tree. Trigger
uninstall using the CE Web operator. Verify the transient unit completes,
the three installer-created systemd unit files and enablement are gone,
`/opt/homelab-commander-agent` and `/var/lib/homelab-commander-agent`
are absent, the installer-created account is absent (pre-existing account
untouched), unrelated sentinel unchanged, central History retained, and
the roster and automatic alias absent. For an offline case disconnect before
requesting; ensure the state remains pending and use the exact local command
on this same VM after connectivity is restored. Do not exercise on a
production host.
