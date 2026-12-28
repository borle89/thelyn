# Thelyn Webhook-Inbox

Der optionale HTTP-Empfänger speichert eingehende Zustellungen als lokale
Ereignisse. Er startet keine Workflows, führt keinen Inhalt aus und stellt
keine ausgehenden Netzwerkverbindungen her. Nur ein erfolgreicher SQLite-Commit führt
zu `202 Accepted`. Der bestehende MCP kann dieselbe Inbox lesend abfragen.
Er veröffentlicht weder Header noch Rohdaten oder Zugangsdaten.

## Konfiguration

`HOMELAB_COMMANDER_WEBHOOKS_CONFIG` zeigt in beiden Diensten auf eine private
JSON-Datei (Dateimodus `0600`, dieselbe Dienst-UID). Das Inbox-Verzeichnis
muss bereits existieren, Modus `0700` haben und derselben UID gehören. Der
Empfänger legt die SQLite-Datei an; der MCP öffnet sie bei Abfragen lesend.

```json
{
  "inbox": "/var/lib/commander-webhooks/inbox.sqlite",
  "routes": {
    "gitea": {
      "auth": {
        "kind": "hmac-sha256",
        "credential_ref": "gitea-webhook",
        "signature_header": "X-Gitea-Signature"
      },
      "delivery_header": "X-Gitea-Delivery"
    },
    "automation": {
      "auth": {"kind": "bearer", "credential_ref": "automation-webhook"},
      "max_body": 16384
    },
    "local-fixture": {}
  }
}
```

Der Empfänger akzeptiert `POST /webhooks/<route>` mit genau einem
`Content-Length`-Header und maximal 64 KiB pro Body. HMAC verwendet die
unveränderten Body-Bytes; die Signatur kann Hex oder `sha256=<hex>` sein.
Bearer verwendet `Authorization: Bearer …`. Der Wert kommt in beiden Fällen
aus der vorhandenen Credential-Referenz des Empfängers, über die Dateizuordnung
oder den optionalen Vault. Keine Tokens in der Routenkonfiguration ablegen.
Ohne `auth` prüft Thelyn keine Zugangsdaten; solche Routen nur im privaten
Netz oder hinter einem Ingress mit eigener Authentifizierung anbieten.

Mit einer Delivery-ID gilt pro Route: gleicher Body liefert denselben
Beleg (`200`), abweichender Body liefert `409`. Ohne Delivery-ID ist jede
Zustellung neu. Die Bytes liegen als inerte Daten in der privaten SQLite-Datei.
Die Inbox löscht keine Ereignisse automatisch; Speicher und Aufbewahrung
betreibt der Betreiber. Authentifizierung schützt den Eingang, ist aber keine
Berechtigung zur Ausführung eines Workflows.


### Empfang im vorhandenen HTTPS-Dienst

Für das HTTPS-Image ist kein zweiter Prozess und kein weiterer Port nötig.
Setze `HOMELAB_COMMANDER_WEBHOOKS_CONFIG` auch dort auf die geschützte
Routendatei und gib dem vorhandenen Dienst Zugriff auf die Webhook-Credentials
und den privaten beschreibbaren Inbox-Ordner. Der Reverse Proxy kann
`POST /webhooks/<route>` an denselben Dienst weiterleiten wie `/mcp`.
Die konfigurierte HTTP-Authority bleibt bestehen. Ohne Konfiguration ist
kein Empfang aktiv. Routen ohne eigene Authentifizierung werden nicht über
den gemeinsamen HTTPS-Dienst angeboten.

Für Uptime Kuma richte eine Webhook-Benachrichtigung mit POST, JSON und dem
Header `Authorization: Bearer …` ein. Auf Thelyn-Seite wird eine frei
benannte Route mit `auth.kind: bearer` und dem zugehörigen geschützten
Schlüsselverweis konfiguriert. Zuerst über Kumas Testfunktion prüfen und in
`operation_query` mit `webhook-in.list_events` nachsehen. Jeder Kuma-Monitor
kann denselben Empfang nutzen. Keine Monitor-ID, kein Dienstname und keine
Diagnoseaktion sind fest eingebaut; Empfang allein startet nichts.

## Separater Empfänger als Alternative

Beide Dienste können dasselbe gepinnte Thelyn-Image verwenden. Der
Webhooks-Dienst setzt seinen Startbefehl auf `commander-webhooks --bind 0.0.0.0`
(Port 8783). Nur an das interne Ingress-Netz hängen; TLS und öffentliche
Erreichbarkeit liegen beim vorhandenen Reverse Proxy. Der Listener benötigt
keinen Docker-Socket. Config und Credentials werden lesend gemountet; nur das
Inbox-Verzeichnis muss für den Listener beschreibbar sein. Der MCP bekommt
dieselbe Config und Inbox lesend (MCP braucht für diese Abfrage nicht die
Webhook-Credentials). Der Host darf den Empfänger auch ohne Compose starten;
standardmäßig bindet er nur an `127.0.0.1:8783`.

`api_catalog` zeigt den Provider `webhook-in`. `api_read` unterstützt:

- `list_events`: `route`, optional `after` (letzte Sequenznummer aus
  `next_after`) und `limit`.
- `get_event`: `route` und `event_id`; ein fremder oder unbekannter
  Beleg liefert `{"receipt": null}`.

Die Antwort enthält nur die Nummer des Belegs, Route, Sequenz, Empfangszeit
und Body-Größe. Es gibt keine Schreiboperation für den Provider.

Als optionales Compose-Overlay kann `packaging/webhooks/compose.yaml` zusammen
mit dem Thelyn-MCP-Manifest eingesetzt werden. Setze
`COMMANDER_WEBHOOK_CONFIG` auf die Routendatei und
`COMMANDER_WEBHOOK_INBOX_DIRECTORY` auf den privaten Inbox-Ordner. Für
authentifizierte Routen liegt die Credential-Zuordnung unter
`/credentials/credentials.json` im Listener; darin referenzierte Dateien
müssen über denselben lesenden Mount erreichbar sein. Das Overlay öffnet
keinen Host-Port. Ingress und TLS können am vorhandenen Proxy eingerichtet
werden; für einen rein lokalen Test ist kein Proxy erforderlich.

### Monitoring receipt retention

The incoming webhook configuration accepts a top-level `retention_days` integer
(default 30). Operators can change it on the incoming webhooks page, which also
shows the most recent successful cleanup. The receiver checks at startup and
hourly and deletes receipts older than the configured duration for routes with
a monitoring template. Receipts exactly at the boundary remain until a later
cleanup. Other incoming routes, history records, and audit records have their
own lifecycle. Removing a route or its monitoring template stops retention for
that route's existing receipts.

Sequence numbers are durable per route and are never reused after cleanup.
Both `webhook-in.list_events` and `monitoring.events` return `cursor_expired`
and `expired_through`: if the former is true, at least one receipt after the
requested cursor was deleted, through the indicated sequence. Consumers should
record the gap, process the available page, and persist `last_scanned` even on
the final page; when no further receipts remain, they may advance past a
reported gap to `expired_through`. This also applies to filtered or
unrecognized receipts. An expired delivery identifier is no longer available
for duplicate detection. Cleanup status can be stale if the receiver is stopped
or cleanup fails; the receiver retries on the next interval.

History reports expired receipts as a source coverage warning. Its periodic
collector retains that warning in its checkpoint for the same inbox and route;
it cannot determine whether missing receipts were collected by another run.
Receipt cleanup does not delete already projected History events.
