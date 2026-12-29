"""Durable, read-only CE package discovery; no package repository refresh or apply."""
import asyncio
import json
import os
import time

CHECK_INTERVAL = 6 * 60 * 60
POLL_INTERVAL = 60


def check_interval(env=None):
    env = os.environ if env is None else env
    try:
        value = int(env.get("HOMELAB_COMMANDER_TUNE_CHECK_INTERVAL_SECONDS", CHECK_INTERVAL))
    except (ValueError, TypeError):
        return CHECK_INTERVAL
    return value if value > 0 else CHECK_INTERVAL


def empty_report(status):
    return {"status": status, "manager": "", "metadata": "local_cache",
            "packages": [], "truncated": False}


CATEGORIES = ("linux", "proxmox", "docker", "container", "unknown")

def package_category(row):
    category = row.get("category")
    return category if category in CATEGORIES else "unknown"

def category_counts(rows):
    counts = dict.fromkeys(CATEGORIES, 0)
    for row in rows:
        counts[package_category(row)] += 1
    return counts

def valid_report(report):
    return (isinstance(report, dict)
            and set(report) == {"status", "manager", "metadata", "packages", "truncated"}
            and report["status"] in ("checked_cached", "unavailable", "unsupported")
            and report["manager"] in ("", "apt", "dnf", "apk")
            and report["metadata"] == "local_cache" and type(report["truncated"]) is bool
            and isinstance(report["packages"], list)
            and all(isinstance(row, dict) and {"name", "installed_version", "available_version"} <= set(row) <= {"name", "installed_version", "available_version", "origin", "category"}
                    and all(isinstance(value, str) for value in row.values())
                    and ("category" not in row or row["category"] in CATEGORIES) for row in report["packages"]))


class TuneCandidates:
    def __init__(self, gateway, *, interval=None, clock=time.time):
        self.gateway = gateway
        self.db = gateway.registry.db
        self.interval = check_interval() if interval is None else interval
        self.clock = clock
        self.locks = {}
        self.db.execute("""CREATE TABLE IF NOT EXISTS tune_package_candidates(
            agent_id TEXT PRIMARY KEY, last_attempt REAL NOT NULL,
            last_status TEXT NOT NULL, last_report TEXT NOT NULL,
            last_success REAL, successful_report TEXT)""")
        self.db.commit()

    def _row(self, identity):
        return self.db.execute(
            "SELECT last_attempt,last_status,last_report,last_success,successful_report "
            "FROM tune_package_candidates WHERE agent_id=?", (identity,)).fetchone()

    def _registered(self, identity):
        return self.db.execute("SELECT 1 FROM agent WHERE agent_id=?", (identity,)).fetchone() is not None

    def snapshot(self, identity):
        row = self._row(identity) if self._registered(identity) else None
        online = identity in self.gateway.sessions
        if row is None:
            return {"status": "unchecked", "evidence_state": "none", "connection": "connected" if online else "offline",
                    "last_attempt": None, "last_success": None, "next_due": None, "interval_seconds": self.interval,
                    "report": None}
        attempted, status, _, successful, report = row
        fresh = (status == "checked_cached" and online and successful is not None
                 and 0 <= self.clock() - successful < self.interval)
        evidence = "fresh" if fresh else ("stale" if report is not None else "none")
        return {"status": status, "evidence_state": evidence, "connection": "connected" if online else "offline",
                "last_attempt": attempted, "last_success": successful, "next_due": attempted + self.interval,
                "interval_seconds": self.interval, "report": json.loads(report) if report is not None else None}

    def _record(self, identity, report, attempted):
        successful = self.clock() if report["status"] == "checked_cached" else None
        raw = json.dumps(report, separators=(",", ":"))
        with self.db:
            self.db.execute("""INSERT INTO tune_package_candidates
                (agent_id,last_attempt,last_status,last_report,last_success,successful_report)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(agent_id) DO UPDATE SET last_attempt=excluded.last_attempt,
                last_status=excluded.last_status,last_report=excluded.last_report,
                last_success=COALESCE(excluded.last_success,tune_package_candidates.last_success),
                successful_report=COALESCE(excluded.successful_report,tune_package_candidates.successful_report)""",
                (identity, attempted, report["status"], raw, successful, raw if successful is not None else None))

    async def _pages(self, identity, session, legacy):
        from .host_client import HostClientError
        try:
            first = await self.gateway.request(identity, {"operation": "package_check", "offset": 0}, expected=session)
        except (HostClientError, TimeoutError):
            return legacy
        if not isinstance(first, dict) or first.get("status") != "checked_cached" or "revision" not in first:
            return legacy
        rows = []
        page = first
        total, revision = first.get("total"), first.get("revision")
        if type(total) is not int or total < 0 or not isinstance(revision, str):
            return empty_report("unavailable")
        while True:
            if not isinstance(page, dict):
                return empty_report("unavailable")
            base = {k: page.get(k) for k in ("status", "manager", "metadata", "packages", "truncated")}
            if (not valid_report(base) or page.get("offset") != len(rows) or page.get("total") != total
                    or page.get("revision") != revision or page.get("manager") != first.get("manager")
                    or len(page["packages"]) > 100):
                return empty_report("unavailable")
            rows.extend(page["packages"])
            if len(rows) > total or page["truncated"] != (len(rows) < total):
                return empty_report("unavailable")
            if len(rows) == total:
                return {**base, "packages": rows, "truncated": False}
            if not page["packages"]:
                return empty_report("unavailable")
            try:
                page = await self.gateway.request(identity, {"operation": "package_check", "offset": len(rows), "revision": revision}, expected=session)
            except (HostClientError, TimeoutError):
                return empty_report("unavailable")

    async def refresh(self, identity, *, force=False):
        from .host_client import HostClientError
        async with self.locks.setdefault(identity, asyncio.Lock()):
            if not self._registered(identity):
                return empty_report("unsupported")
            row = self._row(identity)
            now = self.clock()
            if not force and row is not None and 0 <= now - row[0] < self.interval:
                return json.loads(row[2])
            session = self.gateway.sessions.get(identity)
            if session is None:
                # A manual read can report unavailability; automatic polling never
                # consumes a connected host's next check before it comes online.
                if force:
                    self._record(identity, empty_report("unavailable"), now)
                return empty_report("unavailable")
            try:
                report = await self.gateway.request(identity, {"operation": "package_check"}, expected=session)
            except HostClientError as error:
                report = empty_report("unsupported" if str(error) ==
                                      "Installed agent does not support native package checks" else "unavailable")
            except TimeoutError:
                report = empty_report("unavailable")
            if not valid_report(report):
                report = empty_report("unavailable")
            if report["status"] == "checked_cached" and report["truncated"]:
                report = await self._pages(identity, session, report)
            self._record(identity, report, now)
            return report

    async def tick(self):
        # Connected, registered agents only. Package candidates remain keyed to
        # their stable enrollment identity even if the public target is renamed.
        parallel = asyncio.Semaphore(8)

        async def check(identity):
            async with parallel:
                await self.refresh(identity)
        await asyncio.gather(*(check(identity) for identity in tuple(self.gateway.sessions)))

    async def run(self):
        while True:
            await self.tick()
            await asyncio.sleep(POLL_INTERVAL)
