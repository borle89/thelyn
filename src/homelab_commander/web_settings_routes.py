"""Settings domain HTTP handlers (routing and access guards stay in web_ui)."""
from __future__ import annotations
from hmac import compare_digest
from html import escape
import json
import sqlite3
from urllib.parse import parse_qs

from . import web_push_ui, web_uninstall


def settings_handler(
    *,
    operator,
    openbao_actions,
    ai_client_pages,
    push_enabled,
    oidc,
    oidc_linked,
    local_enabled,
    bootstrap,
    push_service,
    _subpage,
    _t,
    _web_lang,
):
    """Bind route dependencies for each server instance."""
    class SettingsHandler:
        def _openbao_card(self, notice=None):
            status = None
            if openbao_actions is not None:
                try:
                    status = openbao_actions["status"]()
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                    pass
            title = _t("Credential storage", "Credential-Speicher")
            intro = _t("Choose where Thelyn keeps credentials for connected services.", "Wähle, wo Thelyn die Zugangsdaten für verbundene Dienste speichert.")
            start = f'<section id="credential-storage" class="settings-card"><h2>{title}</h2><p>{intro}</p>'
            if not isinstance(status, dict):
                return start + f'<p>{_t("OpenBao configuration is unavailable.", "OpenBao-Konfiguration ist nicht verfügbar.")}</p></section>'
            enabled = bool(status.get("enabled"))
            configured = bool(status.get("token_configured"))
            intern = "" if enabled else " selected"
            external = " selected" if enabled else ""
            csrf = f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
            token_state = _t("Token configured. Leave empty to keep it.", "Token hinterlegt. Leer lassen, um ihn beizubehalten.") if configured else _t("No token configured.", "Kein Token hinterlegt.")
            disabled = "" if enabled and configured else " disabled"
            note = f'<p role="status">{escape(notice)}</p>' if notice else ""
            storage_form = ""
            if enabled and "store" in openbao_actions:
                storage_form = (
                    f'<h3>{_t("Save a credential", "Credential speichern")}</h3>'
                    f'<p>{_t("Use a new reference for an OpenBao credential; existing local references are not automatically migrated.", "Nutze für ein OpenBao-Credential eine neue Referenz; vorhandene lokale Referenzen werden nicht automatisch migriert.")}</p>'
                    '<form method="post" action="/operator/mcp-settings/openbao/store">' + csrf +
                    f'<label>{_t("Credential reference", "Credential-Referenz")} <input name="reference" required{disabled}></label>'
                    f'<label>{_t("Credential token", "Credential-Token")} <input type="password" name="value" autocomplete="new-password" required{disabled}></label>'
                    f'<button type="submit"{disabled}>{_t("Store or update credential", "Credential speichern oder aktualisieren")}</button></form>')

            internal_help = _t("Thelyn keeps credentials locally in protected credential files in its configuration. File permissions protect them; no separate encrypted vault or additional service is required. Protect the host and its backups.", "Thelyn speichert Zugangsdaten lokal in geschützten Credential-Dateien seiner Konfiguration. Dateiberechtigungen schützen sie; ein separater verschlüsselter Tresor ist nicht erforderlich. Schütze den Host und seine Backups.")
            external_help = _t("OpenBao is a separate secret vault. Thelyn uses a dedicated token to store and retrieve credentials via HTTPS in the encrypted KV v2 store. Existing local credentials are not automatically moved. Save the settings before testing the connection.", "OpenBao ist ein separater Tresor für Zugangsdaten. Thelyn speichert und liest Credentials mit einem eigenen Token über HTTPS im verschlüsselten KV-v2-Speicher. Vorhandene lokale Zugangsdaten werden nicht automatisch verschoben. Speichere die Einstellungen vor dem Verbindungstest.")
            test_form = (
                '<div class="credential-openbao" data-credential-openbao>'
                '<form method="post" action="/operator/mcp-settings/openbao/test">' + csrf +
                f'<button type="submit"{disabled}>{_t("Test connection", "Verbindung testen")}</button></form>'
                f'<p>{_t("The connection test uses saved settings. The token is never displayed.", "Der Verbindungstest nutzt die gespeicherten Einstellungen. Das Token wird nicht angezeigt.")}</p>' + storage_form + "</div>") if enabled else ""
            return (start + note + '<form method="post" action="/operator/mcp-settings/openbao">'
                    + csrf +
                    f'<label>{_t("Storage", "Speicher")} <select name="enabled"><option value="0"{intern}>{_t("Built-in", "Intern")}</option><option value="1"{external}>OpenBao</option></select></label>'
                    f'<p class="credential-internal" data-credential-internal>{internal_help}</p>'
                    '<div class="credential-openbao" data-credential-openbao data-credential-fields>'
                    f'<p>{external_help}</p>'
                    f'<label>{_t("Server address", "Serveradresse")} <input type="url" name="address" value="{escape(status.get("address") or "")}" placeholder="https://bao.example.org"></label>'
                    f'<label>{_t("Public CA / server certificate (optional)", "Öffentliches CA-/Serverzertifikat (optional)")} <textarea name="ca_certificate" rows="4" placeholder="-----BEGIN CERTIFICATE-----">{escape(status.get("ca_certificate") or "")}</textarea></label>'
                    f'<p>{_t("Leave empty for a trusted HTTPS certificate (for example a reverse proxy with Let’s Encrypt). For a private CA or self-signed server, paste the public PEM certificate here. Replace it when renewed; clear the field to use system trust only. Never paste a private key.", "Bei einem vertrauenswürdigen HTTPS-Zertifikat (z. B. Reverse Proxy mit Let’s Encrypt) leer lassen. Bei privater CA oder selbstsigniertem Server das öffentliche PEM-Zertifikat einfügen. Bei Erneuerung ersetzen; zum Systemvertrauen zurückkehren: Feld leeren. Niemals einen privaten Schlüssel einfügen.")}</p>'
                    f'<label>{_t("Access token", "Zugangstoken")} <input type="password" name="token" autocomplete="new-password"></label><p>{token_state}</p>'
                    f'<label>{_t("KV v2 mount", "KV-v2-Mount")} <input name="mount" value="{escape(status.get("mount") or "")}" placeholder="secret"></label>'
                    f'<label>{_t("Secret path", "Secret-Pfad")} <input name="path" value="{escape(status.get("path") or "")}" placeholder="thelyn"></label>'
                    '</div>'
                    f'<button type="submit">{_t("Save", "Speichern")}</button></form>'
                    + test_form + '<script src="/credential-storage.js" defer></script></section>')

        def _openbao_action(self, *, test=False, store=False):
            if not self._require_operator():
                return
            if openbao_actions is None:
                self.send_error(503)
                return
            try:
                fields = ("csrf",) if test else (("csrf", "reference", "value") if store else ("csrf", "enabled"))
                form = self._local_form(fields=fields, optional=("address", "mount", "path", "token", "ca_certificate") if not test and not store else (),
                                        max_length=65536 if not test and not store else 8192)
                if not compare_digest(form["csrf"].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                if not test and not store:
                    if form["enabled"] not in {"0", "1"}:
                        raise ValueError
                    if form["enabled"] == "1" and not {"address", "mount", "path", "token"} <= form.keys():
                        raise ValueError
            except (UnicodeError, ValueError, KeyError):
                self.send_error(400)
                return
            try:
                if test:
                    result = openbao_actions["test"]()
                    if result.get("ok") is True:
                        notice = _t("Connection successful.", "Verbindung erfolgreich.")
                    elif result.get("reason") == "tls_certificate":
                        notice = _t("TLS certificate verification failed. Check the server address and public CA/server certificate.", "TLS-Zertifikatsprüfung fehlgeschlagen. Prüfe Serveradresse und öffentliches CA-/Serverzertifikat.")
                    else:
                        notice = _t("Connection failed. Check the address, token and permissions.", "Verbindung fehlgeschlagen. Prüfe Adresse, Token und Berechtigungen.")
                    self._settings_page(openbao_notice=notice)
                    return
                if store:
                    result = openbao_actions["store"](form["reference"], form["value"])
                    notice = _t("Credential stored.", "Credential gespeichert.") if result.get("ok") is True else _t("Credential could not be stored.", "Credential konnte nicht gespeichert werden.")
                    self._settings_page(openbao_notice=notice)
                    return
                if form["enabled"] == "0":
                    # Preserve the saved OpenBao configuration when selecting local storage.
                    current = openbao_actions["status"]()
                    openbao_actions["save"](enabled=False, address=current["address"], mount=current["mount"],
                                            path=current["path"], token=None, ca_certificate=None)
                else:
                    openbao_actions["save"](enabled=True, address=form["address"], mount=form["mount"],
                                            path=form["path"], token=form["token"] or None, ca_certificate=form.get("ca_certificate"))
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                self._settings_page(openbao_notice=_t("OpenBao settings or connection unavailable.", "OpenBao-Einstellungen oder Verbindung nicht verfügbar."))
                return
            self._send(303, "text/plain", b"", location="/operator/mcp-settings#credential-storage")

        def _settings_page(self, openbao_notice=None):
            lang = _web_lang.get()
            if ai_client_pages is not None:
                try:
                    addresses = ai_client_pages.endpoint_settings(operator.csrf, lang)
                except (OSError, ValueError):
                    addresses = (f'<section id="endpoint-settings" class="settings-card"><h2>{_t("MCP addresses", "MCP-Adressen")}</h2>'
                                 f'<p>{_t("Endpoint address management unavailable.", "Adressverwaltung nicht verfügbar.")}</p></section>')
            else:
                addresses = (f'<section id="endpoint-settings" class="settings-card"><h2>{_t("MCP addresses", "MCP-Adressen")}</h2>'
                             f'<p>{_t("Endpoint address management is not configured in this installation.", "Die Verwaltung der Endpunktadressen ist in dieser Installation nicht eingerichtet.")}</p></section>')
            activity = (f'<section class="settings-card"><h2>{_t("Operations", "Betrieb")}</h2><div class="setting-actions">'
                        f'<a href="/operator/audit">Audit-Log</a><a href="/operator/history">History</a>')
            if push_enabled:
                activity += f'<a href="{web_push_ui.PATH}">{_t("Browser notifications", "Browser-Benachrichtigungen")}</a>'
            activity += '</div></section>'
            system = (f'<section id="system" class="settings-card settings-danger danger-zone"><div class="setting-row"><h2>System</h2>'
                      f'<a class="danger-link" href="{web_uninstall.PATH}">{_t("Uninstall", "Deinstallation")}</a></div></section>')
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Settings", "Einstellungen"),
                                                               addresses + self._release_channel_card() + self._openbao_card(openbao_notice) + activity + system).encode())

        def _account_page(self):
            user = f'<section id="account" class="settings-card"><h2>{_t("Account", "Konto")}</h2>'
            if oidc is not None:
                if oidc_linked():
                    user += f'<p>{_t("Pocket ID is linked to this account.", "Pocket ID ist mit diesem Konto verknüpft.")}</p>'
                else:
                    user += ('<form method="post" action="/operator/oidc/link">'
                             f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                             f'<button type="submit">{_t("Link Pocket ID", "Pocket ID verknüpfen")}</button></form>')
            else:
                user += f'<p>{_t("The existing operator access is active.", "Der bestehende Betreiberzugang ist aktiv.")}</p>'
            if local_enabled:
                user += (f'<div class="setting-row"><span>{_t("Account", "Konto")}: {escape(bootstrap.username() or "")}</span>'
                         '<form method="post" action="/logout">'
                         f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                         f'<button type="submit" class="account-logout">{_t("Sign out", "Abmelden")}</button></form></div>')
            user += "</section>"
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Personal settings", "Persönliche Einstellungen"), user).encode())

        def _web_push_save(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/json"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 8192:
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                form = json.loads(raw)
                if not isinstance(form, dict) or not isinstance(form.get("csrf"), str):
                    raise ValueError
                if not compare_digest(form["csrf"].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
                if set(form) == {"csrf", "action", "subscription", "language"} and form["action"] == "subscribe":
                    result = push_service.subscribe(form["subscription"], form["language"])
                elif set(form) == {"csrf", "action", "endpoint"} and form["action"] == "status":
                    result = push_service.subscribed(form["endpoint"])
                elif set(form) == {"csrf", "action", "endpoint"} and form["action"] == "unsubscribe":
                    result = push_service.unsubscribe(form["endpoint"])
                else:
                    raise ValueError
            except (ValueError, KeyError, TypeError, RecursionError):
                self.send_error(400)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            self._send(200, "application/json", json.dumps(result).encode())

        def _ai_client_page(self, *, issued=None, section="overview"):
            try:
                content=ai_client_pages.page(operator.csrf,_web_lang.get(),issued=issued,section=section)
            except (OSError,ValueError):
                self.send_error(503)
                return
            self._send(200,"text/html; charset=utf-8",
                       _subpage({"overview":_t("AI clients","KI-Clients"),
                                 "chat-applications":_t("Chat applications","Chat-Anwendungen"),
                                 "command-line":_t("Command line","Kommandozeile"),
                                 "api":"API"}[section],content).encode(), allow_script=True)

        def _ai_client_action(self, *, settings=False):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length",[]))!=1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type()!="application/x-www-form-urlencoded"):
                    raise ValueError
                count=int(self.headers["Content-Length"])
                if not 0<count<=8192:
                    raise ValueError
                fields=parse_qs(self.rfile.read(count).decode(),keep_blank_values=True,
                                strict_parsing=True,max_num_fields=8)
                if any(len(values)!=1 for values in fields.values()):
                    raise ValueError
                form={key:values[0] for key,values in fields.items()}
                if not compare_digest(form.pop("csrf","").encode(),operator.csrf.encode()):
                    self.send_error(403)
                    return
                if settings:
                    if form.get("command") != "save-endpoints":
                        raise ValueError("invalid MCP settings operation")
                elif form.get("command") == "save-endpoints":
                    # An older cached client page cannot write address settings.
                    # Keep its authenticated form target compatible as navigation only.
                    if set(form) != {"command", "local", "public"}:
                        raise ValueError("invalid MCP settings operation")
                    self._send(303, "text/plain; charset=utf-8", b"", location="/operator/mcp-settings#endpoint-settings")
                    return
                issued=ai_client_pages.apply(form)
            except (ValueError,OSError,UnicodeError,KeyError,TypeError):
                self.send_error(400)
                return
            if settings:
                self._send(303, "text/plain; charset=utf-8", b"", location="/operator/mcp-settings#endpoint-settings")
            elif issued is not None:
                self._ai_client_page(issued=issued)
            else:
                self._send(303,"text/plain; charset=utf-8",b"",location="/operator/ai-clients")

    return SettingsHandler
