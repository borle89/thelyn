"""Emit pause events from policy state evidence, never from an authorization request."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from . import platform_events

ENV = "HOMELAB_COMMANDER_POLICY_PAUSE_DB"
_MARKER = "policy_pause_source"


def collect(box, path):
    source = Path(path)
    if not source.is_absolute():
        raise ValueError("Policy pause source path must be absolute")
    info = source.stat()
    identity = [info.st_dev, info.st_ino]
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        with box._transaction() as out:
            high = db.execute("SELECT coalesce(max(seq),0) FROM policy_pause_evidence").fetchone()[0]
            marker = out.execute("SELECT value FROM outgoing_meta WHERE name=?", (_MARKER,)).fetchone()
            prior = json.loads(marker["value"]) if marker else None
            if prior is None or prior["identity"] != identity or high < prior["after"]:
                out.execute("INSERT OR REPLACE INTO outgoing_meta VALUES (?,?)",
                            (_MARKER, json.dumps({"identity": identity, "after": high})))
                return "seeded" if prior is None else "reseeded"
        while True:
            with box._transaction() as out:
                cursor = json.loads(out.execute("SELECT value FROM outgoing_meta WHERE name=?",
                                                (_MARKER,)).fetchone()["value"])
                if cursor["identity"] != identity:
                    return "reseeded"
                rows = db.execute("SELECT seq,pause_id,started,deadline,ended FROM policy_pause_evidence "
                                  "WHERE seq>? ORDER BY seq LIMIT 100", (cursor["after"],)).fetchall()
                if not rows:
                    return "collected"
                now = int(box.clock())
                config = box.config()
                for row in rows:
                    pid, started, deadline, ended = (row["pause_id"], row["started"],
                                                      row["deadline"], row["ended"])
                    box._enqueue(out, "approval.pause_started",
                                 {"pause_id": pid, "ends_at": platform_events.iso_timestamp(deadline)},
                                 config, dedup_key=pid, occurred=started)
                    if ended is None:
                        if now < deadline:
                            # A later stop or natural expiry is still outstanding. Preserve cursor
                            # and use the durable event dedup on the next scan.
                            break
                        ended = deadline
                    box._enqueue(out, "approval.pause_ended",
                                 {"pause_id": pid, "ended_at": platform_events.iso_timestamp(ended)},
                                 config, dedup_key=pid, occurred=ended)
                    cursor["after"] = row["seq"]
                out.execute("INSERT OR REPLACE INTO outgoing_meta VALUES (?,?)",
                            (_MARKER, json.dumps(cursor)))
                if cursor["after"] != rows[-1]["seq"] or len(rows) < 100:
                    return "collected"
