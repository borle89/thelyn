"""Agent domain HTTP handlers (routing and access guards stay in web_ui)."""
from __future__ import annotations
from hmac import compare_digest
from html import escape
import json
import re
import subprocess
from urllib.parse import parse_qs

from . import web_agent_install, web_progress
from .gitea import GiteaError


def agent_handler(
    *,
    operator,
    issue_agent_install,
    agent_overview,
    web_agent_uninstall,
    agent_install_enabled,
    agent_uninstall_enabled,
    agent_update_enabled,
    invocation_policy,
    update_policy_bindings,
    agent_updates,
    agent_uninstalls,
    _AGENT_COPY_PATH,
    _AGENT_COPY_JS,
    _AGENT_INSTALL,
    _AGENT_OVERVIEW,
    _AGENT_QEMU_HELP,
    _AGENT_UPDATE,
    _subpage,
    _t,
):
    """Bind route dependencies for each server instance."""
    class AgentHandler:
        def _issue_agent_install(self):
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
                fields = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True,
                                  strict_parsing=True, max_num_fields=4)
                if (not {"csrf", "agent_id"} <= set(fields)
                        or set(fields) - {"csrf", "agent_id", "execution", "guest_id"}
                        or any(len(v) != 1 for v in fields.values())):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                agent_id = fields["agent_id"][0]
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", agent_id):
                    raise ValueError
                execution, guest_id = web_agent_install.placement(fields)
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            try:
                command = issue_agent_install(agent_id)
                if not isinstance(command, str) or not command or len(command) > 131072:
                    raise ValueError
            except (OSError, ValueError, TypeError, GiteaError, subprocess.SubprocessError):
                self.send_error(503)
                return
            command = web_agent_install.command_for(command, execution, guest_id)
            title = web_agent_install.title_for(execution, _t)
            copied = _t("Copied.", "Kopiert.")
            manual = _t("Command selected. Copy it manually.", "Befehl markiert. Bitte manuell kopieren.")
            body = ('<dialog open aria-labelledby="agent-install-title" class="agent-install-dialog">'
                    f'<h2 id="agent-install-title">{title}</h2>'
                    f'<p>{_t("Copy the complete command and run it in the indicated terminal. Keep this page open until you have copied it.", "Kopieren Sie den vollständigen Befehl und führen Sie ihn im angegebenen Terminal aus. Lassen Sie diese Seite offen, bis Sie den Befehl kopiert haben.")}</p>'
                    f'<textarea id="agent-install-command" rows="12" cols="72" aria-label="{title}" readonly>{escape(command)}</textarea>'
                    f'<p><button type="button" id="agent-install-copy" aria-label="{_t("Copy command", "Befehl kopieren")}">⧉ {_t("Copy command", "Befehl kopieren")}</button></p>'
                    f'<p role="status" id="agent-copy-status" data-copied="{copied}" data-manual="{manual}"></p>'
                    f'<p>{_t("When installation finishes, open Host Agents and check whether your new agent is connected. Generating the command alone does not establish a connection.", "Öffnen Sie nach der Installation die Host-Agenten und prüfen Sie, ob Ihr neuer Agent verbunden ist. Das Erzeugen des Befehls allein stellt keine Verbindung her.")}</p>'
                    f'<p><a href="{_AGENT_OVERVIEW}">{_t("Open Host Agents", "Host-Agenten öffnen")}</a> · <a href="{_AGENT_INSTALL}">{_t("Close", "Schließen")}</a></p></dialog>'
                    f'<script src="{_AGENT_COPY_PATH}" defer></script>')
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode(), allow_script=True)

        def _agent_overview_snapshot(self):
            from .host_client import HostClientError
            value = {"release_status": "unavailable", "last_success": None, "items": None}
            if agent_overview is not None:
                try:
                    value = agent_overview()
                except (HostClientError, OSError, ValueError):
                    pass
            self._agent_snapshot_cache = value
            return value

        def _agent_overview_page(self, result=None, snapshot=None, uninstall_result=None):
            title = _t("Host Agents", "Host-Agenten")
            csrf = escape(operator.csrf)
            snapshot = self._agent_overview_snapshot() if snapshot is None else snapshot
            rows = snapshot.get("items")
            body = ""
            if agent_install_enabled:
                body += f'<p><a href="{_AGENT_INSTALL}">{_t("Install a host agent", "Host-Agent installieren")}</a></p>'
            release_status = ("unconfigured" if snapshot.get("release_configured") is False
                              else snapshot.get("release_status"))
            if release_status != "unconfigured" and callable(getattr(agent_overview, "refresh", None)):
                body += (f'<form method="post" action="{_AGENT_OVERVIEW}/refresh">'
                         f'<input type="hidden" name="csrf" value="{csrf}">'
                         f'<button type="submit">{_t("Check now", "Jetzt prüfen")}</button></form>')
            if snapshot.get("last_success"):
                stamp = escape(snapshot["last_success"])
                body += f'<p>{_t("Last successful release check", "Letzte erfolgreiche Versionsprüfung")}: <time data-local-time datetime="{stamp}">{stamp}</time></p>'
            if release_status != "fresh":
                source_message = {
                    "unconfigured": _t("Release source is not configured.", "Keine Update-Quelle eingerichtet."),
                    "unavailable": _t("Release source is unavailable.", "Update-Quelle nicht erreichbar."),
                    "stale": _t("Last release check is stale.", "Letzte Versionsprüfung ist veraltet."),
                }.get(release_status, _t("Update availability not checked.", "Update-Verfügbarkeit nicht geprüft."))
                body += f'<p role="status">{source_message}</p>'
            if result is not None:
                status = result.get("status", "")
                message = {
                    "queued": _t("Update queued.", "Update angestoßen."),
                    "busy": _t("An update is already running.", "Ein Update läuft bereits."),
                    "not_available": _t("This update is no longer available for this agent.",
                                        "Dieses Update ist für diesen Agenten nicht mehr verfügbar."),
                }.get(status, _t("Update was not started.", "Das Update wurde nicht gestartet."))
                body += f'<p role="status">{message}</p>'
            if uninstall_result is not None:
                body += web_agent_uninstall.render_result(uninstall_result, _t)
            if agent_uninstall_enabled:
                for removed in snapshot.get("completed_uninstalls", []):
                    body += f'<p>{escape(removed["agent_id"])}: {_t("Uninstall confirmed", "Deinstallation bestätigt")}</p>'
            if rows is None:
                body += f'<p>{_t("Host Agent list is unavailable.", "Die Liste der Host-Agenten ist nicht erreichbar.")}</p>'
            elif not rows:
                body += f'<p>{_t("No Host Agents enrolled.", "Keine Host-Agenten gekoppelt.")}</p>'
            else:
                cards = []
                for item in rows:
                    agent_id = escape(item["agent_id"])
                    connection = {
                        "connected": _t("Connected", "Verbunden"),
                        "offline": _t("Offline", "Offline"),
                    }.get(item["connection"], _t("No health response", "Keine Statusantwort"))
                    installed = escape(item["installed"] or _t("Unknown", "Unbekannt"))
                    available = escape(item["available"] or _t("Unknown", "Unbekannt"))
                    if item.get("installation") == "incomplete":
                        state = _t("Installation incomplete: native package worker unavailable", "Installation unvollständig: Paketdienst nicht verfügbar")
                    elif item.get("installation") != "complete" and item["newer"] is False:
                        state = _t("Installation status unconfirmed", "Installationsstatus nicht bestätigt")
                    elif item["newer"] is True:
                        state = _t("Update available", "Update verfügbar")
                    elif item["newer"] is False:
                        state = _t("Up to date", "Aktuell")
                    elif snapshot.get("release_status") == "fresh" and item["installed"] and not item["available"]:
                        state = _t("No matching release", "Keine passende Version verfügbar")
                    elif release_status == "unconfigured":
                        state = _t("Release source not configured", "Keine Update-Quelle eingerichtet")
                    elif release_status == "unavailable":
                        state = _t("Release source unavailable", "Update-Quelle nicht erreichbar")
                    elif release_status == "stale":
                        state = _t("Last check stale", "Letzte Prüfung veraltet")
                    else:
                        state = _t("Not checked", "Nicht geprüft")
                    css = "connected" if item["connection"] == "connected" else "offline"
                    card = (f'<article class="agent-card"><div class="agent-card-heading"><h2>{agent_id}</h2>'
                            f'<span class="{css}">{connection}</span></div>'
                            '<dl class="agent-version-pair"><div>'
                            f'<dt>{_t("Installed version", "Installierte Version")}</dt><dd>{installed}</dd>'
                            f'</div><div><dt>{_t("Latest version", "Neueste Version")}</dt><dd>{available}</dd></div></dl>'
                            f'<p class="agent-update-status">{_t("Update status", "Update-Status")}: {state}</p>')
                    job_labels = {
                        "queued": _t("Queued", "Angestoßen"),
                        "awaiting_reconnect": _t("Waiting for agent", "Warte auf den Agenten"),
                        "succeeded": _t("Succeeded", "Erfolgreich"),
                        "failed_before_switch": _t("Did not switch", "Nicht gewechselt"),
                        "rolled_back": _t("Update failed; rollback confirmed", "Update fehlgeschlagen; Rückkehr bestätigt"),
                        "rollback_failed": _t("Update and rollback failed", "Update und Rückkehr fehlgeschlagen"),
                        "unconfirmed": _t("Unconfirmed", "Nicht bestätigt"),
                    }
                    job = item.get("update") or {}
                    if (agent_update_enabled and snapshot.get("updates_configured", True)
                            and item["connection"] == "connected" and item["newer"] is True
                            and job.get("status") not in {"queued", "awaiting_reconnect"}):
                        card += (f'<form method="post" action="{_AGENT_OVERVIEW}">'
                                 f'<input type="hidden" name="csrf" value="{csrf}">'
                                 f'<input type="hidden" name="agent_id" value="{agent_id}">'
                                 f'<input type="hidden" name="version" value="{available}">'
                                 f'<button type="submit">{_t("Update", "Aktualisieren")}</button></form>')
                    elif item["newer"] is True and snapshot.get("updates_configured") is False:
                        card += f'<p>{_t("Update execution source not configured.", "Update-Ausführungsquelle nicht eingerichtet.")}</p>'
                    if job.get("status") in job_labels:
                        job_version = escape(job["version"])
                        card += f'<p class="muted">{job_version}: {job_labels[job["status"]]}</p>'
                    profile = item.get("profile")
                    profile_status = {
                        "observed": _t("Observed", "Erfasst"),
                        "stale": _t("Last known (stale)", "Letzter Stand (veraltet)"),
                    }.get(item.get("profile_status"), _t("Not reported", "Nicht gemeldet"))
                    title_profile = _t("Host profile", "Host-Profil")
                    if profile:
                        unknown = _t("Unknown", "Unbekannt")

                        def fmt(value):
                            return escape(str(value)) if value is not None else unknown

                        def bytes_display(value):
                            return f"{value / (1024 ** 3):.2f} GiB" if value is not None else unknown

                        def listed(values):
                            return ", ".join(fmt(v) for v in values) if values else _t("Not detected", "Nicht erkannt")

                        os_info, cpu, memory = (profile[k] for k in ("os", "cpu", "memory"))
                        disks, network = profile["disks"], profile["network"]
                        entries = [
                            (_t("Observed at", "Erfasst am"), (f'<time data-local-time datetime="{fmt(item.get("profile_observed_at"))}">{fmt(item.get("profile_observed_at"))}</time>' if item.get("profile_observed_at") else unknown)),
                            (_t("Operating system", "Betriebssystem"), fmt(os_info["name"])),
                            (_t("Distribution / version", "Distribution / Version"),
                             f'{fmt(os_info["distribution"])} / {fmt(os_info["version"])}'),
                            (_t("Architecture", "Architektur"), fmt(profile["platform"])),
                            (_t("CPU", "Prozessor"), f'{fmt(cpu["model"])} ({fmt(cpu["logical_cpus"])} logical CPUs)'),
                            (_t("RAM", "Arbeitsspeicher"), bytes_display(memory["total_bytes"])),
                            (_t("Root filesystem capacity", "Kapazität Root-Dateisystem"), bytes_display(disks["root_total_bytes"])),
                            (_t("Block devices", "Blockgeräte"), "; ".join(
                                f'{fmt(d["name"])}: {bytes_display(d["size_bytes"])}' for d in disks["items"]
                            ) or unknown),
                            (_t("Network interfaces", "Netzwerkschnittstellen"), "; ".join(
                                f'{fmt(n["name"])}: {listed(n["addresses"])}' for n in network["interfaces"]
                            ) or unknown),
                            (_t("Package-manager executables", "Paketmanager-Programme"), listed(profile["package_managers"]["detected"])),
                            (_t("Runtime executables", "Laufzeit-Programme"), listed(profile["runtimes"]["detected"])),
                        ]
                        card += (f'<details class="agent-profile"><summary>{title_profile}: {profile_status}</summary><dl>'
                                 + "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in entries)
                                 + "</dl></details>")
                    else:
                        card += f'<p class="muted">{title_profile}: {profile_status}</p>'
                    if agent_uninstall_enabled:
                        card += web_agent_uninstall.render_row(item, csrf, _AGENT_OVERVIEW, _t)
                    cards.append(card + "</article>")
                body += f'<section class="agent-list">{"".join(cards)}</section>'
            if agent_uninstall_enabled:
                body += f'<script src="{web_agent_uninstall.SCRIPT_PATH}" defer></script>'
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode(), allow_script=agent_uninstall_enabled)

        def _agent_update_page(self, result=None):
            title = _t("Update host agent", "Host-Agent aktualisieren")
            csrf = escape(operator.csrf)
            result_html = ""
            if result is not None:
                result_html = f'<pre>{escape(json.dumps(result, indent=2))}</pre>'
            body = (result_html
                    + f'<form method="post" action="{_AGENT_UPDATE}">'
                    + f'<input type="hidden" name="csrf" value="{csrf}">'
                    + f'<p><label>{_t("Agent ID", "Agent-ID")} <input name="agent_id" required maxlength="63"></label></p>'
                    + f'<p><label>{_t("Exact version", "Genaue Version")} <input name="version" required maxlength="64"></label></p>'
                    + f'<button type="submit">{_t("Start update", "Update starten")}</button></form>'
                    + f'<form method="post" action="{_AGENT_UPDATE}">'
                    + f'<input type="hidden" name="csrf" value="{csrf}">'
                    + f'<p><label>{_t("Agent ID", "Agent-ID")} <input name="agent_id" required maxlength="63"></label></p>'
                    + f'<p><label>{_t("Job ID", "Auftrags-ID")} <input name="job_id" required maxlength="32"></label></p>'
                    + f'<button type="submit">{_t("Check job status", "Auftragsstatus prüfen")}</button></form>')
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode())

        def _agent_update_action(self, *, from_overview=False):
            from .agent_update import _AGENT_ID, _JOB_ID, _VERSION, matches
            from .host_client import HostClientError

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
                form = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True,
                                strict_parsing=True, max_num_fields=3)
                if (set(form) not in ({"csrf", "agent_id", "version"}, {"csrf", "agent_id", "job_id"})
                        or any(len(values) != 1 for values in form.values())):
                    raise ValueError
                if not compare_digest(form["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                agent_id = form["agent_id"][0]
                field = "version" if "version" in form else "job_id"
                value = form[field][0]
                if not matches(_AGENT_ID, agent_id) or not matches(_VERSION if field == "version" else _JOB_ID, value):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            if from_overview:
                snap = self._agent_overview_snapshot()
                if (field != "version" or not any(
                        row["agent_id"] == agent_id and row["connection"] == "connected"
                        and row["newer"] is True and row["available"] == value
                        for row in snap.get("items") or [])):
                    self._agent_overview_page({"status": "not_available"}, snapshot=snap)
                    return
            if invocation_policy is not None:
                from .policy_runtime import Outcome, PolicyStateError

                operation = "host-agent.update" if field == "version" else "host-agent.update_status"
                try:
                    decision = invocation_policy.evaluate(
                        update_policy_bindings[operation], {"agent_id": agent_id, field: value},
                        operator_deliberate=field == "version")
                except (PolicyStateError, KeyError, ValueError, OSError):
                    self.send_error(503)
                    return
                if decision is not Outcome.ALLOW:
                    self.send_error(403)
                    return
            try:
                result = agent_updates[0 if field == "version" else 1](agent_id, value)
            except (HostClientError, OSError, ValueError):
                self.send_error(503)
                return
            if (getattr(self,"_live_key",None) and field=="version"
                    and isinstance(result,dict) and matches(_JOB_ID,result.get("job_id",""))
                    and result.get("status") in {"queued","awaiting_reconnect","busy"}):
                # Respect the pre-existing independent read permission, just as
                # an operator pressing "Check job status" would.
                job_id=result["job_id"]
                allowed=invocation_policy is None
                if invocation_policy is not None:
                    try:
                        allowed=invocation_policy.evaluate(update_policy_bindings["host-agent.update_status"],
                            {"agent_id":agent_id,"job_id":job_id},operator_deliberate=False) is Outcome.ALLOW
                    except (PolicyStateError,KeyError,ValueError,OSError):
                        pass
                if allowed:
                    try:
                        confirmed=web_progress.wait_receipt(lambda:agent_updates[1](agent_id,job_id),
                            {"queued","awaiting_reconnect"})
                        if confirmed is not None:
                            result=confirmed
                    except (HostClientError,OSError,ValueError):
                        pass
            if from_overview:
                self._agent_overview_page(result)
            else:
                self._agent_update_page(result)

        def _refresh_agent_overview(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 1024:
                    raise ValueError
                fields = parse_qs(self.rfile.read(count).decode(), keep_blank_values=True,
                                  strict_parsing=True, max_num_fields=1)
                if (set(fields) != {"csrf"} or len(fields["csrf"]) != 1
                        or not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode())):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            from .host_client import HostClientError
            try:
                snapshot = agent_overview.refresh()
            except (HostClientError, OSError, ValueError):
                snapshot = {"release_status": "unavailable", "last_success": None, "items": None}
            self._agent_overview_page(snapshot=snapshot)

        def _agent_install_get(self, url, path):
            if url.query:
                self.send_error(400)
                return
            if not self._require_operator():
                return
            if path == _AGENT_COPY_PATH:
                self._send(200, "application/javascript; charset=utf-8", _AGENT_COPY_JS)
                return
            if path == _AGENT_QEMU_HELP:
                title = _t("Set up QEMU Guest Agent", "QEMU Guest Agent einrichten")
                self._send(200, "text/html; charset=utf-8", _subpage(title, web_agent_install.qemu_help(_t)).encode())
                return
            title = _t("Install a host agent", "Host-Agent installieren")
            body = web_agent_install.form(operator.csrf, _AGENT_INSTALL, _AGENT_QEMU_HELP, _AGENT_COPY_PATH, _t)
            self._send(200, "text/html; charset=utf-8", _subpage(title, body).encode(), allow_script=True)
            return

        def _agent_uninstall_post(self):
            from .host_client import HostClientError
            if not self._require_operator():
                return
            try:
                agent_id = web_agent_uninstall.parse_start(self, operator.csrf)
                result = agent_uninstalls[0](agent_id)
            except PermissionError:
                self.send_error(403)
                return
            except (ValueError, KeyError, TypeError, OSError):
                self.send_error(400)
                return
            except HostClientError:
                result = {"status": "unconfirmed"}
            self._agent_overview_page(uninstall_result=result)
            return

    return AgentHandler
