import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "packaging/smoke_gitea_read.py"
spec = importlib.util.spec_from_file_location("smoke_gitea_read", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
HEAD = "a" * 40


class GiteaReadSmokeTests(unittest.TestCase):
    def transcript(self, tool_error=None, observed=HEAD, missing=False):
        def simulate(argv, **kwargs):
            self.assertEqual(argv, ["mcp-fixture"])
            frames = [json.loads(row) for row in kwargs["input"].splitlines()]
            self.assertEqual(frames[0]["method"], "initialize")
            self.assertEqual(frames[1]["method"], "notifications/initialized")
            data = {field: {field: []} for field in probe.LISTS}
            data["pr_checks"] = {"pull_request": {"number": 18, "head_sha": observed},
                                 "status": {"head_sha": observed, "statuses": []},
                                 "runs": {"head_sha": observed, "runs": []}}
            data["ci_jobs"] = {"run_id": 41, "head_sha": observed, "jobs": []}
            data["ci_artifacts"] = {"run_id": 41, "head_sha": observed, "artifacts": []}
            data["ci_job_log"] = {"job_id": 42, "head_sha": observed, "text": "never print log text"}
            answers = [{"id": 1, "result": {"protocolVersion": "2025-06-18"}}]
            self.assertEqual(len(frames), len(data) + 2)
            for request in frames[2:]:
                self.assertEqual(request["method"], "tools/call")
                params = request["params"]
                args = params["arguments"]
                provider, separator, name = args["operation"].partition(".")
                self.assertEqual((provider, separator), ("gitea", "."))
                self.assertEqual(params["name"], "operation_job" if name == "ci_jobs" else "operation_query")
                scope = args["parameters"]
                self.assertEqual(scope["repository"], "example/repo")
                if name.startswith("ci_"):
                    self.assertEqual(scope["sha"], HEAD)
                if name == "ci_job_log":
                    self.assertEqual(scope["lines"], 15)
                answers.append({"id": request["id"], "result": {"isError": name == tool_error,
                                "content": [{"type": "text", "text": json.dumps(data[name])}]}})
            if missing:
                answers.pop()
            return subprocess.CompletedProcess(argv, 0, "\n".join(map(json.dumps, answers)), "")
        return simulate

    def test_reads_inventory_and_exact_pr_build_without_any_write(self):
        with patch.object(probe.subprocess, "run", side_effect=self.transcript()):
            checks = probe.verify(["mcp-fixture"], "example/repo", 18, HEAD, run_id=41, job_id=42)
        self.assertEqual(checks, dict.fromkeys((*probe.LISTS, "pr_checks", "ci_jobs", "ci_artifacts",
                                                "ci_job_log"), True))

    def test_wrong_head_and_provider_error_do_not_pass(self):
        with patch.object(probe.subprocess, "run", side_effect=self.transcript("boards", "b" * 40)):
            checks = probe.verify(["mcp-fixture"], "example/repo", 18, HEAD, run_id=41, job_id=42)
        self.assertFalse(checks["pr_checks"])
        self.assertFalse(checks["ci_jobs"])
        self.assertFalse(checks["ci_artifacts"])
        self.assertFalse(checks["ci_job_log"])
        self.assertFalse(checks["boards"])
        self.assertTrue(checks["issues"])

    def test_incomplete_stream_fails_closed(self):
        with patch.object(probe.subprocess, "run", side_effect=self.transcript(missing=True)):
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                probe.verify(["mcp-fixture"], "example/repo", 18, HEAD, run_id=41, job_id=42)
