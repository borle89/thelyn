"""Repository labels and issue label relationships."""
import re

from . import gitea as api

_UNCERTAIN = "Gitea write outcome unknown; check the resource before retrying"


def _project(row):
    return {key: row.get(key) for key in ("id", "name", "color", "description", "exclusive")}


def label(repository, label_id):
    ident = api._number(label_id)
    row = api._object(api._get(f"{api._repo_path(repository)}/labels/{ident}"))
    if type(row.get("id")) is not int or row["id"] != ident:
        raise api.GiteaError("Gitea label did not match the requested ID")
    return _project(row)


def assignees(repository, page=1):
    rows = api._rows(api._get(f"{api._repo_path(repository)}/assignees{api._page(page)}"))
    return {"assignees": [{key: row.get(key) for key in ("id", "login", "full_name")} for row in rows], "page": page}


def color_value(value):
    if not isinstance(value, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", value):
        raise api.GiteaError("Color must be six hexadecimal digits")
    return "#" + value.lstrip("#").lower()


def _save(repository, method, ident=None, **fields):
    if not fields:
        raise api.GiteaError("Provide at least one label field to update")
    if "color" in fields:
        fields["color"] = color_value(fields["color"])
    path = f"{api._repo_path(repository)}/labels"
    row = api._write(path if ident is None else f"{path}/{ident}", method, fields)
    if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] < 1
            or (ident is not None and row["id"] != ident)):
        raise api.GiteaError(_UNCERTAIN)
    for key, value in fields.items():
        observed = row.get(key)
        if key == "color" and isinstance(observed, str):
            observed = "#" + observed.lstrip("#").lower()
        if type(observed) is not type(value) or observed != value:
            raise api.GiteaError(_UNCERTAIN)
    return _project(row)


def label_create(repository, name, color, **fields):
    return _save(repository, "POST", name=name, color=color, **fields)


def label_update(repository, label_id, **fields):
    return _save(repository, "PATCH", api._number(label_id), **fields)


def _issue_ids(path, number, *, changed=False):
    try:
        row = api._object(api._get(path))
        if type(row.get("number")) is not int or row["number"] != number or row.get("pull_request") is not None:
            raise api.GiteaError("Gitea issue did not match the requested issue number")
        labels = row.get("labels")
        if not isinstance(labels, list) or not all(
                isinstance(item, dict) and type(item.get("id")) is int and item["id"] > 0 for item in labels):
            raise api.GiteaError("Gitea returned incomplete issue labels")
        return [item["id"] for item in labels]
    except api.GiteaError:
        if changed:
            raise api.GiteaError(_UNCERTAIN) from None
        raise


def _link(repository, number, label_id, *, add):
    number, ident = api._number(number), api._number(label_id)
    path = f"{api._repo_path(repository)}/issues/{number}"
    previous = _issue_ids(path, number)
    if (ident in previous) != add:
        if add:
            api._write(path + "/labels", "POST", {"labels": [ident]})
        else:
            api._write_empty(f"{path}/labels/{ident}", "DELETE")
        observed = _issue_ids(path, number, changed=True)
        if (ident in observed) != add:
            raise api.GiteaError(_UNCERTAIN)
    else:
        observed = previous
    return {"number": number, "label_id": ident, "attached": add, "label_ids": observed}


def issue_label_add(repository, number, label_id):
    return _link(repository, number, label_id, add=True)


def issue_label_remove(repository, number, label_id):
    return _link(repository, number, label_id, add=False)
