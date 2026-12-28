# CE named AI-client identity registry

The standard packaged shared-state startup now activates the registry and central policy as described in [CE policy startup](CE-POLICY-STARTUP.md). The optional strict migration path described below remains available; standard startup preserves previously verified unmapped OAuth clients without reviving explicitly revoked mappings.

## External AI client connection

An external client such as Claude or Codex connects **to Thelyn as an MCP
client**. Thelyn does not call either AI provider on the client's behalf,
and no provider API key belongs in Thelyn. The client's own account/subscription
login or API-billed mode is independent of its MCP authentication against
Thelyn. A client must support the relevant remote MCP transport and
credential configuration; actual product-specific compatibility for both
billing modes must be tested before it is advertised.

The installation exposes the Streamable HTTP MCP endpoint at `/mcp`; configure the client with its reachable HTTPS address. Both external credential modes
operate against the existing six MCP tools and the central CE policy:

- **Named Thelyn bearer token:** create a named CLI token in the existing
  operator Web session at `/operator/ai-clients`. Configure that client with
  the HTTPS MCP URL and `Authorization: Bearer <Thelyn token>`. The token
  is shown once; rotation and revocation are in the same page. This is a
  Thelyn credential, not an AI-provider API key.
- **Verified external OAuth token:** configure an OIDC issuer, resource,
  audience/client ID and scopes as described in [HTTPS OAuth setup](HTTPS-OIDC.md).
  Thelyn verifies an access token issued by that configured provider and can
  map an exact verified issuer/client/subject tuple to a named client. This
  is existing token validation and mapping, **not an automatic interactive
  MCP OAuth login flow**. The currently packaged HTTP transport answers an
  unauthenticated request with a Bearer challenge; it does not yet expose
  MCP protected-resource discovery metadata. Provider/client registration,
  authorization flow and client-specific login interoperability therefore
  require separate work and verification. Do not describe a working
  external account-login integration based on signed-token fixtures alone.

The reusable packaged HTTP compatibility test runs the real Web and MCP
entrypoints behind one isolated shared reverse proxy. It proves native
Web account sign-in, creation of a named Thelyn token, MCP initialization,
listing exactly the six tools, a real isolated read, token rotation and
revocation, and the original legacy-bearer approval flow. The distinct
signed-token OAuth tests use a synthetic issuer/identity. They do not prove
actual Claude/Codex service interoperability or any provider billing mode.

## Choose and verify an address

In **MCP settings**, the local and optional public URLs are setup metadata:
enter the address of the existing endpoint as seen from the client, including
its actual port and `/mcp`. Saving an address does not configure a listener,
DNS, TLS, a proxy, or network access and does not check reachability. A CLI
on the same machine may use a reachable local address; another machine needs
an address reachable from that machine. Cloud-hosted ChatGPT or Claude
connectors need an address reachable from their service, with appropriate TLS.
A loopback address always refers to the machine making the connection.

For clients using named bearer authentication, create a separate Thelyn
token and keep it in the client's supported private credential mechanism.
For the existing external OAuth validation path, configure and verify the
issuer/client/subject mapping instead. First check the client reports
its configured MCP connection, then initialize and list the six tools, and
finally request read-only operation discovery. An enabled configuration, a
stored URL, or an HTTP authentication challenge alone does not establish a
working connection. If connection fails, check the exact URL and reachability,
TLS trust, and Thelyn token separately from the client's account sign-in.
A provider subscription or API billing arrangement is governed by that
provider and does not authenticate the client to Thelyn.

## Claude web and mobile without an Anthropic API key

