"""Display the existing shared product release catalogue without another checker."""
from html import escape
from .web_triage_labels import local_stamp

PATH = "/operator/tune/thelyn"
UPDATE_PATH = PATH + "/update"


def public_channel_notice(view, translate):
    """Explain what the selected public channel can actually establish."""
    t = translate
    if not isinstance(view, dict):
        return t("Public release status is unavailable; the installed version is unchanged.",
                 "Der öffentliche Release-Status ist nicht verfügbar; die installierte Version bleibt unverändert.")
    state = view.get("status")
    if state == "not_configured":
        return t("This build has no public release source yet. Private release candidates are not public updates. No public version can be compared.",
                 "Für diesen Build ist noch keine öffentliche Release-Quelle eingerichtet. Private Release Candidates sind keine öffentlichen Updates. Ein öffentlicher Versionsvergleich ist noch nicht möglich.")
    if state == "unchecked":
        return t("The public source has not been checked successfully yet. Check now to retrieve published releases.",
                 "Die öffentliche Quelle wurde noch nicht erfolgreich geprüft. Mit „Jetzt prüfen“ lassen sich veröffentlichte Versionen abrufen.")
    if state in {"stale", "unavailable"}:
        return t("The public release result is stale or unavailable. No current update comparison is confirmed.",
                 "Das Ergebnis der öffentlichen Versionsprüfung ist veraltet oder nicht verfügbar. Ein aktueller Update-Vergleich ist nicht bestätigt.")
    if state == "fresh":
        versions = view.get("versions")
        if isinstance(versions, dict) and view.get("channel") in versions and versions[view["channel"]] is None:
            return t("The selected channel has no published release yet.",
                     "Im gewählten Kanal gibt es noch keine veröffentlichte Version.")
        return t("Public release catalogue checked successfully.",
                 "Der öffentliche Versionskatalog wurde erfolgreich geprüft.")
    return t("Public release status is unknown.", "Der öffentliche Release-Status ist unbekannt.")

def update_result(result, translate):
    """Report confirmed Core health and companion results independently."""
    if not isinstance(result,dict):
        return ""
    t=translate
    captions={
        "idle":t("No Core update job","Kein Kern-Update-Auftrag"),
        "queued":t("Core update queued","Kern-Update vorgemerkt"),
        "running":t("Core update running","Kern-Update läuft"),
        "healthy":t("Core image and health confirmed","Kern-Image und Zustand bestätigt"),
        "rolled_back":t("Core restored to previous version","Kern auf vorherige Version zurückgesetzt"),
        "rollback_failed":t("Core rollback not confirmed","Kern-Rücksetzung nicht bestätigt"),
        "failed_before_switch":t("Core update failed before switch","Kern-Update vor Wechsel fehlgeschlagen"),
        "unavailable":t("Core update status unavailable","Kern-Update-Status nicht verfügbar"),
    }
    states={
        "updated":t("Running package image confirmed","Laufendes Paket-Image bestätigt"),
        "not_configured":t("Not configured","Nicht eingerichtet"),
        "not_same_package":t("Different configured image, unchanged","Anderes konfiguriertes Image, unverändert"),
        "unconfirmed":t("Worker update unconfirmed; check the worker","Dienstupdate unbestätigt; Dienst prüfen"),
    }
    names={"webhook-out":t("Outgoing webhook worker","Ausgehender Webhook-Dienst"),
           "history":t("History worker","Verlaufsdienst")}
    status=result.get("status")
    if not isinstance(status,str):
        status=None
    body=(f'<section><h2>{t("Core update status","Kern-Update-Status")}</h2>'
          f'<p role="status"{" data-core-update-pending" if status in {"queued","running"} else ""}>{captions.get(status,t("Outcome unavailable","Ergebnis nicht verfügbar"))}</p>')
    companions=result.get("companions")
    if status=="healthy":
        body+=f'<h3>{t("Companion workers","Begleitende Dienste")}</h3>'
        if not isinstance(companions,dict):
            body+=f'<p>{t("No confirmed companion result recorded.","Kein bestätigtes Dienstergebnis gespeichert.")}</p>'
        else:
            for name,caption in names.items():
                worker=companions.get(name,{})
                state=worker.get("status") if isinstance(worker,dict) else None
                if not isinstance(state,str):
                    state=None
                reasons={"compose_config_unavailable":t("Compose configuration unavailable","Compose-Konfiguration nicht verfügbar"),
                         "recreate_failed":t("Worker recreation failed","Dienst konnte nicht neu erstellt werden"),
                         "running_image_unconfirmed":t("Running image not confirmed","Laufendes Image nicht bestätigt")}
                reason=(reasons.get(worker.get("reason")) if isinstance(worker,dict) and isinstance(worker.get("reason"),str) else None)
                body+=f'<p>{caption}: {states.get(state,t("Outcome unavailable","Ergebnis nicht verfügbar"))}'
                body+=f' · {reason}</p>' if reason else '</p>'
    return body+"</section>"


