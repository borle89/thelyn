import unittest
from unittest.mock import patch

from homelab_commander import host_client


class TunePackageCheckTests(unittest.TestCase):
    def test_native_cached_package_check_uses_existing_gateway(self):
        report = {"status": "checked_cached", "manager": "apt", "metadata": "local_cache",
                  "packages": [{"name": "openssl", "installed_version": "1", "available_version": "2"}],
                  "truncated": False}
        with patch.object(host_client, "_configured_agent_links", return_value={"box": "agent"}), \
             patch.object(host_client, "_gateway_call", return_value=report) as gateway:
            host_client._agent_operation({"operation": "package_check"})
            result = host_client.package_check("box")
            gateway.assert_called_once_with("agent", {"operation": "package_check"})
            assert result == {"target": "box", **report}
            operations = host_client.host_agent_api_operations()
            assert "package_check" in [entry[0] for entry in operations["read"]]
            assert "package_check" not in [entry[0] for entry in operations["write"]]


    def test_cached_package_check_unavailable_is_not_current_and_no_ssh_fallback(self):
        with patch.object(host_client, "_configured_agent_links", return_value={"box": "agent"}), \
             patch.object(host_client, "_gateway_call", side_effect=host_client.HostClientError("Agent not connected")), \
             patch.object(host_client, "_call") as ssh:
            assert host_client.package_check("box")["status"] == "unavailable"
            assert host_client.package_check("other")["status"] == "unsupported"
            ssh.assert_not_called()

    def test_existing_agent_without_native_check_is_unsupported(self):
        with patch.object(host_client, "_configured_agent_links", return_value={"box": "agent"}), \
             patch.object(host_client, "_gateway_call", side_effect=host_client.HostClientError(
                 "Installed agent does not support native package checks")):
            self.assertEqual(host_client.package_check("box")["status"], "unsupported")
