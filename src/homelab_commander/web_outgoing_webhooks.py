"""Operator-facing outgoing webhook configuration and redacted delivery history."""
from __future__ import annotations

import hashlib
from html import escape
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit, urlunsplit
from .web_triage_labels import local_stamp
from threading import Lock

from . import platform_events, platform_webhooks, webhook_out

PATH = "/operator/webhooks/outgoing"


class ConfigConflict(ValueError):
    pass


class OutgoingWebhookEditor:
    def __init__(self, environ):
        self.environ = environ
        self.path = Path(environ[webhook_out.ENV])
        self.lock = Lock()

    @classmethod
    def from_env(cls, environ):
        if not environ.get(webhook_out.ENV) or not environ.get(platform_webhooks.STATE_ENV):
            return None
        return cls(environ)

    def targets(self):
        return webhook_out._destinations(self.environ)

    @staticmethod
    def revision(targets):
        return hashlib.sha256(json.dumps(targets, sort_keys=True).encode()).hexdigest()

    def store(self):
        return platform_webhooks.from_env(self.environ)

    def save(self, form):
        def one(name):
            values = form.get(name, [])
            if len(values) != 1:
                raise ValueError
            return values[0]

        action, name, revision = (one(key) for key in ("action", "name", "revision"))
        if not webhook_out._NAME.fullmatch(name):
            raise ValueError
        with self.lock:
            targets = self.targets()
            if revision != self.revision(targets):
                raise ConfigConflict
            if action == "test":
                if set(form) != {"csrf", "action", "name", "revision"} or name not in targets:
                    raise ValueError
                self.store().test(name)
                return "queued"
            if action == "delete":
                if set(form) != {"csrf", "action", "name", "revision"} or name not in targets:
                    raise ValueError
                del targets[name]
            elif action in {"create", "save"}:
                if set(form) - {"csrf", "action", "name", "revision", "url", "headers", "payload",
                                "enabled", "events", "clear_headers", "standard_payload"}:
                    raise ValueError
                if (action == "create") != (name not in targets):
                    raise ConfigConflict
                row = dict(targets.get(name, {}))
                for flag in ("enabled", "clear_headers", "standard_payload"):
                    if form.get(flag, []) not in ([], ["1"]):
                        raise ValueError
                row["enabled"] = bool(form.get("enabled"))
                row["events"] = form.get("events", [])
                url, headers, payload = (one(key).strip() for key in ("url", "headers", "payload"))
                if url:
                    row["url"] = url
                if form.get("clear_headers"):
                    row.pop("headers", None)
                elif headers:
                    row["headers"] = json.loads(headers)
                if form.get("standard_payload"):
                    row.pop("payload", None)
                elif payload:
                    row["payload"] = json.loads(payload)
                webhook_out.destination_spec(row, allow_disabled=True)
                examples = {entry["event_type"]: entry["example"]
                            for entry in platform_events.catalogue()["events"]}
                for kind in row["events"]:
                    platform_webhooks.render_payload(row.get("payload"), examples[kind])
                if row.get("payload") is not None and not isinstance(row["payload"], dict):
                    raise ValueError
                targets[name] = row
            else:
                raise ValueError
            self._write(targets)
            return "saved"

    def _write(self, targets):
        # Same protected file as the sender. Replay workers and gateway readers
        # only ever see complete old/new data, not a partially written update.
        fd, scratch = tempfile.mkstemp(prefix=".outgoing-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"destinations": targets}, file, indent=2, allow_nan=False)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(scratch, self.path)
        finally:
            if os.path.exists(scratch):
                os.unlink(scratch)


def receiver_display(raw):
    """Expose the real receiver authority, not possible path/query credentials."""
    if not isinstance(raw,str):
        return None
    try:
        parts = urlsplit(raw)
        if parts.scheme not in ("http","https") or not parts.hostname:
            return None
        host = parts.hostname
        if ":" in host:
            host = "["+host+"]"
        port = parts.port
        authority = host + (":"+str(port) if port is not None else "")
        path = "/…" if parts.path not in ("","/") else parts.path
        return urlunsplit((parts.scheme,authority,path,"…" if parts.query else "",""))
    except ValueError:
        return None


def render(editor, csrf, translate, *, notice="", page=0):
    t = translate
    targets = editor.targets()
    rev = editor.revision(targets)
    store = editor.store()
    events = platform_events.catalogue()["events"]
    def e(value):
        return escape(str(value if value is not None else "—"), quote=True)

    def state_label(value):
        states = {"valid":t("Valid","Gültig"),"invalid":t("Invalid","Ungültig"),
                  "unavailable":t("Unavailable","Nicht verfügbar"),"removed":t("Removed","Entfernt"),
                  "pending":t("Pending","Ausstehend"),"retry":t("Retry scheduled","Wiederholung geplant"),
                  "delivering":t("Delivering","Wird zugestellt"),"delivered":t("Delivered","Zugestellt"),
                  "failed":t("Failed","Fehlgeschlagen"),"transient":t("Temporary failure","Vorübergehender Fehler"),
                  "permanent":t("Permanent failure","Dauerhafter Fehler")}
        return states.get(value,value if value is not None else t("Not sent yet","Noch nicht gesendet"))

    def form(action, name=None):
        return (f'<form method="post" action="{PATH}">'
                f'<input type="hidden" name="csrf" value="{e(csrf)}">'
                f'<input type="hidden" name="revision" value="{rev}">'
                f'<input type="hidden" name="action" value="{action}">'
                + (f'<input type="hidden" name="name" value="{e(name)}">' if name else
                   f'<label>{t("Name", "Name")} <input name="name" required></label>'))

    def fields(row):
        result = (f'<label><input type="checkbox" name="enabled" value="1"'
                  + (" checked" if row.get("enabled", True) else "") + f'> {t("Enabled", "Aktiv")}</label>'
                  f'<label>{t("Destination URL (leave blank to keep existing)", "Ziel-URL (leer lassen zum Beibehalten)")} '
                  '<input name="url" type="url" autocomplete="off"></label>'
                  f'<p>{t("Receiver address (credential-bearing path/query omitted):", "Empfängeradresse (möglicherweise schlüsselhaltiger Pfad/Abfrage ausgeblendet):")} {e(receiver_display(row.get("url")))}</p>'
                  f'<label>{t("Optional headers as JSON object (blank keeps existing)", "Optionale Header als JSON-Objekt (leer = beibehalten)")}'
                  '<textarea name="headers" placeholder="JSON object"  autocomplete="off"></textarea></label>'
                  f'<p>{t("Header names:", "Header-Namen:")} {e(", ".join(row.get("headers", {})))}</p>'
                  f'<label><input type="checkbox" name="clear_headers" value="1"> {t("Remove custom headers", "Eigene Header entfernen")}</label>'
                  f'<label>{t("Custom JSON object (blank keeps existing; $field references event fields)", "Eigenes JSON-Objekt (leer = beibehalten; $field verweist auf Ereignisfelder)")}'
                  '<textarea name="payload" placeholder="JSON object" ></textarea></label>'
                  f'<p>{t("Payload:", "Nutzdaten:")} {t("Custom", "Benutzerdefiniert") if row.get("payload") is not None else t("Standard", "Standard")}</p>'
                  f'<label><input type="checkbox" name="standard_payload" value="1"> {t("Use standard payload", "Standard-Nutzdaten verwenden")}</label>'
                  f'<fieldset><legend>{t("Select events", "Ereignisse auswählen")}</legend>')
        selected = row.get("events", [])
        group = None
        for entry in events:
            if not entry["selectable"]:
                continue
            if entry["group"] != group:
                group = entry["group"]
                result += f'<h3>{e(group)}</h3>'
            kind = entry["event_type"]
            source = (t("reserved, not emitted yet", "reserviert, noch nicht ausgelöst")
                      if entry["source"] == "reserved" else entry["source"])
            result += (f'<label title="{e(entry["trigger"])}"><input type="checkbox" name="events" value="{e(kind)}"'
                       + (" checked" if kind in selected else "") + f'> {e(kind)} ({e(source)})</label> ')
        return result + '</fieldset>'

    content = f'<p>{t("Outgoing webhook destinations", "Ausgehende Webhook-Ziele")}</p>'
    if not targets:
        content += f'<p>{t("No outgoing destinations configured yet.", "Noch keine ausgehenden Ziele konfiguriert.")}</p>'
    if notice == "queued":
        content += f'<p>{t("Test queued for delivery. See status and history below.", "Test zum Versand eingereiht. Status und Verlauf stehen unten.")}</p>'
    elif notice == "saved":
        content += f'<p>{t("Configuration saved.", "Konfiguration gespeichert.")}</p>'
    for name, row in sorted(targets.items()):
        status = store.status(name)
        last = status["last_delivery"] or {}
        content += (f'<section><h2>{e(name)}</h2><p>{t("Configuration", "Konfiguration")}: {e(state_label(status["configuration"]))}; '
                    f'{t("Last delivery", "Letzte Zustellung")}: {e(state_label(last.get("state")))} · {local_stamp(last.get("last_at"))} · HTTP {e(last.get("http_status"))}</p>'
                    + form("save", name) + fields(row)
                    + f'<button type="submit">{t("Save", "Speichern")}</button></form>'
                    + form("test", name) + f'<button type="submit">{t("Send test", "Test senden")}</button></form>'
                    + form("delete", name) + f'<button type="submit">{t("Remove destination", "Ziel entfernen")}</button></form></section>')
    content += ('<section><h2>' + t("New destination", "Neues Ziel") + '</h2>' + form("create")
                + fields({}) + f'<button type="submit">{t("Create", "Anlegen")}</button></form></section>')
    content += f'<section><h2>{t("Delivery history (7 days)", "Zustellverlauf (7 Tage)")}</h2><ul>'
    rows = store.history(limit=51, offset=page * 50)
    for row in rows[:50]:
        content += ('<li>' + local_stamp(row.get("occurred")) + ' · ' + ' · '.join(
                    e(state_label(row.get(key)) if key == "state" else row.get(key))
                    for key in ("destination", "kind", "state", "attempt", "http_status", "error", "event_id")) + '</li>')
    if not rows:
        content += f'<li>{t("No deliveries in the retained history.", "Keine Zustellungen im gespeicherten Verlauf.")}</li>'
    content += '</ul>'
    if page:
        content += f'<a href="{PATH}?page={page-1}">{t("Previous", "Zurück")}</a> '
    if len(rows) > 50:
        content += f'<a href="{PATH}?page={page+1}">{t("Next", "Weiter")}</a>'
    return content + '</section>'
