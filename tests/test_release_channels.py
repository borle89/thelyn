"""Public-channel settings and executable candidate filtering on real entry points."""
import asyncio
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import importlib.util
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from homelab_commander import release_channels as channels
from homelab_commander.release_check import ReleaseCheck, normalize_releases, operations
from homelab_commander.web_ui import OperatorAuth, make_server
from homelab_commander import web_tune_releases


def catalog():
    rows = [{"tag_name": tag, "draft": draft, "prerelease": preview, "assets": assets}
            for tag, draft, preview, assets in (
                ("v1.0.2", False, False, []), ("v1.1.0-beta.3", False, True, []),
                ("v9.0.0-beta.9", True, True, []), ("v0.9.9", False, False, []),
                ("host-agent-v0.2.0", False, False, [{"name":"rootine-host-agent-linux-amd64"}]),
                ("host-agent-v0.3.0-beta.1", False, True, [{"name":"rootine-host-agent-linux-amd64"}]))]
    return normalize_releases(rows)


class ReleaseChannelTest(unittest.TestCase):
    def setUp(self):
        # These fixtures deliberately exercise unset or synthetic release sources.
        source = patch.object(channels, "PUBLIC_RELEASE_REPOSITORY", None)
        source.start()
        self.addCleanup(source.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "releases.db"
        self.env = {"HOMELAB_COMMANDER_RELEASE_CATALOG_DB": str(self.db),
                    "HOMELAB_COMMANDER_RUNNING_IMAGE":"registry.example.invalid/thelyn:v1.0.0-https"}

    def test_no_public_source_does_not_use_private_candidates(self):
        # Even with private fixture data, the public choices remain unavailable.
        env = {**self.env, "HOMELAB_COMMANDER_RELEASE_CATALOG_URL":"https://private.example.invalid/releases"}
        ReleaseCheck(self.db, env["HOMELAB_COMMANDER_RELEASE_CATALOG_URL"], fetch=lambda url:catalog()).refresh()
        action = channels.actions(env)
        self.assertEqual(action["status"]()["channel"], "stable")
        self.assertEqual(action["status"]()["versions"], {"stable":None,"beta":None})
        action["save"]("beta")
        self.assertEqual(channels.actions(env)["status"]()["channel"], "beta")
        with self.assertRaises(ValueError):
            action["save"]("rc")

    def test_numbered_public_rc_selection_ignores_drafts_and_private_catalogue(self):
        def row(tag, draft=False, preview=True):
            return {"tag_name": tag, "draft": draft, "prerelease": preview, "assets": []}
        private = normalize_releases([row("v0.10.0-rc.10")])
        env = {**self.env, "HOMELAB_COMMANDER_RELEASE_CATALOG_URL": "https://private.example.invalid/releases"}
        ReleaseCheck(self.db, env["HOMELAB_COMMANDER_RELEASE_CATALOG_URL"], fetch=lambda url: private).refresh()
        channels.actions(env)["save"]("beta")
        self.assertIsNone(channels.actions(env)["status"]()["versions"]["beta"])
        public = normalize_releases([row("v0.10.0-rc.9"), row("v0.10.0-rc.10"),
                                     row("v0.10.0-rc.11", draft=True),
                                     row("v0.9.9", preview=False)])
        with patch.object(channels, "PUBLIC_RELEASE_REPOSITORY", "fixture/repository"):
            ReleaseCheck(self.db, channels.public_catalog_url(), fetch=lambda url: public).refresh()
            view = channels.actions(env)["status"]()
            self.assertEqual(view["channel"], "beta")
            self.assertEqual(view["versions"]["beta"]["version"], "v0.10.0-rc.10")
            self.assertEqual(view["versions"]["stable"]["version"], "v0.9.9")
            self.assertEqual(view["installed"], "v1.0.0")

    def test_real_web_settings_and_update_page_persistent_filter(self):
        with patch.object(channels,"PUBLIC_RELEASE_REPOSITORY","fixture/repository"):
            ReleaseCheck(self.db, channels.public_catalog_url(), fetch=lambda url:catalog()).refresh()
            actions = channels.actions(self.env)
            auth = self.root/"operator"
            auth.write_text("fixture-operator")
            operator = OperatorAuth(auth)
            ro = operations(self.env)
            release_actions = {row[0]:row[2] for row in ro["read"]}
            with make_server("127.0.0.1",0,{"operations":[]},operator=operator,
                             channel_actions=actions,release_actions=release_actions) as server:
                thread=threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def web(path, fields=None, authenticated=True):
                        headers = {"Authorization":"Bearer fixture-operator"} if authenticated else {}
                        if fields is not None:
                            headers["Content-Type"]="application/x-www-form-urlencoded"
                        with closing(HTTPConnection("127.0.0.1",server.server_port,timeout=4)) as conn:
                            conn.request("GET" if fields is None else "POST",path,
                                         urlencode(fields) if fields is not None else None,headers)
                            response=conn.getresponse()
                            return (response.status,response.read().decode(),dict(response.getheaders()))
                    status,page,_=web("/operator/mcp-settings")
                    self.assertEqual(status,200)
                    self.assertIn('value="stable" selected>Stable – v1.0.2',page)
                    self.assertIn('value="beta">Beta – v1.1.0-beta.3',page)
                    self.assertIn('Installed version: v1.0.0',page)
                    self.assertNotIn("v9.0.0",page)
                    path="/operator/mcp-settings/channel"
                    form={"csrf":operator.csrf,"channel":"beta"}
                    self.assertEqual(web(path,form,False)[0],401)
                    self.assertEqual(web(path,{**form,"csrf":"wrong"})[0],403)
                    self.assertEqual(web(path,{**form,"channel":"rc"})[0],400)
                    self.assertEqual(actions["status"]()["channel"],"stable")
                    status,_,headers=web(path,form)
                    self.assertEqual((status,headers["Location"]),(303,"/operator/mcp-settings#update-channel"))
                    self.assertEqual(channels.actions(self.env)["status"]()["channel"],"beta")
                    self.assertIn('value="beta" selected>',web("/operator/mcp-settings")[1])
                    self.assertIn('Active public update channel: <strong>Beta</strong>',web(web_tune_releases.PATH)[1])
                    report=release_actions["status"](agent_version="v0.2.0",platform="linux-amd64")
                    self.assertEqual(report["commander"]["latest"]["version"],"v1.1.0-beta.3")
                    self.assertEqual(report["agent"]["latest"]["version"],"v0.3.0-beta.1")
                    self.assertEqual(web(path,{**form,"channel":"stable"})[0],303)
                    report=release_actions["status"]()
                    self.assertEqual(report["commander"]["latest"]["version"],"v1.0.2")
                    self.assertEqual(report["agent"]["latest"]["version"],"v0.2.0")
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_public_release_states_are_explained_without_claiming_no_update(self):
        t = lambda en, de: en
        self.assertIn("no public release source", web_tune_releases.public_channel_notice(channels.channel_status("stable"), t))
        self.assertIn("Private release candidates are not public updates",
                      web_tune_releases.public_channel_notice(channels.channel_status("beta"), t))
        empty = channels.channel_status("beta", [r for r in catalog() if not r["preview"]], state="fresh")
        self.assertIn("no published release yet", web_tune_releases.public_channel_notice(empty, t))
        for state in ("stale", "unavailable"):
            self.assertIn("No current update comparison is confirmed",
                          web_tune_releases.public_channel_notice(channels.channel_status("stable", state=state), t))
        self.assertIn("not been checked successfully", web_tune_releases.public_channel_notice(channels.channel_status("stable", state="unchecked"), t))
        self.assertIn("checked successfully", web_tune_releases.public_channel_notice(channels.channel_status("stable", catalog(), state="fresh"), t))
        rendered = web_tune_releases.render({"status":"not_configured"}, "fixture-csrf", t)
        self.assertIn("cannot determine whether a newer version exists", rendered)
        self.assertNotIn("No newer version found", rendered)
        from homelab_commander.web_header import versions
        self.assertIn("No public release source", versions(channels.channel_status("stable"), {}, "v1.0.0", t, commander_route="/operator/tune/thelyn")[0][-1])

    def test_no_public_source_message_on_real_settings_and_update_page(self):
        auth = self.root / "operator"
        auth.write_text("fixture-operator")
        operator = OperatorAuth(auth)
        channel_actions = channels.actions(self.env)
        release_actions = {"status": lambda: {"status": "not_configured"}, "refresh": lambda: None}
        with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                         channel_actions=channel_actions, release_actions=release_actions) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                for path in ("/operator/mcp-settings", web_tune_releases.PATH):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                        conn.request("GET", path, headers={"Authorization":"Bearer fixture-operator"})
                        response = conn.getresponse()
                        page = response.read().decode()
                        self.assertEqual(response.status, 200)
                        self.assertIn("no public release source yet", page)
                        self.assertIn("Private release candidates are not public updates", page)
                        self.assertNotIn("No newer version found", page)
            finally:
                server.shutdown()
                thread.join(3)

    def test_unavailable_or_stale_versions_do_not_claim_current(self):
        with patch.object(channels,"PUBLIC_RELEASE_REPOSITORY","fixture/repository"):
            action=channels.actions(self.env)
            self.assertEqual(action["status"]()["versions"],{"stable":None,"beta":None})
            now=[1000]
            check=ReleaseCheck(self.db, channels.public_catalog_url(),fetch=lambda url:catalog(),clock=lambda:now[0])
            check.refresh()
            now[0]+=3601
            self.assertEqual(channels.channel_status("stable",check.status()["releases"],state=check.status()["status"])["versions"],{"stable":None,"beta":None})
            self.assertIsNone(channels.choose_public([r for r in catalog() if not r["preview"]],"commander",None,channel="beta")["latest"])

    def test_public_agent_assets_resolve_only_same_published_repository(self):
        from homelab_commander.public_release_source import public_release_source
        from homelab_commander.agent_artifacts import ArtifactUnavailable
        from io import BytesIO
        import json
        requested=[]
        row={"tag_name":"host-agent-v0.3.0-beta.1","draft":False,"prerelease":True,
             "assets":[{"name":"rootine-host-agent-linux-amd64","state":"uploaded","size":12,
                        "digest":"sha256:"+"a"*64,
                        "browser_download_url":"https://github.com/fixture/repository/releases/download/host-agent-v0.3.0-beta.1/rootine-host-agent-linux-amd64"}]}
        def opener(request, timeout):
            requested.append(request.full_url)
            return BytesIO(json.dumps(row).encode())
        resolve=public_release_source("fixture/repository",opener=opener)
        ref=resolve("v0.3.0-beta.1","linux-amd64")
        self.assertEqual(ref.sha256,"a"*64)
        self.assertIsNone(ref.credential_ref)
        self.assertEqual(requested,["https://api.github.com/repos/fixture/repository/releases/tags/host-agent-v0.3.0-beta.1"])
        row["assets"][0]["name"] = "thelyn-host-agent-linux-amd64"
        row["assets"][0]["browser_download_url"] = row["assets"][0]["browser_download_url"].replace("rootine-", "thelyn-")
        self.assertEqual(resolve("v0.3.0-beta.1", "linux-amd64").sha256, "a"*64)
        row["assets"].append({**row["assets"][0], "name": "rootine-host-agent-linux-amd64"})
        with self.assertRaises(ArtifactUnavailable):
            resolve("v0.3.0-beta.1", "linux-amd64")
        row["assets"].pop()
        row["draft"]=True
        with self.assertRaises(ArtifactUnavailable):
            resolve("v0.3.0-beta.1","linux-amd64")
        row["draft"]=False
        row["assets"][0]["browser_download_url"]="https://private.example.invalid/agent"
        with self.assertRaises(ArtifactUnavailable):
            resolve("v0.3.0-beta.1","linux-amd64")

    def test_core_update_execution_matches_selected_public_digest_no_downgrade(self):
        from homelab_commander.package_cli import self_update_operations
        repo="registry.example.invalid/thelyn"
        queue=self.root/"update.request"
        stable_digest="sha256:"+"a"*64
        beta_digest="sha256:"+"b"*64
        env={**self.env,"HOMELAB_COMMANDER_SELF_UPDATE_QUEUE":str(queue),
             "HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY":repo,
             "HOMELAB_COMMANDER_DOCKER_SOCKET":"/fixture/local.sock"}
        with (patch.object(channels,"PUBLIC_RELEASE_REPOSITORY","fixture/repository"),
              patch.object(channels,"PUBLIC_REGISTRY_REPOSITORY",repo),
              patch("homelab_commander.tune_docker.registry_descriptor") as registry,
              patch("homelab_commander.docker_images.pull_image") as pull):
            ReleaseCheck(self.db,channels.public_catalog_url(),fetch=lambda url:catalog()).refresh()
            registry.side_effect=lambda docker,tag: {"digest":beta_digest if "beta" in tag else stable_digest}
            submit=self_update_operations(env)["write"][0][2]
            self.assertEqual(submit(beta_digest)["reason"],"digest_not_in_selected_channel")
            self.assertFalse(queue.exists())
            pull.assert_not_called()
            channels.actions(env)["save"]("beta")
            self.assertEqual(submit(stable_digest)["reason"],"digest_not_in_selected_channel")
            self.assertFalse(queue.exists())
            self.assertEqual(submit(beta_digest)["status"],"queued")
            pull.assert_called_once()
            self.assertIn(beta_digest,queue.read_text())
            queue.unlink()
            channels.actions(env)["save"]("stable")
            older_env={**env,"HOMELAB_COMMANDER_RUNNING_IMAGE":repo+":v1.1.0-beta.3-https"}
            submit=self_update_operations(older_env)["write"][0][2]
            self.assertEqual(submit(stable_digest)["reason"],"no_newer_release_in_selected_channel")
            self.assertFalse(queue.exists())


