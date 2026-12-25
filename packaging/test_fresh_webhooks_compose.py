#!/usr/bin/env python3
"""Isolated fresh standard CE webhook UI and delivery acceptance.

Uses the actual base Compose files, one worker and independent local HTTP
receiver. No host ports, production volumes, or credentials. --mounted-source
is an explicit development fixture; without it the supplied images are tested.
"""
import argparse
import json
from html import unescape
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from uuid import uuid4
from urllib.parse import urlencode

RECEIVER = """from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
class Handler(BaseHTTPRequestHandler):
 def do_POST(self):
  data=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  with open('/proof/events.jsonl','a') as f: f.write(json.dumps(data)+'\\n')
  self.send_response(202);self.end_headers()
 def log_message(self,*a): pass
ThreadingHTTPServer(('0.0.0.0',8081),Handler).serve_forever()
"""

REQUEST = """import http.client,json,sys
from urllib.parse import urlencode
data=json.loads(sys.argv[1])
conn=http.client.HTTPConnection(data['host'],8080,timeout=8)
headers=dict(data.get('headers') or {})
if data['token']: headers['Authorization']='Bearer '+data['token']
body=None
if data.get('fields') is not None:
 body=urlencode(data['fields'],doseq=True);headers['Content-Type']='application/x-www-form-urlencoded'
elif data.get('payload') is not None:
 body=json.dumps(data['payload']);headers['Content-Type']='application/json'
conn.request(data['method'],data['path'],body=body,headers=headers)
r=conn.getresponse();print(json.dumps({'status':r.status,'body':r.read().decode(),'location':r.getheader('Location'),'headers':{k.lower():v for k,v in r.getheaders()}}));conn.close()
"""


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--mcp-image",required=True)
    parser.add_argument("--http-image",required=True)
    parser.add_argument("--mounted-source",action="store_true")
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    project="thelyn-webhook-fixture-"+uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix=project+"-") as work:
        work=Path(work)
        work.chmod(0o755)
        config=work/"config";config.mkdir(mode=0o755)
        profiles=work/"profiles";profiles.mkdir(mode=0o700);os.chown(profiles,10001,10001)
        webstate=work/"webstate";webstate.mkdir(mode=0o700);os.chown(webstate,10001,10001)
        proof=work/"proof";proof.mkdir(mode=0o700)
        os.chown(proof,10001,10001)
        for file,value in ((config/"credential","fixture-operator-token"),(config/"sender","fixture-sender-token"),
                           (config/"credentials.json",json.dumps({"credentials":{"fixture-ref":"/config/sender"}}))):
            file.write_text(value);file.chmod(0o600);os.chown(file,10001,10001)
        (work/"web-ui.env").write_text("# isolated fixture\n")
        env=dict(os.environ,COMMANDER_MCP_IMAGE=args.mcp_image,COMMANDER_CONFIG_DIR=str(config),
                 COMMANDER_PROXMOX_CONFIG="",COMMANDER_WEB_UI_CONFIG_DIR=str(config),
                 COMMANDER_WEB_UI_ENV_FILE=str(work/"web-ui.env"),COMMANDER_WEB_UI_TARGET_PROFILES_DIR=str(profiles),
                 COMMANDER_HISTORY_INTERVAL_SECONDS="1",COMMANDER_MCP_LOCAL_URL="http://mcp:8080/mcp",
                 COMMANDER_MCP_PUBLIC_URL="https://example.invalid/mcp")
        def mount(source,target,ro=True):
            return {"type":"bind","source":str(source),"target":target,"read_only":ro,"bind":{"create_host_path":False}}
        services={
            "mcp":{"image":args.http_image,"stdin_open":False,
                   "environment":{"COMMANDER_HTTP_BIND":"0.0.0.0","COMMANDER_HTTP_PORT":"8080",
                                  "COMMANDER_HTTP_AUTHORITY":"mcp:8080","COMMANDER_HTTP_CREDENTIAL_FILE":"/config/credential",
                                  "HOMELAB_COMMANDER_WEB_CORE_SOCKET":"/var/lib/commander/core-read.sock"}},
            "web-ui":{"environment":{"HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR":"/commander-web-state",
                                     "HOMELAB_COMMANDER_TARGET_PROFILES_DIR":"/commander-target-profiles",
                                     "HOMELAB_COMMANDER_REST_CONFIG":"/commander-target-profiles/rest.json",
                                     "HOMELAB_COMMANDER_EXTERNAL_MCP_CONFIG":"/commander-target-profiles/mcp.json",
                                     "HOMELAB_COMMANDER_WEB_CORE_SOCKET":"/var/lib/commander/core-read.sock"},
                      "volumes":[mount(webstate,"/commander-web-state",False),mount(profiles,"/commander-target-profiles",False)]},
            "webhook-out":{},
            "history":{},
            "api-target-profiles":{},
            "receiver":{"image":args.mcp_image,"entrypoint":["python3","-u","-c",RECEIVER],
                        "volumes":[mount(proof,"/proof",False)]}
        }
        if args.mounted_source:
            for name in ("mcp","web-ui","webhook-out","history","api-target-profiles"):
                services[name].setdefault("environment",{})["PYTHONPATH"]="/fixture-source/src"
                services[name].setdefault("volumes",[]).append(mount(root,"/fixture-source"))
            services["mcp"]["entrypoint"]=["python3","/fixture-source/packaging/https/start.py"]
        overlay=work/"fixture.json"
        overlay.write_text(json.dumps({"services":services}))
        compose=["docker","compose","-p",project,"-f",str(root/"packaging/compose.mcp.yaml"),
                 "-f",str(root/"packaging/web-ui/compose.yaml"),"-f",str(root/"packaging/compose.history.yaml"),
                 "-f",str(root/"packaging/compose.api-targets.yaml"),"-f",str(overlay)]
        def run(*cmd,check=True):
            proc=subprocess.run(compose+list(cmd),env=env,capture_output=True,text=True,timeout=45)
            if check and proc.returncode:
                raise RuntimeError(f"Compose fixture command failed: {cmd[0]}: {proc.stderr[-1500:]}")
            return proc
        session_cookie=""
        def call(path, *,method="GET",fields=None,host="127.0.0.1",token=None,payload=None,headers=None):
            extra=dict(headers or {})
            if host=="127.0.0.1" and session_cookie:
                extra["Cookie"]=session_cookie
            data={"host":host,"path":path,"method":method,"token":token,"fields":fields,"payload":payload,"headers":extra}
            result=run("exec","-T","web-ui","python3","-c",REQUEST,json.dumps(data))
            return json.loads(result.stdout)
        def wait(callable_,deadline=40):
            stop=time.monotonic()+deadline
            while time.monotonic()<stop:
                try:
                    result=callable_()
                    if result:
                        return result
                except (RuntimeError,ValueError,OSError):
                    pass
                time.sleep(.5)
            raise AssertionError("Fixture readiness/delivery deadline exceeded")
        def form(reply):
            assert reply["status"]==200,reply["status"]
            body=reply["body"]
            return {key:re.search(r'name="'+key+r'" value="([^"]+)"',body)[1] for key in ("csrf","revision")}
        owned=False
        try:
            assert not run("ps","-aq").stdout.strip(), "Fixture project already exists"
            owned=True
            rendered=json.loads(run("config","--format","json").stdout)["services"]
            assert set(rendered)=={"mcp","web-ui","history","webhook-out","api-target-profiles","receiver"}
            for name in ("mcp","web-ui","history","webhook-out"):
                assert any(v["source"]=="commander-state" and v["target"]=="/var/lib/commander" for v in rendered[name]["volumes"])
                assert rendered[name]["environment"]["HOMELAB_COMMANDER_WEBHOOK_DEFAULT_STATE_DIR"]=="/var/lib/commander/webhooks"
            assert {rendered[n]["environment"]["HOMELAB_COMMANDER_HISTORY_DB"] for n in ("mcp","web-ui","history")}=={"/var/lib/commander/history.sqlite"}
            assert all(not rendered[n].get("ports") for n in rendered)
            setup=run("run","--rm","--no-deps","--entrypoint","python","web-ui","-c",
                      "import os; from homelab_commander.web_bootstrap import WebBootstrap; print(WebBootstrap(os.environ['HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR']).initialize())")
            start_password=setup.stdout.strip().splitlines()[-1]
            assert start_password and start_password!="None"
            run("up","-d","--no-build","--pull","never")
            incoming="/operator/webhooks/incoming";outgoing="/operator/webhooks/outgoing"
            wait(lambda:call("/health")["status"]==200)
            page=call("/setup")["body"]
            csrf=re.search(r'name="csrf" value="([^"]+)"',page)[1]
            result=call("/setup",method="POST",fields={"csrf":csrf,"username":"FixtureAdmin","start":start_password,
                        "new":"fixture-only-browser-password","repeat":"fixture-only-browser-password"})
            assert result["status"]==303
            session_cookie=result["headers"]["set-cookie"].partition(";")[0]
            page=call("/operator/ai-clients/command-line")["body"]
            csrf=re.search(r'name="csrf" value="([^"]+)"',page)[1]
            issued=call("/operator/ai-clients",method="POST",fields={"csrf":csrf,"command":"create-token","label":"Combined Compose Client"})
            assert issued["status"]==200
            match=re.search(r"thelyn_([0-9a-f]{32})\.[A-Za-z0-9_-]{43}",issued["body"])
            client_token,client_id=match.group(),match.group(1)
            actor="ai:"+client_id
            rpc_headers={"Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-06-18"}
            def rpc(method,params=None):
                payload={"jsonrpc":"2.0","id":9,"method":method}
                if params is not None:
                    payload["params"]=params
                ret=call("/mcp",host="mcp",token=client_token,method="POST",payload=payload,headers=rpc_headers)
                assert ret["status"]==200,ret["status"]
                raw=ret["body"]
                return json.loads(next(v[6:] for v in raw.splitlines() if v.startswith("data: "))) if "text/event-stream" in ret["headers"].get("content-type","") else json.loads(raw)
            assert "result" in rpc("initialize",{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"combined-fixture","version":"1"}})
            assert len(rpc("tools/list")["result"]["tools"])==6
            answer=rpc("tools/call",{"name":"operation_query","arguments":{"operation":"core.commander_info","parameters":{}}})["result"]
            assert not answer.get("isError")
            query="/operator/history?"+urlencode({"actor":"Combined Compose Client"})
            wait(lambda: all(x in call(query)["body"] for x in ("Combined Compose Client",actor,"commander_info")))
            print("PASS one shared state, one History worker, one Webhook worker, fresh bootstrap and actual named MCP→History",flush=True)
            wait(lambda:call(incoming)["status"]==200)
            assert json.loads((profiles/"rest.json").read_text())=={} and json.loads((profiles/"mcp.json").read_text())=={}
            wait(lambda:call(outgoing)["status"]==200)
            assert "No incoming routes configured yet" in call(incoming)["body"]
            assert "No outgoing destinations configured yet" in call(outgoing)["body"]
            assert not (proof/"events.jsonl").exists()
            # Before configuring a route, the real embedded receiver answers 404.
            assert wait(lambda:call("/webhooks/fixture",host="mcp",token="fixture-sender-token",method="POST",payload={"id":"local-check","status":"ok"})["status"]==404)
            a=form(call(incoming))
            fields=a|{"action":"create","name":"fixture","template":"generic","auth":"bearer",
                      "credential_ref":"fixture-ref","delivery_header":"X-Commander-Delivery",
                      "signature_header":"X-Commander-Signature","max_body":"65536","mapping":json.dumps({"fields":{"check_id":"id","state":"status"},"states":{"bad":"down","ok":"up"}})}
            assert call(incoming,method="POST",fields=fields)["status"]==303
            page=call(incoming)["body"]
            assert "http://mcp:8080/webhooks/fixture" in page and "https://example.invalid/webhooks/fixture" in page
            assert "data-copy-input" in page and call("/operator/ai-clients/copy.js")["status"]==200
            assert call("/webhooks/fixture",host="mcp",token="wrong",method="POST",payload={"id":"local-check","status":"ok"})["status"]==401
            assert call("/webhooks/fixture",host="mcp",token="fixture-sender-token",method="POST",payload={"id":"local-check","status":"ok"})["status"]==202
            def normalized_detail():
                page=call("/operator/history?route=fixture&format=generic")["body"]
                for href in re.findall(r'href="(/operator/history/detail\?[^"]+)"',page):
                    link=unescape(href)
                    if "source=webhook%3Afixture" in link and "local-check" in call(link)["body"]:
                        return True
                return False
            wait(normalized_detail)
            print("PASS fresh empty inbound/outbound UI, configured receiver/copy, real authenticated ingress without restart and normalized History",flush=True)
            b=form(call(outgoing))
            fields=b|{"action":"create","name":"receiver","url":"http://receiver:8081/fixture",
                      "enabled":"1","headers":"","payload":"","events":["agent.paired","triage.completed"]}
            assert call(outgoing,method="POST",fields=fields)["status"]==303
            assert not (proof/"events.jsonl").exists(), "Destination creation must never send a test"
            b=form(call(outgoing))
            assert call(outgoing,method="POST",fields=b|{"action":"test","name":"receiver"})["status"]==303
            def delivered():
                file=proof/"events.jsonl"
                return file.read_text().splitlines() if file.exists() else None
            rows=wait(delivered)
            assert len(rows)==1 and json.loads(rows[0])["event_type"]=="webhook.test"
            wait(lambda:"Delivered" in call(outgoing)["body"])
            assert "webhook.test" in call(outgoing)["body"]
            assert "http://receiver:8081/…" in call(outgoing)["body"]
            run("restart","webhook-out")
            time.sleep(2)
            assert len(delivered())==1
            assert "receiver" in call(outgoing)["body"]
            print("PASS explicit browser test-send → real HTTP 202 receiver, stored delivery, one worker restart, no duplicate",flush=True)
            triage=call("/operator/triage/start")
            assert triage["status"]==200 and "diagnosis.commander" in triage["body"]
            csrf=re.search(r'name="csrf" value="([^"]+)"',triage["body"])[1]
            started=call("/operator/triage/start",method="POST",fields={"csrf":csrf,"operation":"diagnosis.commander","target":"local"})
            assert started["status"]==303 and "result_id=" in started["location"]
            result_id=started["location"].split("result_id=",1)[1]
            assert "Started diagnosis result" in call(started["location"])["body"]
            assert "Started diagnosis result" in call(started["location"])["body"]
            wait(lambda:len(delivered())>=2,deadline=75)
            events=[json.loads(row) for row in delivered()]
            assert [e["event_type"] for e in events]==["webhook.test","triage.completed"]
            assert events[1]["data"]["diagnosis_ref"]==result_id
            print("PASS actual Web-core manual Triage → archived exact result → worker event, exactly one delivery",flush=True)
        except Exception:
            print(run("ps",check=False).stdout,flush=True)
            print(run("logs","--tail","20",check=False).stdout[-6000:],flush=True)
            raise
        finally:
            if owned:
                run("down","-v")


if __name__=="__main__":
    main()
