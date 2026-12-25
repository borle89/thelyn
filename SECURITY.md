# Security policy

Thelyn can administer infrastructure. Treat the installation, its operating-system accounts, agent identities, credentials, data directory and configured target permissions as sensitive.

## Reporting a vulnerability

Use the repository's **Security → Report a vulnerability** option when private vulnerability reporting is enabled. Do not publish exploitation details, credentials, tokens, private keys or real infrastructure configuration in a public issue or pull request. If private reporting is unavailable, open a public issue asking for a private reporting channel without including the sensitive details.

Include the affected release or source commit, relevant deployment type, a minimal reproduction using synthetic data, the potential impact, and any known workaround. Redact logs and configuration before sharing.

Public **Issues** are intended for non-sensitive bugs, questions, support and feature suggestions.

## Deployment and updates

- Start with the [installation quickstart](docs/QUICKSTART.md). Keep your operating system, container runtime, Thelyn and Agents updated.
- Review [network access](docs/HTTPS.md), [policy](docs/CE-USER-GUIDE.md) and [credential storage](docs/OPENBAO.md). Grant only the access your intended operations need.
- TLS authenticates the connection; policy controls actions. Neither replaces sensible host permissions and isolated credentials.
- Before updating, create and verify a restorable backup. See [recovery](docs/PACKAGE-RECOVERY.md).
- Verify official release artifacts using the [release evidence](docs/RELEASE-EVIDENCE.md) and published instructions.

Supported release versions and specific security fixes will be identified in the published release notes and advisories. This policy does not promise a response time or ongoing support for every historical version.
