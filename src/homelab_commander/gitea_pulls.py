"""Gitea pull request and review operations."""
from .gitea import (GiteaError, _get, _number, _object, _page, _repo_path,
                    _rows, _sha, _write, _write_empty, pull_request)

_UNKNOWN = "Gitea write outcome unknown; check the pull request before retrying"
MERGE_METHODS = ("merge", "rebase", "rebase-merge", "squash", "fast-forward-only")


def _route(repository, number=None):
    root = _repo_path(repository) + "/pulls"
    return root if number is None else f"{root}/{_number(number)}"


def _review(row):
    reviewer = row.get("user")
    return {**{field: row.get(field) for field in ("id", "state", "body", "commit_id", "submitted_at")},
            "reviewer": reviewer.get("login") if isinstance(reviewer, dict) else None}


def reviews(repository, number, page=1):
    rows = _rows(_get(_route(repository, number) + "/reviews" + _page(page)))
    return {"reviews": [_review(row) for row in rows], "page": page}


def _match_head(repository, number, expected_head):
    expected_head = _sha(expected_head)
    current = pull_request(repository, number)
    if current["head_sha"] != expected_head:
        raise GiteaError("Gitea pull request head changed; reload the pull request")
    return current


def review_comment(repository, number, expected_head, body):
    current = _match_head(repository, number, expected_head)
    if current["state"] != "open" or current["merged"]:
        raise GiteaError("Gitea pull request is not open")
    route = _route(repository, number) + "/reviews"
    row = _write(route, "POST", {"commit_id": expected_head, "event": "COMMENT", "body": body})
    try:
        ident = _number(_object(row).get("id"))
        saved = _object(_get(f"{route}/{ident}"))
        if (_number(saved.get("id")) != ident or saved.get("commit_id") != expected_head
                or saved.get("state") not in ("COMMENT", "COMMENTED")):
            raise GiteaError(_UNKNOWN)
    except GiteaError:
        raise GiteaError(_UNKNOWN) from None
    return {"number": number, **_review(saved)}


def merge_pull(repository, number, expected_head, method="merge"):
    if method not in MERGE_METHODS:
        raise GiteaError("Unsupported Gitea merge method")
    current = _match_head(repository, number, expected_head)
    if current["merged"]:
        return {"number": number, "head_sha": expected_head, "merged": True, "changed": False}
    if current["state"] != "open":
        raise GiteaError("Gitea pull request is not open")
    _write_empty(_route(repository, number) + "/merge", "POST", {
        "do": method, "head_commit_id": expected_head, "force_merge": False,
        "merge_when_checks_succeed": False, "delete_branch_after_merge": False,
    })
    try:
        result = _match_head(repository, number, expected_head)
    except GiteaError:
        raise GiteaError(_UNKNOWN) from None
    if not result["merged"]:
        raise GiteaError(_UNKNOWN)
    return {"number": number, "head_sha": expected_head, "merged": True, "changed": True}


def _snapshot(repository, raw, expected_number=None):
    row = _object(raw)
    number = _number(row.get("number"))
    base, head = _object(row.get("base")), _object(row.get("head"))
    base_repo = base.get("repo")
    if ((expected_number is not None and number != expected_number)
            or (base_repo is not None and _object(base_repo).get("full_name") != repository)):
        raise GiteaError(_UNKNOWN)
    return {"number": number, "title": row.get("title"), "body": row.get("body"),
            "state": row.get("state"), "base": base.get("ref"), "head": head.get("ref"),
            "head_sha": _sha(head.get("sha")), "merged": row.get("merged") is True}


def pulls(repository, state="open", page=1):
    rows = _rows(_get(_route(repository) + _page(page, state=state)))
    return {"pull_requests": [_snapshot(repository, item) for item in rows], "page": page}


def create_pull(repository, head, base, title, body=""):
    raw = _write(_route(repository), "POST", {"head": head, "base": base, "title": title, "body": body})
    try:
        result = _snapshot(repository, raw)
        owner, sep, head_ref = head.partition(":")
        if not sep:
            head_ref = head
        head_repo = _object(raw["head"]).get("repo")
        if isinstance(head_repo, dict):
            full_name = head_repo.get("full_name", "")
            if not isinstance(full_name, str) or (full_name.split("/")[0] != owner if sep else full_name != repository):
                raise GiteaError(_UNKNOWN)
        if result["base"] != base or result["head"] != head_ref:
            raise GiteaError(_UNKNOWN)
    except GiteaError:
        raise GiteaError(_UNKNOWN) from None
    return result


def update_pull(repository, number, expected_head, **fields):
    if not fields:
        raise GiteaError("Provide at least one field to update")
    _match_head(repository, number, expected_head)
    raw = _write(_route(repository, number), "PATCH", fields)
    try:
        result = _snapshot(repository, raw, number)
        if result["head_sha"] != expected_head or any(result.get(key) != val for key, val in fields.items()):
            raise GiteaError(_UNKNOWN)
    except GiteaError:
        raise GiteaError(_UNKNOWN) from None
    return result
