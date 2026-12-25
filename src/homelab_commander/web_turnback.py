"""Operator-facing Turnback registration and backup requests; no recovery secrets."""
from contextlib import contextmanager
import fcntl
from html import escape
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit
import uuid

PATH = "/operator/turnback"
STATE_ENV = "HOMELAB_COMMANDER_TURNBACK_STATE"


class TurnbackError(ValueError):
    pass


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Turnback:
    def __init__(self, state):
        self.state = Path(state)
        if not self.state.is_absolute() or not self.state.is_dir():
            raise TurnbackError("configuration_unavailable")

    def read(self):
        return read_json(self.state / "control.json", {
            "targets": [], "registered": None, "daily": False, "registration": None,
            "backup": None, "results": [], "status": "waiting_for_scheduler"})

    @contextmanager
    def change(self):
        with (self.state / ".control.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            value = self.read()
            yield value
            write_json(self.state / "control.json", value)

    def register(self, target, root, script, url):
        for path in (root, script):
            if not isinstance(path, str) or not Path(path).is_absolute() or "\0" in path:
                raise TurnbackError("invalid_path")
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.fragment or parsed.query):
                raise ValueError
            _ = parsed.port
        except ValueError as exc:
            raise TurnbackError("invalid_recovery_url") from exc
        with self.change() as control:
            if control["registered"] or control["registration"]:
                raise TurnbackError("registration_already_configured")
            if target not in control["targets"]:
                raise TurnbackError("unknown_target")
            control["registration"] = {"target": target, "root": root, "script": script, "url": url}
            control["status"] = "registration_queued"

    def schedule(self, enabled):
        with self.change() as control:
            if not control["registered"]:
                raise TurnbackError("not_registered")
            control["daily"] = enabled

    def request_backup(self, reason):
        if reason not in ("manual", "pre_update"):
            raise TurnbackError("invalid_request")
        with self.change() as control:
            if not control["registered"]:
                raise TurnbackError("not_registered")
            if control["backup"]:
                raise TurnbackError("backup_pending")
            job = {"id": uuid.uuid4().hex, "reason": reason}
            control["backup"] = job
            control["status"] = "backup_queued"
            return job["id"]

    def pre_update(self, timeout=3600):
        """For the explicitly configured existing self-update worker."""
        if not self.read()["registered"]:
            return {"status": "not_registered"}
        deadline = time.monotonic() + timeout
        job = None
        while time.monotonic() < deadline:
            if job is None:
                try:
                    job = self.request_backup("pre_update")
                except TurnbackError as exc:
                    if str(exc) != "backup_pending":
                        raise
            if job is not None:
                for result in self.read()["results"]:
                    if result["id"] == job:
                        return result
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        return {"status": "unconfirmed"}

    def action(self, fields):
        action = fields.get("action")
        if action == "register" and set(fields) == {"action", "target", "root", "script", "url"}:
            self.register(fields["target"], fields["root"], fields["script"], fields["url"])
        elif action in ("enable_daily", "disable_daily") and set(fields) == {"action"}:
            self.schedule(action == "enable_daily")
        elif action == "backup_now" and set(fields) == {"action"}:
            self.request_backup("manual")
        else:
            raise TurnbackError("invalid_request")

    def render(self, csrf, translate=lambda en, de: en):
        t = translate
        c = self.read()
        token = f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
        def button(action, label):
            return (f'<form method="post" action="{PATH}">{token}<button name="action" value="{action}">'
                    f'{escape(label)}</button></form>')
        labels = {
            "waiting_for_scheduler": t("Waiting for backup worker", "Warte auf Backup-Dienst"),
            "registration_queued": t("Registration queued", "Registrierung vorgemerkt"),
            "registration_failed": t("Registration failed; check the selected target and recovery paths", "Registrierung fehlgeschlagen; Ziel und Recovery-Pfade prüfen"),
            "registered": t("Registered", "Registriert"),
            "backup_queued": t("Backup queued", "Backup vorgemerkt"),
            "backup_running": t("Backup running", "Backup läuft"),
            "backup_failed": t("Backup not confirmed", "Backup nicht bestätigt"),
            "backup_confirmed": t("Backup confirmed", "Backup bestätigt"),
            "daily_paused": t("Daily schedule paused", "Tägliche Sicherung pausiert"),
        }
        notice = labels.get(c["status"], t("Backup worker available", "Backup-Dienst verfügbar"))
        parts = [f'<section id="backups"><h2>{t("Backups", "Sicherungen")}</h2><p>{escape(notice)}</p>']
        if c["registered"]:
            parts.append(f'<p>{t("Daily backup", "Tägliche Sicherung")}: {t("enabled", "aktiviert") if c["daily"] else t("paused", "pausiert")}</p>')
            latest = c.get("last_success")
            if latest:
                parts.append(f'<p>{t("Last confirmed generation", "Letzte bestätigte Sicherung")}: {escape(latest["generation"])} ({escape(latest["day"])})</p>')
            parts.append(button("disable_daily" if c["daily"] else "enable_daily",
                                t("Pause daily backup", "Tägliches Backup pausieren") if c["daily"] else t("Enable daily backup", "Tägliches Backup aktivieren")))
            if not c["backup"]:
                parts.append(button("backup_now", t("Back up now", "Jetzt sichern")))
        else:
            parts.append(f'<p>{t("Register a recovery target before creating backups.", "Registriere vor der Sicherung ein Recovery-Ziel.")}</p>')
        parts.append(f'</section><section id="recovery"><h2>{t("Recovery", "Wiederherstellung")}</h2>')
        if c["registered"]:
            registered = c["registered"]
            parts.append(f'<p>{t("Recovery target", "Recovery-Ziel")}: {escape(registered["target"])}</p>')
            parts.append(f'<p><a href="{escape(registered["url"], quote=True)}">{t("Open independent Turnback Recovery", "Unabhängiges Turnback Recovery öffnen")}</a></p>')
        elif not c["registration"] and c["targets"]:
            options = "".join(f'<option value="{escape(x)}">{escape(x)}</option>' for x in c["targets"])
            parts.append(f'<form method="post" action="{PATH}">{token}'
                         f'<label>{t("Configured SSH target", "Konfiguriertes SSH-Ziel")} <select name="target" required>{options}</select></label>'
                         f'<label>{t("Independent backup root", "Unabhängiger Backup-Pfad")} <input name="root" required></label>'
                         f'<label>{t("Receiver script path", "Pfad zum Empfangsskript")} <input name="script" required></label>'
                         f'<label>{t("Direct Recovery HTTPS URL", "Direkte Recovery-HTTPS-URL")} <input type="url" name="url" required></label>'
                         f'<p>{t("The recovery passphrase stays on the independent host; it is not entered here.", "Die Recovery-Passphrase bleibt auf dem unabhängigen Host und wird hier nicht eingegeben.")}</p>'
                         f'<button name="action" value="register">{t("Register", "Registrieren")}</button></form>')
        else:
            parts.append(f'<p>{t("Select an already configured SSH target when the worker is ready.", "Wähle ein bereits konfiguriertes SSH-Ziel, sobald der Dienst bereit ist.")}</p>')
        parts.append(f'<p>{t("Turnback never starts a restore automatically.", "Turnback startet keine Wiederherstellung automatisch.")}</p></section>')
        return "".join(parts)


def from_env(environ):
    state = environ.get(STATE_ENV)
    return Turnback(state) if state else None
