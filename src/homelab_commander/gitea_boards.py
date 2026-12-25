"""Gitea project boards and cards."""
from .gitea import GiteaError, _PAGE_SIZE, _get, _number, _object, _page, _repo_path, _rows, _write, _write_empty
from .gitea_labels import color_value

_UNKNOWN = "Gitea write outcome unknown; check the resource before retrying"


def _id(row, field="id"):
    return _number(row.get(field))


def _projection(row, keys):
    return {key: row.get(key) for key in keys.split()}


def _repo(repository):
    path = _repo_path(repository)
    row = _object(_get(path))
    if row.get("full_name") != repository:
        raise GiteaError("Gitea response did not match the repository")
    if row.get("has_projects") is False:
        raise GiteaError("Gitea projects are not enabled for this repository")
    return path, _id(row)


def _board(value, repo_id, project=None):
    row = _object(value)
    ident = _id(row)
    if row.get("type") != "repository" or _id(row, "repo_id") != repo_id or project not in (None, ident):
        raise GiteaError("Gitea response did not match the repository board")
    return _projection(row, "id title description state card_type template_type num_open_issues num_closed_issues")


def _column(value, project, column_id=None):
    row = _object(value)
    ident = _id(row)
    if _id(row, "project_id") != project or column_id not in (None, ident):
        raise GiteaError("Gitea response did not match the board column")
    return _projection(row, "id title color default sorting")


def _card(row):
    return {"id": _id(row), "number": _id(row, "number"), "title": row.get("title"),
            "state": row.get("state"), "kind": "pull_request" if row.get("pull_request") is not None else "issue"}


def _items(path, page, **filters):
    data = _get(path + _page(page, **filters))
    if not isinstance(data, list) or len(data) > _PAGE_SIZE:
        raise GiteaError("Gitea returned an invalid project page")
    return _rows(data)


def _listing(items, page, key):
    return {key: items, "page": page, "next_page": page + 1 if len(items) == _PAGE_SIZE else None}


def _all(path):
    previous = set()
    from itertools import count
    for page in count(1):
        items = _items(path, page)
        ids = {_id(item) for item in items}
        if len(ids) != len(items) or previous.intersection(ids):
            raise GiteaError("Gitea returned overlapping pages; reload the board")
        previous.update(ids)
        yield from items
        if len(items) < _PAGE_SIZE:
            return


def _project(repository, project, *, write=False):
    path, repo_id = _repo(repository)
    path += f"/projects/{_number(project)}"
    board = _board(_get(path), repo_id, project)
    if write and board["state"] != "open":
        raise GiteaError("Gitea board is closed")
    return path, repo_id, board


def boards(repository, state="open", page=1):
    path, repo_id = _repo(repository)
    return _listing([_board(row, repo_id) for row in _items(path + "/projects", page, state=state)], page, "boards")


def columns(repository, project, page=1):
    path, _, _ = _project(repository, project)
    return _listing([_column(row, project) for row in _items(path + "/columns", page)], page, "columns")


def cards(repository, project, column_id, page=1):
    path, _, _ = _project(repository, project)
    path += f"/columns/{_number(column_id)}"
    _column(_get(path), project, column_id)
    return _listing([_card(row) for row in _items(path + "/issues", page)], page, "cards")


def _save(path, method, fields, project_result):
    if "color" in fields:
        fields["color"] = color_value(fields["color"])
    raw = _write(path, method, fields)
    try:
        result = project_result(raw)
        for key, value in fields.items():
            if key == "template_type":
                continue  # Gitea may omit the create-only field in its response.
            observed = result.get(key)
            if key == "color":
                observed = color_value(observed)
            if type(observed) is not type(value) or observed != value:
                raise GiteaError(_UNKNOWN)
        return result
    except GiteaError:
        raise GiteaError(_UNKNOWN) from None


def _with_title(current, fields):
    if not fields:
        raise GiteaError("Provide at least one field to update")
    title = fields.get("title", current.get("title"))
    if not isinstance(title, str) or not title:
        raise GiteaError("Current title unavailable; supply a title")
    return {"title": title, **fields}


def create_board(repository, title, **fields):
    path, repo_id = _repo(repository)
    return _save(path + "/projects", "POST", {"title": title, **fields}, lambda row: _board(row, repo_id))


def update_board(repository, project, **fields):
    path, repo_id, current = _project(repository, project)
    return _save(path, "PATCH", _with_title(current, fields), lambda row: _board(row, repo_id, project))


def create_column(repository, project, title, **fields):
    path, _, _ = _project(repository, project, write=True)
    return _save(path + "/columns", "POST", {"title": title, **fields}, lambda row: _column(row, project))


def update_column(repository, project, column_id, **fields):
    path, _, _ = _project(repository, project, write=True)
    path += f"/columns/{_number(column_id)}"
    current = _column(_get(path), project, column_id)
    return _save(path, "PATCH", _with_title(current, fields), lambda row: _column(row, project, column_id))


def _column_ids(path, project):
    return [_column(row, project)["id"] for row in _all(path + "/columns")]


def _verify_after_write(read, expected):
    try:
        observed = read()
    except GiteaError:
        raise GiteaError(_UNKNOWN) from None
    if observed != expected:
        raise GiteaError(_UNKNOWN)


def reorder_columns(repository, project, column_ids):
    wanted = [_number(ident) for ident in column_ids]
    path, _, _ = _project(repository, project, write=True)
    current = _column_ids(path, project)
    if sorted(current) != sorted(wanted):
        raise GiteaError("Gitea columns changed or request does not list every column")
    if current != wanted:
        _write_empty(path + "/columns/move", "POST", {"column_ids": wanted})
        _verify_after_write(lambda: _column_ids(path, project), wanted)
    return {"project": project, "column_ids": wanted, "changed": current != wanted}


def _locate(path, project, issue_id):
    holders = [ident for ident in _column_ids(path, project)
               if any(_id(row) == issue_id for row in _all(f"{path}/columns/{ident}/issues"))]
    if len(holders) > 1:
        raise GiteaError("Gitea card appeared in more than one column; reload the board")
    return holders[0] if holders else 0


def move_card(repository, project, number, column_id, expected_column):
    number, column_id = _number(number), _number(column_id)
    if type(expected_column) is not int or expected_column < 0:
        raise GiteaError("Expected column must be an ID or zero for a card not on the board")
    if expected_column:
        _number(expected_column)
    path, _, _ = _project(repository, project, write=True)
    column_path = f"{path}/columns/{column_id}"
    _column(_get(column_path), project, column_id)
    card = _card(_object(_get(f"{_repo_path(repository)}/issues/{number}")))
    if card["number"] != number:
        raise GiteaError("Gitea issue did not match the requested card number")
    issue_id = card["id"]
    current = _locate(path, project, issue_id)
    if current != expected_column:
        raise GiteaError("Gitea card position changed; reload the board")
    if current != column_id:
        if current:
            _write_empty(f"{path}/issues/{issue_id}/move", "POST", {"column_id": column_id})
        else:
            _write_empty(f"{column_path}/issues/{issue_id}", "POST")
        _verify_after_write(lambda: _locate(path, project, issue_id), column_id)
    return {"project": project, "number": number, "kind": card["kind"], "column": column_id,
            "previous_column": current or None, "changed": current != column_id}
