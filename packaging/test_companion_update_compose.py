"""Isolated exact-image companion recreation acceptance; no Core switch is performed."""
import argparse
import json, os, subprocess, tempfile
from pathlib import Path
from uuid import uuid4
from homelab_commander.package_cli import Packages

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument("--old-image",required=True)
parser.add_argument("--new-image",required=True)
args=parser.parse_args()
old,new=[subprocess.check_output(["docker","image","inspect","--format","{{.Id}}",name],text=True).strip()
         for name in (args.old_image,args.new_image)]
assert old!=new
with tempfile.TemporaryDirectory(prefix="thelyn-companion-fixture-") as work:
    root=Path(work)
    project="thelyn-companion-fixture-"+uuid4().hex[:12]
    manifest=root/"compose.json"
    services={name:{"image":"${COMMANDER_MCP_IMAGE}", "entrypoint":["python3","-c","import time;time.sleep(300)"],
                    "network_mode":"none"}
              for name in ("mcp","web-ui","webhook-out","history")}
    manifest.write_text(json.dumps({"name":project,"services":services}))
    env={**os.environ,"COMMANDER_MCP_IMAGE":old}
    compose=["docker","compose","-f",str(manifest)]
    def cmd(*args,environment=env):
        return subprocess.check_output(compose+list(args),env=environment,text=True,stderr=subprocess.DEVNULL,timeout=40).strip()
    owned=False
    def state(name,env):
        cid=cmd("ps","-q",name,environment=env)
        image=subprocess.check_output(["docker","inspect","-f","{{.Image}} {{.State.Running}}",cid],text=True).strip()
        return cid,image
    try:
        assert not cmd("ps","-aq")
        owned=True
        cmd("up","-d","--no-deps","--pull","never")
        previous={name:state(name,env) for name in services}
        assert all(image==old+" true" for cid,image in previous.values())
        pkg=Packages(root/"selection.json",manifest)
        pkg._write({"mcp":{"current":"registry.invalid/commander@"+new,"current_id":new,"previous":"registry.invalid/commander@"+old,"previous_id":old}})
        result=pkg._update_companions(new)
        updated_env={**env,"COMMANDER_MCP_IMAGE":new}
        current={name:state(name,updated_env) for name in services}
        assert result=={name:{"status":"updated","image_id":new} for name in ("webhook-out","history")},result
        assert all(current[name][1]==new+" true" and current[name][0]!=previous[name][0] for name in ("webhook-out","history"))
        assert all(current[name]==previous[name] for name in ("mcp","web-ui"))
        print("PASS actual isolated Compose immutable image ID: exactly webhook-out/history recreated and running new image; mcp/web-ui container IDs and images unchanged",flush=True)
    finally:
        if owned:
            cmd("down","-v")
