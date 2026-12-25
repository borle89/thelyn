"""CE target profile defaults are safe across startup and an update."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from homelab_commander.external_mcp import configured_external_mcp
from homelab_commander.rest_provider import configured_rest_providers
from homelab_commander.web_target_headers import TargetHeaderEditor, seed_api_profiles


class ApiProfilesTest(unittest.TestCase):
    def test_fresh_bootstrap_defaults_and_non_overwrite(self):
        with TemporaryDirectory() as work:
            state = Path(work) / "new-state"
            env = {"HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR": str(state)}
            self.assertEqual(TargetHeaderEditor(env).links(), [])
            self.assertEqual(configured_rest_providers(env), {})
            self.assertIsNone(configured_external_mcp(env))
            self.assertEqual(state.stat().st_mode & 0o777, 0o700)
            path = Path(env["HOMELAB_COMMANDER_REST_CONFIG"])
            old = b'{ "example": {"url":"https://example.invalid","resources":{"health":{"path":"/health","method":"GET"}}}}'
            path.write_bytes(old)
            self.assertEqual(TargetHeaderEditor(env).links(), [("rest", "example")])
            self.assertEqual(path.read_bytes(), old)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_shared_profiles_and_explicit_override(self):
        with TemporaryDirectory() as work:
            shared = Path(work) / "profiles"
            env = {"HOMELAB_COMMANDER_TARGET_PROFILES_DIR": str(shared),
                   "HOMELAB_COMMANDER_REST_CONFIG": ""}
            self.assertEqual(TargetHeaderEditor(env).links(), [])
            self.assertEqual(env["HOMELAB_COMMANDER_REST_CONFIG"], "")
            self.assertFalse((shared / "rest.json").exists())
            self.assertEqual(json.loads((shared / "mcp.json").read_text()), {})

    def test_initializer_and_core_consume_the_same_profiles_without_overwrite(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            seed_api_profiles({"HOMELAB_COMMANDER_TARGET_PROFILES_DIR": work})
            web_env = {"HOMELAB_COMMANDER_TARGET_PROFILES_DIR": work}
            editor = TargetHeaderEditor(web_env)
            self.assertEqual(editor.links(), [])
            core_env = {"HOMELAB_COMMANDER_REST_CONFIG": str(folder / "rest.json"),
                        "HOMELAB_COMMANDER_EXTERNAL_MCP_CONFIG": str(folder / "mcp.json")}
            editor.save({"intent": ["create"], "kind": ["rest"], "target": ["fixture"],
                         "url": ["https://example.invalid"], "auth": ["none"],
                         "credential_ref": [""], "resources": ['{"health":{"method":"GET","path":"/health"}}']})
            self.assertIn("fixture", configured_rest_providers(core_env))
            before = (folder / "rest.json").read_bytes()
            seed_api_profiles({"HOMELAB_COMMANDER_TARGET_PROFILES_DIR": work})
            self.assertEqual((folder / "rest.json").read_bytes(), before)
            self.assertEqual(TargetHeaderEditor(web_env).links(), [("rest", "fixture")])
