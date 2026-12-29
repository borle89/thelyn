"""Validate authenticated host-agent update evidence, without transport."""
import re

def receipt_outcome(receipt, job, candidate, digest):
    """Return a terminal, exact-job outcome, or None without claiming failure."""
    if (not isinstance(receipt, dict) or set(receipt) not in (
            {"job_id","version","sha256","status"}, {"job_id","version","sha256","status","previous_sha256"})
            or receipt["job_id"] != job or receipt["version"] != candidate or receipt["sha256"] != digest):
        return None
    outcome = receipt["status"]
    if outcome not in ("succeeded","rolled_back","rollback_failed","failed_before_switch"):
        return None
    if outcome in ("succeeded", "rolled_back"):
        if outcome == "rolled_back" and (not isinstance(receipt.get("previous_sha256"), str)
               or not re.fullmatch(r"[a-f0-9]{64}", receipt["previous_sha256"])):
            return None
    return outcome
