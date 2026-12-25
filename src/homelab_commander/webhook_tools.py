"""Read-only webhook receipts in the shared Thelyn API catalog."""
from __future__ import annotations

import sqlite3

from .webhooks import MAX_PAGE, Inbox, WebhookError, _EVENT, _ROUTE, load_settings


def _inbox(route):
    settings = load_settings()
    if route not in settings.routes:
        raise WebhookError("Webhook route unavailable")
    return Inbox(settings.inbox)


def list_events(route, after=0, limit=25):
    try:
        return _inbox(route).list(route, after, limit)
    except (OSError, sqlite3.Error):
        raise WebhookError("Webhook inbox unavailable") from None


def get_event(route, event_id):
    try:
        return {"receipt": _inbox(route).read(route, event_id)}
    except (OSError, sqlite3.Error):
        raise WebhookError("Webhook inbox unavailable") from None


def _route(value):
    return isinstance(value, str) and _ROUTE.fullmatch(value) is not None


def _list_valid(args):
    after = args.get("after", 0)
    limit = args.get("limit", 25)
    return (set(args) <= {"route", "after", "limit"} and _route(args.get("route"))
            and type(after) is int and 0 <= after <= (1 << 63) - 1
            and type(limit) is int and 1 <= limit <= MAX_PAGE)


def _get_valid(args):
    event = args.get("event_id")
    return (set(args) == {"route", "event_id"} and _route(args["route"])
            and isinstance(event, str) and _EVENT.fullmatch(event) is not None)


def webhook_api_operations():
    scope = {"route": {"type": "string", "pattern": _ROUTE.pattern}}
    return {"read": (
        ("list_events", "List receipt metadata for one named webhook route.", list_events,
         scope, {"after": {"type": "integer", "minimum": 0, "maximum": (1 << 63) - 1},
                 "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE}}, _list_valid),
        ("get_event", "Get a receipt by route and event ID. Payload and headers are not returned.", get_event,
         {**scope, "event_id": {"type": "string", "pattern": _EVENT.pattern}}, {}, _get_valid),
    )}