@unittest.skipUnless(importlib.util.find_spec("aiohttp"),"gateway dependency required")
class GatewayChannelTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_unix_gateway_shared_channel_and_restart(self):
        from homelab_commander.host_client import AgentRegistry, serve_agent_gateway, _gateway_call
        with TemporaryDirectory() as work:
            root=Path(work)
            socket_path=root/"gateway.sock"
            env={"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET":str(socket_path)}
            with (patch.object(channels,"PUBLIC_RELEASE_REPOSITORY","fixture/repository"),
                  patch("homelab_commander.agent_overview.gateway_catalog_fetch",return_value=catalog)):
                registry=AgentRegistry(root/"agents.sqlite3")
                task=asyncio.create_task(serve_agent_gateway(registry,bind="127.0.0.1",port=0,tls=None,socket_path=socket_path))
                try:
                    for _ in range(100):
                        if socket_path.exists():
                            break
                        await asyncio.sleep(.02)
                    action=channels.actions(env)
                    view=await asyncio.to_thread(action["status"])
                    self.assertEqual(view["channel"],"stable")
                    await asyncio.to_thread(action["save"],"beta")
                    view=await asyncio.to_thread(channels.actions(env)["status"])
                    self.assertEqual(view["channel"],"beta")
                    self.assertEqual(view["versions"]["beta"]["version"],"v1.1.0-beta.3")
                    overview=await asyncio.to_thread(_gateway_call,"overview",{"operation":"agent_overview"},environ=env)
                    self.assertEqual([x["version"] for x in overview["release_candidates"]],["v1.1.0-beta.3","v0.3.0-beta.1"])
                finally:
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
                registry.db.close()
                reopened=AgentRegistry(root/"agents.sqlite3")
                task=asyncio.create_task(serve_agent_gateway(reopened,bind="127.0.0.1",port=0,tls=None,socket_path=socket_path))
                try:
                    for _ in range(100):
                        if socket_path.exists():
                            break
                        await asyncio.sleep(.02)
                    self.assertEqual((await asyncio.to_thread(channels.actions(env)["status"]))["channel"],"beta")
                finally:
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
                    reopened.db.close()


if __name__ == "__main__":
    unittest.main()
