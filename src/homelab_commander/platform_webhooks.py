"""Durable outgoing platform events. No network calls from event producers."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from . import platform_events as contract
from . import webhook_out

STATE_ENV = "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_STATE"
RETRY_DELAYS = (30, 120, 600)
HISTORY_DAYS = 7
LEASE_SECONDS = 30
AGENT_GRACE_SECONDS = 30
_SCHEMA = """
CREATE TABLE IF NOT EXISTS outgoing_event (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, created REAL NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outgoing_dedup (
    fingerprint TEXT PRIMARY KEY, event_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outgoing_delivery (
    event_id TEXT NOT NULL, destination TEXT NOT NULL, config_fingerprint TEXT NOT NULL,
    state TEXT NOT NULL, due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    last_at REAL, http_status INTEGER, error TEXT,
    PRIMARY KEY (event_id, destination)
);
CREATE TABLE IF NOT EXISTS outgoing_attempt (
    event_id TEXT NOT NULL, destination TEXT NOT NULL, attempt INTEGER NOT NULL,
    kind TEXT NOT NULL, occurred REAL NOT NULL, state TEXT NOT NULL,
    http_status INTEGER, error TEXT,
    PRIMARY KEY (event_id, destination, attempt)
);
CREATE TABLE IF NOT EXISTS outgoing_agent_state (
    agent_id TEXT PRIMARY KEY, offline_since REAL, incident_id TEXT, alerted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS outgoing_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outgoing_incident_state (
    scope TEXT NOT NULL, source TEXT NOT NULL, incident_id TEXT NOT NULL, PRIMARY KEY(scope,source));
CREATE TABLE IF NOT EXISTS outgoing_integrity_signature_state (
    monitor TEXT PRIMARY KEY, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outgoing_integrity_runtime_state (
    monitor TEXT NOT NULL, baseline TEXT NOT NULL, path TEXT NOT NULL,
    incident_id TEXT NOT NULL, category TEXT NOT NULL, PRIMARY KEY(monitor,baseline,path));
CREATE INDEX IF NOT EXISTS outgoing_due ON outgoing_delivery(state,due);
CREATE INDEX IF NOT EXISTS outgoing_history ON outgoing_attempt(occurred);
"""


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def render_payload(template, event):
    """Literal JSON plus exact field references; absent optional fields become null."""
    if template is None:
        return event
    spec = contract.event_spec(event["event_type"])
    allowed = {"schema_version", "event_id", "event_type", "occurred_at", "data"}
    allowed |= {"data." + name for name in spec.required | spec.optional}

    def render(value):
        if isinstance(value, dict):
            if "$field" in value:
                if set(value) != {"$field"} or not isinstance(value["$field"], str) or value["$field"] not in allowed:
                    raise ValueError("Invalid webhook payload field reference")
                parts = value["$field"].split(".", 1)
                return event[parts[0]] if len(parts) == 1 else event[parts[0]].get(parts[1])
            return {name: render(item) for name, item in value.items()}
        if isinstance(value, list):
            return [render(item) for item in value]
        return value

    if not isinstance(template, dict):
        raise ValueError("Custom webhook payload must be a JSON object")
    result = render(template)
    if not isinstance(result, dict):
        raise ValueError("Custom webhook payload must be a JSON object")
    json.dumps(result, allow_nan=False)
    return result


class WebhookOutbox:
    """Atomically enqueue events and delivery state; instances may share one DB."""

    def __init__(self, path, *, config, clock=time.time, sender=None, timeout=5):
        self.path = Path(path)
        self.config = config
        self.clock = clock
        self.sender = sender or webhook_out.deliver
        self.timeout = timeout
        if not self.path.is_absolute():
            raise ValueError("Outgoing webhook state path must be absolute")
        # A newly created state file contains event details; never make it public.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._connect() as con:
            con.executescript(_SCHEMA)

    @contextmanager
    def _connect(self):
        con = sqlite3.connect(self.path, timeout=self.timeout)
        con.row_factory = sqlite3.Row
        try:
            yield con
        finally:
            con.close()

    @contextmanager
    def _transaction(self):
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
            except BaseException:
                con.rollback()
                raise
            else:
                con.commit()

    @staticmethod
    def _targets(config, kind, only=None):
        if only is not None:
            if only not in config:
                raise webhook_out.WebhookError("Webhook destination unavailable")
            return {only: config[only]}
        return {
            name: row for name, row in config.items()
            if isinstance(row, dict) and row.get("enabled", True) is True
            and isinstance(row.get("events"), list) and kind in row["events"]
        }

    def _enqueue(self, con, kind, data, config, *, only=None, dedup_key=None, occurred=None):
        now = self.clock()
        envelope = contract.make_event(kind, data, now if occurred is None else occurred)
        identity = envelope["event_id"]
        if dedup_key is not None:
            fingerprint = _digest([kind, dedup_key])
            previous = con.execute("SELECT event_id FROM outgoing_dedup WHERE fingerprint=?", (fingerprint,)).fetchone()
            if previous is not None:
                return previous["event_id"]
            con.execute("INSERT INTO outgoing_dedup VALUES (?, ?)", (fingerprint, identity))
        con.execute("INSERT INTO outgoing_event VALUES (?,?,?,?)",
                    (identity, kind, now, json.dumps(envelope, ensure_ascii=False, allow_nan=False)))
        for destination, row in self._targets(config, kind, only).items():
            try:
                fingerprint = _digest(row)
            except (TypeError, ValueError):
                fingerprint = "invalid"
            con.execute("INSERT INTO outgoing_delivery(event_id,destination,config_fingerprint,state,due) VALUES (?,?,?,'pending',?)",
                        (identity, destination, fingerprint, now))
        return identity

    def publish(self, kind, data, *, dedup_key=None, occurred=None):
        if kind == contract.TEST_TYPE:
            raise ValueError("Test events require an explicit destination")
        config = self.config()
        with self._transaction() as con:
            return self._enqueue(con, kind, data, config, dedup_key=dedup_key, occurred=occurred)

    def test(self, destination):
        config = self.config()
        with self._transaction() as con:
            identity = self._enqueue(con, contract.TEST_TYPE, {"destination": destination}, config, only=destination)
        return {"event_id": identity, "destination": destination, "state": "pending", "test": True}

    def _finish_locked(self, con, row, outcome, now):
        attempt = row["attempts"]
        if outcome["state"] == "delivered":
            state, due = "delivered", now
        elif outcome["state"] == "transient" and 1 <= attempt <= len(RETRY_DELAYS):
            state, due = "retry", now + RETRY_DELAYS[attempt - 1]
        else:
            state, due = "failed", now
        con.execute("""INSERT INTO outgoing_attempt
            (event_id,destination,attempt,kind,occurred,state,http_status,error) VALUES (?,?,?,?,?,?,?,?)""",
                    (row["event_id"], row["destination"], attempt, row["kind"], now,
                     state, outcome["http_status"], outcome["error"]))
        con.execute("""UPDATE outgoing_delivery SET state=?,due=?,last_at=?,http_status=?,error=?
            WHERE event_id=? AND destination=?""",
                    (state, due, now, outcome["http_status"], outcome["error"], row["event_id"], row["destination"]))

    def _claim(self):
        now = self.clock()
        with self._transaction() as con:
            # A crashed worker may have sent the request before storing its result.
            # Preserve the event ID and account for that uncertain attempt.
            expired = con.execute("""SELECT d.*,e.kind FROM outgoing_delivery d JOIN outgoing_event e ON e.id=d.event_id
                WHERE d.state='delivering' AND d.due<=?""", (now,)).fetchall()
            for row in expired:
                self._finish_locked(con, row, {"state": "transient", "http_status": None,
                                               "error": "worker_interrupted"}, now)
            row = con.execute("""SELECT d.*,e.kind,e.payload FROM outgoing_delivery d JOIN outgoing_event e ON e.id=d.event_id
                WHERE d.state IN ('pending','retry') AND d.due<=? ORDER BY d.due,d.event_id,d.destination LIMIT 1""",
                              (now,)).fetchone()
            if row is None:
                return None
            con.execute("""UPDATE outgoing_delivery SET state='delivering',due=?,attempts=attempts+1
                WHERE event_id=? AND destination=?""", (now + LEASE_SECONDS, row["event_id"], row["destination"]))
            return dict(row) | {"attempts": row["attempts"] + 1}

    def deliver_one(self):
        row = self._claim()
        if row is None:
            return False
        try:
            cfg = self.config()[row["destination"]]
            if _digest(cfg) != row["config_fingerprint"]:
                outcome = {"state": "permanent", "http_status": None, "error": "destination_configuration_changed"}
            else:
                event = json.loads(row["payload"])
                # Test sends always use the recognizable standard envelope,
                # including their stable ID; disabled destinations can be tested explicitly.
                test = row["kind"] == contract.TEST_TYPE
                payload = event if test else render_payload(cfg.get("payload"), event)
                outcome = self.sender(cfg, payload, event_id=row["event_id"], allow_disabled=test)
        except (KeyError, AttributeError, TypeError, ValueError, RecursionError, webhook_out.WebhookError):
            outcome = {"state": "permanent", "http_status": None, "error": "destination_configuration_unavailable"}
        # Another process may have recovered our expired lease. Do not write a
        # stale result over its new attempt.
        with self._transaction() as con:
            current = con.execute("SELECT state,attempts FROM outgoing_delivery WHERE event_id=? AND destination=?",
                                  (row["event_id"], row["destination"])).fetchone()
            if current is not None and current["state"] == "delivering" and current["attempts"] == row["attempts"]:
                self._finish_locked(con, row, outcome, self.clock())
        return True

    def prune(self):
        cutoff = self.clock() - HISTORY_DAYS * 86400
        with self._transaction() as con:
            con.execute("DELETE FROM outgoing_attempt WHERE occurred<?", (cutoff,))
            con.execute("DELETE FROM outgoing_delivery WHERE state IN ('delivered','failed') AND last_at<?", (cutoff,))
            con.execute("""DELETE FROM outgoing_event WHERE created<?
                AND NOT EXISTS(SELECT 1 FROM outgoing_delivery WHERE event_id=outgoing_event.id)""", (cutoff,))
            # Deduplication fingerprints retain no event payload, headers or URLs.
            # They prevent a known candidate or lifecycle transition from being
            # published again simply because delivery history expired.

    def history(self, *, destination=None, limit=None, offset=0):
        cutoff = self.clock() - HISTORY_DAYS * 86400
        with self._connect() as con:
            rows = con.execute("""SELECT event_id,destination,attempt,kind,occurred,state,http_status,error
                FROM outgoing_attempt WHERE occurred>=? AND (? IS NULL OR destination=?)
                ORDER BY occurred DESC,event_id,destination,attempt DESC LIMIT ? OFFSET ?""",
                               (cutoff, destination, destination, -1 if limit is None else limit, offset)).fetchall()
        return [dict(row) | {"occurred": contract.iso_timestamp(row["occurred"])} for row in rows]

    def status(self, destination):
        cutoff = self.clock() - HISTORY_DAYS * 86400
        with self._connect() as con:
            row = con.execute("""SELECT d.event_id,d.state,d.attempts,d.last_at,d.http_status,d.error,e.kind
                FROM outgoing_delivery d JOIN outgoing_event e ON e.id=d.event_id
                WHERE d.destination=? AND (d.last_at>=? OR d.state IN ('pending','retry','delivering'))
                ORDER BY e.created DESC,d.event_id DESC LIMIT 1""", (destination, cutoff)).fetchone()
        enabled = None
        try:
            config = self.config()
            if destination not in config:
                configuration = "removed"
            else:
                spec = config[destination]
                webhook_out.destination_spec(spec, allow_disabled=True)
                examples = {entry["event_type"]: entry["example"] for entry in contract.catalogue()["events"]}
                for event_type in spec.get("events", []):
                    render_payload(spec.get("payload"), examples[event_type])
                enabled = spec.get("enabled", True)
                configuration = "valid"
        except webhook_out.WebhookError:
            configuration = "unavailable"
        except (KeyError, ValueError, TypeError, RecursionError):
            configuration = "invalid"
        if row is None:
            if configuration == "removed":
                raise webhook_out.WebhookError("Webhook destination unavailable")
            state = None
        else:
            state = dict(row)
            if state["last_at"] is not None:
                state["last_at"] = contract.iso_timestamp(state["last_at"])
        return {"destination": destination, "configuration": configuration, "enabled": enabled,
                "last_delivery": state}


    def seed_agents(self, known):
        """First enablement does not replay old pairings; retain later state."""
        now = self.clock()
        with self._transaction() as con:
            marker = con.execute("SELECT value FROM outgoing_meta WHERE name='agent_tracker_initialized'").fetchone()
            if marker is None:
                con.executemany("INSERT OR IGNORE INTO outgoing_agent_state(agent_id) VALUES (?)",
                                ((identity,) for identity in known))
                con.execute("INSERT INTO outgoing_meta VALUES ('agent_tracker_initialized','1')")
            # The gateway could not observe a live session while its own process
            # was down. Restart the unalerted grace interval rather than count
            # unobserved downtime as a known continuous agent outage.
            con.execute("UPDATE outgoing_agent_state SET offline_since=? WHERE alerted=0 AND offline_since IS NOT NULL", (now,))

    def observe_connections(self, known, connected):
        config = self.config()
        now = self.clock()
        with self._transaction() as con:
            for identity in sorted(known):
                row = con.execute("SELECT * FROM outgoing_agent_state WHERE agent_id=?", (identity,)).fetchone()
                if row is None:
                    self._enqueue(con, "agent.paired", {"agent_id": identity}, config,
                                  dedup_key=identity)
                    con.execute("INSERT INTO outgoing_agent_state(agent_id) VALUES (?)", (identity,))
                    row = con.execute("SELECT * FROM outgoing_agent_state WHERE agent_id=?", (identity,)).fetchone()
                since, incident, alerted = row["offline_since"], row["incident_id"], row["alerted"]
                if identity in connected:
                    if alerted:
                        self._enqueue(con, "agent.reachable", {"agent_id": identity, "incident_id": incident},
                                      config, dedup_key=incident)
                    if since is not None or alerted:
                        con.execute("UPDATE outgoing_agent_state SET offline_since=NULL,incident_id=NULL,alerted=0 WHERE agent_id=?",
                                    (identity,))
                elif since is None:
                    con.execute("UPDATE outgoing_agent_state SET offline_since=?,incident_id=?,alerted=0 WHERE agent_id=?",
                                (now, str(uuid.uuid4()), identity))
                elif not alerted and now - since >= AGENT_GRACE_SECONDS:
                    self._enqueue(con, "agent.unreachable", {"agent_id": identity, "incident_id": incident},
                                  config, dedup_key=incident)
                    con.execute("UPDATE outgoing_agent_state SET alerted=1 WHERE agent_id=?", (identity,))

    def observe_agent_updates(self, items):
        config = self.config()
        with self._transaction() as con:
            for row in items:
                identity, installed, candidate = row.get("agent_id"), row.get("installed"), row.get("available")
                if (row.get("connection") == "connected" and row.get("newer") is True
                        and all(isinstance(value, str) and value for value in (identity, installed, candidate))):
                    self._enqueue(con, "agent.update_available",
                                  {"agent_id": identity, "component": "host_agent", "target": identity,
                                   "old_version": installed, "candidate_version": candidate, "outcome": "available"},
                                  config, dedup_key=[identity, candidate])


    def observe_commander_release(self, releases, installed, *, status, preview=False):
        """Apply the existing release catalog selection; unavailable/stale is not update evidence."""
        from .release_check import choose
        if status != "fresh":
            return
        selected = choose(releases, "commander", installed, preview=preview)
        if selected["newer"] is not True:
            return
        candidate = selected["latest"]["version"]
        self.publish("update.commander.available",
                     {"component": "commander", "target": "local", "old_version": installed,
                      "candidate_version": candidate, "outcome": "available"},
                     dedup_key=["commander", candidate])

    def observe_platform_incident(self, scope, source, healthy):
        """One durable material-component incident until verified recovery."""
        summaries = {"audit": ("Audit storage write failed", "Audit storage writes restored"),
                     "history": ("History storage or configured collection unavailable", "History worker completed collection successfully")}
        if scope not in summaries or type(healthy) is not bool:
            raise ValueError("Unsupported platform incident scope")
        with self._transaction() as con:
            row = con.execute("SELECT incident_id FROM outgoing_incident_state WHERE scope=? AND source=?",
                              (scope,source)).fetchone()
            if healthy:
                if row is None:
                    return
                incident = row["incident_id"]
                self._enqueue(con,"platform.resolved",
                              {"incident_id":incident,"scope":scope,"severity":"error","summary":summaries[scope][1]},
                              self.config(),dedup_key=["platform-incident",incident,"resolved"])
                con.execute("DELETE FROM outgoing_incident_state WHERE scope=? AND source=?",(scope,source))
            elif row is None:
                incident = str(uuid.uuid4())
                self._enqueue(con,"platform.incident",
                              {"incident_id":incident,"scope":scope,"severity":"error","summary":summaries[scope][0]},
                              self.config(),dedup_key=["platform-incident",incident,"opened"])
                con.execute("INSERT INTO outgoing_incident_state VALUES (?,?,?)",(scope,source,incident))

    def observe_integrity_signature(self, monitor, reason, release):
        """One observed signature verification failure per continuous reason."""
        with self._transaction() as con:
            row = con.execute("SELECT reason FROM outgoing_integrity_signature_state WHERE monitor=?",
                              (monitor,)).fetchone()
            if reason is None:
                if row is not None:
                    con.execute("DELETE FROM outgoing_integrity_signature_state WHERE monitor=?", (monitor,))
                return
            if row is not None and row["reason"] == reason:
                return
            data = {"artifact": "commander.runtime_manifest", "reason": reason}
            if release:
                data["release"] = release
            # A new observed failure after confirmed verifier recovery is a new event.
            self._enqueue(con, "integrity.signature_failed", data, self.config(),
                          dedup_key=["integrity-signature", str(uuid.uuid4())])
            con.execute("INSERT OR REPLACE INTO outgoing_integrity_signature_state VALUES (?,?)",
                        (monitor, reason))

    def observe_integrity_runtime(self, monitor, baseline, results):
        """One durable per-member incident. Only same verified baseline resolves it."""
        with self._transaction() as con:
            config = None
            for path, category in results:
                row = con.execute(
                    "SELECT incident_id,category FROM outgoing_integrity_runtime_state WHERE monitor=? AND baseline=? AND path=?",
                    (monitor, baseline, path)).fetchone()
                if category is None and row is not None:
                    incident = row["incident_id"]
                    if config is None:
                        config = self.config()
                    self._enqueue(con, "integrity.resolved", {"incident_id": incident, "category": row["category"]},
                                  config, dedup_key=["integrity-runtime", incident, "resolved"])
                    con.execute("DELETE FROM outgoing_integrity_runtime_state WHERE monitor=? AND baseline=? AND path=?",
                                (monitor, baseline, path))
                elif category is not None and row is None:
                    incident = str(uuid.uuid4())
                    if config is None:
                        config = self.config()
                    self._enqueue(con, "integrity.runtime_changed",
                                  {"incident_id": incident, "path": path, "category": category},
                                  config, dedup_key=["integrity-runtime", incident, "opened"])
                    con.execute("INSERT INTO outgoing_integrity_runtime_state VALUES (?,?,?,?,?)",
                                (monitor, baseline, path, incident, category))

    def observe_tune_package_candidates(self, identity, snapshot):
        """Publish only current, successful package-cache candidate evidence."""
        if (snapshot.get("evidence_state") != "fresh" or snapshot.get("connection") != "connected"
                or snapshot.get("status") != "checked_cached"):
            return
        from .tune_candidates import valid_report
        report = snapshot.get("report")
        if not valid_report(report) or report["status"] != "checked_cached":
            return
        for item in report["packages"]:
            old, candidate, name = (item["installed_version"], item["available_version"], item["name"])
            if not old or not candidate or old == candidate or not name or not report["manager"]:
                continue
            component = report["manager"] + ":" + name
            self.publish("update.tune.available",
                         {"component": component, "target": "agent." + identity,
                          "old_version": old, "candidate_version": candidate, "outcome": "available"},
                         dedup_key=["tune-package", identity, component, candidate],
                         occurred=snapshot.get("last_success"))

    def observe_agent_outcomes(self, db, *, source_identity):
        """Read only terminal, committed update evidence; never infer a failed update from timeout."""
        marker = "agent_update_outcomes"
        with self._transaction() as con:
            row = con.execute("SELECT value FROM outgoing_meta WHERE name=?", (marker,)).fetchone()
            prior = json.loads(row["value"]) if row else None
            high = db.execute("SELECT coalesce(max(seq),0) FROM agent_update_evidence").fetchone()[0]
            if prior is None or prior["identity"] != source_identity or high < prior["after"]:
                con.execute("INSERT OR REPLACE INTO outgoing_meta VALUES (?,?)",
                            (marker, json.dumps({"identity": source_identity, "after": high})))
                return
            config = self.config()
            rows = db.execute("SELECT seq,job_id,agent_id,candidate,installed,status,reason,occurred "
                              "FROM agent_update_evidence WHERE seq>? ORDER BY seq LIMIT 100",
                              (prior["after"],)).fetchall()
            for seq, job, target, candidate, installed, status, reason, occurred in rows:
                outcome = "succeeded" if status == "succeeded" else "failed"
                data = {"component": "host_agent", "target": target, "old_version": installed,
                        "candidate_version": candidate, "outcome": outcome}
                if status == "failed_before_switch":
                    data.update(reason=reason or "update_failed_before_switch", rollback="not_needed")
                elif status in ("rolled_back", "rollback_failed"):
                    data.update(reason=reason or "native_update_failed",
                                rollback="confirmed" if status == "rolled_back" else "failed")
                elif status != "succeeded":
                    raise ValueError("Invalid confirmed agent update evidence")
                self._enqueue(con, "update.agent." + outcome, data, config, dedup_key=job, occurred=occurred)
                prior["after"] = seq
            con.execute("INSERT OR REPLACE INTO outgoing_meta VALUES (?,?)", (marker, json.dumps(prior)))


def from_env(environ=None, *, timeout=5):
    env = os.environ if environ is None else environ
    state = env.get(STATE_ENV)
    if not state or not env.get(webhook_out.ENV):
        return None
    return WebhookOutbox(state, config=lambda: webhook_out._destinations(env), timeout=timeout)


def event_api_operations(environ=None):
    """Existing generic MCP operations, configured independently of inbound webhooks."""
    env = os.environ if environ is None else environ
    if not env.get(STATE_ENV) or not env.get(webhook_out.ENV):
        return {}
    destination = {"type": "string", "description": "Configured outgoing webhook destination name."}

    def valid(args):
        return (set(args) == {"destination"} and isinstance(args["destination"], str)
                and webhook_out._NAME.fullmatch(args["destination"]) is not None)

    def store():
        try:
            return from_env(env)
        except (OSError, sqlite3.Error, ValueError):
            raise webhook_out.WebhookError("Outgoing webhook state unavailable") from None

    def status(destination):
        try:
            return store().status(destination)
        except sqlite3.Error:
            raise webhook_out.WebhookError("Outgoing webhook state unavailable") from None

    def history(destination=None, limit=100, offset=0):
        try:
            rows = store().history(destination=destination, limit=limit + 1, offset=offset)
            return {"destination": destination, "history": rows[:limit],
                    "next_offset": offset + limit if len(rows) > limit else None}
        except sqlite3.Error:
            raise webhook_out.WebhookError("Outgoing webhook state unavailable") from None

    def valid_history(args):
        return (set(args) <= {"destination", "limit", "offset"}
                and ("destination" not in args or valid({"destination": args["destination"]}))
                and type(args.get("limit", 100)) is int and 1 <= args.get("limit", 100) <= 500
                and type(args.get("offset", 0)) is int and args.get("offset", 0) >= 0)

    def test(destination):
        try:
            return store().test(destination)
        except sqlite3.Error:
            raise webhook_out.WebhookError("Outgoing webhook state unavailable") from None

    return {
        "read": (
            ("event_catalogue", "List versioned outgoing event contracts and implementation status.",
             contract.catalogue, {}, {}, lambda args: not args),
            ("delivery_status", "Read the last outgoing event delivery status of a named destination.",
             status, {"destination": destination}, {}, valid),
            ("delivery_history", "Read a page of the last seven days of redacted outgoing event delivery attempts.",
             history, {}, {"destination": destination, "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                           "offset": {"type": "integer", "minimum": 0, "default": 0}}, valid_history),
        ),
        "write": (
            ("test_send", "Queue an explicitly marked test event for one named destination.",
             test, {"destination": destination}, {}, valid),
        ),
    }


async def run_agent_events(registry, gateway, overview, updates=None, *, outbox=None, seeded=False, tune=None):
    """Observe authenticated sessions and existing catalog refreshes, never install updates."""
    import asyncio
    import logging

    log = logging.getLogger(__name__)
    if outbox is None:
        return
    initialized = seeded
    unavailable = False
    last_checked, last_connected = None, None
    package_checked = {}
    while True:
        try:
            known = {row[0] for row in registry.db.execute("SELECT agent_id FROM agent")}
            connected = set(gateway.sessions)
            if not initialized:
                await asyncio.to_thread(outbox.seed_agents, known)
                initialized = True
            await asyncio.to_thread(outbox.observe_connections, known, connected)
            if updates is not None:
                dbfile = registry.db.execute("PRAGMA database_list").fetchone()[2]
                if dbfile:
                    stat = os.stat(dbfile)
                    identity = [stat.st_dev, stat.st_ino]
                else:
                    identity = ["memory", id(registry.db)]
                outbox.observe_agent_outcomes(registry.db, source_identity=identity)
            if tune is not None:
                for identity in connected:
                    snapshot = tune.snapshot(identity)
                    observed = snapshot.get("last_success")
                    if observed is not None and snapshot.get("evidence_state") == "fresh" and package_checked.get(identity) != observed:
                        await asyncio.to_thread(outbox.observe_tune_package_candidates, identity, snapshot)
                        package_checked[identity] = observed
            checked = overview.checked_at
            if checked is not None and (checked != last_checked or connected != last_connected):
                snapshot = await overview.snapshot(updates)
                if snapshot.get("release_status") == "fresh":
                    await asyncio.to_thread(outbox.observe_agent_updates, snapshot.get("items", []))
                    from . import __version__
                    from .release_check import installed_commander
                    await asyncio.to_thread(outbox.observe_commander_release,
                                            snapshot.get("release_candidates", []),
                                            installed_commander(os.environ, __version__),
                                            status="fresh", preview=True)
                last_checked, last_connected = checked, connected
            unavailable = False
        except (OSError, sqlite3.Error, ValueError, webhook_out.WebhookError):
            # Notification failure must not stop Host Agent connectivity. Do not
            # print destination config, response contents, or raw exception data.
            if not unavailable:
                log.warning("Outgoing agent event state or configuration unavailable")
            unavailable = True
        await asyncio.sleep(1)


def main(argv=None):
    """Operator-run optional worker. It never changes platform operations."""
    import argparse
    import logging

    parser = argparse.ArgumentParser(description="Deliver queued Thelyn outgoing platform webhook events.")
    parser.add_argument("--once", action="store_true", help="Drain currently due events and exit.")
    options = parser.parse_args(argv)
    log = logging.getLogger(__name__)
    try:
        box = from_env()
        if box is None:
            parser.error("Configure both outgoing webhook config and state.")
    except (OSError, ValueError, sqlite3.Error):
        parser.error("Outgoing webhook state unavailable.")
    from . import webhook_triage, webhook_approvals, webhook_pauses, webhook_self_update, webhook_turnback, webhook_integrity
    next_prune = next_triage = next_approvals = next_pauses = next_self_update = next_turnback = next_integrity = 0.0
    triage_available = approval_available = pause_available = self_update_available = turnback_available = integrity_available = True
    while True:
        try:
            if os.environ.get(webhook_triage.STATE_ENV) and time.monotonic() >= next_triage:
                from .web_ui import mcp_read
                next_triage = time.monotonic() + 30
                try:
                    webhook_triage.collect(box, mcp_read)
                    triage_available = True
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, webhook_out.WebhookError):
                    triage_available = False
                    log.warning("Outgoing Triage completion source unavailable")
            approval_path = os.environ.get(webhook_approvals.ENV)
            if approval_path and time.monotonic() >= next_approvals:
                next_approvals = time.monotonic() + 5
                try:
                    state = webhook_approvals.collect(box, approval_path)
                    approval_available = True
                    if state == "reseeded":
                        log.warning("Outgoing approval evidence source replaced; historical replay skipped")
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, webhook_out.WebhookError):
                    approval_available = False
                    log.warning("Outgoing approval evidence source unavailable")
            pause_path = os.environ.get(webhook_pauses.ENV)
            if not pause_path and os.environ.get("HOMELAB_COMMANDER_POLICY_STATE_DIR"):
                pause_path = os.path.join(os.environ["HOMELAB_COMMANDER_POLICY_STATE_DIR"], "policy.sqlite3")
            if pause_path and time.monotonic() >= next_pauses:
                next_pauses = time.monotonic() + 5
                try:
                    state = webhook_pauses.collect(box, pause_path)
                    pause_available = True
                    if state == "reseeded":
                        log.warning("Outgoing pause evidence source replaced; historical replay skipped")
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, webhook_out.WebhookError):
                    pause_available = False
                    log.warning("Outgoing pause evidence source unavailable")
            update_queue = os.environ.get(webhook_self_update.ENV)
            if update_queue and time.monotonic() >= next_self_update:
                next_self_update = time.monotonic() + 5
                try:
                    webhook_self_update.collect(box, update_queue)
                    self_update_available = True
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, webhook_out.WebhookError):
                    self_update_available = False
                    log.warning("Outgoing Thelyn update evidence source unavailable")
            turnback_receipts = os.environ.get(webhook_turnback.ENV)
            if turnback_receipts and time.monotonic() >= next_turnback:
                next_turnback = time.monotonic() + 5
                try:
                    webhook_turnback.collect(box, turnback_receipts)
                    turnback_available = True
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, webhook_out.WebhookError):
                    turnback_available = False
                    log.warning("Outgoing Turnback evidence unavailable")
            if os.environ.get(webhook_integrity.MANIFEST_ENV) and time.monotonic() >= next_integrity:
                next_integrity = time.monotonic() + webhook_integrity.INTERVAL_SECONDS
                try:
                    state = webhook_integrity.collect(box)
                    integrity_available = state in ("verified", "runtime discrepancy observed")
                    if not integrity_available:
                        log.warning("Outgoing signed runtime verification unavailable")
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, webhook_out.WebhookError):
                    integrity_available = False
                    log.warning("Outgoing integrity evidence unavailable")
            if time.monotonic() >= next_prune:
                box.prune()
                next_prune = time.monotonic() + 3600
            if box.deliver_one():
                continue
            if options.once:
                return 0 if triage_available and approval_available and pause_available and self_update_available and turnback_available and integrity_available else 1
        except (OSError, sqlite3.Error, ValueError, webhook_out.WebhookError):
            log.warning("Outgoing webhook state or configuration unavailable")
            if options.once:
                return 1
        except KeyboardInterrupt:
            return 0
        time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
