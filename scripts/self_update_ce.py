#!/usr/bin/env python3
"""Independent standard-CE adapter for the existing Thelyn self-update queue."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from install_ce import compose, run, verify_services, UID, GID
from upgrade_ce import prepare_upgrade, restore_manifests, verify_config

SOURCE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(SOURCE/"src"))
from homelab_commander import release_channels, public_update
from homelab_commander.package_cli import run_update_job, PackageError

WORKER="update-worker"
MODULES=("__init__.py","package_cli.py","webhook_self_update.py","public_update.py","release_channels.py","release_check.py","agent_release_naming.py")


def names(root):
    key=hashlib.sha256(str(root).encode()).hexdigest()[:16]
    base="thelyn-ce-update-"+key
    return base+".path",base+".service"


def public_images(core,http):
    repository=release_channels.PUBLIC_REGISTRY_REPOSITORY
    if not repository or not core.startswith(repository+":v") or not http==core+"-https":
        return False
    return public_update.version_key(core.rsplit(":",1)[1]) is not None


def register_ownership(root,source):
    """Keep the existing independent uninstall worker's ownership up to date."""
    manifest=root/"uninstall-ownership.json"
    if not manifest.is_file():
        raise ValueError("Standard deployment ownership manifest unavailable")
    value=json.loads(manifest.read_text())
    path=str(root/WORKER)
    if not any(item.get("path")==path for item in value["files"]):
        value["files"].append({"root":str(root),"path":path,"kind":"configuration"})
        manifest.write_text(json.dumps(value,indent=2)+"\n")
    state=root.with_name(root.name+"-uninstall")
    if state.is_dir():
        uninstall=source/"src/homelab_commander/full_uninstall.py"
        run([sys.executable,uninstall,"refresh","--state",state,"--manifest",manifest])
        worker=state/"worker.py"
        if worker.is_file():
            shutil.copyfile(uninstall,worker)


def provision(root, *, source=SOURCE, automatic=True):
    """Attach the dedicated host-owned queue to the standard deployment; no Docker socket."""
    root=Path(root).resolve()
    if not root.is_dir() or any(c.isspace() or c in "%$" for c in str(root)):
        raise ValueError("Invalid standard update installation path")
    register_ownership(root,source)
    directory=root/WORKER
    directory.mkdir(mode=0o755,exist_ok=True)
    queue=directory/"queue"
    queue.mkdir(mode=0o700,exist_ok=True)
    os.chown(queue,UID,GID)
    scripts=directory/"scripts"; scripts.mkdir(exist_ok=True)
    for name in ("install_ce.py","upgrade_ce.py","self_update_ce.py"):
        shutil.copyfile(source/"scripts"/name,scripts/name)
    pkg=directory/"src/homelab_commander"; pkg.mkdir(parents=True,exist_ok=True)
    for name in MODULES:
        shutil.copyfile(source/"src/homelab_commander"/name,pkg/name)
    overlay=root/"stack/compose.self-update.yaml"
    overlay.write_text('''services:
  mcp:
    environment:
      HOMELAB_COMMANDER_SELF_UPDATE_MODE: standard-ce
      HOMELAB_COMMANDER_SELF_UPDATE_QUEUE: /update-queue/update.request
      HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY: '''+release_channels.PUBLIC_REGISTRY_REPOSITORY+'''
    volumes:
      - type: bind
        source: '''+json.dumps(str(queue))+'''
        target: /update-queue
        bind:
          create_host_path: false
''')
    env=root/".env"
    value=env.read_text()
    if "stack/compose.self-update.yaml" not in value:
        value,n=re.subn(r"(?m)^(COMPOSE_FILE='[^']*)'$",r"\1:stack/compose.self-update.yaml'",value)
        if n!=1:
            raise ValueError("Unexpected CE Compose environment")
        env.write_text(value)
    if automatic:
        path,service=names(root)
        units=Path("/etc/systemd/system")
        (units/path).write_text("[Unit]\nDescription=Thelyn public CE update request\n[Path]\nPathExists="+str(queue/"update.request")+"\nUnit="+service+"\n[Install]\nWantedBy=multi-user.target\n")
        (units/service).write_text("[Unit]\nDescription=Thelyn standard CE update worker\n[Service]\nType=oneshot\nExecStart=/usr/bin/python3 "+str(scripts/"self_update_ce.py")+" run "+str(root)+"\nTimeoutStartSec=0\n")
        run(["systemctl","daemon-reload"])
        run(["systemctl","enable","--now",path])


