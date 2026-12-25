import unittest
from unittest.mock import patch

from homelab_commander import gitea_pulls as pulls
from homelab_commander.gitea import GiteaError

REPO = "team/project"
ROOT = "/repos/team/project/pulls"
SHA = "a" * 40
PR = {"number": 7, "title": "Fix", "body": "", "state": "open", "merged": False,
      "base": {"ref": "main", "repo": {"full_name": REPO}},
      "head": {"ref": "topic", "sha": SHA, "repo": {"full_name": REPO}}}
STATUS = {"head_sha": SHA, "state": "open", "merged": False}


class PullTests(unittest.TestCase):
    def test_create_and_update(self):
        with patch.object(pulls, "_write", return_value=PR) as write:
            self.assertEqual(pulls.create_pull(REPO, "topic", "main", "Fix")["number"], 7)
        write.assert_called_once_with(ROOT, "POST", {"head": "topic", "base": "main", "title": "Fix", "body": ""})
        with patch.object(pulls, "pull_request", return_value=STATUS), \
             patch.object(pulls, "_write", return_value={**PR, "title": "Update"}) as write:
            self.assertEqual(pulls.update_pull(REPO, 7, SHA, title="Update")["title"], "Update")
        write.assert_called_once_with(ROOT + "/7", "PATCH", {"title": "Update"})

    def test_review_create_bound_and_verified(self):
        row = {"id": 42, "commit_id": SHA, "state": "COMMENTED", "user": {"login": "someone"}}
        with patch.object(pulls, "pull_request", return_value=STATUS), \
             patch.object(pulls, "_write", return_value={"id": 42}) as write, \
             patch.object(pulls, "_get", return_value=row) as read:
            self.assertEqual(pulls.review_comment(REPO, 7, SHA, "Note")["reviewer"], "someone")
        write.assert_called_once_with(ROOT + "/7/reviews", "POST", {"commit_id": SHA, "event": "COMMENT", "body": "Note"})
        read.assert_called_once_with(ROOT + "/7/reviews/42")

    def test_merge_uses_exact_head_and_does_not_delete_branch(self):
        with patch.object(pulls, "pull_request", side_effect=[STATUS, {**STATUS, "merged": True}]), \
             patch.object(pulls, "_write_empty") as write:
            self.assertTrue(pulls.merge_pull(REPO, 7, SHA, method="squash")["changed"])
        write.assert_called_once_with(ROOT + "/7/merge", "POST", {"do": "squash", "head_commit_id": SHA,
            "force_merge": False, "merge_when_checks_succeed": False, "delete_branch_after_merge": False})

    def test_stale_head_blocks_writes(self):
        with patch.object(pulls, "pull_request", return_value={**STATUS, "head_sha": "b" * 40}), \
             patch.object(pulls, "_write") as write, patch.object(pulls, "_write_empty") as empty:
            for call in (lambda: pulls.merge_pull(REPO, 7, SHA),
                         lambda: pulls.review_comment(REPO, 7, SHA, "Note"),
                         lambda: pulls.update_pull(REPO, 7, SHA, title="Changed")):
                with self.assertRaisesRegex(GiteaError, "head changed"):
                    call()
        write.assert_not_called()
        empty.assert_not_called()

    def test_merge_uncertain_does_not_repeat(self):
        with patch.object(pulls, "pull_request", return_value=STATUS), patch.object(pulls, "_write_empty") as write:
            with self.assertRaisesRegex(GiteaError, "outcome unknown"):
                pulls.merge_pull(REPO, 7, SHA)
        write.assert_called_once()
