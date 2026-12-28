"""Operator-facing CE policy and approval views. No authentication of its own."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import json
import re
import base64
import binascii
import shlex

from .action_policy import CATEGORIES
from .policy_runtime import Actor, Role
from .semantic_approvals import ContinuationError


RULES = "/operator/policy"
APPROVALS = "/operator/approvals"
_GROUPS = {
    "system-services": ("System & Services", "System & Dienste"),
    "files-storage": ("Files & Storage", "Dateien & Speicher"),
    "containers": ("Containers", "Container"),
    "virtualization": ("Virtualization", "Virtualisierung"),
    "updates-packages": ("Updates & Packages", "Updates & Pakete"),
    "network": ("Network", "Netzwerk"),
    "backup-recovery": ("Backup & Recovery", "Backup & Wiederherstellung"),
    "users-permissions": ("Users & Permissions", "Benutzer & Berechtigungen"),
    "external-interfaces": ("External Interfaces", "Externe Schnittstellen"),
    "shell-scripts": ("Shell & Scripts", "Shell & Skripte"),
}
_LABELS = {
    "without_asking": ("Without asking", "Ohne Rückfrage"),
    "ask_first": ("Ask first", "Mit Rückfrage"),
    "custom": ("Custom", "Benutzerdefiniert"),
}
_ACTIONS = {
    "service.start": ("Start service", "Dienst starten"),
    "service.stop": ("Stop service", "Dienst stoppen"),
    "service.restart": ("Restart service", "Dienst neu starten"),
    "service.enable": ("Enable service", "Dienst aktivieren"),
    "service.disable": ("Disable service", "Dienst deaktivieren"),
    "system.reboot": ("Reboot host", "Host neu starten"),
    "system.shutdown": ("Shut down host", "Host herunterfahren"),
    "process.manage": ("Manage processes", "Prozesse verwalten"),
    "file.create": ("Create file", "Datei erstellen"),
    "file.change": ("Change file", "Datei ändern"),
    "file.move": ("Move file", "Datei verschieben"),
    "file.delete": ("Delete file", "Datei löschen"),
    "file.permissions": ("Change file permissions", "Dateirechte ändern"),
    "storage.mount": ("Manage mounts", "Mounts verwalten"),
    "storage.format": ("Format filesystem", "Dateisystem formatieren"),
    "container.create": ("Create container", "Container erstellen"),
    "container.start": ("Start container", "Container starten"),
    "container.stop": ("Stop container", "Container stoppen"),
    "container.restart": ("Restart container", "Container neu starten"),
    "container.update": ("Update containers", "Container aktualisieren"),
    "container.remove": ("Remove container", "Container entfernen"),
    "container.change": ("Change container", "Container ändern"),
    "container.image": ("Manage images", "Images verwalten"),
    "container.volume": ("Manage volumes", "Volumes verwalten"),
    "guest.create": ("Create guest", "Gast erstellen"),
    "guest.start": ("Start guest", "Gast starten"),
    "guest.stop": ("Stop guest", "Gast stoppen"),
    "guest.change": ("Change guest", "Gast ändern"),
    "guest.migrate": ("Migrate guest", "Gast migrieren"),
    "guest.delete": ("Delete guest", "Gast löschen"),
    "guest.snapshot": ("Manage snapshots", "Snapshots verwalten"),
    "package.install": ("Install packages", "Pakete installieren"),
    "package.update": ("Update packages", "Pakete aktualisieren"),
    "package.remove": ("Remove packages", "Pakete entfernen"),
    "package.sources": ("Change package sources", "Paketquellen ändern"),
    "network.interface": ("Change interfaces", "Schnittstellen ändern"),
    "network.address": ("Change addresses", "Adressen ändern"),
    "network.routing": ("Change routing", "Routing ändern"),
    "network.dns": ("Change DNS", "DNS ändern"),
    "network.firewall": ("Change firewall", "Firewall ändern"),
    "network.change": ("Change network", "Netzwerk ändern"),
    "backup.create": ("Create backup", "Backup erstellen"),
    "backup.restore": ("Restore backup", "Backup wiederherstellen"),
    "backup.delete": ("Delete backup", "Backup löschen"),
    "account.manage": ("Manage accounts", "Konten verwalten"),
    "group.manage": ("Manage groups", "Gruppen verwalten"),
    "credential.manage": ("Manage credentials", "Zugangsdaten verwalten"),
    "rights.manage": ("Manage permissions", "Berechtigungen verwalten"),
    "sudo.execute": ("Execute sudo", "sudo ausführen"),
    "external.api": ("Generic external API call", "Generischer externer API-Aufruf"),
    "external.mcp": ("External MCP call", "Externer MCP-Aufruf"),
    "shell.command": ("Execute command", "Befehl ausführen"),
    "shell.script": ("Execute script", "Skript ausführen"),
}
_JOB = re.compile(r"[0-9a-f]{32}")
_SECRET = re.compile(r"password|secret|token|credential|authorization|content_base64|private_key", re.I)


def _redact(value):
    if isinstance(value, dict):
        return {key: ("[redacted]" if _SECRET.search(key) or key in {"argv", "shell", "command", "env", "content", "script"} else _redact(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return "[redacted]" if isinstance(value, str) else value


def _text(pair, lang):
    return pair[1 if lang == "de" else 0]


def _hidden(name, value):
    return f'<input type="hidden" name="{escape(name)}" value="{escape(str(value), quote=True)}">'


def _command_preview(details):
    # Arbitrary arguments can contain credentials or file bodies.
    safe = {"systemctl", "service", "docker", "podman", "kubectl", "apt", "apt-get",
            "start", "stop", "restart", "status", "enable", "disable", "install", "remove",
            "update", "exec", "ps", "logs"}
    value = details.get("argv", details.get("shell", details.get("command")))
    try:
        words = shlex.split(value) if isinstance(value, str) else value
    except ValueError:
        return "[redacted]"
    if not isinstance(words, list) or not words:
        return None
    return " ".join(word if isinstance(word, str) and word in safe else "[redacted]" for word in words[:12]) + (" …" if len(words) > 12 else "")


def _form(path, csrf, command, **fields):
    return (f'<form method="post" action="{path}">' + _hidden("csrf", csrf)
            + _hidden("command", command) + "".join(_hidden(k, v) for k,v in fields.items()))


def _button(text, name=None, value=None, *, disabled=False):
    attrs = '' if name is None else f' name="{escape(name)}" value="{escape(str(value), quote=True)}"'
    if disabled:
        attrs += ' disabled'
    return f'<button type="submit"{attrs}>{escape(text)}</button>'


def _stamp(value):
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def parse_duration(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+:[0-5][0-9]", raw):
        raise ValueError("use HH:MM")
    hours, minutes = map(int, raw.split(":"))
    seconds = (hours * 60 + minutes) * 60
    if seconds <= 0:
        raise ValueError("positive duration required")
    return seconds


class PolicyPages:
    """Injected trusted single-operator controller; Web auth precedes all calls."""
    def __init__(self, store, queue, actor: Actor, *, continue_job=None, client_registry=None):
        if actor.role is not Role.OPERATOR:
            raise ValueError("operator identity required")
        self.store, self.queue, self.actor = store, queue, actor
        self.continue_job = continue_job
        self.client_registry = client_registry

    def pending_count(self):
        return sum(row["state"] == "waiting" for row in self.queue.waiting(self.actor))

    def rules(self, csrf, language, *, preview=None):
        t = lambda en, de: _text((en, de), language)
        state = self.store.snapshot()
        legend = (
            f'<p class="policy-legend"><span>✓ {t("Without asking", "Ohne Rückfrage")}</span> '
            f'<span>? {t("Ask first", "Mit Rückfrage")}</span> '
            f'<span>☷ {t("Mixed", "Benutzerdefiniert")}</span> '
            f'<span>⊘ {t("Forbidden", "Verboten")}</span></p>'
        )
        reset = (_form(RULES, csrf, "reset-preferences", revision=state.revision)
                 + f'<p>{t("Restores all action preferences and removes custom prohibitions. An active approval pause is unchanged.", "Setzt alle Aktionsregeln zurück und entfernt benutzerdefinierte Verbote. Eine aktive Freigabepause bleibt unverändert.")}</p>'
                 + _button(t("Reset to defaults", "Auf Standard zurücksetzen")) + '</form>')
        body = [self._pause(state, csrf, language, preview), reset, legend]
        labels = {"without_asking": ("✓", t("Without asking", "Ohne Rückfrage")),
                  "ask_first": ("?", t("Ask first", "Mit Rückfrage")),
                  "custom": ("☷", t("Mixed", "Benutzerdefiniert"))}
        forbid_label = t("Forbidden overrides approval", "Verboten hat Vorrang")
        for category, actions in CATEGORIES.items():
            summary = state.policy.category_state(category)
            title = _text(_GROUPS[category], language)
            symbol, label = labels[summary["approval"]]
            forbid_summary = {"none": "", "some": t("Some forbidden", "Teilweise verboten"),
                              "all": t("All forbidden", "Alles verboten")}[summary["forbidden"]]
            badges = f'<span class="policy-status" role="img" title="{escape(label)}" aria-label="{escape(label)}">{symbol}</span>'
            if forbid_summary:
                badges += f'<span class="policy-status policy-forbidden" role="img" title="{escape(forbid_summary)}" aria-label="{escape(forbid_summary)}">⊘</span>'
            body.append(f'<details class="policy-category" id="policy-{escape(category)}">'
                        f'<summary><span>{escape(title)}</span>{badges}<span class="policy-chevron" aria-hidden="true">⌄</span></summary>')
            body.append(_form(RULES, csrf, "category-preferences", revision=state.revision, category=category)
                        .replace("<form ", '<form data-policy-category ', 1))
            body.append(f'<div class="policy-bulk"><span>{t("Set all", "Alle setzen")}</span>'
                        f'<button type="button" data-policy-bulk="allow" title="{t("Without asking","Ohne Rückfrage")}" aria-label="{t("Without asking","Ohne Rückfrage")}">✓</button>'
                        f'<button type="button" data-policy-bulk="ask" title="{t("Ask first","Mit Rückfrage")}" aria-label="{t("Ask first","Mit Rückfrage")}">?</button>'
                        f'<button type="button" data-policy-bulk="forbid" title="{t("Forbid all","Alle verbieten")}" aria-label="{t("Forbid all","Alle verbieten")}">⊘</button>'
                        f'<button type="button" data-policy-bulk="unforbid" title="{t("Remove all prohibitions","Alle Verbote aufheben")}" aria-label="{t("Remove all prohibitions","Alle Verbote aufheben")}">↺</button></div>')
            for action in actions:
                preference = state.policy.preference(action)
                name = _text(_ACTIONS[action], language)
                body.append(f'<div class="policy-action" id="policy-action-{escape(action)}" data-policy-action>'
                            f'<input type="hidden" name="row:{escape(action)}" value="1">'
                            f'<span class="policy-action-name">{escape(name)}</span>'
                            f'<div class="policy-action-controls" role="group" aria-label="{escape(name)}">')
                disabled = " disabled" if preference.forbidden else ""
                for ask, value, icon_ in ((False, "0", "✓"), (True, "1", "?")):
                    caption = t("Ask first", "Mit Rückfrage") if ask else t("Without asking", "Ohne Rückfrage")
                    checked = " checked" if preference.ask == ask else ""
                    body.append(f'<label class="policy-switch" title="{escape(caption)}">'
                                f'<input data-policy-ask type="radio" name="ask:{escape(action)}" value="{value}"'
                                f' aria-label="{escape(caption)}"{checked}{disabled}><span aria-hidden="true">{icon_}</span></label>')
                checked = " checked" if preference.forbidden else ""
                body.append(f'<label class="policy-switch policy-prohibition" title="{escape(forbid_label)}">'
                            f'<input data-policy-prohibition type="checkbox" name="forbid:{escape(action)}" value="1"'
                            f' aria-label="{escape(forbid_label)}"{checked}><span aria-hidden="true">⊘</span></label></div></div>')
            body.append(f'<div class="policy-footer"><span data-policy-dirty hidden role="status">{t("Unsaved changes", "Nicht gespeichert")}</span>'
                        + _button(t("Apply", "Übernehmen")) + '</div></form></details>')
        return "".join(body)

    def _pause(self,state,csrf,language,preview):
        t=lambda en,de:_text((en,de),language)
        now=int(self.store.clock())
        title=t("Approval pause","Freigabepause")
        body=[f'<section id="approval-pause"><h2>{title}</h2>']
        if state.pause_active(now):
            end=_stamp(state.pause_until)
            body.append(f'<p>{t("Active until","Aktiv bis")} <time datetime="{end}" data-local-time>{end}</time> '
                        f'(<span data-policy-remaining="{state.pause_until}">{state.pause_until-now}</span> s)</p>')
            body.append(_form(RULES,csrf,"pause-stop",revision=state.revision)
                        +_button(t("Stop","Beenden"))+'</form>')
        else:
            body.append(f'<p>{t("No active pause","Keine aktive Pause")}</p>')
        if preview is not None:
            duration,end=preview
            body.append(f'<p>{t("Calculated end time","Berechnetes Ende")}: <time datetime="{_stamp(end)}" data-local-time>{_stamp(end)}</time></p>')
            body.append(_form(RULES,csrf,"pause-start",revision=state.revision,duration=duration)
                        +_button(t("Confirm start","Start bestätigen"))+'</form>')
        body.append(_form(RULES,csrf,"pause-preview",revision=state.revision)
                    .replace("<form ", '<form class="policy-pause-presets" ', 1)
                    +_button("15 min","preset","15")+_button("1 h","preset","60")
                    +_button("4 h","preset","240")+'</form>')
        body.append(_form(RULES,csrf,"pause-preview",revision=state.revision)
                    +f'<label>{t("Custom","Benutzerdefiniert")} (HH:MM) <input name="custom" value="00:00" required></label>'
                    +_button(t("Preview","Vorschau"))+'</form></section>')
        body.append('<script src="/policy.js" defer></script>')
        return "".join(body)

    def identity_label(self, identity, language):
        """Use the same verified actor label for cards and notifications."""
        from .actor_display import actor_label
        lookup = (lambda value: self.client_registry.identity_metadata(self.actor, value)) if self.client_registry is not None else None
        return actor_label(identity, lookup, lambda en, de: _text((en, de), language))

    def notification_details(self, row, language):
        identity = row.get("actor", {}).get("identity", "")
        label = self.identity_label(identity, language)
        actions = [_text(_ACTIONS[a], language) for a in row.get("actions", []) if a in _ACTIONS]
        details = self.queue.details(self.actor, row["job_id"])
        preview = _command_preview(details) if isinstance(details, dict) else None
        return {"initiator": str(label)[:120],
                "action": ", ".join(actions)[:200] or _text(("Action", "Aktion"), language),
                "target": str(row.get("target") or "-")[:120],
                "command": (preview or "")[:160]}

    def approvals(self,csrf,language):
        t=lambda en,de:_text((en,de),language)
        rows=self.queue.history(self.actor)
        body=[f'<p>{t("Pending approvals","Offene Freigaben")}: {sum(row["state"]=="waiting" for row in rows)}</p>']
        body.append(f'<p><a href="/operator/approvals">{t("Refresh status", "Status aktualisieren")}</a></p>')
        if any(row["state"] in {"waiting", "approved", "started"} for row in rows):
            body.append('<script src="/policy.js" defer></script><span data-approval-refresh hidden></span>')
        states = {"waiting": ("Waiting for decision", "Wartet auf Entscheidung"),
                  "approved": ("Approved; waiting to start", "Freigegeben; wartet auf Start"),
                  "started": ("Started; outcome not yet known", "Gestartet; Ergebnis noch unbekannt"),
                  "completed": ("Completed", "Abgeschlossen"), "denied": ("Denied", "Abgelehnt"),
                  "failed": ("Failed", "Fehlgeschlagen"), "expired": ("Expired", "Abgelaufen")}
        for row in rows:
            job=row["job_id"]
            identity = row["actor"]["identity"]
            label = self.identity_label(identity, language)
            action_label = ", ".join(_text(_ACTIONS[a], language) for a in row["actions"])
            body.append(f'<article id="approval-{escape(job)}"><h2>{escape(action_label)}</h2>'
                        f'<p>{t("Target","Ziel")}: {escape(row["target"] or "-")} &middot; {t("Initiator","Ausl&ouml;ser")}: {escape(label)}</p>'
                        f'<p>{t("Actions","Aktionen")}: {escape(", ".join(_text(_ACTIONS[a],language) for a in row["actions"]))}</p>')
            body.append(f'<p>{t("Status", "Status")}: {t(*states[row["state"]])}</p>')
            if identity.startswith("oidc:") and label == t("Unidentified connection", "Nicht zugeordnete Verbindung"):
                body.append(f'<form method="post" action="/operator/ai-clients">'
                            f'<input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">'
                            f'<input type="hidden" name="command" value="label-legacy">'
                            f'<input type="hidden" name="identity" value="{escape(identity, quote=True)}">'
                            f'<label>{t("Connection name", "Verbindungsname")} <input name="label" required></label> '
                            f'<button type="submit">{t("Save name in AI clients", "Name unter KI-Clients speichern")}</button>'
                            f'<p>{t("Display name only; access stays unchanged.", "Nur Anzeigename; der Zugriff bleibt unverändert.")}</p></form>')
            details=self.queue.details(self.actor,job)
            is_file = row["operation_id"] == "host-agent.file_write"
            if details is not None:
                preview = _command_preview(details)
                if preview is not None:
                    body.append(f'<p>{t("Command", "Befehl")}: <code>{escape(preview)}</code></p>')
                shown = dict(details)
                if is_file:
                    shown.pop("content_base64", None)
                body.append(f'<details><summary>{t("Request details","Anfragedetails")}</summary><pre>'
                            +escape(json.dumps(_redact(shown),ensure_ascii=False,indent=2))+'</pre></details>')
            if is_file and row["state"] == "waiting":
                body.append(f'<p>{t("Content","Inhalt")}: <a href="/operator/approvals/content?job={escape(job,quote=True)}">{t("Show content","Inhalt anzeigen")}</a></p>')
            if row["state"]=="waiting":
                body.append(_form(APPROVALS,csrf,"decide",job_id=job)
                            +_button(t("Approve","Freigeben"),"decision","approve")
                            +_button(t("Deny","Ablehnen"),"decision","deny")+'</form>')
            body.append("</article>")
        return "".join(body)

    def content_preview(self, job, language):
        """Explicit authenticated GET; no contents enter the normal approval page."""
        t=lambda en,de:_text((en,de),language)
        if not isinstance(job,str) or not _JOB.fullmatch(job):
            raise ValueError("invalid request ID")
        raw = self.queue.pending_file_content(self.actor, job)
        if raw is None:
            return None
        try:
            content = base64.b64decode(raw, validate=True)
        except (ValueError,binascii.Error):
            return f'<p>{t("Invalid encoded content","Ung&uuml;ltiger kodierter Inhalt")}</p>'
        size = len(content)
        body = [f'<p>{size} {t("bytes","Bytes")}</p>']
        try:
            decoded = content.decode("utf-8")
            if any((ord(c)<32 and c not in "\n\r\t") or 127<=ord(c)<160 for c in decoded):
                raise UnicodeError("binary content")
        except UnicodeError:
            body.append(f'<p>{t("Binary or non-text content; not rendered as text.","Bin&auml;rer oder Nicht-Text-Inhalt; wird nicht als Text dargestellt.")}</p>')
        else:
            body.append(f'<pre>{escape(decoded)}</pre>')
        body.append(f'<p><a href="/operator/approvals#approval-{job}">{t("Back to approval","Zur&uuml;ck zur Freigabe")}</a></p>')
        return "".join(body)

    def apply(self,path,fields):
        """Already authenticated, CSRF-validated single-valued form fields."""
        command=fields.get("command")
        if path==APPROVALS:
            if set(fields)!={"command","job_id","decision"} or command!="decide" or not _JOB.fullmatch(fields["job_id"]) or fields["decision"] not in {"approve","deny"}:
                raise ValueError("invalid decision")
            approve=fields["decision"]=="approve"
            if not self.queue.decide(self.actor,fields["job_id"],approve=approve):
                raise ContinuationError("request is no longer waiting")
            if approve and self.continue_job is not None:
                # The callback is a trusted worker signal; persistent approval
                # remains even if that signal fails.
                try:
                    self.continue_job(fields["job_id"])
                except (OSError,ValueError,RuntimeError):
                    pass
            return None
        if path!=RULES or "revision" not in fields:
            raise ValueError("invalid policy action")
        revision=int(fields["revision"])
        if command in {"action-ask","category-ask","action-forbidden","category-forbidden"}:
            key="action" if command.startswith("action-") else "category"
            setter=self.store.set_action if key=="action" else self.store.set_category
            if command.endswith("-ask"):
                if set(fields)!={"command","revision",key,"ask"} or fields["ask"] not in {"0","1"}:
                    raise ValueError("invalid approval preference")
                setter(self.actor,revision,fields[key],ask=fields["ask"]=="1")
            else:
                if set(fields) not in ({"command","revision",key},{"command","revision",key,"forbidden"}) or fields.get("forbidden","1")!="1":
                    raise ValueError("invalid prohibition preference")
                setter(self.actor,revision,fields[key],forbidden="forbidden" in fields)
        elif command == "category-preferences":
            category = fields.get("category")
            actions = CATEGORIES.get(category)
            if actions is None:
                raise ValueError("unknown policy category")
            allowed = {"command", "revision", "category"} | {
                prefix + action for action in actions for prefix in ("row:", "ask:", "forbid:")
            }
            if set(fields) - allowed:
                raise ValueError("invalid policy category preferences")
            changes = {}
            for action in actions:
                if fields.get("row:" + action) != "1":
                    raise ValueError("missing category action")
                ask = fields.get("ask:" + action)
                forbidden = fields.get("forbid:" + action)
                if ask not in (None, "0", "1") or forbidden not in (None, "1"):
                    raise ValueError("invalid policy preference")
                changes[action] = (None if ask is None else ask == "1", forbidden == "1")
            self.store.set_category_preferences(self.actor, revision, category, changes)
        elif command == "reset-preferences" and set(fields) == {"command", "revision"}:
            self.store.reset_preferences(self.actor, revision)
        elif command=="pause-preview":
            if set(fields)=={"command","revision","preset"} and fields["preset"] in {"15","60","240"}:
                duration=int(fields["preset"])*60
            elif set(fields)=={"command","revision","custom"}:
                duration=parse_duration(fields["custom"])
            else:
                raise ValueError("invalid pause duration")
            end=int(self.store.clock())+duration
            _stamp(end)
            return duration,end
        elif command=="pause-start" and set(fields)=={"command","revision","duration"}:
            self.store.start_pause(self.actor,revision,int(fields["duration"]))
        elif command=="pause-stop" and set(fields)=={"command","revision"}:
            self.store.stop_pause(self.actor,revision)
        else:
            raise ValueError("invalid policy action")
        return None


SCRIPT = """
(() => {
  for (const form of document.querySelectorAll('[data-policy-category]')) {
    const rows = [...form.querySelectorAll('[data-policy-action]')];
    const update = () => {
      for (const row of rows) {
        const prohibited = row.querySelector('[data-policy-prohibition]').checked;
        for (const input of row.querySelectorAll('[data-policy-ask]')) input.disabled = prohibited;
      }
    };
    const state = () => rows.map(row => {
      const prohibition = row.querySelector('[data-policy-prohibition]').checked;
      const ask = row.querySelector('[data-policy-ask]:checked').value;
      return prohibition ? 'forbidden' : ask;
    }).join(',');
    update();
    const initial = state();
    const dirty = form.querySelector('[data-policy-dirty]');
    const apply = form.querySelector('button[type="submit"],button:not([type])');
    const changed = () => {
      update();
      const different = state() !== initial;
      dirty.hidden = !different;
      if (apply) apply.disabled = !different;
    };
    form.addEventListener('change', changed);
    for (const button of form.querySelectorAll('[data-policy-bulk]')) {
      button.addEventListener('click', () => {
        for (const row of rows) {
          const prohibition = row.querySelector('[data-policy-prohibition]');
          const command = button.dataset.policyBulk;
          if (command === 'forbid') prohibition.checked = true;
          if (command === 'unforbid') prohibition.checked = false;
          if (!prohibition.checked && (command === 'ask' || command === 'allow')) {
            row.querySelector('[data-policy-ask][value="' + (command === 'ask' ? '1' : '0') + '"]').checked = true;
          }
        }
        changed();
      });
    }
    changed();
  }
  if (document.querySelector('[data-approval-refresh]')) {
    setInterval(() => { if (!document.querySelector('details[open]') && document.activeElement === document.body) location.reload(); }, 10000);
  }
  const remaining = () => {
    for (const item of document.querySelectorAll('[data-policy-remaining]')) {
      item.textContent = Math.max(0, Math.ceil(Number(item.dataset.policyRemaining) - Date.now()/1000));
    }
  };
  remaining(); setInterval(remaining, 1000);
})();
"""
