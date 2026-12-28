"""Read-only, source-aware projections of monitoring webhooks."""
from collections import Counter
from contextlib import closing
import json
import sqlite3

from .monitoring_templates import KINDS, STATES, MAX_ALERTS, _timestamp, _id, decode as _decode

from .webhooks import Inbox, WebhookError, _ROUTE, load_settings

MAX_ROWS = 100


def events(route, source_format=None, after=0, limit=25, since=None, until=None, check_id=None, state=None):
    settings = load_settings()
    if route not in settings.routes:
        raise WebhookError("Webhook route unavailable")
    template = settings.routes[route].monitoring
    if template:
        if source_format is not None and source_format != template["source_format"]:
            raise WebhookError("Webhook route uses a different monitoring template")
        source_format = template["source_format"]
    if not isinstance(source_format, str) or source_format not in KINDS:
        raise WebhookError("Webhook route has no selected monitoring template")
    mapping = template.get("mapping") if template else None
    try:
        with closing(Inbox(settings.inbox)._connect(read_only=True)) as db:
            db.execute("BEGIN")
            gap = Inbox.gap(db, route, after)
            rows = db.execute("SELECT id,seq,received_at,body FROM events WHERE route=? AND seq>? ORDER BY seq LIMIT ?",
                              (route, after, limit + 1)).fetchall()
    except (OSError, sqlite3.Error):
        raise WebhookError("Webhook inbox unavailable") from None
    output = []
    skipped = 0
    truncated_alerts = 0
    unrecognized_items = 0
    for row in rows[:limit]:
        received = _timestamp(row["received_at"])
        if not received or (since and received < _timestamp(since)) or (until and received >= _timestamp(until)):
            continue
        try:
            body = json.loads(row["body"])
            decoded = _decode(source_format, body, row["received_at"], mapping)
            if source_format in ("grafana", "alertmanager") and isinstance(body, dict):
                alerts, omitted = body.get("alerts"), body.get("truncatedAlerts")
                if isinstance(alerts, list):
                    truncated_alerts += max(0, len(alerts) - MAX_ALERTS)
                    unrecognized_items += max(0, min(len(alerts), MAX_ALERTS) - len(decoded))
                truncated_alerts += max(0, omitted) if type(omitted) is int else 0
        except (ValueError, RecursionError, TypeError):
            decoded = []
        skipped += not bool(decoded)
        output.extend({**evt, "receipt_id": row["id"], "sequence": row["seq"]}
                      for evt in decoded if (not check_id or evt["check_id"] == check_id)
                      and (not state or evt["state"] == state))
    return {**gap, "last_scanned": rows[min(len(rows), limit) - 1]["seq"] if rows else after,
            "route": route, "source_format": source_format, "events": output, "unrecognized_receipts": skipped,
            "truncated_alerts": truncated_alerts, "unrecognized_items": unrecognized_items,
            "next_after": rows[limit - 1]["seq"] if len(rows) > limit else None}


def incidents(route, source_format=None, **options):
    options.setdefault("limit", MAX_ROWS)
    page = events(route, source_format, **options)
    active, done, repeats, closed_alerts = {}, [], Counter(), set()
    for e in page.pop("events"):
        state, family = e["state"], e["family"]
        if family not in ("availability", "alert"):
            continue
        key = (e["check_id"], family, e["starts_at"] if family == "alert" else None)
        if family == "alert" and e["starts_at"] and key in closed_alerts:
            continue
        if state in ("down", "firing"):
            if key in active:
                active[key]["repeat_notifications"] += 1
                continue
            repeats[key[:2]] += 1
            active[key] = {"check_id": e["check_id"], "name": e["name"], "kind": family,
                           "start": e["starts_at"] or e["received_at"],
                           "start_basis": "source" if e["starts_at"] else "receipt",
                           "repeat_notifications": 0}
            continue
        incident = active.pop(key, None)
        if incident is None:
            # A resolved Grafana alert can carry both times even without its original delivery.
            if family != "alert" or not e["starts_at"]:
                continue
            repeats[key[:2]] += 1
            incident = {"check_id": e["check_id"], "name": e["name"], "kind": family,
                        "start": e["starts_at"], "start_basis": "source", "repeat_notifications": 0}
        end = e["ends_at"] or e["received_at"]
        seconds = (_timestamp(end) - _timestamp(incident["start"])).total_seconds()
        if family == "alert" and e["starts_at"]:
            closed_alerts.add(key)
        done.append({**incident, "state": "closed", "end": end, "end_basis": "source" if e["ends_at"] else "receipt",
                     "seconds": seconds if seconds >= 0 else None})
    return {**page, "scope": "receipt page only; open-at-end is not live state",
            "incidents": done + [{**x, "state": "open-at-page-end"} for x in active.values()],
            "counts": [{"check_id": k[0], "kind": k[1], "count": n} for k, n in repeats.items()]}


def _valid(args, allow_state):
    fields = {"route", "source_format", "after", "limit", "since", "until", "check_id"}
    if allow_state:
        fields.add("state")
    return (set(args) <= fields and isinstance(args.get("route"), str) and _ROUTE.fullmatch(args["route"])
            and ("source_format" not in args or (isinstance(args["source_format"], str) and args["source_format"] in KINDS))
            and type(args.get("after", 0)) is int and 0 <= args.get("after", 0) <= (1 << 63)-1
            and type(args.get("limit", 25)) is int and 1 <= args.get("limit", 25) <= MAX_ROWS
            and all(_timestamp(args[k]) for k in ("since", "until") if k in args)
            and ("check_id" not in args or _id(args["check_id"]))
            and ("state" not in args or (isinstance(args["state"], str) and args["state"] in STATES)))


def monitoring_operations():
    required = {"route": {"type": "string"}}
    optional = {"source_format": {"type": "string", "enum": sorted(KINDS)},
                "after": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS},
                **{k: {"type": "string"} for k in ("since", "until", "check_id")}}
    return {"read": (
        ("events", "Read normalized monitoring events from one webhook route.", events, required,
         {**optional, "state": {"type": "string", "enum": sorted(STATES)}}, lambda a: _valid(a, True)),
        ("incidents", "Summarize incidents within a page of webhook receipts.", incidents, required, optional,
         lambda a: _valid(a, False)),
    )}
