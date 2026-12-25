"""Queue Triage completion notifications from retained result summaries only."""
from datetime import datetime
from uuid import UUID

STATE_ENV = "HOMELAB_COMMANDER_TRIAGE_STATE"
SOURCE = "triage.completed"
_OUTCOMES = {"healthy":"healthy", "failing":"issue_detected", "incomplete":"incomplete"}


def summary_event(row):
    result_id = row["result_id"]
    if str(UUID(result_id)) != result_id:
        raise ValueError("Invalid diagnosis result identity")
    completed = datetime.fromisoformat(row["completed_at"].replace("Z", "+00:00"))
    if completed.tzinfo is None:
        raise ValueError("Invalid diagnosis result timestamp")
    data = {"diagnosis_ref": result_id, "target": row["target"], "component": row["service"],
            "outcome": _OUTCOMES[row["result_status"]], "ui_path": "/operator/triage?result_id=" + result_id}
    # A probe outcome is evidence, not a decision that intervention is needed.
    # No action_required field is emitted unless a source actually supplies a
    # boolean operator/action decision (the current CE manual source does not).
    action = row.get("action_required")
    if type(action) is bool:
        data["action_required"] = action
    return completed.timestamp(), result_id, data


def collect(box, read):
    """Use only the read-only result summary operation, never diagnosis itself.

    No historical replay before first activation. Once activated, persisted
    activation time and durable outbox dedup keys survive worker restart.
    Re-scan from the newest page; offsets may shift on concurrent insert, but
    overlapping results are deduplicated and subsequent scans catch new rows.
    """
    with box._transaction() as con:
        marker = con.execute("SELECT value FROM outgoing_meta WHERE name='triage_source_activated'").fetchone()
        if marker is None:
            activated = box.clock()
            con.execute("INSERT INTO outgoing_meta VALUES ('triage_source_activated',?)", (str(activated),))
        else:
            activated = float(marker["value"])
    offset = 0
    while True:
        page = read({"operation":"diagnosis.history", "parameters":{"limit":100, "offset":offset}})
        rows = page["results"]
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("Invalid diagnosis summary page")
        projected = [summary_event(row) for row in rows]
        for occurred, result_id, data in projected:
            if occurred >= activated:
                box.publish(SOURCE, data, dedup_key=result_id, occurred=occurred)
        next_offset = page["next_offset"]
        if next_offset is None:
            return
        if type(next_offset) is not int or next_offset <= offset or not rows:
            raise ValueError("Invalid diagnosis summary offset")
        if projected[-1][0] < activated:
            return
        offset = next_offset
