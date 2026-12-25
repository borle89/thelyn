"""Outbound health uses the existing read operation and never falls back to SSH."""
from unittest import TestCase
from unittest.mock import patch

from homelab_commander import host_client


class OutboundHealthTest(TestCase):
    @patch.object(host_client, "_managed_read")
    @patch.object(host_client, "_call")
    @patch.object(host_client, "_gateway_call")
    @patch.object(host_client, "_configured_agent_links", return_value={"new": "agent-id"})
    def test_outbound_health_uses_only_gateway(self, links, gateway, ssh, managed):
        gateway.return_value = {"status": "ok", "protocol": 1}
        self.assertEqual(host_client.health("new"), {"target": "new", **gateway.return_value})
        gateway.assert_called_once_with("agent-id", {"operation": "health"})
        ssh.assert_not_called()
        managed.assert_not_called()
        gateway.side_effect = host_client.HostClientError("Agent not connected")
        with self.assertRaisesRegex(host_client.HostClientError, "Agent not connected"):
            host_client.health("new")
        ssh.assert_not_called()
        managed.assert_not_called()

    @patch.object(host_client, "_managed_profiles", return_value={})
    @patch.object(host_client, "_call", return_value={"status": "ok", "protocol": 1})
    @patch.object(host_client, "_configured_agent_links", return_value={})
    def test_unlinked_health_keeps_ssh_route(self, links, ssh, managed):
        self.assertEqual(host_client.health("legacy")["status"], "ok")
        ssh.assert_called_once_with("legacy", {"operation": "health"})
