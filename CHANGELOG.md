# Changelog

This file records user-visible changes. Published versions are identified by their GitHub release and corresponding source tag. The release notes list installation or migration steps and known limitations where applicable.

## 1.0.3 — 2026-12-28

- Fix Host Agent installation and repair downloads from GitHub Releases by following HTTPS redirects while retaining exact SHA-256 verification. HTTP redirects remain prohibited.
- Host Agent binaries remain independently versioned at v0.2.1; no Agent binary change.

## 1.0.2 — 2026-12-28

- Standard installation selects a LAN listener for Web and MCP on separate ports, with explicit address override.
- Improved shared policy and approval display, plus actual structured operation routing across supported API, managed SSH and native Agent transports.
- Expanded Docker, Compose and Proxmox operation coverage with readback, file creation/modification policy distinction, and explicit transport selection.
- Tune supports managed SSH package jobs, complete candidate and result paging, and regular repair of older Host Agent installations with matching updater and worker units.
- Fixed structured package action validation, remote volume removal validation and file operation discovery.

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
