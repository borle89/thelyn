"""Provider-specific, inert projections for the inbound webhook receipt history."""
from datetime import datetime
from hashlib import sha256
import re

KINDS = {"kuma", "grafana", "alertmanager", "zabbix", "github", "gitea", "backup", "diun", "generic"}
FAMILIES = {
    "down": "availability", "up": "availability", "firing": "alert", "resolved": "alert",
    "release-published": "release", "build-succeeded": "build", "build-failed": "build",
    "backup-completed": "backup", "backup-failed": "backup", "image-available": "image", "info": "info",
}
STATES = frozenset(FAMILIES)
MAX_ALERTS = 100
REASONS = (("timeout", r"timeout|timed? out"), ("connection-refused", r"econnrefused|connection refused"),
           ("dns-servfail", r"servfail"), ("dns-nxdomain", r"nxdomain"), ("http-5xx", r"\b50[0234]\b"))
_PATH = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){0,7}")
_MAPPED = {"check_id", "state", "name", "target", "observed_at", "starts_at", "ends_at", "severity",
           "event_identity", "reference", "message"}


def validate_monitoring_config(value):
    """Validate static JSON paths and an explicit state dictionary, never executable expressions."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"source_format", "mapping"}:
        raise ValueError("Invalid monitoring template")
    kind = value.get("source_format")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("Invalid monitoring template")
    if "mapping" not in value:
        return value
    mapping = value["mapping"]
    if kind != "generic" or not isinstance(mapping, dict) or set(mapping) != {"fields", "states"}:
        raise ValueError("Invalid generic monitoring mapping")
    fields, states = mapping["fields"], mapping["states"]
    if (not isinstance(fields, dict) or not {"check_id", "state"} <= set(fields) <= _MAPPED
            or any(not isinstance(path, str) or len(path) > 160 or not _PATH.fullmatch(path)
                   for path in fields.values())
            or not isinstance(states, dict) or not 1 <= len(states) <= 64
            or any(not isinstance(key, str) or not 1 <= len(key) <= 120
                   or not isinstance(state, str) or state not in STATES for key, state in states.items())):
        raise ValueError("Invalid generic monitoring mapping")
    return value


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo is not None and dt.year > 1 else None
    except ValueError:
        return None


def _label(value):
    if not isinstance(value, str) or len(value) > 120 or not re.fullmatch(r"[\w .·→:\-()]+", value):
        return None
    if re.search(r"(?i)secret|bearer|password|token|key[: ]", value):
        return None
    return value


def _id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", value) else None


def _resource(value):
    # Safe identifiers/labels only: do not project raw URL credentials, bodies or metadata.
    if _label(value):
        return value
    if (isinstance(value, str) and len(value) <= 240 and "://" not in value
            and re.fullmatch(r"[A-Za-z0-9._:/@+-]+", value)
            and not re.search(r"(?i)secret|bearer|password|token", value)):
        return value
    return None


def _numeric_id(value):
    if type(value) is int and value >= 0:
        value = str(value)
    return _id(value)


def _severity(value):
    if isinstance(value, str):
        value = value.lower()
        if value in ("critical", "high", "warning", "average", "medium", "low", "info",
                     "information", "disaster", "none", "not-classified"):
            return value
    return None


def _digest_key(*values):
    return sha256("\0".join(values).encode()).hexdigest()


def _event(key, name, state, received, starts=None, ends=None, reason=None, *,
           source=None, target=None, observed=None, severity=None, identity=None, reference=None, message=None):
    if not key or not isinstance(state, str) or state not in STATES:
        return None
    observed = observed or (ends if state in ("resolved", "up") else starts)
    return {"check_id": key, "name": _label(name), "state": state, "received_at": received,
            "starts_at": starts.isoformat() if starts else None, "ends_at": ends.isoformat() if ends else None,
            "reason": reason, "source": source, "family": FAMILIES[state], "target": _resource(target),
            "observed_at": observed.isoformat() if observed else received,
            "observed_at_basis": "source" if observed else "receipt", "severity": _severity(severity),
            "event_identity": _id(identity), "reference": _resource(reference), "message": _label(message)}


def _one(event):
    return [event] if event else []


def _alerts(kind, data, received):
    alerts = data.get("alerts")
    org = data.get("orgId")
    if not isinstance(alerts, list) or (kind == "grafana" and type(org) is not int):
        return []
    output = []
    for alert in alerts[:MAX_ALERTS]:
        if not isinstance(alert, dict):
            continue
        fingerprint, state = _id(alert.get("fingerprint")), alert.get("status")
        if not fingerprint or state not in ("firing", "resolved"):
            continue
        labels = alert.get("labels")
        labels = labels if isinstance(labels, dict) else {}
        starts, ends = _timestamp(alert.get("startsAt")), _timestamp(alert.get("endsAt"))
        key = f"{org}:{fingerprint}" if kind == "grafana" else fingerprint
        if _id(key) is None:
            continue
        # The same fingerprint may fire again later. Use the original start when supplied.
        identity = _digest_key(key, starts.isoformat()) if starts else None
        output.append(_event(key, labels.get("alertname"), state, received, starts, ends,
                             source=kind, target=labels.get("instance"), severity=labels.get("severity"),
                             identity=identity, reference=fingerprint,
                             message="Alert firing" if state == "firing" else "Alert resolved"))
    return output


def _zabbix(data, received):
    # Explicit custom trigger-media template; do not guess arbitrary Zabbix formats.
    event_id = _numeric_id(data.get("event_id"))
    value, source = data.get("event_value"), data.get("event_source")
    if not event_id or type(value) not in (int, str) or str(value) not in ("0", "1"):
        return []
    if source is not None and (type(source) not in (int, str) or str(source) != "0"):
        return []
    state = "firing" if str(value) == "1" else "resolved"
    severity = data.get("severity")
    levels = ("not-classified", "information", "warning", "average", "high", "disaster")
    if type(severity) in (str, int) and str(severity) in tuple(map(str, range(6))):
        severity = levels[int(severity)]
    # event_id is the original problem ID on both notifications. Optional observed_at
    # carries the source time without preventing correlation if no start time exists.
    return _one(_event(event_id, data.get("name"), state, received, source="zabbix",
                       target=data.get("host"), observed=_timestamp(data.get("observed_at")),
                       severity=severity, identity=event_id, reference=_numeric_id(data.get("recovery_id")) or event_id,
                       message="Trigger problem" if state == "firing" else "Trigger recovered"))


def _repository(kind, data, received):
    repo = data.get("repository")
    if not isinstance(repo, dict):
        return []
    target = _resource(repo.get("full_name"))
    repo_id = _numeric_id(repo.get("id")) or (_digest_key(target) if target else None)
    if not repo_id:
        return []
    release = data.get("release")
    action = data.get("action")
    if isinstance(release, dict):
        # Edits, deletions, drafts and other activity are not published releases.
        tag = _resource(release.get("tag_name"))
        release_id = _numeric_id(release.get("id"))
        if action != "published" or release.get("draft") is not False or not tag or not release_id:
            return []
        key = "release:" + _digest_key(repo_id, release_id)
        event = _event(key, tag, "release-published", received, source=kind, target=target,
                       observed=_timestamp(release.get("published_at")), identity=key, reference=tag,
                       message="Release published")
        return [{**event, "repository_id": _numeric_id(repo.get("id")), "release_id": release_id,
                 "tag": tag}]
    for field in ("workflow_run", "workflow_job", "check_run"):
        run = data.get(field)
        if not isinstance(run, dict):
            continue
        result, run_id = run.get("conclusion"), _numeric_id(run.get("id"))
        if action != "completed" or result not in ("success", "failure", "timed_out") or not run_id:
            return []
        attempt = _numeric_id(run.get("run_attempt")) or ""
        key = "build:" + _digest_key(repo_id, field, run_id, attempt)
        state = "build-succeeded" if result == "success" else "build-failed"
        event = _event(key, run.get("name"), state, received, source=kind, target=target,
                       observed=_timestamp(run.get("completed_at")) or _timestamp(run.get("updated_at")),
                       identity=key, reference=run_id,
                       message="Build succeeded" if result == "success" else "Build failed")
        return [{**event, "repository_id": _numeric_id(repo.get("id")), "run_id": run_id,
                 "run_kind": field, "run_attempt": attempt or None}]
    # Both providers also emit commit status updates; only terminal CI outcomes.
    status, status_id = data.get("state"), _numeric_id(data.get("id"))
    commit = _id(data.get("sha"))
    context = _resource(data.get("context"))
    if status not in ("success", "failure", "error") or not status_id or not commit or not context:
        return []
    key = "build:" + _digest_key(repo_id, "status", status_id)
    event = _event(key, context, "build-succeeded" if status == "success" else "build-failed",
                   received, source=kind, target=target, observed=_timestamp(data.get("updated_at"))
                   or _timestamp(data.get("created_at")), identity=key, reference=commit,
                   message="Build succeeded" if status == "success" else "Build failed")
    return [{**event, "repository_id": _numeric_id(repo.get("id")), "status_id": status_id,
             "commit_sha": commit, "context": context}]


def _backup(data, received):
    backup_id, status = _numeric_id(data.get("backup_id")), data.get("status")
    target = _resource(data.get("target"))
    if type(data.get("version")) is not int or data["version"] != 1 or not backup_id or not target \
            or status not in ("completed", "failed"):
        return []
    key = "backup:" + _digest_key(target, backup_id)
    return _one(_event(key, data.get("name"), "backup-" + status, received, source="backup", target=target,
                       observed=_timestamp(data.get("observed_at")), identity=key, reference=backup_id,
                       message="Backup completion reported" if status == "completed" else "Backup failure reported"))


def _diun(data, received):
    host, image = _resource(data.get("hostname")), _resource(data.get("image"))
    digest = data.get("digest")
    if data.get("status") not in ("new", "update") or not host or not image or not isinstance(digest, str) \
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        return []
    platform = _resource(data.get("platform")) or ""
    key = "image:" + _digest_key(host, image, digest, platform)
    # DIUN's "created" is image creation time, not notification observation time.
    event = _event(key, None, "image-available", received, source="diun", target=host,
                   identity=key, reference=image, message="Container image availability reported")
    return [{**event, "image": image, "digest": digest, "platform": platform or None}]


def _at(data, path):
    for part in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def _generic(data, received, mapping):
    if mapping is not None:
        fields = {name: _at(data, path) for name, path in mapping["fields"].items()}
        state = fields.get("state")
        if type(state) is bool:
            state = "true" if state else "false"
        elif type(state) is int:
            state = str(state)
        if not isinstance(state, str):
            return []
        state = mapping["states"].get(state)
        return _one(_event(_numeric_id(fields.get("check_id")), fields.get("name"), state, received,
                           _timestamp(fields.get("starts_at")), _timestamp(fields.get("ends_at")),
                           source="generic", target=fields.get("target"), observed=_timestamp(fields.get("observed_at")),
                           severity=fields.get("severity"), identity=_numeric_id(fields.get("event_identity")),
                           reference=fields.get("reference"), message=fields.get("message")))
    if type(data.get("version")) is not int or data["version"] != 1:
        return []
    state = data.get("state")
    if not isinstance(state, str) or state not in STATES:
        return []
    return _one(_event(_id(data.get("check_id")), data.get("name"), state, received,
                       _timestamp(data.get("starts_at")), _timestamp(data.get("ends_at")),
                       source="generic", target=data.get("target"), observed=_timestamp(data.get("observed_at")),
                       severity=data.get("severity"), identity=_id(data.get("event_identity")),
                       reference=data.get("reference"), message=data.get("message")))


def decode(kind, data, received, mapping=None):
    if not isinstance(data, dict):
        return []
    if kind == "kuma":
        monitor, beat = data.get("monitor"), data.get("heartbeat")
        if not isinstance(monitor, dict) or not isinstance(beat, dict) or type(monitor.get("id")) is not int:
            return []
        status = beat.get("status")
        if type(status) is not int or status not in (0, 1):
            return []
        msg = beat.get("msg")
        reason = next((name for name, pattern in REASONS if isinstance(msg, str)
                       and re.search(pattern, msg[:2048], re.I)), None)
        return _one(_event(str(monitor["id"]), monitor.get("name"), ("down", "up")[status], received,
                           reason=reason, source=kind, target=monitor.get("name"),
                           observed=_timestamp(beat.get("time")), message="Monitor state changed"))
    if kind in ("grafana", "alertmanager"):
        return _alerts(kind, data, received)
    if kind == "zabbix":
        return _zabbix(data, received)
    if kind in ("github", "gitea"):
        return _repository(kind, data, received)
    if kind == "backup":
        return _backup(data, received)
    if kind == "diun":
        return _diun(data, received)
    if kind == "generic":
        return _generic(data, received, mapping)
    return []
