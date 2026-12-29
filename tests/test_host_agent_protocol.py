import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from homelab_commander import host_agent as agent


class AgentProtocolTest(unittest.TestCase):
    def test_information_operations_are_fixed_and_independent_of_systemd(self):
        with patch.object(agent, "_systemctl") as runner:
            self.assertEqual(agent.dispatch({"operation": "health"}), {"status": "ok", "protocol": 1})
            self.assertEqual(agent.dispatch({"operation": "version"}),
                             {"agent": "homelab-commander-host-agent", "version": "0.1.0", "protocol": 1})
            for operation in ("health", "version"):
                with self.assertRaises(agent.AgentError):
                    agent.dispatch({"operation": operation, "command": "ignored"})
            runner.assert_not_called()

    def test_existing_status_is_only_a_read(self):
        with patch.object(agent, "_systemctl", return_value="LoadState=loaded\nActiveState=active\nSubState=running\n") as call:
            result = agent.dispatch({"operation": "service", "unit": "example.service", "action": "status"})
        call.assert_called_once_with("show", "--property=LoadState", "--property=ActiveState",
                                     "--property=SubState", "--", "example.service")
        self.assertEqual(result, {"unit": "example.service", "LoadState": "loaded",
                                  "ActiveState": "active", "SubState": "running"})

    def test_container_style_launcher_and_request_limit(self):
        script = Path(agent.__file__).resolve()
        for raw, code, payload in (
            (b'{"operation":"health"}', 0, {"result": {"status": "ok", "protocol": 1}}),
            (b'{"operation":"version"}', 0, {"result": {"agent": "homelab-commander-host-agent",
                                                        "version": "0.1.0", "protocol": 1}}),
            (b'{"operation":"health"}' + b" " * 8192, 1, {"error": "host-agent request too large"}),
            (b'{invalid', 1, {"error": "invalid host-agent request"}),
        ):
            with self.subTest(case=payload):
                completed = subprocess.run([sys.executable, "-I", "-B", str(script)], input=raw,
                                           capture_output=True, timeout=5, check=False)
                self.assertEqual(completed.returncode, code)
                self.assertEqual(json.loads(completed.stdout), payload)
                self.assertEqual(completed.stderr, b"")


class ManagedSSHTest(unittest.TestCase):
    def test_strict_pin_and_per_alias_keys(self):
        import shutil
        import tempfile
        from homelab_commander import host_client as client

        if shutil.which("ssh-keygen") is None:
            self.skipTest("local OpenSSH client required")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "state"
            with patch.object(client, "_verified_host_key", side_effect=client.HostClientError("mismatch")):
                with self.assertRaises(client.HostClientError):
                    client._prepare_managed(root, "first", "192.0.2.1", "operator", 282, "bad")
            self.assertFalse((root / "first").exists())
            with patch.object(client, "_verified_host_key", return_value=b"ssh-ed25519 TEST\n"):
                cli = client._prepare_managed(root, "first", "192.0.2.1", "operator", 282, "pin")
                client._prepare_managed(root, "second", "192.0.2.1", "operator", 282, "pin")
                with self.assertRaises(client.HostClientError):
                    client._prepare_managed(root, "first", "192.0.2.1", "operator", 22, "pin")
            self.assertIn("ssh-ed25519", cli)
            self.assertNotIn("PRIVATE KEY", cli)
            self.assertEqual((root / "first" / "identity").stat().st_mode & 0o777, 0o600)
            self.assertNotEqual(
                (root / "first" / "identity.pub").read_text().split()[1],
                (root / "second" / "identity.pub").read_text().split()[1],
            )
            p = client._managed_profiles({client._MANAGED_ENV: str(root)})
            with patch.object(client, "_exchange", return_value=b"operator\n") as ssh:
                self.assertEqual(client._managed_read("first", p["first"], "health"),
                                 {"target": "first", "status": "ok", "transport": "ssh"})
                argv = ssh.call_args.args[0]
                self.assertIn("StrictHostKeyChecking=yes", argv)
                self.assertIn("IdentityAgent=none", argv)
                self.assertIn("282", argv)
                self.assertEqual(argv[-1], "id -un")

    def test_managed_ssh_does_not_accept_free_form_commands(self):
        from homelab_commander import host_client as client

        with patch.object(client, "_exchange") as ssh:
            with self.assertRaises(client.HostClientError):
                client._managed_read("first", {}, "shell", "whoami")
            with self.assertRaises(client.HostClientError):
                client._managed_read("first", {}, "service_status", "test.service;whoami")
            ssh.assert_not_called()


    def test_generic_managed_ssh_onboarding(self):
        import tempfile
        from homelab_commander import host_client as client
        from homelab_commander.api_tools import api_tools, configured_api_providers
        from homelab_commander.tools import Tool

        self.assertNotIn("ssh", configured_api_providers({}, infrastructure=False))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "not-yet-created"
            env = {client._MANAGED_ENV: str(root)}
            providers = configured_api_providers(env, infrastructure=False)
            self.assertFalse(root.exists())
            catalog, read, write = api_tools(Tool, providers)
            resources = json.loads(catalog.handler({"provider": "ssh"}))["providers"]["ssh"]
            self.assertEqual(set(resources["write"]), {"prepare", "revoke"})
            self.assertEqual(set(resources["read"]), {"test", "list"})
            self.assertTrue(read.read_only)
            self.assertFalse(write.read_only)

            pin = "SHA256:" + "A" * 43
            prepare = {"provider": "ssh", "resource": "prepare", "parameters": {
                "target": "first", "host": "192.0.2.1", "port": 282, "user": "operator", "fingerprint": pin,
            }}
            self.assertTrue(write.validate_arguments(prepare))
            self.assertFalse(read.validate_arguments(prepare))
            for bad in ({"fingerprint": "bad"}, {"port": True}, {"command": "ignored"}):
                self.assertFalse(write.validate_arguments({
                    **prepare, "parameters": {**prepare["parameters"], **bad},
                }))
            with patch.object(client, "_prepare_managed", return_value="public install command") as handler:
                self.assertEqual(json.loads(write.handler(prepare)),
                                 {"target": "first", "install_command": "public install command"})
                handler.assert_called_once_with(root, "first", "192.0.2.1", "operator", 282, pin)

            test = {"provider": "ssh", "resource": "test", "parameters": {"target": "first"}}
            self.assertTrue(read.validate_arguments(test))
            self.assertFalse(write.validate_arguments(test))
            with patch.object(client, "_managed_profiles", return_value={"first": {"user": "operator"}}), \
                 patch.object(client, "_managed_read", return_value={"target": "first", "status": "ok",
                                                                      "transport": "ssh"}) as handler:
                self.assertEqual(json.loads(read.handler(test)),
                                 {"target": "first", "status": "ok", "transport": "ssh"})
                handler.assert_called_once_with("first", {"user": "operator"}, "health")
                with self.assertRaises(client.HostClientError):
                    read.handler({**test, "parameters": {"target": "not-configured"}})
                self.assertEqual(handler.call_count, 1)


