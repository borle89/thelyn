"""Presentation-only translations for registered diagnosis reports."""
from datetime import datetime, timezone
from html import escape
import re

LABELS = {
    "commander": ("Thelyn", "Thelyn"), "linux_host": ("Linux host", "Linux-Host"),
    "linux_service": ("Linux service", "Linux-Dienst"), "linux_guest": ("Linux guest", "Linux-Gast"),
    "compose_service": ("Compose service", "Compose-Dienst"), "docker_engine": ("Docker Engine", "Docker Engine"),
    "proxmox_api": ("Proxmox API", "Proxmox-API"), "gitea_api": ("Gitea API", "Gitea-API"),
    "rest_api": ("REST API", "REST-API"), "webhook_destination": ("Webhook destination", "Webhook-Ziel"),
    "http_service": ("HTTP service", "HTTP-Dienst"), "webhook_ingress": ("Incoming webhooks", "Eingehende Webhooks"),
    "dns_chain": ("DNS resolvers", "DNS-Resolver"),
    "healthy": ("Healthy", "In Ordnung"), "incomplete": ("Incomplete evidence", "Unvollständige Nachweise"),
    "failing": ("Confirmed failure", "Bestätigter Fehler"), "works": ("Works", "Funktioniert"),
    "unknown": ("Unknown", "Unbekannt"), "not_available": ("Unavailable", "Nicht verfügbar"),
    "not_checked": ("Not checked", "Nicht geprüft"), "reachability": ("Reachability", "Erreichbarkeit"),
    "logs": ("Logs", "Protokolle"), "service_status": ("Service status", "Dienststatus"),
    "health": ("Health", "Zustand"), "service": ("Service", "Dienst"), "guest": ("Guest", "Gast"),
    "api": ("API", "API"), "endpoint": ("Application endpoint", "Anwendungsendpunkt"),
    "engine": ("Engine", "Engine"), "core": ("Core", "Kern"), "update": ("Update", "Update"),
    "configuration": ("Configuration", "Konfiguration"), "client_resolver": ("Client resolver", "Client-Resolver"),
    "upstream_resolver": ("Upstream resolver", "Upstream-Resolver"), "forwarding_path": ("Forwarding path", "Weiterleitungspfad"),
}

