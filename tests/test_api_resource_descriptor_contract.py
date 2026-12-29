"""The internal API resource record must preserve the provider tuple contract."""
import json
import unittest

from homelab_commander.api_tools import api_tools
from homelab_commander.tools import Tool


class APIResourceDescriptorContractTests(unittest.TestCase):
    def test_catalog_validator_dispatch_and_operation_schema_agree(self):
        calls = []
        required = {"target": {"type": "string"}}
        optional = {"limit": {"type": "integer"}}

        def valid(args):
            return args.get("target") == "fixture" and set(args) <= {"target", "limit"}

        def handler(**kwargs):
            calls.append(kwargs)
            return {"value": kwargs.get("limit", 1)}

        tools = {t.name: t for t in api_tools(Tool, {"fixture": {
            "read": [("sample", "Read fixture", handler, required, optional, valid)]
        }})}
        catalog, read = tools["api_catalog"], tools["api_read"]
        expected_schema = {"type": "object", "properties": {**required, **optional},
                           "required": ["target"], "additionalProperties": False}
        projection = json.loads(catalog.handler({"provider": "fixture"}))
        self.assertEqual(projection["providers"]["fixture"]["read"]["sample"],
                         {"description": "Read fixture", "parameters": expected_schema})
        self.assertEqual(read.operation_descriptors,
                         (("fixture", "sample", "Read fixture", expected_schema),))
        args = {"provider": "fixture", "resource": "sample",
                "parameters": {"target": "fixture", "limit": 4}}
        self.assertTrue(read.validate_arguments(args))
        self.assertFalse(read.validate_arguments({**args, "resource": "missing"}))
        self.assertFalse(read.validate_arguments({**args, "parameters": {"target": "other"}}))
        self.assertEqual(calls, [])
        self.assertEqual(json.loads(read.handler(args)), {"value": 4})
        self.assertEqual(calls, [args["parameters"]])
