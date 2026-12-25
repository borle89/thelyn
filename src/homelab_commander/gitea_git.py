"""Normal Git in separately configured checkouts, exposed through the common API."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

from . import gitea
from .targets import current_target


_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


class GitError(gitea.GiteaError):
    """Fixed errors; never expose Git output, URL credentials, or patch content."""


class GiteaGit:
    def __init__(self, checkout: Path):
        if not checkout.is_absolute() or not checkout.is_dir():
            raise GitError("Configure an existing local Git checkout")
        self.checkout = checkout

    def _run(self, *args, data=None, failure="Git operation failed or was not confirmed") -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(self.checkout), *args], input=data,
                stdin=subprocess.DEVNULL if data is None else None, capture_output=True,
                text=True, errors="replace", timeout=90,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, check=False,
            )
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            raise GitError(failure) from None
        if result.returncode:
            raise GitError(failure)
        return result.stdout.strip()

    def _branch(self, branch: str) -> str:
        if not isinstance(branch, str) or not branch or branch.startswith("-") or "\0" in branch:
            raise GitError("Invalid Git branch")
        ref = f"refs/heads/{branch}"
        self._run("check-ref-format", ref, failure="Invalid Git branch")
        return ref

    def _head(self, ref):
        commit = self._run("rev-parse", "--verify", ref)
        if not _OID.fullmatch(commit):
            raise GitError("Git did not identify a commit")
        return commit

    def status(self):
        return {"commit": self._head("HEAD^{commit}"),
                "clean": not self._run("status", "--porcelain", "--untracked-files=normal")}

    def fetch(self, branch):
        ref = self._branch(branch)
        self._run("fetch", "--no-tags", "origin", ref)
        return {"branch": branch, "commit": self._head("FETCH_HEAD^{commit}")}

    def commit_patch(self, expected_head, patch, message):
        state = self.status()
        if state["commit"] != expected_head or not state["clean"]:
            raise GitError("Checkout moved or has uncommitted changes")
        if not patch.strip() or not message.strip():
            raise GitError("Provide a Git patch and commit message")
        self._run("apply", "--check", "--index", "-", data=patch, failure="Patch does not match the checkout")
        self._run("apply", "--index", "-", data=patch, failure="Git did not apply the patch")
        self._run("commit", "-m", message, failure="Patch is staged, but Git did not confirm the commit")
        return {"previous_commit": expected_head, "commit": self._head("HEAD^{commit}")}

    def push(self, branch, expected_head):
        ref = self._branch(branch)
        head = self._head("HEAD^{commit}")
        if head != expected_head:
            raise GitError("Local HEAD does not match the requested commit")
        self._run("push", "origin", f"{head}:{ref}")
        observed = self._run("ls-remote", "--refs", "origin", ref).splitlines()
        if observed != [f"{head}\t{ref}"]:
            raise GitError("Git push was not verified on the remote branch")
        return {"branch": branch, "commit": head}


def _git(repository):
    gitea._repo_path(repository)
    try:
        selected = current_target("gitea")
        paths = (selected.get("git_checkouts", {}) if selected is not None else
                 json.loads(os.environ.get("HOMELAB_COMMANDER_GIT_CHECKOUTS", "{}")))
        checkout = paths[repository]
        if not isinstance(checkout, str) or not checkout:
            raise ValueError
        return GiteaGit(Path(checkout))
    except (ValueError, KeyError, TypeError):
        raise GitError("No Git checkout configured for this repository") from None


def status(repository):
    return _git(repository).status()


def fetch(repository, branch):
    return _git(repository).fetch(branch)


def commit_patch(repository, expected_head, patch, message):
    return _git(repository).commit_patch(expected_head, patch, message)


def push(repository, branch, expected_head):
    return _git(repository).push(branch, expected_head)
