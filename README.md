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

## Watch the demo

See Thelyn diagnose and recover a Nextcloud outage in an isolated test (61 seconds). The chat is reconstructed from verified MCP operations.



https://github.com/user-attachments/assets/cc2f3fac-6522-411a-a644-d15fb73ea8b9



## Screenshots

These screenshots show a fresh example installation, not production infrastructure.

![Thelyn overview dashboard](assets/screenshots/dashboard.png)

![Thelyn InfraScan inventory](assets/screenshots/infrastructure.png)

![Thelyn MCP settings and credential storage](assets/screenshots/mcp-settings.png)

## New to Thelyn?

### Install from GitHub Container Registry (recommended)

Install **Thelyn Community v1.1.0** on a fresh Linux amd64 host with Git, Python 3.11+, Docker Engine, Docker Compose and sudo/root access. The official images are public: no GitHub account, registry login or local image build is needed.

First [verify the signed release evidence](docs/QUICKSTART.md#verify-the-published-release). Then run the following commands on your installation host (stop if any command fails):

```sh
(
set -e
git clone --branch v1.1.0 --depth 1 https://github.com/borle89/thelyn.git
cd thelyn
test "$(git rev-parse HEAD)" = "$(python3 -c 'import json; print(json.load(open("../thelyn-release-1.1.0/release-evidence.json"))["source"]["commit"])')"

CORE="ghcr.io/borle89/thelyn@$(python3 -c 'import json; print(next(i["digest"] for i in json.load(open("../thelyn-release-1.1.0/release-evidence.json"))["images"] if i["component"]=="core"))')"
HTTP="ghcr.io/borle89/thelyn@$(python3 -c 'import json; print(next(i["digest"] for i in json.load(open("../thelyn-release-1.1.0/release-evidence.json"))["images"] if i["component"]=="http"))')"
sudo docker pull "$CORE"
sudo docker pull "$HTTP"
sudo python3 scripts/install_ce.py /opt/thelyn \
  --core-image "$CORE" --http-image "$HTTP" --local-docker
)
```

The installer starts the Web UI, authenticated MCP and persistent services, verifies readiness and prints a one-time setup password in your terminal. The installer prints the selected LAN Web address and separate MCP address. The default HTTP mode supports direct browser sign-in on the selected LAN address. Use a trusted network or the documented SSH tunnel; choose the HTTPS mode with a trusted reverse proxy for browser push notifications. See the [Web access setup](docs/QUICKSTART.md#3-generate-a-one-time-password-and-sign-in).

`--local-docker` connects the installation host as your first Docker target and gives Core access to its Docker daemon. Omit it if you only want to connect remote targets. This is a fresh installation; follow the existing update workflow for an installed instance.

### Build from source instead

Prefer to build locally, or are you evaluating source changes? The [source-build quickstart](docs/QUICKSTART.md#build-from-source) uses the same installer without the image arguments. See the [CE operator guide](docs/CE-USER-GUIDE.md) for the interface and [AI client connections](docs/CE-AI-CLIENTS.md) for supported assistants.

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

Thelyn is currently developed by the project team. Public pull requests are limited to repository collaborators. Bug reports, feature requests, questions and feedback are welcome through [GitHub Issues](https://github.com/borle89/thelyn/issues). Please see [CONTRIBUTING.md](CONTRIBUTING.md) for details.

- [Changelog](CHANGELOG.md)
- [Compatibility and supported environments](docs/COMPATIBILITY.md)
- [Security and vulnerability reporting](SECURITY.md)
- [Contributing and support](CONTRIBUTING.md)
- [Community Edition roadmap and progress](https://github.com/users/borle89/projects/1) · [Release milestones](https://github.com/borle89/thelyn/milestones)
- [Release evidence, signatures and SBOMs](docs/RELEASE-EVIDENCE.md)

## Support Thelyn

If Thelyn helps you manage your infrastructure, you can support its continued development with a voluntary contribution on Ko-fi. Contributions are optional and do not unlock or restrict Community Edition features.

[![Support Thelyn on Ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/thelyn)

## License

Community Edition source is licensed under the GNU Affero General Public License, version 3 only (AGPL-3.0-only). See [LICENSE](LICENSE).

## Development

See the [development guide](docs/DEVELOPMENT.md) for local tests and the source map.
