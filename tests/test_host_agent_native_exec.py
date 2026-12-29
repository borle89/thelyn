"""Native command routing and contract checks; no command or Agent ACL is added."""
import base64
import shlex
import unittest
from unittest.mock import patch

from homelab_commander import host_client


def report(**changes):
    return {"status": "exited", "exit_code": 7, "signal": None,
            "stdout_base64": base64.b64encode(b"out\n").decode(),
            "stderr_base64": base64.b64encode(b"err\n").decode(),
            "stdout_truncated": False, "stderr_truncated": False, "failure": None,
            **changes}


class NativeHostExecTest(unittest.TestCase):
    @patch.object(host_client, "_managed_profiles")
    @patch.object(host_client, "_exchange")
    @patch.object(host_client, "_call")
    @patch.object(host_client, "_gateway_call")
    @patch.object(host_client, "_configured_agent_links", return_value={"native": "native-id"})
    def test_native_target_uses_only_existing_gateway(self, links, gateway, ssh, exchange, managed):
        gateway.return_value = report()
        result = host_client.host_exec("native", shell="printf x | cat; exit 7", cwd="/tmp",
                                       env={"FIXTURE": "hello; literal"}, timeout_seconds=5)
        gateway.assert_called_once_with("native-id", {"operation": "host_exec", "argv": ["/bin/sh", "-c", "printf x | cat; exit 7"],
                                                      "cwd": "/tmp", "env": {"FIXTURE": "hello; literal"}, "timeout_seconds": 5})
        self.assertEqual(result, {"target": "native", "transport": "outbound-agent",
                                 "status": "exited", "exit_code": 7, "signal": None, "failure": None,
                                 "stdout": "out\n", "stderr": "err\n", "stdout_truncated": False, "stderr_truncated": False})
        ssh.assert_not_called()
        exchange.assert_not_called()
        managed.assert_not_called()
        gateway.side_effect = host_client.HostClientError("Agent not connected")
        with self.assertRaisesRegex(host_client.HostClientError, "Agent not connected"):
            host_client.host_exec("native", ["echo", "x"])
        ssh.assert_not_called()
        exchange.assert_not_called()

    def test_transport_fields_only_and_malformed_completion(self):
        for bad in ({"target": "native", "argv": [], "shell": "echo x"},
                    {"target": "native", "argv": ["echo", None]},
                    {"target": "native", "argv": ["echo"], "env": {"X=Y": "x"}},
                    {"target": "native", "argv": ["echo"], "cwd": 1},
                    {"target": "native", "argv": ["echo"], "timeout_seconds": True}):
            self.assertFalse(host_client._valid_host_exec(bad))
        for args in ({"target": "native", "argv": ["/bin/sh", "-c", "printf x | cat"]},
                     {"target": "native", "shell": "printf x | cat; exit 7"},
                     {"target": "native", "argv": ["arbitrary name"], "env": {"nonstandard key": "x"}}):
            self.assertTrue(host_client._valid_host_exec(args))
        self.assertFalse(host_client._is_native_exec({"operation": "host_exec", "argv": ["echo", "x" * 65000]}))
        for bad in (report(status="timed_out"), report(stdout_base64="invalid"),
                    report(stdout_truncated=True), report(signal=9)):
            with self.assertRaisesRegex(host_client.HostClientError, "outcome not confirmed"):
                host_client._native_exec_result(bad)
        timeout = host_client._native_exec_result(report(status="timed_out", exit_code=None, signal=9,
                                                         failure="execution_timeout"))
        self.assertEqual(timeout["status"], "timed_out")
        self.assertIsNone(timeout["exit_code"])

    def test_managed_ssh_keeps_argv_safely_positional_and_merged_output(self):
        with patch.object(host_client, "_resolve_outbound", return_value=None), \
                patch.object(host_client, "_managed_profiles", return_value={"ssh": {}}), \
                patch.object(host_client, "_managed_argv", return_value=["ssh"]) as managed, \
                patch.object(host_client, "_exchange", return_value=b"x\n__COMMANDER_GUEST_EXIT__=5\n") as exchange:
            result = host_client.host_exec("ssh", ["printf", "a; b"], cwd="/x y",
                                           env={"V": "literal; x"}, timeout_seconds=5)
        self.assertEqual(result, {"target": "ssh", "exit_code": 5, "output": "x", "output_merged": True})
        command = shlex.split(managed.call_args.args[2])
        self.assertEqual(command[-6:], ["/x y", "env", "--", "V=literal; x", "printf", "a; b"])
        exchange.assert_called_once_with(["ssh"], b"", decode=False, max_reply=host_client._MAX_COMMAND_REPLY, timeout=5)
