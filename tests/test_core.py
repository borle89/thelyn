import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from homelab_commander.policy import EMPTY_POLICY, PolicyError, load_policy, parse_policy
from homelab_commander import server as srv
from homelab_commander import audit as _au
from homelab_commander.server import Server as _Server
from homelab_commander.tools import Tool

ROOT = Path(__file__).resolve().parent.parent
ALLOW = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info"]}}})


PUBLIC_TOOLS = {
    "operation_discover", "operation_query", "operation_execute",
    "operation_job", "operation_transfer", "operation_configure",
}


def query(operation="core.commander_info", parameters=None):
    return {"name": "operation_query", "arguments": {
        "operation": operation, "parameters": {} if parameters is None else parameters,
    }}


def discover(server):
    result = rpc(server, "tools/call", {"name": "operation_discover", "arguments": {}})["result"]
    return json.loads(result["content"][0]["text"])["operations"]


def rpc(server, method, params=None, rid=1):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return server.handle(msg)


def Server(*args, audit=None, **kw):
    """Tests that do not examine the audit use an explicit discard sink."""
    return _Server(*args, audit=_au.DiscardSink() if audit is None else audit, **kw)


INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}


def ready(server):
    """Perform the real MCP handshake and return the server."""
    assert "result" in rpc(server, "initialize", INIT)
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    return server


