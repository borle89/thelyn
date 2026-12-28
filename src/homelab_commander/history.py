"""Read-only, provenance-preserving projections of existing event sources."""
from datetime import datetime, timedelta, timezone
import json
import hashlib
import os
import stat

DEFAULT_DAYS = 90
AUDIT_SCAN = 2 * 1024 * 1024
FIELDS = ("time", "source", "kind", "target", "actor", "event", "outcome")
# Fixed categories describe actual discrete projections. Additional stored
# kinds remain selectable rather than disappearing from the universal view.
KIND_LABELS = {
    "audit": ("Thelyn actions / audit", "Thelyn-Aktionen / Audit"),
    "approval": ("Approvals", "Freigaben"),
    "observation": ("Host Agent observations", "Host-Agent-Beobachtungen"),
    "external": ("Incoming webhooks", "Eingehende Webhooks"),
    "inventory_change": ("Trace / inventory changes", "Trace / Inventaränderungen"),
    "diagnosis": ("Triage results", "Triage-Ergebnisse"),
    "job": ("Job events", "Auftragsereignisse"),
}
DEFAULT_KINDS = tuple(k for k in KIND_LABELS if k != "job")


def kind_choices(kinds=(), selected=""):
    """Keep unknown kinds and old explicit deep-link values selectable."""
    return tuple(dict.fromkeys((*DEFAULT_KINDS, *sorted({k for k in kinds if label(k) and k}),
                               *((selected,) if selected else ()))))



def stamp(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def label(value):
    return value if isinstance(value, str) and len(value) <= 200 else None


def record(time, source, kind, target, actor, event, outcome):
    t = stamp(time)
    if t is None:
        return None
    return dict(zip(FIELDS, (t.isoformat(), source, kind, label(target), label(actor), label(event), label(outcome))))


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def audit_line(line):
    if not line or len(line) > 4096:
        return None
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.get("v") != 1:
        return None
    if not all(label(row.get(k)) for k in ("ts", "event", "tool", "outcome")):
        return None
    kind = ("approval" if "approval" in row["event"].lower() or "approval" in row["outcome"].lower()
            else "job" if row["tool"] == "operation_job" or row["event"].startswith("job:")
            else "audit")
    projected = record(row["ts"], "commander", kind, row.get("target"),
                       row.get("identity"), row["event"] + ": " + row["tool"], row["outcome"])
    if projected:
        # Production audit rows have run/seq; fall back to a digest for older
        # records without a stable identity.
        projected["_key"] = (identity("audit", row["run"], row["seq"])
                              if isinstance(row.get("run"), str) and type(row.get("seq")) is int
                              else hashlib.sha256(line.rstrip(b"\n")).hexdigest())
    return projected


def audit(path):
    if path is None:
        return [], "not configured"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid audit input")
        offset = max(0, info.st_size - AUDIT_SCAN)
        stream.seek(offset)
        raw = stream.read(AUDIT_SCAN)
    rows = []
    for line in raw.split(b"\n")[bool(offset):-1]:
        projected = audit_line(line)
        if projected:
            rows.append(projected)
    return rows, "partial (bounded audit read)" if offset else "available"


def audit_stream(path):
    """Stream complete records without copying or changing the audit file."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("invalid audit input")
        while line := stream.readline(4097):
            if not line.endswith(b"\n"):
                # Oversized record or an incomplete final append; drain rather
                # than parse any suffix as if it were a new record.
                while line and not line.endswith(b"\n"):
                    line = stream.readline(4097)
                continue
            row = audit_line(line.rstrip(b"\n"))
            if row:
                yield row



def external(page):
    """Use normalized monitoring records only; compatible with typed routes."""
    route = label(page.get("route"))
    kind = label(page.get("source_format"))
    if not route or not kind:
        return []
    items = []
    receipt_offsets = {}
    for row in page.get("events", []):
        if not isinstance(row, dict):
            continue
        # Typed provider projections distinguish the monitored target from the
        # event title and provide an observed timestamp with explicit fallback.
        # Legacy projections identify the check, not an infrastructure host.
        target = row.get("target") if "target" in row else row.get("check_id")
        timestamp = row.get("observed_at") or row.get("received_at")
        event = record(timestamp, "webhook:" + route, "external",
                       target, None, row.get("name") or kind, row.get("state"))
        if event:
            # One receipt can contain multiple alerts. Distinguish them while
            # making repeated collection of the same receipt idempotent.
            receipt = (row.get("receipt_id"), row.get("sequence"))
            offset = receipt_offsets.get(receipt, 0)
            receipt_offsets[receipt] = offset + 1
            event["_key"] = identity("webhook", *receipt, row.get("event_identity"),
                                      row.get("check_id"), row.get("state"), offset)
            # Retain only the normalized monitoring evidence needed to project
            # lifecycle details later. No raw body, free-form message or actor.
            family = row.get("family")
            state = row.get("state")
            if family is None:
                family = "availability" if state in ("down", "up") else "alert" if state in ("firing", "resolved") else None
            event["_detail"] = {
                "type": "monitoring", "check_id": label(row.get("check_id")),
                "family": label(family), "format": kind, "state": label(state),
                "received_at": label(row.get("received_at")),
                "starts_at": label(row.get("starts_at")), "ends_at": label(row.get("ends_at")),
                "observed_at_basis": label(row.get("observed_at_basis")) or "receipt",
                "sequence": row.get("sequence") if type(row.get("sequence")) is int else None,
            }
            items.append(event)
    return items


def observations(page, target):
    items = []
    for row in page.get("events", []):
        if not isinstance(row, dict):
            continue
        event = record(row.get("observed_at"), "agent:" + target, "observation",
                       target, None, row.get("unit"), row.get("state"))
        if event:
            event["_key"] = identity("agent", target, row.get("id"), row.get("watch_id"),
                                      row.get("observed_at"), row.get("unit"), row.get("state"))
            items.append(event)
    return items


def select(rows, filters, *, now=None, days=DEFAULT_DAYS, limit=200, actor_ids=()):
    now = now or datetime.now(timezone.utc)
    since = stamp(filters.get("since")) or now - timedelta(days=days)
    until = stamp(filters.get("until"))
    def match(row):
        date = stamp(row["time"])
        return (date >= since and (until is None or date < until)
                and (not actor_ids or row["actor"] in actor_ids)
                and all((key == "actor" and actor_ids) or not filters.get(key) or filters[key].casefold() in
                        (row[key] or "").casefold()
                        for key in ("source", "kind", "target", "actor", "outcome")))
    results = sorted((row for row in rows if match(row)), key=lambda row: row["time"], reverse=True)
    return results[:limit], len(results) > limit
