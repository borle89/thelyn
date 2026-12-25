# Supported environments and feature scope

This page summarizes the Community source. It is not a claim that every operating-system, hardware, provider or version combination has been tested. Release notes identify the specific environments tested.

## Installation and access

- Standard deployment: Linux with Python 3.11 or newer, Docker Engine and Docker Compose. The independent uninstall worker requires a systemd Linux host and root-owned Docker installation. [Quickstart](QUICKSTART.md)
- Web interface: local access, SSH tunnel or an appropriately secured reachable endpoint. Network MCP uses its configured HTTP(S) endpoint; local stdio is a separate client entry point. [Web setup](WEB-UI.md), [HTTPS](HTTPS.md)
- An AI provider account is not required for normal Web operation. AI client connectivity depends on the client and network route. [AI clients](CE-AI-CLIENTS.md)

## Target types

- Linux via configured SSH or a compatible enrolled outbound Go Host Agent. Available actions depend on its actual operating-system privileges, capabilities and central policy. A connected Agent does not establish that every action is supported. [Host Agent](HOST-AGENT.md)
- Docker/Compose and Proxmox via configured supported targets. [Integrations](INTEGRATIONS-AND-MCP.md)
- Named REST, SOAP 1.1 and JSON WebSocket API operations; dedicated FRITZ!Box TR-064 integration. SOAP 1.2 and automatic WSDL generation are not supported by the SOAP adapter. [API protocols](API-PROTOCOLS.md), [FRITZ!Box](FRITZ-TR064.md)
- Configured Gitea integration. [Gitea](GITEA.md)

## Operator workflows

- Inventory, manual diagnosis, explicit update checks and operator-initiated changes, policy, approvals and audit history. Automatic maintenance scheduling is not part of this source.
- Backup, recovery and uninstall are documented workflows, not a guarantee of automatic recovery for every service or failure.
- Internal credential storage or optional OpenBao KV v2; use trusted HTTPS or a deliberately configured public CA/server certificate for OpenBao. [OpenBao](OPENBAO.md)
- Incoming and outgoing webhooks support documented event and payload formats. [Webhooks](WEBHOOKS.md), [Outgoing events](OUTGOING-WEBHOOKS.md)

Discover a target's actual available operations before invoking them. Unknown, unsupported, stale and unconfirmed results are not success. Do not interpret undocumented platforms or protocols as supported merely because a generic shell or API connection exists.
