import unittest
from unittest.mock import patch

from homelab_commander import gitea_issues
from homelab_commander.gitea import GiteaError


class GiteaIssueTests(unittest.TestCase):
    def test_issue_filters_are_encoded_and_keep_pagination(self):
        with patch.object(gitea_issues, "_get", return_value=[]) as get:
            result = gitea_issues.issues("team/project", state="closed", page=2,
                                        query="crash & retry", milestone=7)
        self.assertEqual(result, {"issues": [], "page": 2})
        get.assert_called_once_with("/repos/team/project/issues?page=2&limit=30"
                                    "&state=closed&type=issues&q=crash+%26+retry&milestones=7")

    def test_wrong_issue_number_and_milestone_id_fail(self):
        with patch.object(gitea_issues, "_get", return_value={"id": 8, "number": 8}):
            with self.assertRaises(GiteaError):
                gitea_issues.issue("team/project", 7)
            with self.assertRaises(GiteaError):
                gitea_issues.milestone("team/project", 7)

    def test_wrong_state_is_not_sent(self):
        with patch.object(gitea_issues, "_get") as get:
            with self.assertRaises(GiteaError):
                gitea_issues.milestones("team/project", state="invalid")
        get.assert_not_called()
