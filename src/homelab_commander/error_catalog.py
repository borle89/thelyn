"""Localized error lookup and additive MCP error metadata.

Only static catalogue data is emitted here; never interpolate exceptions,
request values, diagnostics or credentials into a catalogue response.
"""
from __future__ import annotations

import json
from typing import Any

from .error_catalog_data import CATALOG_VERSION, ENTRIES

UNKNOWN_ERROR = "-t/CORE/999"
INVALID_REQUEST = "-t/CORE/004"
SERVICE_UNAVAILABLE = "-t/CORE/003"
UNKNOWN_OUTCOME = "-t/CON/006"

LOOKUP_SCHEMA = {
    "type": "object",
    "properties": {
        "code": {"type": "string", "description": "Exact Thelyn error identifier, e.g. -t/CON/001"},
        "language": {"type": "string", "enum": ["en", "de"]},
    },
    "required": ["code"],
    "additionalProperties": False,
}


def valid_lookup(args: dict[str, Any]) -> bool:
    return (
        set(args) in ({"code"}, {"code", "language"})
        and isinstance(args["code"], str)
        and bool(args["code"])
        and len(args["code"]) <= 64
        and args.get("language", "en") in ("en", "de")
    )


def lookup(code: str, language: str = "en") -> dict[str, Any]:
    """Resolve a known code, or the agreed unclassified fallback without echoing input."""
    if language not in ("en", "de"):
        language = "en"
    known = isinstance(code, str) and code in ENTRIES
    resolved = code if known else UNKNOWN_ERROR
    message, guidance = ENTRIES[resolved][language]
    return {
        "catalog_version": CATALOG_VERSION,
        "code": resolved,
        "known": known,
        "language": language,
        "message": message,
        "guidance": guidance,
    }


def lookup_operation(args: dict[str, Any]) -> str:
    return json.dumps(lookup(args["code"], args.get("language", "en")), ensure_ascii=False)


def tool_error(legacy_text: str, code: str, *, details: dict[str, str] | None = None) -> dict[str, Any]:
    """Keep the original MCP textual error contract and add static catalogue metadata."""
    entry = lookup(code)
    error = {key: entry[key] for key in ("catalog_version", "code", "language", "message")}
    if details is None and code == INVALID_REQUEST:
        details = {"reason": "invalid_parameters", "recommended_action": "check_operation_schema",
                   "action_outcome": "not_dispatched", "discovery_tool": "operation_discover"}
    if details:
        # Only caller-supplied static classifications, never request/response data.
        error["details"] = dict(details)
    return {
        "isError": True,
        "content": [{"type": "text", "text": legacy_text}],
        "structuredContent": {"error": error},
    }