def render(status, csrf, translate, *, agent_page="/operator/host-agents", refresh_path=PATH + "/refresh", self_update=None, channel_status=None, update_enabled=False):
    t=translate
    def e(value):
        return escape(str(value if value is not None else "—"),quote=True)
    if not isinstance(status,dict):
        return f'<p role="status">{t("Thelyn release catalogue is not configured or available.", "Der Thelyn-Versionskatalog ist nicht konfiguriert oder verfügbar.")}</p>' + update_result(self_update,t)
    state = status.get("status")
    labels = {"fresh":t("Current result","Prüfung aktuell"),"stale":t("Stale result","Prüfung veraltet"),
              "unavailable":t("Source unavailable","Quelle nicht erreichbar"),"unchecked":t("Not checked","Noch nicht geprüft"),
              "not_configured":t("Not configured","Nicht konfiguriert")}
    source_note = (f'<p>{t("No release catalogue source is configured. The system cannot determine whether a newer version exists.", "Es ist keine Quelle für den Versionskatalog eingerichtet. Das System kann nicht feststellen, ob eine neuere Version verfügbar ist.")}</p>'
                   if state == "not_configured" else "")
    body=(f'<section><h2>{t("Release check","Versionsprüfung")}</h2><p role="status">{labels.get(state,t("Unknown","Unbekannt"))}</p>'
          + source_note +
          f'<p>{t("Last successful check","Letzte erfolgreiche Prüfung")}: {local_stamp(status.get("last_success"))}</p>'
          f'<form action="{e(refresh_path)}" method="post"><input type="hidden" name="csrf" value="{e(csrf)}">'
          f'<button type="submit">{t("Check now","Jetzt prüfen")}</button></form></section>')
    def card(name, row, *, core=False):
        installed=row.get("installed")
        latest=(row.get("latest") or {}).get("version")
        compared = row.get("newer") if state=="fresh" and installed and latest else None
        update = (t("Update available","Update verfügbar") if compared is True else
                  t("No newer version found","Keine neuere Version gefunden") if compared is False else
                  t("Version comparison unconfirmed","Versionsvergleich unbestätigt"))
        action = ""
        if core and isinstance(channel_status,dict) and channel_status.get("status") == "fresh":
            from .release_channels import PUBLIC_RELEASE_REPOSITORY
            chosen = (channel_status.get("versions") or {}).get(channel_status.get("channel"))
            if (PUBLIC_RELEASE_REPOSITORY and isinstance(chosen,dict)
                    and chosen.get("version") == latest and chosen.get("tag") == latest):
                from .release_check import version_key
                from urllib.parse import quote
                if version_key(latest) is not None:
                    url = "https://github.com/" + PUBLIC_RELEASE_REPOSITORY + "/releases/tag/" + quote(latest,safe="")
                    action = f'<div><a href="{e(url)}" target="_blank" rel="noopener noreferrer">{t("Changelog","Änderungsprotokoll")}</a></div>'
                    if compared is True:
                        if update_enabled and (self_update if isinstance(self_update,dict) else {}).get("status") not in {"queued","running","busy"}:
                            button = (f'<form class="release-update-inline" action="{UPDATE_PATH}" method="post">'
                                      f'<input type="hidden" name="csrf" value="{e(csrf)}">'
                                      f'<input type="hidden" name="version" value="{e(latest)}">'
                                      f'<input type="hidden" name="channel" value="{e(channel_status["channel"])}">'
                                      f'<button type="submit">{t("Update","Aktualisieren")}</button></form>')
                            action = button + action
                        elif not update_enabled:
                            action += f'<p>{t("Automatic update worker is not configured. See the installation upgrade guide.","Der Update-Dienst ist nicht eingerichtet. Siehe Installations-/Upgrade-Anleitung.")}</p>'
        return (f'<section><h3>{e(name)}</h3><p role="status">{update}</p>'
                f'<dl><dt>{t("Installed","Installiert")}</dt><dd>{e(installed)}</dd>'
                f'<dt>{t("Latest version","Neueste Version")}</dt><dd>{e(latest)}{action}</dd></dl>')
    body += card("Thelyn",status.get("commander",{}), core=True) + '</section>'
    body += f'<h2>{t("Registered Host Agents","Registrierte Host-Agents")}</h2>'
    roster=status.get("agents",{})
    items=roster.get("items") or []
    if not items:
        roster_state=roster.get("status")
        body += (f'<p>{t("No registered Host Agents","Keine registrierten Host-Agents")}</p>' if roster_state=="configured" else
                 f'<p role="status">{t("Agent roster not available or configured","Agentenliste nicht verfügbar oder eingerichtet")}</p>')
        candidate=(status.get("agent",{}).get("latest") or {}).get("version")
        if candidate:
            body += f'<p>{t("Latest catalog Agent version","Neueste Agent-Katalogversion")}: {e(candidate)}</p>'
    for row in items:
        body += card(row.get("agent"),row)
        if row.get("status") != "reported":
            body += f'<p>{t("Agent report unavailable","Agentenmeldung fehlt")}</p>'
        else:
            body += f'<p>{t("Compatibility not verified","Kompatibilität nicht geprüft")}</p>'
        body += '</section>'
    body += f'<p><a href="{e(agent_page)}">{t("Open Host Agent overview and manual updates","Host-Agent-Übersicht und manuelle Updates öffnen")}</a></p>'
    return body + update_result(self_update,t)
