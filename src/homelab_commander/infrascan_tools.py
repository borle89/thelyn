"""InfraScan provider for the shared generic API tools."""
from .infrascan import snapshot


def infrascan_api_operations():
    return {"read": (("snapshot", "Read passive installation and connected infrastructure inventory; optionally refresh enrolled host profiles.",
                      snapshot, {}, {"refresh_profiles": {"type": "boolean"}, "cursors": {"type": "object", "additionalProperties": {"type": "string"}}, "refresh_cursor": {"type": "string"}, "global_cursor": {"type": "string"}},
                      lambda args: set(args) <= {"refresh_profiles", "cursors", "refresh_cursor", "global_cursor"}
                      and type(args.get("refresh_profiles", False)) is bool
                      and isinstance(args.get("global_cursor", ""), str)
                      and isinstance(args.get("refresh_cursor", ""), str)
                      and (not args.get("refresh_cursor") or args.get("refresh_profiles", False))
                      and isinstance(args.get("cursors", {}), dict)
                      and all(isinstance(k, str) and isinstance(v, str) for k, v in args.get("cursors", {}).items())),)}
