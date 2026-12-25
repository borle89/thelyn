"""Read-only, repository-relative requests to the configured Gitea API."""

from __future__ import annotations

import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .credentials import resolve_token
from .targets import TargetConfigError, current_target, load_target_map


class GiteaError(Exception):
    """Fixed operator-facing error; does not expose Gitea response bodies."""


_REPO_PART = re.compile(r"[A-Za-z0-9_.-]+\Z")
_SHA = re.compile(r"[a-f0-9]{40}\Z")
_STATE = re.compile(r"[a-z][a-z0-9_-]{0,39}\Z")
_MAX_JSON = 2 * 1024 * 1024
_MAX_LOG = 4 * 1024 * 1024
_PAGE_SIZE = 30
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
_AUTH = re.compile(r"(?i)\b(?:bearer|basic|token)\s+[A-Za-z0-9._~+/-]+=*")
_ASSIGNMENT = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]+)[\x22\x27]?\s*[=:]")
_SECRET_MARKERS = ("password", "passwd", "secret", "token", "apikey", "authorization", "accesskey")
_KNOWN_CREDENTIAL = re.compile(
    r"(?:\b(?:gh[pousr]_|github_pat_|gitea_|glpat-|sk-|xox[baprs]-)[A-Za-z0-9_-]{12,}"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)
_URL_USERINFO = re.compile(r"(https?://)[^/\s@]+@", re.I)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_target(base, reference):
    if not isinstance(base, str) or not isinstance(reference, str):
        raise GiteaError("invalid configured Gitea endpoint")
    try:
        split = urlsplit(base)
        port = split.port
    except ValueError:
        raise GiteaError("invalid configured Gitea endpoint") from None
    if (split.scheme not in ("http", "https") or not split.hostname or split.username is not None
            or split.password is not None or split.query or split.fragment or port == 0
            or not reference or any(ord(char) <= 32 or ord(char) >= 127 for char in base)):
        raise GiteaError("Gitea HTTP(S) endpoint or credential not configured")
    return base.rstrip("/") + "/api/v1", reference


def configured_gitea_targets(environ=None):
    env = os.environ if environ is None else environ
    if not env.get("HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG"):
        base = env.get("HOMELAB_COMMANDER_GITEA_URL")
        reference = env.get("HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF")
        return {"default": {"url": base, "credential_ref": reference}} if base and reference else {}
    try:
        targets = load_target_map(env["HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG"])
        for entry in targets.values():
            if not {"url", "credential_ref"} <= set(entry) <= {"url", "credential_ref", "git_checkouts"}:
                raise TargetConfigError("invalid named Gitea target")
            _validate_target(entry["url"], entry["credential_ref"])
            checkouts = entry.get("git_checkouts", {})
            if not isinstance(checkouts, dict) or any(
                not isinstance(checkout, str) or not checkout.startswith("/")
                for checkout in checkouts.values()
            ):
                raise TargetConfigError("invalid Gitea checkout mapping")
            for repository in checkouts:
                _repo_path(repository)
        return targets
    except GiteaError as exc:
        raise TargetConfigError("invalid named Gitea target") from exc


def _config():
    selected = current_target("gitea")
    if selected is None and os.environ.get("HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG"):
        raise GiteaError("Select a configured Gitea target")
    base, reference = _validate_target(
        selected["url"] if selected is not None else os.environ.get("HOMELAB_COMMANDER_GITEA_URL", ""),
        selected["credential_ref"] if selected is not None else os.environ.get("HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF", ""),
    )
    try:
        token = resolve_token(reference)
    except Exception:
        raise GiteaError("configured Gitea credential unavailable") from None
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]{12,2048}", token):
        raise GiteaError("invalid configured Gitea credential")
    return base, token


def _repo_path(value):
    fields = value.split("/") if isinstance(value, str) else []
    if len(fields) != 2 or not all(_REPO_PART.fullmatch(x) and x not in {".", ".."} for x in fields):
        raise GiteaError("expected repository as owner/name")
    return "/repos/" + "/".join(quote(x, safe="") for x in fields)


