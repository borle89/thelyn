"""Operator-only host uninstall view helpers; no MCP action exposure."""
from html import escape
from urllib.parse import parse_qs
from hmac import compare_digest
from .agent_uninstall import _AGENT


def render_row(item, csrf, path, translate):
    t = translate
    aid = escape(item["agent_id"], quote=True)
    job = item.get("uninstall")
    text = ""
    if job and job["status"] in ("pending", "failed"):
        text += render_result(job, t)
    # A browser confirmation only; existing operator authentication and CSRF
    # are used, not a second login or extra approval queue.
    title = f"agent-uninstall-title-{aid}"
    text += (
        '<div class="agent-uninstall">'
        f'<button type="button" class="danger-button" data-agent-uninstall-open>{t("Uninstall", "Deinstallieren")}</button>'
        f'<dialog aria-labelledby="{title}" class="agent-uninstall-modal">'
        f'<h2 id="{title}">{t("Uninstall Host Agent", "Host-Agent deinstallieren")}: {aid}</h2>'
        f'<p>{t("Remove this Host Agent, its updater, services, and owned local files? History is retained.", "Diesen Host-Agenten, seinen Updater, Dienste und eigene lokale Dateien entfernen? Die History bleibt erhalten.")}</p>'
        f'<form method="post" action="{path}/uninstall">'
        f'<input type="hidden" name="csrf" value="{escape(csrf,quote=True)}">'
        f'<input type="hidden" name="agent_id" value="{aid}">'
        f'<button type="button" data-agent-uninstall-cancel autofocus>{t("Cancel", "Abbrechen")}</button> '
        f'<button type="submit" class="danger-button">{t("Confirm uninstall", "Deinstallation bestätigen")}</button>'
        '</form></dialog></div>'
    )
    return text


SCRIPT_PATH = "/operator/host-agents/uninstall.js"
SCRIPT = b"""'use strict';
for (const section of document.querySelectorAll('.agent-uninstall')) {
    const opener = section.querySelector('[data-agent-uninstall-open]');
    const cancel = section.querySelector('[data-agent-uninstall-cancel]');
    const dialog = section.querySelector('dialog');
    opener.addEventListener('click', () => dialog.showModal());
    cancel.addEventListener('click', () => dialog.close());
}
"""


def render_result(job, t):
    status = job.get("status")
    labels = {"pending":t("Uninstall requested; authenticated completion still pending.","Deinstallation angefordert; bestätigter Abschluss steht noch aus."),
              "completed":t("Host Agent removed; History retained.","Host-Agent entfernt; History bleibt erhalten."),
              "failed":t("Host cleanup failed; registration retained.","Deinstallation fehlgeschlagen; Kopplung bleibt erhalten.")}
    body = f'<p role="status">{labels.get(status,t("Uninstall not confirmed.","Deinstallation nicht bestätigt."))}</p>'
    if status != "completed" and job.get("local_command"):
        body += (f'<p>{t("If the agent is unavailable, run this locally as root (an uninstall-capable updater is required).", "Wenn der Agent nicht erreichbar ist, lokal als root ausführen (Updater mit Deinstallationsfunktion erforderlich).")}</p>'
                 f'<pre><code>{escape(job["local_command"])}</code></pre>')
        if job.get("receipt_retry_command"):
            body += (f'<p>{t("If local cleanup already finished but the connection failed, replay the saved signed receipt instead.", "Wenn die lokale Deinstallation bereits fertig war und nur die Verbindung fehlschlug, stattdessen den gespeicherten signierten Nachweis erneut senden.")}</p>'
                     f'<pre><code>{escape(job["receipt_retry_command"])}</code></pre>')
    return body


def parse_start(handler, expected_csrf):
    if (len(handler.headers.get_all("Content-Length", [])) != 1
        or handler.headers.get("Transfer-Encoding")
        or handler.headers.get_content_type() != "application/x-www-form-urlencoded"):
        raise ValueError("invalid form")
    length = int(handler.headers["Content-Length"])
    if not 0 < length <= 2048:
        raise ValueError("invalid form")
    form = parse_qs(handler.rfile.read(length).decode(), keep_blank_values=True, strict_parsing=True, max_num_fields=2)
    if set(form)!={"csrf","agent_id"} or any(len(v)!=1 for v in form.values()):
        raise ValueError("invalid form")
    if not compare_digest(form["csrf"][0].encode(),expected_csrf.encode()):
        raise PermissionError("csrf")
    aid = form["agent_id"][0]
    if not _AGENT.fullmatch(aid):
        raise ValueError("invalid agent id")
    return aid
