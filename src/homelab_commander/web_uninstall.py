"""Operator UI for the independent deployment-owner uninstall handoff."""
import json
import os
from html import escape
from pathlib import Path
import tempfile

from .full_uninstall import OPTIONS, fingerprint, read_json, request
from .host_client import _agent_roster

PATH = "/operator/system/uninstall"


def field(name, value):
    return f'<input type="hidden" name="{escape(name)}" value="{escape(value)}">'


def control(name, tr):
    labels = {"turnback": tr("Remove optional Turnback", "Optionales Turnback entfernen"),
              "backup": tr("Also delete backups", "Auch Backups löschen"),
              "history": tr("Also delete History", "Auch History löschen")}
    return f'<label><input type="checkbox" name="{name}" value="yes"> {labels[name]}</label><br>'


def inventory_html(inventory, agents, tr, options=None):
    rows = []
    def add(label, details, selected=True):
        if options is not None:
            marker = tr("Remove", "Entfernen") if selected else tr("Keep", "Behalten")
            label = f"{label} — {marker}"
        rows.append(f"<li><strong>{escape(label)}</strong>: {escape(details)}</li>")
    groups = inventory["services"]
    add(tr("Host Agents and Updaters", "Host-Agenten und Updater"),
        ", ".join(f"{key} ({value})" for key, value in sorted(agents.items())) or tr("None", "Keine"))
    for key in ("external", "turnback", "main"):
        if groups[key]:
            add({"external": tr("External components", "Externe Komponenten"),
                 "turnback": "Turnback", "main": tr("Thelyn containers", "Thelyn-Container")}[key],
                ", ".join(groups[key]), key != "turnback" or "turnback" in (options or set()))
    for row in inventory["files"] + inventory["volumes"]:
        add(tr("Owned resource", "Zugehörige Ressource"), row.get("path", row.get("name")),
            row["kind"] not in OPTIONS or row["kind"] in (options or set()))
    if inventory["networks"]:
        add(tr("Unused installation networks", "Nicht mehr genutzte Installationsnetzwerke"),
            ", ".join(inventory["networks"]))
    return "<ul>" + "".join(rows) + "</ul>"


class Page:
    def __init__(self, path=None, roster=None):
        self.path = Path(path) if path else None
        self.roster = roster or _agent_roster

    def snapshot(self):
        if self.path is None:
            return None
        try:
            inventory = read_json(self.path / "inventory.json")
            available = read_json(self.path / "available.json")
            status = read_json(self.path / "status.json")
        except FileNotFoundError:
            return None
        agents = self.roster() if inventory.get("gateway_service") is not None else {}
        return inventory, available, status, agents

    def render(self, csrf, tr):
        title = tr("Danger zone", "Gefahrenzone")
        warning = tr("Uninstall all Thelyn components in the documented order. Shared resources are not removed.",
                     "Thelyn vollständig in der dokumentierten Reihenfolge deinstallieren. Gemeinsam genutzte Ressourcen bleiben erhalten.")
        content = f'<section class="danger-zone"><h2>{title}</h2><p>{warning}</p>'
        snapshot = self.snapshot()
        if snapshot is None:
            notice = tr("No deployment-owner uninstall worker is configured. Use the local uninstall instructions for your deployment.",
                        "Kein Deinstallationsdienst des Installationsbetreibers eingerichtet. Nutze die lokale Deinstallationsanleitung deiner Installation.")
            return content + f'<p>{notice}</p></section>'
        inventory, available, status, agents = snapshot
        content += f'<p>{tr("Status", "Status")}: {escape(status["status"])} — {escape(status["message"])}</p>'
        content += inventory_html(inventory, agents, tr)
        if status["status"] != "ready":
            notice = tr("A removal is already recorded. For an interrupted job use the deployment-owner retry command.",
                        "Eine Deinstallation wurde bereits erfasst. Bei einer Unterbrechung den lokalen Wiederholungsbefehl verwenden.")
            return content + f'<p>{notice}</p></section>'
        if not available.get("automatic"):
            notice = tr("The operation must be started by the deployment owner on the host after confirmation.",
                        "Nach der Bestätigung muss der Installationsbetreiber die Deinstallation auf dem Host starten.")
            content += f'<p>{notice}</p>'
        return content + (f'<form method="post" action="{PATH}">{field("csrf", csrf)}{field("action", "preview")}'
                          + "".join(control(name, tr) for name in sorted(OPTIONS))
                          + f'<button class="danger-button" type="submit">{tr("Uninstall Thelyn", "Thelyn deinstallieren")}</button></form></section>')

    def action(self, form, csrf, tr):
        snapshot = self.snapshot()
        if snapshot is None:
            raise OSError("Uninstall worker is not configured")
        inventory, available, status, agents = snapshot
        if status["status"] != "ready":
            raise ValueError("Uninstall already recorded")
        action = form.get("action")
        if action == "preview":
            if set(form) - ({"action"} | OPTIONS) or any(form.get(key) != "yes" for key in set(form) & OPTIONS):
                raise ValueError("Invalid selected options")
            options = set(form) & OPTIONS
            expected = fingerprint(inventory)
            title = tr("Are you sure?", "Bist du sicher?")
            warning = tr("Thelyn will be fully uninstalled, including its Host Agents, Updaters and the listed owned components. Only the selected backups and History will be deleted.",
                         "Thelyn wird vollständig deinstalliert, einschließlich seiner Host-Agenten, Updater und der aufgeführten zugehörigen Komponenten. Backups und History werden nur bei Auswahl gelöscht.")
            return (f'<dialog open class="uninstall-confirm danger-zone" aria-labelledby="uninstall-title">'
                    f'<h2 id="uninstall-title">{title}</h2><p>{warning}</p>{inventory_html(inventory, agents, tr, options)}'
                    f'<form method="post" action="{PATH}">{field("csrf", csrf)}{field("action", "confirm")}'
                    f'{field("inventory", expected)}{field("agents", json.dumps(sorted(agents)))}'
                    f'{field("options", json.dumps(sorted(options)))}'
                    f'<a href="{PATH}">{tr("Cancel", "Abbrechen")}</a> '
                    f'<button type="submit" class="danger-button">{tr("Yes, permanently uninstall", "Ja, endgültig deinstallieren")}</button></form></dialog>')
        if action != "confirm" or set(form) != {"action", "inventory", "agents", "options"}:
            raise ValueError("Invalid uninstall action")
        queued = {"inventory": form["inventory"], "agents": json.loads(form["agents"]), "options": json.loads(form["options"])}
        _, confirmed_agents = request(queued, fingerprint(inventory))
        if confirmed_agents != set(agents):
            raise ValueError("Agent inventory changed; preview again")
        mailbox = self.path / "requests"
        fd, tmp = tempfile.mkstemp(prefix=".uninstall-", dir=mailbox)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(queued, stream, sort_keys=True)
            os.link(tmp, mailbox / "request.json")
        finally:
            Path(tmp).unlink(missing_ok=True)
        notice = tr("The independent worker will report the final result outside Thelyn.",
                    "Der unabhängige Dienst meldet das Endergebnis außerhalb von Thelyn.")
        return (f'<section class="danger-zone"><h2>{tr("Uninstall requested", "Deinstallation angefordert")}</h2>'
                f'<p>{notice}</p></section>')


def from_env(environ):
    return Page(environ.get("HOMELAB_COMMANDER_UNINSTALL_STATE"))
