import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import rootine_recovery as recovery

CLI = Path(__file__).with_name("rootine_recovery.py")


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.bundle = self.root / "bundle"
        self.dest = self.root / "destination"
        (self.source / "empty").mkdir(parents=True)
        (self.source / "settings").write_bytes(b"fixture\x00")
        (self.source / "empty" / "nested").mkdir()

    def cli(self, op, *args, error=None):
        p = subprocess.run([sys.executable, CLI, op, *args], capture_output=True, text=True)
        self.assertEqual(p.stderr, "")
        result = json.loads(p.stdout)
        if error is None:
            self.assertEqual(p.returncode, 0, p.stdout)
            self.assertEqual(result["status"], "ok")
        else:
            self.assertEqual(p.returncode, 1)
            self.assertEqual(result, {"status": "error", "reason": error})
        return result

    def bundle_ok(self):
        return self.cli("create", self.source, self.bundle)

    def test_roundtrip(self):
        self.assertEqual(self.bundle_ok()["entries"], 3)
        self.assertEqual(self.cli("verify", self.bundle)["entries"], 3)
        self.cli("restore", self.bundle, self.dest)
        self.assertEqual((self.dest / "settings").read_bytes(), b"fixture\x00")
        self.assertTrue((self.dest / "empty" / "nested").is_dir())
        self.assertEqual((self.dest.stat().st_mode & 0o777), 0o700)

    def test_bundle_and_restore_do_not_overwrite(self):
        self.bundle_ok()
        self.cli("create", self.source, self.bundle, error="destination_exists")
        self.dest.mkdir()
        (self.dest / "keep").touch()
        self.cli("restore", self.bundle, self.dest, error="destination_exists")
        self.assertTrue((self.dest / "keep").is_file())

    def test_missing_extra_and_changed_payload(self):
        self.bundle_ok()
        file = self.bundle / "data/settings"
        file.write_bytes(b"wrong")
        self.cli("verify", self.bundle, error="payload_mismatch")
        self.cli("restore", self.bundle, self.dest, error="payload_mismatch")
        self.assertFalse(self.dest.exists())
        file.unlink()
        self.cli("verify", self.bundle, error="payload_mismatch")
        file.write_bytes(b"fixture\x00")
        (self.bundle / "data/extra").touch()
        self.cli("verify", self.bundle, error="payload_mismatch")

    def test_unsupported_version_and_unsafe_names(self):
        self.bundle_ok()
        manifest = self.bundle / "manifest.json"
        original = json.loads(manifest.read_text())
        manifest.write_text(json.dumps(original | {"version": 2}))
        self.cli("verify", self.bundle, error="unsupported_version")
        for value in ("/abs", "../escape", "./dot", "a//b", "a\\b"):
            with self.subTest(value=value):
                manifest.write_text(json.dumps(original | {"entries": {value: {"type": "directory"}}}))
                self.cli("restore", self.bundle, self.dest, error="invalid_manifest")
                self.assertFalse(self.dest.exists())

    def test_links_and_fifos_do_not_escape(self):
        (self.source / "link").symlink_to(self.root, target_is_directory=True)
        self.cli("create", self.source, self.bundle, error="unsupported_entry")
        self.assertFalse(self.bundle.exists())
        (self.source / "link").unlink()
        import os
        os.mkfifo(self.source / "pipe")
        self.cli("create", self.source, self.bundle, error="unsupported_entry")
        (self.source / "pipe").unlink()
        self.bundle_ok()
        (self.bundle / "data/link").symlink_to(self.root, target_is_directory=True)
        self.cli("restore", self.bundle, self.dest, error="unsupported_entry")
        self.assertFalse(self.dest.exists())

    def test_overlap_duplicate_and_extra_bundle_member(self):
        self.cli("create", self.source, self.source / "nested", error="destination_overlaps_source")
        self.bundle_ok()
        self.cli("restore", self.bundle, self.bundle / "nested", error="destination_overlaps_source")
        manifest = self.bundle / "manifest.json"
        manifest.write_text('{"version":1,"entries":{"a":{},"a":{}}}')
        self.cli("verify", self.bundle, error="duplicate_manifest_key")
        (self.bundle / "extra").touch()
        self.cli("verify", self.bundle, error="invalid_bundle_layout")

    def test_interrupted_output_is_not_promoted(self):
        with patch.object(recovery, "_fingerprint", side_effect=OSError("test I/O failure")):
            with self.assertRaises(OSError):
                recovery.create(self.source, self.bundle)
        self.assertFalse(self.bundle.exists())
        self.assertEqual(list(self.root.glob(".rootine-recovery-*")), [])

    def test_concurrent_empty_destination_is_not_replaced(self):
        stage = self.root / "stage"
        stage.mkdir()
        (stage / "marker").touch()
        self.dest.mkdir()
        with self.assertRaisesRegex(recovery.RecoveryError, "destination_exists"):
            recovery._rename_no_replace(stage, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertTrue((stage / "marker").exists())


if __name__ == "__main__":
    unittest.main()
