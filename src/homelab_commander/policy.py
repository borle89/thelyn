"""Fail-closed authorization policy.

Default is an empty policy: nothing is allowed. Any malformed, unknown or
missing configuration results in denial, never in an implicit allow.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

MAX_CONFIG_BYTES = 64 * 1024


class PolicyError(ValueError):
    """Configuration is invalid; callers must treat this as deny-all."""


@dataclass(frozen=True)
class Policy:
    # identity -> frozenset of allowed tool names ("*" is deliberately unsupported)
    rules: dict[str, frozenset[str]] = field(default_factory=dict)

    def allows(self, identity: str | None, tool: str) -> bool:
        if not identity or not isinstance(identity, str):
            return False
        return tool in self.rules.get(identity, frozenset())

    def allowed_tools(self, identity: str | None) -> frozenset[str]:
        if not identity or not isinstance(identity, str):
            return frozenset()
        return self.rules.get(identity, frozenset())


EMPTY_POLICY = Policy()


def parse_policy(data: object) -> Policy:
    if not isinstance(data, dict):
        raise PolicyError("policy must be a JSON object")
    unknown = set(data) - {"version", "identities"}
    if unknown:
        raise PolicyError("unknown top-level keys")
    if data.get("version") != 1:
        raise PolicyError("unsupported policy version")
    identities = data.get("identities", {})
    if not isinstance(identities, dict):
        raise PolicyError("identities must be an object")
    rules: dict[str, frozenset[str]] = {}
    for identity, entry in identities.items():
        if not isinstance(identity, str) or not identity:
            raise PolicyError("invalid identity")
        if not isinstance(entry, dict) or set(entry) != {"tools"}:
            raise PolicyError("identity entry must contain only 'tools'")
        tools = entry["tools"]
        if not isinstance(tools, list) or not all(
            isinstance(t, str) and t and t != "*" for t in tools
        ):
            raise PolicyError("tools must be a list of explicit tool names")
        rules[identity] = frozenset(tools)
    return Policy(rules)


def load_policy(path: str | None) -> Policy:
    """Load a policy file. No path means the empty (deny-all) policy.

    A path that cannot be read or parsed raises PolicyError; the server then
    refuses to start instead of silently running with a different policy.
    """
    if not path:
        return EMPTY_POLICY
    p = Path(path)
    try:
        if p.stat().st_size > MAX_CONFIG_BYTES:
            raise PolicyError("policy file too large")
        data = json.loads(p.read_text(encoding="utf-8"))
    except PolicyError:
        raise
    except (OSError, ValueError) as exc:
        raise PolicyError(f"policy unreadable: {type(exc).__name__}") from None
    return parse_policy(data)
