"""Optional independent Turnback backup scheduler. Never starts recovery/restore."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import sys
import time

from . import host_client
from .web_turnback import STATE_ENV, Turnback, read_json


class Scheduler:
    def __init__(self, state, source, sqlite_paths, delivery, targets=None, transport=None):
        self.control = Turnback(state)
        self.state = self.control.state
        self.source = Path(source)
        self.sqlite_paths = sqlite_paths
        self.delivery = delivery
        self.targets = targets or (lambda: sorted(host_client._managed_profiles()))
        self.transport = transport or (lambda target, script: delivery.SSHTransport(target, script))

    def registration(self, request):
        target, script, root = (request[key] for key in ("target", "script", "root"))
        found = read_json(self.state / "registration.json")
        if found is None:
            self.delivery.register(self.state, self.source, self.sqlite_paths,
                                   root, target, script, self.transport(target, script))
        elif (found["target"] != target or found["script"] != script
              or found["remote_root"] != root
              or Path(found["source"]).resolve() != self.source.resolve()
              or found["sqlite_paths"] != self.sqlite_paths):
            raise ValueError("registration differs from existing sender")
        # A crash after writing sender registration but before confirming the
        # UI request is recoverable by matching the same configured association.
        with self.control.change() as c:
            c["registration"] = None
            c["registered"] = {"target": target, "url": request["url"]}
            c["daily"] = True
            c["status"] = "registered"

    def tick(self, today=None):
        with (self.state / ".scheduler.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            try:
                targets = self.targets()
            except (OSError, ValueError, host_client.HostClientError):
                targets = []
            with self.control.change() as c:
                c["targets"] = targets
                if targets and c["status"] == "waiting_for_scheduler":
                    c["status"] = "ready"
            c = self.control.read()
            if c["registration"]:
                try:
                    self.registration(c["registration"])
                except (OSError, ValueError, KeyError, self.delivery.recovery.RecoveryError):
                    with self.control.change() as state:
                        state["registration"] = None
                        state["status"] = "registration_failed"
                    return
            c = self.control.read()
            if not c["registered"]:
                return
            job = c["backup"]
            previous = read_json(self.state / "last-success.json", {})
            # Don't repeatedly run daily checks during the same confirmed UTC day.
            now_day = today or time.strftime("%Y-%m-%d", time.gmtime())
            if not job and (not c["daily"] or previous.get("day") == now_day):
                return
            with self.control.change() as state:
                state["status"] = "backup_running"
            try:
                config = read_json(self.state / "registration.json")
                receipt = self.delivery.daily(self.state, self.transport(config["target"], config["script"]),
                                              today=now_day, force=bool(job),
                                              request_id=job["id"] if job else None)
                success = receipt["status"] in ("delivered", "already_completed")
            except (OSError, ValueError, KeyError, TypeError, self.delivery.sqlite3.Error,
                    self.delivery.recovery.RecoveryError):
                receipt, success = {}, False
            if os.environ.get("HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS"):
                from turnback_events import record
                ref = receipt.get("generation") if success else ("request-" + job["id"] if job else "daily-" + now_day)
                if isinstance(ref,str) and ref:
                    data = {"backup_ref":ref,"outcome":"succeeded" if success else "failed",
                            "target":c["registered"]["target"]}
                    if not success:
                        data["reason"] = "backup_not_confirmed"
                    record("turnback.backup_succeeded" if success else "turnback.backup_failed",data,
                           [c["registered"]["target"],ref])
            with self.control.change() as state:
                state["status"] = "backup_confirmed" if success else "backup_failed"
                if success:
                    state["last_success"] = {key: receipt[key] for key in ("day", "generation")}
                if job:
                    state["results"] = (state["results"] + [{
                        "id": job["id"], "status": "confirmed" if success else "failed",
                        **({"generation": receipt["generation"]} if success else {})}])[-20:]
                    state["backup"] = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Run one poll instead of the service loop")
    args = parser.parse_args()
    state = os.environ[STATE_ENV]
    source = os.environ["HOMELAB_COMMANDER_TURNBACK_SOURCE"]
    sqlite_paths = json.loads(os.environ.get("HOMELAB_COMMANDER_TURNBACK_SQLITE", "[]"))
    if not isinstance(sqlite_paths, list) or not all(isinstance(p, str) for p in sqlite_paths):
        parser.error("SQLite paths must be an array of relative filenames")
    sys.path.insert(0, "/usr/local/lib/turnback")
    import backup_delivery
    scheduler = Scheduler(state, source, sqlite_paths, backup_delivery)
    while True:
        scheduler.tick()
        if args.once:
            return 0
        time.sleep(60)


if __name__ == "__main__":
    raise SystemExit(main())
