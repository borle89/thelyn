"""Drive the real Commander stdio entry point with only Gitea I/O faked."""
import io
import json
import os
import unittest
from unittest.mock import patch

from homelab_commander import gitea, server


class Stdio(io.StringIO):
    def reconfigure(self, **_):
        pass


def call(method, params=None, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


class StdioTests(unittest.TestCase):
    def session(self, env):
        sha = "a" * 40
        messages = [
            call("initialize", {"protocolVersion": server.PROTOCOL_VERSION, "capabilities": {},
                                "clientInfo": {"name": "fixture", "version": "1"}}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            call("tools/list", request_id=2),
            call("tools/call", {"name": "operation_query", "arguments": {
                "operation": "gitea.commit_status",
                "parameters": {"repository": "team/project", "sha": sha}}}, request_id=3),
            call("tools/call", {"name": "operation_discover", "arguments": {"module": "gitea"}}, request_id=4),
        ]
        stdin = Stdio("\n".join(map(json.dumps, messages)) + "\n")
        stdout, stderr = Stdio(), Stdio()
        with patch.dict(os.environ, env, clear=True), patch.object(server.sys, "stdin", stdin), \
             patch.object(server.sys, "stdout", stdout), patch.object(server.sys, "stderr", stderr), \
             patch.object(gitea, "_get", return_value={"sha": sha, "state": "success",
                          "statuses": [{"context": "unit", "status": "success"}]}) as request:
            self.assertEqual(server.main(), 0)
        return {r["id"]: r for r in map(json.loads, stdout.getvalue().splitlines())}, request

    def test_standalone_entry_point_loads_gitea_only_when_configured(self):
        plain, unread = self.session({})
        configured, seen = self.session({"HOMELAB_COMMANDER_GITEA_URL": "https://vcs.example.invalid",
                                         "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "fixture"})
        get_names = lambda result: {tool["name"] for tool in result[2]["result"]["tools"]}
        expected = {"operation_discover", "operation_query", "operation_execute",
                    "operation_job", "operation_transfer", "operation_configure"}
        self.assertEqual(get_names(configured), expected)
        self.assertEqual(get_names(plain), expected)
        self.assertEqual(json.loads(plain[4]["result"]["content"][0]["text"])["operations"], [])
        self.assertTrue(plain[3]["result"]["isError"])
        unread.assert_not_called()
        seen.assert_called_once()
        outcome = json.loads(configured[3]["result"]["content"][0]["text"])
        self.assertEqual(outcome["statuses"], [{"context": "unit", "state": "success"}])
        catalog = json.loads(configured[4]["result"]["content"][0]["text"])
        resources = {resource["id"]: resource for resource in catalog["operations"]}
        self.assertEqual(resources["gitea.pr_checks"]["tool"], "operation_query")
        self.assertEqual(resources["gitea.ci_job_log"]["parameters"]["required"], ["repository", "job_id", "sha"])


class GiteaCreateFileTests(unittest.TestCase):
    repository = "example-owner/homelab-commander"
    path = "src/homelab_commander/new_module.py"
    previous = "a" * 40
    commit = "b" * 40
    blob = "c" * 40

    def test_create_is_transfer_on_the_current_review_branch_only(self):
        import base64
        from unittest.mock import patch
        from homelab_commander.api_tools import binding_category
        from homelab_commander.gitea_contents import pull_request_file_create

        record = {"path": self.path, "blob_sha": self.blob, "content": "print('Grüße')\n"}
        created = json.dumps({"commit": {"sha": self.commit}}).encode()
        with (patch("homelab_commander.gitea_contents._pr_head",
                    side_effect=[("feature", self.previous), ("feature", self.commit)]),
              patch("homelab_commander.gitea_contents._get", return_value={"default_branch": "main"}),
              patch("homelab_commander.gitea_contents._request_bytes",
                    return_value=(created, "fixture-token")) as request,
              patch("homelab_commander.gitea_contents._file", return_value=record) as readback):
            result = pull_request_file_create(self.repository, 67, self.path, self.previous,
                                              record["content"], "Add diagnostic module")
        self.assertEqual(binding_category("gitea", "pull_request_file_create", read_only=False),
                         "operation_transfer")
        self.assertEqual(result, {"path": self.path, "branch": "feature", "commit_sha": self.commit,
                                  "blob_sha": self.blob, "number": 67, "verified": True})
        request.assert_called_once_with("/repos/" + self.repository + "/contents/" + self.path,
            method="POST", payload={"branch": "feature", "message": "Add diagnostic module",
                                    "content": base64.b64encode(record["content"].encode()).decode()})
        self.assertEqual([call.args[1] for call in readback.call_args_list], [self.commit, "feature"])

    def test_stale_head_or_default_branch_does_not_send_a_write(self):
        from unittest.mock import patch
        from homelab_commander.gitea_contents import GiteaError, pull_request_file_create

        for branch, live_head in (("feature", self.commit), ("main", self.previous)):
            with (self.subTest(branch=branch, live_head=live_head),
                  patch("homelab_commander.gitea_contents._pr_head", return_value=(branch, live_head)),
                  patch("homelab_commander.gitea_contents._get", return_value={"default_branch": "main"}),
                  patch("homelab_commander.gitea_contents._request_bytes") as request):
                with self.assertRaises(GiteaError):
                    pull_request_file_create(self.repository, 67, self.path, self.previous, "text", "Add file")
                request.assert_not_called()

    def test_create_error_does_not_fall_back_to_overwrite(self):
        from unittest.mock import patch
        from homelab_commander.gitea_contents import GiteaError, pull_request_file_create

        with (patch("homelab_commander.gitea_contents._pr_head", return_value=("feature", self.previous)),
              patch("homelab_commander.gitea_contents._get", return_value={"default_branch": "main"}),
              patch("homelab_commander.gitea_contents._request_bytes",
                    side_effect=GiteaError("Gitea rejected the change (HTTP 422)")) as request):
            with self.assertRaises(GiteaError):
                pull_request_file_create(self.repository, 67, self.path, self.previous, "text", "Add file")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.kwargs["method"], "POST")


class GiteaBranchUpdateTests(unittest.TestCase):
    repository = "team/project"
    number = 67
    head = "a" * 40
    base = "b" * 40
    updated = "c" * 40

    def pr(self, sha, *, branch="feature", base_sha=None):
        return {"number": self.number, "state": "open", "merged": False,
                "head": {"ref": branch, "sha": sha, "repo": {"full_name": self.repository}},
                "base": {"ref": "main", "sha": base_sha or self.base}}

    def test_registered_write_updates_only_the_review_branch(self):
        from homelab_commander import gitea_contents
        messages = [
            call("initialize", {"protocolVersion": server.PROTOCOL_VERSION, "capabilities": {},
                                "clientInfo": {"name": "fixture", "version": "1"}}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            call("tools/call", {"name": "operation_execute", "arguments": {
                "operation": "gitea.pull_request_branch_update",
                "parameters": {"repository": self.repository, "number": self.number,
                               "expected_head": self.head, "expected_base": self.base}}}, request_id=2),
        ]
        stdin = Stdio("\n".join(map(json.dumps, messages)) + "\n")
        stdout, stderr = Stdio(), Stdio()
        env = {"HOMELAB_COMMANDER_GITEA_URL": "https://vcs.example.invalid",
               "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "fixture"}
        with (patch.dict(os.environ, env, clear=True), patch.object(server.sys, "stdin", stdin),
              patch.object(server.sys, "stdout", stdout), patch.object(server.sys, "stderr", stderr),
              patch.object(gitea_contents, "_get", side_effect=[
                  self.pr(self.head), {"default_branch": "main"}, self.pr(self.updated)]),
              patch.object(gitea_contents, "_write_empty") as write):
            self.assertEqual(server.main(), 0)
        responses = {r["id"]: r for r in map(json.loads, stdout.getvalue().splitlines())}
        result = responses[2]["result"]
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(json.loads(result["content"][0]["text"]), {
            "number": self.number, "branch": "feature", "base": "main", "base_sha": self.base,
            "previous_head": self.head, "head_sha": self.updated, "verified": True})
        write.assert_called_once_with("/repos/team/project/pulls/67/update?style=merge", "POST")

    def test_stale_source_or_base_does_not_send_a_write(self):
        from homelab_commander import gitea_contents
        for row in (self.pr(self.updated), self.pr(self.head, base_sha=self.updated)):
            with (self.subTest(row=row), patch.object(gitea_contents, "_get", return_value=row),
                  patch.object(gitea_contents, "_write_empty") as write):
                with self.assertRaisesRegex(gitea.GiteaError, "source or base changed"):
                    gitea_contents.pull_request_branch_update(self.repository, self.number, self.head, self.base)
                write.assert_not_called()

    def test_conflict_is_reported_without_retrying_or_forcing(self):
        from homelab_commander import gitea_contents
        with (patch.object(gitea_contents, "_get", side_effect=[
                  self.pr(self.head), {"default_branch": "main"}]),
              patch.object(gitea_contents, "_write_empty", side_effect=gitea.GiteaError(
                  "Gitea rejected the change (HTTP 409)")) as write):
            with self.assertRaisesRegex(gitea.GiteaError, "HTTP 409"):
                gitea_contents.pull_request_branch_update(self.repository, self.number, self.head, self.base)
        write.assert_called_once_with("/repos/team/project/pulls/67/update?style=merge", "POST")
