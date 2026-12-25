import io
import json
import os
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from homelab_commander import gitea, gitea_contents, gitea_tools


REPO = "example-team/test-project"
SHA = "a" * 40
OTHER = "b" * 40
TOKEN = "fixture-only-gitea-opaque"


class GiteaTests(unittest.TestCase):
    def test_pull_request_uses_public_number_and_accepts_fork_head(self):
        fixture = {"id": 913, "number": 17, "state": "open", "base": {"sha": OTHER, "repo": {"full_name": REPO}},
                   "head": {"sha": SHA, "repo": {"full_name": "other/fork"}},
                   "body": "untrusted note", "merged": False}
        with patch.object(gitea, "_get", return_value=fixture) as request:
            self.assertEqual(gitea.pull_request(REPO, 17)["head_sha"], SHA)
            request.assert_called_once_with("/repos/example-team/test-project/pulls/17")
            with self.assertRaises(gitea.GiteaError):
                gitea.pull_request(REPO, 913)

    def test_empty_status_is_unknown_and_wrong_commit_is_refused(self):
        with patch.object(gitea, "_get", return_value={"sha": SHA, "state": "success", "statuses": []}):
            self.assertIsNone(gitea.commit_status(REPO, SHA)["state"])
            with self.assertRaises(gitea.GiteaError):
                gitea.commit_status(REPO, OTHER)

    def test_ci_run_filter_and_pagination_match_exact_head(self):
        value = {"workflow_runs": [{"id": 7, "head_sha": OTHER}, {"id": 9, "head_sha": SHA, "name": "build"}]}
        with patch.object(gitea, "_get", return_value=value) as request:
            self.assertEqual([x["id"] for x in gitea.ci_runs(REPO, SHA, 2)["runs"]], [9])
            self.assertIn(f"page=2&limit=30&head_sha={SHA}", request.call_args.args[0])

    def test_jobs_do_not_attribute_wrong_sha_or_run(self):
        with patch.object(gitea, "_get", side_effect=[{"id": 9, "head_sha": SHA}, {"jobs": [
            {"id": 21, "run_id": 9, "head_sha": SHA, "name": "unit", "conclusion": "failure",
             "steps": [{"name": "assertions", "conclusion": "failure"}]},
            {"id": 22, "run_id": 9, "head_sha": OTHER},
            {"id": 23, "run_id": 7, "head_sha": SHA},
        ]}]):
            jobs = gitea.ci_jobs(REPO, 9, SHA)["jobs"]
            self.assertEqual([x["id"] for x in jobs], [21])
            self.assertEqual(jobs[0]["steps"][0]["conclusion"], "failure")

    def test_pr_summary_cannot_report_old_green_after_push(self):
        first = {"number": 17, "head_sha": SHA}
        second = {"number": 17, "head_sha": OTHER}
        with patch.object(gitea, "pull_request", side_effect=[first, second]), \
                patch.object(gitea, "commit_status", return_value={"state": "success"}) as status, \
                patch.object(gitea, "ci_runs", return_value={"runs": []}) as runs:
            with self.assertRaisesRegex(gitea.GiteaError, "PR head changed"):
                gitea.pr_checks(REPO, 17)
        status.assert_called_once_with(REPO, SHA)
        runs.assert_called_once_with(REPO, SHA)

    def test_pr_summary_uses_current_head_and_pending_jobs_can_lack_steps(self):
        pr = {"number": 17, "state": "open", "head_sha": SHA}
        with patch.object(gitea, "pull_request", return_value=pr), \
                patch.object(gitea, "commit_status", return_value={"head_sha": SHA, "state": "pending"}), \
                patch.object(gitea, "ci_runs", return_value={"head_sha": SHA, "runs": []}):
            self.assertEqual(gitea.pr_checks(REPO, 17)["status"]["state"], "pending")
        with patch.object(gitea, "_get", side_effect=[{"id": 9, "head_sha": SHA}, {"jobs": [
            {"id": 21, "run_id": 9, "head_sha": SHA, "status": "queued", "steps": None},
        ]}]):
            job, = gitea.ci_jobs(REPO, 9, SHA)["jobs"]
            self.assertEqual(job["steps"], [])
            self.assertFalse(job["steps_complete"])

    def test_job_mismatch_does_not_read_log(self):
        for raw in ({"id": 22, "head_sha": OTHER}, {"id": True, "head_sha": SHA}):
            with patch.object(gitea, "_get", return_value=raw), patch.object(gitea, "_get_bytes") as raw_get:
                with self.assertRaises(gitea.GiteaError):
                    gitea.ci_job_log(REPO, 22, SHA)
                raw_get.assert_not_called()

    def test_log_redaction_happens_before_tail_and_never_uses_response_url(self):
        job = {"id": 22, "head_sha": SHA, "url": "https://unrelated.invalid"}
        fixture_type = "OPENSSH PRIVATE KEY"
        log = (
            f"Authorization: Be\x1b[2marer leaked-value\n"
            f"https://name:pw@internal.invalid/path\n{TOKEN}\n"
            f"-----BEGIN {fixture_type}-----\nnever-return\n-----END {fixture_type}-----\n"
            "failure line\n"
        ).encode()
        with patch.object(gitea, "_get", return_value=job), patch.object(
            gitea, "_get_bytes", return_value=(log, TOKEN)) as raw_get:
            text = gitea.ci_job_log(REPO, 22, SHA)["text"]
            raw_get.assert_called_once_with("/repos/example-team/test-project/actions/jobs/22/logs", raw=True)
            self.assertIn("failure line", text)
            for hidden in ("leaked-value", "name:pw", TOKEN, "never-return"):
                self.assertNotIn(hidden, text)
            tail = gitea.ci_job_log(REPO, 22, SHA, 1)
            self.assertTrue(tail["truncated"])
            self.assertEqual(tail["text"], "failure line")

    def test_transport_refuses_redirect_and_does_not_echo_upstream_body(self):
        env = {"HOMELAB_COMMANDER_GITEA_URL": "https://vcs.example.invalid/team",
               "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "demo"}
        redirect = HTTPError("https://vcs.example.invalid", 302, "redirect", {}, io.BytesIO(b"private credential"))
        opener = Mock()
        opener.open.side_effect = redirect
        with patch.dict(os.environ, env, clear=True), patch.object(gitea, "resolve_token", return_value=TOKEN), \
             patch.object(gitea, "build_opener", return_value=opener):
            with self.assertRaisesRegex(gitea.GiteaError, "redirect refused"):
                gitea.pull_request(REPO, 17)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://vcs.example.invalid/team/api/v1/repos/example-team/test-project/pulls/17")
        self.assertEqual(request.headers["Authorization"], "token " + TOKEN)

    def test_route_inputs_are_not_urls_or_bool_ids(self):
        for repository in ("https://example.invalid", "team/../other", "team/repo?x=y", "team/repo/else"):
            with self.subTest(repository=repository), self.assertRaises(gitea.GiteaError):
                gitea.pull_request(repository, 1)
        with self.assertRaises(gitea.GiteaError):
            gitea.pull_request(REPO, True)

    def test_release_list_state_and_paging(self):
        rows = [dict(tag_name=t, draft=d, prerelease=p, body="ignored")
                for t, d, p in (("v1", False, False), ("v2-rc", False, True), ("v2", True, False))]
        with patch.object(gitea, "_get", return_value=rows) as get:
            result = gitea.releases(REPO, 2)
        get.assert_called_once_with("/repos/example-team/test-project/releases" + gitea._page(2))
        self.assertEqual(result, {"page": 2, "releases": [
            {"tag": row["tag_name"], "draft": row["draft"], "prerelease": row["prerelease"]} for row in rows]})
        with patch.object(gitea, "_get", return_value=[]):
            self.assertEqual(gitea.releases(REPO), {"page": 1, "releases": []})

    def test_create_release_submits_exact_flags(self):
        row = dict(id=14, tag_name="v2-rc", draft=True, prerelease=True, body="ignored")
        with patch.object(gitea, "_write", return_value=row) as write:
            result = gitea.create_release(REPO, "v2-rc", True, body="notes", prerelease=True, target_commitish=SHA)
        self.assertEqual(result, {"id": 14, "tag": "v2-rc", "draft": True, "prerelease": True})
        write.assert_called_once_with("/repos/example-team/test-project/releases", "POST", {
            "tag_name": "v2-rc", "draft": True, "body": "notes", "prerelease": True, "target_commitish": SHA})

    def test_create_unverified_result_is_not_retried(self):
        with patch.object(gitea, "_write", return_value={"tag_name": "wrong"}) as write:
            with self.assertRaisesRegex(gitea.GiteaError, "unverified"):
                gitea.create_release(REPO, "v2", False)
        write.assert_called_once()


class PullRequestFileUpdateTests(unittest.TestCase):
    def fixture(self, sha=SHA, repo=REPO):
        return {"number": 17, "state": "open", "merged": False,
                "head": {"ref": "review/demo", "sha": sha, "repo": {"full_name": repo}}}

    def update(self):
        return gitea_contents.pull_request_file_update(
            REPO, 17, "README.md", SHA, "c" * 40, "new\n", "Fix text")

    def test_generic_write_updates_source_branch_and_verifies_pr(self):
        old = {"path": "README.md", "blob_sha": "c" * 40, "content": "old\n"}
        new = {"path": "README.md", "blob_sha": "d" * 40, "content": "new\n"}
        route = f"/repos/{REPO}/contents/README.md"
        operation = next(op for op in gitea_tools.gitea_api_operations()["write"]
                         if op[0] == "pull_request_file_update")
        args = dict(repository=REPO, number=17, path="README.md", expected_head=SHA,
                    expected_blob="c" * 40, content="new\n", message="Fix text")
        self.assertTrue(operation[-1](args))
        self.assertFalse(operation[-1]({**args, "expected_blob": "bad"}))
        with patch.object(gitea_contents, "_get", side_effect=[self.fixture(), self.fixture(OTHER)]), \
                patch.object(gitea_contents, "_file", side_effect=[old, new, new]) as read, \
                patch.object(gitea_contents, "_request_bytes",
                             return_value=(json.dumps({"commit": {"sha": OTHER}}).encode(), TOKEN)) as write:
            result = operation[2](**args)
        write.assert_called_once_with(route, method="PUT", payload={
            "branch": "review/demo", "sha": "c" * 40, "message": "Fix text", "content": "bmV3Cg==",
        })
        self.assertEqual([call.args[1] for call in read.call_args_list], ["review/demo", OTHER, "review/demo"])
        self.assertEqual((result["number"], result["commit_sha"], result["verified"]), (17, OTHER, True))

    def test_stale_head_or_fork_does_not_write(self):
        for row in (self.fixture(OTHER), self.fixture(repo="elsewhere/fork")):
            with patch.object(gitea_contents, "_get", return_value=row), \
                    patch.object(gitea_contents, "_update") as write:
                with self.assertRaises(gitea.GiteaError):
                    self.update()
                write.assert_not_called()

    def test_stale_file_does_not_write(self):
        with patch.object(gitea_contents, "_get", return_value=self.fixture()), \
                patch.object(gitea_contents, "_file", return_value={"blob_sha": OTHER}), \
                patch.object(gitea_contents, "_request_bytes") as write:
            with self.assertRaisesRegex(gitea.GiteaError, "file changed"):
                self.update()
            write.assert_not_called()

    def test_unverified_readback_is_not_retried(self):
        with patch.object(gitea_contents, "_get", side_effect=[self.fixture(), self.fixture()]), \
                patch.object(gitea_contents, "_update", return_value={"commit_sha": OTHER}) as write:
            with self.assertRaisesRegex(gitea.GiteaError, "outcome unverified"):
                self.update()
            write.assert_called_once()
