"""One shared agent roster and release check for the operator's update page."""
import asyncio
import json
import hashlib
from collections.abc import Callable
import time

from .agent_artifacts import ArtifactUnavailable
from .agent_update import version_health
from .release_check import CHECK_INTERVAL, choose, iso, version_key
from .host_profile import PROFILE_REFRESH_INTERVAL

MAX_PROFILE_ROWS = 128
PROFILE_REFRESH_BATCH = 48
OVERVIEW_PAGE_ROWS = 32
GATEWAY_PAGE_BYTES = 60_000


class AgentOverview:
    def __init__(self, gateway, fetch_catalog: Callable | None, *, preview=False, clock=time.time, channel_store=None, public_source=False):
        self.gateway = gateway
        self.fetch_catalog = fetch_catalog
        self.preview = preview
        self.channel_store = channel_store
        self.public_source = public_source
        self.clock = clock
        self.releases = []
        self.checked_at = None
        self.last_attempt = None
        self.release_status = "unchecked"
        self.last_health = {}
        self._refresh_lock = asyncio.Lock()
        self._profile_refresh_lock = asyncio.Lock()
        self._profile_attempts = {}

    async def refresh(self, *, force=False):
        if self.fetch_catalog is None:
            return
        async with self._refresh_lock:
            now = self.clock()
            if not force and self.last_attempt is not None and 0 <= now - self.last_attempt < CHECK_INTERVAL:
                return
            self.last_attempt = now
            try:
                catalog = await asyncio.to_thread(self.fetch_catalog)
            except (ArtifactUnavailable, OSError, ValueError):
                self.release_status = "unavailable"
            else:
                self.releases = catalog
                self.checked_at = self.clock()
                self.release_status = "fresh"

    async def run(self):
        while self.fetch_catalog is not None:
            await self.refresh()
            await asyncio.sleep(CHECK_INTERVAL)

    def _profile_row(self, agent_id):
        session = self.gateway.sessions.get(agent_id)
        current = session is not None and self.gateway.profile_sessions.get(agent_id) is session
        cached = self.gateway.registry.profiles.snapshot(agent_id, current=current)
        evidence = cached["profile"]
        row = {"agent_id": agent_id, "session": "connected" if session is not None else "offline",
               "profile_status": cached["profile_status"], "observed_at": cached["profile_observed_at"]}
        if evidence is not None:
            row.update({
                "operating_system": evidence["os"]["name"] or evidence["os"]["distribution"],
                "platform": evidence["platform"],
                "logical_cpus": evidence["cpu"]["logical_cpus"],
                "memory_bytes": evidence["memory"]["total_bytes"],
                "root_total_bytes": evidence["disks"]["root_total_bytes"],
                "runtimes": evidence["runtimes"]["detected"],
                "package_managers": evidence["package_managers"]["detected"],
            })
        return row

    def profile_inventory(self, *, cursor=""):
        """Read a page of stored profile evidence; no fleet-size limit."""
        ids = self.gateway.registry.db.execute(
            "SELECT agent_id FROM agent WHERE agent_id > ? ORDER BY agent_id", (cursor,))
        rows, more = [], False
        for (agent_id,) in ids:
            row = self._profile_row(agent_id)
            if (len(rows) >= MAX_PROFILE_ROWS
                    or len(json.dumps(rows + [row]).encode("utf-8")) > GATEWAY_PAGE_BYTES):
                more = True
                break
            rows.append(row)
        if more and not rows:
            raise ValueError("Individual profile exceeds gateway response size")
        # A cheap revision fences changes across pages without rereading all
        # stored profile JSON. Include live session membership as well as DB
        # changes; conservative partial evidence is preferable to a false full view.
        db = self.gateway.registry.db
        live = sorted(identity for identity, session in self.gateway.sessions.items()
                      if getattr(self.gateway, "profile_sessions", {}).get(identity) is session)
        revision = hashlib.sha256(json.dumps(
            [db.total_changes, db.execute("PRAGMA data_version").fetchone()[0], live], sort_keys=True).encode()).hexdigest()
        return {"items": rows, "truncated": more, "page_revision": revision,
                **({"next_cursor": rows[-1]["agent_id"]} if more else {})}

    async def refresh_profiles(self, *, force=False, cursor="", paged=False):
        """Re-read supported native profiles only when due or explicitly requested."""
        from .host_client import HostClientError

        if self._profile_refresh_lock.locked():
            return {"status": "in_progress", "attempted": 0, "updated": 0, "unconfirmed": 0}
        async with self._profile_refresh_lock:
            now = self.clock()
            connected = sorted(self.gateway.sessions.items())
            self._profile_attempts = {identity: stamp for identity, stamp in self._profile_attempts.items()
                                      if identity in self.gateway.sessions}
            due = []
            for identity, session in connected:
                observed = self._profile_row(identity)["profile_status"] == "observed"
                attempted_at = self._profile_attempts.get(identity)
                recent_attempt = (attempted_at is not None and 0 <= now - attempted_at < PROFILE_REFRESH_INTERVAL)
                if force or (not observed and not recent_attempt):
                    due.append((identity, session))
            if paged:
                due = [(identity, session) for identity, session in due if identity > cursor]
            additional = max(0, len(due) - PROFILE_REFRESH_BATCH) if paged else 0
            if paged:
                due = due[:PROFILE_REFRESH_BATCH]
            parallel = asyncio.Semaphore(16)

            async def collect(identity, session):
                async with parallel:
                    self._profile_attempts[identity] = self.clock()
                    try:
                        profile = await asyncio.wait_for(self.gateway.request(
                            identity, {"operation": "host_profile"}, expected=session), timeout=3)
                    except (HostClientError, TimeoutError):
                        return False
                    if (self.gateway.sessions.get(identity) is session
                            and self.gateway.registry.profiles.accept(identity, profile)):
                        self.gateway.profile_sessions[identity] = session
                        return True
                    return False

            results = []
            for start in range(0, len(due), PROFILE_REFRESH_BATCH):
                results.extend(await asyncio.gather(*(collect(identity, session)
                    for identity, session in due[start:start + PROFILE_REFRESH_BATCH])))
            updated = sum(results)
            return {"status": "completed", "attempted": len(results), "updated": updated,
                    "unconfirmed": len(results) - updated, "additional": additional,
                    **({"next_cursor": due[-1][0]} if additional else {})}

    async def run_profiles(self):
        # Check due timestamps with a lightweight timer. There is no host
        # operation before the 24-hour profile interval has elapsed.
        while True:
            await asyncio.sleep(300)
            await self.refresh_profiles()

    def current_channel(self):
        return self.channel_store.get() if self.channel_store is not None else "stable"

    def public_channel_status(self):
        from .release_channels import channel_status
        status = self.release_status if self.public_source else "not_configured"
        if status == "fresh" and self.clock() - self.checked_at >= CHECK_INTERVAL:
            status = "stale"
        return channel_status(self.current_channel(), self.releases, state=status)

    def select_release(self, component, installed, *, platform=None, channel=None):
        if self.public_source:
            from .release_channels import choose_public
            return choose_public(self.releases, component, installed, channel=channel or self.current_channel(), platform=platform)
        return choose(self.releases, component, installed, preview=self.preview, platform=platform)

    async def snapshot(self, updates=None, *, cursor=None):
        from .host_client import HostClientError

        registry = self.gateway.registry.db
        ids = [row[0] for row in registry.execute("SELECT agent_id FROM agent ORDER BY agent_id")] if cursor is None else [
            row[0] for row in registry.execute(
                "SELECT agent_id FROM agent WHERE agent_id > ? ORDER BY agent_id LIMIT ?",
                (cursor, OVERVIEW_PAGE_ROWS + 1))]
        more = cursor is not None and len(ids) > OVERVIEW_PAGE_ROWS
        if more:
            ids = ids[:OVERVIEW_PAGE_ROWS]
        parallel = asyncio.Semaphore(16)
        selected_channel = self.current_channel() if self.public_source else None
        status = self.release_status
        if status == "fresh" and self.clock() - self.checked_at >= CHECK_INTERVAL:
            status = "stale"

        async def row(agent_id):
            session = self.gateway.sessions.get(agent_id)
            connection = "offline" if session is None else "unknown"
            report = None
            installation = "unknown"
            if session is not None:
                async with parallel:
                    try:
                        observed = await asyncio.wait_for(self.gateway.request(
                            agent_id, {"operation": "health"}, expected=session), timeout=2)
                    except (HostClientError, TimeoutError):
                        pass
                    else:
                        if isinstance(observed, dict) and observed.get("status") == "ok":
                            connection = "connected"
                            if version_health(observed):
                                report = observed
                                self.last_health[agent_id] = observed
                    if report is not None:
                        try:
                            worker = await asyncio.wait_for(self.gateway.request(
                                agent_id, {"operation": "package_worker"}, expected=session), timeout=2)
                        except (HostClientError, TimeoutError):
                            pass
                        else:
                            if worker == {"available": True}:
                                installation = "complete"
                            elif worker == {"available": False}:
                                installation = "incomplete"
            seen = report or self.last_health.get(agent_id)
            installed = seen["version"] if seen is not None else None
            platform = seen["platform"].replace("/", "-", 1) if seen is not None else None
            latest = None
            newer = None
            if status == "fresh" and platform is not None:
                candidate = self.select_release("agent", installed, platform=platform, channel=selected_channel)
                latest = candidate["latest"]["version"] if candidate["latest"] is not None else None
                if report is not None and latest is not None:
                    newer = version_key(latest) > version_key(installed)
            job = None
            if updates is not None:
                result = registry.execute(
                    "SELECT version,status,reason FROM agent_updates WHERE agent_id=? ORDER BY rowid DESC LIMIT 1",
                    (agent_id,),
                ).fetchone()
                if result:
                    job = dict(zip(("version", "status", "reason"), result))
            profiles = getattr(self.gateway.registry, "profiles", None)
            current = session is not None and getattr(self.gateway, "profile_sessions", {}).get(agent_id) is session
            profile = (profiles.snapshot(agent_id, current=current and connection == "connected")
                       if profiles is not None else
                       {"profile": None, "profile_observed_at": None, "profile_status": "unknown"})
            uninstalls = getattr(self.gateway.registry, "uninstalls", None)
            return {"agent_id": agent_id, "connection": connection, "installed": installed,
                    "installation": installation,
                    **({"uninstall": uninstalls.last(agent_id)} if uninstalls is not None else {}),
                    "available": latest, "newer": newer, "update": job,
                    "platform": platform, "protocol": seen["protocol"] if seen is not None else None,
                    **profile}

        # Reuse the same cached metadata for Core and Agent discovery. Only send
        # the latest selected releases (bounded independently of repository size).
        candidates = []
        for component, platform in (("commander", None), ("agent", None),
                                    ("agent", "linux-amd64"), ("agent", "linux-arm64")):
            latest = self.select_release(component, None, platform=platform, channel=selected_channel)["latest"]
            if latest is not None and latest not in candidates:
                candidates.append(latest)
        uninstalls = getattr(self.gateway.registry, "uninstalls", None)
        result = {**({"completed_uninstalls": uninstalls.completed()} if uninstalls is not None else {}),
                "release_status": status, "last_success": iso(self.checked_at),
                "last_attempt": iso(self.last_attempt), "release_configured": self.fetch_catalog is not None,
                "updates_configured": updates is not None,
                **({"public_channel":selected_channel} if self.public_source else {}),
                "release_candidates": candidates,
                "items": []}
        # Predetermine the candidate page from stored profile evidence and
        # response metadata, before requesting health, so concurrent scans never
        # share a cache or repeatedly probe rows that cannot fit.
        if cursor is not None:
            profiles = getattr(self.gateway.registry, "profiles", None)
            remaining = GATEWAY_PAGE_BYTES - len(json.dumps(result).encode("utf-8"))
            count = 0
            for identity in ids:
                profile = profiles.snapshot(identity) if profiles is not None else {}
                evidence = len(json.dumps(profile).encode("utf-8"))
                # Leave room for status, release/health and small job fields.
                estimate = evidence + 2048
                if count and estimate > remaining:
                    more = True
                    break
                remaining -= estimate
                count += 1
            ids = ids[:count]
        # Health calls are bounded in groups, independently of the fleet size.
        for start in range(0, len(ids), OVERVIEW_PAGE_ROWS):
            rows = await asyncio.gather(*(row(identity) for identity in ids[start:start + OVERVIEW_PAGE_ROWS]))
            if cursor is None:
                result["items"].extend(rows)
                continue
            for item in rows:
                if len(json.dumps({**result, "items": result["items"] + [item]}).encode("utf-8")) > GATEWAY_PAGE_BYTES:
                    more = True
                    break
                result["items"].append(item)
            if more and len(result["items"]) < len(ids):
                break
        if more:
            if not result["items"]:
                raise ValueError("Individual overview row exceeds gateway response size")
            result["next_cursor"] = result["items"][-1]["agent_id"]
        return result