def _number(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise GiteaError("expected positive Gitea number")
    return value


def _sha(value):
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise GiteaError("expected full commit SHA")
    return value


def _object(value):
    if not isinstance(value, dict):
        raise GiteaError("unexpected Gitea response")
    return value


def _state(value):
    return value if isinstance(value, str) and _STATE.fullmatch(value) else None


def _rows(value, limit=_PAGE_SIZE):
    if not isinstance(value, list):
        raise GiteaError("unexpected Gitea response page")
    return [_object(row) for row in value[:limit]]


def _page(page, **filters):
    if type(page) is not int or page < 1:
        raise GiteaError("page must be a positive integer")
    return "?" + urlencode({"page": page, "limit": _PAGE_SIZE, **filters})


def _request_bytes(path, *, raw=False, method="GET", payload=None, empty_ok=False):
    base, token = _config()
    limit = _MAX_LOG if raw else _MAX_JSON
    mutating = method != "GET"
    failure = ("Gitea write outcome unknown; check the resource before retrying"
               if mutating else "Gitea read failed")
    headers = {"Accept": "text/plain" if raw else "application/json", "Authorization": "token " + token}
    data = None
    if mutating and payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = Request(base + path, headers=headers, data=data, method=method)
    try:
        with build_opener(_NoRedirect()).open(req, timeout=10) as response:
            accepted = (200, 201, 204) if empty_ok else (200, 201) if mutating else (200,)
            if response.status not in accepted:
                raise GiteaError(failure if mutating else "unexpected Gitea response")
            result = response.read(limit + 1)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise GiteaError("Gitea rejected this credential or operation") from None
        if exc.code == 404:
            raise GiteaError("Gitea repository, object or endpoint not found") from None
        if 300 <= exc.code < 400:
            raise GiteaError("Gitea redirect refused; check the configured endpoint") from None
        if mutating and exc.code in (400, 409, 422):
            raise GiteaError(f"Gitea rejected the change (HTTP {exc.code})") from None
        raise GiteaError(failure) from None
    except (OSError, URLError, ValueError):
        raise GiteaError(failure) from None
    if len(result) > limit:
        raise GiteaError(failure if mutating else "Gitea response exceeded its size limit")
    return result, token


def _get_bytes(path, *, raw=False):
    return _request_bytes(path, raw=raw)


def _json_response(body, token, *, mutating=False):
    try:
        return json.loads(body.replace(token.encode("ascii"), b"[redacted]"))
    except (ValueError, RecursionError):
        if mutating:
            raise GiteaError("Gitea write outcome unknown; check the resource before retrying") from None
        raise GiteaError("invalid Gitea JSON response") from None


def _get(path):
    return _json_response(*_get_bytes(path))


def _write(path, method, payload):
    if method not in ("POST", "PATCH"):
        raise ValueError("unsupported Gitea write method")
    return _json_response(*_request_bytes(path, method=method, payload=payload), mutating=True)


def _write_empty(path, method, payload=None):
    """Submit one mutation whose result is verified via a separate read."""
    if method not in ("POST", "PATCH", "DELETE"):
        raise ValueError("unsupported Gitea write method")
    _request_bytes(path, method=method, payload=payload, empty_ok=True)


def _release_metadata(row):
    row = _object(row)
    tag, draft, prerelease = row.get("tag_name"), row.get("draft"), row.get("prerelease")
    if not isinstance(tag, str) or not tag or type(draft) is not bool or type(prerelease) is not bool:
        raise GiteaError("unexpected Gitea release metadata")
    return {"tag": tag, "draft": draft, "prerelease": prerelease}


def releases(repository, page=1):
    """List release metadata visible to the configured account."""
    rows = _rows(_get(f"{_repo_path(repository)}/releases" + _page(page)))
    return {"page": page, "releases": [_release_metadata(row) for row in rows]}


def create_release(repository, tag, draft, name=None, body=None, prerelease=False,
                   target_commitish=None, tag_message=None):
    """Create one release using the configured account and normal Gitea permissions."""
    payload = {"tag_name": tag, "draft": draft, "prerelease": prerelease}
    payload.update({k: v for k, v in {"name": name, "body": body, "target_commitish": target_commitish,
                                     "tag_message": tag_message}.items() if v is not None})
    row = _write(f"{_repo_path(repository)}/releases", "POST", payload)
    try:
        actual = _release_metadata(row)
        if actual == {"tag": tag, "draft": draft, "prerelease": prerelease}:
            return {"id": _number(row.get("id")), **actual}
    except GiteaError:
        pass
    raise GiteaError("Gitea release outcome unverified; inspect the release list before retrying")


def pull_request(repository, number):
    data = _object(_get(f"{_repo_path(repository)}/pulls/{_number(number)}"))
    if type(data.get("number")) is not int or data["number"] != number:
        raise GiteaError("Gitea pull request did not match the requested number")
    base, head = _object(data.get("base")), _object(data.get("head"))
    if base.get("repo") is not None and _object(base["repo"]).get("full_name") != repository:
        raise GiteaError("Gitea pull request did not match the requested repository")
    return {"number": number, "state": _state(data.get("state")),
            "merged": data.get("merged") is True, "draft": data.get("draft") is True,
            "base_sha": _sha(base.get("sha")), "head_sha": _sha(head.get("sha"))}


def commit_status(repository, sha, page=1):
    data = _object(_get(f"{_repo_path(repository)}/commits/{_sha(sha)}/status{_page(page)}"))
    if data.get("sha") != sha:
        raise GiteaError("Gitea status did not match the requested commit")
    rows = _rows(data.get("statuses"))
    entries = [{"context": _label(row.get("context")), "state": _state(row.get("status", row.get("state")))}
               for row in rows]
    return {"head_sha": sha, "state": _state(data.get("state")) if entries else None,
            "statuses": entries, "page": page}


def ci_runs(repository, sha, page=1):
    data = _object(_get(f"{_repo_path(repository)}/actions/runs{_page(page, head_sha=_sha(sha))}"))
    runs = [{"id": _number(row.get("id")), "head_sha": sha,
             "workflow": _label(row.get("name")), "status": _state(row.get("status")),
             "conclusion": _state(row.get("conclusion"))}
            for row in _rows(data.get("workflow_runs")) if row.get("head_sha") == sha]
    return {"head_sha": sha, "runs": runs, "page": page}


def pr_checks(repository, number):
    """Read the checks and run IDs for one stable observed PR head."""
    first = pull_request(repository, number)
    head = first["head_sha"]
    status = commit_status(repository, head)
    runs = ci_runs(repository, head)
    # A push may land between these reads. Do not return old green checks as
    # the current PR status even if each individual result was exact-SHA bound.
    last = pull_request(repository, number)
    if last["head_sha"] != head:
        raise GiteaError("PR head changed while reading CI; retry")
    return {"pull_request": last, "status": status, "runs": runs}


def ci_jobs(repository, run_id, sha, page=1):
    root, run_id, sha = _repo_path(repository), _number(run_id), _sha(sha)
    run = _object(_get(f"{root}/actions/runs/{run_id}"))
    if type(run.get("id")) is not int or run["id"] != run_id or run.get("head_sha") != sha:
        raise GiteaError("Gitea run did not match the requested commit")
    data = _object(_get(f"{root}/actions/runs/{run_id}/jobs{_page(page)}"))
    jobs = []
    for row in _rows(data.get("jobs")):
        if row.get("head_sha") != sha or row.get("run_id") != run_id or type(row.get("run_id")) is not int:
            continue
        steps = row.get("steps")
        jobs.append({"id": _number(row.get("id")), "name": _label(row.get("name")),
                     "status": _state(row.get("status")), "conclusion": _state(row.get("conclusion")),
                     "steps": [{"name": _label(step.get("name")), "conclusion": _state(step.get("conclusion"))}
                               for step in _rows(steps if steps is not None else [], 100)],
                     "steps_complete": isinstance(steps, list) and len(steps) <= 100})
    return {"run_id": run_id, "head_sha": sha, "jobs": jobs, "page": page}


def _redact(text, token=None):
    text = _ANSI.sub("", text)
    text = "".join(c for c in text if c.isprintable() or c in "\n\r\t")
    if token:
        text = text.replace(token, "[redacted]")
    text = _PRIVATE_KEY.sub("[private key redacted]", text)
    text = _URL_USERINFO.sub(r"\1[redacted]@", text)
    text = _AUTH.sub("[authorization redacted]", text)
    text = _KNOWN_CREDENTIAL.sub("[credential redacted]", text)
    def line_safe(line):
        if len(line) > 16000:
            return "[oversized log line omitted]"
        for match in _ASSIGNMENT.finditer(line):
            key = re.sub(r"[^a-z0-9]", "", match[1].lower())
            if any(marker in key for marker in _SECRET_MARKERS):
                return "[sensitive log line redacted]"
        return line

    return "\n".join(map(line_safe, text.splitlines()))


def _label(value):
    return _redact(value[:512])[:180] if isinstance(value, str) else None


def ci_job_log(repository, job_id, sha, lines=80):
    root, job_id, sha = _repo_path(repository), _number(job_id), _sha(sha)
    if type(lines) is not int or not 1 <= lines <= 200:
        raise GiteaError("log lines must be between 1 and 200")
    job = _object(_get(f"{root}/actions/jobs/{job_id}"))
    if type(job.get("id")) is not int or job["id"] != job_id or job.get("head_sha") != sha:
        raise GiteaError("Gitea job did not match the requested commit")
    raw, token = _get_bytes(f"{root}/actions/jobs/{job_id}/logs", raw=True)
    redacted = _redact(raw.decode("utf-8", errors="replace"), token).splitlines()
    encoded = "\n".join(redacted[-lines:]).encode("utf-8")
    return {"job_id": job_id, "head_sha": sha, "text": encoded[-12000:].decode("utf-8", errors="ignore"),
            "truncated": len(redacted) > lines or len(encoded) > 12000}
