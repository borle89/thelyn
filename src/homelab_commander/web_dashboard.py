"""Compact operator dashboard using bounded, existing evidence; never runs checks."""
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qs
import sqlite3

from . import history
from .host_client import HostClientError
from .release_check import version_key

COOKIE = "thelyn_overview_categories"
CATEGORIES = {
    "approvals": ("Open approvals", "Offene Freigaben"),
    "connections": ("Connection losses", "Verbindungsverluste"),
    "updates": ("Available updates", "Verfügbare Updates"),
    "errors": ("Failed actions", "Fehlgeschlagene Aktionen"),
    "diagnoses": ("Completed diagnoses", "Abgeschlossene Diagnosen"),
    "backups": ("Confirmed backups", "Bestätigte Sicherungen"),
}
AGENTS = "/operator/host-agents"
TUNE = "/operator/tune"
THELYN = "/operator/tune/thelyn"
HISTORY = "/operator/history"
TRIAGE = "/operator/triage"
BACKUP = "/operator/turnback"
APPROVALS = "/operator/approvals"
LIMIT = 10
_SOURCE_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, HostClientError)
_FAILURE = {"failed", "error", "failure", "failing", "denied", "timeout", "timed_out", "backup_failed"}


def filters(query, remembered=None):
    """Only non-sensitive preference identifiers go into the browser cookie."""
    params = parse_qs(query, keep_blank_values=True, max_num_fields=16)
    if params.get("dashboard_filter") == ["1"]:
        selected = tuple(k for k in CATEGORIES if k in params.get("category", []))
        value = ".".join(selected) or "-"
        return selected, f"{COOKIE}={value}; Path=/; Max-Age=31536000; SameSite=Lax; HttpOnly"
    if remembered is not None:
        if remembered == "-":
            return (), None
        values = remembered.split(".")
        if all(v in CATEGORIES for v in values):
            return tuple(k for k in CATEGORIES if k in values), None
    return tuple(CATEGORIES), None


def retained(path, audit_path):
    """Read the newest relevant evidence by category, not just the first ten tool calls."""
    since = (datetime.now(timezone.utc) - timedelta(days=history.DEFAULT_DAYS)).isoformat()
    if path:
        from .history_store import Store
        try:
            store = Store(path)
            rows = []
            for selector in ({"kind": "diagnosis"}, {"outcome": "failed"}, {"outcome": "error"},
                             {"outcome": "failure"}, {"outcome": "denied"}, {"outcome": "timeout"},
                             {"outcome": "failing"}, {"outcome": "down"}, {"outcome": "firing"}):
                result, _ = store.page({"since": since, **selector}, limit=LIMIT)
                rows.extend(result)
            return list({tuple(row.get(k) for k in history.FIELDS): row for row in rows}.values()), True
        except _SOURCE_ERRORS:
            pass
    if audit_path:
        try:
            rows, _ = history.audit(audit_path)
            return [r for r in rows if history.stamp(r.get("time")) and history.stamp(r["time"]) >= history.stamp(since)], True
        except _SOURCE_ERRORS:
            pass
    return [], False


def package_summary(actions):
    """Only cached package candidates; no check or installation action on GET."""
    if actions is None:
        return None, False
    count, complete = 0, True
    try:
        targets = actions[0]()
        if not isinstance(targets, (list, tuple)):
            return None, False
        for target in targets[:20]:
            try:
                view = actions[1](target)
                data = view.get("report")
                packages = data.get("packages") if isinstance(data, dict) else None
                if view.get("status") == "unsupported":
                    continue
                if view.get("status") != "checked_cached" or view.get("evidence_state") != "fresh" or not isinstance(packages, list):
                    complete = False
                    continue
                count += len([item for item in packages if isinstance(item, dict)])
            except _SOURCE_ERRORS:
                complete = False
        complete = complete and len(targets) <= 20
    except _SOURCE_ERRORS:
        return None, False
    return count, complete


