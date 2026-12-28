"""Operator-facing setup of existing incoming webhook inbox routes."""
from __future__ import annotations

import hashlib
from html import escape
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
from threading import Lock
from urllib.parse import urlencode, urlsplit, urlunsplit

from . import webhooks, monitoring_templates
from .proxmox import _private_file

PATH = "/operator/webhooks/incoming"


class ConfigConflict(ValueError):
    pass


class IncomingWebhookEditor:
    def __init__(self, environ):
        self.environ = environ
        self.path = Path(environ[webhooks.CONFIG])
        self.lock = Lock()

    @classmethod
    def from_env(cls, environ):
        return cls(environ) if environ.get(webhooks.CONFIG) else None

    def config(self):
        webhooks.load_settings(self.environ, allow_empty=True)
        return json.loads(_private_file(self.path, None))

    @staticmethod
    def revision(config):
        return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    def save(self, form):
        def one(name):
            values = form.get(name, [])
            if len(values) != 1:
                raise ValueError
            return values[0]

        action, revision = (one(key) for key in ("action", "revision"))
        name = one("name") if action != "retention" else ""
        if action != "retention" and not webhooks._ROUTE.fullmatch(name):
            raise ValueError
        with self.lock:
            config = self.config()
            routes = config["routes"]
            if revision != self.revision(config):
                raise ConfigConflict
            if action == "retention":
                if set(form) != {"csrf", "action", "revision", "retention_days"}:
                    raise ValueError
                config["retention_days"] = int(one("retention_days"))
            elif action == "delete":
                if set(form) != {"csrf", "action", "name", "revision"} or name not in routes:
                    raise ValueError
                del routes[name]
            elif action in {"create", "save"}:
                if set(form) != {"csrf", "action", "name", "revision", "template", "auth",
                                 "credential_ref", "delivery_header", "signature_header", "max_body", "mapping"}:
                    raise ValueError
                if (action == "create") != (name not in routes):
                    raise ConfigConflict
                row = {"max_body": int(one("max_body")), "delivery_header": one("delivery_header")}
                auth, ref, signature = one("auth"), one("credential_ref").strip(), one("signature_header")
                prior = routes.get(name, {}).get("auth") or {}
                if auth:
                    row["auth"] = {"kind": auth, "credential_ref": ref or prior.get("credential_ref")}
                    if auth == "hmac-sha256":
                        row["auth"]["signature_header"] = signature
                elif ref:
                    raise ValueError
                template, mapping = one("template"), one("mapping").strip()
                if template:
                    row["monitoring"] = {"source_format": template}
                    if mapping:
                        row["monitoring"]["mapping"] = json.loads(mapping)
                elif mapping:
                    raise ValueError
                routes[name] = row
            else:
                raise ValueError
            self._write(config)

    def _write(self, config):
        fd, scratch = tempfile.mkstemp(prefix=".incoming-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(config, file, indent=2, allow_nan=False)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            # Reuse the production validation contract; the candidate is private
            # and never visible to the active receiver until fully validated.
            webhooks.load_settings({webhooks.CONFIG: scratch}, allow_empty=True)
            os.replace(scratch, self.path)
        finally:
            if os.path.exists(scratch):
                os.unlink(scratch)


def receiver_address(mcp_address, route):
    """Reuse the configured MCP authority with the actual receiver path."""
    if not mcp_address or not webhooks._ROUTE.fullmatch(route):
        return ""
    try:
        parts = urlsplit(mcp_address)
        _ = parts.port
        if (parts.scheme not in ("http","https") or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.query or parts.fragment
                or parts.path not in ("","/","/mcp","/mcp/")):
            return ""
        return urlunsplit((parts.scheme,parts.netloc,"/webhooks/"+route,"",""))
    except (ValueError,TypeError):
        return ""


def render(editor, csrf, translate, *, saved=False, addresses=("", ""), copy_script=None):
    t = translate
    config = editor.config()
    rev = editor.revision(config)

    def e(value):
        return escape(str(value if value is not None else ""), quote=True)

    def address(value, key, caption):
        result = (f'<label for="{key}">{e(caption)}</label><div class="mcp-copy-row">'
                  f'<input readonly id="{key}" value="{e(value)}">')
        if copy_script:
            result += (f'<button type="button" class="icon-button" data-copy-input="{key}" '
                       f'aria-label="{t("Copy address", "Adresse kopieren")}" title="{t("Copy address", "Adresse kopieren")}">&#x2398;</button>')
        return (result + "</div>" +
                (f'<span id="{key}-status" role="status" data-copied="{t("Copied","Kopiert")}" '
                 f'data-manual="{t("Copy manually","Manuell kopieren")}"></span>' if copy_script else ""))

    def form(action, name=None):
        return (f'<form method="post" action="{PATH}">'
                f'<input type="hidden" name="csrf" value="{e(csrf)}">'
                f'<input type="hidden" name="revision" value="{rev}">'
                f'<input type="hidden" name="action" value="{action}">'
                + (f'<input type="hidden" name="name" value="{e(name)}">' if name else
                   f'<label>{t("Route name", "Routenname")} <input name="name" required></label>'))

    def select(name, caption, opts, current):
        return (f'<label>{caption} <select name="{name}">' +
                ''.join(f'<option value="{e(value)}"' + (' selected' if value == current else '')
                        + f'>{e(label)}</option>' for value, label in opts) + '</select></label>')

    def fields(row):
        auth = row.get("auth") or {}
        mon = row.get("monitoring") or {}
        mapping = json.dumps(mon["mapping"], ensure_ascii=False, indent=2) if "mapping" in mon else ""
        return (select("template", t("Provider template", "Anbietervorlage"),
                       [("", t("None / legacy", "Keine / bisherige Route"))] +
                       [(kind, kind) for kind in sorted(monitoring_templates.KINDS)], mon.get("source_format", ""))
                + select("auth", t("Authentication", "Authentifizierung"),
                         [("", t("None (private listener only)", "Keine (nur privater Empfänger)")),
                          ("bearer", "Bearer"), ("hmac-sha256", "HMAC-SHA256")], auth.get("kind", ""))
                + f'<label>{t("Protected credential reference (blank keeps existing)", "Geschützter Schlüsselverweis (leer = beibehalten)")}'
                  '<input name="credential_ref" autocomplete="off"></label>'
                + f'<p>{t("Credential reference configured:", "Schlüsselverweis eingerichtet:")} '
                  f'{t("yes", "ja") if auth.get("credential_ref") else t("no", "nein")}</p>'
                + f'<label>{t("Delivery header", "Zustellungsheader")} <input name="delivery_header" value="{e(row.get("delivery_header", "X-Commander-Delivery"))}"></label>'
                + f'<label>{t("Signature header (HMAC only)", "Signaturheader (nur HMAC)")} <input name="signature_header" value="{e(auth.get("signature_header", "X-Commander-Signature"))}"></label>'
                + f'<label>{t("Maximum body bytes", "Maximale Body-Bytes")} <input type="number" name="max_body" min="1" max="{webhooks.MAX_BODY}" value="{e(row.get("max_body", webhooks.MAX_BODY))}"></label>'
                + f'<label>{t("Optional generic field and state mapping (JSON)", "Optionale generische Feld- und Statuszuordnung (JSON)")}'
                  f'<textarea name="mapping">{e(mapping)}</textarea></label>')

    content = (f'<p>{t("Incoming events are read-only information, not commands. Configure the sender with the receiver path and existing protected credentials.", "Eingehende Ereignisse sind lesende Informationen, keine Befehle. Den Absender mit Empfängerpfad und geschützten Zugangsdaten einrichten.")}</p>'
               f'<p>{t("Changing a template can reinterpret older receipts; use a new route for a different provider. Removing a route retains its stored receipts.", "Eine andere Vorlage kann ältere Zustellungen anders interpretieren; für einen anderen Anbieter eine neue Route anlegen. Beim Entfernen bleiben gespeicherte Zustellungen erhalten.")}</p>')
    try:
        with closing(webhooks.Inbox(Path(config["inbox"]))._connect(read_only=True)) as db:
            row = db.execute("SELECT last_success FROM retention_status WHERE id=1").fetchone()
            last = row[0] if row else None
    except (OSError, sqlite3.Error, webhooks.WebhookError):
        last = None
    content += (f'<section><h2>{t("Monitoring retention", "Monitoring-Aufbewahrung")}</h2>'
                f'<p>{t("Expired monitoring receipts are removed hourly. History and audit records have separate policies.", "Abgelaufene Monitoring-Zustellungen werden stündlich entfernt. Für Verlauf und Audit gelten eigene Regeln.")}</p>'
                f'<p>{t("Last successful cleanup", "Letzte erfolgreiche Bereinigung")}: {e(last or t("not yet available", "noch nicht verfügbar"))}</p>'
                f'<form method="post" action="{PATH}"><input type="hidden" name="csrf" value="{e(csrf)}">'
                f'<input type="hidden" name="revision" value="{rev}"><input type="hidden" name="action" value="retention">'
                f'<label>{t("Retention days", "Aufbewahrungstage")} <input type="number" name="retention_days" min="1" max="36500" required value="{e(config.get("retention_days", 30))}"></label>'
                f'<button type="submit">{t("Save", "Speichern")}</button></form></section>')
    if not config["routes"]:
        content += f'<p>{t("No incoming routes configured yet.", "Noch keine eingehenden Routen konfiguriert.")}</p>'
    content += f'<p><a href="/operator/ai-clients#endpoint-settings">{t("Configure local/public addresses", "Lokale/öffentliche Adressen konfigurieren")}</a></p>'
    if saved:
        content += f'<p>{t("Route configuration saved.", "Routenkonfiguration gespeichert.")}</p>'
    for name, row in sorted(config["routes"].items()):
        path = "/webhooks/" + name
        template = (row.get("monitoring") or {}).get("source_format")
        history = "/operator/history?" + urlencode({"route": name})
        content += (f'<section><h2>{e(name)}</h2><p><code>POST {e(path)}</code></p>')
        local = receiver_address(addresses[0],name)
        public = receiver_address(addresses[1],name)
        if local:
            content += address(local,"webhook-local-"+name,t("Local receive URL","Lokale Empfangs-URL"))
        else:
            content += f'<p>{t("Local receive address not configured. Use the actual receiver path above.", "Lokale Empfangsadresse nicht konfiguriert. Den tatsächlichen Empfängerpfad oben verwenden.")}</p>'
        if public:
            content += address(public,"webhook-public-"+name,t("Configured public receive URL (reachability not verified)","Konfigurierte öffentliche Empfangs-URL (Erreichbarkeit nicht geprüft)"))
            content += f'<p>{t("The public proxy must explicitly route this webhook path; no public exposure is configured here.", "Der öffentliche Reverse Proxy muss diesen Webhook-Pfad ausdrücklich weiterleiten; hier wird kein öffentlicher Zugriff eingerichtet.")}</p>'
        else:
            content += f'<p>{t("Public receive address not configured.", "Öffentliche Empfangsadresse nicht konfiguriert.")}</p>'

        if template:
            content += f'<p><a href="{e(history)}">{t("Normalized History", "Normalisierter Verlauf")}</a></p>'
        else:
            for kind in sorted(monitoring_templates.KINDS):
                history = "/operator/history?" + urlencode({"route": name, "format": kind})
                content += f'<a href="{e(history)}">{e(kind)} {t("History", "Verlauf")}</a> '
        content += (form("save", name) + fields(row)
                    + f'<button type="submit">{t("Save", "Speichern")}</button></form>'
                    + form("delete", name)
                    + f'<button type="submit">{t("Remove route", "Route entfernen")}</button></form></section>')
    return (content + f'<section><h2>{t("New incoming route", "Neue Eingangsroute")}</h2>'
            + form("create") + fields({})
            + f'<button type="submit">{t("Create", "Anlegen")}</button></form></section>'
            + (f'<script src="{e(copy_script)}" defer></script>' if copy_script else ""))
