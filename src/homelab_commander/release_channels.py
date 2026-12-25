"""One persistent public update channel, independent of private candidate sources."""
from contextlib import closing
from pathlib import Path
import sqlite3

# Distribution-owned release identities. Never derive them from an operator URL.
PUBLIC_RELEASE_REPOSITORY = "borle89/thelyn"
PUBLIC_REGISTRY_REPOSITORY = "ghcr.io/borle89/thelyn"
CHANNELS = ("stable", "beta")


def public_catalog_url():
    if PUBLIC_RELEASE_REPOSITORY is None:
        return None
    import re
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", PUBLIC_RELEASE_REPOSITORY):
        raise ValueError("invalid distribution repository identity")
    return "https://api.github.com/repos/" + PUBLIC_RELEASE_REPOSITORY + "/releases"


class ChannelStore:
    def __init__(self, path):
        self.path = Path(path)

    def _open(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.execute("CREATE TABLE IF NOT EXISTS release_channel (singleton INTEGER PRIMARY KEY CHECK(singleton=1), channel TEXT NOT NULL CHECK(channel IN ('stable','beta')))")
        return db

    def get(self):
        if not self.path.exists():
            return "stable"
        with closing(self._open()) as db:
            row = db.execute("SELECT channel FROM release_channel WHERE singleton=1").fetchone()
        return row[0] if row else "stable"

    def save(self, channel):
        if channel not in CHANNELS:
            raise ValueError("invalid release channel")
        with closing(self._open()) as db, db:
            db.execute("INSERT INTO release_channel VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET channel=excluded.channel", (channel,))


def choose_public(catalog, component, installed, *, channel, platform=None):
    if channel not in CHANNELS:
        raise ValueError("invalid release channel")
    from .release_check import choose
    selected = [row for row in catalog if bool(row["preview"]) == (channel == "beta")]
    return choose(selected, component, installed, preview=(channel == "beta"), platform=platform)


def channel_status(channel, catalog=(), *, state="not_configured", installed=None):
    return {"channel": channel, "status": state, "installed": installed,
            "versions": {key: choose_public(catalog, "commander", installed, channel=key)["latest"]
                         if state == "fresh" else None for key in CHANNELS}}


def store_from_env(env):
    # Existing shared state for the standalone release checker; if there is no
    # checker, the normal Core/Web policy state or standalone account state.
    if env.get("HOMELAB_COMMANDER_RELEASE_CATALOG_DB") or env.get("HOMELAB_COMMANDER_RELEASE_CATALOG_URL"):
        return ChannelStore(env.get("HOMELAB_COMMANDER_RELEASE_CATALOG_DB", "/var/lib/commander/releases.db"))
    directory = env.get("HOMELAB_COMMANDER_POLICY_STATE_DIR")
    if directory:
        return ChannelStore(Path(directory) / "release-channel.sqlite3")
    directory = env.get("HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR")
    if directory:
        return ChannelStore(Path(directory) / "policy" / "release-channel.sqlite3")
    if public_catalog_url():
        return ChannelStore("/var/lib/commander/releases.db")
    return None


def actions(env):
    from . import __version__
    from .release_check import configured, installed_commander
    installed = installed_commander(env, __version__)
    if env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"):
        from .host_client import _gateway_call
        def status():
            view = _gateway_call("overview", {"operation": "release_channel_get"}, environ=env)
            return {**view, "installed": installed}
        def save(channel):
            if channel not in CHANNELS:
                raise ValueError("invalid release channel")
            return _gateway_call("overview", {"operation":"release_channel_save", "channel":channel}, environ=env)
        return {"status": status, "save": save}
    store = store_from_env(env)
    if store is None:
        return None
    url = public_catalog_url()
    catalog = configured(env) if url else None
    def status():
        snap = catalog.status() if catalog is not None else {"status":"not_configured", "releases":[]}
        return channel_status(store.get(), snap["releases"], state=snap["status"], installed=installed)
    return {"status": status, "save":store.save}
