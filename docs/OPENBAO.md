# Optional OpenBao credential storage

Thelyn supports an operator-managed OpenBao service with KV v2 as an
optional credential backend. The optional Compose service runs separately
with persistent storage and a TLS endpoint visible to Thelyn; do not require
an exposed host port. No AI or MCP is required for initialization, unseal,
rotation, backups, or recovery. Pin an OpenBao version and maintain protected backups of its persistent state.

Thelyn also accepts its existing mounted JSON configuration. An optional
credential reference uses the following example configuration:

    {
      "credentials": {"legacy": "/run/secrets/legacy"},
      "vault": {
        "url": "https://vault.example.invalid",
        "auth_token_file": "/run/secrets/commander-vault-client",
        "mount": "secret",
        "references": {"gitea": "commander/gitea"}
      }
    }

Each selected KV v2 record has the field token. The Thelyn bootstrap token
is supplied via a protected file, not through MCP arguments or environment.
The deployment operator grants the client read access to its referenced KV
paths. Thelyn adds no policy view, permission workflow or secret-returning
tools. Lookup happens on demand, so rotation affects the next lookup without
a cache invalidation protocol. Values, raw errors, and raw bodies are never
logged by this client. Vault failure affects only configured Vault references;
legacy file credentials and recovery remain independent. Do not silently use
a different token for the same name on error.

API reference: https://openbao.org/docs/secrets/kv/kv-v2/

### Optional Compose service

Use the base file first so Compose resolves the default Vault paths under
`packaging/vault`, and set `COMMANDER_VAULT_IMAGE` plus the standard MCP inputs:

    docker compose -f packaging/compose.mcp.yaml -f packaging/vault/compose.yaml up -d vault

For a separate deployment directory, set `COMMANDER_VAULT_CONFIG_DIR` to an
absolute path containing `commander.json` and `tls/`. Put the Vault-only
certificate and private key there as `tls/server.pem` and `tls/server-key.pem`,
readable by the Vault runtime user. Give Thelyn the public CA separately.
The default endpoint is `https://vault:8200` on the Compose network; no host
port is published. The operator initializes and unseals OpenBao with its CLI
and initializes KV v2. The named volume preserves Raft data across restarts.

## Optional operator-managed OpenBao

The MCP settings page can configure a KV v2 service independently of the
legacy file-backed credential mapping. Enter the HTTPS address, access
token, KV mount and dedicated path prefix. TLS certificate verification and
the existing no-redirect behaviour remain enabled. The connection test
checks the configured token's read/create/update capabilities without
creating a probe secret. For TLS configuration, certificate renewal and supported storage settings, see the [operator guide](CE-USER-GUIDE.md#optional-openbao-credential-storage). A suitable OpenBao policy is:

    path "secret/data/thelyn/*" {
      capabilities = ["create", "update", "read"]
    }

The token should have the standard self-capabilities endpoint permission
(supplied by the default policy). Save credentials under a reference name;
Thelyn stores the token field at that scoped KV path and uses the existing
credential reference during authenticated requests. Existing file and
explicit legacy vault references retain precedence. Updating a managed
secret preserves unrelated fields and uses KV check-and-set to detect
concurrent changes. The access token is private local configuration and is
never rendered back into the browser. Disabling OpenBao has no effect on
the existing file-backed configuration and does not migrate or delete
secrets.

The MCP response boundary masks known local credential values and values
resolved from OpenBao during that request, including structured results and
recognized base64 file-transfer payloads. This is an accidental-disclosure
precaution, not a guarantee against deliberately transformed output or an
arbitrary privileged shell. It does not change remote files, privilege
settings, or foreign applications' credential storage. Unknown credentials
and OpenBao secrets that were never resolved are outside the known-value
filter.
