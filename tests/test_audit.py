import json
import os
import resource
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from homelab_commander import audit as au
from homelab_commander.policy import parse_policy
from homelab_commander.server import Server
from homelab_commander.tools import Tool

ROOT = Path(__file__).resolve().parent.parent
INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
POLICY = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info"]}}})


class FailingSink:
    """Fails after `ok_events` successful emits."""

    def __init__(self, ok_events=0):
        self.ok_events, self.records = ok_events, []

    def emit(self, record):
        if len(self.records) >= self.ok_events:
            raise au.AuditError("boom")
        self.records.append(record)

    def close(self):
        pass


def make(sink, calls):
    tool = Tool("commander_info", "d", {"type": "object"}, lambda a: calls.append(a) or "ran")
    s = Server(POLICY, "alice", registry={"commander_info": tool}, audit=sink)
    s.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT})
    s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return s


def query(operation="core.commander_info", parameters=None):
    return {"name": "operation_query", "arguments": {
        "operation": operation, "parameters": {} if parameters is None else parameters,
    }}


def call(s, operation="core.commander_info", rid=1):
    return s.handle({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": query(operation)})


class SinkFailureTests(unittest.TestCase):
    def test_authorized_record_failure_blocks_handler(self):
        calls, sink = [], FailingSink(0)
        r = call(make(sink, calls))
        self.assertTrue(r["result"]["isError"])
        self.assertEqual(r["result"]["content"][0]["text"], "audit unavailable")
        self.assertEqual(calls, [])  # audit before action

    def test_completion_record_failure_withholds_result(self):
        calls, sink = [], FailingSink(1)  # "authorized" ok, "ok" fails
        s = make(sink, calls)
        r = call(s)
        self.assertTrue(r["result"]["isError"])
        self.assertNotIn("ran", json.dumps(r))
        self.assertEqual(len(calls), 1)  # the effect happened; no transaction is claimed
        self.assertEqual([x["outcome"] for x in sink.records], ["authorized"])

    def test_denial_stays_denial_when_sink_fails(self):
        calls, sink = [], FailingSink(0)
        s = make(sink, calls)
        r = call(s, "core.nope")
        self.assertEqual(r["result"]["content"][0]["text"], "tool not available")
        self.assertGreaterEqual(s.audit_failures, 1)
        self.assertEqual(calls, [])

    def test_sink_recovery_allows_later_calls(self):
        calls = []
        sink = FailingSink(0)
        s = make(sink, calls)
        self.assertTrue(call(s)["result"]["isError"])
        sink.ok_events = 10
        self.assertFalse(call(s)["result"]["isError"])
        self.assertEqual(len(calls), 1)

    def test_handler_exception_is_audited_as_error(self):
        sink = FailingSink(10)
        tool = Tool("commander_info", "d", {"type": "object"}, lambda a: 1 / 0)
        s = Server(POLICY, "alice", registry={"commander_info": tool}, audit=sink)
        s.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT})
        s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        call(s)
        self.assertEqual([x["outcome"] for x in sink.records], ["authorized", "error"])


class NoSinkTests(unittest.TestCase):
    def test_server_without_sink_never_runs_handlers(self):
        calls = []
        s = make(None, calls)
        r = call(s)
        self.assertEqual(r["result"]["content"][0]["text"], "audit unavailable")
        self.assertEqual(calls, [])


class FileSinkTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.path = os.path.join(self.td.name, "audit.jsonl")

    def lines(self):
        return [json.loads(l) for l in Path(self.path).read_text().splitlines()]

    def test_created_0600_with_structured_records(self):
        sink = au.FileSink(self.path)
        sink.emit({"event": "x", "outcome": "y"})
        sink.emit({"event": "x", "outcome": "z"})
        sink.close()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        a, b = self.lines()
        self.assertEqual((a["v"], a["seq"], b["seq"], a["run"]), (1, 1, 2, b["run"]))
        self.assertRegex(a["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_restart_appends_and_marks_new_run(self):
        for _ in range(2):
            s = au.FileSink(self.path)
            s.emit({"event": "server", "outcome": "start"})
            s.close()
        a, b = self.lines()
        self.assertNotEqual(a["run"], b["run"])
        self.assertEqual((a["seq"], b["seq"]), (1, 1))

    def test_unsafe_targets_refused(self):
        os.symlink(self.path + ".real", self.path)
        Path(self.path + ".real").write_text("")
        with self.assertRaises(au.AuditConfigError):
            au.FileSink(self.path)
        with self.assertRaises(au.AuditConfigError):
            au.FileSink(self.td.name)  # directory
        with self.assertRaises(au.AuditConfigError):
            au.FileSink(os.path.join(self.td.name, "missing", "a.jsonl"))
        loose = os.path.join(self.td.name, "loose.jsonl")
        Path(loose).write_text("")
        os.chmod(loose, 0o644)
        with self.assertRaises(au.AuditConfigError):
            au.FileSink(loose)

    def test_write_error_raises_and_next_record_starts_on_new_line(self):
        sink = au.FileSink(self.path)
        with mock.patch("os.write", side_effect=OSError(28, "full")):
            with self.assertRaises(au.AuditError):
                sink.emit({"event": "x", "outcome": "lost"})
        real = os.write
        with mock.patch("os.write", side_effect=lambda fd, d: real(fd, d[:10])):  # partial line
            with self.assertRaises(au.AuditError):
                sink.emit({"event": "x", "outcome": "partial"})
        sink.emit({"event": "x", "outcome": "after"})
        sink.close()
        raw = Path(self.path).read_text().splitlines()
        self.assertEqual(json.loads(raw[-1])["outcome"], "after")  # parseable despite the partial line
        with self.assertRaises(au.AuditError):
            sink.emit({"event": "x", "outcome": "closed"})

    def test_unterminated_last_line_is_separated_on_restart(self):
        Path(self.path).write_text('{"v":1,"half')
        os.chmod(self.path, 0o600)
        sink = au.FileSink(self.path)
        sink.emit({"event": "server", "outcome": "start"})
        sink.close()
        last = Path(self.path).read_text().splitlines()[-1]
        self.assertEqual(json.loads(last)["outcome"], "start")

    def test_fifo_is_refused_without_hanging(self):
        fifo = os.path.join(self.td.name, "fifo")
        os.mkfifo(fifo, 0o600)
        with self.assertRaises(au.AuditConfigError):
            au.FileSink(fifo)

    def test_new_file_fsyncs_parent_directory_and_failure_refuses(self):
        synced = []
        real = os.fsync
        with mock.patch("os.fsync", side_effect=lambda fd: (synced.append(stat.S_ISDIR(os.fstat(fd).st_mode)), real(fd))):
            au.FileSink(self.path).close()
        self.assertEqual(synced, [True])
        other = os.path.join(self.td.name, "b.jsonl")
        with mock.patch("os.fsync", side_effect=OSError(5, "io")):
            with self.assertRaises(au.AuditConfigError):
                au.FileSink(other)

    def test_restart_after_failed_dir_fsync_does_not_accept_file(self):
        other = os.path.join(self.td.name, "c.jsonl")
        with mock.patch("os.fsync", side_effect=OSError(5, "io")):
            for _ in range(2):  # first creates the file, second sees it as existing
                with self.assertRaises(au.AuditConfigError):
                    au.FileSink(other)
        self.assertTrue(os.path.exists(other))
        au.FileSink(other).close()  # accepted once the directory can be synced

    def test_fsync_failure_is_an_audit_error(self):
        sink = au.FileSink(self.path)
        with mock.patch("os.fsync", side_effect=OSError(5, "io")):
            with self.assertRaises(au.AuditError):
                sink.emit({"event": "x", "outcome": "y"})
        sink.close()


class EnvConfigTests(unittest.TestCase):
    def test_no_implicit_default(self):
        with self.assertRaises(au.AuditConfigError):
            au.sink_from_env({})

    def test_conflicting_or_malformed_settings(self):
        for env in (
            {"HOMELAB_COMMANDER_AUDIT_FILE": "/x", "HOMELAB_COMMANDER_AUDIT_STDERR": "1"},
            {"HOMELAB_COMMANDER_AUDIT_STDERR": "yes"},
        ):
            with self.assertRaises(au.AuditConfigError):
                au.sink_from_env(env)

    def test_stderr_requires_explicit_opt_in(self):
        self.assertIsInstance(au.sink_from_env({"HOMELAB_COMMANDER_AUDIT_STDERR": "1"}), au.StreamSink)


class RedactionTests(unittest.TestCase):
    def test_hostile_identity_never_written_raw(self):
        sink = FailingSink(10)
        s = Server(POLICY, 'al"ice\nINJECT sk-SECRET', audit=sink)
        s._audit("tools/call", "-", "denied")
        self.assertEqual(sink.records[0]["identity"], au.AUDIT_BAD_IDENTITY)
        self.assertNotIn("SECRET", json.dumps(sink.records))

    def test_records_contain_only_fixed_fields(self):
        sink = FailingSink(10)
        s = make(sink, [])
        s.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                  "params": query(parameters={"k": "hunter2"})})
        call(s)
        for r in sink.records:
            fields = {"event", "identity", "tool", "outcome"}
            if r["outcome"] == "invalid-arguments":
                fields.add("error_code")
                self.assertEqual(r["error_code"], "-t/CORE/004")
            self.assertEqual(set(r), fields)
        self.assertNotIn("hunter2", json.dumps(sink.records))

    def test_file_output_is_ascii_single_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a")
            sink = au.FileSink(p)
            sink.emit({"event": "e", "outcome": "ü\n"})
            sink.close()
            raw = Path(p).read_bytes()
            self.assertEqual(raw.count(b"\n"), 1)
            raw.decode("ascii")


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.path = os.path.join(self.td.name, "audit.jsonl")

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
        env.update(PYTHONPATH=str(ROOT / "src"),
                   HOMELAB_COMMANDER_POLICY=str(ROOT / "examples" / "policy.example.json"),
                   HOMELAB_COMMANDER_IDENTITY="example-client", **extra)
        return env

    @staticmethod
    def session(calls=1):
        msgs = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT},
                {"jsonrpc": "2.0", "method": "notifications/initialized"}]
        msgs += [{"jsonrpc": "2.0", "id": i + 1, "method": "tools/call",
                  "params": query()} for i in range(calls)]
        return "".join(json.dumps(m) + "\n" for m in msgs)

    def run_proc(self, env, data, **kw):
        return subprocess.run([sys.executable, "-m", "homelab_commander.server"], input=data,
                              capture_output=True, text=True, env=env, timeout=20, **kw)

    def test_refuses_start_without_sink(self):
        p = self.run_proc(self.env(), self.session())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, "")
        self.assertIn("no audit sink", p.stderr)

    def test_refuses_start_with_unusable_sink(self):
        bad = os.path.join(self.td.name, "nodir", "a.jsonl")
        p = self.run_proc(self.env(HOMELAB_COMMANDER_AUDIT_FILE=bad), self.session())
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, "")

    def test_file_sink_end_to_end_and_restart(self):
        env = self.env(HOMELAB_COMMANDER_AUDIT_FILE=self.path)
        for _ in range(2):
            p = self.run_proc(env, self.session())
            self.assertEqual(p.returncode, 0)
            self.assertEqual(p.stderr, "")  # nothing volatile on stderr
            self.assertFalse(json.loads(p.stdout.splitlines()[1])["result"]["isError"])
        recs = [json.loads(l) for l in Path(self.path).read_text().splitlines()]
        self.assertEqual([r["outcome"] for r in recs], ["start", "authorized", "ok", "stop"] * 2)
        self.assertEqual(len({r["run"] for r in recs}), 2)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_sink_failure_in_running_process_blocks_calls(self):
        # RLIMIT_FSIZE makes writes fail once the file reaches the limit (EFBIG).
        def limit():
            resource.setrlimit(resource.RLIMIT_FSIZE, (400, 400))

        env = self.env(HOMELAB_COMMANDER_AUDIT_FILE=self.path)
        p = self.run_proc(env, self.session(calls=4), preexec_fn=limit)
        self.assertEqual(p.returncode, 0)
        results = [json.loads(l)["result"] for l in p.stdout.splitlines()[1:]]
        self.assertTrue(results[-1]["isError"])
        self.assertEqual(results[-1]["content"][0]["text"], "audit unavailable")
        self.assertTrue(all(r["isError"] is False for r in results if r["content"][0]["text"] != "audit unavailable"))
        self.assertIn("audit write failed", p.stderr)
        self.assertLessEqual(os.path.getsize(self.path), 400)
        for line in Path(self.path).read_text().splitlines():
            try:
                json.loads(line)
            except ValueError:
                pass  # a partial trailing line is tolerated; it is never mistaken for a record

    def test_hostile_identity_env_denied_and_not_logged_raw(self):
        env = self.env(HOMELAB_COMMANDER_AUDIT_FILE=self.path)
        env["HOMELAB_COMMANDER_IDENTITY"] = 'example-client"\nINJECT'
        p = self.run_proc(env, self.session())
        self.assertTrue(json.loads(p.stdout.splitlines()[1])["result"]["isError"])  # policy denies
        text = Path(self.path).read_text()
        self.assertNotIn("INJECT", text)
        self.assertEqual({json.loads(l)["identity"] for l in text.splitlines()}, {au.AUDIT_BAD_IDENTITY})


if __name__ == "__main__":
    unittest.main()
