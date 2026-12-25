"""External MCP interoperability for empty notification acknowledgments."""
import io
import unittest
from unittest.mock import patch

from homelab_commander.external_mcp import _Client, RestError


def response(status, data=b""):
    result = io.BytesIO(data)
    result.status = status
    result.headers = {"Content-Type": "application/json"}
    return result


class McpNotificationAckTest(unittest.TestCase):
    def test_initialized_with_accepted_or_no_content(self):
        for status in (202, 204):
            with self.subTest(status=status):
                c = _Client({"url": "https://peer.example.invalid/mcp", "auth": "none"})
                with patch.object(c.opener, "open", side_effect=[
                    response(200, b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{}}}'),
                    response(status),
                    response(200, b'{"jsonrpc":"2.0","id":3,"result":{"tools":[]}}'),
                ]):
                    self.assertEqual(c.run("tools/list", {}), {"tools": []})

    def test_no_content_does_not_confirm_a_request_with_id(self):
        c = _Client({"url": "https://peer.example.invalid/mcp", "auth": "none"})
        with patch.object(c.opener, "open", return_value=response(204)):
            with self.assertRaises(RestError):
                c._post("tools/list", {})
