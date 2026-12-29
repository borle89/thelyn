"""Operator Update Center presentation for native cached package findings."""
from datetime import datetime, timezone
from html import escape
import json
import secrets
from urllib.parse import urlencode

PATH = "/operator/tune"


def actions(env):
    from .host_client import _gateway_call, _gateway_pages, _managed_profiles, package_candidates, package_check
    native = bool(env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"))
    if not native and not env.get("HOMELAB_COMMANDER_SSH_STATE"):
        return None

    def targets():
        ssh = ["ssh:" + alias for alias in sorted(_managed_profiles(env))]
        if not native:
            return ssh
        report = _gateway_pages("package_targets")
        items = report.get("items") if isinstance(report, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ValueError("Invalid Tune host list")
        return items + ssh

    return (targets,
            lambda identity, offset=0: package_candidates(identity, offset) if identity.startswith("ssh:") else _gateway_call(identity, {"operation": "package_candidates", **({"offset": offset} if offset else {})}),
            lambda identity: package_check(identity) if identity.startswith("ssh:") else _gateway_call(identity, {"operation": "package_check"}))


def worker_available(identity):
    from .host_client import _gateway_call
    if identity.startswith("ssh:"):
        return True
    reply = _gateway_call(identity, {"operation": "package_worker"})
    return reply == {"available": True}


def job_status(identity, job_id, offset=0):
    from .host_client import _gateway_call, _is_package_job, package_job_status
    if identity.startswith("ssh:"):
        return package_job_status(identity, job_id, offset)
    request = {"operation": "package_job_status", "job_id": job_id}
    if offset:
        request["offset"] = offset
    if not _is_package_job(request):
        raise ValueError("Invalid host package job id")
    result = _gateway_call(identity, request)
    if not isinstance(result, dict) or result.get("job_id") != job_id:
        raise ValueError("Unconfirmed host package job status")
    return result


def start_package_job(server, identity, job_id, mode, names):
    from .host_client import _is_package_job, outbound_target_for_identity
    if mode not in ("refresh", "selected", "all"):
        raise ValueError("Invalid host package action")
    params = {"job_id": job_id, "action": "refresh" if mode == "refresh" else "apply",
              "all": mode == "all", "packages": names}
    if not _is_package_job({"operation": "package_job", **params}):
        raise ValueError("Invalid host package selection")
    result = server.invoke_operator("host-agent.package_job", {"target": identity if identity.startswith("ssh:") else outbound_target_for_identity(identity), **params})
    if not isinstance(result, dict) or result.get("isError") is not False:
        raise ValueError("Host job not accepted or acceptance uncertain")
    try:
        payload = json.loads(result["content"][0]["text"])
    except (ValueError, KeyError, TypeError, IndexError):
        raise ValueError("Host job acceptance unconfirmed") from None
    if payload.get("status") != "accepted" or payload.get("job_id") != job_id:
        raise ValueError("Host job acceptance unconfirmed")
    return payload


def package_form(target, csrf, mode, label):
    return (f'<form method="post" action="{PATH}/job">'
            f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
            f'<input type="hidden" name="target" value="{escape(target)}">'
            f'<input type="hidden" name="job" value="{secrets.token_hex(16)}">'
            f'<button type="submit" name="mode" value="{mode}">{label}</button></form>')


def render_job(target, job_id, result, t):
    url = PATH + "?" + urlencode({"target": target, "job": job_id})
    enabled = isinstance(result, dict)
    state = str(result.get("status", "unknown")) if enabled else "unknown"
    titles = {"queued": t("Queued", "Wartet"), "running": t("Running", "Läuft"),
              "applied": t("Installed versions verified", "Installierte Versionen bestätigt"),
              "refreshed": t("Repositories refreshed", "Paketquellen aktualisiert"),
              "partial": t("Partially applied", "Teilweise aktualisiert"),
              "no_change": t("No updates", "Keine Updates"),
              "not_candidate": t("Selection is no longer an update candidate", "Auswahl ist kein Update-Kandidat mehr"),
              "not_applied": t("No update applied", "Kein Update angewendet"),
              "failed": t("Failed", "Fehlgeschlagen"),
              "unconfirmed": t("Outcome unconfirmed", "Ergebnis unbestätigt"),
              "unsupported": t("Not supported", "Nicht unterstützt"),
              "candidate_unavailable": t("Package candidates unavailable", "Paketkandidaten nicht verfügbar")}
    body = (f'<section><h3>{t("Host package job", "Host-Paketauftrag")}</h3>'
            f'<p role="status">{escape(titles.get(state, t("Outcome unavailable", "Ergebnis nicht verfügbar")))}</p>'
            f'<p>{t("Job", "Auftrag")}: {escape(job_id)}</p>'
            f'<p><a href="{escape(url)}">{t("Refresh result", "Ergebnis aktualisieren")}</a></p>')
    if enabled:
        body += (f'<p>{t("Changed", "Aktualisiert")}: {escape(str(result.get("changed", 0)))} · '
                 f'{t("Unconfirmed", "Unbestätigt")}: {escape(str(result.get("unconfirmed", 0)))} · '
                 f'{t("Reboot", "Neustart")}: {escape(str(result.get("reboot", "not_checked")))}</p>')
        rows = result.get("changes")
        if isinstance(rows, list) and rows:
            body += f'<table><thead><tr><th>{t("Package", "Paket")}</th><th>{t("Before", "Vorher")}</th><th>{t("After", "Nachher")}</th><th>Status</th></tr></thead><tbody>'
            for row in rows:
                if isinstance(row, dict):
                    body += "<tr>" + "".join(f'<td>{escape(str(row.get(k) or "—"))}</td>' for k in ("name","before","after","status")) + "</tr>"
            body += "</tbody></table>"
        if result.get("next_offset") is not None:
            next_url = PATH + "?" + urlencode({"target": target, "job": job_id, "offset": result["next_offset"]})
            body += f'<p><a href="{escape(next_url)}">{t("Next results", "Weitere Ergebnisse")}</a></p>'
    return body + "</section>"


def stamp(value):
    if value is None:
        return "—"
    try:
        instant = datetime.fromtimestamp(value, tz=timezone.utc)
        return (f'<time data-local-time datetime="{instant.isoformat(timespec="seconds")}">'
                f'{instant.strftime("%Y-%m-%d %H:%M:%S UTC")}</time>')
    except (ValueError, TypeError, OverflowError, OSError):
        return "—"


CANDIDATE_CATEGORIES = ("linux", "proxmox", "docker", "container", "unknown")


def candidate_category(row):
    """Use only the reported provenance, not guesses based on package names."""
    category = row.get("category")
    origin = row.get("origin")
    return category if category in CANDIDATE_CATEGORIES and isinstance(origin, str) and origin.strip() else "unknown"


def render_candidate_groups(rows, candidates, can_install, t):
    groups = {category: [] for category in CANDIDATE_CATEGORIES}
    for row in rows:
        if isinstance(row, dict):
            groups[candidate_category(row)].append(row)
    counts = candidates.get("category_counts")
    total = candidates.get("total")
    complete_counts = (
        isinstance(counts, dict) and set(counts) == set(CANDIDATE_CATEGORIES)
        and type(total) is int and not candidates.get("truncated")
        and all(type(counts[cat]) is int and counts[cat] >= len(groups[cat]) for cat in groups)
        and sum(counts.values()) == total
    )
    paged = bool(candidates.get("offset") or candidates.get("next_offset") is not None
                 or candidates.get("truncated")
                 or (type(total) is int and total > len(rows)))
    titles = dict(zip(CANDIDATE_CATEGORIES, (
        "Linux", "Proxmox", "Docker", t("Container", "Container"),
        t("Unknown / other", "Unbekannt / Sonstige")
    )))
    body = '<div class="tune-candidate-groups">'
    for category, group in groups.items():
        count = counts[category] if complete_counts else len(group)
        if not count:
            continue
        if complete_counts and paged:
            label = f"{count} {t('total', 'insgesamt')}, {len(group)} {t('on this page', 'auf dieser Seite')}"
        elif paged:
            label = f"{count} {t('on this page', 'auf dieser Seite')}"
        else:
            label = str(count)
        body += (f'<details class="tune-candidate-group" data-category="{category}">'
                 f'<summary>{escape(titles[category])} ({escape(label)})</summary>')
        if not group:
            body += f'<p>{t("No candidates in this group on this page.", "Keine Kandidaten dieser Gruppe auf dieser Seite.")}</p>'
        else:
            body += (f'<div class="tune-candidate-table"><table><thead><tr><th>{t("Package", "Paket")}</th>'
                     f'<th>{t("Installed", "Installiert")}</th><th>{t("Available", "Verfügbar")}</th></tr></thead><tbody>')
            for row in group:
                name = escape(str(row.get("name") or "—"))
                first = (f'<label><input type="checkbox" name="package" value="{name}"> {name}</label>'
                         if can_install else name)
                body += f"<tr><td>{first}</td>" + "".join(f'<td>{escape(str(row.get(key) or "—"))}</td>'
                                             for key in ("installed_version", "available_version")) + "</tr>"
            body += '</tbody></table></div>'
        body += '</details>'
    return body + '</div>'


def render(targets, selected, report, csrf, translate, *, error=False, package_apply=False, job_id=None, job_result=None, worker_available=True):
    """Render one selected host; fields from agents are always escaped as data."""
    t = translate
    body = (f'<h2>{t("Host package updates", "Host-Paketupdates")}</h2>'
            f'<p>{t("Package findings use the host’s local cache. They do not prove repository freshness.", "Paketfunde stammen aus dem lokalen Cache des Hosts. Sie belegen keine Aktualität der Paketquellen.")}</p>')
    if error:
        body += f'<p role="status">{t("Package data unavailable.", "Paketdaten nicht erreichbar.")}</p>'
    if not targets:
        return body + f'<p>{t("No hosts available. Add a managed SSH profile or enroll a host agent.", "Keine Hosts verfügbar. Ein verwaltetes SSH-Profil hinzufügen oder einen Host-Agenten koppeln.")}</p>'
    body += (f'<form method="get" action="{PATH}"><label>{t("Host", "Host")} <select name="target">')
    for target in targets:
        body += (f'<option value="{escape(target)}"{" selected" if target == selected else ""}>'
                 f'{escape(target)}</option>')
    body += f'</select></label> <button type="submit">{t("Select host", "Host auswählen")}</button></form>'
    if selected is None:
        return body
    body += f'<section><h3>{escape(selected)}</h3>'
    if job_id is not None:
        body += render_job(selected, job_id, job_result, t)
    if package_apply and not worker_available:
        body += f'<p role="status">{t("Native package worker unavailable; a compatible full Agent installation is required.", "Paketdienst nicht verfügbar; eine kompatible vollständige Agent-Installation ist erforderlich.")}</p>'
    package_apply = package_apply and worker_available
    if package_apply and isinstance(report, dict) and (report.get("connection") == "connected" or selected.startswith("ssh:")) and report.get("status") != "unsupported":
        body += package_form(selected, csrf, "refresh", t("Check now", "Jetzt prüfen"))
        body += f'<p>{t("Refreshes repository metadata and checks candidates. Does not install updates.", "Aktualisiert die Paketquellen und prüft auf Updates. Installiert keine Updates.")}</p>'
    if not isinstance(report, dict) or report.get("status") != "unsupported":
        body += (f'<form method="post" action="{PATH}/check">'
                 f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
                 f'<input type="hidden" name="target" value="{escape(selected)}">'
                 f'<button type="submit">{t("Check now (local cache only)", "Jetzt prüfen (nur lokaler Cache)")}</button></form>')
    if not isinstance(report, dict):
        return body + f'<p role="status">{t("No confirmed package report available.", "Kein bestätigter Paketbericht verfügbar.")}</p></section>'
    status = {
        "checked_cached": t("Cached package check completed", "Lokale Paketprüfung abgeschlossen"),
        "unchecked": t("Not checked", "Nicht geprüft"),
        "unavailable": t("Check unavailable", "Prüfung nicht verfügbar"),
        "unsupported": t("Package checks not supported", "Paketprüfungen nicht unterstützt"),
    }.get(report.get("status"), t("Unknown", "Unbekannt"))
    evidence = {
        "fresh": t("Recent cached findings", "Aktuelle lokale Funde"),
        "stale": t("Stale findings", "Veraltete Funde"),
        "none": t("No confirmed findings", "Keine bestätigten Funde"),
    }.get(report.get("evidence_state"), t("Unknown", "Unbekannt"))
    connection = {"connected": t("Connected", "Verbunden"), "offline": t("Offline", "Offline")}.get(
        report.get("connection"), t("Unknown", "Unbekannt"))
    body += (f'<dl><dt>{t("Last check result", "Letztes Prüfergebnis")}</dt><dd>{status}</dd>'
             f'<dt>{t("Evidence", "Nachweis")}</dt><dd>{evidence}</dd>'
             f'<dt>{t("Connection", "Verbindung")}</dt><dd>{connection}</dd>'
             f'<dt>{t("Last attempt", "Letzter Versuch")}</dt><dd>{stamp(report.get("last_attempt"))}</dd>'
             f'<dt>{t("Last successful check", "Letzte erfolgreiche Prüfung")}</dt><dd>{stamp(report.get("last_success"))}</dd>'
             f'<dt>{t("Next scheduled check", "Nächste geplante Prüfung")}</dt><dd>{stamp(report.get("next_due"))}</dd>'
             f'<dt>{t("Reboot required", "Neustart erforderlich")}</dt><dd>{t("Not checked", "Nicht geprüft")}</dd></dl>')
    can_install = (package_apply and report.get("connection") == "connected"
                   and report.get("status") == "checked_cached" and report.get("evidence_state") == "fresh")
    candidates = report.get("report")
    if isinstance(candidates, dict):
        body += f'<p>{t("Package manager", "Paketmanager")}: {escape(str(candidates.get("manager") or "—"))}</p>'
        rows = candidates.get("packages")
        total = candidates.get("total")
        if total is not None:
            body += f'<p>{t("Total candidates", "Kandidaten insgesamt")}: {escape(str(total))}</p>'
        candidate_offset = candidates.get("offset", 0)
        if candidate_offset:
            prev = PATH + "?" + urlencode({"target": selected, "candidate_offset": max(0, candidate_offset - 100)})
            body += f'<p><a href="{escape(prev)}">{t("Previous candidates", "Vorherige Kandidaten")}</a></p>'
        if candidates.get("next_offset") is not None:
            nxt = PATH + "?" + urlencode({"target": selected, "candidate_offset": candidates["next_offset"]})
            body += f'<p><a href="{escape(nxt)}">{t("Next candidates", "Weitere Kandidaten")}</a></p>'
        if isinstance(rows, list) and rows:
            if can_install:
                body += (f'<form method="post" action="{PATH}/job">'
                         f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
                         f'<input type="hidden" name="target" value="{escape(selected)}">'
                         f'<input type="hidden" name="job" value="{secrets.token_hex(16)}">')
            body += render_candidate_groups(rows, candidates, can_install, t)
            if can_install:
                body += f'<button type="submit" name="mode" value="selected">{t("Install selected updates", "Ausgewählte Updates installieren")}</button></form>'
                body += package_form(selected, csrf, "all", t("Install all updates", "Alle Updates installieren"))
        elif rows == [] and not candidates.get("offset"):
            body += f'<p>{t("No updates available in the last successful cached check.", "Keine Updates verfügbar (letzte erfolgreiche lokale Prüfung).")}</p>'
        if candidates.get("truncated"):
            body += f'<p>{t("Candidate list is incomplete.", "Die Kandidatenliste ist unvollständig.")}</p>'
    if not package_apply and worker_available:
        body += (f'<p>{t("Package installation and repository refresh are not available in this page yet.", "Paketinstallation und Aktualisierung der Paketquellen sind hier noch nicht verfügbar.")}</p>')
    return body + "</section>"
