# Diagnose- und Betriebsseiten in der Thelyn-Weboberfläche

- **InfraScan** (`/inventory`) fragt die bestehende
  `infrascan.snapshot`-Aktion lesend über MCP ab, wenn sie im Web-Katalog
  verfügbar ist. Die Suche filtert den aktuellen Inventar-Snapshot lokal für
  die Darstellung; sie scannt keine neuen Ziele. Teil- und Ausfallzustände
  und gekürzte Quellen bleiben sichtbar.
- **Audit-Log** (`/operator/audit`) zeigt Zeit, Ergebnis, Vorgang, Aktion
  und registrierte Identität der letzten bis zu 100 Einträge aus einem
  begrenzten Log-Ausschnitt. Rohzeilen, Argumente, Rückgaben und Grant-IDs
  werden nicht ausgegeben.
- **Freigaben** (`/operator/approvals`) zeigt ausschließlich die bereits
  aufgezeichneten Freigabe-Ereignisse. Eine verbrauchte Freigabe bescheinigt
  nicht, dass die zugehörige Aktion erfolgreich war. Es ist keine Liste
  offener Anfragen. Optional kann ein angemeldeter Betreiber über einen
  separaten lokalen Dienst eine genau gebundene Freigabe erteilen (siehe unten).

Die letzten beiden Seiten verwenden denselben Betreiberzugang wie die
Ziel-Header. Der Katalogzugang erhält dadurch keine weiteren Rechte. Ohne
Betreiberzugang sind die Seiten nicht aktiv.

## Audit-Datei anbinden

Die produktive Thelyn-Instanz schreibt ihre strukturierte Audit-Datei,
wenn `HOMELAB_COMMANDER_AUDIT_FILE` dort gesetzt ist. Die Weboberfläche
bekommt **dieselbe Datei** in einem lesenden Mount und setzt dafür nur
`HOMELAB_COMMANDER_WEB_AUDIT_FILE` auf den Pfad im Web-Container. Der
Web-Prozess benötigt Leserechte entsprechend der vorhandenen Dateirechte.
Der Dateipfad ist keine URL oder Browser-Eingabe. Ohne Datei zeigt die
Weboberfläche ausdrücklich an, dass keine persistente Quelle eingerichtet
ist. Die Web-Seiten schreiben weder Audit-Datei noch Freigabezustand.

## Persistentes Audit in beiden Compose-Projekten

Falls der Core noch ins Containerlog schreibt, zuerst eine eigene leere
Audit-Datei mit den Eigentümerrechten des laufenden Core-Prozesses (Modus
`0600`) vorbereiten. In der Standardinstallation für den Core
`packaging/web-ui/compose.audit-core.yaml` zusätzlich laden; es setzt
`HOMELAB_COMMANDER_AUDIT_FILE` und schaltet den stderr-Sink ab. Hat der
Core einen abweichenden Dienstnamen, dieselben beiden Variablen und
denselben Schreib-Mount am vorhandenen Core-Dienst setzen. In beiden
Compose-Projekten bezeichnet `COMMANDER_WEB_UI_AUDIT_FILE` dieselbe
Host-Datei. Der Webdienst verwendet `compose.audit.yaml` nur zum Lesen.
Vorhandene Audit-Dateien nicht überschreiben. Beim Ersetzen der Datei
(beispielsweise durch Logrotation) beide Bind-Mounts neu laden.

## Optional: Freigaben als Betreiber im Browser erteilen

Der Webdienst verwendet hierfür seine **separate Betreiber-Anmeldung**
nach der Ersteinrichtung (lokales Passwort oder explizit verbundenes
OIDC-Konto). Der alte gemeinsam nutzbare MCP-Bearer ist dafür nicht aktiv.
Der neue Ausstellungsdienst verwendet den vorhandenen Freigabezustand,
dieselbe Gültigkeit und denselben Witness wie die Betreiber-CLI:

```sh
python -m homelab_commander.web_approval_issuer \
  --socket /run/commander-issuer/web.sock \
  --state-dir /var/lib/commander-approvals \
  --witness-socket /run/commander-witness/witness.sock \
  --web-uid <Web-UID> --mcp-uid <MCP-UID>
```

Der Dienst läuft unter dem bestehenden Aussteller-Benutzer. Die UIDs für
Aussteller, MCP und Web müssen am Socket tatsächlich verschieden sein.
Socket und zugehörige Gruppe nur dem Web-Prozess zugänglich machen; bei
Rootless-Containern die vom Kernel am Socket sichtbaren UIDs verwenden.
Für den Webdienst den Socket einhängen und
`HOMELAB_COMMANDER_WEB_APPROVAL_ISSUER_SOCKET` auf dessen absoluten
Containerpfad setzen. Weder der MCP-Prozess noch seine Clients erhalten
dadurch Zugriff auf den Ausstellungsdienst.

Ohne Socket gibt es weiterhin nur die Historie. Mit Socket kann der
Betreiber Identität, Aktion, Klasse, genaue JSON-Parameter und Gültigkeit
ausdrücklich ausfüllen und eine einzelne Freigabe erteilen. Dabei wird die
gebundene Aktion nicht ausgeführt. Vorhandene Richtlinien, Verbrauch und
Check/Consume-Socket bleiben unverändert. Dieses Formular ist keine
Warteschlange offener Anfragen.
