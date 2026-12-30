"""Release domain HTTP handlers (routing and access guards stay in web_ui)."""
from __future__ import annotations
from hmac import compare_digest
from html import escape
import sqlite3
from urllib.parse import parse_qs

from . import __version__, web_tune_releases
from .gitea import GiteaError
from .proxmox import ProxmoxError
from .rest_provider import RestError


def release_handler(
    *,
    operator,
    channel_actions,
    agent_overview_enabled,
    releases_enabled,
    release_actions,
    current_catalog,
    update_action,
    read,
    _AGENT_OVERVIEW,
    _subpage,
    _t,
    _web_routes,
):
    """Bind route dependencies for each server instance."""
    class ReleaseHandler:
        def _header_versions(self):
            from .web_header import versions
            channel, _ = self._channel_status_cache if "_channel_status_cache" in self.__dict__ else self._release_channel_status()
            snapshot = (self._agent_snapshot_cache if "_agent_snapshot_cache" in self.__dict__ else self._agent_overview_snapshot()) if agent_overview_enabled else {}
            route = "/operator/tune/thelyn" if releases_enabled else "/operator/mcp-settings#update-channel"
            return versions(channel, snapshot, __version__, _t, commander_route=route)

        def _release_channel_status(self):
            from .release_channels import channel_status
            from .host_client import HostClientError
            try:
                value = (channel_actions["status"](), True) if channel_actions is not None else (channel_status("stable"), False)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, HostClientError):
                value = channel_status(None, state="unavailable"), False
            self._channel_status_cache = value
            return value

        def _release_channel_card(self):
            from .release_channels import CHANNELS
            status, configured = self._release_channel_status()
            unavailable = _t("No version available", "Keine Version verfügbar")
            installed = status.get("installed") or _t("Unknown", "Unbekannt")
            options = []
            for key, title in zip(CHANNELS, ("Stable", "Beta")):
                candidate = status.get("versions", {}).get(key)
                version = candidate["version"] if candidate else unavailable
                selected = " selected" if status["channel"] == key else ""
                options.append(f'<option value="{key}"{selected}>{escape(title + " – " + version)}</option>')
            disabled = "" if configured else " disabled"
            return (f'<section id="update-channel" class="settings-card"><h2>{_t("Update channel", "Update-Kanal")}</h2>'
                    f'<p>{_t("Installed version", "Installierte Version")}: {escape(installed)}</p>'
                    f'<p role="status">{escape(web_tune_releases.public_channel_notice(status, _t))}</p>'
                    '<form method="post" action="/operator/mcp-settings/channel">'
                    f'<input type="hidden" name="csrf" value="{escape(operator.csrf)}">'
                    f'<label>{_t("Public release channel", "Öffentlicher Release-Kanal")} <select name="channel"{disabled}>{"".join(options)}</select></label>'
                    f'<button type="submit"{disabled}>{_t("Save channel", "Kanal speichern")}</button></form>'
                    f'<p>{_t("Stable receives final releases; Beta receives published beta versions. Changing this setting does not install or downgrade anything.", "Stable enthält finale Versionen; Beta enthält veröffentlichte Betaversionen. Eine Änderung installiert nichts und löst kein Downgrade aus.")}</p></section>')

        def _save_release_channel(self):
            if not self._require_operator():
                return
            if channel_actions is None:
                self.send_error(503)
                return
            from .release_channels import CHANNELS
            from .host_client import HostClientError
            try:
                form = self._local_form(fields=("csrf", "channel"))
                if not compare_digest(form["csrf"].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                if form["channel"] not in CHANNELS:
                    raise ValueError
            except (UnicodeError, ValueError, KeyError):
                self.send_error(400)
                return
            try:
                channel_actions["save"](form["channel"])
            except (OSError, ValueError, sqlite3.Error, HostClientError):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location="/operator/mcp-settings#update-channel")

        def _release_page(self):
            if not self._require_operator():
                return
            status = None
            try:
                if releases_enabled:
                    status = release_actions["status"]()
            except (KeyError, TypeError, OSError, ValueError, sqlite3.Error):
                pass
            refresh_path = ("/operator/releases/refresh" if self.path == "/operator/releases" else
                            web_tune_releases.PATH + "/refresh")
            self_update = None
            try:
                if _web_routes(current_catalog()).get("self-update.status") in {"operation_query", "operation_job"}:
                    self_update = read({"operation":"self-update.status","parameters":{}})
            except (OSError,ValueError,TypeError,KeyError,GiteaError,ProxmoxError,RestError):
                self_update = {"status":"unavailable"}
            channel_status, _ = self._release_channel_status()
            body = web_tune_releases.render(status, operator.csrf, _t, agent_page=_AGENT_OVERVIEW,
                                            refresh_path=refresh_path, self_update=self_update,
                                            channel_status=channel_status, update_enabled=update_action is not None and (not hasattr(update_action,"available") or update_action.available()))
            channel = {"stable": "Stable", "beta": "Beta"}.get(channel_status.get("channel"), _t("Unavailable", "Nicht verfügbar"))
            body = (f'<p>{_t("Active public update channel", "Aktiver öffentlicher Update-Kanal")}: <strong>{escape(channel)}</strong> '
                    f'<a href="/operator/mcp-settings#update-channel">{_t("Change", "Ändern")}</a></p>'
                    f'<p role="status">{escape(web_tune_releases.public_channel_notice(channel_status, _t))}</p>' + body)
            self._send(200, "text/html; charset=utf-8", _subpage(_t("Thelyn updates", "Thelyn-Updates"), body).encode())

        def _submit_core_update(self):
            if not self._require_operator():
                return
            if update_action is None:
                self.send_error(503)
                return
            try:
                form = self._local_form(fields=("csrf","channel","version"))
                if not compare_digest(form["csrf"].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
            except (UnicodeError, ValueError, KeyError):
                self.send_error(400)
                return
            try:
                result = update_action(form["channel"], form["version"])
            except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
                self.send_error(503)
                return
            if result.get("status") not in {"queued","busy","running","failed_before_switch"}:
                self.send_error(409)
                return
            self._send(303, "text/plain", b"", location=web_tune_releases.PATH)

        def _refresh_releases(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError
                form = parse_qs(data.decode("utf-8"), strict_parsing=True, max_num_fields=1)
                if set(form) != {"csrf"} or len(form["csrf"]) != 1 or not compare_digest(
                        form["csrf"][0].encode("utf-8"), operator.csrf.encode()):
                    self.send_error(403)
                    return
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            try:
                release_actions["refresh"]()
            except (OSError, ValueError, sqlite3.Error):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location=web_tune_releases.PATH
                       if self.path == web_tune_releases.PATH + "/refresh" else "/operator/releases")

    return ReleaseHandler
