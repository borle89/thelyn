import tempfile
from pathlib import Path
import unittest

import encrypted_recovery as encrypted
import rootine_recovery as recovery


class EncryptedRecoveryTest(unittest.TestCase):
    def test_roundtrip_tamper_and_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "state"
            source.mkdir()
            (source / "config").write_bytes(b"synthetic config secret")
            (source / "config").chmod(0o640)
            private = source / "web-private"
            private.mkdir(mode=0o700)
            (private / "content").write_text("private fixture")
            keys = root / "keys"
            encrypted.init_keypair(keys, "fixture only")
            destination = root / "generations"
            destination.mkdir()
            for number in range(3):
                (source / "revision").write_text(str(number))
                archive = root / f"archive-{number}"
                checksum = encrypted.seal(source, keys / "recipient.pem", archive)
                self.assertNotIn(b"synthetic config secret", archive.read_bytes())
                generation = encrypted.publish(archive, checksum, destination)
            remaining = sorted(destination.glob("*.cms"))
            self.assertEqual(len(remaining), 2)
            self.assertEqual(remaining[-1], generation)
            restored = root / "restored"
            encrypted.restore(generation, keys, "fixture only", restored)
            self.assertEqual((restored / "revision").read_text(), "2")
            self.assertEqual((restored / "config").read_bytes(), b"synthetic config secret")
            self.assertEqual((restored / "config").stat().st_mode & 0o777, 0o640)
            self.assertEqual((restored / "web-private").stat().st_mode & 0o777, 0o700)
            wrong = root / "wrong"
            with self.assertRaises(recovery.RecoveryError):
                encrypted.restore(generation, keys, "wrong passphrase", wrong)
            self.assertFalse(wrong.exists())
            tampered = root / "tampered"
            data = bytearray(generation.read_bytes())
            data[-20] ^= 0x40
            tampered.write_bytes(data)
            with self.assertRaises(recovery.RecoveryError):
                encrypted.publish(tampered, checksum, destination)
            self.assertEqual(sorted(destination.glob("*.cms")), remaining)
            with self.assertRaises(recovery.RecoveryError):
                encrypted.restore(tampered, keys, "fixture only", wrong)
            self.assertFalse(wrong.exists())


if __name__ == "__main__":
    unittest.main()
