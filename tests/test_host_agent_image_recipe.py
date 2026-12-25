"""Static packaging regression; runtime is exercised by the agent image smoke."""
import json
from pathlib import Path
import shlex
import unittest


class AgentImageRecipeTest(unittest.TestCase):
    def test_agent_entrypoint_file_is_readable_by_non_owner(self):
        recipe = Path(__file__).resolve().parents[1] / "packaging" / "agent" / "Dockerfile"
        instructions = [line.strip() for line in recipe.read_text(encoding="utf-8").splitlines()]
        launches = [json.loads(line.split(None, 1)[1]) for line in instructions
                    if line.startswith("ENTRYPOINT ")]
        self.assertIn("RUN install -d -m 0755 /app", instructions)
        self.assertEqual(len(launches), 1)
        destination = launches[0][-1]
        copies = [shlex.split(line) for line in instructions if line.startswith("COPY ")]
        matching = [parts for parts in copies if parts[-1] == destination]
        self.assertEqual(matching, [["COPY", "--chmod=0644",
                                     "src/homelab_commander/host_agent.py", destination]])
