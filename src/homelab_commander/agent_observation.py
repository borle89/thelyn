"""Typed operational observations from an authenticated outbound host agent."""

from datetime import datetime
import re

_ID = re.compile(r"[0-9a-f]{32}")
_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,242}\.service")
_STATE = re.compile(r"[a-z][a-z0-9-]{0,31}")
_FIELDS = ("id", "watch_id", "unit", "observed_at", "state")


def valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def valid_unit(value):
    return isinstance(value, str) and _UNIT.fullmatch(value) is not None


def valid_duration(value):
    return type(value) is int and 1 <= value <= 86400


def is_start(request):
    return (isinstance(request, dict) and set(request) == {"operation", "watch_id", "unit", "duration_seconds"}
            and request["operation"] == "observation_start" and valid_id(request["watch_id"])
            and valid_unit(request["unit"]) and valid_duration(request["duration_seconds"]))


def is_list(request):
    return (isinstance(request, dict) and set(request) == {"operation", "watch_id", "limit"}
            and request["operation"] == "observation_events"
            and (request["watch_id"] is None or valid_id(request["watch_id"]))
            and type(request["limit"]) is int and 1 <= request["limit"] <= 100)


class AgentObservations:
    def __init__(self, db):
        self.db = db
        db.executescript(
            "CREATE TABLE IF NOT EXISTS observation_event("
            "seq INTEGER PRIMARY KEY, agent_id TEXT NOT NULL, id TEXT NOT NULL, "
            "watch_id TEXT NOT NULL, unit TEXT NOT NULL, observed_at TEXT NOT NULL, state TEXT NOT NULL, "
            "UNIQUE(agent_id,id));"
            "CREATE TABLE IF NOT EXISTS observation_loss(agent_id TEXT PRIMARY KEY, discarded INTEGER NOT NULL);"
            "CREATE INDEX IF NOT EXISTS observation_agent_seq ON observation_event(agent_id,seq);"
        )

    def accept(self, agent_id, message):
        if (set(message) != {"type", "events", "discarded"} or not isinstance(message["events"], list)
                or not 1 <= len(message["events"]) <= 16 or type(message["discarded"]) is not int
                or not 0 <= message["discarded"] < 2**63):
            raise ValueError("invalid observations")
        rows = []
        ids = []
        for e in message["events"]:
            if (not isinstance(e, dict) or set(e) != set(_FIELDS) or not valid_id(e["id"])
                    or not valid_id(e["watch_id"]) or not valid_unit(e["unit"])
                    or not isinstance(e["state"], str) or not _STATE.fullmatch(e["state"])
                    or not isinstance(e["observed_at"], str) or len(e["observed_at"]) > 35
                    or not e["observed_at"].endswith("Z") or e["id"] in ids):
                raise ValueError("invalid observation event")
            datetime.fromisoformat(e["observed_at"])
            ids.append(e["id"])
            rows.append(tuple(e[k] for k in _FIELDS))
        with self.db:
            for row in rows:
                existing = self.db.execute(
                    "SELECT id,watch_id,unit,observed_at,state FROM observation_event WHERE agent_id=? AND id=?",
                    (agent_id, row[0]),
                ).fetchone()
                if existing and existing != row:
                    raise ValueError("conflicting observation replay")
                self.db.execute(
                    "INSERT OR IGNORE INTO observation_event(agent_id,id,watch_id,unit,observed_at,state) "
                    "VALUES (?,?,?,?,?,?)", (agent_id, *row),
                )
            self.db.execute(
                "INSERT INTO observation_loss VALUES (?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                "discarded=max(discarded,excluded.discarded)", (agent_id, message["discarded"]),
            )
            # Keep recent operational events small; this isn't the audit store.
            self.db.execute(
                "DELETE FROM observation_event WHERE agent_id=? AND seq < "
                "(SELECT seq FROM observation_event WHERE agent_id=? ORDER BY seq DESC LIMIT 1 OFFSET 4095)",
                (agent_id, agent_id),
            )
        return ids

    def list(self, agent_id, watch_id, limit):
        rows = self.db.execute(
            "SELECT id,watch_id,unit,observed_at,state FROM observation_event "
            "WHERE agent_id=? AND (? IS NULL OR watch_id=?) ORDER BY seq DESC LIMIT ?",
            (agent_id, watch_id, watch_id, limit),
        )
        discarded = self.db.execute("SELECT discarded FROM observation_loss WHERE agent_id=?", (agent_id,)).fetchone()
        return {"events": [dict(zip(_FIELDS, row)) for row in rows],
                "discarded_on_agent": discarded[0] if discarded else 0}
