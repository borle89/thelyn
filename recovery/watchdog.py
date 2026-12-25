"""Independent one-shot Turnback availability check (run each minute)."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid


def probe(url, expected, timeout):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == expected
    except urllib.error.HTTPError as error:
        return error.code == expected
    except (OSError, ValueError):
        return False


def tick(state_path, check, start, *, emit=None, emit_platform=None):
    """Update durable consecutive failure count; start only the Recovery UI."""
    state_path = Path(state_path)
    with state_path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = json.loads(state_path.read_text())
        except FileNotFoundError:
            state = {"failures": 0, "started": False}
        pending = state.pop("pending_platform_events", [])
        def queue_platform(kind, incident, summary):
            pending.append({"kind": kind, "incident": incident, "occurred": time.time(),
                            "data": {"incident_id": incident, "scope": "commander.endpoint",
                                     "severity": "error", "summary": summary}})
        if check():
            if state.get("platform_active") and state.get("incident_id"):
                queue_platform("platform.resolved", state["incident_id"],
                               "Configured watchdog HTTP check returned the expected status")
            state = {"failures": 0, "started": False}
        else:
            state["failures"] += 1
            if (emit is not None or emit_platform is not None) and not state.get("incident_id"):
                state["incident_id"] = uuid.uuid4().hex
            if emit_platform is not None and state["failures"] >= 3 and not state.get("platform_active"):
                state["platform_active"] = True
                queue_platform("platform.incident", state["incident_id"],
                               "Configured watchdog HTTP check failed three consecutive times")
            if state["failures"] >= 3 and not state["started"]:
                state["started"] = bool(start())
            if emit is not None and state["started"]:
                incident = state["incident_id"]
                emit("turnback.recovery_activated",
                     {"incident_id":incident,"recovery_ref":"turnback-ui","outcome":"activated","target":"commander"},
                     incident)
        def save():
            if pending:
                state["pending_platform_events"] = pending
            else:
                state.pop("pending_platform_events", None)
            with tempfile.NamedTemporaryFile(mode="w", dir=state_path.parent, delete=False) as temp:
                path = Path(temp.name)
                try:
                    json.dump(state, temp)
                    temp.flush()
                    os.fsync(temp.fileno())
                    os.replace(path, state_path)
                finally:
                    path.unlink(missing_ok=True)
        # Persist the transition and pending receipt before attempting delivery.
        save()
        if emit_platform is not None:
            while pending:
                item = pending[0]
                if not emit_platform(item["kind"], item["data"], item["incident"],
                                     occurred=item["occurred"]):
                    break
                pending.pop(0)
                save()
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    settings = json.loads(args.config.read_text())
    # start_argv is a static local operator setting, never taken from an HTTP response.
    def start_ui():
        try:
            return subprocess.run(settings["start_argv"], check=False, timeout=45).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    from turnback_events import record
    state = tick(settings["state_path"], lambda: probe(settings["url"],
                 settings.get("expected_status", 200), 10), start_ui,
                 emit=record if os.environ.get("HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS") else None,
                 emit_platform=record if os.environ.get("HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS") else None)
    print(json.dumps(state))


if __name__ == "__main__":
    main()