For a personal Claude account, use the built-in custom remote MCP
connector. Claude supports a fixed bearer token as an alternative to
interactive OAuth; this is a Thelyn credential, not an Anthropic API key.
The [official Claude connector guide](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
describes the account options and current UI.

1. In Thelyn, create a named token client such as `claude`.
2. In Claude's connector settings, add a custom connector and enter the
   reachable `https://thelyn.example.com/mcp` URL.
3. Select API key authentication and select the Authorization Bearer header
   option. Paste the raw **Thelyn** token, not a provider API key and not
   the literal `Bearer` prefix (Claude adds it).
4. Confirm the connection and enable the connector in a new conversation.
   Ask for read-only operation discovery and verify that the six tools
   are returned. Existing central Thelyn policy applies to subsequent calls.

Remote connectors run from Anthropic's cloud, even on mobile or desktop.
The endpoint must be reachable by Claude via trusted HTTPS on standard
port 443, or an applicable supported private-network tunnel. A private
LAN address or a nonstandard port is not a suitable cloud connector URL.
Do not weaken TLS or change network access without operator approval.
Claude Code running locally can be configured independently with a
reachable HTTP transport and the named-token Authorization header.
A named Claude Chat client supports MCP initialization and read-only discovery. Compatibility can vary by account, device and billing mode; verify your own connection.


## ChatGPT without an AI-provider API key: private Site relay

A private ChatGPT Site can expose Thelyn's existing MCP tools through the
Site's own plugin. This is a separate, optional client connection; it
does not host Thelyn, replace its policy or require an OpenAI API key.
The operator uses their existing ChatGPT account. Availability of Sites
and plugin creation depends on the account/workspace. See the current
[OpenAI Site guide](https://help.openai.com/en/articles/20001339-creating-and-using-chatgpt-sites)
and [Site plugin guide](https://help.openai.com/en/articles/20001547-hosting-a-plugin-with-chatgpt-sites).

### Setup

1. Install Thelyn normally and complete its operator setup. Open
   **AI Clients** in the existing authenticated Web UI.
   Create one named Thelyn client, for example `chatgpt-site`. Keep the
   issued token private; it is shown once and can be rotated or revoked.
2. Determine the HTTPS address of the Thelyn MCP endpoint, for example
   `https://thelyn.example.com/mcp`. A cloud-hosted Site must actually be
   able to reach it with valid TLS. A loopback or LAN-only address does
   not work from a cloud relay unless a supported private network
   connection is already configured. Do not expose a server, open ports
   or disable TLS verification just to make this step work.
3. In ChatGPT, create a **private** Site with MCP tools, using the
   prompt below. The Site is a small server-side adapter for the existing
   authenticated Thelyn MCP endpoint. Do not make it public or reuse one
   operator's token for unrelated visitors.
4. Configure the upstream URL and the named Thelyn token using a
   supported private server-side secret/configuration mechanism for the
   Site. Never put the token in a prompt, static HTML, browser JavaScript,
   source repository, URL or logs. If a secure configuration mechanism
   is not available, leave the relay unconfigured instead of embedding
   the token. The relay uses `Authorization: Bearer <Thelyn token>` for
   upstream requests; ChatGPT's Site login and this upstream credential
   are distinct.
5. Publish the Site privately and use the plugin created by that
   publication. Under **Plugins → Personal → Created by you**, open the
   Site's plugin and install or connect it if necessary. Open a new
   ChatGPT conversation if the newly published tools are not listed yet.
6. Select the plugin and ask it to discover Thelyn's available operations
   and describe the configured targets. It should connect to the upstream
   server, initialize MCP, list the six generic tools, and perform a real
   read-only discovery call. Merely loading the Site page, or receiving
   HTTP 401 from the upstream URL, does not prove a working connection.
   Confirm that the discovered tools match the running Thelyn version.

### Copyable Site creation prompt

```text
Create a private ChatGPT Site with a server-side MCP plugin that connects
to my existing Thelyn Community server using Streamable HTTP MCP.
The upstream URL is https://thelyn.example.com/mcp; make it configurable.
Use a private server-side setting for my named Thelyn bearer token.
Do not place credentials in the prompt, browser, source, or logs.

Expose a read-only commander_catalog tool that performs actual MCP
initialization and lists the upstream tools and schemas, and a
commander_call tool that forwards the selected tool name and exact
arguments to the authenticated upstream MCP server. Preserve the actual
tool result and error, including approval-required or unavailable-target
responses. Do not invent actions, credentials, or target names.

Thelyn exposes exactly six generic tools: operation_discover,
operation_query, operation_execute, operation_job, operation_transfer
and operation_configure. The relay must not add another action/policy
mechanism, auto-approve requests, or grant access to the underlying host.
Keep the Site private, show only a minimal connection status page,
and verify with an actual read-only discovery call before claiming success.
```

If the upstream server responds with 401, check the exact endpoint,
token, and named identity in Thelyn before retrying. Distinguish a Site
plugin sign-in problem from an upstream MCP authentication failure and
from an unavailable Host Agent. For a timeout or 502, read the
[diagnosis guide](ai/diagnosis.md); do not repeat an uncertain write.
Rotate or revoke the named token in Thelyn if the Site is removed.
Existing Thelyn policy and operator approvals still apply.

The direct custom-MCP connection in ChatGPT is a different route; it
requires compatible interactive OAuth discovery for a protected server
([OpenAI connection guide](https://developers.openai.com/plugins/deploy/connect-chatgpt)).
A private Site relay using a named token is an alternative to direct interactive OAuth. It does not establish general direct OAuth compatibility. Verify the Site connection using the documented read-only discovery and query.


Named external client identities support CLI tokens and configured remote OAuth. Each client is configured independently; legacy credentials and browser login are not automatically changed.

The shared PolicyRuntime owns ai-clients.sqlite3 alongside existing
policy.sqlite3 and approvals.sqlite3. The trusted operator can create a
named static CLI token client, rotate its token, explicitly revoke it,
or register an exact remote OAuth issuer/client/subject mapping. The
registry stores a stable random client id, display label, type, active
flag, a SHA-256 verifier of randomly generated high-entropy static token
(not plaintext), or exact OAuth identity tuple. Creation/rotation returns
the token once, never list/retrieval. Rotation keeps client identity but
invalidates the previous token; revocation disables further authentication
and queued continuations for that identity. Re-registering a revoked
OAuth tuple creates a different identity, never revives old consent.
No automatic expiry limit or unrelated policy requirement is introduced.

The authenticated Web AI-clients page uses the existing operator session. It uses the existing CSRF validation;
creation/rotation response shows token once (no-store), following GET
shows only metadata. CLI clients use the HTTPS MCP endpoint with an Authorization: Bearer token header. The client-specific setup and interoperability acceptance for a particular installed client are separate operator checks. Remote mapping requires the precise issuer,
configured OAuth client and verified subject; signature, scopes,
resource audience and expiry are still checked by the existing verifier.
The operator explicitly registers that mapping; an unverified claim or
client-supplied role never selects it. No second browser login.

## Trusted routing and compatibility

The normal legacy shared bearer and old OIDC configuration are unchanged
when no registered-client runtime is explicitly selected. Optional
`serve(..., policy_runtime=runtime, registered_clients=True)` binds the
registry and verified actor route; CLI token authentication maps to the
stable external Actor and the existing six-tool operation policy.
Verified OIDC maps exact issuer/client/subject to an active registered
actor, retaining existing OAuth execution-scope distinctions. In this
explicit migration mode an unmapped/revoked OAuth identity is denied
instead of falling back to a legacy identity; register the intended
existing OAuth clients before selecting the mode. Legacy shared bearer
remains the explicit compatibility path, never promoted to a human
operator. Deployment-specific migration of legacy credentials and identity routing must be completed before selecting the registered-client runtime for an existing installation. This strict migration mode is distinct from the standard startup compatibility path described above.

Static-token clients use identity-bound stateless HTTP proxy children,
not shared legacy sessions. The Core child checks active registry
state again before starting. The trusted approval worker checks registry
state before launch; stable active static clients may continue an approved
original request even across a bridge restart without another AI request.
OAuth actors require a current verified token lease; expiry or bridge
restart waits for verified reauthentication, and revocation prevents
further continuation even before lease expiry. Individual provider
actions already admitted/executing are not forcibly cancelled by a token
rotation or revocation; no automatic replay. There is one shared semantic
approval queue, no extra approval mechanism. Previously pending approved
requests of a revoked identity remain unexecuted, expire normally and
are not reassigned.

## Compatibility and migration

When migrating existing shared bearer credentials, verify trusted startup, account identity mapping, target/provider routing, approval continuation and operator access before retiring the legacy path. The available client capabilities depend on the deployed runtime and configured identity. The test suite uses isolated fixtures; it does not certify every provider account or production deployment.

## Command-line clients: Codex and Claude Code

Create a distinct named token in Thelyn for each client. The URL can be
the local/VPN address with its actual port if that machine can reach it,
or the public HTTPS address. Local use does not require public exposure.
Use a trusted certificate or your already configured trust mechanism.

[Codex MCP configuration](https://developers.openai.com/codex/mcp):
in the user's private Codex configuration (for example
`~/.codex/config.toml`), add an entry; supply the Thelyn token in the
named environment variable before launching Codex:

```toml
[mcp_servers.thelyn]
url = "https://thelyn.example.com/mcp"
bearer_token_env_var = "THELYN_CODEX_TOKEN"
```

Check `codex mcp list` and ask Codex in a new session to discover the
six tools and inspect only the available operations. Do not overwrite
existing MCP entries. Token values must remain private.

[Claude Code MCP configuration](https://code.claude.com/docs/en/mcp):
use the HTTP transport and the named Thelyn token in the Authorization
header. Keep the token itself out of shell arguments and command history:
set THELYN_CLAUDE_TOKEN in the private environment used to launch Claude
Code, then add a configuration with a literal variable reference
(shell quoting below preserves the reference):

```sh
claude mcp add-json thelyn '{"type":"http","url":"https://thelyn.example.com/mcp","headers":{"Authorization":"Bearer ${THELYN_CLAUDE_TOKEN}"}}' --scope user
claude mcp list
```

Use a current Claude Code release with documented environment-variable
expansion in remote headers. The user-scoped configuration is private
and independent of project configuration; do not commit a token or a
secret-bearing file. A distinct named token variable belongs to Thelyn,
not the provider account. Within Claude Code use `/mcp` to check the connection, then
request the same read-only discovery. Local CLI setup does not require a
paid API key if the client's own subscription/login mode supports it.

Codex CLI and Claude Code support separately named Thelyn clients using the documented HTTP MCP connection and read-only discovery. Client-specific model-session and provider-billing behavior may vary; verify the selected login and transport.

## Google Antigravity and legacy Gemini CLI

Create a named token (one per client installation) and use Current Google
[Antigravity App/IDE/CLI MCP documentation](https://antigravity.google/docs/mcp/)
for the current configuration UI and file. In Antigravity App, open
Plugins > Installed > MCP Servers, Add MCP Server (+), Custom; give it
the reachable HTTPS URL, a name, and an extra Authorization header with
`Bearer <THELYN_TOKEN>`; the named token path does not require setting
up your own OAuth client. If the current layout hides custom MCP
settings, use the provider's corresponding software-engineering layout
or CLI. In Antigravity IDE, open the MCP Servers manager and edit raw
configuration. For app, IDE and CLI, merge the following object into the
private global `~/.gemini/config/mcp_config.json` instead of replacing
existing servers or committing a secret to a workspace:

```json
{
  "mcpServers": {
    "thelyn": {
      "serverUrl": "https://thelyn.example.com/mcp",
      "headers": {"Authorization": "Bearer <THELYN_TOKEN>"}
    }
  }
}
```

The remote connection uses Streamable HTTP; Antigravity's legacy
`httpUrl` and SSE keys are not supported. Alternatively, the documented CLI supports this command shape (the
protected configuration above avoids passing a real token in process
arguments; if you use the CLI flag, protect its value from shell history
and process inspection):

```sh
agy mcp add --type http -H "Authorization: Bearer ${THELYN_AGY_TOKEN}" thelyn https://thelyn.example.com/mcp
```

Open the Plugins/MCP server view or use `/mcp` in the CLI or `agy mcp list` in your shell and check
the named server. Request only discovery first. A local app/CLI can use
an installation address reachable on LAN/VPN; a remote agent running in
Google's cloud needs a route actually accessible from that agent. Do not
implicitly expose a local installation. Antigravity's own account and
permissions remain separate from the named Thelyn token.

For existing [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/)
installations, the remote HTTP field is different. In private user
settings, merge this entry:

```json
{
  "mcpServers": {
    "thelyn": {
      "httpUrl": "https://thelyn.example.com/mcp",
      "headers": {"Authorization": "Bearer <THELYN_TOKEN>"}
    }
  }
}
```

Use the client's MCP status view and read-only discovery to verify. Both
Google desktop/CLI paths are documented from provider specifications;
verify compatibility in your own client environment.

Google's [Gemini custom connected apps](https://support.google.com/gemini/answer/17209137)
are a separate web/mobile integration. As of December 23, 2026, Google
requires an eligible personal account, age 18+, US location, enabled
activity history and English; managed work/school accounts are excluded.
This is not a generally available option in Germany. When eligible,
the user enters an MCP URL in Gemini web settings and uses the
provider-supported authentication. Do not assume its interactive OAuth
flow accepts Thelyn's fixed token or is already interoperable. The
existing Thelyn OAuth mapping does not implement that login flow.
No region bypass or direct Gemini Chat acceptance is claimed.

## API billing: OpenAI, Anthropic and Google

The provider API key pays for/accesses the provider inference API. The
separate Thelyn credential authorizes calls to your own MCP endpoint.
Thelyn does not need your provider key. A provider-managed remote MCP
request must be able to reach the HTTPS endpoint; the local LAN URL
cannot be assumed reachable. Use only separately configured supported
private connectivity or a public route that you intentionally provide.
Provider tool approval settings do not replace Thelyn central policy.
The examples below use placeholders and discovery only, and are not
evidence of paid provider-side execution.

### OpenAI Responses API

Using the official [MCP tools guide](https://developers.openai.com/api/docs/guides/tools-connectors-mcp),
set the provider key outside the code and supply the named Thelyn token
as the MCP tool's raw authorization value. Choose a model permitted by
your API account.

```python
import os
from openai import OpenAI

response = OpenAI().responses.create(
    model=os.environ["OPENAI_MODEL"],
    input="List the Thelyn operations. Read-only discovery only.",
    tools=[{
        "type": "mcp",
        "server_label": "thelyn",
        "server_url": "https://thelyn.example.com/mcp",
        "authorization": os.environ["THELYN_OPENAI_TOKEN"],
        "allowed_tools": ["operation_discover"],
    }],
)
print(response.output_text)
```

If the provider requests an additional approval, follow its documented
approval continuation; do not conclude that Thelyn itself has approved
or executed a change.

### Anthropic Messages API

The [MCP connector specification](https://platform.claude.com/docs/en/agents-and-tools/mcp-connector)
requires matching server/toolset entries. For example, with the current
compatible beta header `mcp-client-2025-11-20`:

```python
import os
from anthropic import Anthropic

response = Anthropic().beta.messages.create(
    model=os.environ["ANTHROPIC_MODEL"],
    max_tokens=1024,
    messages=[{"role": "user", "content": "Discover Thelyn operations; do not modify anything."}],
    mcp_servers=[{
        "type": "url",
        "url": "https://thelyn.example.com/mcp",
        "name": "thelyn",
        "authorization_token": os.environ["THELYN_ANTHROPIC_TOKEN"],
    }],
    tools=[{
        "type": "mcp_toolset",
        "mcp_server_name": "thelyn",
        "default_config": {"enabled": False},
        "configs": {"operation_discover": {"enabled": True}},
    }],
    betas=["mcp-client-2025-11-20"],
)
print(response.content)
```

Choose the beta your platform supports and keep the SDK current. API
availability is distinct from Claude Chat and Claude Code account access.

### Google Gemini API, Antigravity agent

The [Antigravity agent via Gemini API](https://ai.google.dev/gemini-api/docs/antigravity-agent)
documents remote Streamable HTTP MCP via the Interactions API. This is a
provider API agent, not the Gemini Chat connected-app interface. Use the
agent identifier applicable to your account, and the Google GenAI SDK.

```python
import os
from google import genai

client = genai.Client(http_options={"api_version": "v1beta"})
interaction = client.interactions.create(
    agent=os.environ["GEMINI_AGENT"],
    input="Discover Thelyn operations only; make no changes.",
    environment="remote",
    tools=[{
        "type": "mcp_server",
        "name": "thelyn",
        "url": "https://thelyn.example.com/mcp",
        "headers": {"Authorization": "Bearer " + os.environ["THELYN_GOOGLE_TOKEN"]},
        "allowed_tools": ["operation_discover"],
    }],
)
print(interaction.output_text)
```

The actual provider model/agent selection, billing, eligibility and
remote access must be verified by users who have the applicable API
account. These three samples are API payload examples and are not paid
end-to-end acceptance evidence.

## What does Register remote OAuth identity mean?

This option maps a previously verified identity from an independently
configured OAuth provider to an AI-client name in Thelyn. It does not
create a provider, issue a token, start browser login or add a second
operator login. For ordinary named bearer token clients, do not use
this form. For a provider-backed identity enter:

- **Display name:** an operator-recognizable name, e.g. `research-cli`.
- **Issuer:** the exact issuer from the configured provider and validated
  token, e.g. `https://identity.example.com`.
- **Client ID:** the OAuth client registered with that issuer and
  accepted by the configured verifier, e.g. `example-client`.
- **Subject:** the exact stable subject of the verified token, e.g.
  `example-user-123`, not a guessed account email or role.

Obtain the values from the actual configured provider and its verified
claims; do not copy private raw tokens into the form or logs. See
[HTTPS OAuth setup](HTTPS-OIDC.md). Signature, expiry, scope and
audience checks continue to apply. Mapping is attribution and use of
the existing policy, not proof of interactive OAuth interoperability.