def _available_server(status):
    if not isinstance(status, dict) or status.get("status") != "fresh":
        return None
    latest = status.get("versions", {}).get(status.get("channel"))
    latest = latest.get("version") if isinstance(latest, dict) else None
    installed, available = version_key(status.get("installed")), version_key(latest)
    return (available > installed) if installed is not None and available is not None else None


def _time(value):
    dt = history.stamp(value)
    if dt is None:
        return ""
    return (f'<time data-local-time datetime="{escape(dt.isoformat(timespec="seconds"), quote=True)}">'
            f'{escape(dt.strftime("%Y-%m-%d %H:%M:%S UTC"))}</time> · ')


def render(t, *, signed, snap=None, release=None, tune_actions=None, pending_count=None,
           history_path=None, audit_path=None, turnback=None, chosen=tuple(CATEGORIES)):
    """No private evidence is collected or rendered without valid operator authentication."""
    if not signed:
        return (f'<section class="overview-summary"><h2>{t("Overview", "Übersicht")}</h2>'
                f'<p>{t("Sign in to see system status and important messages.", "Melde dich an, um Systemstatus und wichtige Meldungen zu sehen.")}</p>'
                '</section>')
    snap = snap or {}
    items = snap.get("items")
    rows = items if isinstance(items, list) and all(isinstance(x, dict) for x in items) else None
    connected = sum(row.get("connection") == "connected" for row in rows or ())
    offline = sum(row.get("connection") == "offline" for row in rows or ())
    unknown = len(rows or ()) - connected - offline
    newer = sum(row.get("newer") is True for row in rows or ()) if snap.get("release_status") == "fresh" else None
    versions_complete = rows is not None and newer is not None and all(
        row.get("newer") is not None and row.get("installation") == "complete" for row in rows)
    packages, packages_complete = package_summary(tune_actions)
    server_newer = _available_server(release)
    events, history_available = retained(history_path, audit_path)
    failures = [r for r in events if str(r.get("outcome")).casefold() in _FAILURE and r.get("kind") in {"audit", "job", "diagnosis", "external"}]
    lines = []
    messages = []
    def summary(label, value, route):
        lines.append(f'<li><a href="{escape(route, quote=True)}">{escape(label)}</a> · {escape(value)}</li>')
    def current(category, message, route):
        messages.append((category, None, message, route))
    def past(category, when, message, route):
        if history.stamp(when):
            messages.append((category, when, message, route))
    if rows is None:
        agent_text = t("Connection status unknown", "Verbindungsstatus unbekannt")
    else:
        agent_text = f'{connected}/{len(rows)} {t("connected", "verbunden")} · {offline} {t("unreachable", "nicht erreichbar")}'
        if unknown:
            agent_text += f' · {unknown} {t("unknown", "unbekannt")}'
    if rows == []:
        agent_updates = t("No Host Agents", "Keine Host-Agenten")
    elif snap.get("release_configured") is False:
        agent_updates = t("Update source not configured", "Keine Update-Quelle eingerichtet")
    elif versions_complete:
        agent_updates = (t("1 update available", "1 Update verfügbar") if newer == 1
                         else f'{newer} {t("updates available", "Updates verfügbar")}' if newer
                         else t("All up to date", "Alle aktuell"))
    else:
        agent_updates = t("Updates not checked", "Updates nicht geprüft")
    agent_text += " · " + agent_updates
    summary(t("Host Agents", "Host-Agenten"), agent_text, AGENTS)
    if offline:
        current("connections", f'{offline} {t("Host Agents unreachable", "Host-Agenten nicht erreichbar")}', AGENTS)

    known_updates = []
    if server_newer:
        known_updates.append(t("MCP update available", "MCP-Update verfügbar"))
        current("updates", known_updates[-1], THELYN)
    if newer:
        known_updates.append(f'{newer} {t("Agent updates", "Agent-Updates")}')
        current("updates", known_updates[-1], AGENTS)
    if packages:
        known_updates.append(f'{packages} {t("known package updates", "bekannte Paketupdates")}')
        current("updates", known_updates[-1], TUNE)
    # Do not claim that every possible update source has been checked.
    if not known_updates:
        updates = t("No known updates", "Keine bekannten Updates") if (versions_complete or packages_complete or server_newer is not None) else t("Not checked", "Nicht geprüft")
    else:
        updates = " · ".join(known_updates)
    if not (versions_complete and packages_complete and server_newer is not None):
        updates += " · " + t("some sources unknown", "Quellen teilweise unbekannt")
    summary(t("Updates", "Updates"), updates, TUNE if tune_actions else THELYN)
    if pending_count is not None:
        summary(t("Approvals", "Freigaben"), f'{pending_count} {t("open", "offen")}', APPROVALS)
        if pending_count:
            current("approvals", f'{pending_count} {t("open approvals", "offene Freigaben")}', APPROVALS)
    summary(t("Recent errors", "Letzte Fehler"),
            (f'{len(failures)} {t("retained recent indications", "gespeicherte aktuelle Hinweise")}'
             if failures else (t("No retained error indications", "Keine gespeicherten Fehlerhinweise") if history_available
                               else t("History unavailable", "Verlauf nicht verfügbar"))), HISTORY)
    for row in events:
        kind, state = row.get("kind"), str(row.get("outcome")).casefold()
        when = row.get("time")
        target = history.label(row.get("target"))
        suffix = " · " + target if target else ""
        if kind == "diagnosis":
            # Use known normalized diagnosis state, never arbitrary tool output.
            label = {"healthy": t("healthy", "gesund"), "failing": t("problem found", "Problem erkannt"),
                     "incomplete": t("incomplete", "unvollständig")}.get(state)
            if label:
                past("diagnoses", when, t("Diagnosis completed", "Diagnose abgeschlossen") + " · " + label + suffix, TRIAGE)
        elif kind in {"audit", "job", "external"} and state in _FAILURE | {"down", "firing"}:
            past("errors", when, t("Action or monitoring error", "Aktions- oder Überwachungsfehler") + suffix, HISTORY)
    if turnback:
        try:
            state = turnback.read()
            latest = state.get("last_success")
            if isinstance(latest, dict) and isinstance(latest.get("day"), str):
                day = latest["day"]
                # Turnback stores a day, not the exact completion time. Never invent one.
                if len(day) == 10 and history.stamp(day + "T00:00:00Z"):
                    messages.append(("backups", None, t("Last confirmed backup", "Letzte bestätigte Sicherung") + " · " + day, BACKUP))
            if state.get("status") == "backup_failed":
                current("errors", t("Backup not confirmed", "Sicherung nicht bestätigt"), BACKUP)
        except _SOURCE_ERRORS:
            pass
    active = [m for m in messages if m[0] in chosen and m[1] is None]
    dated = sorted((m for m in messages if m[0] in chosen and m[1] is not None),
                   key=lambda m: history.stamp(m[1]), reverse=True)
    visible = (active + dated)[:LIMIT]
    choices = "".join(f'<label><input type="checkbox" name="category" value="{key}"'
                      f'{" checked" if key in chosen else ""}> {escape(t(*label))}</label> '
                      for key, label in CATEGORIES.items())
    list_html = "".join(f'<li data-category="{category}">{_time(when) if when else ""}'
                        f'<a href="{escape(route, quote=True)}">{escape(message)}</a></li>'
                        for category, when, message, route in visible)
    if not list_html:
        list_html = f'<li>{t("No matching messages", "Keine passenden Meldungen")}</li>'
    return (f'<section class="overview-summary"><h2>{t("System status", "Systemstatus")}</h2><ul>'
            + "".join(lines) + '</ul></section>'
            + f'<section class="overview-messages"><h2>{t("Important messages", "Wichtige Meldungen")}</h2>'
            + f'<details class="overview-filter"><summary>{t("Customize messages", "Meldungen anpassen")}</summary>'
            + '<form action="/" method="get"><input type="hidden" name="dashboard_filter" value="1">'
            + choices + f'<button type="submit">{t("Apply", "Übernehmen")}</button></form></details>'
            + f'<ul id="overview-messages">{list_html}</ul><p>{t("Current notices and up to ten latest retained messages.", "Aktuelle Hinweise und bis zu zehn letzte gespeicherte Meldungen.")}</p></section>')

