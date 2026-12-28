# Native Thelyn web interface

**Installing for the first time?** Start with the [Compose quickstart](QUICKSTART.md). It shows how to generate a one-time setup password, choose your own operator password, and open the web interface locally. For the operator pages and daily workflow see the [CE user guide](CE-USER-GUIDE.md). This page covers additional configuration for an existing web service.

First-time setup with a one-time password and the existing credential-file login are separate deployment modes. The legacy target-header walkthrough below describes the credential-file mode, not a mandatory second login for a standard fresh CE installation. First-time setup does not require Pocket ID. The fresh CE operator target configuration is described in the [user guide](CE-USER-GUIDE.md#target-connection-workflow); exact final UI fields are under candidate acceptance.

The web interface runs separately from the MCP endpoint, using the same Thelyn image: `python -m homelab_commander.web_ui`. Optional settings are `HOMELAB_COMMANDER_WEB_HOST` (defaults to 127.0.0.1) and `HOMELAB_COMMANDER_WEB_PORT` (defaults to 8080). The `packaging/web-ui/compose.yaml` overlay does not publish a host port. For remote access, use an existing private HTTPS operator proxy rather than an unencrypted public listener.

When serving Web and MCP on one hostname, route the exact `/mcp` path to the MCP service and Web pages to the Web service. The `/mcp` URL is a protocol endpoint, not a browser page. Manage AI client identities in the corresponding operator page; see [AI-client connections](CE-AI-CLIENTS.md).

The overview, catalog, and existing read operations retain their permissions. The browser does not gain a general-purpose write-capable MCP endpoint.

## Edit target headers as an operator

1. Set `COMMANDER_HTTP_CREDENTIAL_FILE` for the web service to the **same** protected, read-only operator file used by the existing [Thelyn HTTPS endpoint](HTTPS.md). Do not put the credential value in the Compose configuration. The editor is disabled without the file in this mode.
2. Mount the existing REST target file (`HOMELAB_COMMANDER_REST_CONFIG`) or external MCP target file (`HOMELAB_COMMANDER_EXTERNAL_MCP_CONFIG`) into the web service. Atomic saves require the containing directory to be writable by the web service. A single read-only JSON mount is not enough. Thelyn and the web service use the same configuration.
3. In the overview, choose **Ziel-Header (Betreiber)** (Target headers, operator). In the browser prompt, sign in as `operator` using the existing Thelyn operator credential. Catalog or Pocket ID access does not replace this credential-file login.
4. Select an existing target and enter its headers. Ordinary values can be saved as text. For secrets, select **Geschützter Verweis** (Protected reference) and enter the name from Thelyn's credential configuration. A prefix such as `Bearer ` is optional. The form does not read back the stored credential values.

For `api_key` authentication, the name field shows `X-API-KEY` as a placeholder. Leave it empty to use the default, or enter a different name to override it. No API key header is generated automatically without a credential reference. Bearer authentication is unchanged.

Only the selected target's header fields are saved. The editor uses the file revision to detect concurrent changes. New MCP sessions read the changed configuration. Reconnect any existing sessions that need it.

## File format

Both target configurations accept these optional fields. This example uses API-key mode:

```json
{
  "api_key_header": "",
  "headers": {
    "X-Workspace": "dokumente",
    "X-Zweiter-Schluessel": {"credential_ref": "zweiter-api-key"}
  }
}
```

Add this fragment to the existing target and authentication fields. Header names must be unique within a target, regardless of letter case.


## Web UI access modes

Choose one browser access mode for a deployment. The standard fresh installer
writes `COMMANDER_WEB_ACCESS_MODE='http'` to its `.env` by default; pass
`--web-mode https` to select HTTPS. Compose passes this value as
`HOMELAB_COMMANDER_WEB_ACCESS_MODE`. Existing Compose deployments with the
value absent default to `https`, retaining Secure session cookies. Direct
non-Compose deployments can set `HOMELAB_COMMANDER_WEB_ACCESS_MODE` to `http`
or `https` and restart the Web service. HTTP mode allows normal HTTP sign-in,
but passwords and session data travel in cleartext. Use a trusted network or
an SSH tunnel. HTTPS mode expects a trusted TLS reverse proxy and uses Secure
cookies; the backend listener itself remains HTTP. Switching mode does not
create another listener or configure TLS.

To enable HTTPS on an existing **test** installation, first configure a trusted
reverse proxy to forward all paths to its existing Web listener. For example,
a private Caddy installation can use the following Caddyfile with a private DNS
name resolving to the host and a Web listener bound to loopback:

```caddyfile
thelyn.home.arpa {
    tls internal
    reverse_proxy 127.0.0.1:18544
}
```

Use the actual listener address and port from the deployment. Install Caddy's
local root certificate as a trusted CA on each browser device, and verify that
the HTTPS address opens without a certificate warning. Transfer the root
certificate only, never its private key. Follow your proxy's certificate renewal
and network access procedures. The in-app HTTPS setup at `/operator/web-push/https`
contains further Caddy and Android guidance.

For installations upgraded from 1.0.x, first run the [standard 1.1 upgrade helper](CONTAINER-RELEASE.md#upgrade-a-standard-installation-to-11) to migrate the installed Compose mapping.

Then update the installation's `.env`, replacing any existing
`COMMANDER_WEB_ACCESS_MODE` line with `COMMANDER_WEB_ACCESS_MODE='https'` (add
it if absent), and recreate the Web service from the installation directory:

```sh
cd /opt/thelyn
sudo docker compose config | grep HOMELAB_COMMANDER_WEB_ACCESS_MODE
sudo docker compose up -d --no-deps --force-recreate web-ui
sudo docker compose exec -T web-ui printenv HOMELAB_COMMANDER_WEB_ACCESS_MODE
```

Both checks should show `https`. Open the proxy's HTTPS URL and sign in again.
The direct HTTP backend is not the browser access path in this mode. To switch
back, set the value to `http` and recreate the service in the same way. Keep
using the existing single listener and proxy configuration appropriate to the
chosen mode. Browser push notifications require HTTPS on remote devices
(localhost may also be a browser secure context).

For verified prebuilt images, supply both matching local image references to the
same installer with `--core-image` and `--http-image`; its `--web-mode` behavior
is identical. The shared `packaging/web-ui/compose.yaml` also applies to registry
images and manual Compose deployments. Set `COMMANDER_WEB_ACCESS_MODE` in the
Compose environment or `.env` when selecting a mode explicitly.
