import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander.api_tools import api_tools, configured_api_providers
from homelab_commander.host_client import HostClientError, health, service_status
from homelab_commander.tools import Tool


class HostAgentReader(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        hosts = home / "hosts.json"
        hosts.write_text(json.dumps({"testhost": "commander@linux.example.test"}))
        self.trace = home / "trace.json"
        ssh = home / "ssh"
        ssh.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
req = json.load(sys.stdin)
Path(os.environ["AGENT_FIXTURE_TRACE"]).write_text(json.dumps([sys.argv[1:], req]))
mode = os.environ.get("AGENT_FIXTURE_MODE")
if mode == "hostkey":
    print("synthetic host key mismatch", file=sys.stderr)
    sys.exit(255)
if mode == "oversized":
    print("X" * 10000)
    sys.exit(0)
if mode == "wrong_health":
    print(json.dumps({"result":{"status":"ok","protocol":True}}))
    sys.exit(0)
if req == {"operation":"health"}:
    result = {"status":"ok","protocol":1}
else:
    result = {"unit": "other.service" if mode == "wrong_unit" else req["unit"],
              "LoadState": "loaded", "ActiveState": "active", "SubState": "running"}
print(json.dumps({"result":result}))
""")
        ssh.chmod(0o700)
        self.environment = {"PATH": f"{home}:" + os.environ["PATH"],
                            "HOMELAB_COMMANDER_HOSTS_CONFIG": str(hosts),
                            "AGENT_FIXTURE_TRACE": str(self.trace)}
        self.env = patch.dict(os.environ, self.environment)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_api_catalog_read_only_and_fixed_ssh_wire(self):
        providers = configured_api_providers(self.environment)
        self.assertEqual(set(providers), {"host-agent", "diagnosis", "release-check"})
        catalog, read = api_tools(Tool, providers)
        advertised = json.loads(catalog.handler({}))["providers"]
        self.assertIn("service_status", advertised["host-agent"]["read"])
        self.assertEqual(set(advertised["diagnosis"]), {"read"})
        self.assertEqual(set(advertised["diagnosis"]["read"]), {"commander", "linux_host", "linux_service"})
        args = {"provider":"host-agent","resource":"health","parameters":{"target":"testhost"}}
        self.assertFalse(read.validate_arguments({**args,"parameters":{"target":"testhost","command":"sh"}}))
        self.assertTrue(read.validate_arguments(args))
        self.assertEqual(json.loads(read.handler(args)), {"target":"testhost","status":"ok","protocol":1})
        argv, wire = json.loads(self.trace.read_text())
        self.assertEqual(argv[-3:], ["--", "commander@linux.example.test", "homelab-commander-host-agent"])
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertEqual(wire, {"operation":"health"})
        self.assertEqual(service_status("testhost", "demo.service")["ActiveState"], "active")
        _, wire = json.loads(self.trace.read_text())
        self.assertEqual(wire, {"operation":"service","unit":"demo.service","action":"status"})

    def test_unknown_target_and_bad_unit_do_not_open_ssh(self):
        for call in (lambda: health("unknown"), lambda: service_status("testhost","--invalid.service")):
            with self.assertRaises(HostClientError):
                call()
            self.assertFalse(self.trace.exists())

    def test_rejects_bad_transport_and_unbound_or_oversized_results(self):
        for mode, call in (
            ("hostkey", lambda: health("testhost")), ("oversized", lambda: health("testhost")),
            ("wrong_health", lambda: health("testhost")),
            ("wrong_unit", lambda: service_status("testhost", "demo.service")),
        ):
            with self.subTest(mode=mode), patch.dict(os.environ, {"AGENT_FIXTURE_MODE": mode}):
                with self.assertRaisesRegex(HostClientError, "response not confirmed"):
                    call()
