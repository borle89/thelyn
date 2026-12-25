from unittest import TestCase
from unittest.mock import patch
from homelab_commander import gitea_actions as actions
from homelab_commander.gitea import GiteaError


class ActionTests(TestCase):
    def test_artifacts_bound_to_exact_repo_run_commit(self):
        sha = "a" * 40
        run = {"id": 42, "head_sha": sha, "repository": {"id": 7, "full_name": "team/project"}}
        entry = {"id": 10, "name": "output", "size_in_bytes": 3, "expired": False,
                 "expires_at": "2027-01-01T00:00:00Z", "archive_download_url": "https://other.invalid",
                 "workflow_run": {"id": 42, "head_sha": sha, "repository_id": 7}}
        page = {"total_count": 1, "artifacts": [entry]}
        with patch.object(actions.api, "_get", side_effect=[run, page]) as get:
            result = actions.ci_artifacts("team/project", 42, sha)
        self.assertEqual(get.call_args_list[1].args[0], "/repos/team/project/actions/runs/42/artifacts?page=1&limit=30")
        self.assertEqual(result["artifacts"][0]["id"], 10)
        self.assertNotIn("archive_download_url", result["artifacts"][0])
        entry["workflow_run"]["repository_id"] = 8
        with patch.object(actions.api, "_get", side_effect=[run, page]), self.assertRaises(GiteaError):
            actions.ci_artifacts("team/project", 42, sha)

    def test_dispatch_returns_run_and_never_retries_uncertain_post(self):
        path = "/repos/team/project/actions/workflows/build.yml/dispatches?return_run_details=true"
        payload = {"ref": "refs/heads/work", "inputs": {"mode": "smoke"}}
        with patch.object(actions.api, "_write", return_value={"workflow_run_id": 9, "run_url": "https://other.invalid"}) as write:
            result = actions.workflow_dispatch("team/project", "build.yml", payload["ref"], payload["inputs"])
        write.assert_called_once_with(path, "POST", payload)
        self.assertEqual(result["run_id"], 9)
        self.assertNotIn("run_url", result)
        with patch.object(actions.api, "_write", return_value={}) as write, self.assertRaises(GiteaError):
            actions.workflow_dispatch("team/project", "build.yml", "work")
        write.assert_called_once()

    def test_rerun_and_cancel_are_bound_to_repo_run_and_sha(self):
        repo, sha = "team/project", "a" * 40
        row = {"id": 42, "head_sha": sha, "repository": {"id": 7, "full_name": repo}}
        for call, endpoint in ((actions.rerun_failed, "rerun-failed-jobs"),
                               (actions.cancel_run, "cancel")):
            with self.subTest(endpoint=endpoint):
                with patch.object(actions.api, "_get", return_value=row) as get, \
                     patch.object(actions.api, "_write_empty") as post:
                    result = call(repo, 42, sha)
                    get.assert_called_once_with("/repos/team/project/actions/runs/42")
                    post.assert_called_once_with(f"/repos/team/project/actions/runs/42/{endpoint}", "POST")
                    self.assertEqual(result, {"run_id": 42, "head_sha": sha, "state": "submitted"})
                for stale in ({**row, "head_sha": "b" * 40},
                              {**row, "id": 43},
                              {**row, "repository": {"id": 8, "full_name": "other/project"}}):
                    with patch.object(actions.api, "_get", return_value=stale), \
                         patch.object(actions.api, "_write_empty") as post, self.assertRaises(GiteaError):
                        call(repo, 42, sha)
                    post.assert_not_called()
