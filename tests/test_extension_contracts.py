"""Existing generic extension discovery and lifecycle contracts, without external packages."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from homelab_commander import extensions
from homelab_commander.api_tools import api_tools
from homelab_commander.tools import Tool


def point(name, module):
    return SimpleNamespace(name=name, load=lambda: module)


class ExtensionContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_order_and_read_operation_shapes_reach_existing_registry(self):
        order = []

        def plugin(name):
            def read_operations(env):
                order.append((name, env))
                return {"fixture": ((name, "Read fixture", lambda: {"name": name},
                                     {}, {}, lambda args: not args),)}
            return SimpleNamespace(read_operations=read_operations)

        env = {"FIXTURE": "value"}
        providers = {}
        with patch.object(extensions, "entry_points", return_value=(
                point("z", plugin("z")), point("a", plugin("a")))) as discover:
            extensions.add_read_operations(env, providers)
        discover.assert_called_once_with(group=extensions.GROUP)
        self.assertEqual(order, [("a", env), ("z", env)])
        registered = {t.name: t for t in api_tools(Tool, providers)}
        self.assertNotIn("api_write", registered)
        read = registered["api_read"]
        self.assertEqual([row[1] for row in read.operation_descriptors], ["a", "z"])
        args = {"provider": "fixture", "resource": "z", "parameters": {}}
        self.assertTrue(read.validate_arguments(args))
        self.assertEqual(read.handler(args), '{"name": "z"}')

    async def test_duplicate_existing_write_or_extension_read_is_rejected(self):
        duplicate = SimpleNamespace(read_operations=lambda _: {"fixture": (("existing",),)})
        with patch.object(extensions, "entry_points", return_value=(point("fixture", duplicate),)):
            for mode in ("read", "write"):
                providers = {"fixture": {mode: (("existing",),)}}
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "duplicate extension operation"):
                    extensions.add_read_operations({}, providers)
                self.assertEqual(providers, {"fixture": {mode: (("existing",),)}})

    async def test_background_tasks_cancel_and_wait_when_lifecycle_raises(self):
        entered = asyncio.Event()
        closed = asyncio.Event()
        calls = []

        async def watch():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        def start(env, client):
            calls.append((env, client))
            return asyncio.create_task(watch())

        env, client = {}, object()
        task_plugin = SimpleNamespace(start=start)
        noop = SimpleNamespace(start=lambda *_: None)
        with patch.object(extensions, "entry_points", return_value=(
                point("a", task_plugin), point("b", noop))):
            with self.assertRaisesRegex(RuntimeError, "lifecycle fixture"):
                async with extensions.background_tasks(env, client):
                    await entered.wait()
                    raise RuntimeError("lifecycle fixture")
        self.assertEqual(calls, [(env, client)])
        self.assertTrue(closed.is_set())
