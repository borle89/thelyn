"""Lifecycle and read-operation hooks from separately installed Thelyn packages."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import entry_points


GROUP = "homelab_commander.extensions"


def _extensions():
    for item in sorted(entry_points(group=GROUP), key=lambda ep: ep.name):
        yield item.load()


def add_read_operations(environ, providers):
    """Add providers from installed packages; an extension cannot replace a core action."""
    for module in _extensions():
        hook = getattr(module, "read_operations", None)
        if hook is None:
            continue
        for provider, operations in hook(environ).items():
            current = providers.setdefault(provider, {})
            used = {row[0] for rows in current.values() for row in rows}
            for row in operations:
                if row[0] in used:
                    raise ValueError(f"duplicate extension operation: {provider}.{row[0]}")
                used.add(row[0])
            current["read"] = (*current.get("read", ()), *operations)


@asynccontextmanager
async def background_tasks(environ, client):
    """Run optional installed extensions under the existing HTTP lifecycle."""
    tasks = []
    try:
        for module in _extensions():
            hook = getattr(module, "start", None)
            if hook is not None:
                task = hook(environ, client)
                if task is not None:
                    tasks.append(task)
        yield
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