_EVIDENCE_DE = {
    "The existing read permission for this check is not available.": "Die vorhandene Leseberechtigung für diese Prüfung ist nicht verfügbar.",
    "HTTP 405: server reached but HEAD is not supported.": "HTTP 405: Server erreicht, HEAD wird aber nicht unterstützt.",
    "No application endpoint is configured for this service.": "Für diesen Dienst ist kein Anwendungsendpunkt konfiguriert.",
    "DNS resolution failed.": "DNS-Auflösung fehlgeschlagen.",
    "TLS verification or negotiation failed.": "TLS-Prüfung oder -Aushandlung fehlgeschlagen.",
    "No HTTP response was confirmed.": "Keine HTTP-Antwort bestätigt.",
    "Docker Engine returned version and inventory.": "Docker Engine hat Version und Inventar zurückgegeben.",
    "The outbound host agent does not expose a journal sample.": "Der ausgehend verbundene Host-Agent stellt keine Journal-Stichprobe bereit.",
    "The configured SSH transport returned an authenticated host response.": "Der konfigurierte SSH-Transport hat eine authentifizierte Host-Antwort geliefert.",
    "The configured webhook destination is invalid.": "Das konfigurierte Webhook-Ziel ist ungültig.",
    "The outbound host agent returned an authenticated health response.": "Der ausgehend verbundene Host-Agent hat eine authentifizierte Zustandsantwort geliefert.",
    "No authenticated SSH host-agent response was confirmed.": "Keine authentifizierte Antwort des SSH-Host-Agents bestätigt.",
    "The configured Gitea API authenticated successfully.": "Die konfigurierte Gitea-API hat die Authentifizierung bestätigt.",
    "No Docker Engine response was verified.": "Keine Antwort der Docker Engine bestätigt.",
    "No authenticated outbound host-agent health response was confirmed.": "Keine authentifizierte Zustandsantwort des ausgehend verbundenen Host-Agents bestätigt.",
    "TCP connected, but SSH host verification, login or the registered host response was not confirmed.": "TCP verbunden, aber SSH-Hostprüfung, Anmeldung oder die registrierte Host-Antwort wurden nicht bestätigt.",
    "Guest transport not tested because the host is not confirmed.": "Gasttransport nicht geprüft, da der Host nicht bestätigt ist.",
    "Read-only guest transport answered inside the selected guest.": "Der lesende Gasttransport hat innerhalb des ausgewählten Gasts geantwortet.",
    "No bounded journal sample could be verified.": "Keine begrenzte Journal-Stichprobe konnte bestätigt werden.",
    "The legacy host-agent connection has no journal operation.": "Die bisherige Host-Agent-Verbindung bietet keine Journal-Operation.",
    "Authenticated Proxmox inventory was not verified.": "Das authentifizierte Proxmox-Inventar wurde nicht bestätigt.",
    "No systemd state was confirmed by the outbound host agent.": "Der ausgehend verbundene Host-Agent hat keinen systemd-Zustand bestätigt.",
    "SSH host DNS resolution failed.": "DNS-Auflösung des SSH-Hosts fehlgeschlagen.",
    "The configured SSH port did not respond.": "Der konfigurierte SSH-Port hat nicht geantwortet.",
    "Service state not read because the host is not confirmed.": "Dienststatus nicht gelesen, da der Host nicht bestätigt ist.",
    "The selected systemd state was not confirmed.": "Der ausgewählte systemd-Zustand wurde nicht bestätigt.",
    "A response from inside the selected guest was not verified.": "Eine Antwort aus dem ausgewählten Gast wurde nicht bestätigt.",
    "Gitea reached, but authentication or permission was rejected.": "Gitea erreicht, aber Authentifizierung oder Berechtigung abgelehnt.",
    "Authenticated Gitea API response was not verified.": "Die authentifizierte Gitea-API-Antwort wurde nicht bestätigt.",
    "Resolver answered NOERROR but no direct matching canary record was verified.": "Der Resolver meldete NOERROR, aber kein direkt passender Testdatensatz wurde bestätigt.",
    "Resolver answered, but the configured canary address did not match.": "Der Resolver antwortete, aber die konfigurierte Testadresse stimmte nicht überein.",
    "Both probes originate in Thelyn; the client resolver-to-upstream forwarding path was not independently observed.": "Beide Prüfungen erfolgen aus Thelyn; der Weiterleitungspfad vom Client- zum Upstream-Resolver wurde nicht unabhängig beobachtet.",
    "Both probes originate in Commander; the client resolver-to-upstream forwarding path was not independently observed.": "Beide Prüfungen erfolgen aus Thelyn; der Weiterleitungspfad vom Client- zum Upstream-Resolver wurde nicht unabhängig beobachtet.",
    "A DNS response was received but could not be verified.": "Eine DNS-Antwort wurde empfangen, konnte aber nicht bestätigt werden.",
    "No verified replica is available to sample.": "Keine bestätigte Replik für eine Stichprobe verfügbar.",
    "No existing configured application probe is associated with this service.": "Diesem Dienst ist keine bestehende konfigurierte Anwendungsprüfung zugeordnet.",
    "The configured Docker client could not be initialized.": "Der konfigurierte Docker-Client konnte nicht initialisiert werden.",
    "There is no usable Docker client.": "Kein verwendbarer Docker-Client vorhanden.",
    "No deployed replicas were reported.": "Keine ausgerollten Repliken gemeldet.",
    "This read-only request completed in the Thelyn core.": "Diese lesende Anfrage wurde im Thelyn-Kern abgeschlossen.",
    "This read-only request completed in the Commander core.": "Diese lesende Anfrage wurde im Thelyn-Kern abgeschlossen.",
    "Docker Engine returned its version and inventory metadata.": "Docker Engine hat Version und Inventarmetadaten zurückgegeben.",
    "No separate Thelyn endpoint is configured for a second transport check.": "Für eine zweite Transportprüfung ist kein separater Thelyn-Endpunkt konfiguriert.",
    "No separate Commander endpoint is configured for a second transport check.": "Für eine zweite Transportprüfung ist kein separater Thelyn-Endpunkt konfiguriert.",
    "Docker Engine metadata was not confirmed.": "Metadaten der Docker Engine wurden nicht bestätigt.",
    "The selected Compose service snapshot was not confirmed.": "Der Status des ausgewählten Compose-Dienstes wurde nicht bestätigt.",
    "The sampled replica health could not be confirmed.": "Der Zustand der untersuchten Replik konnte nicht bestätigt werden.",
    "The sampled replica was not running.": "Die untersuchte Replik lief nicht.",
    "The recent log sample for the selected replica was not confirmed.": "Die aktuelle Log-Stichprobe der ausgewählten Replik wurde nicht bestätigt.",
    "Thelyn answered; the configured webhook adapter is enabled.": "Thelyn hat geantwortet; der konfigurierte Webhook-Adapter ist aktiviert.",
    "Commander answered; the configured webhook adapter is enabled.": "Thelyn hat geantwortet; der konfigurierte Webhook-Adapter ist aktiviert.",
    "The sampled replica reported healthy.": "Die untersuchte Replik meldete einen gesunden Zustand.",
    "The configured Proxmox target could not be loaded.": "Das konfigurierte Proxmox-Ziel konnte nicht geladen werden.",
    "No usable target configuration was available for this probe.": "Für diese Prüfung war keine verwendbare Zielkonfiguration verfügbar.",
    "No separate ingress URL is configured; no external delivery was tested.": "Keine separate Eingangs-URL konfiguriert; externe Zustellung wurde nicht getestet.",
    "The sampled replica reported unhealthy.": "Die untersuchte Replik meldete einen fehlerhaften Zustand.",
    "Self-update status could not be read.": "Der Status des Thelyn-Selbstupdates konnte nicht gelesen werden.",
    "The sampled replica health check is still starting.": "Die Zustandsprüfung der untersuchten Replik läuft noch an.",
    "No Docker health status was reported for the sampled replica.": "Für die untersuchte Replik wurde kein Docker-Health-Status gemeldet.",
    "Confirm whether the observed stopped or non-running replicas are intended.": "Prüfen, ob die beobachteten gestoppten oder nicht laufenden Repliken beabsichtigt sind.",
    "Review the reported health status. No cause has been established.": "Gemeldeten Zustand prüfen. Eine Ursache wurde nicht festgestellt.",
    "Check the configured API permissions and the reported response.": "Konfigurierte API-Berechtigungen und gemeldete Antwort prüfen.",
    "Check the reported application endpoint or its access policy.": "Gemeldeten Anwendungsendpunkt oder dessen Zugriffsregeln prüfen.",
    "Check that the configured guest transport is available in this guest.": "Prüfen, ob der konfigurierte Gasttransport in diesem Gast verfügbar ist.",
    "Start with the failed transport stage reported above.": "Mit der oben gemeldeten fehlerhaften Transportstufe beginnen.",
    "Review the last self-update result before starting another job.": "Letztes Selbstupdate-Ergebnis prüfen, bevor ein weiterer Auftrag gestartet wird.",
    "Compare the direct upstream result; a client resolver failure alone does not establish a forwarding-path cause.": "Direktes Upstream-Ergebnis vergleichen; ein Client-Resolver-Fehler allein belegt keine Ursache im Weiterleitungspfad.",
    "Review upstream reachability and resolver health from this measurement point.": "Upstream-Erreichbarkeit und Resolver-Zustand von diesem Messpunkt prüfen.",
    "Review the first verified failure before proposing any change.": "Ersten bestätigten Fehler prüfen, bevor eine Änderung vorgeschlagen wird.",
    "Check availability of the selected Docker Engine.": "Verfügbarkeit der ausgewählten Docker Engine prüfen.",
    "Check whether the service is deployed in this Compose project.": "Prüfen, ob der Dienst in diesem Compose-Projekt ausgerollt ist.",
    "Recheck the sampled replica's health status.": "Zustand der untersuchten Replik erneut prüfen.",
    "Check whether Docker can currently read this replica's log stream.": "Prüfen, ob Docker aktuell den Log-Stream dieser Replik lesen kann.",
    "No failing check was observed; review the open checks above.": "Kein Fehler beobachtet; offene Prüfungen oben prüfen.",
    "No failing or incomplete check was observed.": "Keine fehlgeschlagene oder unvollständige Prüfung beobachtet.",
}

