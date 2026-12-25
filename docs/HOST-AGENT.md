# Thelyn-Host-Agent

*Language: German (Deutsch).*

Der Agent verarbeitet einen Auftrag nach dem Start auf dem jeweiligen
Linux-Host. In dieser Ausbaustufe unterstützt er Status, Start, Stopp
und Neustart eines genau benannten systemd-Dienstes. Der Rückgabewert
enthält den nachgelesenen Zustand und keine ungefilterten Logs.

```sh
printf '%s\n' '{"operation":"service","unit":"example.service","action":"status"}' |
  python3 -m homelab_commander.host_agent
```

Der Befehl nutzt die Rechte des aufrufenden Kontos und erhebt sich nicht
selbst zu Root. Er startet keinen Netzwerkdienst.

## Verbindung zum MCP

`HOMELAB_COMMANDER_HOSTS_CONFIG` zeigt auf eine JSON-Datei mit den für
Thelyn ausgewählten Zielnamen, beispielsweise
`{"testhost":"commander@linux.example.test"}`. Der Client verwendet das
bestehende SSH-Konto und dessen bekannten Hostschlüssel. Auf dem Ziel führt
der feste Einstieg `homelab-commander-host-agent` den Agenten aus. Er kann
serverseitig auch an dessen lokalen Compose-Aufruf gebunden werden. Der
MCP-Aufruf setzt weder Zieladresse noch beliebige Befehle; er übergibt den
Dienstnamen und die konkrete Aufgabe als Daten.

Prüfe nach der Einrichtung den Agentenstatus und führe einen lesenden
Aufruf über den konfigurierten Zielhost aus.
