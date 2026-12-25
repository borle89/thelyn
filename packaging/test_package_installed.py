"""Wheel-installed package command exercised through a deterministic fake Docker binary."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


DOCKER = """
import json, os, sys
from pathlib import Path
state_path = Path(os.environ["PACKAGE_FIXTURE_ENGINE"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    query = args[-1]
    result = state["cache"].get(query, query if query in state["cache"].values() else None)
    if result is None:
        raise SystemExit(1)
    print(result)
elif args[0] == "compose":
    component = args[-1]
    overlay = args[1:-2] if args[-2] == "pull" else args[1:-7]
    assert overlay == state["overlays"][component], overlay
    image = os.environ[{"mcp": "COMMANDER_MCP_IMAGE", "agent": "COMMANDER_AGENT_IMAGE"}[component]]
    if args[-2] == "pull":
        state["cache"][image] = state["registry"][image]
        state["calls"].append(["pull", component, image])
    elif args[-7:-1] == ["run", "--rm", "-T", "--no-deps", "--pull", "never"]:
        assert image.startswith("sha256:") and image in state["cache"].values()
        state["calls"].append(["run", component, image])
    else:
        raise SystemExit(2)
else:
    raise SystemExit(2)
state_path.write_text(json.dumps(state))
"""


@unittest.skipUnless(os.environ.get("COMMANDER_PACKAGE_INSTALLED"), "requires wheel-installed package command")
class PackageInstalled(unittest.TestCase):
    def test_isolated_update_and_rollback_preserve_exact_run_contract(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            images = {f"fixture/{name}": "sha256:" + digit * 64
                      for name, digit in (("mcp:v1", "1"), ("mcp:v2", "2"), ("agent:v1", "3"))}
            engine, fake_docker, versions = (folder / path for path in ("engine.json", "docker", "versions.json"))
            base = ["-f", str(folder / "compose.mcp.yaml"),
                    "-f", str(folder / "compose.local-docker.yaml")]
            agent = ["-f", str(folder / "compose.agent.yaml")]
            engine.write_text(json.dumps({"registry": images, "cache": {}, "calls": [],
                                         "overlays": {"mcp": base, "agent": agent}}))
            fake_docker.write_text(f"#!{sys.executable}\n" + DOCKER)
            fake_docker.chmod(0o700)
            env = {"PATH": str(folder), "PACKAGE_FIXTURE_ENGINE": str(engine)}
            def run(args, overlay):
                options = ["--compose" if entry == "-f" else entry for entry in overlay]
                return subprocess.run([os.environ["COMMANDER_PACKAGE_INSTALLED"], "--state", str(versions),
                                       *options, *args], cwd=folder, env=env, check=True,
                                      text=True, capture_output=True, timeout=10)
            run(["install", "agent", "fixture/agent:v1"], agent)
            initial_agent = json.loads(versions.read_text())["agent"]
            run(["install", "mcp", "fixture/mcp:v1"], base)
            run(["run", "mcp"], base)
            run(["update", "mcp", "fixture/mcp:v2"], base)
            run(["run", "mcp"], base)
            run(["rollback", "mcp"], base)
            run(["run", "mcp"], base)
            run(["run", "agent"], agent)
            self.assertEqual(json.loads(versions.read_text())["agent"], initial_agent)
            self.assertEqual(json.loads(engine.read_text())["calls"], [
                ["pull", "agent", "fixture/agent:v1"],
                ["pull", "mcp", "fixture/mcp:v1"],
                ["run", "mcp", images["fixture/mcp:v1"]],
                ["pull", "mcp", "fixture/mcp:v2"],
                ["run", "mcp", images["fixture/mcp:v2"]],
                ["run", "mcp", images["fixture/mcp:v1"]],
                ["run", "agent", images["fixture/agent:v1"]],
            ])
            # Lost old bytes: never fall back to a tag whose current ID is wrong.
            initial = versions.read_bytes()
            fake_state = json.loads(engine.read_text())
            fake_state["cache"]["fixture/mcp:v2"] = images["fixture/mcp:v1"]
            fake_state["registry"]["fixture/mcp:v2"] = images["fixture/mcp:v1"]
            engine.write_text(json.dumps(fake_state))
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                run(["rollback", "mcp"], base)
            self.assertIn("recorded image ID", caught.exception.stderr)
            self.assertEqual(versions.read_bytes(), initial)
            self.assertEqual(json.loads(engine.read_text())["calls"], fake_state["calls"])

            # Missing reference allows a pull, but moved remote tag is also rejected.
            del fake_state["cache"]["fixture/mcp:v2"]
            engine.write_text(json.dumps(fake_state))
            with self.assertRaises(subprocess.CalledProcessError):
                run(["rollback", "mcp"], base)
            self.assertEqual(versions.read_bytes(), initial)
            self.assertEqual(json.loads(engine.read_text())["calls"], fake_state["calls"] +
                             [["pull", "mcp", "fixture/mcp:v2"]])
            run(["run", "mcp"], base)
            self.assertEqual(json.loads(engine.read_text())["calls"][-1],
                             ["run", "mcp", images["fixture/mcp:v1"]])
