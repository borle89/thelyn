# Optional OIDC catalog access

The HTTPS package keeps the existing operator credential. To let a separate reader
(such as a private Site) see the current catalog without sharing that credential,
enable the OIDC catalog lane at the Thelyn endpoint:

- `COMMANDER_HTTP_OIDC_ISSUER`: the provider's HTTPS issuer origin.
- `COMMANDER_HTTP_OIDC_RESOURCE`: the resource URI, e.g.
  `https://commander.example.net/mcp`.
- `COMMANDER_HTTP_OIDC_SCOPES`: required permission, e.g. `read:catalog`.
- `COMMANDER_HTTP_OIDC_CLIENT_ID`: ID of the dedicated OIDC client, not a secret.

Leave all four unset for the existing behavior. Use an OIDC provider issuing
RFC 9068 RS256 access tokens with the configured issuer, audience, scopes and
client ID. The HTTPS package verifies its configured provider; it does not
trust an issuer selected by the token. OAuth access is stateless and only permits
MCP initialization, ping, listing tools and the read-only `operation_discover` tool.
The existing operator bearer has its own separate MCP sessions and retains its
previous permissions. No identity-provider client secret belongs in Thelyn.

With Pocket ID, define a dedicated API and confidential client for the private
Site. Grant just the catalog permission to that client. The Site obtains an
access token for the exact resource URI. Store the client secret only in the
Site's server-side secret settings, never in source. Other RFC 9068 providers
can be configured using the same Thelyn variables; actual interoperability
must be tested before advertising support. This validates externally issued
tokens; it does not yet implement MCP protected-resource metadata or
automatic interactive client login discovery. An external AI client's own
subscription/account login or API-billed mode remains independent from
Thelyn's MCP authentication and does not require an AI-provider API key in
Thelyn.

The Site's tool list stays fixed. It fetches tool and provider definitions
from the current Thelyn catalog rather than packaging a copy of them.

## Optional tool execution

Set `COMMANDER_HTTP_OIDC_EXECUTE_SCOPE` to an additional API permission, such
as `commander:invoke`, only if the dedicated Site client should invoke
Thelyn tools. Grant that permission to the same confidential OAuth client;
there is no extra login or shared operator token. A token with the catalog
scope alone still cannot invoke tools besides `operation_discover`. A token with
both scopes can call registered tools, including write operations. Tool names
and arguments are validated by Thelyn and its configured policies; the
relay does not add another per-tool policy. The Site must stay private.