class PolicyTests(unittest.TestCase):
    def test_default_is_deny_all(self):
        self.assertFalse(EMPTY_POLICY.allows("alice", "commander_info"))
        self.assertEqual(load_policy(None), EMPTY_POLICY)

    def test_missing_identity_denied(self):
        self.assertFalse(ALLOW.allows(None, "commander_info"))
        self.assertFalse(ALLOW.allows("", "commander_info"))

    def test_other_identity_and_tool_denied(self):
        self.assertFalse(ALLOW.allows("bob", "commander_info"))
        self.assertFalse(ALLOW.allows("alice", "other"))

    def test_wildcard_and_malformed_rejected(self):
        for bad in (
            [],
            {"version": 2},
            {"version": 1, "extra": 1},
            {"version": 1, "identities": {"a": {"tools": ["*"]}}},
            {"version": 1, "identities": {"a": {"tools": "x"}}},
            {"version": 1, "identities": {"a": {"tools": [], "admin": True}}},
        ):
            with self.assertRaises(PolicyError):
                parse_policy(bad)

    def test_unreadable_or_invalid_file_raises(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "p.json"
            with self.assertRaises(PolicyError):
                load_policy(str(p))
            p.write_text("{not json")
            with self.assertRaises(PolicyError):
                load_policy(str(p))
            p.write_text(json.dumps({"version": 1, "identities": {"a": {"tools": ["commander_info"]}}}))
            self.assertTrue(load_policy(str(p)).allows("a", "commander_info"))


class ServerTests(unittest.TestCase):
    def test_initialize(self):
        r = rpc(Server(), "initialize", INIT)
        self.assertEqual(r["result"]["serverInfo"]["name"], "homelab-commander")
        self.assertIn("tools", r["result"]["capabilities"])

    def test_empty_default_discovers_no_operations_and_denies_calls(self):
        s = ready(Server(identity="alice"))
        self.assertEqual({t["name"] for t in rpc(s, "tools/list")["result"]["tools"]}, PUBLIC_TOOLS)
        self.assertEqual(discover(s), [])
        r = rpc(s, "tools/call", query())
        self.assertTrue(r["result"]["isError"])

    def test_allowed_identity_lists_and_calls(self):
        s = ready(Server(ALLOW, "alice"))
        names = [t["name"] for t in rpc(s, "tools/list")["result"]["tools"]]
        self.assertEqual(set(names), PUBLIC_TOOLS)
        self.assertEqual(len(names), 6)
        self.assertEqual([o["id"] for o in discover(s)], ["core.commander_info"])
        r = rpc(s, "tools/call", query())
        self.assertFalse(r["result"]["isError"])
        self.assertIn("homelab-commander", r["result"]["content"][0]["text"])

    def test_unauthorized_identity_denied_without_existence_oracle(self):
        s = ready(Server(ALLOW, "bob"))
        a = rpc(s, "tools/call", query())["result"]
        b = rpc(s, "tools/call", query("core.does_not_exist"))["result"]
        self.assertEqual(a, b)
        self.assertTrue(a["isError"])

    def test_no_identity_denied(self):
        r = rpc(ready(Server(ALLOW, None)), "tools/call", query())
        self.assertTrue(r["result"]["isError"])

    def test_arguments_rejected(self):
        r = rpc(ready(Server(ALLOW, "alice")), "tools/call", query(parameters={"x": 1}))
        self.assertTrue(r["result"]["isError"])

    def test_bad_params_and_methods(self):
        s = ready(Server(ALLOW, "alice"))
        self.assertEqual(rpc(s, "tools/call", {"name": 5})["error"]["code"], -32602)
        self.assertEqual(rpc(s, "nope")["error"]["code"], -32601)
        self.assertEqual(s.handle([1])["error"]["code"], -32600)
        self.assertIsNone(s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_audit_has_no_arguments(self):
        buf = io.StringIO()
        s = ready(Server(ALLOW, "alice", audit=buf))
        rpc(s, "tools/call", query(parameters={"secret": "hunter2"}))
        rpc(s, "tools/call", query())
        out = buf.getvalue()
        self.assertNotIn("hunter2", out)
        self.assertEqual([json.loads(l)["outcome"] for l in out.splitlines()], ["invalid-arguments", "authorized", "ok"])

    def test_serve_parse_error_and_roundtrip(self):
        s = Server(ALLOW, "alice")
        out = io.StringIO()
        s.serve(io.StringIO('garbage\n{"jsonrpc":"2.0","id":1,"method":"ping"}\n'), out)
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["result"], {})


class ProcessTests(unittest.TestCase):
    def run_server(self, env_extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
        env.update({"HOMELAB_COMMANDER_AUDIT_STDERR": "1"}, **env_extra, PYTHONPATH=str(ROOT / "src"))
        req = (
            json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT}) + "\n"
            + '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            + '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
            + '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"operation_discover"}}\n'
        )
        return subprocess.run(
            [sys.executable, "-m", "homelab_commander.server"],
            input=req, capture_output=True, text=True, env=env, timeout=20,
        )

    def test_fresh_local_start_discovers_builtin_operations_only(self):
        p = self.run_server({})
        self.assertEqual(p.returncode, 0)
        listing, catalog = (json.loads(item)["result"] for item in p.stdout.splitlines()[-2:])
        names = [tool["name"] for tool in listing["tools"]]
        self.assertEqual(set(names), PUBLIC_TOOLS)
        self.assertEqual(len(names), 6)
        entries = json.loads(catalog["content"][0]["text"])["operations"]
        self.assertEqual({entry["id"] for entry in entries},
                         {"core.commander_info", "core.commander_error_lookup", "core.commander_owned_files", "diagnosis.commander",
                          "release-check.status", "release-check.refresh"})

    def test_example_policy_works(self):
        p = self.run_server({
            "HOMELAB_COMMANDER_POLICY": str(ROOT / "examples" / "policy.example.json"),
            "HOMELAB_COMMANDER_IDENTITY": "example-client",
        })
        self.assertEqual(p.returncode, 0)
        listing, catalog = (json.loads(item)["result"] for item in p.stdout.splitlines()[-2:])
        names = [tool["name"] for tool in listing["tools"]]
        self.assertEqual(set(names), PUBLIC_TOOLS)
        self.assertEqual(len(names), 6)
        entries = json.loads(catalog["content"][0]["text"])["operations"]
        self.assertEqual([entry["id"] for entry in entries], ["core.commander_info"])

    def test_broken_policy_refuses_start(self):
        p = self.run_server({"HOMELAB_COMMANDER_POLICY": "/nonexistent/policy.json"})
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, "")

    def test_invalid_utf8_does_not_crash_server(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
        env.update(PYTHONPATH=str(ROOT / "src"), HOMELAB_COMMANDER_AUDIT_STDERR="1")
        p = subprocess.run(
            [sys.executable, "-m", "homelab_commander.server"],
            input=b'\xff\xfe\n{"jsonrpc":"2.0","id":1,"method":"ping"}\n',
            capture_output=True, env=env, timeout=20,
        )
        self.assertEqual(p.returncode, 0)
        lines = [json.loads(l) for l in p.stdout.decode().splitlines()]
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["result"], {})

    def test_invalid_utf8_inside_authorized_call_not_executed(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
        env.update(
            PYTHONPATH=str(ROOT / "src"),
            HOMELAB_COMMANDER_POLICY=str(ROOT / "examples" / "policy.example.json"),
            HOMELAB_COMMANDER_IDENTITY="example-client",
            HOMELAB_COMMANDER_AUDIT_STDERR="1",
        )
        data = (
            json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT}).encode() + b"\n"
            + b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            + b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"operation_query","arguments":{"operation":"core.commander_info","parameters":{"x":"\xff"}}}}\n'
            + b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"operation_query","arguments":{"operation":"core.commander_info","parameters":{}}}}\n'
        )
        p = subprocess.run([sys.executable, "-m", "homelab_commander.server"], input=data,
                           capture_output=True, env=env, timeout=20)
        lines = [json.loads(l) for l in p.stdout.decode().splitlines()]
        self.assertEqual(lines[1]["error"]["code"], -32700)
        self.assertFalse(lines[2]["result"]["isError"])  # server recovered
        audit = [json.loads(l)["outcome"] for l in p.stderr.decode().splitlines()]
        self.assertEqual(audit, ["start", "parse-error", "authorized", "ok", "stop"])  # handler ran only for the valid call


