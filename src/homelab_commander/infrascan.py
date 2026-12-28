"""Passive inventory of explicitly configured Thelyn infrastructure."""
from __future__ import annotations

import json
import hashlib
import os
import re
from collections.abc import Callable, Mapping
from urllib.parse import quote

from . import proxmox, proxmox_admin
from .docker import DOCKER_TARGETS_ENV, Docker, DockerError, FULL_ID, read_docker_targets
from .targets import target_context
from .installation_inventory import INSTALL_HOST_PROFILE_ENV, read as read_installation_host

MAX_PER_SOURCE = 256
_LABEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
_STATE = {
    "docker": frozenset({"created", "running", "paused", "restarting", "removing", "exited", "dead"}),
    "proxmox.nodes": frozenset({"online", "offline", "unknown", "running", "stopped", "paused", "suspended"}),
    "proxmox.guests": frozenset({"online", "offline", "unknown", "running", "stopped", "paused", "suspended"}),
}
_ERRORS = (DockerError, proxmox.ProxmoxError, proxmox_admin.ProxmoxAdminError,
           OSError, ValueError, RecursionError)


def _label(value):
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else None


def _row(source, record, target_name=None):
    if not isinstance(record, dict):
        return None
    provider, target = ("docker", "local") if source == "docker" else ("proxmox", "configured")
    if target_name is not None:
        target = quote(target_name, safe="")
    if source == "docker":
        native_id = record.get("id")
        if not isinstance(native_id, str) or not FULL_ID.fullmatch(native_id):
            return None
        kind = "container"
        names = record.get("names")
        name = min(filter(None, map(_label, names)), default=None) if isinstance(names, list) else None
        node = None
    elif source == "proxmox.nodes":
        native_id = name = _label(record.get("node"))
        if native_id is None:
            return None
        kind, node = "node", None
    else:
        vmid = record.get("vmid")
        if type(vmid) is not int or not 1 <= vmid <= 999999999:
            return None
        kind = {"qemu": "vm", "lxc": "container"}.get(record["type"])
        native_id, node, name = str(vmid), _label(record.get("node")), _label(record.get("name"))
        if node is None:
            return None
    state = record.get("state" if source == "docker" else "status")
    row = {"id": f"{provider}/{target}/{kind}/{native_id}", "kind": kind, "native_id": native_id}
    if name:
        row["name"] = name
    if node:
        row["node"] = node
    if isinstance(state, str) and state in _STATE[source]:
        row["state"] = state
    return row


