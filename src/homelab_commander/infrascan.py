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
from .infrascan_paging import InventoryPage, collect_pages, _source_key, _source_digest, _global_token, _expand_cursor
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


def snapshot(environ: Mapping[str, str] | None = None, *, refresh_profiles=False, cursors=None, refresh_cursor="", global_cursor=""):
    """Read one inventory page per configured source, with continuation."""
    page = InventoryPage(cursors=cursors, refresh_profiles=refresh_profiles,
                         refresh_cursor=refresh_cursor, global_cursor=global_cursor)
    env = os.environ if environ is None else environ
    _read_configured_sources(env, page, refresh_profiles=refresh_profiles, refresh_cursor=refresh_cursor)
    return page.result()


def _read_configured_sources(env, page, *, refresh_profiles, refresh_cursor):
    """Traverse configured sources in their established order."""
    wanted, after = page.wanted, page.after
    continuing = page.continuing
    if profile_sources_configured(env) and wanted("installation.host", "local"):
        page.append(_installation_host_source(env))
    if env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET") and wanted("host-agent.profiles", "enrolled"):
        page.append(_agent_profile_source(env, refresh=refresh_profiles and (not continuing or bool(refresh_cursor)),
                                            cursor=after("host-agent.profiles", "enrolled"), refresh_cursor=refresh_cursor))
    if env.get(DOCKER_TARGETS_ENV):
        for name, target, aliases in _docker_inventory_targets(read_docker_targets(env)):
            if not wanted("docker", name):
                continue
            with target_context("docker", target):
                source = _source("docker", lambda: Docker().list_containers(), target=name, cursor=after("docker", name))
            if aliases:
                source["aliases"] = aliases
            page.append(source)
    else:
        socket = env.get("HOMELAB_COMMANDER_DOCKER_SOCKET")
        if socket and wanted("docker"):
            page.append(_source("docker", lambda: Docker(socket).list_containers(), cursor=after("docker")))
    if env.get("HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG"):
        for name, target in sorted(proxmox.configured_proxmox_targets(env).items()):
            with target_context("proxmox", target):
                if wanted("proxmox.nodes", name):
                    page.append(_source("proxmox.nodes", lambda: json.loads(proxmox_admin.list_nodes({})), target=name, cursor=after("proxmox.nodes", name)))
                if wanted("proxmox.guests", name):
                    page.append(_source("proxmox.guests", proxmox.cluster_guest_rows, target=name, cursor=after("proxmox.guests", name)))
    elif env.get("HOMELAB_COMMANDER_PROXMOX_CONFIG"):
        if wanted("proxmox.nodes"):
            page.append(_source("proxmox.nodes", lambda: json.loads(proxmox_admin.list_nodes({})), cursor=after("proxmox.nodes")))
        if wanted("proxmox.guests"):
            page.append(_source("proxmox.guests", proxmox.cluster_guest_rows, cursor=after("proxmox.guests")))

def collect_inventory(read, *, refresh=False):
    """Collect every inventory page for Web and History without silent loss."""
    from . import web_progress
    callback = web_progress.current_callback()
    def read_page(request, *, initial=False):
        if callback is None:
            return read(request)
        forwarded = False
        def progress(event):
            nonlocal forwarded
            # Only the bounded retained prefix of the initial page can be shown
            # before its response. Other page-local counts are not aggregates.
            if "counts" not in event:
                callback(event)
            elif initial and not forwarded and event.get("retained_prefix") is True:
                forwarded = True
                callback({k: v for k, v in event.items() if k != "retained_prefix"})
        with web_progress.observe(progress):
            return read(request)
    def publish(sources, *, pending=False):
        totals, incomplete = web_progress.counts(sources)
        web_progress.emit(counts=totals, incomplete=incomplete or pending)
    result = read_page({"operation": "infrascan.snapshot", "parameters": {"refresh_profiles": True} if refresh else {}},
                       initial=True)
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

    return collect_pages(result, read_page, publish, refresh_summary)
