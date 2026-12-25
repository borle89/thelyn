import unittest
from unittest.mock import patch

from homelab_commander import gitea_labels as labels


class LabelTests(unittest.TestCase):
    repo = "team/project"
    path = "/repos/team/project"

    def test_create_and_update_verify_fields(self):
        with patch.object(labels.api, "_write", side_effect=[
            {"id": 2, "name": "bug", "color": "00aa00", "exclusive": False},
            {"id": 2, "color": "ffaa00"},
        ]) as write:
            self.assertEqual(labels.label_create(self.repo, "bug", "00AA00", exclusive=False)["id"], 2)
            self.assertEqual(labels.label_update(self.repo, 2, color="#FFAA00")["color"], "ffaa00")
        self.assertEqual(write.call_args_list[0].args, (self.path + "/labels", "POST", {
            "name": "bug", "color": "#00aa00", "exclusive": False,
        }))
        self.assertEqual(write.call_args_list[1].args,
                         (self.path + "/labels/2", "PATCH", {"color": "#ffaa00"}))

    def test_add_and_remove_only_relationship(self):
        before = {"number": 7, "labels": [{"id": 3}]}
        after = {"number": 7, "labels": [{"id": 3}, {"id": 2}]}
        with patch.object(labels.api, "_get", side_effect=[before, after, after, before]), \
             patch.object(labels.api, "_write") as write, patch.object(labels.api, "_write_empty") as empty:
            self.assertEqual(labels.issue_label_add(self.repo, 7, 2)["label_ids"], [3, 2])
            self.assertEqual(labels.issue_label_remove(self.repo, 7, 2)["label_ids"], [3])
        write.assert_called_once_with(self.path + "/issues/7/labels", "POST", {"labels": [2]})
        empty.assert_called_once_with(self.path + "/issues/7/labels/2", "DELETE")

    def test_missing_readback_does_not_confirm_removal(self):
        with patch.object(labels.api, "_get", side_effect=[
            {"number": 7, "labels": [{"id": 2}]}, {"number": 7},
        ]), patch.object(labels.api, "_write_empty"):
            with self.assertRaisesRegex(labels.api.GiteaError, "outcome unknown"):
                labels.issue_label_remove(self.repo, 7, 2)

    def test_wrong_metadata_response_is_not_success(self):
        with patch.object(labels.api, "_write", return_value={"id": 2, "color": "ffffff"}):
            with self.assertRaisesRegex(labels.api.GiteaError, "outcome unknown"):
                labels.label_update(self.repo, 2, color="000000")
