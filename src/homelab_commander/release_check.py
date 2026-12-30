"""Read-only, shared release catalog for Thelyn and Thelyn Host Agent."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import count
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from .agent_release_naming import agent_asset_names

CHECK_INTERVAL = 3600
PAGE_SIZE = 100
MAX_RESPONSE = 4 * 1024 * 1024
_VERSION = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?")
_AGENT_PREFIX = "host-agent-"
_PLATFORMS = ("linux-amd64", "linux-arm64")


def version_key(version):
    if not isinstance(version, str) or len(version) > 80:
        return None
    match = _VERSION.fullmatch(version)
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    parts = pre.split(".") if pre else ()
    if any(p.isdigit() and len(p) > 1 and p[0] == "0" for p in parts):
        return None
    return (int(major), int(minor), int(patch), not pre,
            tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts))


def normalize_releases(rows):
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Invalid releases response")
    catalog = []
    tags = set()
    for row in rows:
        tag = row.get("tag_name")
        if not isinstance(tag, str) or row.get("draft") is True or tag in tags:
            continue
        agent = tag.startswith(_AGENT_PREFIX)
        version = tag.removeprefix(_AGENT_PREFIX) if agent else tag
        key = version_key(version)
        if not version.startswith("v") or key is None:
            continue
        assets = row.get("assets", [])
        if not isinstance(assets, list):
            raise ValueError("Invalid release assets")
        names = {asset["name"] for asset in assets
                 if isinstance(asset, dict) and isinstance(asset.get("name"), str)
                 and asset.get("state", "uploaded") == "uploaded"}
        platforms = [platform for platform in _PLATFORMS if names.intersection(agent_asset_names(platform))]
        catalog.append({"component": "agent" if agent else "commander", "tag": tag, "version": version,
                        "preview": row.get("prerelease") is True or not key[3], "platforms": platforms})
        tags.add(tag)
    return catalog


def fetch_releases(url, opener=urlopen):
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Invalid release catalog URL")
    entries = []
    seen_pages = set()
    for page in count(1):
        request = Request(f"{url}?per_page={PAGE_SIZE}&page={page}",
                          headers={"Accept": "application/json", "User-Agent": "Thelyn release check"})
        with opener(request, timeout=8) as response:
            payload = response.read(MAX_RESPONSE + 1)
        if len(payload) > MAX_RESPONSE:
            raise ValueError("Release response too large")
        rows = json.loads(payload)
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            raise ValueError("Invalid release page")
        if len(rows) == PAGE_SIZE:
            fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).digest()
            if fingerprint in seen_pages:
                raise ValueError("Release catalog pagination repeated a page")
            seen_pages.add(fingerprint)
        entries.extend(rows)
        if len(rows) < PAGE_SIZE:
            return normalize_releases(entries)


def choose(catalog, component, installed, *, preview=False, platform=None):
    current = version_key(installed)
    candidates = [r for r in catalog if r["component"] == component and (preview or not r["preview"])
                  and (component == "commander" or platform is None or platform in r["platforms"])]
    latest = max(candidates, key=lambda r: version_key(r["version"]), default=None)
    return {"installed": installed, "latest": latest, "newer": (version_key(latest["version"]) > current
            if latest is not None and current is not None else None)}


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp is not None else None


class ReleaseCheck:
    def __init__(self, path, source, *, fetch=fetch_releases, clock=time.time):
        self.path, self.source, self.fetch, self.clock = Path(path), source, fetch, clock

    def _open(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.execute("""CREATE TABLE IF NOT EXISTS release_catalog (
            source TEXT PRIMARY KEY, attempt REAL NOT NULL, success REAL, state TEXT NOT NULL, releases TEXT NOT NULL
        )""")
        return db

    @staticmethod
    def _snapshot(row, now):
        attempt, success, state, releases = row or (None, None, "unchecked", "[]")
        if success is not None and (state != "fresh" or now - success >= CHECK_INTERVAL):
            state = "stale"
        return {"status": state, "last_attempt": iso(attempt), "last_success": iso(success),
                "releases": json.loads(releases)}

    def status(self):
        if not self.path.exists():
            return self._snapshot(None, self.clock())
        with closing(self._open()) as db:
            row = self._row(db)
        return self._snapshot(row, self.clock())

    def _row(self, db):
        return db.execute("SELECT attempt,success,state,releases FROM release_catalog WHERE source=?",
                          (self.source,)).fetchone()

    def refresh(self, *, force=False):
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db)
            now = self.clock()
            if row and not force and 0 <= now - row[0] < CHECK_INTERVAL:
                return self._snapshot(row, now)
            _, last_success, _, previous = row or (None, None, None, "[]")
            try:
                result = json.dumps(self.fetch(self.source), separators=(",", ":"))
            except (OSError, ValueError):
                row = (now, last_success, "unavailable", previous)
            else:
                row = (now, now, "fresh", result)
            db.execute("INSERT OR REPLACE INTO release_catalog VALUES (?,?,?,?,?)", (self.source, *row))
        return self._snapshot(row, now)


_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")


def agent_health(path, agent_id):
    """Use the existing agent-gateway local read-only health operation."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(1.0)
        conn.connect(path)
        message = {"agent_id": agent_id, "request": {"operation": "health"}}
        conn.sendall(json.dumps(message).encode() + b"\n")
        with conn.makefile("rb") as stream:
            raw = stream.readline(4097)
    if not raw or len(raw) > 4096:
        raise ValueError("Invalid host health report")
    response = json.loads(raw)
    report = response.get("result") if isinstance(response, dict) else None
    if not isinstance(report, dict) or report.get("status") != "ok":
        return None
    return report