class StandardPackages:
    def __init__(self,root):
        self.root=root
        self.queue=root/WORKER/"queue/update.request"
    def status(self):
        cid=compose(self.root,"ps","-q","mcp",capture=True).stdout.strip()
        image=run(["docker","inspect","--format","{{.Image}}",cid],capture=True).stdout.strip()
        return {"mcp":{"current_id":image}}

    def update_live(self,image):
        root=self.root
        job=json.loads(self.queue.with_suffix(".running").read_text())
        version=job.get("version")
        channel=job.get("channel")
        if channel not in release_channels.CHANNELS or public_update.version_key(version) is None:
            raise PackageError("Selected public version unavailable")
        release=public_update.evidence(version,expected_channel=channel)
        registry=release_channels.PUBLIC_REGISTRY_REPOSITORY
        if image!=registry+"@"+release["http"]["digest"]:
            raise PackageError("Public release queue digest mismatch")
        # Verify the currently installed tag is an earlier public release. The
        # owner-controlled Compose file, not browser input, defines this scope.
        cfg=json.loads(compose(root,"config","--format","json",capture=True).stdout)
        services=cfg["services"]
        old_core,old_http=services["web-ui"]["image"],services["mcp"]["image"]
        if not public_images(old_core,old_http) or public_update.version_key(old_core.rsplit(":",1)[1])>=public_update.version_key(version):
            raise PackageError("No newer public standard CE release")
        # Retain exact old tags/images, pull the verified two-component evidence.
        old_ids={}
        for name,tag in (("web-ui",old_core),("mcp",old_http)):
            cid=compose(root,"ps","-q",name,capture=True).stdout.strip()
            old_id=run(["docker","inspect","--format","{{.Image}}",cid],capture=True).stdout.strip()
            if not public_update.DIGEST.fullmatch(old_id):
                raise PackageError("Current deployment image unavailable")
            old_ids[tag]=old_id
        for item in release.values():
            pinned=registry+"@"+item["digest"]
            run(["docker","pull",pinned],capture=True)
            actual=run(["docker","image","inspect","--format","{{.Id}}",pinned],capture=True).stdout.strip()
            if actual!=item["config_id"]:
                raise PackageError("Pulled release image differs from signed evidence")
            run(["docker","tag",pinned,item["tag"]],capture=True)
        core,http=release["core"]["tag"],release["http"]["tag"]
        env=services["web-ui"]["environment"]
        web=services["web-ui"]["ports"][0]
        mcp=services["mcp"]["ports"][0]
        if web.get("host_ip")!=mcp.get("host_ip"):
            raise PackageError("Unexpected standard CE ports")
        def verify(expected):
            verify_services(root,int(web["published"]),int(mcp["published"]),address=web["host_ip"],web_mode=env["HOMELAB_COMMANDER_WEB_ACCESS_MODE"])
            for name,wanted in expected.items():
                cid=compose(root,"ps","-q",name,capture=True).stdout.strip()
                actual=run(["docker","inspect","--format","{{.Image}}",cid],capture=True).stdout.strip()
                if actual!=wanted:
                    raise PackageError("Running CE image not confirmed")
        backup=prepare_upgrade(root,core,http)
        try:
            verify_config(root,core,http)
            compose(root,"up","-d","--no-build","--pull","never",capture=True)
            verify({"web-ui":release["core"]["config_id"],"mcp":release["http"]["config_id"]})
        except (OSError,ValueError,RuntimeError,PackageError,subprocess.SubprocessError):
            try:
                restore_manifests(root,backup)
                for tag,ident in old_ids.items():
                    run(["docker","tag",ident,tag],capture=True)
                compose(root,"up","-d","--no-build","--pull","never",capture=True)
                verify({"web-ui":old_ids[old_core],"mcp":old_ids[old_http]})
            except (OSError,ValueError,RuntimeError,PackageError,subprocess.SubprocessError):
                return {"status":"rollback_failed"}
            return {"status":"rolled_back"}
        companions={}
        for name in ("webhook-out","history"):
            try:
                cid=compose(root,"ps","-q",name,capture=True).stdout.strip()
                actual=run(["docker","inspect","--format","{{.Image}} {{.State.Running}}",cid],capture=True).stdout.strip()
                companions[name]={"status":"updated" if actual==release["core"]["config_id"]+" true" else "unconfirmed"}
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
                companions[name]={"status":"unconfirmed","reason":"running_image_unconfirmed"}
        return {"status":"healthy","image_id":release["http"]["config_id"],"companions":companions}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("enable","run"))
    parser.add_argument("installation",type=Path)
    parser.add_argument("--manual",action="store_true")
    args=parser.parse_args()
    root=args.installation.resolve()
    if os.geteuid()!=0 or not release_channels.PUBLIC_REGISTRY_REPOSITORY:
        raise SystemExit("Use the existing public CE deployment owner and distribution source.")
    if args.command=="enable":
        cfg=json.loads(compose(root,"config","--format","json",capture=True).stdout)
        if not public_images(cfg["services"]["web-ui"]["image"],cfg["services"]["mcp"]["image"]):
            raise SystemExit("Standard public CE image pair required.")
        provision(root,automatic=not args.manual)
        compose(root,"up","-d","--no-build","--pull","never")
    else:
        adapter=StandardPackages(root)
        # Existing queue/receipt and rollback status contract.
        outcome=run_update_job(adapter,adapter.queue,release_channels.PUBLIC_REGISTRY_REPOSITORY,queue_owner=(UID,GID))
        print(json.dumps(outcome,sort_keys=True))


if __name__=="__main__":
    main()
