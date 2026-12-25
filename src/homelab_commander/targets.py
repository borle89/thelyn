"""Named targets and request-local target selection for Thelyn adapters."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
from types import MappingProxyType


class TargetConfigError(ValueError):
    """Fixed, non-secret configuration diagnostics."""


_selected = ContextVar("commander_selected_targets", default=MappingProxyType({}))


def current_target(service: str):
    """Return only the configured settings selected for this service and invocation."""
    return _selected.get().get(service)


@contextmanager
def target_context(service: str, target: Mapping):
    """Never use process-wide environment overrides to route an invocation."""
    saved = _selected.set({**_selected.get(), service: MappingProxyType(dict(target))})
    try:
        yield
    finally:
        _selected.reset(saved)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TargetConfigError("duplicate configured key")
        result[key] = value
    return result


def load_target_map(path: str) -> dict:
    """Load an operator-owned JSON map without imposing a fixed target count."""
    fd = -1
    try:
        fd = os.open(Path(path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise TargetConfigError("protected target configuration rejected")
        with os.fdopen(fd, "r", encoding="utf-8") as file:
            fd = -1
            targets = json.load(file, object_pairs_hook=_unique_pairs)
        if not isinstance(targets, dict) or any(
            not label or not label.strip() or label != label.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in label)
            or not isinstance(settings, dict) for label, settings in targets.items()
        ):
            raise TargetConfigError("invalid configured targets")
        return targets
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise TargetConfigError("invalid protected target configuration") from None
    finally:
        if fd >= 0:
            os.close(fd)


def select_target(targets: Mapping, arguments: Mapping):
    if "target" in arguments:
        name = arguments["target"]
        if isinstance(name, str) and name in targets:
            return targets[name]
        raise TargetConfigError("target is not configured")
    if len(targets) == 1:
        return next(iter(targets.values()))
    raise TargetConfigError("select one configured target")


def target_tool(tool, service: str, targets: Mapping):
    """Bind the existing handler/validator to a named backend, not a new tool."""
    schema = dict(tool.input_schema)
    properties = dict(schema.get("properties", {}))
    if "target" in properties or not targets:
        raise TargetConfigError("invalid tool target registration")
    properties["target"] = {"type": "string", "enum": sorted(targets)}
    schema["properties"] = properties
    if len(targets) > 1:
        schema["required"] = [*schema.get("required", []), "target"]

    def remaining(args):
        return {key: value for key, value in args.items() if key != "target"}

    def validate(args):
        try:
            select_target(targets, args)
        except TargetConfigError:
            return False
        rest = remaining(args)
        return tool.validate_arguments(rest) if tool.validate_arguments is not None else not rest

    def invoke(args):
        with target_context(service, select_target(targets, args)):
            return tool.handler(remaining(args))

    return replace(tool, input_schema=schema, handler=invoke, validate_arguments=validate)


def target_operations(operations, service: str, targets: Mapping):
    """Attach the same explicit selector to each resource of a generic API provider."""
    result = {}
    for mode, entries in operations.items():
        updated = []
        for name, description, fn, required, optional, validate in entries:
            if "target" in required or "target" in optional:
                raise TargetConfigError("invalid API target registration")
            parameter = {"type": "string", "enum": sorted(targets)}

            def chosen(args, inner=validate):
                try:
                    select_target(targets, args)
                except TargetConfigError:
                    return False
                return inner({key: value for key, value in args.items() if key != "target"})

            def invoke(_fn=fn, **kwargs):
                selected = select_target(targets, kwargs)
                kwargs.pop("target", None)
                with target_context(service, selected):
                    return _fn(**kwargs)

            mandatory = {**required, "target": parameter} if len(targets) > 1 else required
            extra = optional if len(targets) > 1 else {**optional, "target": parameter}
            updated.append((name, description, invoke, mandatory, extra, chosen))
        result[mode] = tuple(updated)
    return result
