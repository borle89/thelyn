import unittest
from dataclasses import replace
from homelab_commander.action_policy import (
    ACTIONS, CATEGORIES, ActionPolicy, Decision, Preference, classify,
)
from homelab_commander.api_tools import Binding, bindings
from homelab_commander.tools import REGISTRY


def binding(module, resource, read_only=False):
    return Binding(module, resource, "api_read" if read_only else "api_write",
                   "operation_query" if read_only else "operation_execute",
                   "", {}, generic=True, read_only=read_only)


class ActionPolicyTest(unittest.TestCase):
    def test_exact_taxonomy_and_default(self):
        self.assertEqual(len(CATEGORIES), 10)
        self.assertEqual(len(ACTIONS), sum(map(len, CATEGORIES.values())))
        policy = ActionPolicy()
        for action in ACTIONS:
            self.assertEqual(policy.decide((action,)), Decision.ASK_FIRST)
            self.assertEqual(policy.with_action(action, ask=False).decide((action,)), Decision.WITHOUT_ASKING)
            self.assertEqual(policy.with_action(action, forbidden=True).decide((action,), operator_confirmed=True), Decision.FORBIDDEN)
        self.assertEqual(policy.decide(()), Decision.WITHOUT_ASKING)

    def test_bulk_individual_and_forbidden(self):
        p = ActionPolicy().with_category("containers", ask=False)
        self.assertEqual(p.category_state("containers"),
                         {"approval": "without_asking", "forbidden": "none"})
        p = p.with_action("container.start", ask=True)
        self.assertEqual(p.category_state("containers")["approval"], "custom")
        p = p.with_action("container.stop", forbidden=True)
        for kwargs in ({}, {"one_off_approved": True}, {"operator_confirmed": True},
                       {"approval_pause": True}):
            self.assertEqual(p.decide(("container.stop",), **kwargs), Decision.FORBIDDEN)
        self.assertEqual(p.category_state("containers")["forbidden"], "some")
        p = p.with_action("container.stop", forbidden=False)
        self.assertEqual(p.decide(("container.stop",)), Decision.WITHOUT_ASKING)
        p = p.with_category("containers", forbidden=True)
        self.assertEqual(p.category_state("containers")["forbidden"], "all")
        p = p.with_category("containers", forbidden=False)
        self.assertEqual(p.decide(("container.start",)), Decision.ASK_FIRST)
        self.assertEqual(p.decide(("container.stop",)), Decision.WITHOUT_ASKING)
        self.assertEqual(ActionPolicy.from_json(p.to_json()), p)

    def test_approval_scope(self):
        p = ActionPolicy()
        for flag in ("operator_confirmed", "approval_pause", "one_off_approved"):
            self.assertEqual(p.decide(("service.start",), **{flag: True}),
                             Decision.WITHOUT_ASKING)
        p = p.with_action("sudo.execute", forbidden=True)
        p = p.with_action("shell.command", ask=False)
        self.assertEqual(p.decide(("shell.command", "sudo.execute"), operator_confirmed=True),
                         Decision.FORBIDDEN)

    def test_invalid_policy(self):
        for value in (None, {}, {"version": True, "actions": {}},
                      {"version": 1, "actions": {"bogus": {"ask": True, "forbidden": False}}},
                      {"version": 1, "actions": {"file.change": {"ask": 1, "forbidden": False}}}):
            with self.assertRaises(ValueError):
                ActionPolicy.from_json(value)

    def test_actual_proxmox_registry_and_read_metadata(self):
        rows = bindings(REGISTRY)
        entries = {v.id: v for v in rows.values()}
        self.assertEqual(classify(entries["proxmox.proxmox_guest_status"]), ())
        power = entries["proxmox.proxmox_guest_power"]
        self.assertEqual(classify(power, {"action": "start"}), ("guest.start",))
        self.assertEqual(classify(power, {"action": "shutdown"}), ("guest.stop",))
        self.assertEqual(classify(entries["proxmox.proxmox_guest_backup"]), ("backup.create",))

    def test_transport_independence_and_unknown_interfaces(self):
        restart = binding("docker", "docker_restart_container")
        self.assertEqual(classify(restart), ("container.restart",))
        self.assertEqual(classify(replace(restart, legacy_name="api_write", generic=False)),
                         ("container.restart",))
        self.assertEqual(classify(binding("compose", "compose_restart_service")),
                         ("container.restart",))
        self.assertEqual(classify(binding("compose", "compose_change_service_running"),
                                  {"action": "stop"}), ("container.stop",))
        self.assertEqual(classify(binding("external-mcp", "call")), ("external.mcp",))
        self.assertEqual(classify(binding("some-api", "anything")), ("external.api",))
        self.assertEqual(classify(binding("some-api", "read", True)), ())
        self.assertEqual(classify(binding("self-update", "submit")), ())
        self.assertEqual(classify(binding("host-agent", "observation_start")), ())

    def test_raw_shell_never_keyword_classified(self):
        for module, resource in (("host-agent", "guest_exec"), ("host-agent", "host_exec"),
                                 ("docker", "docker_exec_container")):
            b = binding(module, resource)
            self.assertEqual(classify(b, {"argv": ["systemctl", "status", "x"]}),
                             ("shell.command",))
            self.assertEqual(classify(b, {"argv": ["/usr/bin/sudo", "systemctl", "restart", "x"]}),
                             ("shell.command", "sudo.execute"))
            self.assertEqual(classify(b, {"argv": ["sh", "-c", "sudo reboot"]}),
                             ("shell.command",))
        self.assertIn("shell.script", ACTIONS)


if __name__ == "__main__":
    unittest.main()
