"""Independent release inventory validation, including a future added file."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging"))
from agent_release_inventory import verify_release


class AgentReleaseInventoryTests(unittest.TestCase):
    def test_selected_new_version_uses_its_own_list_of_owned_files(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)

            def stage(name, data):
                file = folder / name
                file.write_bytes(data)
                return file, {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

            agent, old = stage("rootine-host-agent", b"v1.0.0")
            base = {"schema_version": 1, "platform": "linux-amd64"}
            old_manifest = {**base, "version": "v1.0.0", "files": [old]}
            paths = {"rootine-host-agent": agent}
            verify_release(old_manifest, version="v1.0.0", platform="linux-amd64",
                           owned_paths={"rootine-host-agent"}, staged_files=paths)
            agent, new = stage("rootine-host-agent", b"v2.0.0")
            helper, addition = stage("future-owned-helper", b"helper for v2.0.0")
            new_manifest = {**base, "version": "v2.0.0", "files": [new, addition]}
            paths["future-owned-helper"] = helper
            # A future installer can explicitly own and deliver the second file;
            # old manifest contents do not reject the new package.
            verify_release(new_manifest, version="v2.0.0", platform="linux-amd64",
                           owned_paths=set(paths), staged_files=paths)
            with self.assertRaises(ValueError):
                verify_release(new_manifest, version="v2.0.0", platform="linux-amd64",
                               owned_paths={"rootine-host-agent"}, staged_files=paths)
            helper.write_bytes(b"tampered same-release bytes")
            with self.assertRaisesRegex(ValueError, "checksum"):
                verify_release(new_manifest, version="v2.0.0", platform="linux-amd64",
                               owned_paths=set(paths), staged_files=paths)
