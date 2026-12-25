"""Read the redacted transition ledger of the existing semantic approval queue."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from . import platform_events

ENV = "HOMELAB_COMMANDER_APPROVAL_TRANSITION_DB"
_MARKER = "semantic_approval_source"
_KINDS = frozenset({"requested", "granted", "denied", "expired"})
_ID = re.compile(r"[a-f0-9]{32}")


def _event(row):
    request_id, kind = row["request_id"], row["kind"]
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id) or kind not in _KINDS:
        raise ValueError("Invalid approval transition identity")
    occurred, expires = row["occurred"], row["expires"]
    if type(occurred) is not int or type(expires) is not int:
        raise ValueError("Invalid approval transition time")
    data = {"request_id": request_id, "expires_at": platform_events.iso_timestamp(expires)}
    if isinstance(row["action"], str) and row["action"]:
        data["action"] = row["action"]
    if kind == "requested":
        data["ui_path"] = "/operator/approvals#approval-" + request_id
    return "approval." + kind, data, request_id, occurred


def collect(box, path):
    """Only read proven transition rows. Do not query or mutate request state.

    A source first activated after old transitions does not replay them.
    Cursor and deliveries commit atomically in the existing outbox. The
    stable request ID + kind dedup also covers overlapping collectors.
    """
    source = Path(path)
    if not source.is_absolute():
        raise ValueError("Approval transition source path must be absolute")
    info = source.stat()
    identity = [info.st_dev, info.st_ino]
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        with box._transaction() as out:
            high = db.execute("SELECT coalesce(max(seq),0) FROM semantic_transitions").fetchone()[0]
            marker = out.execute("SELECT value FROM outgoing_meta WHERE name=?", (_MARKER,)).fetchone()
            prior = json.loads(marker["value"]) if marker else None
            if prior is None or prior["identity"] != identity or high < prior["after"]:
                # An unknown/replaced source has no reliable prior cursor.
                # Establish its current boundary instead of replaying old
                # requests or guessing transitions from mutable queue state.
                checkpoint = {"identity":identity, "after":high}
                out.execute("INSERT OR REPLACE INTO outgoing_meta VALUES (?,?)",
                            (_MARKER, json.dumps(checkpoint)))
                return "seeded" if prior is None else "reseeded"
        while True:
            # One bounded page from durable evidence only. Keep the reader
            # read-only and never open the original private request columns.
            with box._transaction() as out:
                current = json.loads(out.execute("SELECT value FROM outgoing_meta WHERE name=?",
                                                (_MARKER,)).fetchone()["value"])
                if current["identity"] != identity:
                    return "reseeded"
                rows = db.execute("""SELECT seq,request_id,kind,occurred,expires,action
                    FROM semantic_transitions WHERE seq>? AND seq<=? ORDER BY seq LIMIT 100""",
                    (current["after"],high)).fetchall()
                if not rows:
                    return "available"
                config = box.config()
                for row in rows:
                    kind, data, key, occurred = _event(row)
                    box._enqueue(out, kind, data, config, dedup_key=key, occurred=occurred)
                current["after"] = rows[-1]["seq"]
                out.execute("UPDATE outgoing_meta SET value=? WHERE name=?", (json.dumps(current),_MARKER))
