"""Isolated fresh full-stack packaging acceptance for the shared History worker.

Run only against local fixture images (no pulls). TEST_HISTORY_SOURCE=1 mounts
this exact source tree into those fixture runtimes; omit it to test built images.
No live containers, host ports or configuration are reused.
"""
from pathlib import Path
from http.client import HTTPConnection
from urllib.parse import urlencode
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packaging"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(port, path, *, method="GET", headers=None, body=None):
    con = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        con.request(method, path, body=body, headers=headers or {})
        response = con.getresponse()
        return response.status, {k.lower():v for k,v in response.getheaders()}, response.read().decode()
    finally:
        con.close()


def wait_until(check, *, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (OSError, ValueError):
            pass
        time.sleep(.25)
    raise RuntimeError("isolated Compose startup or History collection timed out")


def main():
    mcp_image=os.environ.get("TEST_COMMANDER_MCP_IMAGE")
    http_image=os.environ.get("TEST_COMMANDER_HTTP_IMAGE")
    if not mcp_image or not http_image:
        raise SystemExit("Set the two existing local fixture image references")
    project="thelyn-history-"+uuid.uuid4().hex[:12]
    folder=Path(tempfile.mkdtemp(prefix=project+"-"))
    folder.chmod(0o755)
    env={k:v for k,v in os.environ.items()
         if not k.startswith(("COMMANDER_","HOMELAB_COMMANDER_","DOCKER_HOST","DOCKER_CONTEXT"))}
    def compose(*args, check=True, timeout=120):
        p=subprocess.run(["docker","--context","default","compose","-p",project,*files,*args],
                         cwd=ROOT,env=env,capture_output=True,text=True,timeout=timeout)
        if check and p.returncode:
            # Do not print raw credentials or container HTTP bodies.
            raise RuntimeError("isolated Compose command failed: "+args[0])
        return p
    def own(path, mode):
        os.chown(path,10001,10001)
        path.chmod(mode)
    def create_file(path, value):
        path.write_text(value)
        own(path,0o600)
    config, state, profiles=folder/"config",folder/"web-state",folder/"profiles"
    for path in (config,state,profiles):
        path.mkdir()
        own(path,0o700)
    create_file(config/"credentials.json","{}")
    create_file(profiles/"rest.json","{}")
    create_file(profiles/"mcp.json","{}")
    create_file(folder/"operator-key","test-only-history-mcp-key")
    create_file(folder/"web.env","HOMELAB_COMMANDER_AUDIT_STDERR=1\nHOMELAB_COMMANDER_PROXMOX_CONFIG=\n")
    mcp_port,web_port=free_port(),free_port()
    while mcp_port==web_port:
        web_port=free_port()
    env.update(COMMANDER_MCP_IMAGE=mcp_image,COMMANDER_HTTP_IMAGE=http_image,
               COMMANDER_CONFIG_DIR=str(config),COMMANDER_PROXMOX_CONFIG="",
               COMMANDER_HTTP_AUTHORITY=f"127.0.0.1:{mcp_port}",
               COMMANDER_HTTP_CREDENTIAL_FILE=str(folder/"operator-key"),
               COMMANDER_HTTP_PUBLISH_IP="127.0.0.1",COMMANDER_HTTP_PUBLISH_PORT=str(mcp_port),
               COMMANDER_WEB_UI_CONFIG_DIR=str(config),COMMANDER_WEB_UI_ENV_FILE=str(folder/"web.env"),
               COMMANDER_WEB_UI_STATE_DIR=str(state),COMMANDER_WEB_UI_TARGET_PROFILES_DIR=str(profiles),
               COMMANDER_WEB_UI_PUBLISH_PORT=str(web_port),
               COMMANDER_MCP_LOCAL_URL=f"http://127.0.0.1:{mcp_port}/mcp",
               COMMANDER_HISTORY_INTERVAL_SECONDS=".25")
    files=[]
    for p in (PACKAGE/"compose.mcp.yaml",PACKAGE/"https/compose.yaml",
              PACKAGE/"web-ui/compose.yaml",PACKAGE/"web-ui/compose.bootstrap.yaml",
              PACKAGE/"compose.history.yaml"):
        files.extend(("-f",str(p)))
    # Optional test-only source override. The shipped Compose definitions
    # (shared state, service environment, entrypoint and volume) remain used.
    override={"services":{name:{"pull_policy":"never"} for name in ("mcp","web-ui","history")}}
    if os.environ.get("TEST_HISTORY_SOURCE")=="1":
        for name in override["services"]:
            override["services"][name].update(environment={"PYTHONPATH":"/candidate-src"},
                 volumes=[f"{ROOT/'src'}:/candidate-src:ro"])
        override["services"]["mcp"]["volumes"].append(
            f"{PACKAGE/'https/start.py'}:/usr/local/lib/commander-http.py:ro")
    override_file=folder/"fixture.override.json"
    override_file.write_text(json.dumps(override))
    files.extend(("-f",str(override_file)))
    cleanup_ok=False
    try:
        rendered=json.loads(compose("config","--format","json").stdout)
        services=rendered["services"]
        assert set(services)=={"mcp","web-ui","history","webhook-out"}
        db={services[n]["environment"]["HOMELAB_COMMANDER_HISTORY_DB"] for n in ("mcp","web-ui","history")}
        assert db=={"/var/lib/commander/history.sqlite"}
        assert services["mcp"]["environment"]["HOMELAB_COMMANDER_AUDIT_FILE"]=="/var/lib/commander/audit.jsonl"
        for name in ("web-ui","history"):
            assert services[name]["environment"]["HOMELAB_COMMANDER_WEB_AUDIT_FILE"]=="/var/lib/commander/audit.jsonl"
        for name in services:
            assert any(v["source"]=="commander-state" and v["target"]=="/var/lib/commander"
                       for v in services[name]["volumes"])
        assert not services["history"].get("ports")
        assert services["history"]["environment"]["HOMELAB_COMMANDER_AUDIT_FILE"]==""
        print("combined Compose: one shared state, audit and History DB; no collector port",flush=True)
        # Rendering an existing custom path before the overlay must not change
        # the established MCP audit writer or create a second DB default.
        custom=folder/"existing-core.json"
        existing_audit="/var/lib/commander/already-existing-audit.jsonl"
        existing_db="/var/lib/commander/already-existing-history.sqlite"
        custom.write_text(json.dumps({"services":{"mcp":{"environment":{
            "HOMELAB_COMMANDER_AUDIT_FILE":existing_audit}}}}))
        insertion=files.index(str(PACKAGE/"compose.history.yaml"))-1
        files[insertion:insertion]=["-f",str(custom)]
        env["COMMANDER_HISTORY_AUDIT_FILE"]=existing_audit
        env["COMMANDER_HISTORY_DB"]=existing_db
        existing=json.loads(compose("config","--format","json").stdout)["services"]
        assert existing["mcp"]["environment"]["HOMELAB_COMMANDER_AUDIT_FILE"]==existing_audit
        assert {existing[n]["environment"]["HOMELAB_COMMANDER_HISTORY_DB"] for n in ("mcp","web-ui","history")}=={existing_db}
        for name in ("web-ui","history"):
            assert existing[name]["environment"]["HOMELAB_COMMANDER_WEB_AUDIT_FILE"]==existing_audit
        del files[insertion:insertion+2]
        del env["COMMANDER_HISTORY_AUDIT_FILE"],env["COMMANDER_HISTORY_DB"]
        print("existing audit sink preserved and explicit History path shared by all services",flush=True)

        setup=compose("run","--rm","--no-deps","--entrypoint","python","web-ui","-c",
              "import os; from homelab_commander.web_bootstrap import WebBootstrap; "
              "print(WebBootstrap(os.environ['HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR']).initialize())")
        start_password=setup.stdout.strip().splitlines()[-1]
        assert start_password and start_password!="None"
        compose("up","-d","--no-build","--pull","never","mcp","web-ui","history")
        wait_until(lambda: request(web_port,"/health")[0]==200 and request(mcp_port,"/mcp")[0]==401)
        status,_,page=request(web_port,"/setup")
        assert status==200
        csrf=re.search(r'name="csrf" value="([^"]+)"',page).group(1)
        fields={"csrf":csrf,"username":"FixtureAdmin","start":start_password,
                "new":"test-only-browser-password","repeat":"test-only-browser-password"}
        status,headers,_=request(web_port,"/setup",method="POST",
              headers={"Content-Type":"application/x-www-form-urlencoded"},body=urlencode(fields))
        assert status==303
        auth={"Cookie":headers["set-cookie"].partition(";")[0]}
        status,_,page=request(web_port,"/operator/ai-clients/command-line",headers=auth)
        assert status==200
        assert f"http://127.0.0.1:{mcp_port}/mcp" in page
        csrf=re.search(r'name="csrf" value="([^"]+)"',page).group(1)
        status,headers,page=request(web_port,"/operator/ai-clients",method="POST",
             headers={**auth,"Content-Type":"application/x-www-form-urlencoded"},
             body=urlencode({"csrf":csrf,"command":"create-token","label":"Compose Client"}))
        assert status==200 and headers.get("cache-control")=="no-store"
        match=re.search(r"thelyn_([0-9a-f]{32})\.[A-Za-z0-9_-]{43}",page)
        token,cid=match.group(),match.group(1)
        actor="ai:"+cid
        rpc_headers={"Authorization":"Bearer "+token,
                     "Content-Type":"application/json","Accept":"application/json, text/event-stream",
                     "MCP-Protocol-Version":"2025-06-18"}
        def rpc(method,params=None):
            data={"jsonrpc":"2.0","id":9,"method":method}
            if params is not None:
                data["params"]=params
            status,headers,raw=request(mcp_port,"/mcp",method="POST",headers=rpc_headers,body=json.dumps(data))
            assert status==200
            if "text/event-stream" in headers.get("content-type",""):
                return json.loads(next(v[6:] for v in raw.splitlines() if v.startswith("data: ")))
            return json.loads(raw)
        assert "result" in rpc("initialize",{"protocolVersion":"2025-06-18","capabilities":{},
                                              "clientInfo":{"name":"fixture","version":"1"}})
        tools=rpc("tools/list")["result"]["tools"]
        assert len(tools)==6
        read=rpc("tools/call",{"name":"operation_query","arguments":{
            "operation":"core.commander_info","parameters":{}}})["result"]
        assert not read.get("isError")
        print("fresh operator setup and named MCP HTTP core read passed",flush=True)
        query="/operator/history?"+urlencode({"actor":"Compose Client"})
        def collected():
            status,_,page=request(web_port,query,headers=auth)
            return status==200 and "Compose Client" in page and actor in page and "commander_info" in page
        wait_until(collected)
        def row_count():
            p=compose("exec","-T","history","python","-c",
                "import os,sqlite3,sys; db=sqlite3.connect(os.environ['HOMELAB_COMMANDER_HISTORY_DB']);"
                "print(db.execute('SELECT count(*) FROM event WHERE actor=? AND outcome=?',"
                "(sys.argv[1],'ok')).fetchone()[0])",actor)
            return int(p.stdout.strip())
        count=row_count()
        assert count>=1
        compose("restart","history")
        wait_until(collected)
        time.sleep(.75)
        assert row_count()==count
        print("named audit reached persistent History through shared Compose worker; restart dedup verified",flush=True)
    finally:
        p=compose("down","-v","--remove-orphans","--timeout","5",check=False)
        cleanup_ok=p.returncode==0
        if cleanup_ok:
            shutil.rmtree(folder)
            print("isolated project and state removed",flush=True)
        else:
            print("isolated project cleanup failed: "+project,flush=True)
    if not cleanup_ok:
        raise RuntimeError("isolated project cleanup failed")


if __name__=="__main__":
    main()
