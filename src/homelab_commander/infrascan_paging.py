"""Inventory page selection and response assembly shared across configured data sources."""
import hashlib
import json
import re
from urllib.parse import quote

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




class InventoryPage:
    def __init__(self, *, cursors, refresh_profiles, refresh_cursor, global_cursor):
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
        self.cursors = cursors
        self.global_position = global_position
        self.compact = compact
        self.single = single
        self.continuing = bool(cursors) or bool(global_position)
        self.source_keys = []
        self.global_needed = False
        self.sources = []

    def wanted(self, source, target=None):
        key = _source_key(source, target)
        self.source_keys.append(key)
        if self.global_position:
            return (_source_digest(key) if self.compact else key) == self.global_position[0]
        return not self.global_needed and (not self.continuing or key in self.cursors)

    def after(self, source, target=None):
        if self.global_position:
            return _expand_cursor(source, target, self.global_position[1]) if self.compact else self.global_position[1]
        return self.cursors.get(_source_key(source, target), "")

    def append(self, source):
        from .web_progress import inventory
        self.sources.append(source)
        retained_prefix = False
        if not self.global_position:
            pending = {_source_key(s["source"], s.get("target")): s["next_cursor"]
                       for s in self.sources if "next_cursor" in s}
            self.global_needed = (len(json.dumps(self.sources).encode()) > 2_900_000 or
                                  len(json.dumps(pending).encode()) > 6000)
            # If the aggregate falls back to global pagination, only the first
            # source is guaranteed to remain in the returned response. A large
            # first source could itself be byte-split; a pending profile refresh
            # can replace its page. Only a complete, bounded first source is safe.
            retained_prefix = (not self.continuing and len(self.sources) == 1
                               and not self.global_needed and source["status"] == "complete"
                               and not source.get("refresh", {}).get("next_cursor"))
        inventory(self.sources, retained_prefix=retained_prefix)

    def result(self):
        sources = self.sources
        cursors, global_position = self.cursors, self.global_position
        global_needed, source_keys, single = self.global_needed, self.source_keys, self.single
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



def collect_pages(result, read_page, publish, refresh_summary):
    """Merge continuation pages, preserving incomplete or changed evidence."""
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