def agents_status(env, catalog, *, preview=False, health=agent_health):
    roster_path = env.get("HOMELAB_COMMANDER_AGENT_LINKS")
    socket_path = env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET")
    if not roster_path or not socket_path:
        return {"status": "not_configured", "items": []}
    try:
        if not Path(socket_path).is_absolute():
            raise ValueError
        with Path(roster_path).open("rb") as stream:
            roster = json.load(stream)
        if (not isinstance(roster, dict)
                or any(not _AGENT_ID.fullmatch(alias) or not isinstance(identity, str)
                       or not _AGENT_ID.fullmatch(identity) for alias, identity in roster.items())):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        return {"status": "unavailable", "items": []}

    def collect(identity):
        try:
            row = health(socket_path, identity)
            if not isinstance(row, dict):
                return None
            version, platform, protocol = row.get("version"), row.get("platform"), row.get("protocol")
            platform = platform.replace("/", "-", 1) if isinstance(platform, str) else None
            if version_key(version) is None or platform not in _PLATFORMS or type(protocol) is not int:
                return None
            return version, platform, protocol
        except (OSError, ValueError, RecursionError):
            return None

    with ThreadPoolExecutor(max_workers=16) as pool:
        ids = sorted(set(roster.values()))
        results = dict(zip(ids, pool.map(collect, ids)))
    items = []
    for alias, identity in sorted(roster.items()):
        report = results[identity]
        if report is None:
            items.append({"agent": alias, "status": "unavailable", "installed": None, "latest": None, "newer": None})
            continue
        version, platform, protocol = report
        selected = choose(catalog, "agent", version, platform=platform, preview=preview)
        items.append({"agent": alias, "status": "reported", "platform": platform, "protocol": protocol,
                      **selected, "compatibility": "not_verified"})
    return {"status": "configured", "items": items}

def configured(env):
    from .release_channels import public_catalog_url
    source = public_catalog_url() or env.get("HOMELAB_COMMANDER_RELEASE_CATALOG_URL")
    if not source:
        return None
    return ReleaseCheck(env.get("HOMELAB_COMMANDER_RELEASE_CATALOG_DB", "/var/lib/commander/releases.db"), source)


def installed_commander(env, package_version):
    """Use the deployed image tag, not a constant from its source checkout."""
    reference = env.get("HOMELAB_COMMANDER_RUNNING_IMAGE")
    if not reference:
        return package_version if version_key(package_version) is not None else None
    if "@" in reference:
        # A digest alone (even with a display tag) cannot prove a release version.
        return None
    _, separator, tag = reference.rsplit("/", 1)[-1].rpartition(":")
    if not separator:
        return None
    version = tag.removesuffix("-https")
    return version if version_key(version) is not None else None


def _publish_available(env, releases, status, preview):
    # Reuse the optional, configured outgoing queue, not another checker.
    from . import __version__, platform_webhooks
    try:
        box = platform_webhooks.from_env(env)
        if box is not None:
            box.observe_commander_release(releases, installed_commander(env, __version__),
                                           status=status, preview=preview)
    except (OSError, sqlite3.Error, ValueError, platform_webhooks.webhook_out.WebhookError):
        import logging
        logging.getLogger(__name__).warning("Outgoing Thelyn release evidence unavailable")