class GuestExecTest(unittest.TestCase):
    managed = {"pve": {"host": "192.0.2.1", "port": 282, "user": "operator",
                       "directory": Path("/unused/test-ssh-state/pve")}}

    def test_lxc_preserves_argv_and_reports_nonzero_exit(self):
        import shlex
        from homelab_commander import host_client as client

        argument = "a b; 'literal' $(printf unexpected)"
        argv = ["/bin/sh", "-c", 'printf "%s" "$1"; printf " stderr" >&2; exit 7',
                "fixture", argument]

        def fixture(ssh_argv, stdin, *, decode, max_reply):
            self.assertEqual(max_reply, client._MAX_COMMAND_REPLY)
            self.assertEqual(stdin, b"")
            self.assertFalse(decode)
            self.assertIn("StrictHostKeyChecking=yes", ssh_argv)
            self.assertIn("HostKeyAlias=commander-pve", ssh_argv)
            self.assertIn("282", ssh_argv)
            requested = shlex.split(ssh_argv[-1])
            self.assertEqual(requested[:4], ["pct", "exec", "101", "--"])
            self.assertEqual(requested[-len(argv):], argv)
            return subprocess.check_output(requested[4:])

        with (patch.object(client, "_managed_profiles", return_value=self.managed),
              patch.object(client, "_exchange", side_effect=fixture) as transport):
            result = client.guest_exec("pve", "lxc", 101, argv)
        transport.assert_called_once()
        self.assertEqual(result, {"target": "pve", "kind": "lxc", "vmid": 101,
                                  "exit_code": 7, "output": argument + " stderr",
                                  "output_merged": True})

    def test_qemu_preserves_argv_and_returns_agent_result(self):
        import shlex
        from homelab_commander import host_client as client

        argv = ["/unlisted/guest-program", "--option", "a; b", "", "two words"]
        fixture = json.dumps({"exited": 1, "exitcode": 19, "out-data": "hello",
                              "err-data": "guest warning"}).encode()
        with (patch.object(client, "_managed_profiles", return_value=self.managed),
              patch.object(client, "_exchange", return_value=fixture) as transport):
            result = client.guest_exec("pve", "qemu", 102, argv)
        cmd, request = transport.call_args.args
        self.assertEqual(request, b"")
        self.assertEqual(shlex.split(cmd[-1]), ["qm", "guest", "exec", "102", "--synchronous",
                                                  "1", "--timeout", "15", "--", *argv])
        self.assertEqual(result, {"target": "pve", "kind": "qemu", "vmid": 102, "exit_code": 19,
                                  "signal": None, "stdout": "hello", "stderr": "guest warning"})
        self.assertEqual(client._qemu_exec_result(b'{"exited":1,"signal":15}'),
                         {"exit_code": None, "signal": 15, "stdout": "", "stderr": ""})

    def test_invalid_identity_and_unconfirmed_execution_do_not_retry(self):
        from homelab_commander import host_client as client

        with (patch.object(client, "_managed_profiles", return_value=self.managed),
              patch.object(client, "_exchange") as transport):
            for target, kind, vmid, argv in (
                ("unknown", "lxc", 101, ["id"]),
                ("pve", "host", 101, ["id"]),
                ("pve", "lxc", True, ["id"]),
                ("pve", "lxc", 101, "id"),
                ("pve", "lxc", 101, []),
                ("pve", "lxc", 101, [""]),
                ("pve", "lxc", 101, ["cat", "a\0b"]),
            ):
                with self.subTest(target=target, kind=kind, vmid=vmid, argv=argv):
                    with self.assertRaises(client.HostClientError):
                        client.guest_exec(target, kind, vmid, argv)
            transport.assert_not_called()

        for kind, reply in (("lxc", b"no completion marker"),
                            ("qemu", b'{"pid":42}'),
                            ("qemu", b'{"exited":1,"exitcode":0,"out-truncated":1}'),
                            ("lxc", TimeoutError("private diagnostic detail"))):
            with (self.subTest(kind=kind, reply=reply),
                  patch.object(client, "_managed_profiles", return_value=self.managed),
                  patch.object(client, "_exchange", side_effect=[reply]) as transport):
                with self.assertRaisesRegex(client.HostClientError, "inspect before retrying"):
                    client.guest_exec("pve", kind, 101, ["id"])
                transport.assert_called_once()

    def test_public_binding_is_execute_only_and_tools_remain_six(self):
        from homelab_commander import host_client as client
        from homelab_commander.api_tools import api_tools, bindings, public_tools
        from homelab_commander.tools import Tool

        with patch.object(client, "_managed_profiles", return_value={}):
            self.assertNotIn("write", client.host_agent_api_operations())

        with patch.object(client, "_managed_profiles", return_value=self.managed):
            provider = client.host_agent_api_operations()
        self.assertNotIn("guest_exec", {op[0] for op in provider["read"]})
        self.assertIn("guest_logs", {op[0] for op in provider["read"]})
        self.assertEqual({op[0] for op in provider["write"]}, {"guest_exec", "host_exec", "file_write", "package_job"})
        tools = {t.name: t for t in api_tools(Tool, {"host-agent": provider})}
        routes = bindings(tools)
        route = routes[("operation_execute", "host-agent.guest_exec")]
        self.assertFalse(route.read_only)
        self.assertNotIn(("operation_query", "host-agent.guest_exec"), routes)
        self.assertFalse(routes[("operation_execute", "host-agent.host_exec")].read_only)
        self.assertNotIn(("operation_query", "host-agent.host_exec"), routes)
        self.assertEqual({tool["name"] for tool in public_tools()},
                         {"operation_discover", "operation_query", "operation_execute",
                          "operation_job", "operation_transfer", "operation_configure"})
        params = {"target": "pve", "kind": "lxc", "vmid": 101, "argv": ["/any/guest-program"]}
        canonical = route.canonical(params)
        self.assertTrue(tools["api_write"].validate_arguments(canonical))
        self.assertFalse(tools["api_read"].validate_arguments(canonical))
        with patch.object(client, "_guest_exchange", return_value=b"ok\n__COMMANDER_GUEST_EXIT__=0\n"):
            with patch.object(client, "_managed_profiles", return_value=self.managed):
                self.assertEqual(json.loads(tools["api_write"].handler(canonical))["output"], "ok")

    def test_direct_host_argv_and_exit_response(self):
        import shlex
        from homelab_commander import host_client as client

        argument = "literal ; and ' quotes"
        argv = ["sh", "-c", 'printf "%s" "$1"; exit 23', "probe", argument]

        def fixture(ssh_argv, request, *, decode, max_reply):
            self.assertEqual(max_reply, client._MAX_COMMAND_REPLY)
            self.assertEqual(request, b"")
            self.assertFalse(decode)
            self.assertIn("StrictHostKeyChecking=yes", ssh_argv)
            self.assertIn("HostKeyAlias=commander-pve", ssh_argv)
            command = shlex.split(ssh_argv[-1])
            self.assertEqual(command[-len(argv):], argv)
            return subprocess.check_output(command)

        with (patch.object(client, "_managed_profiles", return_value=self.managed),
              patch.object(client, "_exchange", side_effect=fixture) as transport):
            self.assertEqual(client.host_exec("pve", argv), {
                "target": "pve", "exit_code": 23, "output": argument, "output_merged": True})
            with self.assertRaises(client.HostClientError):
                client.host_exec("unknown", argv)
            transport.assert_called_once()

    def test_host_agent_passes_new_systemctl_verb_without_command_list(self):
        with (patch.object(agent, "_systemctl") as runner,
              patch.object(agent, "_status", return_value={"unit": "example.service"})):
            result = agent.dispatch({"operation": "service", "unit": "example.service", "action": "enable"})
        self.assertEqual(result["unit"], "example.service")
        runner.assert_called_once_with("enable", "--", "example.service")
