"""Gitea Actions metadata and explicit workflow dispatch."""
import re
from urllib.parse import quote

from . import gitea as api


def _run(repository, run_id, sha):
    root, run_id, sha = api._repo_path(repository), api._number(run_id), api._sha(sha)
    path = f"{root}/actions/runs/{run_id}"
    run = api._object(api._get(path))
    repo = run.get("repository")
    if (type(run.get("id")) is not int or run["id"] != run_id or run.get("head_sha") != sha
            or not isinstance(repo, dict) or repo.get("full_name") != repository):
        raise api.GiteaError("Gitea run did not match the requested repository or commit")
    return path, api._number(repo.get("id"))


def ci_artifacts(repository, run_id, sha, page=1):
    query = api._page(page)
    path, repo_id = _run(repository, run_id, sha)
    data = api._object(api._get(path + "/artifacts" + query))
    total, rows = data.get("total_count"), data.get("artifacts")
    limit = api._PAGE_SIZE
    if (type(total) is not int or total < 0 or not isinstance(rows, list)
            or len(rows) != max(0, min(limit, total - (page - 1) * limit))):
        raise api.GiteaError("Unexpected Gitea artifact page")
    found = {}
    for value in rows:
        row = api._object(value)
        origin = api._object(row.get("workflow_run"))
        if (type(origin.get("id")) is not int or origin["id"] != run_id
                or type(origin.get("repository_id")) is not int or origin["repository_id"] != repo_id
                or origin.get("head_sha") != sha):
            raise api.GiteaError("Gitea artifact did not match the requested run")
        ident = api._number(row.get("id"))
        size = row.get("size_in_bytes")
        expired, name = row.get("expired"), api._label(row.get("name"))
        if ident in found or not name or type(size) is not int or size < 0 or type(expired) is not bool:
            raise api.GiteaError("Unexpected Gitea artifact metadata")
        found[ident] = {"id": ident, "name": name, "size_in_bytes": size,
                        "expired": expired, "expires_at": row.get("expires_at")}
    return {"run_id": run_id, "head_sha": sha, "artifacts": list(found.values()),
            "total_count": total, "page": page, "has_next": page * limit < total}


def workflow_dispatch(repository, workflow, ref, inputs=None):
    if not isinstance(workflow, str) or not re.fullmatch(r"[A-Za-z0-9._-]+\.ya?ml", workflow):
        raise api.GiteaError("Provide a workflow YAML filename")
    if not isinstance(ref, str) or not ref.strip():
        raise api.GiteaError("Provide the workflow ref")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in inputs.items()):
        raise api.GiteaError("Workflow inputs must map names to strings")
    path = f'{api._repo_path(repository)}/actions/workflows/{quote(workflow, safe="")}/dispatches?return_run_details=true'
    data = api._write(path, "POST", {"ref": ref, "inputs": inputs})
    ident = data.get("workflow_run_id") if isinstance(data, dict) else None
    if type(ident) is not int or ident <= 0:
        raise api.GiteaError("No confirmed run ID; inspect Gitea Actions before retrying")
    return {"run_id": ident, "repository": repository, "workflow": workflow, "ref": ref, "state": "submitted"}


def _run_control(repository, run_id, sha, action):
    path, _ = _run(repository, run_id, sha)
    api._write_empty(path + "/" + action, "POST")
    return {"run_id": run_id, "head_sha": sha, "state": "submitted"}


def rerun_failed(repository, run_id, sha):
    return _run_control(repository, run_id, sha, "rerun-failed-jobs")


def cancel_run(repository, run_id, sha):
    return _run_control(repository, run_id, sha, "cancel")
