"""Persistent, edition-independent History event and metric projections.

The web view only opens the store read-only. Explicit collection and maintenance
operate on this projection, never on the source audit, agent or webhook stores.
"""
import argparse
import base64
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3

from . import history

DB_ENV = "HOMELAB_COMMANDER_HISTORY_DB"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_US = 1_000_000
_DAY = 86400 * _US
_5M = 300 * _US
_HOUR = 3600 * _US
_SCHEMA = """
CREATE TABLE IF NOT EXISTS event (
    source TEXT NOT NULL, event_key TEXT NOT NULL, ts INTEGER NOT NULL,
    kind TEXT NOT NULL, target TEXT, actor TEXT, event TEXT, outcome TEXT,
    PRIMARY KEY (source,event_key)
);
CREATE INDEX IF NOT EXISTS event_time ON event(ts,source,event_key);
CREATE TABLE IF NOT EXISTS event_detail (
    source TEXT NOT NULL, event_key TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (source,event_key)
);
CREATE TABLE IF NOT EXISTS inventory_baseline (
    scope TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL,
    observed_at INTEGER, items TEXT, checked_at INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS metric_seen (
    source TEXT NOT NULL, target TEXT NOT NULL, metric TEXT NOT NULL, unit TEXT NOT NULL,
    sample_key TEXT NOT NULL, ts INTEGER NOT NULL,
    PRIMARY KEY (source,target,metric,unit,sample_key)
);
CREATE TABLE IF NOT EXISTS measurement (
    source TEXT NOT NULL, target TEXT NOT NULL, metric TEXT NOT NULL, unit TEXT NOT NULL,
    sample_key TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
    PRIMARY KEY (source,target,metric,unit,sample_key)
);
CREATE INDEX IF NOT EXISTS measurement_time ON measurement(ts);
CREATE TABLE IF NOT EXISTS rollup (
    source TEXT NOT NULL, target TEXT NOT NULL, metric TEXT NOT NULL, unit TEXT NOT NULL,
    period INTEGER NOT NULL, bucket INTEGER NOT NULL,
    n INTEGER NOT NULL, total REAL NOT NULL, low REAL NOT NULL, high REAL NOT NULL,
    PRIMARY KEY(source,target,metric,unit,period,bucket)
);
CREATE INDEX IF NOT EXISTS rollup_time ON rollup(period,bucket);
CREATE TABLE IF NOT EXISTS collection_source (
    source TEXT PRIMARY KEY, checkpoint TEXT, status TEXT NOT NULL,
    checked_at TEXT NOT NULL, last_success_at TEXT
);
"""


@dataclass(frozen=True)
class Retention:
    events: int = 90
    raw: int = 3
    five_minutes: int = 7
    hourly: int = 30
    daily: int = 90

    def __post_init__(self):
        values = (self.events, self.raw, self.five_minutes, self.hourly, self.daily)
        if any(type(n) is not int or n <= 0 for n in values):
            raise ValueError("Retention days must be positive integers")
        if not self.raw <= self.five_minutes <= self.hourly <= self.daily:
            raise ValueError("Measurement retention tiers must be nondecreasing")


def _ts(value):
    dt = history.stamp(value)
    if dt is None:
        raise ValueError("Expected timezone-aware timestamp")
    return (dt - _EPOCH) // timedelta(microseconds=1)


def _iso(ts):
    return (_EPOCH + timedelta(microseconds=ts)).isoformat()


def _now(now):
    return _ts((now or datetime.now(timezone.utc)).isoformat())


