# Thelyn Web: shared data and Host Agents

The Web operator signs in through the existing Pocket ID flow and lands on the dashboard. The left navigation contains Start, API targets, Webhooks, MCP, Infrastructure, and Settings. InfraScan and Host Agents are separate views. The Users setting describes the existing login; it does not add a separate user database or roles.

## Read the already-configured Thelyn's infrastructure

For deployments with a separate Web container, mount the existing protected shared state directory into the Core HTTP service and the Web UI under the same container path. Set `HOMELAB_COMMANDER_WEB_CORE_SOCKET` to an absolute path in that shared state directory in both services, e.g. `/agent-share/state/web-core.sock`. The two services should run under their existing shared UID. Core creates the local socket, and Web uses it for the existing catalog and Web-readable operations, including InfraScan. It does not open a new HTTP port or copy the configured Docker/Proxmox credentials into Web. Web still uses the existing operator session.

A combined/legacy installation can leave the variable unset and use its locally configured Web discovery as before. If the socket is selected but unavailable, Web does not invent an inventory result.

## Host Agents

Gateway inventories enrolled agents using its existing registry, queries its authenticated sessions for their reported versions, and checks the distribution-defined public release catalog once per hour and uses the selected Stable or Beta channel. A configured private repository source is used only in builds without a distribution-owned public release identity; it cannot override this 1.0.0 distribution. The check reads release metadata only and never downloads or activates an update. "Check now" uses the same shared check, on demand.

The Web table shows offline agents without pretending their current version has been verified. A version last seen in this Gateway session can be shown when offline. An Update button is offered only for a connected agent with a strictly newer matching release in a fresh catalog. The button uses the existing manually started update and the same job status. It never schedules a background install. The new view has no manual agent ID or version entry; the pre-existing exact-version support remains available to operators using the existing explicit operation.
