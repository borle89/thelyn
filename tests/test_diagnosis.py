"""Read-only diagnosis fixtures, with no live Docker connection."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from homelab_commander.compose import ONEOFF, PROJECT, SERVICE
from homelab_commander.diagnosis import diagnosis_api_operations
from homelab_commander.docker import DOCKER_TARGETS_ENV, Docker, DockerError


ID = "a" * 64
UNRELATED = "b" * 64
TARGET = "engine-east"
SERVICE_NAME = "example"
PROJECT_NAME = "private-fixture-project"
CONFIG = {
    TARGET: {"socket": "/tmp/dummy.sock", "compose_project": PROJECT_NAME},
    "no-compose": {"socket": "/tmp/other-dummy.sock"},
}
ENV = {DOCKER_TARGETS_ENV: "/tmp/targets-fixture.json"}


class DiagnosisTests(unittest.TestCase):
    def provider(self):
        with patch("homelab_commander.diagnosis.read_docker_targets", return_value=CONFIG):
            return diagnosis_api_operations(ENV)

    def responses(self, *, status="running", health="healthy", fail_inventory=False, fail_logs=False):
        paths = []

        def docker_request(_client, method, path, *_args, **_kwargs):
            self.assertEqual(method, "GET")
            paths.append(path)
            if path == "/version":
                return {"ApiVersion": "1.47", "Version": "28.test"}
            if path == "/info":
                return {"Containers": 2}
            if path.startswith("/containers/json?"):
                if fail_inventory:
                    raise DockerError("fixture secret must not escape error")
                query = parse_qs(urlsplit(path).query)
                self.assertIn(PROJECT_NAME, query["filters"][0])
                return [
                    {"Id": ID, "State": status, "Labels": {
                        PROJECT: PROJECT_NAME, SERVICE: SERVICE_NAME, ONEOFF: "False"}},
                    {"Id": UNRELATED, "State": "running", "Labels": {
                        PROJECT: "separate", SERVICE: SERVICE_NAME, ONEOFF: "False"}},
                ]
            if path == f"/containers/{ID}/json":
                return {"Id": ID, "Name": "/fixture", "Config": {"Tty": True, "Env": ["FIXTURE_SECRET=yes"]},
                        "State": {"Status": status, "Running": status == "running",
                                  "Health": {"Status": health}}}
            if path.startswith(f"/containers/{ID}/logs?"):
                self.assertIn("tail=20", path)
                if fail_logs:
                    raise DockerError("fixture secret must not escape output failure")
                return b"fixture application output\nfixture-secret-value\n"
            self.fail(f"unexpected backend access: {path!r}")

        return paths, docker_request

    def test_used_provider_is_read_only_scoped_and_human_readable(self):
        provider = self.provider()
        self.assertEqual(set(provider), {"read"})
        resource, _, invoke, required, optional, validate = provider["read"][0]
        self.assertEqual(resource, "compose_service")
        self.assertEqual(required["target"]["enum"], [TARGET])
        self.assertEqual(optional, {})
        request = {"target": TARGET, "service": SERVICE_NAME}
        self.assertTrue(validate(request))
        for bad in ({"url": "https://not-configured.invalid"}, {"target": "no-compose"},
                    {"command": "ignored"}, {"service": "../unexpected"}):
            self.assertFalse(validate({**request, **bad}))

        calls, backend = self.responses()
        with patch.object(Docker, "_request", autospec=True, side_effect=backend):
            result = invoke(**request)
        self.assertIsNone(result["first_failure"])
        self.assertEqual(result["sampled_replica"], ID)
        checks = {check["check"]: check for check in result["checks"]}
        self.assertEqual([checks[stage]["status"] for stage in ("engine", "service", "health", "logs")],
                         ["works", "works", "works", "works"])
        self.assertEqual(checks["endpoint"]["status"], "not_available")
        self.assertFalse(checks["endpoint"]["checked"])
        self.assertIn("First confirmed failure: none observed", result["report"])
        self.assertIn("Open checks: endpoint", result["report"])
        self.assertNotIn("fixture-secret", repr(result))
        self.assertNotIn("FIXTURE_SECRET", repr(result))
        self.assertNotIn(UNRELATED, repr(calls))

    def test_first_confirmed_failure_is_observed_not_running(self):
        invoke = self.provider()["read"][0][2]
        _, backend = self.responses(status="exited", fail_logs=True)
        with patch.object(Docker, "_request", autospec=True, side_effect=backend):
            result = invoke(TARGET, service=SERVICE_NAME)
        self.assertEqual(result["first_failure"]["check"], "service")
        self.assertIn("1 non-running", result["first_failure"]["evidence"])
        self.assertIn("Open checks: health, logs, endpoint", result["report"])
        self.assertNotIn("fixture secret", result["report"])

    def test_unconfirmed_service_does_not_invent_failure_or_probe_replica(self):
        invoke = self.provider()["read"][0][2]
        calls, backend = self.responses(fail_inventory=True)
        with patch.object(Docker, "_request", autospec=True, side_effect=backend):
            result = invoke(TARGET, service=SERVICE_NAME)
        self.assertIsNone(result["first_failure"])
        self.assertIsNone(result["sampled_replica"])
        self.assertEqual(len(calls), 3)
        self.assertIn("Open checks: service, health, logs, endpoint", result["report"])
        self.assertNotIn("fixture secret", result["report"])

    def test_not_registered_without_existing_compose_configuration(self):
        self.assertEqual([o[0] for o in diagnosis_api_operations({})["read"]], ["commander"])
        with patch("homelab_commander.diagnosis.read_docker_targets",
                   return_value={"docker-only": {"socket": "/tmp/dummy.sock"}}):
            self.assertNotIn("compose_service", {o[0] for o in diagnosis_api_operations(ENV)["read"]})


class JournalDiagnosticsTests(unittest.TestCase):
    def test_managed_host_logs_are_scoped_and_use_the_existing_pinned_transport(self):
        from homelab_commander import host_client as client

        managed = {"first": {"host": "192.0.2.1", "port": 282, "user": "operator",
                              "directory": Path("/unused/test-ssh-state/first")}}
        with patch.object(client, "_managed_profiles", return_value={}), \
             patch.object(client, "_exchange") as ssh:
            self.assertNotIn("host_logs", {op[0] for op in client.host_agent_api_operations()["read"]})
            with self.assertRaises(client.HostClientError):
                client.host_logs("unconfigured")
            ssh.assert_not_called()

        with patch.object(client, "_managed_profiles", return_value=managed), \
             patch.object(client, "_exchange", return_value=b"fixture journal line\n") as ssh:
            operation = {op[0]: op for op in client.host_agent_api_operations()["read"]}["host_logs"]
            _, _, handler, required, optional, validate = operation
            self.assertEqual(set(required), {"target"})
            self.assertEqual(set(optional), {"unit", "lines", "since_minutes"})
            self.assertTrue(validate({"target": "first"}))
            for invalid in (
                {"unit": "test.service;whoami"}, {"unit": "all*"}, {"lines": True},
                {"lines": 101}, {"since_minutes": -1}, {"command": "ignored"},
            ):
                self.assertFalse(validate({"target": "first", **invalid}))
            for invalid in ({"unit": "test.service;whoami"}, {"lines": 101}, {"since_minutes": -1}):
                with self.assertRaises(client.HostClientError):
                    handler(target="first", **invalid)
            with self.assertRaises(client.HostClientError):
                handler(target="not-configured")
            ssh.assert_not_called()

            self.assertEqual(handler(target="first"),
                             {"target": "first", "unit": None, "logs": "fixture journal line\n"})
            self.assertEqual(ssh.call_args.args[0][-1],
                             "journalctl --no-pager --output=short-iso --lines 20")
            self.assertEqual(handler(target="first", unit="fixture.service", lines=8, since_minutes=15),
                             {"target": "first", "unit": "fixture.service", "logs": "fixture journal line\n"})
            argv, payload = ssh.call_args.args
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("IdentityAgent=none", argv)
            self.assertIn("282", argv)
            self.assertEqual(payload, b"")
            self.assertEqual(ssh.call_args.kwargs, {"decode": False})
            self.assertEqual(argv[-1], "journalctl --no-pager --output=short-iso --lines 8 "
                                       "--unit fixture.service --since '15 minutes ago'")

    def test_managed_host_log_transport_errors_do_not_echo_backend_data(self):
        from homelab_commander import host_client as client

        managed = {"first": {"host": "192.0.2.1", "port": 282, "user": "operator",
                              "directory": Path("/unused/test-ssh-state/first")}}
        with patch.object(client, "_managed_profiles", return_value=managed), \
             patch.object(client, "_exchange", side_effect=ValueError("private fixture response")):
            with self.assertRaisesRegex(client.HostClientError, "^Host journal response not confirmed$"):
                client.host_logs("first")


    def test_guest_logs_selects_fixed_lxc_or_qemu_journal_in_read_catalog(self):
        from homelab_commander import host_client as client

        managed = {"node": {"host": "192.0.2.1", "port": 282, "user": "operator",
                             "directory": Path("/unused/test-ssh-state/node")}}
        raw_lxc = b"lxc fixture\n"
        raw_qga = json.dumps({"exited": 1, "exitcode": 0, "out-data": "qemu fixture\n",
                              "err-data": "not returned", "out-truncated": 0}).encode()
        with patch.object(client, "_managed_profiles", return_value=managed), \
             patch.object(client, "_exchange", side_effect=[raw_lxc, raw_qga]) as ssh:
            resources = client.host_agent_api_operations()
            self.assertEqual(set(resources), {"read", "write"})
            self.assertEqual({op[0] for op in resources["write"]}, {"guest_exec", "host_exec", "file_write", "package_job"})
            catalog = {op[0]: op for op in resources["read"]}
            self.assertIn("host_logs", catalog)
            _, _, handler, required, optional, validate = catalog["guest_logs"]
            self.assertEqual(set(required), {"target", "kind", "vmid"})
            self.assertEqual(set(optional), {"unit", "lines", "since_minutes"})
            base = {"target": "node", "kind": "lxc", "vmid": 101}
            self.assertTrue(validate(base))
            for bad in (
                {"vmid": True}, {"vmid": "101;whoami"}, {"vmid": 99}, {"vmid": 1000000000},
                {"unit": "unit.service;id"}, {"kind": "vm"}, {"command": "ignored"},
                {"target": "../node"}, {"lines": 101}, {"since_minutes": -1},
            ):
                self.assertFalse(validate({**base, **bad}))
                if "command" not in bad:
                    with self.assertRaises(client.HostClientError):
                        handler(**{**base, **bad})
            with self.assertRaises(client.HostClientError):
                handler(**{**base, "target": "not-configured"})
            ssh.assert_not_called()

            self.assertEqual(handler(**base),
                             {**base, "unit": None, "logs": "lxc fixture\n"})
            args = {"target": "node", "kind": "qemu", "vmid": 102, "unit": "fixture.service"}
            self.assertEqual(handler(**args, lines=8, since_minutes=15),
                             {**args, "logs": "qemu fixture\n"})
            expected = (
                "pct exec 101 -- journalctl --no-pager --output=short-iso --lines 20",
                "qm guest exec 102 --synchronous 1 --timeout 15 -- journalctl --no-pager "
                "--output=short-iso --lines 8 --unit fixture.service --since '15 minutes ago'",
            )
            for call, command in zip(ssh.call_args_list, expected, strict=True):
                argv, payload = call.args
                self.assertEqual(argv[-1], command)
                self.assertIn("StrictHostKeyChecking=yes", argv)
                self.assertIn("HostKeyAlias=commander-node", argv)
                self.assertIn("282", argv)
                self.assertEqual(payload, b"")
                self.assertEqual(call.kwargs, {"decode": False})

    def test_qemu_guest_log_errors_never_return_partial_or_host_output(self):
        from homelab_commander import host_client as client

        managed = {"node": {"host": "192.0.2.1", "port": 22, "user": "operator",
                             "directory": Path("/unused/test-ssh-state/node")}}
        cases = (
            (OSError("agent unavailable, internal fixture"), "response not confirmed"),
            (TimeoutError("fixture"), "response not confirmed"),
            (b'{"pid":42}', "did not complete"),
            (b'{"exited":0,"pid":42}', "did not complete"),
            (b'{"exited":1,"exitcode":1,"err-data":"private fixture"}', "command failed"),
            (b'{"exited":1,"signal":15}', "command failed"),
            (b'{"exited":1,"exitcode":0,"out-truncated":1,"out-data":"partial"}', "truncated"),
            (b'{"exited":true,"exitcode":0,"err-truncated":true}', "truncated"),
            (b'{"exited":1,"exitcode":0,"out-data":42}', "Invalid QEMU guest journal"),
            (b'not-json', "Invalid QEMU guest journal"),
        )
        for raw, message in cases:
            with self.subTest(message=message), patch.object(client, "_managed_profiles", return_value=managed), \
                 patch.object(client, "_exchange", side_effect=[raw]) as ssh:
                with self.assertRaisesRegex(client.HostClientError, message):
                    client.guest_logs("node", "qemu", 102)
                ssh.assert_called_once()
                self.assertTrue(ssh.call_args.args[0][-1].startswith("qm guest exec 102 "))
        with patch.object(client, "_managed_profiles", return_value=managed), \
             patch.object(client, "_exchange", return_value=b'{"exited":true,"exitcode":0}'):
            self.assertEqual(client.guest_logs("node", "qemu", 102)["logs"], "")

    def test_guest_log_dispatch_does_not_fall_back_to_host_journal(self):
        from homelab_commander import host_client as client

        managed = {"node": {"host": "192.0.2.1", "port": 22, "user": "operator",
                              "directory": Path("/unused/test-ssh-state/node")}}
        for kind, prefix in (("lxc", "pct exec"), ("qemu", "qm guest exec")):
            with self.subTest(kind=kind), patch.object(client, "_managed_profiles", return_value=managed), \
                 patch.object(client, "_exchange", side_effect=ValueError("private fixture response")) as ssh:
                with self.assertRaisesRegex(client.HostClientError, "^Guest journal response not confirmed$"):
                    client.guest_logs("node", kind, 101)
                ssh.assert_called_once()
                self.assertTrue(ssh.call_args.args[0][-1].startswith(prefix + " 101 "))


class ProxmoxConnectionDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.token = root / "token"
        self.token.write_text("user@pam!reader=synthetic-secret\n")
        self.token.chmod(0o600)
        self.config = root / "proxmox.json"
        self.config.write_text(json.dumps({"url": "https://pve.invalid:8006", "credential_ref": "reader"}))
        self.config.chmod(0o600)
        self.mapping = root / "credentials.json"
        self.mapping.write_text(json.dumps({"credentials": {"reader": str(self.token)}}))
        self.mapping.chmod(0o600)
        self.env = patch.dict(os.environ, HOMELAB_COMMANDER_PROXMOX_CONFIG=str(self.config))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.credentials_env = patch.dict(os.environ, HOMELAB_COMMANDER_CREDENTIALS_CONFIG=str(self.mapping))
        self.credentials_env.start()
        self.addCleanup(self.credentials_env.stop)
        self.addCleanup(self.temp.cleanup)
    def test_connection_status_checks_network_layers_without_credentials(self):
        import ssl
        from homelab_commander.proxmox import connection_status

        with (patch("homelab_commander.proxmox.socket.getaddrinfo") as dns,
              patch("homelab_commander.proxmox.socket.create_connection") as tcp,
              patch("homelab_commander.proxmox._https_context") as tls,
              patch("homelab_commander.proxmox.http.client.HTTPConnection") as factory,
              patch("homelab_commander.credentials.resolve_token") as credentials):
            http = factory.return_value
            http.getresponse.return_value.__enter__.return_value.status = 401
            self.assertEqual(connection_status(),
                             {"stage": "http", "status": "responded", "http_status": 401, "tls_verified": True})
            tls.return_value.wrap_socket.assert_called_once_with(tcp.return_value, server_hostname="pve.invalid")
            http.request.assert_called_once_with("GET", "/api2/json/version")
            tls.return_value.wrap_socket.side_effect = ssl.SSLError("internal detail")
            self.assertEqual(connection_status(), {"stage": "tls", "status": "handshake_failed"})
            tcp.side_effect = TimeoutError()
            self.assertEqual(connection_status(), {"stage": "tcp", "status": "connection_failed"})
            dns.side_effect = OSError("resolver detail")
            self.assertEqual(connection_status(), {"stage": "dns", "status": "name_resolution_failed"})
            credentials.assert_not_called()


class AllSystemsDiagnosisTests(unittest.TestCase):
    def profiles(self):
        from homelab_commander.diagnosis_targets import _endpoint

        site = _endpoint("https://service.invalid/ready")
        return {
            "docker-targets": CONFIG,
            "endpoints": {("compose", TARGET, SERVICE_NAME): site,
                          ("systemd", "node-ssh", "example.service"): site,
                          ("http", "managed-web"): site,
                          ("commander", "local"): site},
            "ssh": {"node-ssh": {"host": "synthetic.invalid", "port": 22}},
            "px": {"pve-a": {"url": "https://pve.invalid"}},
            "vcs": {"vcs-a": {"url": "https://vcs.invalid"}},
            "rest": {"metrics": site},
            "webhooks": {"receiver": site},
        }

    def provider(self):
        c = self.profiles()
        with (patch("homelab_commander.diagnosis.read_docker_targets", return_value=c["docker-targets"]),
              patch("homelab_commander.diagnosis.load_endpoints", return_value=c["endpoints"]),
              patch("homelab_commander.host_client._managed_profiles", return_value=c["ssh"]),
              patch("homelab_commander.proxmox.configured_proxmox_targets", return_value=c["px"]),
              patch("homelab_commander.gitea.configured_gitea_targets", return_value=c["vcs"]),
              patch("homelab_commander.diagnosis.rest_endpoints", return_value=c["rest"]),
              patch("homelab_commander.diagnosis.webhook_endpoints", return_value=c["webhooks"])):
            return diagnosis_api_operations(
                {**ENV, "HOMELAB_COMMANDER_SSH_STATE": "/tmp"},
                self_update={"read": [("status", "", lambda: {"status": "healthy"})]}, inbound=True,
            )

    def test_registered_matrix_and_immutable_endpoint_arguments(self):
        rows = {op[0]: op for op in self.provider()["read"]}
        self.assertEqual(set(rows), {"docker_engine", "compose_service", "linux_host", "linux_service",
                                     "linux_guest", "proxmox_api", "gitea_api", "rest_api",
                                     "webhook_destination", "webhook_ingress", "commander", "http_service"})
        for name, row in rows.items():
            allowed = row[3]["target"]["enum"]
            self.assertTrue(allowed, name)
            self.assertFalse(row[5]({"target": "unknown"}), name)
            self.assertFalse(row[5]({"target": allowed[0], "url": "http://untrusted.invalid/"}), name)
        self.assertTrue(rows["linux_guest"][5]({"target": "node-ssh", "kind": "qemu", "vmid": 100}))
        self.assertFalse(rows["linux_guest"][5]({"target": "node-ssh", "kind": "qemu", "vmid": True}))

    def test_legacy_proxmox_diagnosis_does_not_read_config_at_startup(self):
        from homelab_commander.proxmox import ProxmoxError

        with patch("homelab_commander.proxmox.configured_proxmox_targets",
                   side_effect=ProxmoxError("private path")) as load:
            profiles = diagnosis_api_operations({"HOMELAB_COMMANDER_PROXMOX_CONFIG": "/unused/file"})
            load.assert_not_called()
            op = next(row for row in profiles["read"] if row[0] == "proxmox_api")
            report = op[2](target="default")
        self.assertEqual(report["first_failure"]["stage"], "configuration")
        self.assertNotIn("private path", report["report"])

    def test_real_public_binding_preserves_web_route_and_six_tools(self):
        from types import SimpleNamespace
        from homelab_commander.api_tools import api_tools, bindings, public_tools

        registry = {tool.name: tool for tool in api_tools(
            SimpleNamespace, {"diagnosis": self.provider()},
        )}
        exposed = bindings(registry)
        self.assertEqual(len(public_tools()), 6)
        self.assertTrue(exposed["operation_query", "diagnosis.compose_service"].describe()["web_read"])
        for (_, name), row in exposed.items():
            if name != "diagnosis.compose_service":
                self.assertFalse(row.describe()["web_read"])
        action = exposed["operation_query", "diagnosis.commander"]
        arguments = action.canonical({"target": "local"})
        tool = registry[action.legacy_name]
        self.assertTrue(tool.validate_arguments(arguments))
        with patch("homelab_commander.diagnosis.http_check", return_value={
                "check": "endpoint", "status": "works", "checked": True, "evidence": "fixture"}):
            self.assertTrue(json.loads(tool.handler(arguments))["checks"][0]["reachable"])

    def test_each_remote_protocol_produces_common_report(self):
        rows = {op[0]: op[2] for op in self.provider()["read"]}
        sample = {"logs": "private log\na second private line\n"}
        from http.client import HTTPSConnection

        with (patch.object(HTTPSConnection, "request") as http,
              patch.object(HTTPSConnection, "getresponse") as response,
              patch("homelab_commander.diagnosis_targets.engine_info"),
              patch("homelab_commander.host_client.health"),
              patch("homelab_commander.host_client.service_status", return_value={"ActiveState": "active"}),
              patch("homelab_commander.host_client.host_logs", return_value=sample),
              patch("homelab_commander.host_client.guest_logs", return_value=sample),
              patch("homelab_commander.proxmox.connection_status", return_value={
                  "stage": "http", "status": "responded", "http_status": 401}),
              patch("homelab_commander.proxmox.cluster_guest_rows", return_value=[{}]),
              patch("homelab_commander.gitea._get", return_value={"login": "fixture"})):
            response.return_value.__enter__.return_value.status = 204
            reports = [
                rows["docker_engine"](TARGET), rows["linux_host"]("node-ssh"),
                rows["linux_service"]("node-ssh", unit="example.service"),
                rows["linux_guest"]("node-ssh", kind="lxc", vmid=100),
                rows["linux_guest"]("node-ssh", kind="qemu", vmid=100),
                rows["proxmox_api"]("pve-a"), rows["gitea_api"]("vcs-a"),
                rows["rest_api"]("metrics"), rows["webhook_destination"]("receiver"),
                rows["http_service"]("managed-web"), rows["commander"]("local"),
                rows["webhook_ingress"]("local"),
            ]
            self.assertTrue(all(call.args[0] == "HEAD" for call in http.call_args_list))
            for report in reports:
                self.assertIsNone(report["first_failure"], report["system"])
                self.assertTrue(any(c["status"] == "works" for c in report["checks"]), report["system"])
                self.assertIn("Open checks:", report["report"])
                self.assertNotIn("private log", report["report"])

    def test_compose_probes_the_configured_endpoint_even_if_engine_fails(self):
        from http.client import HTTPSConnection

        rows = {op[0]: op[2] for op in self.provider()["read"]}
        with (patch.object(Docker, "_request", side_effect=DockerError("backend unavailable")),
              patch.object(HTTPSConnection, "request") as http,
              patch.object(HTTPSConnection, "getresponse") as response):
            response.return_value.__enter__.return_value.status = 503
            report = rows["compose_service"](TARGET, service=SERVICE_NAME)
            http.assert_called_once_with("HEAD", "/ready")
            endpoint = report["checks"][-1]
            self.assertTrue(endpoint["reachable"])
            self.assertEqual(endpoint["http_status"], 503)
            self.assertEqual(endpoint["status"], "failing")

    def test_negative_permission_tls_and_no_false_configuration_success(self):
        from http.client import HTTPSConnection
        import ssl
        from homelab_commander.diagnosis_targets import authorized_probes

        rows = {op[0]: op[2] for op in self.provider()["read"]}
        with (authorized_probes(lambda permission: permission == "api_read"),
              patch("homelab_commander.proxmox.connection_status") as call):
            report = rows["proxmox_api"]("pve-a")
            call.assert_not_called()
            self.assertFalse(report["checks"][0]["checked"])
        with patch.object(HTTPSConnection, "request", side_effect=ssl.SSLError("secret")):
            report = rows["http_service"]("managed-web")
            self.assertEqual(report["first_failure"]["stage"], "tls")
            self.assertNotIn("secret", report["report"])
        with (patch("homelab_commander.proxmox.connection_status", return_value={
                  "stage": "http", "status": "responded", "http_status": 401}),
              patch("homelab_commander.proxmox.cluster_guest_rows",
                    side_effect=__import__("homelab_commander.proxmox", fromlist=["ProxmoxHTTPError"]).ProxmoxHTTPError(403))):
            report = rows["proxmox_api"]("pve-a")
            self.assertTrue(report["checks"][0]["reachable"])
            self.assertEqual(report["first_failure"]["http_status"], 403)


class OutboundLinuxDiagnosisTests(unittest.TestCase):
    def test_native_alias_is_discoverable_only_for_host_and_service(self):
        with patch("homelab_commander.host_client._configured_agent_links", return_value={"native": "agent-id"}):
            provider = AllSystemsDiagnosisTests().provider()
        rows = {op[0]: op for op in provider["read"]}
        self.assertIn("native", rows["linux_host"][3]["target"]["enum"])
        self.assertIn("native", rows["linux_service"][3]["target"]["enum"])
        self.assertNotIn("native", rows["linux_guest"][3]["target"]["enum"])

    def test_native_service_evidence_stays_separate_from_application_health(self):
        from homelab_commander import host_client
        from homelab_commander.diagnosis_targets import linux

        status = {"unit": "dbus.service", "LoadState": "loaded",
                  "ActiveState": "active", "SubState": "running"}
        with (patch.object(host_client, "health", return_value={"status": "ok"}) as health,
              patch.object(host_client, "service_status", return_value=status) as service,
              patch.object(host_client, "host_logs") as logs):
            rows = {r["check"]: r for r in linux("native", {}, unit="dbus.service",
                                                managed={"native": {}}, outbound_agent=True)}
        health.assert_called_once_with("native")
        service.assert_called_once_with("native", "dbus.service")
        logs.assert_not_called()
        self.assertEqual(rows["reachability"]["stage"], "outbound-agent")
        self.assertEqual(rows["service"]["ActiveState"], "active")
        self.assertIn("not application health", rows["service"]["evidence"])
        self.assertEqual(rows["logs"]["status"], "not_available")
        self.assertTrue(any(r["status"] == "not_available" for name, r in rows.items()
                            if name not in ("logs", "service", "reachability")))

    def test_missing_native_agent_never_probes_an_ssh_alias(self):
        from homelab_commander import host_client
        from homelab_commander.diagnosis_targets import linux

        error = host_client.HostClientError("Agent not connected")
        with (patch.object(host_client, "health", side_effect=error),
              patch.object(host_client, "service_status", side_effect=error),
              patch("homelab_commander.diagnosis_targets.socket.create_connection") as tcp):
            rows = {r["check"]: r for r in linux("native", {}, unit="dbus.service",
                                                managed={"native": {}}, outbound_agent=True)}
        tcp.assert_not_called()
        self.assertEqual(rows["reachability"]["status"], "failing")
        self.assertEqual(rows["service"]["status"], "not_available")

class LinuxServiceReportEvidenceTests(unittest.TestCase):
    def report(self, state, *, log_error=False, outbound=False):
        from homelab_commander import host_client
        from homelab_commander.diagnosis import _report
        from homelab_commander.diagnosis_targets import linux

        logs = host_client.HostClientError("fixture failure") if log_error else {"logs": "one\ntwo"}
        with (patch.object(host_client, "health", return_value={}),
              patch.object(host_client, "service_status", return_value=state),
              patch.object(host_client, "host_logs", side_effect=logs if log_error else None,
                           return_value=logs)):
            checks = linux("fixture", {}, unit="demo.service", managed={"fixture": {}},
                           outbound_agent=outbound)
        return _report("fixture", "demo.service", checks, None, system="linux_service")

    def test_inactive_unit_has_systemd_follow_up_and_structured_evidence(self):
        report = self.report({"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead"})
        self.assertEqual(report["first_failure"]["ActiveState"], "inactive")
        self.assertEqual(report["first_failure"]["SubState"], "dead")
        self.assertIn("systemd unit", report["next_step"])
        self.assertNotIn("replicas", report["next_step"])

    def test_active_unit_and_unavailable_journal_preserve_positive_evidence(self):
        report = self.report({"ActiveState": "active"}, log_error=True)
        checks = {row["check"]: row for row in report["checks"]}
        self.assertEqual(checks["service"]["status"], "works")
        self.assertEqual(checks["service"]["ActiveState"], "active")
        self.assertEqual(checks["logs"]["status"], "unknown")
        self.assertIsNone(report["first_failure"])
        self.assertIn("not application health", checks["service"]["evidence"])

    def test_outbound_and_compose_follow_up_remain_compatible(self):
        from homelab_commander.diagnosis import _report
        report = self.report({"ActiveState": "failed"}, outbound=True)
        self.assertEqual(report["first_failure"]["ActiveState"], "failed")
        self.assertIn("systemd unit", report["next_step"])
        compose = _report("fixture", "web", [{"check": "service", "status": "failing",
                            "checked": True, "evidence": "one stopped"}], None)
        self.assertIn("replicas", compose["next_step"])

    def test_systemd_fields_survive_history_projection(self):
        from homelab_commander.triage_results import _archive
        report = self.report({"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead"})
        archived = _archive(report)
        self.assertEqual(archived["first_failure"]["LoadState"], "loaded")
        self.assertEqual(archived["first_failure"]["SubState"], "dead")
        self.assertEqual(archived["next_step"], report["next_step"])