class LifecycleTests(unittest.TestCase):
    def test_tools_require_completed_handshake(self):
        s = Server(ALLOW, "alice")
        self.assertEqual(rpc(s, "tools/list")["error"]["code"], -32002)
        self.assertEqual(rpc(s, "tools/call", query())["error"]["code"], -32002)
        rpc(s, "initialize", INIT)
        self.assertEqual(rpc(s, "tools/list")["error"]["code"], -32002)  # initialized not yet sent
        s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertNotIn("error", rpc(s, "tools/list"))

    def test_initialized_without_initialize_does_not_open(self):
        s = Server(ALLOW, "alice")
        s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(rpc(s, "tools/list")["error"]["code"], -32002)

    def test_ping_allowed_before_init(self):
        self.assertEqual(rpc(Server(), "ping")["result"], {})

    def test_initialize_validation(self):
        bad = [
            None, {}, {**INIT, "protocolVersion": 1}, {**INIT, "capabilities": []},
            {**INIT, "clientInfo": "x"}, {**INIT, "clientInfo": {"name": "t"}},
            {**INIT, "clientInfo": {"name": 1, "version": "1"}},
        ]
        for params in bad:
            s = Server(ALLOW, "alice")
            self.assertEqual(rpc(s, "initialize", params)["error"]["code"], -32602, params)
            self.assertEqual(rpc(s, "tools/list")["error"]["code"], -32002)

    def test_second_initialize_rejected(self):
        s = ready(Server(ALLOW, "alice"))
        self.assertEqual(rpc(s, "initialize", INIT)["error"]["code"], -32600)

    def test_version_negotiation_answers_supported_version(self):
        r = rpc(Server(), "initialize", {**INIT, "protocolVersion": "1999-01-01"})
        self.assertEqual(r["result"]["protocolVersion"], srv.PROTOCOL_VERSION)

    def test_non_object_params_rejected(self):
        s = ready(Server(ALLOW, "alice"))
        for params in ([], [1], "x", 0, None, False):
            r = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params})
            self.assertEqual(r["error"]["code"], -32602, params)

    def test_invalid_id_types_rejected(self):
        s = ready(Server(ALLOW, "alice"))
        for rid in (None, True, 1.5, [], {}):
            r = s.handle({"jsonrpc": "2.0", "id": rid, "method": "ping"})
            self.assertEqual(r["error"]["code"], -32600, rid)
            self.assertIsNone(r["id"])


class DispatchAuditTests(unittest.TestCase):
    def spy_server(self, audit=None):
        calls = []
        tool = Tool("commander_info", "d", {"type": "object"}, lambda a: calls.append(a) or "ran")
        policy = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info"]}}})
        return ready(Server(policy, "alice", registry={"commander_info": tool}, audit=audit)), calls

    def test_tools_call_notification_never_runs_handler(self):
        buf = io.StringIO()
        s, calls = self.spy_server(buf)
        for extra in ({}, {"params": {"name": "operation_query"}}, {"params": query()}):
            self.assertIsNone(s.handle({"jsonrpc": "2.0", "method": "tools/call", **extra}))
        self.assertEqual(calls, [])
        self.assertEqual({json.loads(l)["outcome"] for l in buf.getvalue().splitlines()}, {"rejected-notification"})
        # control: the same call with an id does run it
        self.assertFalse(rpc(s, "tools/call", query())["result"]["isError"])
        self.assertEqual(len(calls), 1)

    def test_tools_call_before_init_never_runs_handler(self):
        calls = []
        tool = Tool("commander_info", "d", {"type": "object"}, lambda a: calls.append(a) or "ran")
        policy = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info"]}}})
        s = Server(policy, "alice", registry={"commander_info": tool})
        rpc(s, "tools/call", query())
        self.assertEqual(calls, [])

    def test_invalid_and_denied_calls_audited_without_client_content(self):
        buf = io.StringIO()
        s, _ = self.spy_server(buf)
        secret = "sk-SECRET\nINJECT" + "A" * 5000
        rpc(s, "tools/call", {"name": secret})
        rpc(s, "tools/call", {"name": 5, "arguments": {"k": secret}})
        rpc(s, "tools/call", {"name": "operation_query", "arguments": []})
        s.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": []})
        out = buf.getvalue()
        self.assertNotIn("SECRET", out)
        self.assertLess(len(out), 1000)
        recs = [json.loads(l) for l in out.splitlines()]
        self.assertEqual(
            [(r["tool"], r["outcome"]) for r in recs],
            [("<unregistered>", "denied"), ("<invalid>", "invalid-params"),
             ("<invalid>", "invalid-params"), ("<invalid>", "invalid-params")],
        )

    def test_denied_unknown_and_unauthorized_responses_identical(self):
        s, _ = self.spy_server()
        s2 = ready(Server(ALLOW, "bob"))
        self.assertEqual(
            rpc(s, "tools/call", query("core.nope"))["result"],
            rpc(s2, "tools/call", query())["result"],
        )


