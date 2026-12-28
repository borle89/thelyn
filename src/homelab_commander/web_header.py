"""Compact version labels based only on the persisted release/agent evidence."""
from .release_check import version_key


def versions(channel, snapshot, installed_version, t, *, commander_route):
    channel = channel if isinstance(channel, dict) else {}
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    installed = channel.get("installed")
    if version_key(installed) is None:
        installed = installed_version if version_key(installed_version) is not None else None
    catalog_versions = channel.get("versions")
    latest = catalog_versions.get(channel.get("channel")) if channel.get("status") == "fresh" and isinstance(catalog_versions, dict) else None
    latest = latest.get("version") if isinstance(latest, dict) else None
    current_key, latest_key = version_key(installed), version_key(latest)
    if latest_key is None:
        latest = None
    state = "unknown"
    if current_key is not None and latest_key is not None:
        state = "update" if latest_key > current_key else "current"
    unknown = t("Unknown", "Unbekannt")
    status_labels = {"unknown": t("Update status unknown", "Update-Status unbekannt"),
                     "update": t("Update available", "Update verfügbar"),
                     "current": t("No newer release", "Keine neuere Version")}
    def row(label, version, status, target, detail=""):
        return (label, version, status, target, status_labels[status] + (": " + detail if detail else ""))
    core_detail = (t("Latest", "Neueste") + " " + latest) if latest else ""
    if channel.get("status") == "not_configured":
        core_detail = t("No public release source", "Keine öffentliche Release-Quelle")
    core = row("MCP", installed or unknown, state, commander_route, core_detail)
    items = snapshot.get("items")
    state, detail = "unknown", ""
    if items == []:
        agent_version = t("None", "Keine")
    elif not isinstance(items, list):
        agent_version = unknown
    else:
        known = sorted({item["installed"] for item in items
                        if isinstance(item, dict) and version_key(item.get("installed")) is not None})
        complete = all(isinstance(item, dict) and item.get("connection") == "connected"
                       and version_key(item.get("installed")) is not None for item in items)
        if not known:
            agent_version = unknown
        elif len(known) > 1:
            agent_version = t("Mixed", "Gemischt")
        elif not complete:
            agent_version = known[0] + " + ?"
        else:
            agent_version = known[0]
        if known:
            detail = t("Installed", "Installiert") + ": " + ", ".join(known)
        fresh = snapshot.get("release_status") == "fresh"
        available = sorted({item["available"] for item in items
                            if isinstance(item, dict) and fresh and item.get("connection") == "connected"
                            and version_key(item.get("available")) is not None})
        if available:
            detail += ("; " if detail else "") + t("Latest", "Neueste") + ": " + ", ".join(available)
        if fresh and any(isinstance(item, dict) and item.get("connection") == "connected"
                         and item.get("newer") is True for item in items):
            state = "update"
        elif fresh and complete and all(item.get("installation") == "complete" and item.get("newer") is False
                                        and version_key(item.get("available")) is not None for item in items):
            state = "current"
    return [core, row("Host-Agent", agent_version, state, "/operator/host-agents", detail)]

