# Changelog

This file records user-visible changes. Published versions are identified by their GitHub release and corresponding source tag. The release notes list installation or migration steps and known limitations where applicable.

## 1.1.1-rc.3 — Release candidate

- Thelyn updates shows an explicit Update button beside a confirmed newer public release in the selected channel and links directly to the release changelog.
- Standard Community installations use the existing self-update queue and an independent installation-host worker to update the matching Core and HTTP images, confirm readiness, and restore the previous deployment if the switch fails. Changing the channel never installs an update.
- Added a [manual upgrade guide](docs/UPGRADE.md) for existing installations without an Update button.
- This is a pre-release for testing, not a Stable release.

## 1.1.1-rc.2 — Release candidate

- Standardized Thelyn product names, installation labels, command aliases and release asset naming while retaining compatibility with existing installations and updates.
- Configured REST resources can upload files and optional text form fields using multipart requests. Existing JSON requests, authentication and API write policy are unchanged.
- This is a pre-release for testing, not a Stable release.

## 1.1.1-rc.1 — Release candidate

- Tune groups package update candidates by observed origin and displays counts and expandable package details, retaining complete pagination.
- InfraScan reports staged progress without presenting later page-local counts as complete source counts.
- Refactored the Web interface, host access, Agent installer, policy/execution, Docker and inventory modules into smaller responsibilities without intentionally changing operator behavior.
- Added a developer guide for navigating the source and running targeted tests.
- Choose an API connection type first (REST, SOAP, WebSocket or FRITZ!Box TR-064); only the selected setup form is shown.
- Fixed managed SSH host and LXC/QEMU command responses being rejected above the old 8 KiB transport limit; oversized replies now report an unconfirmed outcome with explicit error details rather than a generic host failure.
- This is a pre-release for testing, not a Stable release.

## 1.1.0 — 2026-12-28

- Browser notifications: optional Web Push contact URI, explicit enabled/disabled status, direct Approve and Deny actions on supporting browsers, and a fallback link to the exact approval card.
- Standard upgrade helper migrates existing 1.0.x Web Compose settings without replacing operator data, credentials or policy.
- Choose HTTP or HTTPS Web access at installation. Direct HTTP sign-in works on a trusted LAN; HTTPS enables browser push and has an in-app setup guide.
- Named AI integrations appear in approvals, audit and History without exposing raw actor identifiers in normal display; clearer copyable MCP configuration and client-specific setup guidance.
- Monitoring event retention is configurable (30 days by default); expired receipt gaps remain visible to History.
- More resilient inventory and diagnostics when individual connected devices fail; improved host-agent onboarding, API protocol examples and mobile setup.
- Consistent original Thelyn brand arrows for collapsible sections.
- Host Agent binaries remain independently versioned at v0.2.1.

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

See the [installation and upgrade documentation](docs/CONTAINER-RELEASE.md) for supported release paths and limitations. The corresponding published GitHub release identifies the approved source and artifacts.
