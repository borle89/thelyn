"""Historical, evidence-only inventory changes and retained monitoring incidents."""
from contextlib import closing
from datetime import datetime, timezone
from html import escape
import json
from urllib.parse import urlencode

from . import history
from .history_store import _iso, _ts


def _scope(source, target):
    return "inventory:" + source + ":" + target


def _source_identity(source):
    name = history.label(source.get("source"))
    if not name:
        return None
    target = history.label(source.get("target"))
    # Use InfraScan's documented default scope, not an invented hostname.
    if not target:
        target = "local" if name == "docker" else "configured"
    scope = _scope(name, target)
    return (scope, name, target) if history.label(scope) else None


def _items(source):
    if not isinstance(source.get("items"), list):
        return None
    result = {}
    for item in source["items"]:
        if not isinstance(item, dict):
            return None
        ident = history.label(item.get("id"))
        kind = history.label(item.get("kind"))
        if not ident or not kind or ident in result:
            return None
        # InfraScan exposes a neutral inventory, not raw runtime configuration.
        result[ident] = {k: value for k in ("id", "kind", "native_id", "name", "state", "node")
                         if (value := history.label(item.get(k))) is not None}
    return result


def _changes(scope, target, previous, current, previous_at, now):
    for ident in sorted(set(previous) | set(current)):
        before, after = previous.get(ident), current.get(ident)
        if before is None:
            action, fields = "added", []
        elif after is None:
            action, fields = "removed", []
        else:
            # Unknown or absent fields are not evidence of a change.
            fields = sorted(k for k in before.keys() & after.keys() if before[k] != after[k])
            if not fields:
                continue
            action = "changed"
        entity = after or before
        title = action + ": " + (entity.get("name") or ident)
        row = history.record(_iso(now), scope, "inventory_change", ident, None, title[:200], "observed")
        row["_key"] = history.identity(scope, ident, previous_at, now, action)
        row["_detail"] = {
            "type": "inventory", "change": action, "scope_target": target,
            "previous_observed_at": _iso(previous_at), "observed_at": _iso(now),
            "changed_fields": fields, "before": before, "after": after,
        }
        yield row


