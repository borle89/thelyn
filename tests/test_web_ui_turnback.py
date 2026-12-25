from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlencode
from unittest.mock import Mock

from homelab_commander import web_turnback
from homelab_commander.web_ui import make_server
from homelab_commander.turnback_scheduler import Scheduler
from homelab_commander.package_cli import run_update_job, Packages

# Repository fixture exercises the exact receiver CLI in a separate process.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "recovery"))
import backup_delivery
import encrypted_recovery
from test_backup_delivery import LocalTransport


class ExistingAuth:
    csrf = "fixture-csrf"

    def valid(self, _):
        return False


class ExistingOIDC:
    def valid(self, cookies):
        return "fixture-session=valid" in cookies


class TurnbackUIIntegration(unittest.TestCase):
    def test_operator_registration_daily_schedule_and_pre_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, source, receiver = (root / name for name in ("state", "source", "receiver"))
            for folder in (state, source, receiver):
                folder.mkdir()
            (receiver / "generations").mkdir()
            encrypted_recovery.init_keypair(receiver / "keys", "fixture only")
            (source / "config").write_text("initial")
            turnback = web_turnback.Turnback(state)
            initial_html = turnback.render("fixture-csrf")
            self.assertIn('id="backups"', initial_html)
            self.assertIn('id="recovery"', initial_html)
            transport = LocalTransport()
            worker = Scheduler(state, source, [], backup_delivery,
                               targets=lambda: ["fixture"], transport=lambda *_: transport)
            worker.tick("2026-01-01")
            server = make_server("127.0.0.1", 0, {"operations": []},
                                 operator=ExistingAuth(), oidc=ExistingOIDC(), turnback=turnback)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def request(method="GET", fields=None, authenticated=True):
                    headers = {"Cookie": "fixture-session=valid"} if authenticated else {}
                    body = None
                    if fields:
                        headers["Content-Type"] = "application/x-www-form-urlencoded"
                        body = urlencode(fields)
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        connection.request(method, web_turnback.PATH, body, headers)
                        reply = connection.getresponse()
                        return reply.status, reply.read().decode()
                    finally:
                        connection.close()

                self.assertEqual(request(authenticated=False)[0], 401)
                self.assertIn('option value="fixture"', request()[1])
                form = {"action": "register", "csrf": "fixture-csrf", "target": "fixture",
                        "root": str(receiver), "script": str(Path(backup_delivery.__file__)),
                        "url": "https://fixture.invalid/recovery/"}
                self.assertEqual(request("POST", form, authenticated=False)[0], 401)
                self.assertEqual(request("POST", {**form, "csrf": "bad"})[0], 403)
                self.assertEqual(request("POST", {**form, "target": "not-configured"})[0], 400)
                self.assertEqual(request("POST", form)[0], 303)
                self.assertFalse((state / "registration.json").exists(), "Web UI must only queue")
                self.assertIn("Registration queued", request()[1])
                worker.tick("2026-01-01")
                self.assertIn("Last confirmed generation", request()[1])
                self.assertIn("https://fixture.invalid/recovery/", request()[1])
                self.assertNotIn("fixture only", request()[1])
                self.assertEqual(len(list((receiver / "generations").glob("*.cms"))), 1)
                worker.tick("2026-01-01")
                self.assertEqual(len(list((receiver / "generations").glob("*.cms"))), 1)
                self.assertEqual(request("POST", {"action": "disable_daily", "csrf": "fixture-csrf"})[0], 303)
                worker.tick("2026-01-02")
                self.assertEqual(len(list((receiver / "generations").glob("*.cms"))), 1)
                self.assertEqual(request("POST", {"action": "enable_daily", "csrf": "fixture-csrf"})[0], 303)
                worker.tick("2026-01-02")
                self.assertEqual(len(list((receiver / "generations").glob("*.cms"))), 2)
                # The existing update job must not switch until its explicitly
                # requested fresh backup has a confirmed independent receipt.
                (source / "config").write_text("before-update")
                queue = root / "update.request"
                repository = "fixture.invalid/commander"
                Packages(queue, ())._write({"status": "queued", "image": repository + "@sha256:" + "a" * 64})
                package = Mock()
                package.update_live.return_value = {"status": "healthy"}
                outcome = []
                process = threading.Thread(target=lambda: outcome.append(run_update_job(
                    package, queue, repository, pre_update=lambda: turnback.pre_update(10))))
                process.start()
                try:
                    deadline = time.monotonic() + 5
                    while not turnback.read()["backup"] and time.monotonic() < deadline:
                        time.sleep(.025)
                    self.assertEqual(turnback.read()["backup"]["reason"], "pre_update")
                    package.update_live.assert_not_called()
                    worker.tick("2026-01-02")
                finally:
                    process.join(12)
                self.assertEqual(outcome, [{"status": "healthy"}])
                package.update_live.assert_called_once()
                latest = json.loads((state / "last-success.json").read_text())
                restored = root / "restored"
                encrypted_recovery.restore(receiver / "generations" / latest["generation"],
                                           receiver / "keys", "fixture only", restored)
                self.assertEqual((restored / "config").read_text(), "before-update")
                self.assertEqual(len(list((receiver / "generations").glob("*.cms"))), 2)
                # A failed opted-in pre-update backup never claims success or
                # enters the existing update switch. No live system involved.
                Packages(queue, ())._write({"status": "queued", "image": repository + "@sha256:" + "b" * 64})
                package.update_live.reset_mock()
                outcome = run_update_job(package, queue, repository, pre_update=lambda: {"status": "failed"})
                self.assertEqual(outcome["phase"], "turnback_backup")
                package.update_live.assert_not_called()
            finally:
                server.shutdown()
                thread.join(5)
                server.server_close()
