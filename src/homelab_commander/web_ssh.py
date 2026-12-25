"""Operator SSH connection page, using admitted generic MCP operations."""
from __future__ import annotations

from html import escape
import json
import sys
import uuid

from . import managed_ssh_state

PATH = "/operator/connections/ssh"


class SSHActionError(ValueError):
    """A fixed operator-facing message; never include private tool payloads."""


class Pages:
    def __init__(self, invoke):
        self.invoke = invoke

    def snapshot(self):
        return self.invoke("ssh.list", {})

    def submit(self, form):
        intent = form.get("intent")
        if intent == "prepare":
            if set(form) != {"intent", "name", "host", "user", "port", "fingerprint", "nonce"}:
                raise ValueError("Invalid SSH connection form")
            alias = managed_ssh_state.alias_for_name(form["name"], nonce=form["nonce"])
            args = {"target": alias, "name": form["name"], "host": form["host"],
                    "user": form["user"], "port": int(form["port"]), "fingerprint": form["fingerprint"]}
            return intent, self.invoke("ssh.prepare", args)
        if intent in {"test", "revoke"} and set(form) == {"intent", "target"}:
            return intent, self.invoke("ssh." + intent, {"target": form["target"]})
        raise ValueError("Invalid SSH connection form")


def operator_pages(runtime, actor, env):
    """Bind the same central deliberate operator dispatcher used by Web Tune."""
    from .api_tools import api_tools, managed_ssh_api_operations
    from .audit import StreamSink, sink_from_env
    from .server import Server, LEGACY_OPTIONS
    from .tools import Tool
    env = dict(env)
    provider = managed_ssh_api_operations(env)
    if provider is None or runtime is None or any(key in env for key in LEGACY_OPTIONS):
        return None, None
    if not env.get("HOMELAB_COMMANDER_AUDIT_FILE") and env.get("HOMELAB_COMMANDER_WEB_AUDIT_FILE"):
        env["HOMELAB_COMMANDER_AUDIT_FILE"] = env["HOMELAB_COMMANDER_WEB_AUDIT_FILE"]
    sink = (sink_from_env(env) if ("HOMELAB_COMMANDER_AUDIT_FILE" in env or
                                  "HOMELAB_COMMANDER_AUDIT_STDERR" in env)
            else StreamSink(sys.stderr))
    try:
        registry = {tool.name: tool for tool in api_tools(Tool, {"ssh": provider})}
        server = Server(None, actor.identity, registry=registry, audit=sink,
                        local_tools=frozenset(registry),
                        local_writes=frozenset(name for name, tool in registry.items() if not tool.read_only),
                        invocation_policy=runtime.bind(actor, env), semantic_approval_queue=runtime.queue)

        def invoke(operation, args):
            response = server.invoke_operator(operation, args)
            if not isinstance(response, dict) or response.get("isError") is not False:
                raise SSHActionError("SSH operation not confirmed")
            try:
                payload = json.loads(response["content"][0]["text"])
                if not isinstance(payload, dict):
                    raise ValueError
                return payload
            except (ValueError, KeyError, TypeError, IndexError):
                raise SSHActionError("SSH operation not confirmed") from None
        return Pages(invoke), sink
    except BaseException:
        sink.close()
        raise


def _hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{escape(str(value))}">'


def _button_form(csrf, target, intent, label, *, danger=False):
    style = ' class="danger-button"' if danger else ""
    return (f'<form method="post" action="{PATH}">' + _hidden("csrf", csrf) + _hidden("intent", intent)
            + _hidden("target", target) + f'<button type="submit"{style}>{escape(label)}</button></form>')


def _copyable(command, ident, translate):
    caption = translate("Copy command", "Befehl kopieren")
    return (f'<div class="ssh-copy"><textarea readonly rows="4" id="{ident}" aria-label="{escape(caption)}">'
            f'{escape(command)}</textarea><button type="button" class="icon-button" data-copy-ssh="{ident}" '
            f'aria-label="{escape(caption)}" title="{escape(caption)}">⧉</button></div>')


