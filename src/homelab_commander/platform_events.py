"""Versioned, documented platform event contract; independent of delivery."""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import math
import uuid


@dataclass(frozen=True)
class EventSpec:
    group: str
    trigger: str
    required: dict
    optional: dict
    edition: str = "CE"
    source: str = "reserved"


TEXT = str
BOOL = bool
AGENT = {"agent_id": TEXT}
INCIDENT_AGENT = {**AGENT, "incident_id": TEXT}
APPROVAL = {"request_id": TEXT}
APPROVAL_EXTRA = {"target": TEXT, "action": TEXT, "expires_at": TEXT, "ui_path": TEXT}
UPDATE = {"component": TEXT, "target": TEXT, "old_version": TEXT, "candidate_version": TEXT, "outcome": TEXT}
INCIDENT = {"incident_id": TEXT, "scope": TEXT, "severity": TEXT}
EVENTS = {
    "agent.paired": EventSpec("agent", "A newly enrolled agent is recorded; existing agents are not replayed on initial enablement.",
                              AGENT, {}, source="gateway"),
    "agent.unreachable": EventSpec("agent", "No authenticated gateway session for 30 continuous seconds; once per incident.",
                                   INCIDENT_AGENT, {}, source="gateway"),
    "agent.reachable": EventSpec("agent", "An authenticated session returns after an unreachable event for the same incident.",
                                 INCIDENT_AGENT, {}, source="gateway"),
    "agent.update_available": EventSpec("agent", "A real connected-agent version comparison finds a new candidate; once per candidate.",
                                         {**AGENT, **UPDATE}, {}, source="gateway-overview"),
    "approval.requested": EventSpec("approval", "A new operator approval remains pending.", APPROVAL, APPROVAL_EXTRA, source="approval-worker"),
    "approval.granted": EventSpec("approval", "The request is granted, once per transition.", APPROVAL, APPROVAL_EXTRA, source="approval-worker"),
    "approval.denied": EventSpec("approval", "The request is denied, once per transition.", APPROVAL, APPROVAL_EXTRA, source="approval-worker"),
    "approval.expired": EventSpec("approval", "The request expires, once per transition.", APPROVAL, APPROVAL_EXTRA, source="approval-worker"),
    "approval.pause_started": EventSpec("approval", "An explicitly approved pause begins.", {"pause_id": TEXT, "ends_at": TEXT}, {}, source="policy-pause-worker"),
    "approval.pause_ended": EventSpec("approval", "The pause ends; once per pause.", {"pause_id": TEXT, "ended_at": TEXT}, {}, source="policy-pause-worker"),
    "update.commander.available": EventSpec("update", "A newly available Thelyn release is confirmed; once per candidate.", UPDATE, {}, source="release-catalog"),
    "update.commander.succeeded": EventSpec("update", "The selected Thelyn update is confirmed successful.", UPDATE, {}, source="package-update-receipts"),
    "update.commander.failed": EventSpec("update", "The Thelyn update failed; rollback is not success.", UPDATE, {"reason": TEXT, "rollback": TEXT}, source="package-update-receipts"),
    "update.agent.succeeded": EventSpec("update", "The selected Host Agent update is confirmed successful.", UPDATE, {}, source="gateway-update-outcomes"),
    "update.agent.failed": EventSpec("update", "The Host Agent update failed; report actual rollback outcome if applicable.", UPDATE, {"reason": TEXT, "rollback": TEXT}, source="gateway-update-outcomes"),
    "update.tune.available": EventSpec("update", "A newly available managed workload/package update is confirmed.", UPDATE, {}, source="tune-update-candidates"),
    "update.tune.succeeded": EventSpec("update", "The selected managed update is confirmed successful.", UPDATE, {}, source="tune-update-outcomes"),
    "update.tune.failed": EventSpec("update", "The managed update failed; report actual rollback outcome if applicable.", UPDATE, {"reason": TEXT, "rollback": TEXT}, source="tune-update-outcomes"),
    "triage.completed": EventSpec("triage", "A diagnosis completes; missing evidence is incomplete, not healthy.",
                                  {"diagnosis_ref": TEXT, "target": TEXT, "component": TEXT, "outcome": TEXT},
                                  {"summary": TEXT, "ui_path": TEXT, "action_required": BOOL},
                                  edition="CE manual", source="triage-worker"),
    "turnback.backup_succeeded": EventSpec("turnback", "A backup was verified successful.", {"backup_ref": TEXT, "outcome": TEXT}, {"target": TEXT}, source="turnback-receipts"),
    "turnback.backup_failed": EventSpec("turnback", "A backup failed.", {"backup_ref": TEXT, "outcome": TEXT}, {"target": TEXT, "reason": TEXT}, source="turnback-receipts"),
    "turnback.recovery_activated": EventSpec("turnback", "Independent watchdog records successful Recovery UI activation after repeated failed checks; once per incident.",
                                             {"incident_id": TEXT, "recovery_ref": TEXT, "outcome": TEXT}, {"target": TEXT}, source="turnback-receipts"),
    "turnback.recovery_succeeded": EventSpec("turnback", "Recovery was verified successful.", {"incident_id": TEXT, "recovery_ref": TEXT, "outcome": TEXT}, {"target": TEXT}, source="turnback-receipts"),
    "turnback.recovery_failed": EventSpec("turnback", "Recovery failed.", {"incident_id": TEXT, "recovery_ref": TEXT, "outcome": TEXT}, {"target": TEXT, "reason": TEXT}, source="turnback-receipts"),
    "platform.incident": EventSpec("incident", "Observed failure of a monitored platform component; once per component incident.",
                                   INCIDENT, {"code": TEXT, "summary": TEXT}, source="turnback-watchdog+component-evidence"),
    "platform.resolved": EventSpec("incident", "A subsequent successful observation resolves its existing component incident.", INCIDENT, {"code": TEXT, "summary": TEXT}, source="turnback-watchdog+component-evidence"),
    "integrity.signature_failed": EventSpec("integrity", "Configured signed runtime marker verification failed or unavailable; observation only.",
                                            {"artifact": TEXT, "reason": TEXT}, {"release": TEXT, "code": TEXT}, source="signed-runtime-observer"),
    "integrity.runtime_changed": EventSpec("integrity", "Immutable runtime file changed or its integrity check failed; once per incident.",
                                           {"incident_id": TEXT, "path": TEXT, "category": TEXT}, {"code": TEXT}, source="signed-runtime-observer"),
    "integrity.resolved": EventSpec("integrity", "Verification confirms integrity restored for an existing incident.",
                                     {"incident_id": TEXT, "category": TEXT}, {"code": TEXT}, source="signed-runtime-observer"),
}
TEST_TYPE = "webhook.test"
TEST_SPEC = EventSpec("delivery", "An operator explicitly queues a marked destination test.", {"destination": TEXT}, {}, source="test")


