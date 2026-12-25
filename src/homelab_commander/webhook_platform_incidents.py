"""Low-noise platform events for verified essential component failures."""
import hashlib
import logging
import os
import sqlite3
from pathlib import Path


def capture(scope,source,healthy):
    state = os.environ.get("HOMELAB_COMMANDER_WEBHOOK_OUTPUT_STATE")
    if not source or not state or not os.environ.get("HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG"):
        return
    from . import platform_webhooks
    try:
        # A normal successful audit write must not create or lock the outbox.
        # Read-only durable lookup also detects incidents created by other processes.
        key = hashlib.sha256(str(source).encode()).hexdigest()
        if healthy:
            path = Path(state)
            if not path.is_absolute() or not path.is_file():
                return
            con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
            try:
                tables = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outgoing_incident_state'").fetchone()
                if not tables or not con.execute(
                        "SELECT 1 FROM outgoing_incident_state WHERE scope=? AND source=?", (scope, key)).fetchone():
                    return
            finally:
                con.close()
        # Recording is best-effort, with a small SQLite wait bound; it does not
        # delay the core audit path for the delivery worker's normal retry window.
        box = platform_webhooks.from_env(timeout=0.1)
        if box is not None:
            box.observe_platform_incident(scope, key, healthy)
    except (OSError,sqlite3.Error,ValueError,TypeError,platform_webhooks.webhook_out.WebhookError):
        logging.getLogger(__name__).debug("Platform incident evidence unavailable")


def capture_audit(healthy):
    capture("audit",os.environ.get("HOMELAB_COMMANDER_AUDIT_FILE"),healthy)
