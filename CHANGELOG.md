# Changelog

This file records user-visible changes. Published versions are identified by their GitHub release and corresponding source tag. The release notes list installation or migration steps and known limitations where applicable.

## 1.0.1 — 2026-12-26

### Fixed

- Local sign-in now keeps the login form visible and shows a red, localized error message above the fields when the username or password is incorrect. Authentication behaviour is unchanged.

## 1.0.0 — initial Community release

- Self-hosted Web interface and authenticated MCP for infrastructure operations.
- Inventory and connected targets for Linux, Docker, Proxmox and configured API services.
- SSH and optional outbound Linux Host Agent, with centrally managed operation policy and audit evidence.
- Manual diagnosis, package and container update checks, and documented backup, recovery and uninstall workflows.
- Credential storage with optional OpenBao KV v2 integration; TLS verification with standard trust or an explicitly configured CA.
- REST, SOAP 1.1 and JSON WebSocket API targets, incoming and outgoing webhooks, and documented client setup.
- Desktop and mobile Web interface, including light and dark themes.

See [supported environments and scope](docs/COMPATIBILITY.md) for boundaries. The corresponding published GitHub release identifies the approved source and artifacts.