def inventory_snapshot(store, snapshot, *, now=None):
    """Atomic baseline + change projection; only comparable complete snapshots."""
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1 or not isinstance(snapshot.get("sources"), list):
        raise ValueError("Invalid inventory snapshot")
    ts = _ts((now or datetime.now(timezone.utc)).isoformat())
    inserted = 0
    statuses = {}
    sources = {}
    duplicate = set()
    for source in snapshot["sources"]:
        if not isinstance(source, dict) or not (identity := _source_identity(source)):
            continue
        scope, name, target = identity
        if scope in sources:
            duplicate.add(scope)
        sources[scope] = (name, target, source)
    with closing(store.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for scope, (name, target, source) in sources.items():
            current = _items(source) if source.get("status") == "complete" and source.get("truncated") is False and scope not in duplicate else None
            old = db.execute("SELECT observed_at,items FROM inventory_baseline WHERE scope=?", (scope,)).fetchone()
            status = "complete" if current is not None else "unavailable" if source.get("status") == "unavailable" else "partial"
            if current is not None:
                if old and old["observed_at"] is not None and ts > old["observed_at"]:
                    inserted += store._save_events(db, _changes(scope, target, json.loads(old["items"]), current, old["observed_at"], ts))
                if old and old["observed_at"] is not None and ts <= old["observed_at"]:
                    status = "stale snapshot ignored"
                else:
                    db.execute("""INSERT INTO inventory_baseline VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(scope) DO UPDATE SET observed_at=excluded.observed_at,items=excluded.items,
                        checked_at=excluded.checked_at,status=excluded.status""",
                               (scope, name, target, ts, json.dumps(current, sort_keys=True), ts, status))
            if status != "complete":
                db.execute("""INSERT INTO inventory_baseline VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(scope) DO UPDATE SET checked_at=max(checked_at,excluded.checked_at),status=excluded.status""",
                           (scope, name, target, None, None, ts, status))
            statuses[scope] = status
        # Disappearing source configuration is not evidence that its entities
        # were removed. Mark missing and preserve the last complete baseline.
        for row in db.execute("SELECT scope FROM inventory_baseline").fetchall():
            if row["scope"] not in sources:
                db.execute("UPDATE inventory_baseline SET checked_at=?,status=? WHERE scope=?",
                           (ts, "missing source", row["scope"]))
                statuses[row["scope"]] = "missing source"
    return inserted, statuses


def inventory_unavailable(store, *, now=None, status="unavailable"):
    ts = _ts((now or datetime.now(timezone.utc)).isoformat())
    with closing(store.connect()) as db, db:
        db.execute("UPDATE inventory_baseline SET checked_at=?, status=?", (ts, status))


def inventory_coverage(store):
    with closing(store.connect(read_only=True)) as db:
        rows = db.execute("SELECT scope,source,target,observed_at,checked_at,status FROM inventory_baseline ORDER BY scope").fetchall()
    return [{**dict(row), "observed_at": _iso(row["observed_at"]) if row["observed_at"] is not None else None,
             "checked_at": _iso(row["checked_at"])} for row in rows]


def _time(value):
    dt = history.stamp(value)
    return dt.isoformat() if dt else None


def incidents(store, *, source_filter=None):
    """Reconstruct lifecycle within retained evidence; never claim live state."""
    with closing(store.connect(read_only=True)) as db:
        rows = db.execute("""SELECT e.source,e.target,e.event,e.outcome,e.ts,e.event_key,d.payload
            FROM event e LEFT JOIN event_detail d USING (source,event_key)
            WHERE e.kind='external' ORDER BY e.source,e.ts,e.event_key""").fetchall()
    active, completed, closed = {}, [], set()
    missing = 0
    evidence = []
    for row in rows:
        if source_filter and source_filter.casefold() not in row["source"].casefold():
            continue
        if row["payload"] is None:
            missing += 1
            continue
        detail = json.loads(row["payload"])
        if detail.get("type") != "monitoring" or detail.get("family") not in ("availability", "alert"):
            continue
        if not detail.get("check_id"):
            missing += 1
            continue
        evidence.append((row, detail))
    # Stable provider receipt order where available. Timestamp fallback remains
    # explicitly retained evidence, not an assumption about live chronology.
    evidence.sort(key=lambda pair: (pair[0]["source"], pair[1].get("sequence") is None,
                                    pair[1].get("sequence") if pair[1].get("sequence") is not None else pair[0]["ts"],
                                    pair[0]["ts"], pair[0]["event_key"]))
    for row, detail in evidence:
        family, state = detail["family"], detail.get("state")
        if state not in (("down", "up") if family == "availability" else ("firing", "resolved")):
            continue
        source, check = row["source"], detail["check_id"]
        start_hint = _time(detail.get("starts_at")) if family == "alert" else None
        group = (source, check, family, start_hint)
        if family == "alert" and start_hint and group in closed:
            continue
        observed = _iso(row["ts"])
        basis = detail.get("observed_at_basis") or "receipt"
        common = {"source": source, "check_id": check, "target": row["target"], "name": row["event"], "kind": family}
        if state in ("down", "firing"):
            if group in active:
                active[group]["repeat_notifications"] += 1
            else:
                active[group] = {**common, "start": start_hint or observed,
                                 "start_basis": "source-reported" if start_hint else basis,
                                 "opening_receipt_retained": True, "repeat_notifications": 0}
            continue
        end = _time(detail.get("ends_at")) if family == "alert" else None
        end_basis = "source-reported" if end else basis
        end = end or observed
        item = active.get(group)
        if item is None:
            item = {**common, "start": start_hint, "start_basis": "source-reported" if start_hint else None,
                    "opening_receipt_retained": False, "repeat_notifications": 0}
        duration = ((history.stamp(end) - history.stamp(item["start"])).total_seconds()
                    if item["start"] else None)
        if duration is not None and duration < 0:
            # A later receipt can report an older event. Inconsistent times
            # do not prove the retained open incident actually recovered.
            completed.append({**item, "state": "resolution-before-opening",
                              "end": end, "end_basis": end_basis, "seconds": None})
            continue
        active.pop(group, None)
        completed.append({**item, "state": "closed" if item["opening_receipt_retained"] else "resolution-without-retained-opening",
                          "end": end, "end_basis": end_basis, "seconds": duration})
        if family == "alert" and start_hint:
            closed.add(group)
    completed.extend({**item, "state": "open-in-retained-history", "end": None, "end_basis": None, "seconds": None}
                     for item in active.values())
    return sorted(completed, key=lambda item: (item["end"] or item["start"] or "", item["source"]), reverse=True), missing


def render_trace(store, *, page=1):
    if type(page) is not int or page < 1:
        raise ValueError("invalid incident page")
    coverage = inventory_coverage(store)
    rows, missing = incidents(store)
    def value(value):
        return escape(str(value)) if value is not None else "–"
    result = ['<p>Evidence from retained History only. An open incident is not current live state. Inventory differences are observed between complete snapshots; exact change times and actors are unknown.</p>',
              '<p><a href="/operator/history">Back to History</a></p><h2>Inventory coverage</h2>']
    result.append("<ul>" + "".join(
        "<li><strong>" + value(r["scope"]) + "</strong> · " + value(r["status"]) +
        " · Checked: " + value(r["checked_at"]) + " · Last complete: " + value(r["observed_at"]) + "</li>"
        for r in coverage) + "</ul>" if coverage else "<p>No inventory baseline collected.</p>")
    result.append("<h2>Monitoring incidents</h2>")
    if missing:
        result.append(f"<p>{missing} retained external records have no usable lifecycle detail.</p>")
    start = (page - 1) * 200
    shown = rows[start:start + 200]
    if page > 1 or len(rows) > 200:
        result.append(f"<p>Retained incidents: {len(rows)} · Page {page}</p>")
        navigation = []
        if page > 1:
            navigation.append(f'<a href="/operator/history/trace?page={page - 1}">Previous</a>')
        if start + 200 < len(rows):
            navigation.append(f'<a href="/operator/history/trace?page={page + 1}">Next</a>')
        result.append("<p>" + " · ".join(navigation) + "</p>")
    result.append("<ul>" + "".join(
        "<li><strong>" + value(r["name"]) + "</strong> · " + value(r["kind"]) + " · " + value(r["state"]) +
        "<br>Source: " + value(r["source"]) + " · Check: " + value(r["check_id"]) +
        " · Target: " + value(r["target"]) + "<br>Start: " + value(r["start"]) +
        " (" + value(r["start_basis"]) + ") · End: " + value(r["end"]) +
        " (" + value(r["end_basis"]) + ") · Seconds: " + value(r["seconds"]) +
        " · Repeats: " + value(r["repeat_notifications"]) + "</li>"
        for r in shown) + "</ul>" if shown else "<p>No retained monitoring incidents on this page.</p>")
    return "".join(result)


def render_event_detail(store, source, event_key):
    event = store.event_detail(source, event_key)
    if event is None:
        return None
    # Escape the strictly normalized evidence, including values sourced from
    # external monitoring. No raw webhook messages or arbitrary runtime state.
    link = ""
    if source == "diagnosis":
        from uuid import UUID
        result_id = event.get("detail", {}).get("result_id")
        try:
            if str(UUID(result_id)) == result_id:
                link = '<p><a href="/operator/triage?' + escape(urlencode({"result_id": result_id})) + '">Open Triage result</a></p>'
        except (ValueError, TypeError, AttributeError):
            pass
    return ('<p><a href="/operator/history">Back to History</a></p>' + link + '<pre>' +
            escape(json.dumps(event, ensure_ascii=False, indent=2, sort_keys=True)) + "</pre>")


def detail_link(row):
    if not row.get("_detail_key"):
        return ""
    return ' <a href="/operator/history/detail?' + escape(urlencode({"source": row["source"], "key": row["_detail_key"]})) + '">Details</a>'
