"""Durable, redacted self-update completion evidence, independent of the current status file."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

ENV = "HOMELAB_COMMANDER_SELF_UPDATE_QUEUE"
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_TERMINAL = {
    "healthy": ("succeeded", None),
    "rolled_back": ("failed", "confirmed"),
    "rollback_failed": ("failed", "failed"),
    "failed_before_switch": ("failed", "not_needed"),
}
_REASONS = {"backup_not_confirmed", "local_docker_unavailable", "image_not_confirmed"}


def record(queue, candidate, old, outcome):
    """Write an independent receipt before a later request can replace .result."""
    status = outcome.get("status")
    if status not in _TERMINAL or not _DIGEST.fullmatch(candidate):
        return
    suffix, rollback = _TERMINAL[status]
    data = {"component": "commander", "target": "local",
            "old_version": old if isinstance(old, str) and _DIGEST.fullmatch(old) else "unknown",
            "candidate_version": candidate, "outcome": suffix}
    if rollback is not None:
        reason = outcome.get("reason")
        data.update(reason=reason if reason in _REASONS else status, rollback=rollback)
    queue = Path(queue)
    identity = uuid.uuid4().hex
    receipt = {"id": identity, "occurred": time.time(),
               "kind": "update.commander." + suffix, "data": data}
    temporary = None
    try:
        # Only allowlisted, non-secret outcome data; the existing shared
        # queue directory is already the package worker/MCP interface.
        fd, temporary = tempfile.mkstemp(prefix=".self-update-event-", dir=queue.parent)
        with os.fdopen(fd, "w") as stream:
            json.dump(receipt, stream, sort_keys=True)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(temporary, queue.with_name(queue.name + ".event-" + identity + ".json"))
    except OSError:
        logging.getLogger(__name__).exception("Unable to record Thelyn update event")
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def collect(box, queue):
    """Read completed receipts; outbox deduplication survives worker restarts."""
    from .platform_webhooks import HISTORY_DAYS
    queue = Path(queue)
    for path in sorted(queue.parent.glob(queue.name + ".event-*.json")):
        receipt = json.loads(path.read_text())
        if receipt["kind"] not in ("update.commander.succeeded", "update.commander.failed"):
            raise ValueError("Unexpected self-update event kind")
        if path.name != queue.name + ".event-" + receipt["id"] + ".json":
            raise ValueError("Invalid self-update event identity")
        if receipt["occurred"] < box.clock() - HISTORY_DAYS * 86400:
            continue
        box.publish(receipt["kind"], receipt["data"],
                    dedup_key=["self-update", receipt["id"]], occurred=receipt["occurred"])