class _SpyIn:
    """Text stream spy: records readline limits and the largest chunk handed out."""

    def __init__(self, data):
        self.buf = io.StringIO(data)
        self.limits = []
        self.max_chunk = 0

    def readline(self, limit=-1):
        self.limits.append(limit)
        chunk = self.buf.readline(limit)
        self.max_chunk = max(self.max_chunk, len(chunk))
        return chunk


class InputBoundTests(unittest.TestCase):
    PING = '{"jsonrpc":"2.0","id":1,"method":"ping"}\n'

    def serve(self, data, audit=None):
        spy, out = _SpyIn(data), io.StringIO()
        Server(ALLOW, "alice", audit=audit).serve(spy, out)
        return spy, [json.loads(l) for l in out.getvalue().splitlines()]

    def test_oversized_line_bounded_and_recovers(self):
        buf = io.StringIO()
        spy, out = self.serve("x" * (srv.MAX_LINE_BYTES * 3) + "\n" + self.PING, buf)
        self.assertEqual(out[0]["error"]["code"], -32600)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[1]["result"], {})
        self.assertNotIn(-1, spy.limits)
        self.assertLessEqual(spy.max_chunk, srv.MAX_LINE_BYTES + 1)
        self.assertEqual(json.loads(buf.getvalue())["outcome"], "too-large")

    def test_oversized_line_without_newline_at_eof(self):
        spy, out = self.serve("y" * (srv.MAX_LINE_BYTES + 50))
        self.assertEqual([o["error"]["code"] for o in out], [-32600])
        self.assertLessEqual(spy.max_chunk, srv.MAX_LINE_BYTES + 1)

    def test_multibyte_line_over_byte_limit_rejected(self):
        line = "\u00e4" * (srv.MAX_LINE_BYTES // 2 + 10)  # fewer chars than limit, more bytes
        _, out = self.serve(line + "\n" + self.PING)
        self.assertEqual(out[0]["error"]["code"], -32600)
        self.assertEqual(out[1]["result"], {})

    def test_limit_sized_line_accepted(self):
        pad = srv.MAX_LINE_BYTES - len(self.PING.rstrip())
        line = '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"p":"' + "a" * (pad - 54 + 0) + '"}}'
        line = line[: srv.MAX_LINE_BYTES]
        self.assertLessEqual(len(line), srv.MAX_LINE_BYTES)
        _, out = self.serve(line + "\n")
        self.assertTrue(out)  # answered (result or parse error), not 'too large'
        self.assertNotEqual(out[0].get("error", {}).get("message"), "request too large")

    def test_incomplete_final_line_not_executed(self):
        calls = []
        tool = Tool("commander_info", "d", {"type": "object"}, lambda a: calls.append(a) or "ran")
        policy = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info"]}}})
        s = ready(Server(policy, "alice", registry={"commander_info": tool}))
        out = io.StringIO()
        s.serve(io.StringIO('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"operation_query","arguments":{"operation":"core.commander_info","parameters":{}}}}'), out)
        self.assertEqual(calls, [])
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], -32700)

    def test_deeply_nested_json_is_parse_error_not_crash(self):
        _, out = self.serve("[" * 200000 + "\n" + self.PING)
        self.assertEqual(out[0]["error"]["code"], -32700)
        self.assertEqual(out[1]["result"], {})


if __name__ == "__main__":
    unittest.main()
