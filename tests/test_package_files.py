import base64
import hashlib
from importlib import metadata
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from homelab_commander.package_files import inventory


class Entry:
    def __init__(self, path, original):
        self.path = path
        self.hash = SimpleNamespace(mode="sha256", value=base64.urlsafe_b64encode(
            hashlib.sha256(original).digest()).decode().rstrip("="))

    def __str__(self):
        return self.path


class PackageFilesTest(unittest.TestCase):
    def test_only_own_recorded_python_files_are_considered(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            package = root / "homelab_commander"
            package.mkdir()
            (package / "main.py").write_bytes(b"current")
            (package / "other.py").write_bytes(b"modified")
            (package / "link.py").symlink_to(root / "external.py")
            (root / "external.py").write_bytes(b"external")
            entries = [Entry("homelab_commander/main.py", b"current"),
                       Entry("homelab_commander/other.py", b"original"),
                       Entry("homelab_commander/link.py", b"external"),
                       Entry("../external.py", b"external"),
                       Entry("external.py", b"external"),
                       Entry("homelab_commander/local.json", b"external")]
            package_meta = SimpleNamespace(files=entries, locate_file=lambda name: root / str(name))
            with patch("homelab_commander.package_files.metadata.distribution", return_value=package_meta):
                result = inventory()
        self.assertEqual(result["source"], "wheel-record")
        self.assertEqual({row["path"]: row["state"] for row in result["files"]}, {
            "homelab_commander/main.py": "matches", "homelab_commander/other.py": "changed",
            "homelab_commander/link.py": "unavailable",
        })

    def test_source_checkout_is_not_presented_as_an_installed_package(self):
        with patch("homelab_commander.package_files.metadata.distribution",
                   side_effect=metadata.PackageNotFoundError("homelab-commander")):
            self.assertEqual(inventory(), {"source": "not-installed", "files": []})
