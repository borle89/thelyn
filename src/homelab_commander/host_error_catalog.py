"""Map the existing fixed host-client error protocol to catalogue entries.

Both the legacy and automatic-agent-target pathways have stable fixed messages.
Match exact HostClientError strings only: no fuzzy matching, raw exception
parsing, provider output inspection or new error meaning. This adapter can be
replaced with typed wire codes when the agent protocol itself is extended.
"""
from __future__ import annotations

# code, machine reason, next step, action outcome, transport (when explicit)
_ROWS = (
    (("-t/CORE/004", "invalid_target", "discover_target", "not_dispatched", None), (
        "Invalid configured host name",
        "Invalid host target; use operation_discover",
    )),
    (("-t/CORE/004", "unknown_target", "discover_target", "not_dispatched", None), (
        "Host is not configured in Thelyn",
        "Host is not configured in Commander",
        "Unknown host target; use operation_discover to find a configured target",
        "No callable outbound target; use target discovery",
    )),
    (("-t/CORE/004", "unknown_target", "discover_target", "not_dispatched", "ssh"), (
        "Managed SSH host is not configured in Thelyn",
        "Managed SSH host is not configured in Commander",
        "Managed SSH target is not configured",
    )),
    (("-t/CORE/004", "target_transport_mismatch", "discover_target", "not_dispatched", None), (
        "Observation requires a configured outbound host agent",
        "File transfer requires a configured outbound host agent",
        "This operation requires an outbound host agent; use operation_discover",
        "Native outbound agent is required",
    )),
    (("-t/CORE/004", "invalid_parameters", "check_operation_schema", "not_dispatched", None), (
        "Invalid systemd service unit",
        "Invalid manual observation",
        "Invalid observation lookup",
        "Invalid host log arguments",
        "Invalid guest log arguments",
        "Invalid guest command arguments",
        "Invalid host command arguments",
        "Invalid file path, base64, or transfer exceeds the wire frame",
    )),
    (("-t/AGT/001", "agent_not_connected", "check_agent_connection", "not_dispatched", "outbound_agent"), (
        "Agent not connected",
    )),
    (("-t/AGT/003", "package_worker_unavailable", "check_compatible_agent_installation", "not_dispatched", "outbound_agent"), (
        "Installed agent does not support native package jobs",
        "Native package worker is unavailable",
    )),
    (("-t/CON/006", "package_job_unconfirmed", "inspect_package_job_by_id", "unknown", "outbound_agent"), (
        "Host package job was not accepted",
        "Host package job acceptance unknown",
        "Host package job result not confirmed",
        "Host package job status unavailable",
        "Host package operation did not succeed",
    )),
    (("-t/CORE/003", "gateway_not_configured", "check_gateway_configuration", "not_dispatched", "outbound_agent"), (
        "Agent gateway socket not configured",
    )),
    (("-t/CORE/003", "gateway_unavailable", "check_gateway_connection", "not_dispatched", "outbound_agent"), (
        "Agent gateway connection unavailable",
    )),
    (("-t/CON/006", "result_unknown", "inspect_before_retry", "unknown", "outbound_agent"), (
        "Agent disconnected; result unknown",
        "Agent result unknown",
        "Agent result unknown; do not retry automatically",
        "Agent gateway response unknown; do not retry automatically",
    )),
    (("-t/CON/006", "response_unconfirmed", "inspect_before_retry", "unknown", None), (
        "Host-agent response not confirmed",
        "Host-agent result not confirmed",
    )),
    (("-t/CON/006", "response_unconfirmed", "inspect_before_retry", "unknown", "ssh"), (
        "Host command response not confirmed; inspect before retrying",
        "Guest command response not confirmed; inspect before retrying",
    )),
    (("-t/CON/006", "command_reply_too_large", "inspect_before_retry", "unknown", "ssh"), (
        "Managed SSH command response exceeded 256 KiB; completion not confirmed; inspect before retrying",
    )),
    (("-t/CORE/999", "discovery_unconfirmed", "check_gateway_connection", None, "outbound_agent"), (
        "Agent target discovery response not confirmed",
    )),
)
_HOST_ERRORS = {message: classification for classification, messages in _ROWS for message in messages}
assert len(_HOST_ERRORS) == sum(len(messages) for _, messages in _ROWS)


def classify_host_error(message: str) -> tuple[str, dict[str, str]]:
    """Return canonical code and static metadata; do not echo the input message."""
    code, reason, next_step, outcome, transport = _HOST_ERRORS.get(
        message, ("-t/CORE/999", "unclassified_host_failure", "inspect_evidence", None, None))
    details = {"reason": reason, "recommended_action": next_step}
    if outcome is not None:
        details["action_outcome"] = outcome
    if transport is not None:
        details["transport"] = transport
    if next_step in ("discover_target", "check_operation_schema"):
        details["discovery_tool"] = "operation_discover"
    return code, details
