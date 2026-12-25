# Optionaler HTTP-Zugang für Thelyn

*Language: German (Deutsch).*

Thelyn bleibt standardmäßig bei stdio. Das optionale HTTP-Image ergänzt
im selben Container eine Streamable-HTTP-Brücke. Ein vorhandener Reverse Proxy
übernimmt HTTPS und leitet nur den MCP-Pfad `/mcp` weiter. Die Weiterleitung
muss den Host und den Authorization-Header erhalten und Antworten nicht puffern.

## Getrennter Testaufbau

1. Das HTTP-Image aus einem geprüften Thelyn-Basisimage bauen:

   ```sh
   docker build --build-arg COMMANDER_BASE_IMAGE="$COMMANDER_MCP_IMAGE" \
     -t "$COMMANDER_HTTP_IMAGE" packaging/https
   ```

2. `COMMANDER_HTTP_AUTHORITY` auf die Host-Autorität des neuen Zugangs setzen.
   `COMMANDER_HTTP_CREDENTIAL_FILE` benennt eine dedizierte Datei mit dem
   Zugangswert, lesbar für den Benutzer des Containers. Den Wert nur im
   MCP-Client hinterlegen, nie im Repository und nie als URL-Parameter.
   Die bestehenden Konfigurationsdateien und Proxmox-/Docker-Einstellungen
   bleiben wie bei der stdio-Installation.

3. Die beiden Compose-Dateien unter einem eigenen Projektnamen starten:

   ```sh
   docker compose -p commander-http-check -f packaging/compose.mcp.yaml \
     -f packaging/https/compose.yaml up -d --no-build --pull never
   ```

   Standardmäßig ist der Host-Port 18543 nur lokal erreichbar. Wenn der
   vorhandene Proxy auf einem anderen Host läuft, erst nach einem privaten Test
   explizit die passende private Host-Adresse setzen. Keine direkte öffentliche
   Portfreigabe. Die Weboberfläche und Webhooks sind nicht Teil dieses
   Overlays. Insbesondere das Webhook-Overlay nicht dazukombinieren:
   Eine HTTP-Sitzung kann einen eigenen MCP-Prozess starten.

Abnahme am neuen Zugang: ohne Zugangswert abgewiesen, mit Zugangswert
MCP-Initialisierung und Werkzeugliste erfolgreich. Der Zugangswert
authentifiziert einen vertrauten Operator; er ist kein Rollenmodell oder
OAuth. Einen MCP-Client, der keine eigenen Authorization-Header unterstützt,
vor Veröffentlichung separat prüfen.
