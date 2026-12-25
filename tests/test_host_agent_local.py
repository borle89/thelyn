import unittest
from unittest.mock import call, patch

from homelab_commander import host_agent as agent

READBACK = "LoadState=loaded\nActiveState=active\nSubState=running\n"


class HostAgentTest(unittest.TestCase):
    def test_service_restart_returns_exact_unit_readback(self):
        with patch.object(agent, "_systemctl", side_effect=["", READBACK]) as run:
            result = agent.dispatch({"operation": "service", "unit": "example.service", "action": "restart"})
        self.assertEqual(result["ActiveState"], "active")
        self.assertEqual(run.call_args_list, [
            call("restart", "--", "example.service"),
            call("show", "--property=LoadState", "--property=ActiveState", "--property=SubState", "--", "example.service"),
        ])

    def test_malformed_verb_or_unit_is_never_executed(self):
        with patch.object(agent, "_systemctl") as run:
            for unit, action in (("--anything.service", "start"), ("other.timer", "stop"),
                                 ("one*.service", "start"), ("one.service", "--help"),
                                 ("one.service", "start --no-block")):
                with self.assertRaises(agent.AgentError):
                    agent.service(unit, action)
        run.assert_not_called()

    def test_readback_does_not_claim_a_service_stopped_when_it_did_not(self):
        with patch.object(agent, "_systemctl", side_effect=["", READBACK]):
            with self.assertRaisesRegex(agent.AgentError, "did not confirm"):
                agent.service("example.service", "stop")
