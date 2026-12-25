"""Durable manual Triage results. No scheduling, repairs, or remote writes."""
from __future__ import annotations

from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .gitea import GiteaError

STATE_ENV = "HOMELAB_COMMANDER_TRIAGE_STATE"
_CAPTURE = ContextVar("triage_capture", default=None)
_ACTOR = ContextVar("triage_actor", default=None)


class TriageError(GiteaError):
    pass


@contextmanager
def actor_context(actor):
    token = _ACTOR.set(actor)
    try:
        yield
    finally:
        _ACTOR.reset(token)


@contextmanager
def capture_probes():
    probes = set()
    token = _CAPTURE.set(probes)
    try:
        yield probes
    finally:
        _CAPTURE.reset(token)


def note_probe(name, allowed):
    probes = _CAPTURE.get()
    if probes is not None and allowed:
        probes.add(name)


def _utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def result_status(checks):
    if any(check.get("status") == "failing" and check.get("checked") is True for check in checks):
        return "failing"
    if not checks or any(check.get("status") != "works" or check.get("checked") is not True for check in checks):
        return "incomplete"
    return "healthy"


def _project_check(check):
    # Existing reports already contain fixed evidence summaries, not raw logs,
    # credentials or response bodies. Historical results retain those summaries
    # and documented scalar observations, not arbitrary future adapter extras.
    fields = ("check", "status", "evidence", "checked", "stage", "reachable", "tcp_reachable",
              "http_status", "LoadState", "ActiveState", "SubState")
    return {key: check[key] for key in fields if key in check
            and isinstance(check[key], (str, bool, int, type(None)))}


def _archive(report):
    result = {key: report[key] for key in ("system", "target", "service", "report", "sampled_replica",
              "next_step", "result_id", "result_status", "started_at", "completed_at", "actor") if key in report}
    result["checks"] = [_project_check(check) for check in report["checks"]]
    result["first_failure"] = _project_check(report["first_failure"]) if report["first_failure"] else None
    return result


class ResultStore:
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        con = sqlite3.connect(self.path, timeout=5)
        con.row_factory = sqlite3.Row
        return con

    def _schema(self, con):
        con.execute("""CREATE TABLE IF NOT EXISTS triage_results (
            id TEXT PRIMARY KEY, completed REAL NOT NULL, target TEXT NOT NULL,
            system TEXT NOT NULL, service TEXT NOT NULL, status TEXT NOT NULL,
            actor TEXT, probes TEXT NOT NULL, result TEXT NOT NULL)""")
        con.execute("CREATE INDEX IF NOT EXISTS triage_time ON triage_results (completed DESC,id DESC)")

    def insert(self, report, completed, probes):
        with closing(self._connect()) as con, con:
            self._schema(con)
            con.execute("INSERT INTO triage_results VALUES (?,?,?,?,?,?,?,?,?)",
                (report["result_id"], completed, report["target"], report["system"], report["service"],
                 report["result_status"], report["actor"], json.dumps(sorted(probes)),
                 json.dumps(_archive(report), allow_nan=False)))

    def get(self, result_id, *, allows):
        with closing(self._connect()) as con, con:
            self._schema(con)
            row = con.execute("SELECT probes,result FROM triage_results WHERE id=?", (result_id,)).fetchone()
            if row is None or not all(allows(probe) for probe in json.loads(row["probes"])):
                return None
            return json.loads(row["result"]) | {"history_status": "stored"}

    def list(self, *, target=None, system=None, status=None, limit=25, offset=0, allows):
        with closing(self._connect()) as con, con:
            self._schema(con)
            rows = con.execute("""SELECT id,completed,target,system,service,status,actor,probes
                FROM triage_results WHERE (? IS NULL OR target=?) AND (? IS NULL OR system=?)
                AND (? IS NULL OR status=?) ORDER BY completed DESC,id DESC""",
                (target,target,system,system,status,status))
            visible = []
            skipped = 0
            for row in rows:
                if not all(allows(probe) for probe in json.loads(row["probes"])):
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                if len(visible) == limit:
                    return {"results": visible, "next_offset": offset + limit}
                visible.append({"result_id": row["id"], "completed_at": _utc(row["completed"]),
                    "target": row["target"], "system": row["system"], "service": row["service"],
                    "result_status": row["status"], "actor": row["actor"]})
            return {"results": visible, "next_offset": None}


def run_manual(invoke, store=None, *, clock=time.time):
    started = clock()
    with capture_probes() as probes:
        report = invoke()
    completed = clock()
    report.update(result_id=str(uuid4()), result_status=result_status(report["checks"]),
                  started_at=_utc(started), completed_at=_utc(completed), actor=_ACTOR.get(),
                  history_status="unconfigured")
    if store is not None:
        try:
            store.insert(report, completed, probes)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            # Diagnosis still completed, but a failed archive is never claimed
            # as a retrievable persisted result.
            report["history_status"] = "unavailable"
        else:
            report["history_status"] = "stored"
    return report


def history_operations(store, allows):
    def get(result_id):
        try:
            return {"result": store.get(result_id, allows=allows)}
        except (OSError, sqlite3.Error, ValueError, TypeError):
            raise TriageError("Triage result history unavailable") from None

    def history(**args):
        try:
            return store.list(**args, allows=allows)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            raise TriageError("Triage result history unavailable") from None

    def valid_id(args):
        import uuid
        try:
            return set(args) == {"result_id"} and str(uuid.UUID(args["result_id"])) == args["result_id"]
        except (ValueError, TypeError, AttributeError, KeyError):
            return False

    def valid_history(args):
        return (set(args) <= {"target","system","status","limit","offset"}
                and all(isinstance(args[key],str) for key in ("target","system") if key in args)
                and args.get("status","healthy") in ("healthy","failing","incomplete")
                and type(args.get("limit",25)) is int and 1 <= args.get("limit",25) <= 100
                and type(args.get("offset",0)) is int and args.get("offset",0) >= 0)

    return (
        ("result", "Retrieve one completed manual Triage result without running any probes again.", get,
         {"result_id":{"type":"string"}}, {}, valid_id),
        ("history", "List retained manual Triage result summaries. No probes are run.", history, {},
         {"target":{"type":"string"}, "system":{"type":"string"},
          "status":{"type":"string","enum":["healthy","failing","incomplete"]},
          "limit":{"type":"integer","minimum":1,"maximum":100},
          "offset":{"type":"integer","minimum":0}}, valid_history),
    )
