"""Read and update repository text files through the configured Gitea API."""
from __future__ import annotations

import base64
import binascii
from urllib.parse import quote, urlencode

from .gitea import (GiteaError, _get, _json_response, _number, _object, _repo_path,
                    _request_bytes, _sha, _write_empty)


def _path(repository, path):
    parts = path.split("/")
    if any(p in {"", ".", ".."} or "\\" in p or
           any(ord(c) < 32 or ord(c) == 127 for c in p) for p in parts):
        raise GiteaError("expected a repository-relative file path")
    return _repo_path(repository) + "/contents/" + "/".join(quote(p, safe="") for p in parts)


def _file(endpoint, ref, path):
    raw, token = _request_bytes(endpoint + "?" + urlencode({"ref": ref}))
    row = _object(_json_response(raw, token))
    if (row.get("type") != "file" or row.get("path") != path or
            row.get("encoding") != "base64" or not isinstance(row.get("content"), str)):
        raise GiteaError("Gitea did not return the requested regular file")
    try:
        data = base64.b64decode("".join(row["content"].split()), validate=True)
        if token.encode("ascii") in data:
            raise GiteaError("file contains the active Gitea credential")
        content = data.decode("utf-8")
    except (binascii.Error, UnicodeError):
        raise GiteaError("Gitea contents must be a UTF-8 text file") from None
    return {"path": path, "blob_sha": _sha(row.get("sha")), "content": content}


def file_read(repository, path, ref):
    return _file(_path(repository, path), ref, path)


def file_update(repository, path, base, new_branch, expected_blob, content, message):
    endpoint = _path(repository, path)
    expected_blob = _sha(expected_blob)
    if base.removeprefix("refs/heads/") == new_branch.removeprefix("refs/heads/"):
        raise GiteaError("choose a new review branch, not the base branch")
    return _update(endpoint, path, base, new_branch, expected_blob, content, message)


def _update(endpoint, path, base, new_branch, expected_blob, content, message):
    previous = _file(endpoint, base, path)
    if previous["blob_sha"] != expected_blob:
        raise GiteaError("Gitea file changed; read it again before updating")
    if previous["content"] == content:
        raise GiteaError("Gitea file already has the requested content")
    raw, token = _request_bytes(endpoint, method="PUT", payload={
        "branch": base, "sha": expected_blob,
        **({"new_branch": new_branch} if new_branch is not None else {}),
        "message": message, "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
    })
    branch = new_branch if new_branch is not None else base
    try:
        result = _object(_json_response(raw, token, mutating=True))
        commit = _sha(_object(result.get("commit")).get("sha"))
        uploaded = _file(endpoint, commit, path)
        if uploaded["content"] != content or uploaded != _file(endpoint, branch, path):
            raise GiteaError("file readback differs")
    except GiteaError:
        raise GiteaError("Gitea write outcome unverified; inspect the review branch before retrying") from None
    return {"path": path, "branch": branch, "commit_sha": commit,
            "blob_sha": uploaded["blob_sha"], "verified": True}


def _pr_head(repository, number):
    row = _object(_get(f"{_repo_path(repository)}/pulls/{_number(number)}"))
    return _pr_source(row, repository, number)


def _pr_source(row, repository, number):
    head = _object(row.get("head"))
    if (_number(row.get("number")) != number or row.get("state") != "open"
            or row.get("merged") is not False):
        raise GiteaError("Gitea pull request is not open")
    if _object(head.get("repo")).get("full_name") != repository:
        raise GiteaError("Gitea pull request head is not in this repository")
    branch = head.get("ref")
    if not isinstance(branch, str) or not branch.strip():
        raise GiteaError("Gitea pull request did not return a source branch")
    return branch, _sha(head.get("sha"))


def pull_request_file_update(repository, number, path, expected_head, expected_blob,
                             content, message):
    """Update an existing text file in the source branch of an open PR."""
    endpoint = _path(repository, path)
    expected_head, expected_blob = _sha(expected_head), _sha(expected_blob)
    branch, head = _pr_head(repository, number)
    if head != expected_head:
        raise GiteaError("Gitea pull request head changed; reload the pull request")
    result = _update(endpoint, path, branch, None, expected_blob, content, message)
    try:
        if _pr_head(repository, number) != (branch, result["commit_sha"]):
            raise GiteaError("Gitea pull request head differs after write")
    except GiteaError:
        raise GiteaError("Gitea write outcome unverified; inspect the pull request before retrying") from None
    return {"number": number, **result}


def pull_request_file_create(repository, number, path, expected_head, content, message):
    """Add a new UTF-8 file only to the source branch of an open PR."""
    endpoint = _path(repository, path)
    expected_head = _sha(expected_head)
    branch, head = _pr_head(repository, number)
    if head != expected_head:
        raise GiteaError("Gitea pull request head changed; reload the pull request")
    repository_meta = _object(_get(_repo_path(repository)))
    default_branch = repository_meta.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch or branch == default_branch:
        raise GiteaError("choose a pull request review branch, not the default branch")
    raw, token = _request_bytes(endpoint, method="POST", payload={
        "branch": branch, "message": message,
        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
    })
    try:
        result = _object(_json_response(raw, token, mutating=True))
        commit = _sha(_object(result.get("commit")).get("sha"))
        uploaded = _file(endpoint, commit, path)
        if uploaded["content"] != content or uploaded != _file(endpoint, branch, path):
            raise GiteaError("new file readback differs")
        if _pr_head(repository, number) != (branch, commit):
            raise GiteaError("Gitea pull request head differs after creation")
    except GiteaError:
        raise GiteaError("Gitea write outcome unverified; inspect the review branch before retrying") from None
    return {"path": path, "branch": branch, "commit_sha": commit,
            "blob_sha": uploaded["blob_sha"], "number": number, "verified": True}


def pull_request_branch_update(repository, number, expected_head, expected_base):
    """Merge a PR's current base into its source branch; never merge the PR."""
    repo = _repo_path(repository)
    endpoint = f"{repo}/pulls/{_number(number)}"
    expected_head, expected_base = _sha(expected_head), _sha(expected_base)
    before = _object(_get(endpoint))
    branch, head = _pr_source(before, repository, number)
    base = _object(before.get("base"))
    base_ref = base.get("ref")
    if not isinstance(base_ref, str) or not base_ref or branch == base_ref:
        raise GiteaError("Gitea did not return distinct source and base branches")
    if head != expected_head or _sha(base.get("sha")) != expected_base:
        raise GiteaError("Gitea pull request source or base changed; reload the pull request")
    default_branch = _object(_get(repo)).get("default_branch")
    if not isinstance(default_branch, str) or not default_branch or branch == default_branch:
        raise GiteaError("choose a pull request review branch, not the default branch")
    try:
        _write_empty(endpoint + "/update?style=merge", "POST")
    except GiteaError as exc:
        if str(exc).endswith("(HTTP 409)"):
            raise GiteaError("Gitea could not update the pull request branch (HTTP 409); check for conflicts before retrying") from None
        raise
    try:
        after = _object(_get(endpoint))
        name, updated = _pr_source(after, repository, number)
        new_base = _object(after.get("base"))
        if (name != branch or updated == head or new_base.get("ref") != base_ref
                or _sha(new_base.get("sha")) != expected_base):
            raise GiteaError("pull request branch readback differed")
    except GiteaError:
        raise GiteaError("Gitea update outcome unverified; inspect the pull request before retrying") from None
    return {"number": number, "branch": branch, "base": base_ref,
            "base_sha": expected_base, "previous_head": head, "head_sha": updated, "verified": True}
