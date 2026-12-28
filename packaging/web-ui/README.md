# Native Thelyn-Weboberfläche

Die native Oberfläche nutzt denselben Thelyn-Kern und dieselben Anbieter.
Das optionale Betreiber-Overlay macht die Zielkonfiguration bearbeitbar;
der normale Katalogzugang bleibt lesend.


## Fresh combined CE quickstart

Set `HOMELAB_COMMANDER_WEB_ACCESS_MODE` in the Web UI environment to the
single browser access mode selected by the installer: `http` or `https`.
It defaults to `https` for existing deployments. HTTP mode uses cleartext and
a separate local session cookie; HTTPS mode expects HTTPS at the browser,
typically terminated by a reverse proxy. The setting does not configure TLS
or change OIDC or policy authentication. Restart the Web UI after changing it.
Browser app installation and notifications require a secure context.

Use the existing image/configuration variables and the private browser
bootstrap state directories described in [FIRST-LOGIN](FIRST-LOGIN.md).
For the normal full CE stack, load the core, optional HTTPS transport,
native Web UI bootstrap and History overlay under the **same Compose
project**. From the repository/deployment root:

```sh
docker compose -f packaging/compose.mcp.yaml \
  -f packaging/https/compose.yaml \
  -f packaging/web-ui/compose.yaml \
  -f packaging/web-ui/compose.bootstrap.yaml \
  -f packaging/compose.history.yaml up -d mcp web-ui history
```

Generate the initial browser password with the corresponding existing
FIRST-LOGIN command using these same Compose files and environment.
The standard stack starts one regular History worker with the same
persistent `commander-state` volume as MCP and Web UI. Audit and
History paths default to `/var/lib/commander/audit.jsonl` and
`/var/lib/commander/history.sqlite`; they are not initialized by copying
or replacing existing files. Set `COMMANDER_HISTORY_DB` and
`COMMANDER_HISTORY_AUDIT_FILE` to existing shared container paths only
if adapting a custom deployment. The latter points readers to the already
configured core audit sink; it does not move or replace the writer's file. Do not enable a second collector for an
existing History database. See [History](../../docs/HISTORY.md).

For AI client setup, set `COMMANDER_MCP_LOCAL_URL` to the actual LAN/VPN
MCP URL (including `/mcp`) if it differs from the private configured HTTPS
authority. `COMMANDER_MCP_PUBLIC_URL` is optional and is never required
for local-only use. The operator can update these address labels in AI
Clients Overview; they are connection metadata only and do not configure
DNS, reverse proxies, authentication or public exposure.

The Web UI protects its own existing bootstrap credentials and can use
the existing Web child MCP stderr audit mode, as before. The separate
collector loads the base core configuration and uses the existing
read-only collection logic. Optional provider, Agent and webhook mounts
must be mirrored for this worker when those sources are required; audit
collection is independent of those modules.


## Starten

- `packaging/web-ui/compose.yaml` enthält den Basisdienst.
- Für Betreiber `packaging/web-ui/compose.operator.yaml` zusätzlich laden.
  Das Overlay veröffentlicht die UI lokal auf `127.0.0.1:18544` (änderbar
  über `COMMANDER_WEB_UI_PUBLISH_PORT`). Für entfernten Browserzugriff einen
  vorhandenen HTTPS-Reverse-Proxy verwenden; den Betreiber-Schlüssel nicht
  über öffentliches Klartext-HTTP verwenden.
- `COMMANDER_WEB_UI_OPERATOR_FILE` zeigt auf die vorhandene Thelyn-
  Betreiberdatei. Sie wird nur lesend gemountet, nicht ins Env-File kopiert.
- `COMMANDER_WEB_UI_TARGET_PROFILES_DIR` is the installation-owned writable
  profiles directory. The Web UI creates missing `rest.json` and `mcp.json`
  maps as empty JSON objects, without replacing an existing profile or its
  permissions. No manual creation of the JSON files is needed; do not put
  credentials or inbox data in this directory.
- Den Schlüssel-Speicher und bestehende Anbieter-Konfigurationen über
  das Basisprofil bereitstellen. Für produktive Verbindung prüfen, dass
  derselbe Profilordner vom MCP gelesen wird; dem MCP genügt ein Read-only-Mount.

```sh
docker compose -f packaging/web-ui/compose.yaml \
  -f packaging/web-ui/compose.operator.yaml up -d
```

## Shared API targets in a combined Core and Web installation

Include `packaging/compose.api-targets.yaml` after the Core, Web UI and
selected Web bootstrap/operator overlays. For example, when the Compose
files' paths and environment have been configured:

```sh
docker compose -f packaging/compose.mcp.yaml \
  -f packaging/web-ui/compose.yaml \
  -f packaging/web-ui/compose.bootstrap.yaml \
  -f packaging/compose.api-targets.yaml up -d
```

The one-shot initializer seeds only missing maps before Core and Web start.
The Core uses the same profile paths read-only; the Web operator can add,
test, edit and delete targets without editing files manually. Keep using the
existing protected credential configuration for both services as appropriate
for authenticated targets. A configured FRITZ!Box TR-064 file is supported
where the existing explicitly mounted, protected file is available; FRITZ!Box
is not automatically configured by the empty REST/MCP defaults.

## Verbindungen einrichten

**API Targets** lists only configured targets with endpoint, last verified
connection status and test timestamp. Use **+ Add target** to create a REST
or an external MCP target. Select **Edit** to change its endpoint, authentication
or REST resources, and optionally edit request headers. Enter protected
credential references instead of credential values. Existing literal header
values are never displayed; keeping them or replacing them is explicit.

The read-only **Test** uses a configured parameterless GET/HEAD REST operation
(prefer health/status/info), a real external MCP initialize/tools-list exchange,
or an authenticated FRITZ!Box TR-064 read where configured. It never runs a
configured write operation, and does not display the remote response. The
status is unknown until checked, and a change to the target invalidates prior
evidence. A failed check means the connection could not be confirmed, not
that the host is necessarily offline. **Delete** removes only the target's
configuration. Other profiles and credentials remain unchanged.

Existing Core sessions load target profiles at startup. After a configuration
change, use the normal controlled Core/session restart and reload the catalog
to make the saved configuration available to a new MCP session.

## Installation removal

For the standard owner-provisioned uninstall path, set up the independent host worker as part of installation: [complete installation removal](../../docs/CE-UNINSTALL.md).