def key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _cursor(values):
    return base64.urlsafe_b64encode(json.dumps(values, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(cursor):
    try:
        values = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        if (not isinstance(values, list) or len(values) != 3 or type(values[0]) is not int
                or not -(2**63) <= values[0] < 2**63
                or not all(isinstance(s, str) and len(s) <= 200 for s in values[1:])):
            raise ValueError
        return values
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("Invalid history cursor") from None


class Store:
    def __init__(self, path):
        self.path = Path(path).absolute()

    def connect(self, *, read_only=False):
        if not read_only:
            # Create an owner-only file if absent; existing deployment ownership
            # remains under the operator's control.
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        mode = "ro" if read_only else "rw"
        db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        db.create_function("fold", 1, lambda s: (s or "").casefold(), deterministic=True)
        if not read_only:
            db.executescript(_SCHEMA)
        return db

    def _save_events(self, db, rows):
        values, details = [], []
        for row in rows:
            source, kind = history.label(row["source"]), history.label(row["kind"])
            if not source or not kind:
                raise ValueError("History event needs source and kind")
            identity = row.get("_key") or key(*(row.get(k) for k in history.FIELDS))
            if not isinstance(identity, str) or len(identity) > 200:
                raise ValueError("Invalid event identity")
            values.append((source, identity, _ts(row["time"]), kind,
                           *(history.label(row.get(k)) for k in ("target", "actor", "event", "outcome"))))
            if row.get("_detail") is not None:
                details.append((source, identity, json.dumps(row["_detail"], ensure_ascii=True)))
        before = db.total_changes
        db.executemany("INSERT OR IGNORE INTO event VALUES (?,?,?,?,?,?,?,?)", values)
        count = db.total_changes - before
        # A replay can supply normalized detail for a record collected before
        # this schema existed; never overwrite existing historical evidence.
        db.executemany("INSERT OR IGNORE INTO event_detail VALUES (?,?,?)", details)
        return count

    def save_events(self, rows):
        with closing(self.connect()) as db, db:
            return self._save_events(db, rows)

    def event_detail(self, source, event_key):
        with closing(self.connect(read_only=True)) as db:
            row = db.execute("""SELECT event.*,event_detail.payload FROM event
                JOIN event_detail USING (source,event_key) WHERE source=? AND event_key=?""",
                (source, event_key)).fetchone()
        if row is None:
            return None
        return {**{k: row[k] for k in history.FIELDS if k != "time"},
                "time": _iso(row["ts"]), "detail": json.loads(row["payload"])}

    def page(self, filters, *, limit=200, cursor=None, sources=(), actor_ids=()):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Invalid page size")
        clauses, args = [], []
        since = filters.get("since")
        if since:
            clauses.append("ts>=?")
            args.append(_ts(since))
        if filters.get("until"):
            clauses.append("ts<?")
            args.append(_ts(filters["until"]))
        for column in ("source", "kind", "target", "actor", "outcome"):
            if column == "actor" and actor_ids:
                clauses.append("actor IN (" + ",".join("?" for _ in actor_ids) + ")")
                args.extend(actor_ids)
            elif filters.get(column):
                clauses.append(f"instr(fold({column}),?)>0")
                args.append(filters[column].casefold())
        if sources:
            clauses.append("source IN (" + ",".join("?" for _ in sources) + ")")
            args.extend(sources)
        if cursor:
            clauses.append("(ts,source,event_key)<(?,?,?)")
            args.extend(_decode_cursor(cursor))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with closing(self.connect(read_only=True)) as db:
            rows = db.execute("""SELECT event.*, exists(SELECT 1 FROM event_detail AS d
                    WHERE d.source=event.source AND d.event_key=event.event_key) AS has_detail FROM event""" + where +
                              " ORDER BY ts DESC,source DESC,event_key DESC LIMIT ?", (*args, limit + 1)).fetchall()
        data = [{**{k: row[k] for k in history.FIELDS if k != "time"}, "time": _iso(row["ts"]),
                 **({"_detail_key": row["event_key"]} if row["has_detail"] else {})} for row in rows[:limit]]
        next_cursor = _cursor([rows[limit - 1][k] for k in ("ts", "source", "event_key")]) if len(rows) > limit else None
        return data, next_cursor

    def event_kinds(self):
        with closing(self.connect(read_only=True)) as db:
            return [row["kind"] for row in db.execute("SELECT DISTINCT kind FROM event ORDER BY kind")]

    def progress(self, source):
        with closing(self.connect()) as db:
            row = db.execute("SELECT checkpoint FROM collection_source WHERE source=?", (source,)).fetchone()
        return json.loads(row["checkpoint"]) if row and row["checkpoint"] is not None else None

    def set_progress(self, source, checkpoint, status, *, success=False, now=None):
        checked = _iso(_now(now))
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO collection_source VALUES (?,?,?,?,?)
                ON CONFLICT(source) DO UPDATE SET checkpoint=excluded.checkpoint,
                status=excluded.status,checked_at=excluded.checked_at,
                last_success_at=coalesce(excluded.last_success_at,collection_source.last_success_at)""",
                       (source, json.dumps(checkpoint) if checkpoint is not None else None,
                        status, checked, checked if success else None))

    def collection_status(self):
        with closing(self.connect(read_only=True)) as db:
            return [dict(row) for row in db.execute("""SELECT source,status,checked_at,last_success_at
                                                       FROM collection_source ORDER BY source""")]

    def save_measurements(self, samples):
        """Store the numeric fields of one observed sample atomically."""
        normalized = []
        for source, target, metric, unit, sample_key, observed_at, value in samples:
            labels = (source, target, metric, unit, sample_key)
            if not all(history.label(v) and v for v in labels) or type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("Invalid measurement")
            # SQLite REAL is the projection's numeric format. Convert first
            # so valid unsigned counters are not rejected by integer binding.
            normalized.append((*labels, _ts(observed_at), float(value)))
        inserted = 0
        with closing(self.connect()) as db, db:
            for sample in normalized:
                new = db.execute("INSERT OR IGNORE INTO metric_seen VALUES (?,?,?,?,?,?)", sample[:-1]).rowcount
                if new:
                    db.execute("INSERT INTO measurement VALUES (?,?,?,?,?,?,?)", sample)
                    inserted += 1
        return inserted

    def save_measurement(self, source, target, metric, unit, sample_key, observed_at, value):
        return bool(self.save_measurements([(source, target, metric, unit, sample_key, observed_at, value)]))

    @staticmethod
    def _merge_bucket(db, parts):
        db.execute("""INSERT INTO rollup VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source,target,metric,unit,period,bucket) DO UPDATE SET
            n=n+excluded.n,total=total+excluded.total,low=min(low,excluded.low),high=max(high,excluded.high)""", parts)

    def maintain(self, retention=Retention(), *, now=None):
        ts = _now(now)
        with closing(self.connect()) as db, db:
            expired = db.execute("DELETE FROM event WHERE ts<?", (ts - retention.events * _DAY,)).rowcount
            db.execute("""DELETE FROM event_detail WHERE NOT EXISTS (SELECT 1 FROM event
                WHERE event.source=event_detail.source AND event.event_key=event_detail.event_key)""")
            raw_cutoff = ts - retention.raw * _DAY
            # Move only complete UTC buckets, retaining a boundary bucket until
            # its entire time span has reached the next tier.
            boundary = raw_cutoff // _5M * _5M
            parts = db.execute("""SELECT source,target,metric,unit,?,ts/?*?,
                                  count(*),sum(value),min(value),max(value)
                                  FROM measurement WHERE ts<? GROUP BY source,target,metric,unit,ts/?""",
                               (_5M, _5M, _5M, boundary, _5M)).fetchall()
            for row in parts:
                self._merge_bucket(db, tuple(row))
            db.execute("DELETE FROM measurement WHERE ts<?", (boundary,))
            for period, next_period, days in ((_5M, _HOUR, retention.five_minutes),
                                               (_HOUR, _DAY, retention.hourly)):
                boundary = (ts - days * _DAY) // next_period * next_period
                parts = db.execute("""SELECT source,target,metric,unit,?,bucket/?*?,
                                      sum(n),sum(total),min(low),max(high)
                                      FROM rollup WHERE period=? AND bucket<?
                                      GROUP BY source,target,metric,unit,bucket/?""",
                                   (next_period, next_period, next_period, period, boundary, next_period)).fetchall()
                for row in parts:
                    self._merge_bucket(db, tuple(row))
                db.execute("DELETE FROM rollup WHERE period=? AND bucket<?", (period, boundary))
            boundary = (ts - retention.daily * _DAY) // _DAY * _DAY
            db.execute("DELETE FROM rollup WHERE period=? AND bucket<?", (_DAY, boundary))
            db.execute("DELETE FROM metric_seen WHERE ts<?", (boundary,))
        return {"expired_events": expired}

    def metric_buckets(self, source, target, metric, unit):
        with closing(self.connect(read_only=True)) as db:
            rows = db.execute("""SELECT ts AS bucket,0 AS period,1 AS n,value AS total,value AS low,value AS high
                FROM measurement WHERE source=? AND target=? AND metric=? AND unit=?
                UNION ALL SELECT bucket,period,n,total,low,high FROM rollup
                WHERE source=? AND target=? AND metric=? AND unit=? ORDER BY bucket,period""",
                              (source,target,metric,unit,source,target,metric,unit)).fetchall()
        return [dict(time=_iso(row["bucket"]), seconds=row["period"] // _US,
                     count=row["n"], average=row["total"] / row["n"], minimum=row["low"], maximum=row["high"])
                for row in rows]


def collect(store, *, audit_path=None, agents=(), routes=(), read=None, retention=Retention(), now=None):
    """Import existing normalized data; never edit or expire source storage."""
    if read is None:
        from .web_ui import mcp_read
        read = mcp_read
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=retention.events)
    result = {"inserted": 0, "sources": {}}

    def save(rows):
        result["inserted"] += store.save_events([r for r in rows if history.stamp(r["time"]) >= since])

    if audit_path:
        try:
            batch = []
            for row in history.audit_stream(audit_path):
                batch.append(row)
                if len(batch) >= 500:
                    save(batch)
                    batch = []
            save(batch)
            result["sources"]["audit"] = "available"
        except (OSError, ValueError):
            result["sources"]["audit"] = "unavailable"
    for target in agents:
        try:
            page = read({"operation": "host-agent.observation_events",
                         "parameters": {"target": target, "limit": 100}})
            save(history.observations(page, target))
            result["sources"]["agent:" + target] = "recent source window only"
        except (OSError, ValueError, KeyError, TypeError):
            result["sources"]["agent:" + target] = "unavailable"
    for route, source_format in routes:
        try:
            params = {"route": route, "limit": 100, "since": since.isoformat()}
            gap = False
            if source_format != "-":
                params["source_format"] = source_format
            while True:
                page = read({"operation": "monitoring.events", "parameters": dict(params)})
                gap = gap or page.get("cursor_expired") is True
                save(history.external(page))
                after = page.get("next_after")
                if after is None:
                    break
                if type(after) is not int or after <= params.get("after", 0):
                    raise ValueError("Invalid source page cursor")
                params["after"] = after
            result["sources"]["webhook:" + route] = "available; receipts expired" if gap else "available"
        except (OSError, ValueError, KeyError, TypeError):
            result["sources"]["webhook:" + route] = "incomplete or unavailable"
    result.update(store.maintain(retention, now=now))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get(DB_ENV), help="History SQLite path")
    parser.add_argument("--event-days", type=int, default=90)
    parser.add_argument("--raw-days", type=int, default=3)
    parser.add_argument("--five-minute-days", type=int, default=7)
    parser.add_argument("--hourly-days", type=int, default=30)
    parser.add_argument("--daily-days", type=int, default=90)
    subs = parser.add_subparsers(dest="action", required=True)
    importer = subs.add_parser("collect", help="Import configured source records and maintain projection")
    importer.add_argument("--audit", default=os.environ.get("HOMELAB_COMMANDER_WEB_AUDIT_FILE"))
    importer.add_argument("--agent", action="append", default=[])
    importer.add_argument("--route", nargs=2, action="append", default=[], metavar=("ROUTE", "FORMAT"),
                          help="Use '-' as the format for a typed route")
    subs.add_parser("maintain", help="Compact and expire retained projection only")
    args = parser.parse_args()
    if not args.db:
        parser.error("--db or " + DB_ENV + " is required")
    try:
        retention = Retention(args.event_days, args.raw_days, args.five_minute_days, args.hourly_days, args.daily_days)
        store = Store(args.db)
        result = (collect(store, audit_path=args.audit, agents=args.agent, routes=args.route, retention=retention)
                  if args.action == "collect" else store.maintain(retention))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, "History maintenance failed: " + type(exc).__name__ + "\n")
    print(json.dumps(result, sort_keys=True))
    if args.action == "collect" and any("unavailable" in value for value in result["sources"].values()):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
