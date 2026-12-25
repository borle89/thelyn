import unittest
from unittest.mock import patch

from homelab_commander import gitea_boards as board
from homelab_commander.gitea import GiteaError

REPO = "team/project"
ROOT = "/repos/" + REPO
PROJECTS = ROOT + "/projects"
PROJECT = PROJECTS + "/2"
PAGE = "?page=1&limit=30"
BASE = {"id": 2, "repo_id": 1, "type": "repository", "state": "open", "title": "Work"}
COL1 = {"id": 3, "project_id": 2, "title": "To do"}
COL2 = {"id": 4, "project_id": 2, "title": "Done"}
CARD = {"id": 89, "number": 7, "title": "Fix", "state": "open"}


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.column_order = [COL1, COL2]
        self.current = 3
        self.reads = {ROOT: {"id": 1, "full_name": REPO, "has_projects": True},
                      PROJECT: BASE, PROJECT + "/columns/3": COL1, PROJECT + "/columns/4": COL2,
                      ROOT + "/issues/7": CARD, PROJECTS + PAGE + "&state=all": [BASE]}
        p = patch.object(board, "_get", side_effect=self.get)
        p.start()
        self.addCleanup(p.stop)

    def get(self, path):
        if path in self.reads:
            return self.reads[path]
        if path == PROJECT + "/columns" + PAGE:
            return self.column_order
        for column in (3, 4):
            if path == f"{PROJECT}/columns/{column}/issues" + PAGE:
                return [self.reads[ROOT + "/issues/7"]] if self.current == column else []
        raise AssertionError(f"Unexpected path: {path}")

    def test_lists_bound_boards_columns_and_cards(self):
        self.assertEqual(board.boards(REPO, state="all")["boards"][0]["title"], "Work")
        self.assertEqual([c["id"] for c in board.columns(REPO, 2)["columns"]], [3, 4])
        self.reads[ROOT + "/issues/7"] = {**CARD, "pull_request": {"merged": False}}
        self.assertEqual(board.cards(REPO, 2, 3)["cards"][0]["kind"], "pull_request")
        self.reads[PROJECT + "/columns/3"] = {**COL1, "project_id": 1}
        with self.assertRaisesRegex(GiteaError, "did not match"):
            board.cards(REPO, 2, 3)

    def test_create_and_update_boards_and_columns(self):
        with patch.object(board, "_write", return_value=BASE) as write:
            self.assertEqual(board.create_board(REPO, "Work", template_type="basic_kanban")["id"], 2)
        write.assert_called_once_with(PROJECTS, "POST", {"title": "Work", "template_type": "basic_kanban"})
        with patch.object(board, "_write", return_value={**BASE, "state": "closed"}) as write:
            self.assertEqual(board.update_board(REPO, 2, state="closed")["state"], "closed")
        write.assert_called_once_with(PROJECT, "PATCH", {"title": "Work", "state": "closed"})
        with patch.object(board, "_write", return_value=COL2) as write:
            self.assertEqual(board.create_column(REPO, 2, "Done")["id"], 4)
        write.assert_called_once_with(PROJECT + "/columns", "POST", {"title": "Done"})
        with patch.object(board, "_write", return_value={**COL1, "color": "124abc"}) as write:
            self.assertEqual(board.update_column(REPO, 2, 3, color="124ABC")["id"], 3)
        write.assert_called_once_with(PROJECT + "/columns/3", "PATCH", {"title": "To do", "color": "#124abc"})

    def test_reorder_checks_exact_column_set_and_observed_order(self):
        def reorder(*args):
            self.column_order = [COL2, COL1]
        with patch.object(board, "_write_empty", side_effect=reorder) as write:
            with self.assertRaisesRegex(GiteaError, "does not list every column"):
                board.reorder_columns(REPO, 2, [4, 4])
            self.assertTrue(board.reorder_columns(REPO, 2, [4, 3])["changed"])
        write.assert_called_once_with(PROJECT + "/columns/move", "POST", {"column_ids": [4, 3]})

    def test_move_uses_global_id_and_compares_expected_position(self):
        def move(*args):
            self.current = 4
        with patch.object(board, "_write_empty", side_effect=move) as write:
            with self.assertRaisesRegex(GiteaError, "position changed"):
                board.move_card(REPO, 2, 7, 4, 0)
            self.assertEqual(board.move_card(REPO, 2, 7, 4, 3)["column"], 4)
            self.assertFalse(board.move_card(REPO, 2, 7, 4, 4)["changed"])
        write.assert_called_once_with(PROJECT + "/issues/89/move", "POST", {"column_id": 4})

    def test_add_route_and_uncertain_readback_without_retry(self):
        self.current = 0
        with patch.object(board, "_write_empty") as write:
            with self.assertRaisesRegex(GiteaError, "outcome unknown"):
                board.move_card(REPO, 2, 7, 4, 0)
        write.assert_called_once_with(PROJECT + "/columns/4/issues/89", "POST")