def gateway_catalog_fetch(env, artifact_cache=None):
    """Keep one shared gateway release catalog; configured metadata is never guessed."""
    from .release_channels import public_catalog_url
    url = public_catalog_url()
    if url:
        from .release_check import fetch_releases
        return lambda: fetch_releases(url)
    source = getattr(artifact_cache, "resolve_ref", None)
    fetch = getattr(source, "release_catalog", None)
    if callable(fetch):
        return fetch
    from .agent_artifacts import connected_release_config

    config = connected_release_config(env)
    if config is not None:
        # Keep a metadata-only check available when the explicit artifact
        # cache lacks its deployment origin. The existing authentic target
        # is still used; missing configuration surfaces as unavailable.
        def fetch_connected():
            from .agent_release_source import connected_release_source
            return connected_release_source(config, env).release_catalog()
        return fetch_connected
    url = env.get("HOMELAB_COMMANDER_RELEASE_CATALOG_URL")
    if url:
        from .release_check import fetch_releases
        return lambda: fetch_releases(url)
    return None


def overview_action(env):
    if not env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"):
        return None
    from .host_client import _gateway_call, _gateway_pages

    def snapshot():
        return _gateway_pages("agent_overview", environ=env)

    snapshot.refresh = lambda: _gateway_pages("agent_overview_refresh", continuation="agent_overview", environ=env)
    return snapshot
