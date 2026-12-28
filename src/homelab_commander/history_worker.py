"""Periodic read-only source collection and retention for persistent History."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from pathlib import Path
import signal
import stat
import sqlite3
from threading import Event

from . import history
from .history_store import DB_ENV, Retention, Store
from .host_client import HostClientError, _configured_agent_links, _outbound_catalog
from .webhooks import CONFIG, WebhookError, load_settings


def discover(environ, explicit_agents=(), explicit_routes=()):
    """Use the existing target/config readers; do not infer legacy formats."""
    agents = set(explicit_agents)
    routes = dict(explicit_routes)
    statuses = {}
    inbox_identity = None
    try:
        # Discovery returns configured call aliases, not internal agent IDs.
        aliases = _configured_agent_links(environ)
        seen = {aliases[alias] for alias in explicit_agents if alias in aliases}
        for alias, agent_id in sorted(aliases.items()):
            if agent_id not in seen:
                agents.add(alias)
                seen.add(agent_id)
        statuses["agent-discovery"] = ("available" if aliases or environ.get("HOMELAB_COMMANDER_AGENT_LINKS")
                                       else "not configured")
        if environ.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"):
            roster, state = _outbound_catalog(environ, tolerate_unavailable=True)
            for alias, row in sorted(roster.items()):
                if row["transport"] == "outbound-agent" and row["agent_id"] not in seen:
                    agents.add(alias)
                    seen.add(row["agent_id"])
            statuses["agent-discovery"] = state

    except HostClientError:
        statuses["agent-discovery"] = "unavailable"
    if environ.get(CONFIG):
        try:
            settings = load_settings(environ, allow_empty=True)
            for name, options in settings.routes.items():
                template = getattr(options, "monitoring", None)
                if template:
                    # A pinned format is authoritative; omit a format in the
                    # read request so the provider applies its own template.
                    routes[name] = "-"
                elif name not in routes:
                    statuses["webhook:" + name] = "legacy format not selected"
            info = settings.inbox.stat()
            inbox_identity = [info.st_dev, info.st_ino]
            statuses["webhook-discovery"] = "available"
        except (WebhookError, OSError):
            statuses["webhook-discovery"] = "unavailable"
    else:
        statuses["webhook-discovery"] = "not configured"
    return sorted(agents), sorted(routes.items()), inbox_identity, statuses


def _save(store, rows, since):
    return store.save_events([r for r in rows if history.stamp(r["time"]) >= since])


def audit_cycle(store, path, since, stop):
    """Use complete line boundaries and an inode-aware file checkpoint."""
    previous = store.progress("audit")
    checkpoint = previous
    inserted = 0
    state = "available"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("invalid audit input")
            identity = [info.st_dev, info.st_ino]
            offset = previous.get("offset", 0) if isinstance(previous, dict) and previous.get("file") == identity else 0
            if type(offset) is not int or not 0 <= offset <= info.st_size:
                offset = 0
            stream.seek(offset)
            batch = []
            end = info.st_size
            while stream.tell() < end and not stop.is_set():
                start = stream.tell()
                line = stream.readline(min(4097, end - start))
                if not line.endswith(b"\n"):
                    # Drain oversized records only to the initial snapshot
                    # boundary; an incomplete append is retried next cycle.
                    while line and not line.endswith(b"\n") and stream.tell() < end:
                        line = stream.readline(min(4097, end - stream.tell()))
                    if not line.endswith(b"\n"):
                        stream.seek(start)
                        state = "partial final record pending"
                        break
                else:
                    record = history.audit_line(line.rstrip(b"\n"))
                    if record:
                        batch.append(record)
                offset = stream.tell()
                if len(batch) >= 500:
                    inserted += _save(store, batch, since)
                    batch = []
                    checkpoint = {"file": identity, "offset": offset}
                    store.set_progress("audit", checkpoint, "collecting")
            inserted += _save(store, batch, since)
            checkpoint = {"file": identity, "offset": offset}
            if stop.is_set():
                state = "paused"
        store.set_progress("audit", checkpoint, state, success=state == "available")
    except (OSError, ValueError):
        state = "unavailable"
        store.set_progress("audit", checkpoint, state)
    return inserted, state


def webhook_cycle(store, route, fmt, inbox_identity, since, stop, read):
    source = "webhook:" + route
    previous = store.progress(source)
    signature = {"inbox": inbox_identity, "format": fmt}
    after = (previous.get("after", 0) if inbox_identity is not None and
             isinstance(previous, dict) and previous.get("signature") == signature else 0)
    gap = bool(previous.get("retention_gap")) if isinstance(previous, dict) and previous.get("signature") == signature else False
    if type(after) is not int or after < 0:
        after = 0
    checkpoint = {"signature": signature, "after": after, "retention_gap": gap}
    inserted = 0
    state = "available"
    try:
        while not stop.is_set():
            params = {"route": route, "limit": 100, "after": after}
            if fmt != "-":
                params["source_format"] = fmt
            page = read({"operation": "monitoring.events", "parameters": params})
            gap = gap or page.get("cursor_expired") is True
            inserted += _save(store, history.external(page), since)
            next_after = page.get("next_after")
            if next_after is not None and (type(next_after) is not int or next_after <= after):
                raise ValueError("Invalid source page cursor")
            recognized = [row.get("sequence") for row in page.get("events", [])
                          if isinstance(row, dict) and type(row.get("sequence")) is int]
            # Older projections do not expose the final scanned sequence if
            # the last receipt was unrecognized. Keep the last proven cursor;
            # re-reading such a tail is harmless and does not lose a receipt.
            after = next_after if next_after is not None else max([after, *recognized])
            checkpoint = {"signature": signature, "after": after, "retention_gap": gap}
            store.set_progress(source, checkpoint, "collecting")
            if next_after is None:
                break
        if stop.is_set():
            state = "paused"
        elif inbox_identity is None:
            state = "available; inbox identity unconfirmed"
        if gap:
            state += "; receipts expired before collection"
        store.set_progress(source, checkpoint, state, success=not stop.is_set())
    except (OSError, ValueError, KeyError, TypeError):
        state = "incomplete or unavailable"
        store.set_progress(source, checkpoint, state)
    return inserted, state


def agent_cycle(store, target, since, stop, read):
    source = "agent:" + target
    if stop.is_set():
        return 0, "paused"
    try:
        page = read({"operation": "host-agent.observation_events",
                     "parameters": {"target": target, "limit": 100}})
        inserted = _save(store, history.observations(page, target), since)
        state = "available; recent source window only"
        store.set_progress(source, None, state, success=True)
        return inserted, state
    except (OSError, ValueError, KeyError, TypeError):
        store.set_progress(source, None, "unavailable")
        return 0, "unavailable"


def cycle(store, *, retention=Retention(), audit_path=None, agents=(), routes=(), environ=None,
          read=None, stop=None, now=None):
    if read is None:
        from .web_ui import mcp_read
        read = mcp_read
    environ = os.environ if environ is None else environ
    stop = stop or Event()
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=retention.events)
    discovered_agents, discovered_routes, inbox_identity, statuses = discover(environ, agents, routes)
    result = {"inserted": 0, "sources": statuses}
    for source, status in statuses.items():
        store.set_progress(source, store.progress(source), status, success=status == "available")
    audit_path = audit_path or environ.get("HOMELAB_COMMANDER_AUDIT_FILE") or environ.get("HOMELAB_COMMANDER_WEB_AUDIT_FILE")
    if audit_path and not stop.is_set():
        count, status = audit_cycle(store, audit_path, since, stop)
        result["inserted"] += count
        statuses["audit"] = status
    elif not audit_path:
        statuses["audit"] = "not configured"
        store.set_progress("audit", store.progress("audit"), "not configured")
    for target in discovered_agents:
        if stop.is_set():
            break
        count, status = agent_cycle(store, target, since, stop, read)
        result["inserted"] += count
        statuses["agent:" + target] = status
    for route, fmt in discovered_routes:
        if stop.is_set():
            break
        count, status = webhook_cycle(store, route, fmt, inbox_identity, since, stop, read)
        result["inserted"] += count
        statuses["webhook:" + route] = status
    if not stop.is_set():
        # Trace uses the exact existing passive inventory operation. No new
        # probing or diagnosis is triggered for unconfigured infrastructure.
        from .api_tools import infrastructure_configured
        from .docker import DockerError
        from .proxmox import ProxmoxError
        from .history_trace import inventory_snapshot, inventory_unavailable
        try:
            if infrastructure_configured(environ):
                from .infrascan import collect_inventory
                snapshot = collect_inventory(read)
                count, coverage = inventory_snapshot(store, snapshot, now=now)
                result["inserted"] += count
                statuses.update(coverage)
                statuses["inventory"] = "available"
            else:
                inventory_unavailable(store, now=now, status="not configured")
                statuses["inventory"] = "not configured"
        except (DockerError, ProxmoxError, OSError, ValueError, KeyError, TypeError):
            inventory_unavailable(store, now=now)
            statuses["inventory"] = "unavailable"
    from .policy_startup import STATE_ENV
    from . import history_approvals
    if environ.get(STATE_ENV) and not stop.is_set():
        count, status = history_approvals.collect(store, Path(environ[STATE_ENV]) / "approvals.sqlite3", since, stop)
        result["inserted"] += count
        statuses["policy-approvals"] = status
    from . import history_triage
    if environ.get(history_triage.STATE_ENV) and not stop.is_set():
        count, status = history_triage.collect(store, since, stop, read)
        result["inserted"] += count
        statuses["diagnosis"] = status
    elif not environ.get(history_triage.STATE_ENV):
        statuses["diagnosis"] = "not configured"
        store.set_progress("diagnosis", None, "not configured")
    result.update(store.maintain(retention, now=now))
    return result


def main():
    # The standard history service extends core and shares the same marker.
    # Discover the idempotently seeded incoming route config in this process,
    # and publish incident evidence to the same existing outbox.
    from .webhook_defaults import configure as configure_webhooks
    try:
        configure_webhooks(os.environ)
    except (OSError,ValueError):
        print("History worker default webhook state unavailable",file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get(DB_ENV))
    parser.add_argument("--interval-seconds", type=float, default=60)
    parser.add_argument("--event-days", type=int, default=90)
    parser.add_argument("--raw-days", type=int, default=3)
    parser.add_argument("--five-minute-days", type=int, default=7)
    parser.add_argument("--hourly-days", type=int, default=30)
    parser.add_argument("--daily-days", type=int, default=90)
    parser.add_argument("--audit")
    parser.add_argument("--agent", action="append", default=[])
    parser.add_argument("--route", nargs=2, action="append", default=[], metavar=("ROUTE", "FORMAT"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--status", action="store_true")
    args = parser.parse_args()
    if not args.db:
        parser.error("--db or " + DB_ENV + " is required")
    if not 0 < args.interval_seconds < float("inf"):
        parser.error("interval must be positive and finite")
    try:
        retention = Retention(args.event_days, args.raw_days, args.five_minute_days, args.hourly_days, args.daily_days)
        store = Store(Path(args.db))
        if args.status:
            print(json.dumps(store.collection_status()), flush=True)
            return 0
    except (OSError, ValueError, sqlite3.Error):
        from .webhook_platform_incidents import capture
        capture("history",args.db,False)
        parser.exit(1, "History worker configuration unavailable\n")
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        try:
            result = cycle(store, retention=retention, audit_path=args.audit, agents=args.agent,
                           routes=args.route, stop=stop)
            print(json.dumps(result, sort_keys=True), flush=True)
            failed = any("unavailable" in value for value in result["sources"].values())
            from .webhook_platform_incidents import capture
            capture("history",args.db,not failed)
        except (OSError, ValueError, sqlite3.Error) as exc:
            from .webhook_platform_incidents import capture
            capture("history",args.db,False)
            print(json.dumps({"error": type(exc).__name__}), flush=True)
            failed = True
        if args.once:
            return 2 if failed else 0
        stop.wait(args.interval_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
