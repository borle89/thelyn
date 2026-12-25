"""Read-only projection of actual semantic approval decisions.

Admission/request-side audit evidence remains in the audit source. The
semantic ledger adds actual decision/expiry events which cannot be inferred
from an admission audit. No request arguments, actor claims, or execution
status are copied from the queue.
"""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from . import history


def collect(store, path, since, stop):
    source = "policy-approvals"
    inserted = 0
    try:
        # No raw queue request or argument rows are read, and the ledger is
        # opened read-only. Requests are already represented by admission
        # audit records; do not generate a second requested event.
        with closing(sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            cursor = db.execute("""SELECT request_id,kind,occurred,action FROM semantic_transitions
                WHERE kind IN ('granted','denied','expired') AND occurred>=? ORDER BY seq""",
                (since.timestamp(),))
            while not stop.is_set():
                batch = cursor.fetchmany(100)
                if not batch:
                    break
                events = []
                for item in batch:
                    moment = datetime.fromtimestamp(item["occurred"], timezone.utc).isoformat()
                    event = history.record(moment, source, "approval", None, None,
                                           item["action"] or "Approval decision", item["kind"])
                    if event is not None:
                        event["_key"] = history.identity(source, item["request_id"], item["kind"])
                        events.append(event)
                inserted += store.save_events(events)
        state = "paused" if stop.is_set() else "available"
        store.set_progress(source, None, state, success=not stop.is_set())
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        state = "incomplete or unavailable"
        store.set_progress(source, None, state)
    return inserted, state
