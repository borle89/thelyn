<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/thelyn-logo-en-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/brand/thelyn-logo-en.png">
    <img alt="Thelyn — Infrastructure Operations" src="assets/brand/thelyn-logo-en.png" width="360">
  </picture>
</p>

# Thelyn Community

**Infrastructure Operations**

Thelyn is a self-hosted infrastructure operations tool for a single server or a fleet. Community Edition connects supported Linux hosts, Docker and Proxmox systems, and configured APIs. It provides inventory, manual diagnosis, deliberate updates, policy, approvals and operation evidence through one Web interface and MCP. You do not need an AI assistant to operate Thelyn. The Web UI and MCP service are separate entry points.

## Why Thelyn exists

Thelyn started with a simple idea: to give AI assistants a flexible administration interface without artificial limitations. As someone who spends a lot of time on the road, I wanted to stay in control of my infrastructure even when I was away from my computer. What began as a personal solution grew into an infrastructure operations platform with far greater potential than I initially imagined.

## Screenshots

These screenshots show a fresh example installation, not production infrastructure.

![Thelyn overview dashboard](assets/screenshots/dashboard.png)

![Thelyn InfraScan inventory](assets/screenshots/infrastructure.png)

![Thelyn MCP settings and credential storage](assets/screenshots/mcp-settings.png)

## New to Thelyn?

Start with the [Docker Compose quickstart](docs/QUICKSTART.md). It installs the combined Web UI, authenticated MCP and shared operator state on a supported Docker host, then guides you to your first browser login and a connected target. You do not need Docker, Proxmox, and SSH targets all at once.

Read the [page-by-page CE operator guide](docs/CE-USER-GUIDE.md) for user workflows, and [AI client connections](docs/CE-AI-CLIENTS.md) to connect supported clients.

You need a Linux machine with Docker and Compose, plus access to the source code. The quickstart builds the image from your checkout. For a published release, use its verified matching Core and HTTP container images instead of building locally. See [container releases](docs/CONTAINER-RELEASE.md) for image references and [release evidence](docs/RELEASE-EVIDENCE.md) for verification. The source-build route does not require a separate package-registry login.

## Choose how to connect

- **Web interface:** first-time setup, infrastructure, and operator pages. See [web interface setup](docs/WEB-UI.md).
- **Local stdio MCP (development/CLI):** the client starts the existing Core on the same machine. This opens no network port. See [local MCP startup](docs/INTEGRATIONS-AND-MCP.md#start-mcp-locally).
- **Network MCP:** a client connects to the configured reachable Thelyn address at `/mcp`. A LAN/VPN address is sufficient for compatible local clients; cloud clients need connectivity from the cloud. See [network access](docs/HTTPS.md) and [named AI-client setup](docs/CE-AI-CLIENTS.md).

Tailscale is optional. The quickstart web interface is initially reachable only from the Docker host. To use a browser on another device, the quickstart shows how to connect through an SSH tunnel. No public domain is needed.

## Connect your first system

- [Check Docker](docs/QUICKSTART.md#check-docker-as-your-first-target)
- [Manage Proxmox](docs/INTEGRATIONS-AND-MCP.md#manage-proxmox)
- [Connect a Linux host over SSH](docs/INTEGRATIONS-AND-MCP.md#connect-a-linux-host-with-a-dedicated-thelyn-ssh-key)
- [Diagnose connected systems](docs/INTEGRATIONS-AND-MCP.md#diagnose-connected-systems)
- [All MCP and integration examples](docs/INTEGRATIONS-AND-MCP.md)
- [Compact AI-client guide](docs/ai/README.md)

## Operations and recovery

- [Central rules and approvals](docs/CE-POLICY-WEB.md)
- [Manual diagnosis](docs/TRIAGE.md)
- [Host package updates](docs/TUNE-PACKAGE-CHECK.md) and [Docker image updates](docs/TUNE-DOCKER-CHECK.md)
- [Incoming webhooks](docs/WEBHOOKS.md) and [outgoing event catalogue](docs/OUTGOING-WEBHOOKS.md)
- [Audit log and approval history](docs/WEB-OPERATIONS.md)
- [Back up before updating](docs/QUICKSTART.md#back-up-before-updating) and [choose the appropriate recovery path](docs/PACKAGE-RECOVERY.md)

Start on a test instance. Do not copy example credentials or use a production system as your first target. Available actions depend on the target connection and its permissions.

This source tree contains the Community Edition. See [container release and installation status](docs/CONTAINER-RELEASE.md).

### Standalone outbound Host Agent

The Go Host Agent initiates its connection to the gateway, an alternative
to the existing SSH path rather than a replacement. Run it as a native
Linux service inside the intended target OS using the one-time generated
installer. Read-only health, supported profiles, service operations and
manual updates depend on the actual installed compatible version and
server policy. A connected agent is not proof every operation works.
See [Host Agent notes](hostagent/README.md) and [operator installation guidance](docs/CE-USER-GUIDE.md#install-a-host-agent).

## Release discovery

See [hourly release checks for Thelyn and Host Agents](docs/RELEASE-CHECK.md).

## Project information

- [Changelog](CHANGELOG.md)
- [Compatibility and supported environments](docs/COMPATIBILITY.md)
- [Security and vulnerability reporting](SECURITY.md)
- [Contributing and support](CONTRIBUTING.md)
- [Release evidence, signatures and SBOMs](docs/RELEASE-EVIDENCE.md)

## Support Thelyn

If Thelyn helps you manage your infrastructure, you can support its continued development with a voluntary contribution on Ko-fi. Contributions are optional and do not unlock or restrict Community Edition features.

[![Support Thelyn on Ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/thelyn)

## License

Community Edition source is licensed under the GNU Affero General Public License, version 3 only (AGPL-3.0-only). See [LICENSE](LICENSE).
