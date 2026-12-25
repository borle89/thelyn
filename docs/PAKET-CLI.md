# Installation, Update und Rückweg per CLI

`python -m homelab_commander.package_cli` ist der lokale Paketeinstieg.
Er benötigt keinen laufenden MCP und keinen KI-Dienst. Er verwendet Docker
Compose auf dem Rechner des Betreibers. `--state` ist eine separate lokale
Datei mit aktuellen und vorherigen Versionen; `--compose` benennt den
vorhandenen Stack. Die Paketdatei gehört nicht zum Anwendungscode.

```sh
python -m homelab_commander.package_cli --state ./packages.json --compose ./compose.yaml install mcp registry.example/commander-mcp:1.0.0
python -m homelab_commander.package_cli --state ./packages.json --compose ./compose.yaml run mcp
python -m homelab_commander.package_cli --state ./packages.json --compose ./compose.yaml update mcp registry.example/commander-mcp:1.1.0
python -m homelab_commander.package_cli --state ./packages.json --compose ./compose.yaml rollback mcp
```

Der Updatebefehl zieht nur das gewählte Image und speichert dessen Auswahl
erst nach erfolgreichem Pull. Für den Rückweg verwendet er das vorige
Image aus dem lokalen Cache, wenn es noch da ist. Die laufende stdio-Sitzung
wird nicht gewaltsam beendet; beim nächsten Start greift die jeweilige
Version. Andere Komponenten und Datenvolumes werden nicht geändert. Die
Agenten verwenden ihre eigene Compose-Datei auf den Zielhosts. Der
MCP-Rechner braucht keinen Host-Agenten; Recovery ist kein Bestandteil.

Die Kommandos, der Versionswechsel und der Rückweg wurden mit einem
ersetzten Docker-Aufruf geprüft. Ein fertiges Registry-Image oder
eine Praxisabnahme am Docker-Dienst ist damit noch nicht bestätigt.
