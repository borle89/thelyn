from pathlib import Path
import json
from contextlib import closing
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import backup_delivery as delivery
import encrypted_recovery as encrypted
import rootine_recovery as recovery


class LocalTransport:
    """Real separate receiver process and streamed stdin, no SSH/network changes."""
    def __init__(self):
        self.lose_receipt = False

    def call(self, operation, root, checksum=None, archive=None):
        argv = [sys.executable, str(Path(delivery.__file__)), operation, str(root)]
        if checksum:
            argv.append(checksum)
        with open(archive, "rb") if archive else open(os.devnull, "rb") as stream:
            result = subprocess.run(argv, stdin=stream, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, check=True, timeout=30)
        if self.lose_receipt and operation == "receive":
            self.lose_receipt = False
            raise recovery.RecoveryError("delivery_not_confirmed")
        return json.loads(result.stdout)


class DailyDeliveryTest(unittest.TestCase):
    def test_native_sqlite_daily_delivery_and_lost_receipt_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            independent = root / "receiver"
            independent.mkdir()
            (independent / "generations").mkdir()
            encrypted.init_keypair(independent / "keys", "fixture only")
            source, state = root / "source", root / "sender"
            source.mkdir()
            state.mkdir()
            (source / "config").write_text("private fixture")
            conn = sqlite3.connect(source / "core.db")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA wal_autocheckpoint=0")
                conn.execute("CREATE TABLE state (value TEXT)")
                conn.execute("INSERT INTO state VALUES ('first')")
                conn.commit()
                self.assertTrue((source / "core.db-wal").exists())
                transport = LocalTransport()
                delivery.register(state, source, ["core.db"], independent, "fixture-target",
                                  str(Path(delivery.__file__)), transport)
                self.assertNotIn("PRIVATE KEY", (state / "recipient.pem").read_text())
                first = delivery.daily(state, transport, "2026-01-01")
                self.assertEqual(delivery.daily(state, transport, "2026-01-01")["status"], "already_completed")
                first_path = independent / "generations" / first["generation"]
                restored = root / "restored-1"
                encrypted.restore(first_path, independent / "keys", "fixture only", restored)
                self.assertFalse((restored / "core.db-wal").exists())
                with closing(sqlite3.connect(restored / "core.db")) as copied:
                    self.assertEqual(copied.execute("SELECT value FROM state").fetchall(), [("first",)])
                conn.execute("INSERT INTO state VALUES ('second')")
                conn.commit()
                transport.lose_receipt = True
                with self.assertRaises(recovery.RecoveryError):
                    delivery.daily(state, transport, "2026-01-02")
                self.assertTrue((state / "pending.cms").exists())
                before_retry = sorted((independent / "generations").glob("*.cms"))
                self.assertEqual(len(before_retry), 2)
                self.assertEqual(json.loads((state / "last-success.json").read_text())["day"], "2026-01-01")
                second = delivery.daily(state, transport, "2026-01-02")
                self.assertFalse((state / "pending.cms").exists())
                self.assertEqual(before_retry, sorted((independent / "generations").glob("*.cms")))
                second_path = independent / "generations" / second["generation"]
                restored = root / "restored-2"
                encrypted.restore(second_path, independent / "keys", "fixture only", restored)
                with closing(sqlite3.connect(restored / "core.db")) as copied:
                    self.assertEqual(copied.execute("SELECT value FROM state ORDER BY rowid").fetchall(),
                                     [("first",), ("second",)])
                conn.execute("INSERT INTO state VALUES ('third')")
                conn.commit()
                third = delivery.daily(state, transport, "2026-01-03")
                self.assertFalse(first_path.exists())
                self.assertTrue(second_path.exists())
                self.assertEqual(len(list((independent / "generations").glob("*.cms"))), 2)
                self.assertTrue((independent / "generations" / third["generation"]).exists())
                bad = root / "bad"
                bad.write_bytes(b"partial transfer")
                with self.assertRaises(subprocess.CalledProcessError):
                    transport.call("receive", independent, "0" * 64, bad)
                self.assertEqual(len(list((independent / "generations").glob("*.cms"))), 2)
                # A pre-update request after a failed daily receipt must create
                # a fresh snapshot, not accept the older pending generation.
                conn.execute("INSERT INTO state VALUES ('pending-daily')")
                conn.commit()
                transport.lose_receipt = True
                with self.assertRaises(recovery.RecoveryError):
                    delivery.daily(state, transport, "2026-01-04")
                conn.execute("INSERT INTO state VALUES ('before-update')")
                conn.commit()
                pre_update = delivery.daily(state, transport, "2026-01-04", force=True, request_id="fixture-update")
                same = delivery.daily(state, transport, "2026-01-04", force=True, request_id="fixture-update")
                self.assertEqual(same["generation"], pre_update["generation"])
                latest_restore = root / "restored-pre-update"
                encrypted.restore(independent / "generations" / pre_update["generation"],
                                  independent / "keys", "fixture only", latest_restore)
                with closing(sqlite3.connect(latest_restore / "core.db")) as copied:
                    self.assertEqual(copied.execute("SELECT value FROM state ORDER BY rowid DESC LIMIT 1").fetchone(),
                                     ("before-update",))
            finally:
                conn.close()
