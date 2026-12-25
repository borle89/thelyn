"""Real Git against a disposable bare remote through the generic MCP tools."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(shutil.which("git"), "requires Git")
class GitStdioTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "HOMELAB_COMMANDER_GITEA_URL": "https://vcs.example.invalid",
                    "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "fixture",
                    "HOMELAB_COMMANDER_GIT_CHECKOUTS": json.dumps({"team/demo": str(self.root / "editor")})}
        self.remote, self.source, self.editor = [self.root / name for name in ("remote.git", "source", "editor")]
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        self.git(self.root, "clone", str(self.remote), str(self.source))
        self.author(self.source)
        (self.source / "README.md").write_text("begin\n")
        self.git(self.source, "add", "README.md")
        self.git(self.source, "commit", "-m", "initial")
        self.git(self.source, "push", "origin", "HEAD:refs/heads/main")
        self.git(self.root, "clone", str(self.remote), str(self.editor))
        self.author(self.editor)
        self.head = self.git(self.editor, "rev-parse", "HEAD").strip()

    def author(self, path):
        self.git(path, "config", "user.name", "Commander Fixture")
        self.git(path, "config", "user.email", "commander@example.invalid")

    def git(self, path, *args):
        return subprocess.run(["git", "-C", str(path), *args], env=self.env, check=True,
                              capture_output=True, timeout=15).stdout.decode()

    def rpc(self, action, repo="team/demo", **parameters):
        route = {
            "git_status": "operation_query",
            "git_commit_patch": "operation_execute",
            "git_push": "operation_transfer",
            "git_fetch": "operation_transfer",
        }[action]
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "git-fixture", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": route, "arguments": {
                 "operation": f"gitea.{action}", "parameters": {"repository": repo, **parameters}}}},
        ]
        run = subprocess.run([sys.executable, "-m", "homelab_commander.server"], env=self.env,
                             input="\n".join(map(json.dumps, frames)) + "\n", text=True,
                             capture_output=True, check=True, timeout=20)
        result = next(r["result"] for r in map(json.loads, run.stdout.splitlines()) if r.get("id") == 2)
        return bool(result.get("isError")), result["content"][0]["text"]

    def test_patch_commit_and_verified_push_preserve_extensionless_and_binary_files(self):
        self.assertEqual(self.rpc("git_status"), (False, json.dumps({"commit": self.head, "clean": True})))
        (self.source / "Dockerfile").write_text("FROM scratch\n")
        (self.source / "demo.bin").write_bytes(b"\x00\x9b\x10\xff")
        self.git(self.source, "add", "Dockerfile", "demo.bin")
        diff = self.git(self.source, "diff", "--cached", "--binary")
        error, response = self.rpc("git_commit_patch", expected_head=self.head,
                                   patch=diff, message="Transfer files")
        self.assertFalse(error, response)
        commit = json.loads(response)["commit"]
        error, response = self.rpc("git_push", branch="smoke", expected_head=commit)
        self.assertFalse(error, response)
        self.assertEqual(json.loads(response), {"branch": "smoke", "commit": commit})
        self.assertEqual(self.git(self.remote, "show", "refs/heads/smoke:Dockerfile"), "FROM scratch\n")
        self.assertEqual(self.git(self.remote, "rev-parse", "refs/heads/smoke:demo.bin").strip(),
                         self.git(self.editor, "hash-object", "demo.bin").strip())
        self.assertEqual(json.loads(self.rpc("git_fetch", branch="main")[1])["commit"], self.head)
        self.assertEqual(self.git(self.editor, "rev-parse", "HEAD").strip(), commit)
        self.assertEqual(self.git(self.remote, "rev-parse", "refs/heads/main").strip(), self.head)

    def test_stale_head_unknown_repo_and_non_fast_forward_do_not_write(self):
        self.assertTrue(self.rpc("git_status", repo="other/repo")[0])
        self.assertTrue(self.rpc("git_push", branch="main", expected_head="a" * 40)[0])
        (self.source / "README.md").write_text("upstream\n")
        self.git(self.source, "commit", "-am", "upstream")
        self.git(self.source, "push", "origin", "main")
        upstream = self.git(self.source, "rev-parse", "HEAD").strip()
        (self.editor / "README.md").write_text("diverged\n")
        self.git(self.editor, "commit", "-am", "diverged")
        local = self.git(self.editor, "rev-parse", "HEAD").strip()
        self.assertTrue(self.rpc("git_push", branch="main", expected_head=local)[0])
        self.assertEqual(self.git(self.remote, "rev-parse", "HEAD").strip(), upstream)
