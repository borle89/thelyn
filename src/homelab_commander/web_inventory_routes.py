"""Inventory domain HTTP handlers (routing and access guards stay in web_ui)."""
from __future__ import annotations
from html import escape
import json
import subprocess
from urllib.parse import parse_qs
from . import web_progress


def inventory_handler(*, read, live_jobs, _t, _subpage, _AGENT_OVERVIEW):
    """Bind route dependencies for each server instance."""
    class InventoryHandler:
        def _inventory_page(self, url, path):
            try:
                if self.command != "GET" or len(url.query) > 1024:
                    raise ValueError
                query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=2)
                if set(query) - {"q", "refresh"} or any(len(v) != 1 for v in query.values()):
                    raise ValueError
                search = query.get("q", [""])[0].strip()
                refresh = query.get("refresh", [""])[0]
                if refresh not in {"", "1"}:
                    raise ValueError
                if len(search) > 120:
                    raise ValueError
            except ValueError:
                self.send_error(400)
                return
            try:
                from .infrascan import collect_inventory
                snap = collect_inventory(read, refresh=bool(refresh))
                if refresh:
                    web_progress.inventory(snap["sources"])
                    live_jobs.remember_inventory(snap["sources"])
                parts = []
                labels = {"complete": f"{_t('Complete', 'Vollständig')}", "partial": f"{_t('Partial', 'Teilweise')}", "unavailable": f"{_t('Unreachable', 'Nicht erreichbar')}"}
                for src in snap["sources"]:
                    source_titles = {"installation.host": _t("Thelyn installation OS", "Thelyn-Installationssystem"),
                                     "host-agent.profiles": _t("Enrolled Host Agents", "Gekoppelte Host-Agenten")}
                    title = escape(source_titles.get(src["source"], str(src["source"]))) + " · " + escape(str(src.get("target", "Standardziel")))
                    def label(row):
                        return str(row.get("name") or row["id"])
                    matched = [row for row in src["items"] if not search or search.casefold() in
                               " ".join((label(row), str(row.get("id", "")), str(row.get("state", "")),
                                         str(src.get("target", "")), str(src["source"]),
                                         json.dumps(row.get("evidence", {}), ensure_ascii=False))).casefold()]
                    def render(row):
                        state_labels = {"observed": _t("Observed", "Erfasst"),
                                        "stale": _t("Last known (stale)", "Letzter Stand (veraltet)"),
                                        "unknown": _t("Not reported", "Nicht gemeldet")}
                        state = state_labels.get(row.get("state"), str(row.get("state", "")))
                        detail = ""
                        if row.get("scope"):
                            scope = {"installation-os": _t("Installation OS, not the underlying hypervisor", "Installationssystem, nicht der zugrunde liegende Hypervisor"),
                                     "enrolled-agent": _t("Authenticated Agent profile", "Authentifiziertes Agentenprofil")}
                            detail += f'<p>{escape(scope.get(row["scope"], str(row["scope"])))}</p>'
                        if row.get("observed_at"):
                            stamp = escape(str(row["observed_at"]))
                            detail += f'<p>{_t("Observed at", "Erfasst am")}: <time data-local-time datetime="{stamp}">{stamp}</time></p>'
                        evidence = row.get("evidence", {})
                        fields = {
                            "operating_system": _t("Operating system", "Betriebssystem"),
                            "platform": _t("Architecture", "Architektur"),
                            "logical_cpus": _t("Logical CPUs", "Logische CPUs"),
                            "memory_bytes": _t("RAM", "Arbeitsspeicher"),
                            "root_total_bytes": _t("Root filesystem capacity", "Kapazität Root-Dateisystem"),
                            "runtimes": _t("Detected runtime executables", "Erkannte Laufzeit-Programme"),
                            "package_managers": _t("Detected package managers", "Erkannte Paketmanager"),
                        }
                        for key, name in fields.items():
                            if key not in evidence:
                                continue
                            value = evidence[key]
                            if value is None:
                                value = _t("Unknown", "Unbekannt")
                            elif key in ("memory_bytes", "root_total_bytes") and type(value) is int:
                                value = f"{value / (1024 ** 3):.2f} GiB"
                            elif isinstance(value, list):
                                value = ", ".join(str(item) for item in value) or _t("Not detected", "Nicht erkannt")
                            detail += f'<p>{name}: {escape(str(value))}</p>'
                        return "<li>" + escape(label(row)) + " · " + escape(state) + detail + "</li>"
                    entries = "".join(render(row) for row in matched)
                    status = labels.get(src["status"], f"{_t('Unknown', 'Unbekannt')}")
                    if src.get("truncated"):
                        status += f" · {_t('Results truncated', 'Ergebnis gekürzt')}"
                    aliases = [escape(str(alias)) for alias in src.get("aliases", [])]
                    alias_note = f"<p>{_t('Aliases:', 'Weitere Namen:')} " + ", ".join(aliases) + "</p>" if aliases else ""
                    count = (_t("{count} of {total} entries", "{count} von {total} Einträgen").format(count=len(matched), total=len(src["items"]))
                             if search else _t("{count} entries", "{count} Einträge").format(count=len(matched)))
                    notice = ""
                    if src.get("reason") == "installation_host_evidence_unavailable":
                        notice = f'<p>{_t("Installation host is not observed. No container information is substituted.", "Das Installationssystem wurde nicht erfasst. Container-Daten werden nicht als Ersatz ausgegeben.")}</p>'
                    if src["source"] == "host-agent.profiles" and src["status"] == "complete" and not src["items"]:
                        notice = f'<p><a href="{_AGENT_OVERVIEW}">{_t("No Host Agents enrolled.", "Keine Host-Agenten gekoppelt.")}</a></p>'
                    if isinstance(src.get("refresh"), dict):
                        result = src["refresh"]
                        if result.get("status") == "in_progress":
                            notice += f'<p role="status">{_t("Profile refresh is already running.", "Profilaktualisierung läuft bereits.")}</p>'
                        else:
                            if result.get("status") != "completed":
                                notice += f'<p role="status">{_t("Profile refresh is incomplete; some agents remain unprocessed.", "Profilaktualisierung ist unvollständig; einige Host-Agenten wurden nicht bearbeitet.")}</p>'
                            refresh_note = _t("Profiles refreshed: {updated} of {attempted}; {unconfirmed} not confirmed.",
                                              "Profile aktualisiert: {updated} von {attempted}; {unconfirmed} nicht bestätigt.")
                            notice += f'<p role="status">{escape(refresh_note.format(updated=result.get("updated"), attempted=result.get("attempted"), unconfirmed=result.get("unconfirmed")))}</p>'
                            if result.get("additional"):
                                notice += f'<p>{_t("Additional agents remain to be refreshed.", "Weitere Host-Agenten müssen noch aktualisiert werden.")}</p>'
                    parts.append(f"<section><h2>{title}</h2><p>{status} · {count}</p>{alias_note}{notice}<ul>{entries}</ul></section>")
                refresh_button = (f'<button type="submit" name="refresh" value="1">{_t("Start scan", "Scan starten")}</button>'
                                  if snap["sources"] else "")
                form = ('<section><form action="/inventory" method="get">'
                        f'<label>{_t("Search inventory", "Inventar durchsuchen")} <input name="q" maxlength="120" value="{escape(search)}"></label> '
                        f'<button type="submit">{_t("Search", "Suchen")}</button> {refresh_button} <a href="/inventory">{_t("Reset", "Zurücksetzen")}</a></form></section>')
                body = _subpage(f"{_t('InfraScan inventory', 'InfraScan-Inventar')}", form + web_progress.inventory_summary(snap["sources"], _t, confirmed=live_jobs.last_inventory()) + ("".join(parts) or f"<p>{_t('No sources configured.', 'Keine Quellen konfiguriert.')}</p>")).encode()
            except (KeyError, ValueError, IndexError, TypeError, OSError, subprocess.SubprocessError):
                self.send_error(502)
                return
            self._send(200, "text/html; charset=utf-8", body)
            return

    return InventoryHandler
