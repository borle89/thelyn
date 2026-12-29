"""Regression tests for bounded managed SSH host/guest execution replies."""

from contextlib import contextmanager
import io
import json
import sys
import unittest
from unittest.mock import patch

from homelab_commander import host_client
from homelab_commander.host_error_catalog import classify_host_error
from homelab_commander.api_tools import api_tools
from homelab_commander.server import Server
from homelab_commander.tools import Tool


@contextmanager
def local_exchange_peer(script):
    """Run the actual subprocess/pipe exchange with a disposable local peer."""
    with (
        patch.object(host_client, "_managed_profiles", return_value={"ssh": {}}),
        patch.object(host_client, "_resolve_outbound", return_value=None),
        patch.object(host_client, "_managed_argv", return_value=[sys.executable, "-c", script]),
        patch.object(host_client, "_exchange", wraps=host_client._exchange) as exchange,
    ):
        yield exchange


class ManagedSSHCommandReplyTests(unittest.TestCase):
    def assert_oversized(self, command, exchange):
        with self.assertRaises(host_client.HostClientError) as caught:
            command()
        self.assertEqual(str(caught.exception), host_client._COMMAND_REPLY_TOO_LARGE)
        code, details = classify_host_error(str(caught.exception))
        self.assertEqual(code, "-t/CON/006")
        self.assertEqual(details, {
            "reason": "command_reply_too_large",
            "recommended_action": "inspect_before_retry",
            "action_outcome": "unknown",
            "transport": "ssh",
        })
        exchange.assert_called_once()

    def test_managed_host_and_lxc_return_large_output_and_real_exit_status(self):
        for command in (
            lambda: host_client.host_exec("ssh", ["fixture"]),
            lambda: host_client.guest_exec("ssh", "lxc", 103, ["fixture"]),
        ):
            with self.subTest(command=command), local_exchange_peer(
                                'import sys; sys.stdout.buffer.write(b"A"*32768 + %r)'
                % b"\n__COMMANDER_GUEST_EXIT__=7\n"
            ) as exchange:
                result = command()
                self.assertEqual(result["output"], "A" * 32768)
                self.assertEqual(result["exit_code"], 7)
                self.assertTrue(result["output_merged"])
                exchange.assert_called_once()
                self.assertEqual(exchange.call_args.kwargs["max_reply"], host_client._MAX_COMMAND_REPLY)

    def test_qemu_preserves_both_escaped_streams_and_exit_status(self):
        # JSON may expand each input byte to six bytes. Two 16 KiB streams
        # deliberately require far more than the old 8 KiB raw reply ceiling.
        script = (
            'import json; print(json.dumps({"exited": 1, "exitcode": 19, '
            '"out-data": "\\x01"*16384, "err-data": "\\x02"*16384}))'
        )
        with local_exchange_peer(script) as exchange:
            result = host_client.guest_exec("ssh", "qemu", 103, ["fixture"])
            self.assertEqual(result["stdout"], "\x01" * 16384)
            self.assertEqual(result["stderr"], "\x02" * 16384)
            self.assertEqual(result["exit_code"], 19)
            self.assertIsNone(result["signal"])
            exchange.assert_called_once()

    def test_exact_raw_reply_boundary_for_managed_host_and_lxc(self):
        marker = b"\n__COMMANDER_GUEST_EXIT__=0\n"
        count = host_client._MAX_COMMAND_REPLY - len(marker)
        for command in (
            lambda: host_client.host_exec("ssh", ["fixture"]),
            lambda: host_client.guest_exec("ssh", "lxc", 103, ["fixture"]),
        ):
            script = 'import sys; sys.stdout.buffer.write(b"A"*%d + %r)'
            with local_exchange_peer(script % (count, marker)) as exchange:
                result = command()
                self.assertEqual(len(result["output"]), count)
                self.assertEqual(result["exit_code"], 0)
                exchange.assert_called_once()
            with local_exchange_peer(script % (count + 1, marker)) as exchange:
                self.assert_oversized(command, exchange)

    def test_qemu_rejects_oversized_reply_before_parsing_without_retry(self):
        script = (
            'import json; print(json.dumps({"exited": 1, "exitcode": 0, '
            '"out-data": "A"*%d}))' % host_client._MAX_COMMAND_REPLY
        )
        with local_exchange_peer(script) as exchange:
            self.assert_oversized(
                lambda: host_client.guest_exec("ssh", "qemu", 103, ["fixture"]), exchange
            )

    def test_typed_exchange_retains_existing_small_budget(self):
        script = 'import sys; sys.stdout.buffer.write(b"A"*%d)'
        count = host_client._MAX_REPLY
        self.assertEqual(
            len(host_client._exchange([sys.executable, "-c", script % count], b"", decode=False)),
            count,
        )
        with self.assertRaises(ValueError):
            host_client._exchange([sys.executable, "-c", script % (count + 1)], b"", decode=False)
        # Guest journal remains a typed operation using the legacy budget.
        with local_exchange_peer(script % (count + 1)) as exchange:
            with self.assertRaisesRegex(host_client.HostClientError, "Guest journal response not confirmed"):
                host_client.guest_logs("ssh", "lxc", 103)
            self.assertNotIn("max_reply", exchange.call_args.kwargs)

    def test_other_exchange_errors_remain_unconfirmed_not_oversized(self):
        with (
            patch.object(host_client, "_managed_profiles", return_value={"ssh": {}}),
            patch.object(host_client, "_managed_argv", return_value=["ssh"]),
            patch.object(host_client, "_exchange", side_effect=ValueError("private")) as exchange,
        ):
            with self.assertRaises(host_client.HostClientError) as caught:
                host_client.guest_exec("ssh", "qemu", 103, ["fixture"])
            code, details = classify_host_error(str(caught.exception))
            self.assertEqual(code, "-t/CON/006")
            self.assertEqual(details["reason"], "response_unconfirmed")
            self.assertEqual(details["action_outcome"], "unknown")
            exchange.assert_called_once()
            self.assertNotIn("private", str(caught.exception))

    def test_public_mcp_entry_reports_large_success_and_typed_oversize(self):
        with patch.object(host_client, "_managed_profiles", return_value={"ssh": {}}):
            provider = host_client.host_agent_api_operations()
        registry = {tool.name: tool for tool in api_tools(Tool, {"host-agent": provider})}
        log = io.StringIO()
        server = Server(policy=None, registry=registry, audit=log, local_tools=frozenset(registry),
                        local_writes=frozenset(registry))
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                       "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "fixture", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def call(rid):
            return server.handle({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                                  "params": {"name": "operation_execute", "arguments": {
                                      "operation": "host-agent.guest_exec",
                                      "parameters": {"target": "ssh", "kind": "qemu", "vmid": 103,
                                                     "argv": ["fixture"]}}}})["result"]

        script = 'import json; print(json.dumps({"exited": 1, "exitcode": 0, "out-data": "A"*%d}))'
        with local_exchange_peer(script % 16384) as exchange:
            result = call(1)
            self.assertFalse(result.get("isError", False), result.get("content"))
            decoded = json.loads(result["content"][0]["text"])
            self.assertEqual(decoded["stdout"], "A" * 16384)
            self.assertEqual(decoded["exit_code"], 0)
            exchange.assert_called_once()
        with local_exchange_peer(script % host_client._MAX_COMMAND_REPLY) as exchange:
            result = call(2)
            self.assertTrue(result["isError"])
            self.assertEqual(result["content"][0]["text"], host_client._COMMAND_REPLY_TOO_LARGE)
            error = result["structuredContent"]["error"]
            self.assertEqual(error["code"], "-t/CON/006")
            self.assertEqual(error["details"]["reason"], "command_reply_too_large")
            self.assertEqual(error["details"]["action_outcome"], "unknown")
            self.assertEqual(error["details"]["recommended_action"], "inspect_before_retry")
            self.assertIn("command_reply_too_large", log.getvalue())
            self.assertNotIn("A" * 50, json.dumps(result) + log.getvalue())
            exchange.assert_called_once()
