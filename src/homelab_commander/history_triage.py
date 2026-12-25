"""Read-only projection of completed Triage result summaries into History."""
from uuid import UUID

from . import history

STATE_ENV = "HOMELAB_COMMANDER_TRIAGE_STATE"


def project(row):
    result_id = row["result_id"]
    if str(UUID(result_id)) != result_id:
        raise ValueError("Invalid diagnosis result identity")
    outcome = row["result_status"]
    if outcome not in ("healthy", "failing", "incomplete"):
        raise ValueError("Invalid diagnosis outcome")
    item = history.record(row["completed_at"], "diagnosis", "diagnosis",
                          row.get("target"), row.get("actor"), row.get("service"), outcome)
    if item is None:
        raise ValueError("Invalid diagnosis completion time")
    item["_key"] = result_id
    item["_detail"] = {"result_id": result_id, "system": history.label(row.get("system"))}
    return item


def collect(store, since, stop, read):
    """Use only the existing stored-result query. Never run diagnostic probes."""
    source = "diagnosis"
    offset = 0
    inserted = 0
    state = "available"
    try:
        # Start at the newest page each cycle. Offsets can shift during a
        # concurrent insert, so no durable offset watermark is asserted.
        # Stable result IDs deduplicate overlap and the next cycle re-scans
        # newly inserted results. Stop once past the History retention horizon.
        while not stop.is_set():
            page = read({"operation": "diagnosis.history", "parameters": {"limit": 100, "offset": offset}})
            rows = page["results"]
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError("Invalid diagnosis summary page")
            projected = [project(row) for row in rows]
            inserted += store.save_events([r for r in projected if history.stamp(r["time"]) >= since])
            next_offset = page["next_offset"]
            if next_offset is None:
                break
            if type(next_offset) is not int or next_offset <= offset or not rows:
                raise ValueError("Invalid diagnosis summary offset")
            if history.stamp(projected[-1]["time"]) < since:
                break
            offset = next_offset
        if stop.is_set():
            state = "paused"
        store.set_progress(source, None, state, success=not stop.is_set())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        state = "incomplete or unavailable"
        store.set_progress(source, None, state)
    return inserted, state
