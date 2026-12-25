"""Check the AI guide against the current public envelope and configured catalog."""

import json
import re
import tempfile
import unittest
from pathlib import Path

from homelab_commander.api_tools import bindings, public_tools
from homelab_commander.server import configured_registry


class AIWikiExamples(unittest.TestCase):
    def test_examples_are_current_public_calls_and_docs_links_resolve(self):
        guide = Path(__file__).resolve().parents[1] / "docs" / "ai"
        calls = 0
        tools = {item["name"]: item["inputSchema"] for item in public_tools()}
        self.assertEqual(len(tools), 6)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "targets.json"
            target.write_text(json.dumps({"pve-test": {
                "url": "https://pve.example.invalid:8006", "credential_ref": "reader"}}))
            target.chmod(0o600)
            registry = configured_registry({
                "HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG": str(target),
                "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(Path(folder) / "unconnected.sock"),
            })
            catalog = bindings(registry)
            for chapter in sorted(guide.glob("*.md")):
                content = chapter.read_text()
                for path in re.findall(r"\]\(([^)]+)\)", content):
                    if "://" not in path:
                        self.assertTrue((chapter.parent / path.split("#")[0]).exists(), path)
                for example in re.findall(r"```json\s*(.*?)\s*```", content, re.S):
                    call = json.loads(example)
                    name, args = call["tool"], call["arguments"]
                    schema = tools[name]
                    self.assertTrue(set(schema["required"]) <= set(args) <= set(schema["properties"]))
                    if name != "operation_discover":
                        binding = catalog[(name, args["operation"])]
                        params = args["parameters"]
                        schema = binding.parameters
                        self.assertTrue(set(schema.get("required", ())) <= set(params) <= set(schema["properties"]))
                        for key, value in params.items():
                            field = schema["properties"][key]
                            if "enum" in field:
                                self.assertIn(value, field["enum"])
                            if field["type"] == "string":
                                self.assertIsInstance(value, str)
                            if field["type"] == "integer":
                                self.assertIsInstance(value, int)
                        validator = registry[binding.legacy_name].validate_arguments
                        self.assertTrue(validator(binding.canonical(params)), call)
                    elif "operation" in args:
                        self.assertTrue(any(op == args["operation"] for _, op in catalog))
                    elif "module" in args:
                        self.assertTrue(any(item.module == args["module"] for item in catalog.values()))
                    calls += 1
        self.assertGreaterEqual(calls, 8)