# Only translate known machine-generated templates, never arbitrary log/command content.
_PATTERNS = [
    (r"Server reached but endpoint answered with HTTP (\d+)\.", r"Server erreicht, der Endpunkt antwortete jedoch mit HTTP \1."),
    (r"HTTP (\d+): server reached, but this probe was not authorized\.", r"HTTP \1: Server erreicht, aber die Prüfung war nicht autorisiert."),
    (r"Server responded with HTTP (\d+); no delivery tested\.", r"Server antwortete mit HTTP \1; keine Zustellung getestet."),
    (r"Configured HTTP endpoint answered with (\d+)\.", r"Konfigurierter HTTP-Endpunkt antwortete mit \1."),
    (r"Proxmox responded with HTTP (\d+)\.", r"Proxmox antwortete mit HTTP \1."),
    (r"Authenticated Proxmox request: HTTP (\d+) rejected the configured credentials or permissions\.", r"Authentifizierte Proxmox-Anfrage: HTTP \1 lehnte konfigurierte Zugangsdaten oder Berechtigungen ab."),
    (r"Authenticated Proxmox request: HTTP (\d+) returned an error\.", r"Authentifizierte Proxmox-Anfrage: HTTP \1 meldete einen Fehler."),
    (r"No Proxmox response verified at stage ([\w-]+)\.", r"Keine Proxmox-Antwort in der Stufe \1 bestätigt."),
    (r"Authenticated Proxmox inventory returned (\d+) records\.", r"Authentifiziertes Proxmox-Inventar lieferte \1 Einträge."),
    (r"systemd reported ActiveState=([\w-]+); this is not application health\.", r"systemd meldete ActiveState=\1; dies ist kein Anwendungszustand."),
    (r"systemd reported ActiveState=([\w-]+)\.", r"systemd meldete ActiveState=\1."),
    (r"Journal read returned (\d+) lines\.", r"Journal-Lesezugriff lieferte \1 Zeilen."),
    (r"Docker Engine answered HTTP (\d+)\.", r"Docker Engine antwortete mit HTTP \1."),
    (r"Resolver returned a matching direct canary record over (TCP|UDP)\.", r"Resolver lieferte einen direkt passenden Testdatensatz über \1."),
    (r"Resolver answered ([A-Z0-9_]+) for the configured canary\.", r"Resolver antwortete mit \1 für den konfigurierten Testdatensatz."),
    (r"No DNS answer arrived before the bounded (TCP|UDP) deadline\.", r"Keine DNS-Antwort vor dem begrenzten \1-Zeitlimit erhalten."),
    (r"No DNS transport response was confirmed over (TCP|UDP)\.", r"Keine DNS-Transportantwort über \1 bestätigt."),
    (r"Docker returned a bounded sample \((\d+) lines\) for one replica; no inference from log content\.", r"Docker lieferte eine begrenzte Stichprobe (\1 Zeilen) einer Replik; keine Schlüsse aus Log-Inhalten."),
    (r"(\d+)/(\d+) observed replicas running; (\d+) non-running; (\d+) unknown\.", r"\1/\2 beobachtete Repliken laufen; \3 nicht laufend; \4 unbekannt."),
    (r"Self-update last reported ([\w-]+)\.", r"Selbstupdate meldete zuletzt \1."),
]

def label(value, translate):
    return translate(*LABELS[value]) if isinstance(value, str) and value in LABELS else value

def evidence(value, translate):
    if not isinstance(value, str):
        return value
    if value in _EVIDENCE_DE:
        return translate(value, _EVIDENCE_DE[value])
    for pattern, replacement in _PATTERNS:
        if re.fullmatch(pattern, value):
            return translate(value, re.sub(pattern, replacement, value))
    return value

def local_stamp(value):
    if not isinstance(value, str):
        return "—"
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            return escape(value)
        utc = instant.astimezone(timezone.utc)
    except ValueError:
        return escape(value)
    return (f'<time data-local-time datetime="{escape(utc.isoformat(), quote=True)}">'
            f'{utc.strftime("%Y-%m-%d %H:%M:%S UTC")}</time>')