def _source(source: str, reader: Callable, *, target: str | None = None, cursor=""):
    source_identity = {"source": source, **({"target": target} if target is not None else {})}
    try:
        records = reader()
        if not isinstance(records, list):
            raise ValueError
    except _ERRORS:
        return {**source_identity, "status": "unavailable", "truncated": False, "items": []}
    by_id, duplicates, partial = {}, set(), False
    for record in records:
        if source == "proxmox.guests" and isinstance(record, dict) and record.get("type") not in ("qemu", "lxc"):
            if not isinstance(record.get("type"), str):
                partial = True
            continue
        row = _row(source, record, target)
        if row is None:
            partial = True
            continue
        key = row["id"]
        if key in by_id:
            duplicates.add(key)
            partial = True
        by_id[key] = row
    all_ids = sorted(by_id.keys() - duplicates)
    ids = [key for key in all_ids if key > cursor]
    revision = hashlib.sha256(json.dumps([by_id[key] for key in all_ids], sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()
    truncated = len(ids) > MAX_PER_SOURCE
    page = ids[:MAX_PER_SOURCE]
    return {**source_identity, "status": "partial" if partial or truncated else "complete",
            "truncated": truncated, "items": [by_id[key] for key in page],
            **({"next_cursor": page[-1], "evidence_partial": partial} if truncated else {}),
            **({"page_revision": revision} if truncated or cursor else {})}


def _docker_inventory_targets(targets):
    """Group only identically configured connections, not matching inventory rows."""
    groups = {}
    compose_fields = {"compose_project", "compose_rendered", "compose_file"}
    for name, target in sorted(targets.items()):
        identity = tuple(sorted((key, value) for key, value in target.items()
                                if key not in compose_fields))
        groups.setdefault(identity, []).append((name, target))
    canonical = []
    for members in groups.values():
        name, target = min(members, key=lambda item: (bool(compose_fields & item[1].keys()), item[0]))
        canonical.append((name, target, [alias for alias, _ in members if alias != name]))
    return sorted(canonical)


def _installation_host_source(env):
    source = {"source": "installation.host", "target": "local"}
    observed = read_installation_host(env.get(INSTALL_HOST_PROFILE_ENV))
    if observed is None:
        return {**source, "status": "unavailable", "reason": "installation_host_evidence_unavailable",
                "truncated": False, "items": []}
    profile, state = observed
    evidence = {key: profile[key] for key in ("operating_system", "platform", "logical_cpus",
                                             "memory_bytes", "root_total_bytes", "runtimes", "package_managers")}
    row = {"id": "installation/local/host", "native_id": "local", "kind": "host",
           "name": profile["hostname"], "state": state, "scope": profile["scope"],
           "observed_at": profile["observed_at"], "evidence": evidence}
    return {**source, "status": "complete" if state == "observed" else "partial",
            "truncated": False, "items": [row]}


def _agent_profile_source(env, *, refresh=False, cursor="", refresh_cursor=""):
    from .host_client import _gateway_call, _gateway_pages, HostClientError

    source = {"source": "host-agent.profiles", "target": "enrolled"}
    try:
        if refresh and refresh_cursor:
            refresh_result = _gateway_call("overview", {"operation": "agent_profiles_refresh_batch", "cursor": refresh_cursor}, environ=env)
            if not isinstance(refresh_result, dict):
                raise ValueError("Invalid refresh result")
            return {**source, "status": "partial", "truncated": False, "items": [], "refresh": refresh_result}
        request = {"operation": "agent_profiles_refresh" if refresh else "agent_profiles"}
        if cursor:
            request["cursor"] = cursor
        data = _gateway_call("overview", request, environ=env)
        refresh_result = data.get("refresh")
        if refresh and not isinstance(refresh_result, dict):
            refresh_result = {"status": "incomplete", "attempted": 0, "updated": 0, "unconfirmed": 0}
        elif (refresh and refresh_result.get("status") == "completed"
              and refresh_result.get("additional", 0) and not refresh_result.get("next_cursor")):
            refresh_result = {**refresh_result, "status": "incomplete"}
        rows = data["items"]
        if not isinstance(rows, list) or type(data.get("truncated")) is not bool:
            raise ValueError
        items = []
        partial = False
        for row in rows:
            if not isinstance(row, dict):
                partial = True
                continue
            identity = _label(row.get("agent_id"))
            state = row.get("profile_status")
            if identity is None or state not in {"observed", "stale", "unknown"}:
                partial = True
                continue
            partial = partial or state != "observed"
            evidence = {key: row[key] for key in ("operating_system", "platform", "logical_cpus",
                                                  "memory_bytes", "root_total_bytes", "runtimes", "package_managers")
                        if key in row}
            items.append({"id": f"host-agent/{identity}/host", "native_id": identity, "kind": "host",
                          "name": identity, "state": state, "scope": "enrolled-agent",
                          "observed_at": row.get("observed_at"), "evidence": evidence})
        items = sorted(items, key=lambda item: item["id"])
        truncated = data["truncated"]
        next_cursor = data.get("next_cursor")
        if truncated and (not isinstance(next_cursor, str) or next_cursor <= cursor):
            raise ValueError("Invalid profile continuation")
        refresh_incomplete = refresh and refresh_result.get("status") != "completed"
        return {**source, "status": "partial" if partial or truncated or refresh_incomplete else "complete",
                "refresh_supported": True, "truncated": truncated, "items": items,
                **({"next_cursor": next_cursor, "evidence_partial": partial or refresh_incomplete} if truncated else {}),
                **({"page_revision": data["page_revision"]} if "page_revision" in data else {}),
                **({"refresh": refresh_result} if refresh and isinstance(refresh_result, dict) else {})}
    except (HostClientError, OSError, TypeError, ValueError, KeyError, AttributeError):
        return {**source, "status": "unavailable", "truncated": False, "items": [],
                **({"refresh": {"status": "incomplete", "attempted": 0, "updated": 0,
                                  "unconfirmed": 0, **({"next_cursor": refresh_cursor} if refresh_cursor else {})}}
                   if refresh else {})}


def profile_sources_configured(env):
    return bool(env.get(INSTALL_HOST_PROFILE_ENV) or env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"))


def _source_key(source, target=None):
    return source + "|" + (target or "")


def _source_digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _global_token(key, cursor, *, single=False):
    # Source names can be very long, and inventory IDs include the same
    # name again. Keep the token bounded by encoding only the identity
    # digest and the source-local (kind, native ID) suffix.
    if cursor and key != "host-agent.profiles|enrolled" and cursor.count("/") >= 2:
        cursor = cursor.rsplit("/", 2)[-2] + "/" + cursor.rsplit("/", 1)[-1]
    return json.dumps(["v2", _source_digest(key), cursor, single], separators=(",", ":"))


def _expand_cursor(source, target, suffix):
    if not suffix or source == "host-agent.profiles" or "/" not in suffix:
        return suffix
    provider, default = ("docker", "local") if source == "docker" else ("proxmox", "configured")
    identity = quote(target, safe="") if target is not None else default
    return f"{provider}/{identity}/{suffix}"


def snapshot(environ: Mapping[str, str] | None = None, *, refresh_profiles=False, cursors=None, refresh_cursor="", global_cursor=""):
    """Read one inventory page per configured source, with continuation."""
    cursors = {} if cursors is None else cursors
    if not isinstance(cursors, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in cursors.items()):
        raise ValueError("Invalid inventory cursor")
    if not isinstance(refresh_cursor, str) or refresh_cursor and not refresh_profiles:
        raise ValueError("Invalid profile refresh cursor")
    global_position = None
    compact = False
    single = False
    if global_cursor:
        try:
            global_position = json.loads(global_cursor)
            if (isinstance(global_position, list) and len(global_position) == 4
                    and global_position[0] == "v2" and isinstance(global_position[1], str)
                    and re.fullmatch(r"[a-f0-9]{64}", global_position[1])
                    and isinstance(global_position[2], str) and type(global_position[3]) is bool):
                compact, single = True, global_position[3]
                global_position = global_position[1:3]
            elif (not isinstance(global_position, list) or len(global_position) != 2
                  or not all(isinstance(value, str) for value in global_position)):
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("Invalid global inventory cursor") from None
    if global_position and cursors:
        raise ValueError("Conflicting inventory cursors")
    continuing = bool(cursors) or bool(global_position)
    source_keys = []
    global_needed = False
    def wanted(source, target=None):
        key = _source_key(source, target)
        source_keys.append(key)
        if global_position:
            return (_source_digest(key) if compact else key) == global_position[0]
        return not global_needed and (not continuing or key in cursors)
    def after(source, target=None):
        if global_position:
            return _expand_cursor(source, target, global_position[1]) if compact else global_position[1]
        return cursors.get(_source_key(source, target), "")
    env = os.environ if environ is None else environ
    from .web_progress import inventory
    class Sources(list):
        def append(self, source):
            nonlocal global_needed
            super().append(source)
            inventory(self)
            if not global_position:
                pending = {_source_key(s["source"], s.get("target")): s["next_cursor"]
                           for s in self if "next_cursor" in s}
                global_needed = (len(json.dumps(self).encode()) > 2_900_000 or
                                 len(json.dumps(pending).encode()) > 6000)
    sources = Sources()
    if profile_sources_configured(env) and wanted("installation.host", "local"):
        sources.append(_installation_host_source(env))
    if env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET") and wanted("host-agent.profiles", "enrolled"):
        sources.append(_agent_profile_source(env, refresh=refresh_profiles and (not continuing or bool(refresh_cursor)),
                                            cursor=after("host-agent.profiles", "enrolled"), refresh_cursor=refresh_cursor))
    if env.get(DOCKER_TARGETS_ENV):
        for name, target, aliases in _docker_inventory_targets(read_docker_targets(env)):
            if not wanted("docker", name):
                continue
            with target_context("docker", target):
                source = _source("docker", lambda: Docker().list_containers(), target=name, cursor=after("docker", name))
            if aliases:
                source["aliases"] = aliases
            sources.append(source)
    else:
        socket = env.get("HOMELAB_COMMANDER_DOCKER_SOCKET")
        if socket and wanted("docker"):
            sources.append(_source("docker", lambda: Docker(socket).list_containers(), cursor=after("docker")))
    if env.get("HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG"):
        for name, target in sorted(proxmox.configured_proxmox_targets(env).items()):
            with target_context("proxmox", target):
                if wanted("proxmox.nodes", name):
                    sources.append(_source("proxmox.nodes", lambda: json.loads(proxmox_admin.list_nodes({})), target=name, cursor=after("proxmox.nodes", name)))
                if wanted("proxmox.guests", name):
                    sources.append(_source("proxmox.guests", proxmox.cluster_guest_rows, target=name, cursor=after("proxmox.guests", name)))
    elif env.get("HOMELAB_COMMANDER_PROXMOX_CONFIG"):
        if wanted("proxmox.nodes"):
            sources.append(_source("proxmox.nodes", lambda: json.loads(proxmox_admin.list_nodes({})), cursor=after("proxmox.nodes")))
        if wanted("proxmox.guests"):
            sources.append(_source("proxmox.guests", proxmox.cluster_guest_rows, cursor=after("proxmox.guests")))
    next_cursor = {_source_key(s["source"], s.get("target")): s["next_cursor"]
                   for s in sources if "next_cursor" in s}
    next_refresh = next((s.get("refresh", {}).get("next_cursor") for s in sources
                         if s.get("refresh", {}).get("next_cursor")), None)
    result = {"version": 1, "sources": sources, **({"next_cursor": next_cursor} if next_cursor else {}),
              **({"next_refresh_cursor": next_refresh} if next_refresh else {})}
    # Large fleets use a single source and row position rather than a map of
    # every pending source. Small existing responses keep their original shape.
    if global_position or global_needed or len(json.dumps(result).encode()) > 3_000_000 or len(json.dumps(next_cursor).encode()) > 6000:
        if global_position and not sources:
            raise ValueError("Inventory source continuation unavailable")
        # A map continuation can return a prefix of its sources and retain
        # the unvisited map positions. Keep the pages already collected
        # within the byte budget rather than querying them again later.
        if cursors and len(sources) > 1:
            for size in range(len(sources), 0, -1):
                prefix = list(sources[:size])
                remaining = dict(cursors)
                for page in prefix:
                    key = _source_key(page["source"], page.get("target"))
                    remaining.pop(key, None)
                    if page.get("next_cursor"):
                        remaining[key] = page["next_cursor"]
                if (len(json.dumps(prefix).encode()) <= 2_900_000
                        and len(json.dumps(remaining).encode()) <= 6000):
                    return {"version": 1, "sources": prefix,
                            **({"next_cursor": remaining} if remaining else {}),
                            **({"next_refresh_cursor": next_refresh} if next_refresh else {})}
        if sources:
            selected = {**sources[0]}
            key = _source_key(selected["source"], selected.get("target"))
            # A single large source is also split by bytes, not just row count.
            if len(json.dumps(selected).encode()) > 2_900_000:
                all_items = selected["items"]
                revision = selected.get("page_revision") or hashlib.sha256(
                    json.dumps(all_items, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                lo, hi = 0, len(all_items)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if len(json.dumps({**selected, "items": all_items[:mid]}).encode()) <= 2_900_000:
                        lo = mid
                    else:
                        hi = mid - 1
                if lo == 0:
                    raise ValueError("Individual inventory record exceeds response size")
                selected["items"] = all_items[:lo]
                selected["status"] = "partial"
                selected["truncated"] = True
                selected["evidence_partial"] = sources[0].get("evidence_partial", sources[0]["status"] == "partial" and not sources[0]["truncated"])
                selected["page_revision"] = revision
                last = selected["items"][-1]
                selected["next_cursor"] = last["native_id"] if key == "host-agent.profiles|enrolled" else last["id"]
            # A continuation map already represents the exact outstanding
            # sources and their prior row positions. When this response grows
            # too large, resume only the selected source globally and retain
            # all untouched map entries. Never restart peers at their beginning.
            pending_map = ({k: v for k, v in cursors.items() if k != key}
                           if cursors else {})
            scoped = single or bool(cursors)
            if selected.get("next_cursor"):
                token = _global_token(key, selected["next_cursor"], single=scoped)
            elif scoped:
                token = None
            else:
                index = source_keys.index(key) + 1
                token = _global_token(source_keys[index], "") if index < len(source_keys) else None
            refresh_report = next((s.get("refresh") for s in sources if isinstance(s.get("refresh"), dict)), None)
            result = {"version": 1, "sources": [selected],
                      **({"profile_refresh": refresh_report} if refresh_report is not None else {}),
                      **({"next_global_cursor": token} if token else {}),
                      **({"next_cursor": pending_map} if pending_map else {}),
                      **({"next_refresh_cursor": next_refresh} if next_refresh else {})}
    return result


def collect_inventory(read, *, refresh=False):
    """Collect every inventory page for Web and History without silent loss."""
    from . import web_progress
    callback = web_progress.current_callback()
    def read_page(request):
        if callback is None:
            return read(request)
        # Page-local counts cannot be combined without the actual identities.
        with web_progress.observe(lambda event: callback(event) if "counts" not in event else None):
            return read(request)
    def publish(sources, *, pending=False):
        totals, incomplete = web_progress.counts(sources)
        web_progress.emit(counts=totals, incomplete=incomplete or pending)
    result = read_page({"operation": "infrascan.snapshot", "parameters": {"refresh_profiles": True} if refresh else {}})
    refresh_summary = result.get("profile_refresh") or next(
        (source.get("refresh") for source in result["sources"]
         if source["source"] == "host-agent.profiles" and isinstance(source.get("refresh"), dict)), None)
    publish(result["sources"], pending=bool(result.get("next_cursor") or result.get("next_global_cursor") or result.get("next_refresh_cursor")))
    # Refresh any remaining batches as separate calls, so a large fleet
    # never depends on a single socket request lasting the whole scan.
    if refresh and result.get("next_refresh_cursor"):
        total = {"attempted": 0, "updated": 0, "unconfirmed": 0}
        def add_refresh(report):
            state = next((s.get("refresh", {}) for s in report["sources"] if s["source"] == "host-agent.profiles"), report.get("profile_refresh", {}))
            for key in total:
                total[key] += state.get(key, 0)
            return state
        state = add_refresh(result)
        previous = ""
        cursor = result.get("next_refresh_cursor")
        while cursor:
            if not isinstance(cursor, str) or not cursor > previous:
                raise ValueError("Invalid profile refresh continuation")
            previous = cursor
            batch = read_page({"operation": "infrascan.snapshot", "parameters": {
                "refresh_profiles": True, "refresh_cursor": cursor, "cursors": {"host-agent.profiles|enrolled": ""}}})
            batch_state = add_refresh(batch)
            if (batch_state.get("status") != "completed"
                    or (batch_state.get("additional", 0) and not batch.get("next_refresh_cursor"))):
                state = {**state, "status": "incomplete", "next_cursor": cursor,
                         "additional": state.get("additional", 0)}
                break
            state = batch_state
            cursor = batch.get("next_refresh_cursor")
        result = read_page({"operation": "infrascan.snapshot", "parameters": {}})
        refresh_summary = {**state, **total}
        for source in result["sources"]:
            if source["source"] == "host-agent.profiles":
                source["refresh"] = {**state, **total}
                if state.get("status") != "completed":
                    source["status"] = "partial"
                    source["evidence_partial"] = True
    if not result.get("next_cursor") and not result.get("next_global_cursor"):
        return result

    combined = {}
    seen_global = set()

    def add_page(page, expected=None):
        received = set()
        for source in page["sources"]:
            key = _source_key(source["source"], source.get("target"))
            if key in received or (expected is not None and key not in expected):
                raise ValueError("Invalid inventory source continuation")
            received.add(key)
            if key not in combined:
                combined[key] = {**source, "items": list(source["items"])}
                continue
            old = combined[key]
            if source["status"] == "unavailable":
                old.update(status="partial", truncated=True, evidence_partial=True)
                old.pop("next_cursor", None)
                continue
            old["items"].extend(source["items"])
            partial = (old.get("evidence_partial", False) or source.get("evidence_partial", False)
                       or (old["status"] == "partial" and not old.get("truncated", False))
                       or (old.get("page_revision") is not None and source.get("page_revision") is not None
                           and old["page_revision"] != source["page_revision"]))
            old.update(truncated=source["truncated"], evidence_partial=partial,
                       status="partial" if partial or source["status"] == "partial" else "complete")
            old.pop("next_cursor", None)
            if "next_cursor" in source:
                old["next_cursor"] = source["next_cursor"]
        return received

    add_page(result)
    cursor = result.get("next_cursor", {})
    global_next = result.get("next_global_cursor")
    while cursor or global_next:
        if global_next:
            if not isinstance(global_next, str) or global_next in seen_global:
                raise ValueError("Invalid global inventory continuation")
            seen_global.add(global_next)
            page = read_page({"operation": "infrascan.snapshot", "parameters": {"global_cursor": global_next}})
            add_page(page)
            if page.get("next_cursor"):
                raise ValueError("Unexpected map on global inventory continuation")
            global_next = page.get("next_global_cursor")
        else:
            page = read_page({"operation": "infrascan.snapshot", "parameters": {"cursors": cursor}})
            following = page.get("next_cursor", {})
            received = add_page(page, expected=cursor)
            if (any(key not in cursor or value < cursor[key] or
                    (key in received and value == cursor[key])
                    for key, value in following.items())
                    or (following == cursor and not page.get("next_global_cursor"))):
                raise ValueError("Invalid inventory continuation")
            for key in set(cursor) - received - set(following):
                combined[key].update(status="partial", truncated=True, evidence_partial=True)
            cursor = following
            global_next = page.get("next_global_cursor")
        publish(list(combined.values()), pending=bool(cursor or global_next))

    if isinstance(refresh_summary, dict):
        for source in combined.values():
            if source["source"] == "host-agent.profiles":
                source["refresh"] = refresh_summary
                if refresh_summary.get("status") != "completed":
                    source["status"] = "partial"
    for source in combined.values():
        source.pop("next_cursor", None)
        source.pop("page_revision", None)
        source.pop("evidence_partial", None)
    return {**{k: v for k, v in result.items() if k not in {"next_cursor", "next_global_cursor"}},
            "sources": list(combined.values())}
