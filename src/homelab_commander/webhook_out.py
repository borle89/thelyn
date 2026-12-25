"""Outbound webhooks from named, configured endpoints."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .credentials import resolve_token
from .gitea import GiteaError
from .proxmox import _private_file


ENV = "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class WebhookError(GiteaError):
    """Fixed diagnostics without endpoint URLs, payloads, or credential values."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _destinations(environ=None):
    env = os.environ if environ is None else environ
    try:
        path = Path(env[ENV])
        data = json.loads(_private_file(path, None))
        if set(data) != {"destinations"} or not isinstance(data["destinations"], dict):
            raise ValueError
        targets = data["destinations"]
        if not all(_NAME.fullmatch(name) for name in targets):
            raise ValueError
        return targets
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        raise WebhookError("Webhook output configuration unavailable") from None


def list_destinations():
    """Only configured names, not addresses or credentials."""
    return {"destinations": sorted(_destinations())}


def destination_spec(row, *, allow_disabled=False):
    """Validate the existing destination contract plus event options."""
    from .platform_events import EVENTS
    if not isinstance(row, dict) or set(row) - {"url", "credential_ref", "enabled", "events", "headers", "payload"}:
        raise ValueError
    enabled = row.get("enabled", True)
    events = row.get("events", [])
    headers = row.get("headers", {})
    if type(enabled) is not bool or (not enabled and not allow_disabled):
        raise ValueError
    if (not isinstance(events, list) or not all(isinstance(item, str) and item in EVENTS for item in events)
            or len(set(events)) != len(events)):
        raise ValueError
    if not isinstance(headers, dict):
        raise ValueError
    names = set()
    for name, value in headers.items():
        # HTTP field syntax, no request-line injection. The stable event ID is
        # managed by the delivery contract rather than by a custom header.
        if (not isinstance(name, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                or name.lower() in names | {"x-thelyn-event-id", "content-length", "host", "transfer-encoding"}
                or not isinstance(value, str) or any(c in value for c in "\r\n\0")):
            raise ValueError
        # httplib uses ISO-8859-1 for field values; an unencodable configured
        # header is a permanent configuration problem, not a network retry.
        value.encode("latin-1")
        names.add(name.lower())
    if not isinstance(row.get("url"), str):
        raise ValueError
    url = urlsplit(row["url"])
    if (url.scheme not in ("https", "http") or not url.hostname or url.username
            or url.password or url.fragment or url.port == 0 or url.netloc.endswith(":")):
        raise ValueError
    credential = row.get("credential_ref")
    if credential is not None and (not isinstance(credential, str) or not credential or "authorization" in names):
        raise ValueError
    return url, dict(headers), credential


def deliver(row, payload, *, event_id=None, allow_disabled=False, opener=None):
    """Return a redacted delivery outcome; automatic retry belongs to the outbox."""
    try:
        url, optional, credential = destination_spec(row, allow_disabled=allow_disabled)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        headers.update(optional)
        if credential is not None:
            headers["Authorization"] = "Bearer " + resolve_token(credential)
        if event_id is not None:
            headers["X-Thelyn-Event-ID"] = event_id
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request = Request(url.geturl(), data=body, method="POST", headers=headers)
    except (ValueError, KeyError, TypeError, RuntimeError, OSError):
        return {"state": "permanent", "http_status": None, "error": "destination_configuration_unavailable"}
    def result(status):
        if 200 <= status < 300:
            return {"state": "delivered", "http_status": status, "error": None}
        transient = status in (408, 425, 429) or 500 <= status < 600
        return {"state": "transient" if transient else "permanent", "http_status": status, "error": "http_error"}
    try:
        with (opener or build_opener(_NoRedirect())).open(request, timeout=10) as response:
            return result(response.status)
    except HTTPError as exc:
        # Never read the receiver body, even on an error.
        try:
            return result(exc.code)
        finally:
            exc.close()
    except (URLError, OSError, TimeoutError, ValueError):
        return {"state": "transient", "http_status": None, "error": "delivery_unconfirmed"}


def send(destination, payload):
    """Legacy explicit single POST: no automatic retry or event template."""
    try:
        row = _destinations()[destination]
    except (KeyError, TypeError):
        raise WebhookError("Webhook destination or request unavailable") from None
    outcome = deliver(row, payload)
    if outcome["state"] == "delivered":
        return {"destination": destination, "http_status": outcome["http_status"], "state": "delivered"}
    if outcome["http_status"] is not None:
        raise WebhookError(f'Webhook returned HTTP {outcome["http_status"]}')
    if outcome["state"] == "permanent":
        raise WebhookError("Webhook destination or request unavailable")
    raise WebhookError("Webhook delivery unconfirmed; verify the receiver before retrying")


def webhook_api_operations():
    destination = {"type": "string", "description": "Configured destination name."}
    payload = {"type": "object", "description": "JSON object to deliver."}

    def valid(args):
        return (set(args) == {"destination", "payload"} and isinstance(args["destination"], str)
                and _NAME.fullmatch(args["destination"]) is not None and isinstance(args["payload"], dict))

    return {
        "read": (("destinations", "List configured outgoing webhook names.", list_destinations, {}, {},
                  lambda args: not args),),
        "write": (("send", "Send one JSON event to a named destination.", send,
                   {"destination": destination, "payload": payload}, {}, valid),),
    }