def iso_timestamp(value):
    return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def event_spec(kind):
    if kind == TEST_TYPE:
        return TEST_SPEC
    return EVENTS.get(kind)


def make_event(kind, data, now, *, event_id=None):
    spec = event_spec(kind)
    if spec is None or not isinstance(data, dict):
        raise ValueError("Invalid platform event type or data")
    fields = spec.required | spec.optional
    if not spec.required.keys() <= data.keys() <= fields.keys():
        raise ValueError("Invalid platform event fields")
    if any(type(value) is not fields[name] or (type(value) is str and not value) for name, value in data.items()):
        raise ValueError("Invalid platform event field type")
    if kind == "triage.completed" and data["outcome"] not in ("healthy", "issue_detected", "incomplete"):
        raise ValueError("Invalid diagnosis outcome")
    if kind.startswith(("update.", "turnback.")) or kind == "agent.update_available":
        expected = kind.rsplit(".", 1)[-1].rsplit("_", 1)[-1]
        if data["outcome"] != expected:
            raise ValueError("Invalid platform event outcome")
    if not isinstance(now, (float, int)) or not math.isfinite(now):
        raise ValueError("Invalid event timestamp")
    identity = str(event_id or uuid.uuid4())
    return {"schema_version": 1, "event_id": identity, "event_type": kind,
            "occurred_at": iso_timestamp(now), "data": dict(data)}


def catalogue():
    """Machine-readable event names, shape, trigger, edition and current emitter."""
    examples = {"outcome": "incomplete", "severity": "warning",
                "ends_at": "2026-01-01T00:00:00Z", "ended_at": "2026-01-01T00:00:00Z"}
    def describe(kind, spec):
        data = {field: examples.get(field, "example-" + field.replace("_", "-")) if typ is str else False
                for field, typ in spec.required.items()}
        if kind.startswith(("update.", "turnback.")) or kind == "agent.update_available":
            data["outcome"] = kind.rsplit(".", 1)[-1].rsplit("_", 1)[-1]
        return {
            "event_type": kind, "group": spec.group, "trigger": spec.trigger,
            "required": {name: "string" if typ is str else "boolean" for name, typ in spec.required.items()},
            "optional": {name: "string" if typ is str else "boolean" for name, typ in spec.optional.items()},
            "edition": spec.edition, "selectable": kind != TEST_TYPE,
            "source": spec.source,
            "example": make_event(kind, data, 1767225600, event_id="00000000-0000-4000-8000-000000000001"),
        }
    return {"schema_version": 1, "events": [describe(kind, spec) for kind, spec in EVENTS.items()]
            + [describe(TEST_TYPE, TEST_SPEC)]}
