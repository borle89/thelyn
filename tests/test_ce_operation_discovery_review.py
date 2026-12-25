"""Review all public bindings on a broad, wholly synthetic registry."""
import os,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from homelab_commander.api_tools import bindings,discover,public_tools
from homelab_commander.server import configured_registry
from homelab_commander import host_client

class DiscoveryReview(unittest.TestCase):
    def test_six_tools_and_transport_identity_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            def cfg(name,v):
                f=p/name;f.write_text(json.dumps(v));f.chmod(0o600);return str(f)
            env={
                "HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG":cfg("docker.json",{"docker-test":{"socket":"/fixture/d.sock","compose_project":"fixture"}}),
                "HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG":cfg("pve.json",{"pve-test":{"url":"https://pve.example.invalid:8006","credential_ref":"fake"}}),
                "HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG":cfg("gitea.json",{"git-test":{"url":"https://git.example.invalid","credential_ref":"fake","git_checkouts":{"owner/repo":"/fixture/repo"}}}),
                "HOMELAB_COMMANDER_FRITZ_TARGETS_CONFIG":cfg("fritz.json",{"fritz-test":{"url":"http://192.0.2.1:49000","username":"fixture","credential_ref":"fake"}}),
                "HOMELAB_COMMANDER_REST_CONFIG":cfg("rest.json",{"rest-fixture":{"url":"https://service.example.invalid/api","credential_ref":"fake","resources":{"list":{"method":"GET","path":"/objects","query":["q"]},"create":{"method":"POST","path":"/objects","body":True}}}}),
                "HOMELAB_COMMANDER_EXTERNAL_MCP_CONFIG":cfg("external.json",{"mcp-fixture":{"url":"https://service.example.invalid/mcp","credential_ref":"fake"}}),
                "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG":cfg("out.json",{"destinations":{"fixture":{"url":"https://receiver.example.invalid/event","events":["agent.paired"]}}}),
                "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_STATE":str(p/"out.sqlite"),
                "HOMELAB_COMMANDER_WEBHOOKS_CONFIG":cfg("in.json",{"inbox":str(p/"inbox"),"routes":{"fixture":{}}}),
                "HOMELAB_COMMANDER_HOSTS_CONFIG":cfg("host.json",{"ssh-test":"commander@linux.example.invalid"}),
                "HOMELAB_COMMANDER_SSH_STATE":str(p/"ssh"),
                "HOMELAB_COMMANDER_AGENT_LINKS":cfg("links.json",{"alias-test":"paired-test"}),
                "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET":str(p/"gateway.sock"),
                "HOMELAB_COMMANDER_AGENT_GATEWAY_STATE":str(p/"gateway"),
                "HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG":str(p/"artifacts.json"),
                "HOMELAB_COMMANDER_SELF_UPDATE_QUEUE":str(p/"update.request"),
                "HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY":"registry.example.invalid/thelyn",
                "HOMELAB_COMMANDER_DOCKER_SOCKET":"/fixture/d.sock",
            }
            (p/"ssh").mkdir(mode=0o700)
            (p/"gateway").mkdir(mode=0o700)
            with patch.dict(os.environ,env,clear=True),patch.object(host_client,"_managed_profiles",return_value={"managed-test":{}}),patch.object(host_client,"_agent_roster",return_value={"paired-test":"connected","offline-test":"offline"}):
                reg=configured_registry(env)
                b=bindings(reg)
                rows=discover(b,{},lambda _:True)["operations"]
                tools=public_tools()
                tool_names={t["name"] for t in tools}
                self.assertEqual(tool_names,{"operation_discover","operation_query","operation_execute","operation_job","operation_transfer","operation_configure"})
                self.assertGreaterEqual(len(rows),170)
                self.assertEqual(len(rows),len({r["id"] for r in rows}))
                self.assertEqual({r["tool"] for r in rows},tool_names-{"operation_discover"})
                for row in rows:
                    self.assertTrue(row["description"].strip(),row["id"])
                    schema=row["parameters"]
                    self.assertTrue(set(schema.get("required",[]))<=set(schema.get("properties",{})),row["id"])
                    if row["tool"]=="operation_query":self.assertTrue(row["read_only"],row["id"])
                    if row["tool"]=="operation_execute":self.assertFalse(row["read_only"],row["id"])
                    if "target" in schema.get("required",()) and row["id"]!="ssh.prepare":self.assertTrue(row.get("targets"),row["id"])
                by_id={r["id"]:r for r in rows}
                for operation in ("host-agent.update","host-agent.update_status"):
                    row=by_id[operation]
                    self.assertEqual(row["agent_ids"],["offline-test","paired-test"])
                    self.assertEqual(row["agent_details"][1],{"agent_id":"paired-test","aliases":["agent.paired-test","alias-test"],"connection":"connected"})
                    self.assertNotIn("targets",row)
                    self.assertIn("agent_id",row["parameters"]["required"])
                for operation in ("ssh.test","diagnosis.linux_guest","host-agent.guest_exec"):
                    row=by_id[operation]
                    self.assertEqual(row["targets"],["managed-test"])
                    self.assertEqual(row["target_details"],[{"target":"managed-test","transport":"managed-ssh"}])
                general=by_id["host-agent.host_exec"]
                self.assertEqual(general["targets"],["agent.offline-test","agent.paired-test","alias-test","managed-test"])
                self.assertEqual({row["transport"] for row in general["target_details"]},{"managed-ssh","outbound-agent"})
                self.assertNotIn("ssh-test",general["targets"])
                self.assertEqual(general["parameters"]["required"],["target"])
                for field in ("argv","shell","cwd","env","timeout_seconds"):
                    self.assertIn(field,general["parameters"]["properties"])
                for operation in ("host-agent.package_check","host-agent.package_candidates","host-agent.package_job","host-agent.package_job_status"):
                    row=by_id[operation]
                    self.assertTrue(row["targets"])
                    self.assertTrue(all(x["transport"]=="outbound-agent" for x in row["target_details"]))
                self.assertNotIn("targets",by_id["ssh.prepare"])
                self.assertNotIn("agent_ids",by_id["host-agent.install_command"])
                with patch.object(host_client,"_agent_roster",side_effect=host_client.HostClientError("Agent gateway connection unavailable")):
                    row=discover(b,{"operation":"host-agent.update"},lambda _:True)["operations"][0]
                    self.assertEqual(row["target_discovery"],"unavailable")
                    self.assertFalse(any(x["connection"]=="connected" for x in row["agent_details"]))