def render(snapshot, csrf, translate, *, feedback=None, error=None):
    t = translate
    if snapshot is None:
        return f'<p>{t("Managed SSH is not configured in this installation.", "Verwaltetes SSH ist in dieser Installation nicht eingerichtet.")}</p>'
    body = []
    if error:
        body.append(f'<p class="notice" role="alert">{t("SSH operation not confirmed. Check the target, fingerprint, connection and existing policy.", "SSH-Aktion nicht bestätigt. Ziel, Fingerabdruck, Verbindung und bestehende Regeln prüfen.")}</p>')
    if feedback:
        intent, result = feedback
        if intent == "prepare":
            body.append(f'<section class="notice"><h2>{t("Public key installation command", "Befehl zur Installation des öffentlichen Schlüssels")}</h2>'
                        f'<p>{t("Run this once on the target as the selected account. Then test the connection.", "Einmal auf dem Ziel als gewähltes Benutzerkonto ausführen. Anschließend die Verbindung testen.")}</p>'
                        + _copyable(result["install_command"], "ssh-install-command", t) + '</section>')
        elif intent == "test":
            body.append(f'<p class="notice">{t("Connection verified by SSH login.", "Verbindung durch SSH-Anmeldung bestätigt.")}</p>')
        elif intent == "revoke":
            caption = (t("Remote key absence confirmed; SSH login rejected; private key deleted.", "Remote-Schlüssel nachweislich entfernt; SSH-Anmeldung abgelehnt; privater Schlüssel gelöscht.")
                       if result.get("local_cleanup") == "complete" else
                       t("Revocation pending. The connection is disabled; the retained private key is used only to finish revocation.", "Widerruf offen. Die Verbindung ist deaktiviert; der private Schlüssel bleibt nur zur Fertigstellung des Widerrufs erhalten.")
                       if result.get("local_cleanup") == "pending" else
                       t("Legacy revocation; see remote cleanup status.", "Früherer Widerruf; Status der Remote-Bereinigung beachten."))
            body.append(f'<p class="notice">{caption}</p>')
    body.append(f'<section class="settings-card"><h2>{t("Add SSH connection", "SSH-Verbindung anlegen")}</h2>'
                f'<form class="ssh-create" method="post" action="{PATH}">'
                + _hidden("csrf", csrf) + _hidden("intent", "prepare") + _hidden("nonce", uuid.uuid4().hex[:12])
                + f'<label>{t("Connection name", "Verbindungsname")} <input name="name" required maxlength="120"></label>'
                f'<label>{t("Host", "Host")} <input name="host" required placeholder="192.0.2.1"></label>'
                f'<label>{t("SSH user", "SSH-Benutzer")} <input name="user" required></label>'
                f'<label>{t("Port", "Port")} <input name="port" type="number" min="1" max="65535" required value="22"></label>'
                f'<label class="ssh-full">{t("Trusted host key fingerprint", "Vertrauenswürdiger Host-Schlüssel-Fingerabdruck")} '
                '<input name="fingerprint" required placeholder="SHA256:…"></label>'
                f'<p class="ssh-full">{t("Read the fingerprint from a trusted console on the target, e.g. ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub.", "Fingerabdruck auf einer vertrauenswürdigen Konsole des Ziels ermitteln, z. B. ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub.")}</p>'
                f'<button type="submit">{t("Prepare connection", "Verbindung vorbereiten")}</button></form></section>')
    labels = {"ok": t("Last test successful", "Letzter Test erfolgreich"),
              "unconfirmed": t("Last test not confirmed", "Letzter Test nicht bestätigt"),
              "not_tested": t("Configured – not tested", "Eingerichtet – nicht geprüft"),
              "configured": t("Externally configured", "Extern konfiguriert")}
    body.append(f'<h2>{t("Connections", "Verbindungen")}</h2>')
    if not snapshot["items"]:
        body.append(f'<p>{t("No SSH connections configured.", "Keine SSH-Verbindungen eingerichtet.")}</p>')
    for item in snapshot["items"]:
        alias = item["target"]
        tested = item.get("tested_at")
        time_markup = (f'<time data-local-time datetime="{escape(tested)}">{escape(tested)}</time>' if tested else "—")
        status = escape(labels.get(item["status"], labels["not_tested"]))
        actions = ""
        if item["managed"]:
            actions = (_button_form(csrf, alias, "test", t("Test", "Testen"))
                       + _button_form(csrf, alias, "revoke", t("Revoke", "Widerrufen"), danger=True))
            params = (f'<p>{t("Target alias", "Zielalias")}: {escape(alias)}</p>'
                      f'<p>{t("Host", "Host")}: {escape(item["host"])} · {t("User", "Benutzer")}: {escape(item["user"])} · Port: {int(item["port"])}</p>')
        else:
            params = f'<p>{escape(item["endpoint"])} · {t("Managed outside Thelyn", "Außerhalb von Thelyn verwaltet")}</p>'
        body.append(f'<article class="ssh-target-row"><div class="ssh-summary"><strong>{escape(item["name"])}</strong>'
                    f'<span>{status}</span><span>{t("Last test", "Letzter Test")}: {time_markup}</span>'
                    f'<div class="ssh-target-actions">{actions}</div></div><details><summary>{t("Details", "Details")}</summary>{params}</details></article>')
    if snapshot["revoked"]:
        body.append(f'<h2>{t("Revoked connections", "Widerrufene Verbindungen")}</h2>')
        for i, item in enumerate(snapshot["revoked"]):
            pending = item["remote_cleanup"] != "confirmed_absent"
            retry = item.get("local_cleanup") == "pending"
            if pending:
                label = t("Remote cleanup pending", "Remote-Bereinigung offen")
            elif retry:
                label = t("SSH rejection verification pending", "Prüfung der SSH-Ablehnung offen")
            elif item.get("local_cleanup") == "complete":
                label = t("Verified revoked; private key deleted", "Widerruf bestätigt; privater Schlüssel gelöscht")
            else:
                label = t("Remote key absence confirmed (legacy)", "Remote-Schlüssel nachweislich nicht mehr vorhanden (früherer Widerruf)")
            stamp = escape(item["revoked_at"])
            detail = (f'<p>{t("Target alias", "Zielalias")}: {escape(item["target"])} · {escape(item["user"])}@{escape(item["host"])}:{int(item["port"])}</p>')
            if retry:
                detail += f'<p>{t("The private key is retained only for retrying the pending revocation. A timeout is not proof of a revoked key.", "Der private Schlüssel bleibt nur für den erneuten Widerrufsversuch erhalten. Ein Timeout ist kein Nachweis eines widerrufenen Schlüssels.")}</p>'
                detail += _button_form(csrf, item["target"], "revoke", t("Retry revocation", "Widerruf erneut versuchen"), danger=True)
            if pending and not retry:
                detail += (f'<p>{t("Run this exact cleanup command on the target as the selected account. Thelyn no longer uses this profile. If the key was edited or a nonstandard file is used, manual inspection may be necessary.", "Diesen exakten Bereinigungsbefehl auf dem Ziel als gewähltes Benutzerkonto ausführen. Thelyn verwendet dieses Profil nicht mehr. Bei einem geänderten Schlüsseleintrag oder einer abweichenden Datei kann eine manuelle Prüfung nötig sein.")}</p>'
                           + _copyable(item["cleanup_command"], f"ssh-cleanup-{i}", t))
            body.append(f'<article class="ssh-target-row"><div class="ssh-summary"><strong>{escape(item["name"])}</strong>'
                        f'<span>{label}</span><time data-local-time datetime="{stamp}">{stamp}</time></div>'
                        f'<details><summary>{t("Details", "Details")}</summary>{detail}</details></article>')
    return "".join(body)