def operations(env):
    catalog = configured(env)
    # Explicit standalone catalog configuration remains supported. A connected
    # gateway already maintains the authenticated, hourly repository snapshot.
    from .agent_overview import overview_action
    from .release_channels import public_catalog_url
    overview = overview_action(env) if catalog is None or public_catalog_url() else None
    if catalog is None and overview is None:
        return None
    from . import __version__

    def gateway_view(*, force=False):
        from .host_client import HostClientError
        try:
            view = (overview.refresh() if force else overview())
            if not isinstance(view, dict) or not isinstance(view.get("items"), list):
                raise ValueError("Invalid gateway release snapshot")
        except (HostClientError, OSError, ValueError):
            return {"status": "unavailable", "last_attempt": None, "last_success": None}, [], []
        # Older gateways have no shared Core catalog. Do not report them as current.
        candidates = view.get("release_candidates")
        if not isinstance(candidates, list) or not all(isinstance(row, dict) for row in candidates):
            return {"status": "unavailable", "last_attempt": None, "last_success": None}, [], []
        state = view.get("release_status", "unavailable")
        if not view.get("release_configured"):
            state = "not_configured"
        elif state != "fresh" and view.get("last_success") is not None:
            state = "stale"
        return {"status": state, "last_attempt": view.get("last_attempt"),
                "last_success": view.get("last_success")}, candidates, view["items"]

    def result(*, agent_version=None, platform=None, force=False):
        if overview is not None:
            snap, releases, roster = gateway_view(force=force)
            preview = True  # candidates already respect the gateway's selected channel
            items = []
            for row in roster:
                installed = row.get("installed")
                reported = row.get("connection") == "connected" and version_key(installed) is not None
                # A roster entry's available version was selected for its actual platform.
                latest = next((release for release in releases if release["component"] == "agent"
                               and release["version"] == row.get("available")), None)
                items.append({"agent": row["agent_id"], "status": "reported" if reported else "unavailable",
                              "installed": installed, "platform": row.get("platform"),
                              "protocol": row.get("protocol"), "latest": latest,
                              "newer": row.get("newer") if reported else None,
                              "compatibility": "not_verified"})
            snap["agents"] = {"status": "configured", "items": items}
        else:
            if force:
                catalog.refresh(force=True)
            snap = catalog.status()
            releases = snap.pop("releases")
            from .release_channels import public_catalog_url, store_from_env
            if public_catalog_url() and catalog.source == public_catalog_url():
                channel = store_from_env(env).get()
                releases = [row for row in releases if bool(row["preview"]) == (channel == "beta")]
                preview = channel == "beta"
            else:
                # The explicitly configured private/development source is not a public channel.
                preview = env.get("HOMELAB_COMMANDER_RELEASE_PREVIEW") == "1"
            snap["agents"] = agents_status(env, releases, preview=preview)
        snap["commander"] = choose(releases, "commander", installed_commander(env, __version__), preview=preview)
        _publish_available(env, releases, snap["status"], preview)
        snap["agent"] = choose(releases, "agent", agent_version, platform=platform, preview=preview)
        if snap["status"] != "fresh":
            for key in ("commander", "agent"):
                snap[key]["newer"] = None
            for agent in snap["agents"]["items"]:
                agent["newer"] = None
        return snap

    def refresh():
        return result(force=True)

    params = {"agent_version": {"type": "string"}, "platform": {"type": "string", "enum": list(_PLATFORMS)}}

    def valid(args):
        return not set(args) - set(params) and (
            "agent_version" not in args or version_key(args["agent_version"]) is not None
        ) and ("platform" not in args or args["platform"] in _PLATFORMS)

    return {"read": (("status", "Read the cached Thelyn and Host Agent release catalog.", result, {}, params, valid),
                     ("refresh", "Check for published versions now. Never installs an update.", refresh, {}, {}, lambda args: not args))}


def seconds_until_next_check(snapshot, now):
    last = snapshot.get("last_attempt")
    if last is None:
        return CHECK_INTERVAL
    elapsed = now - datetime.fromisoformat(last).timestamp()
    return max(1.0, CHECK_INTERVAL - max(0.0, elapsed))


def main():
    catalog = configured(os.environ)
    if catalog is None:
        raise SystemExit("Set HOMELAB_COMMANDER_RELEASE_CATALOG_URL")
    while True:
        try:
            snapshot = catalog.refresh()
            from .release_channels import public_catalog_url, store_from_env
            releases = snapshot["releases"]
            if public_catalog_url() and catalog.source == public_catalog_url():
                channel = store_from_env(os.environ).get()
                releases = [row for row in releases if bool(row["preview"]) == (channel == "beta")]
                preview = channel == "beta"
            else:
                preview = os.environ.get("HOMELAB_COMMANDER_RELEASE_PREVIEW") == "1"
            _publish_available(os.environ, releases, snapshot["status"], preview)
            delay = seconds_until_next_check(snapshot, time.time())
        except sqlite3.Error:
            # A temporary lock or unavailable data directory is not an update result.
            delay = CHECK_INTERVAL
        time.sleep(delay)


if __name__ == "__main__":
    main()
