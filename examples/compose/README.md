# Lokales Compose-Beispiel

Dieses isolierte Beispiel startet ausschließlich den Thelyn als lokalen MCP-stdio-Prozess. Es veröffentlicht keinen Netzwerk-Port und bindet weder Docker-Socket noch andere Host-Dienste ein. Der Container läuft nicht-root als UID/GID `10001:10001`, mit schreibgeschütztem Root-Dateisystem, ohne Linux-Capabilities und mit `no-new-privileges`.

## Einrichten

Voraussetzungen: Docker Compose v2 und ein lokaler MCP-Host, der einen Befehl mit stdin/stdout starten kann.

```sh
cd examples/compose
mkdir -p local/audit
cp proxmox.example.json local/proxmox.json
cp credentials.example.json local/credentials.json
printf '%s' 'SYNTHETIC-ONLY-NOT-A-REAL-TOKEN' > local/proxmox_api_token
chmod 600 local/proxmox.json local/credentials.json local/proxmox_api_token
chmod 700 local local/audit
chown -R 10001:10001 local
```

Die Beispiel-URL ist absichtlich `.invalid`. Sie muss lokal durch das gewünschte HTTPS-API-Ziel ersetzt werden. API-Ziel (`proxmox.json`) und geschützte Zugangsdaten (`credentials.json` plus Token-Datei) sind getrennte Dateien und getrennte Read-only-Mounts. Die stabile Referenz `proxmox-readonly` verbindet Konfiguration und Zugangsdaten, sodass das Token ersetzt werden kann, ohne die Referenz zu ändern. Die Dateien und das Audit-Verzeichnis müssen auf dem Host UID/GID `10001:10001` gehören und die geschützten Dateien brauchen Modus `0600`, weil der Adapter Eigentümer und Modus prüft:

`local/` ist git-ignoriert. Verwende ausschließlich künstliche Daten. Nie einen echten Token in diesem Beispiel ablegen. Die Compose-Policy erlaubt nur `commander_info` und `proxmox_list_guests` für die fest konfigurierte Identität `local-compose`; es gibt keine Schreibwerkzeuge.

## Start über stdio

Der MCP-Host sollte `docker compose run --rm --build -T commander` als lokalen stdio-Befehl starten. `-T` verhindert ein TTY, das das MCP-Framing beschädigen kann. Beispielsweise:

```json
{
  "mcpServers": {
    "homelab-commander-local": {
      "command": "docker",
      "args": ["compose", "-f", "/ABSOLUTER/PFAD/examples/compose/compose.yaml", "run", "--rm", "--build", "-T", "commander"]
    }
  }
}
```

Aus dem Repo kann derselbe Container ohne MCP-Host interaktiv gestartet werden mit `docker compose run --rm --build -T commander`; der Aufruf wartet auf MCP-JSON-RPC über stdin/stdout. Kein Dienst wird im Hintergrund gestartet.

## Werkzeuge und synthetischer Lesetest

`tools/list` zeigt `commander_info` und `proxmox_list_guests`. Letzteres nimmt ausschließlich `{"kind":"vm"}` oder `{"kind":"container"}` entgegen und verwendet immer den konfigurierten Cluster-Resources-Endpunkt. Ein realer Aufruf wäre ein HTTPS-Lesezugriff. Dieses Beispiel ruft Proxmox nicht auf.

Der vorhandene Proxmox-Test verwendet eine lokale synthetische Antwort-Fixture und einen ersetzten HTTP-Opener. Er prüft VM-/Container-Filterung, Token-Header, sichere Fehler sowie Redirect-Ablehnung, ohne Netzwerkzugriff. Aus dem Repo: `python3 -m pip install .`, danach `python3 -m unittest discover -s tests` und `python3 scripts/smoke_stdio.py`.

## Aufräumen

`docker compose down` ist nicht erforderlich, weil `run --rm` den Einmal-Container entfernt. Lokale Dateien bei Bedarf mit `rm -rf local` löschen.
