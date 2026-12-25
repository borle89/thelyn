"""Issue tracker resources exposed by the Gitea API adapter."""
from .gitea import GiteaError, _get, _number, _object, _page, _repo_path, _rows, _write


def _fields(row, names):
    return {name: row.get(name) for name in names.split()}


def _login(user):
    return user.get("login") if isinstance(user, dict) else None


def _state_filter(state):
    if state not in ("open", "closed", "all"):
        raise GiteaError("state must be open, closed or all")
    return state


def _label(row):
    return _fields(row, "id name color description exclusive")


def _milestone(row):
    return _fields(row, "id title description state due_on open_issues closed_issues")


def _issue(row, *, detail=False):
    result = _fields(row, "number title state comments created_at updated_at closed_at")
    result["author"] = _login(row.get("user"))
    result["assignees"] = [login for user in (row.get("assignees") or []) if (login := _login(user))]
    result["labels"] = [_label(label) for label in (row.get("labels") or []) if isinstance(label, dict)]
    milestone = row.get("milestone")
    result["milestone"] = _fields(milestone, "id title state") if isinstance(milestone, dict) else None
    if detail:
        result["body"] = row.get("body")
    return result


def _list(repository, path, key, page, convert, **filters):
    data = _rows(_get(_repo_path(repository) + path + _page(page, **filters)))
    return {key: [convert(row) for row in data], "page": page}


def issues(repository, state="open", page=1, query=None, milestone=None):
    filters = {"state": _state_filter(state), "type": "issues"}
    if query is not None:
        filters["q"] = query
    if milestone is not None:
        filters["milestones"] = _number(milestone)
    return _list(repository, "/issues", "issues", page, _issue, **filters)


def issue(repository, number):
    number = _number(number)
    row = _object(_get(f"{_repo_path(repository)}/issues/{number}"))
    if row.get("number") != number or row.get("pull_request") is not None:
        raise GiteaError("Gitea issue did not match the requested issue number")
    return _issue(row, detail=True)


def issue_comments(repository, number, page=1):
    return _list(repository, f"/issues/{_number(number)}/comments", "comments", page, _comment)


def _comment(row):
    return {**_fields(row, "id body created_at updated_at"), "author": _login(row.get("user"))}


def milestones(repository, state="all", page=1):
    return _list(repository, "/milestones", "milestones", page, _milestone,
                 state=_state_filter(state))


def milestone(repository, milestone_id):
    ident = _number(milestone_id)
    row = _object(_get(f"{_repo_path(repository)}/milestones/{ident}"))
    if row.get("id") != ident:
        raise GiteaError("Gitea milestone did not match the requested ID")
    return _milestone(row)


def labels(repository, page=1):
    return _list(repository, "/labels", "labels", page, _label)


def _change(repository, path, method, fields, projector, id_key, expected=None):
    if not fields:
        raise GiteaError("provide at least one field to update")
    result = _write(_repo_path(repository) + path, method, fields)
    if (not isinstance(result, dict) or type(result.get(id_key)) is not int
            or result[id_key] < 1 or (expected is not None and result[id_key] != expected)):
        raise GiteaError("Gitea write outcome unknown; check the resource before retrying")
    return projector(result)


def create_issue(repository, title, **fields):
    return _change(repository, "/issues", "POST", {"title": title, **fields}, _issue, "number")


def update_issue(repository, number, **fields):
    number = _number(number)
    return _change(repository, f"/issues/{number}", "PATCH", fields, _issue, "number", number)


def create_issue_comment(repository, number, body):
    path = f"/issues/{_number(number)}/comments"
    return _change(repository, path, "POST", {"body": body}, _comment, "id")


def create_milestone(repository, title, **fields):
    return _change(repository, "/milestones", "POST", {"title": title, **fields}, _milestone, "id")


def update_milestone(repository, milestone_id, **fields):
    ident = _number(milestone_id)
    return _change(repository, f"/milestones/{ident}", "PATCH", fields, _milestone, "id", ident)
