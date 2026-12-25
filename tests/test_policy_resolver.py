import json
from pathlib import Path
import tempfile
import unittest

from homelab_commander.policy_runtime import PolicyStateError, Scope
from homelab_commander.policy_resolver import configured_resolver, host_alias_resolver
from homelab_commander.targets import current_target, target_tool
from homelab_commander.tools import Tool
from homelab_commander.api_tools import bindings


class ResolverTest(unittest.TestCase):
    def setUp(self):
        tool = Tool("proxmox_guest_power", "Fixture guest start", {
            "type":"object","properties":{"action":{"enum":["start"]}},
            "required":["action"], "additionalProperties":False},
            lambda args: json.dumps(dict(current_target("proxmox"))),
            read_only=False, validate_arguments=lambda args: args == {"action":"start"})
        self.tool = target_tool(tool, "proxmox", {"alpha":{"node":"alpha"}, "beta":{"node":"beta"}})
        self.binding = next(iter(bindings({self.tool.name:self.tool}).values()))

    def test_existing_named_target_selection(self):
        resolve = configured_resolver()
        args = {"action":"start","target":"beta"}
        self.assertTrue(self.tool.validate_arguments(args))
        self.assertEqual(resolve(self.binding,args).target, "proxmox:beta")
        self.assertEqual(json.loads(self.tool.handler(args)), {"node":"beta"})
        for invalid in ({"action":"start"},{"action":"start","target":"other"}):
            self.assertFalse(self.tool.validate_arguments(invalid))
            with self.assertRaises(PolicyStateError):
                resolve(self.binding,invalid)

    def test_diagnosis_profiles_and_history_use_distinct_scope(self):
        from homelab_commander.api_tools import Binding
        probe = Binding("diagnosis", "docker_engine", "api_read", "operation_query", "",
                        {"properties":{"target":{"enum":["test-engine"]}}}, False, True)
        result = Binding("diagnosis", "history", "api_read", "operation_query", "",
                        {"properties":{"target":{"type":"string"}}}, False, True)
        resolve = configured_resolver()
        self.assertEqual(resolve(probe, {"target":"test-engine"}).target, "diagnosis:test-engine")
        self.assertEqual(resolve(result, {"target":"previous-host"}).scope, Scope.PLATFORM_READ)

    def test_one_target_implicit_and_scope(self):
        from homelab_commander.api_tools import Binding
        from dataclasses import replace
        schema = {"properties":{"target":{"enum":["single"]}}}
        single = replace(self.binding, parameters=schema)
        self.assertEqual(configured_resolver()(single,{}).target,"proxmox:single")
        internal = Binding("self-update","submit","api_write","operation_job","",{},True,False)
        self.assertEqual(configured_resolver()(internal,{}).scope, Scope.PLATFORM_WRITE)
        dynamic = Binding("host-agent","host_exec","api_write","operation_execute","",
                          {"properties":{"target":{"type":"string"}}},True,False)
        with self.assertRaises(PolicyStateError):
            configured_resolver()(dynamic,{"target":"unverified"})
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            links = folder / "links.json"
            hosts = folder / "hosts.json"
            links.write_text(json.dumps({"alias":"native-id"}))
            hosts.write_text(json.dumps({"alias":"user@ssh.fixture","ssh":"user@host.fixture"}))
            resolver = host_alias_resolver({"HOMELAB_COMMANDER_AGENT_LINKS":str(links),
                                           "HOMELAB_COMMANDER_HOSTS_CONFIG":str(hosts)})
            resolve = configured_resolver(dynamic={dynamic.id:resolver})
            self.assertEqual(resolve(dynamic,{"target":"alias"}).target,"agent:native-id")
            self.assertEqual(resolve(dynamic,{"target":"ssh"}).target,"host:ssh")
            with self.assertRaises(PolicyStateError):
                resolve(dynamic,{"target":"native-id"})


