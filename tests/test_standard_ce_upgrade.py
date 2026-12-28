"""Regression coverage for upgrading previously installed standard CE manifests."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(SOURCE / "scripts"), *sys.path]):
    spec = importlib.util.spec_from_file_location("upgrade_ce", SOURCE / "scripts/upgrade_ce.py")
    upgrade = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(upgrade)


class UpgradeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.web = self.root / "stack/web-ui/compose.yaml"
        self.web.parent.mkdir(parents=True)
        self.env = self.root / ".env"
        self.env.write_text("COMPOSE_PROJECT_NAME='fixture'\nCOMMANDER_MCP_IMAGE='old/core'\nCOMMANDER_HTTP_IMAGE='old/http'\nCUSTOM='unchanged'\n")
        self.env.chmod(0o600)
        # Match the old installer-shipped mapping. Keep extra custom settings.
        template = (SOURCE / "packaging/web-ui/compose.yaml").read_text()
        self.web.write_text("".join(line for line in template.splitlines(keepends=True)
                                    if not any(line.startswith("      "+key+":") for key in upgrade.WEB_ENV))
                            + "# retained operator customization\n")
        self.original_env = self.env.read_bytes()
        self.original_web = self.web.read_bytes()
        self.state = self.root / "web-state"
        self.state.mkdir()
        (self.state / "fixture").write_text("unchanged")

    def test_existing_103_upgrade_preserves_metadata_and_adds_push_mode(self):
        backup = upgrade.prepare_upgrade(self.root, "new/core", "new/http")
        self.assertEqual((backup/".env").read_bytes(), self.original_env)
        self.assertEqual((backup/"web-compose.yaml").read_bytes(), self.original_web)
        self.assertIn("COMMANDER_WEB_ACCESS_MODE='https'",self.env.read_text())
        self.assertIn("COMMANDER_MCP_IMAGE='new/core'", self.env.read_text())
        self.assertIn("CUSTOM='unchanged'",self.env.read_text())
        for key in upgrade.WEB_ENV:
            self.assertEqual(self.web.read_text().count("      "+key+":"),1)
        self.assertIn("# retained operator customization",self.web.read_text())
        self.assertEqual((self.state/"fixture").read_text(),"unchanged")
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        once=self.web.read_bytes()
        upgrade.prepare_upgrade(self.root,"new/core","new/http","http")
        self.assertEqual(self.web.read_bytes(),once)
        self.assertIn("COMMANDER_WEB_ACCESS_MODE='http'",self.env.read_text())
        upgrade.restore_manifests(self.root,backup)
        self.assertEqual(self.env.read_bytes(),self.original_env)
        self.assertEqual(self.web.read_bytes(),self.original_web)

    def test_resolved_configuration_failure_restores_before_any_restart(self):
        def fake(root,*args,**kwargs):
            if args[:2]==("config","--format"):
                return SimpleNamespace(stdout=json.dumps({"services":{
                    "web-ui":{"image":"wrong","environment":{}},
                    "mcp":{"image":"new/http"}}}))
            self.assertEqual(args,("config","--quiet"))
            return SimpleNamespace(stdout="")
        with patch.object(upgrade,"run"),patch.object(upgrade,"compose",side_effect=fake),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(upgrade.main([str(self.root),"--core-image","new/core","--http-image","new/http"]),1)
        self.assertEqual(self.env.read_bytes(),self.original_env)
        self.assertEqual(self.web.read_bytes(),self.original_web)

    def test_prepared_upgrade_uses_existing_compose_project(self):
        calls=[]
        env={"HOMELAB_COMMANDER_WEB_PUSH_STATE":"/var/lib/commander/web-push",
             "HOMELAB_COMMANDER_WEB_PUSH_SUBJECT":"",
             "HOMELAB_COMMANDER_WEB_ACCESS_MODE":"http"}
        def fake(root,*args,**kwargs):
            self.assertEqual(root,self.root)
            calls.append(args)
            return SimpleNamespace(stdout=json.dumps({"services":{
                "web-ui":{"image":"new/core","environment":env},
                "mcp":{"image":"new/http"}}}))
        with patch.object(upgrade,"run"),patch.object(upgrade,"compose",side_effect=fake),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(upgrade.main([str(self.root),"--core-image","new/core","--http-image","new/http","--web-mode","http"]),0)
        self.assertEqual(calls, [("config","--quiet"),("config","--format","json"),("up","-d","--no-build","--pull","never")])
        self.assertIn("COMPOSE_PROJECT_NAME='fixture'",self.env.read_text())

