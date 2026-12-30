"""Standard CE adapter uses the existing queue and two-component rollback."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, call
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import self_update_ce as worker
from homelab_commander import release_channels

REPO="ghcr.io/example/thelyn"
OLD_CORE=REPO+":v1.1.1-rc.1"
OLD_HTTP=OLD_CORE+"-https"
NEW_CORE=REPO+":v1.1.1-rc.2"
NEW_HTTP=NEW_CORE+"-https"
IDS={OLD_CORE:"sha256:"+"1"*64,OLD_HTTP:"sha256:"+"2"*64,NEW_CORE:"sha256:"+"3"*64,NEW_HTTP:"sha256:"+"4"*64}
DIGESTS={"core":"sha256:"+"a"*64,"http":"sha256:"+"b"*64}
RELEASE={name:{"tag":tag,"digest":DIGESTS[name],"config_id":IDS[tag]} for name,tag in (("core",NEW_CORE),("http",NEW_HTTP))}


class StandardUpdate(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.registry=patch.object(release_channels,"PUBLIC_REGISTRY_REPOSITORY",REPO);self.registry.start();self.addCleanup(self.registry.stop)
        self.adapter=worker.StandardPackages(self.root)
        self.adapter.queue.parent.mkdir(parents=True)
        self.adapter.queue.with_suffix(".running").write_text(json.dumps({"channel":"beta","version":"v1.1.1-rc.2"}))
        self.current={"web-ui":OLD_CORE,"mcp":OLD_HTTP,"history":OLD_CORE,"webhook-out":OLD_CORE}
        self.config={"services":{
            "web-ui":{"image":OLD_CORE,"environment":{"HOMELAB_COMMANDER_WEB_ACCESS_MODE":"http"},"ports":[{"host_ip":"127.0.0.1","published":"19844"}]},
            "mcp":{"image":OLD_HTTP,"ports":[{"host_ip":"127.0.0.1","published":"19845"}]}}}

    def compose(self,root,*args,**kwargs):
        if args[0]=="config":return SimpleNamespace(stdout=json.dumps(self.config))
        if args[0]=="ps":return SimpleNamespace(stdout=args[-1])
        return SimpleNamespace(stdout="")

    def fake_run(self,args,**kwargs):
        if args[:3]==["docker","image","inspect"]:
            digest=args[-1].split("@")[-1]
            return SimpleNamespace(stdout=IDS[NEW_CORE if digest==DIGESTS["core"] else NEW_HTTP])
        if args[:2]==["docker","inspect"]:
            out=IDS[self.current[args[-1]]]
            if ".State.Running" in args[3]:
                out+=" true"
            return SimpleNamespace(stdout=out)
        return SimpleNamespace(stdout="")

    def stage(self,*args,**kwargs):
        self.current={name:NEW_HTTP if name=="mcp" else NEW_CORE for name in self.current}
        return self.root/"backup"

    def restore(self,*args):
        self.current={name:OLD_HTTP if name=="mcp" else OLD_CORE for name in self.current}

    def exercise(self,health,expect):
        with patch.object(worker.public_update,"evidence",return_value=RELEASE),patch.object(worker,"compose",side_effect=self.compose),patch.object(worker,"run",side_effect=self.fake_run) as docker,patch.object(worker,"prepare_upgrade",side_effect=self.stage),patch.object(worker,"restore_manifests",side_effect=self.restore) as restore,patch.object(worker,"verify_config"),patch.object(worker,"verify_services",side_effect=health):
            result=self.adapter.update_live(REPO+"@"+DIGESTS["http"])
            self.assertEqual(result["status"],expect)
            self.assertIn(call(["docker","pull",REPO+"@"+DIGESTS["core"]],capture=True),docker.call_args_list)
            self.assertIn(call(["docker","pull",REPO+"@"+DIGESTS["http"]],capture=True),docker.call_args_list)
            if expect=="healthy":
                restore.assert_not_called()
                self.assertEqual(result["companions"]["history"]["status"],"updated")
            else:
                restore.assert_called_once()
                self.assertEqual(self.current["mcp"],OLD_HTTP)
                self.assertEqual(self.current["web-ui"],OLD_CORE)

    def test_exact_two_image_success(self):
        self.exercise([None],"healthy")

    def test_actual_upgrade_failure_restores_old_pair(self):
        self.exercise([RuntimeError("test readiness failure"),None],"rolled_back")

    def test_registers_worker_with_existing_owner_manifest(self):
        # Use a unique nested installation path so the test cannot find an external owner worker.
        root=self.root/"installation";root.mkdir()
        path=root/"uninstall-ownership.json";path.write_text(json.dumps({"files":[]}))
        worker.register_ownership(root,Path("/unused"))
        self.assertEqual(json.loads(path.read_text())["files"],[{"root":str(root),"path":str(root/"update-worker"),"kind":"configuration"}])
        worker.register_ownership(root,Path("/unused"))
        self.assertEqual(len(json.loads(path.read_text())["files"]),1)
