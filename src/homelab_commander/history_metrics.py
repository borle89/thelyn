"""Existing manual measurement capture and read-only retained metric views."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
import json
import math
import os
import sqlite3
import sys
from urllib.parse import quote, urlencode
from uuid import uuid4

from . import history
from .history_store import DB_ENV, Store, _cursor, _decode_cursor, _iso, _ts

# Never request telemetry here. These are the fields already returned by the
# existing one-shot typed operations; cumulative counters remain counters.
_DOCKER = {
    "cpu_total_ns": ("ns", "cumulative CPU time"),
    "memory_usage_bytes": ("bytes", "reported memory usage"),
    "memory_limit_bytes": ("bytes", "reported memory limit"),
    "pids_current": ("count", "reported process count"),
}
_PROXMOX = {
    "cpu_fraction": ("ratio", "reported CPU fraction"),
    "cpu_count": ("count", "reported CPU count"),
    "memory_used_bytes": ("bytes", "reported memory usage"),
    "memory_limit_bytes": ("bytes", "reported memory limit"),
    "disk_used_bytes": ("bytes", "reported disk usage"),
    "disk_capacity_bytes": ("bytes", "reported disk capacity"),
    "uptime_seconds": ("s", "reported uptime counter"),
    "network_received_bytes": ("bytes", "cumulative received bytes"),
    "network_sent_bytes": ("bytes", "cumulative sent bytes"),
}
_OPERATIONS = {"docker_stats_container": ("docker", _DOCKER), "proxmox_guest_usage": ("proxmox", _PROXMOX)}
_SERIES = ("source", "target", "metric", "unit")
_RAW_SQL = """SELECT source,target,metric,unit,ts AS bucket,0 AS period,sample_key AS identity,
                1 AS n,value AS total,value AS low,value AS high FROM measurement"""
_ROLLUP_SQL = """SELECT source,target,metric,unit,bucket,period,'rollup' AS identity,
                n,total,low,high FROM rollup"""


def _backend(source, args, schema):
    target = args.get("target")
    choices = schema.get("properties", {}).get("target", {}).get("enum")
    if target is None and isinstance(choices, (list, tuple)) and len(choices) == 1:
        target = choices[0]
    if target is None:
        target = "local" if source == "docker" else "configured"
    return quote(target, safe="") if history.label(target) else None


def capture(operation, args, schema, answer, *, path=None, now=None):
    """Persist only successful explicit read results, without changing their result."""
    path = path or os.environ.get(DB_ENV)
    if not path or operation not in _OPERATIONS:
        return 0
    source, descriptors = _OPERATIONS[operation]
    try:
        data = json.loads(answer)
        if not isinstance(data, dict):
            return 0
        backend = _backend(source, args, schema)
        if backend is None:
            return 0
        if source == "docker":
            ident = history.label(data.get("id"))
            if not ident:
                return 0
            target = f"{backend}/container/{ident}"
        else:
            # VM identity remains stable across node migration.
            kind, vmid = data.get("kind"), data.get("vmid")
            if kind not in ("vm", "container") or type(vmid) is not int:
                return 0
            target = f"{backend}/{kind}/{vmid}"
        if not history.label(target):
            return 0
        observed = (now or datetime.now(timezone.utc)).isoformat()
        sample_key = uuid4().hex
        samples = []
        for metric, (unit, _) in descriptors.items():
            value = data.get(metric)
            if type(value) not in (int, float):
                continue
            try:
                valid = math.isfinite(value) and value >= 0
            except OverflowError:
                valid = False
            if valid:
                samples.append((source, target, metric, unit, sample_key, observed, value))
        return Store(path).save_measurements(samples) if samples else 0
    except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError, OverflowError):
        # Optional history must not introduce a new approval or availability
        # gate for the existing read operation. Do not log paths or payloads.
        try:
            print("History measurement capture unavailable", file=sys.stderr)
        except OSError:
            pass
        return 0


def series(store, filters=None, *, offset=0, limit=100):
    filters = filters or {}
    if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Invalid measurement series page")
    conditions, params = [], []
    for field in _SERIES:
        if filters.get(field):
            conditions.append(f"instr(fold({field}),?)>0")
            params.append(filters[field].casefold())
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with closing(store.connect(read_only=True)) as db:
        rows = db.execute("SELECT source,target,metric,unit,max(bucket+period) AS latest FROM (" +
                          _RAW_SQL + " UNION ALL " + _ROLLUP_SQL + ")" + where +
                          " GROUP BY source,target,metric,unit ORDER BY source,target,metric,unit LIMIT ? OFFSET ?",
                          (*params, limit + 1, offset)).fetchall()
        results = []
        for row in rows[:limit]:
            observed = db.execute("""SELECT max(ts) FROM metric_seen WHERE source=? AND target=? AND metric=? AND unit=?""",
                                  tuple(row[k] for k in _SERIES)).fetchone()[0]
            results.append({**{k: row[k] for k in _SERIES},
                            "last_observed_at": _iso(observed) if observed is not None else None,
                            "last_bucket_end": _iso(row["latest"])})
    return results, offset + limit if len(rows) > limit else None


def points(store, selection, *, since=None, until=None, cursor=None, limit=200):
    if set(selection) != set(_SERIES) or not all(history.label(selection[k]) for k in _SERIES):
        raise ValueError("Select one measurement series")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Invalid measurement page")
    where = [f"{k}=?" for k in _SERIES]
    args = [selection[k] for k in _SERIES]
    if since:
        # Keep a complete aggregate if any portion overlaps the requested
        # window; never invent a partial aggregate from averaged samples.
        where.append("(bucket>=? OR (period>0 AND bucket+period>?))")
        args.extend((_ts(since), _ts(since)))
    if until:
        where.append("bucket<?")
        args.append(_ts(until))
    if cursor:
        ts, encoded_period, identity = _decode_cursor(cursor)
        if not encoded_period.isdigit() or int(encoded_period) not in (0, 300_000_000, 3_600_000_000, 86_400_000_000):
            raise ValueError("Invalid measurement cursor")
        where.append("(bucket,period,identity)<(?,?,?)")
        args.extend((ts, int(encoded_period), identity))
    with closing(store.connect(read_only=True)) as db:
        rows = db.execute("SELECT * FROM (" + _RAW_SQL + " UNION ALL " + _ROLLUP_SQL +
                          ") WHERE " + " AND ".join(where) +
                          " ORDER BY bucket DESC,period DESC,identity DESC LIMIT ?", (*args, limit + 1)).fetchall()
    result = []
    for row in rows[:limit]:
        result.append(dict(time=_iso(row["bucket"]), seconds=row["period"] // 1_000_000,
                           count=row["n"], average=row["total"] / row["n"], minimum=row["low"], maximum=row["high"]))
    new_cursor = (_cursor([rows[limit - 1]["bucket"], str(rows[limit - 1]["period"]), rows[limit - 1]["identity"]])
                  if len(rows) > limit else None)
    return result, new_cursor


def _graph(rows):
    if not rows:
        return ""
    # No connecting lines or interpolation. One point for each reported sample
    # or aggregate mean, and a vertical range for non-identical observations.
    ts = [_ts(r["time"]) for r in rows]
    low, high = min(r["minimum"] for r in rows), max(r["maximum"] for r in rows)
    first, last = min(ts), max(ts)
    width, height = 620, 220
    def x(v):
        return 310 if last == first else 20 + 580 * ((v - first) / (last - first))
    def y(v):
        return 110 if high == low else 200 - 180 * ((v - low) / (high - low))
    items = ['<svg viewBox="0 0 620 220" width="100%" role="img" aria-label="Retained measurements, discrete points only">']
    for row, stamp in zip(rows, ts):
        px, py = x(stamp), y(row["average"])
        if row["minimum"] != row["maximum"]:
            items.append(f'<line x1="{px:.2f}" x2="{px:.2f}" y1="{y(row["minimum"]):.2f}" y2="{y(row["maximum"]):.2f}" stroke="currentColor" opacity=".65"/>')
        items.append(f'<circle cx="{px:.2f}" cy="{py:.2f}" r="3" fill="currentColor"/>')
    items.append("</svg>")
    return "".join(items)


def render(store, values):
    def val(value):
        return escape(str(value))
    form_fields = "".join(f'<p><label>{key} <input name="{key}" value="{val(values.get(key, ""))}"></label></p>'
                         for key in (*_SERIES, "since", "until"))
    content = ['<p><a href="/operator/history">Back to History</a></p>',
               '<p>Only recorded one-shot readings are shown. There is no periodic telemetry or interpolation. Missing intervals are unmeasured, not zero or proof of an outage.</p>',
               '<form action="/operator/history/measurements" method="get">' + form_fields +
               '<button type="submit">Show retained measurements</button> <a href="/operator/history/measurements">Reset</a></form>']
    if all(values.get(key) for key in _SERIES):
        selected = {k: values[k] for k in _SERIES}
        descriptors = {"docker": _DOCKER, "proxmox": _PROXMOX}.get(selected["source"], {})
        meaning = descriptors.get(selected["metric"], ("", "reported value"))[1]
        since = values.get("since") or (datetime.now(timezone.utc) - timedelta(days=history.DEFAULT_DAYS)).isoformat()
        until = values.get("until")
        rows, cursor = points(store, selected, since=since, until=until, cursor=values.get("cursor"))
        content.append("<h2>" + val(selected["metric"]) + " (" + val(selected["unit"]) + ")</h2>")
        content.append("<p>" + val(meaning) + ". Counters are not rates; rollups summarize the sampled values. Raw timestamps are read completion times; aggregate times mark UTC bucket starts.</p>")
        with closing(store.connect(read_only=True)) as db:
            observed = db.execute("SELECT max(ts) FROM metric_seen WHERE source=? AND target=? AND metric=? AND unit=?",
                                  tuple(selected[k] for k in _SERIES)).fetchone()[0]
        if observed is not None:
            timestamp = _iso(observed)
            age = max(0, int((datetime.now(timezone.utc) - history.stamp(timestamp)).total_seconds()))
            content.append("<p>Last recorded read: " + val(timestamp) +
                           " · age: " + val(age) + " seconds. No current reading is inferred.</p>")
        elif rows:
            content.append("<p>Exact last observation unavailable. No current reading is inferred.</p>")
        if rows:
            content.append(_graph(rows))
            content.append("<p>Displayed point range: " + val(rows[-1]["time"]) + " to " + val(rows[0]["time"]) +
                           ". Empty intervals remain unmeasured.</p>")
            content.append("<ul>" + "".join("<li>" + val(row["time"]) + " · " +
                           ("raw sample" if row["seconds"] == 0 else str(row["seconds"]) + "s aggregate") +
                           " · samples: " + val(row["count"]) + " · average: " + val(row["average"]) +
                           " · min: " + val(row["minimum"]) + " · max: " + val(row["maximum"]) + "</li>"
                           for row in rows) + "</ul>")
        else:
            content.append("<p>No retained readings in this window. This does not establish a zero value or an outage.</p>")
        if cursor:
            content.append('<p><a href="/operator/history/measurements?' +
                           val(urlencode({**selected, "since": since, "until": until or "", "cursor": cursor})) +
                           '">Older measurements</a></p>')
    else:
        offset = int(values.get("offset") or 0)
        items, next_offset = series(store, values, offset=offset)
        content.append("<h2>Recorded series</h2><ul>" + "".join(
            '<li><a href="/operator/history/measurements?' + val(urlencode({**{k: row[k] for k in _SERIES},
                 **{k: values[k] for k in ("since", "until") if values.get(k)}})) + '">' +
            " · ".join(val(row[k]) for k in _SERIES) + "</a></li>" for row in items) + "</ul>")
        if not items:
            content.append("<p>No recorded measurement series match.</p>")
        if next_offset is not None:
            content.append('<p><a href="/operator/history/measurements?' +
                           val(urlencode({**values, "offset": next_offset})) + '">More series</a></p>')
    return "".join(content)
