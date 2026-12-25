import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from homelab_commander import extensions


class ExtensionTest(unittest.IsolatedAsyncioTestCase):
    async def test_uninstalled_package_changes_nothing(self):
        providers = {"monitoring": {"read": (("events",),)}}
        with patch.object(extensions, "entry_points", return_value=()):
            extensions.add_read_operations({}, providers)
            async with extensions.background_tasks({}, None):
                self.assertEqual(providers, {"monitoring": {"read": (("events",),)}})

    async def test_read_hook_preserves_core_and_background_task_closes(self):
        events = []
        async def watch():
            try:
                await asyncio.Event().wait()
            finally:
                events.append("closed")
        plug = SimpleNamespace(read_operations=lambda _: {"monitoring": (("extra",),)},
                              start=lambda env, client: asyncio.create_task(watch()))
        point = SimpleNamespace(name="fixture", load=lambda: plug)
        providers = {"monitoring": {"read": (("events",),)}}
        with patch.object(extensions, "entry_points", return_value=(point,)):
            extensions.add_read_operations({}, providers)
            self.assertEqual(providers["monitoring"]["read"], (("events",), ("extra",)))
            with self.assertRaises(ValueError):
                extensions.add_read_operations({}, providers)
            async with extensions.background_tasks({}, None):
                await asyncio.sleep(0)
        self.assertEqual(events, ["closed"])
