import io
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

from homelab_commander import approval_service as svc
from homelab_commander import approvals as ap
from homelab_commander.audit import AuditError
from homelab_commander.policy import parse_policy
from homelab_commander.server import Server
from homelab_commander.tools import Tool

INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
ACTION = "docker_start_container"
OPERATION = f"docker.{ACTION}"
POLICY = parse_policy({"version": 1, "identities": {"alice": {"tools": [ACTION]}, "bob": {"tools": [ACTION]}}})
ARGS = {"target": "x", "n": 1}


class Sink:
    def __init__(self, fail_at=None):
        self.records, self.fail_at = [], fail_at

    def emit(self, record):
        if self.fail_at is not None and len(self.records) >= self.fail_at:
            raise AuditError("boom")
        self.records.append(record)

    def close(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.anchor_dir = os.path.join(self.tmp, "anchor")
        for d in (self.state, self.anchor_dir):
            os.mkdir(d, 0o700)
        self.now = 1_000_000.0
        ap.init_state(self.state, self.anchor_dir)
        self.store = self.open_store()
        self.calls = []

    @property
    def ledger(self):
        return os.path.join(self.state, ap.LEDGER_NAME)

    @property
    def grants(self):
        return os.path.join(self.state, ap.GRANTS_NAME)

    @property
    def anchor(self):
        return os.path.join(self.anchor_dir, ap.ANCHOR_NAME)

    @property
    def epoch(self):
        return ap.load_grants_doc(self.grants)[0]

    def header(self):
        return ap._header(self.epoch)

    def open_store(self):
        return ap.ApprovalStore(self.state, self.anchor_dir, clock=lambda: self.now)

    def issue(self, principal="alice", action=ACTION, cls="write", args=ARGS, ttl=60):
        return ap.issue_grant(self.state, self.anchor_dir, principal=principal, action=action, approval_class=cls, args=args, ttl_seconds=ttl, now=self.now)

    def server(self, identity="alice", sink=None, cls="write", store="default", read_only=False):
        tool = Tool(ACTION, "d", {"type": "object", "properties": {"target": {}}}, lambda a: self.calls.append(a) or "ran", read_only=read_only, approval_class=cls)
        self.sink = sink or Sink()
        s = Server(POLICY, identity, registry={ACTION: tool}, audit=self.sink, approvals=self.store if store == "default" else store)
        s.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT})
        s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return s

    @staticmethod
    def call(s, args=ARGS, rid=1, route="operation_execute"):
        return s.handle({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {
            "name": route,
            "arguments": {"operation": OPERATION, "parameters": args}}})["result"]

    def outcomes(self):
        return [r["outcome"] for r in self.sink.records]

    def ledger_lines(self):
        with open(self.ledger, "rb") as f:
            return f.read().split(b"\n")[:-1]

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def write(self, path, data):
        with open(path, "wb") as f:
            f.write(data)


class ContractTests(Base):
    def test_matching_grant_runs_once_then_replay_denied(self):
        g = self.issue()
        s = self.server()
        r = self.call(s)
        self.assertFalse(r["isError"])
        self.assertEqual(self.calls, [ARGS])
        self.assertEqual(self.outcomes(), ["authorized", "approval-consumed", "ok"])
        self.assertEqual({r.get("grant") for r in self.sink.records}, {g.id})
        self.assertEqual(len({r["call"] for r in self.sink.records}), 1)
        r = self.call(s, rid=2)
        self.assertEqual((r["isError"], r["content"][0]["text"]), (True, "approval required"))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("approval-denied", self.outcomes())

    def test_replay_survives_restart(self):
        self.issue()
        self.call(self.server())
        self.store = self.open_store()
        self.call(self.server(), rid=2)
        self.assertEqual(len(self.calls), 1)

    def test_key_order_does_not_matter(self):
        self.issue(args={"n": 1, "target": "x"})
        self.assertFalse(self.call(self.server(), {"target": "x", "n": 1})["isError"])

    def test_no_grant_unknown_principal_missing_identity(self):
        self.assertTrue(self.call(self.server())["isError"])
        self.issue(principal="alice")
        self.assertTrue(self.call(self.server(identity="bob"))["isError"])
        self.assertTrue(self.call(self.server(identity=None))["isError"])
        self.assertEqual(self.calls, [])

    def test_identity_none_never_matches(self):
        self.issue()
        self.assertIsNone(self.store.find(None, ACTION, "write", ARGS))
        self.assertIsNone(self.store.find("", ACTION, "write", ARGS))

    def test_action_and_parameter_binding(self):
        self.issue()
        s = self.server()
        for bad in ({"target": "y", "n": 1}, {"target": "x"}, {"target": "x", "n": 1, "extra": 1}, {"target": "x", "n": 1.0001}, {}):
            self.assertTrue(self.call(s, bad)["isError"], bad)
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.store.find("alice", "other", "write", ARGS))
        self.assertIsNone(self.store.find("alice", ACTION, "destructive", ARGS))
        self.assertFalse(self.call(s)["isError"])  # a mismatching try did not burn the grant

    def test_expiry(self):
        self.issue(ttl=60)
        self.now += 60  # expires_at is exclusive
        self.assertTrue(self.call(self.server())["isError"])
        self.assertEqual(self.calls, [])

    def test_not_yet_valid_and_expiry_between_find_and_consume(self):
        g = self.issue(ttl=10)
        self.now = g.issued_at - 1
        self.assertIsNone(self.store.find("alice", ACTION, "write", ARGS))
        self.now = g.issued_at
        found = self.store.find("alice", ACTION, "write", ARGS)
        self.now = g.expires_at
        self.assertFalse(self.store.consume(found))

    def test_unknown_class_fails_closed(self):
        with self.assertRaises(ValueError):
            self.server(cls="root")
        with self.assertRaises(ValueError):
            self.server(read_only=True)
        with self.assertRaises(ap.ApprovalError):
            self.issue(cls="root")
        self.assertIsNone(self.store.find("alice", ACTION, "root", ARGS))

    def test_no_store_configured_denies(self):
        self.issue()
        self.assertEqual(self.call(self.server(store=None))["content"][0]["text"], "approval required")
        self.assertEqual(self.calls, [])

    def test_args_still_rejected_for_plain_tools(self):
        tool = Tool(ACTION, "d", {"type": "object"}, lambda a: "x")
        s = Server(POLICY, "alice", registry={ACTION: tool}, audit=Sink())
        s.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT})
        s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(self.call(s, route="operation_query")["content"][0]["text"], "unexpected arguments")

    def test_client_cannot_self_grant(self):
        s = self.server()
        r = s.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "operation_execute",
            "arguments": {"operation": OPERATION, "parameters": ARGS, "approval": "x"},
            "approval": {"principal": "alice"}}})
        self.assertTrue(r["result"]["isError"])
        self.assertEqual(self.calls, [])


class StoreIntegrityTests(Base):
    def test_defective_grants_file_denies_all(self):
        self.issue()
        for content in (b"not json", b'{"version":1,"grants":[{"id":"x"}]}', b'{"version":2,"grants":[]}', b'{"version":1,"grants":[],"x":1}'):
            self.write(self.grants, content)
            self.assertTrue(self.call(self.server())["isError"])
        self.assertEqual(self.calls, [])
        self.assertIn("approval-unavailable", self.outcomes())

    def test_files_must_be_private_and_service_owned(self):
        self.issue()
        os.chmod(self.grants, 0o640)
        with self.assertRaises(ap.ApprovalError):
            ap.load_grants(self.grants)
        os.chmod(self.grants, 0o600)
        link = os.path.join(self.state, "link")
        os.symlink(self.grants, link)
        with self.assertRaises(ap.ApprovalError):
            ap.load_grants(link)
        os.chmod(self.state, 0o755)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        os.chmod(self.state, 0o700)
        os.chmod(self.anchor_dir, 0o750)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()

    def test_anchor_must_be_in_a_different_directory(self):
        with self.assertRaises(ap.ApprovalError):
            ap.ApprovalStore(self.state, self.state)
        with self.assertRaises(ap.ApprovalError):
            ap.ApprovalStore(self.state, os.path.join(self.state, "..", "state"))

    def test_issue_rules(self):
        for ttl in (0, -1, ap.MAX_TTL_SECONDS + 1, True):
            with self.assertRaises(ap.ApprovalError):
                self.issue(ttl=ttl)
        with self.assertRaises(ap.ApprovalError):
            self.issue(args={"x": float("nan")})
        with self.assertRaises(ap.ApprovalError):
            self.issue(principal="a b")
        self.issue()
        self.assertEqual(stat.S_IMODE(os.stat(self.grants).st_mode), 0o600)
        self.assertEqual(len(ap.load_grants(self.grants)), 1)

    def test_issue_drops_expired_and_refuses_to_overwrite_defective(self):
        self.issue(ttl=1)
        self.now += 5
        self.issue()
        self.assertEqual(len(ap.load_grants(self.grants)), 1)
        self.write(self.grants, b"garbage")
        with self.assertRaises(ap.ApprovalError):
            self.issue()

    def test_grant_file_has_no_parameter_values(self):
        self.issue(args={"secret_value": "hunter2"})
        self.assertNotIn(b"hunter2", self.read(self.grants))

    def test_damaged_ledger_fails_closed(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        good = self.read(self.ledger)
        bad = {
            "unterminated tail": good + g.id.encode(),
            "fragment": good + b"0123\n",
            "wrong chain": good.replace(g.id.encode() + b" ", g.id.encode() + b" 0", 1),
            "forged entry without chain": good + b"f" * 32 + b"\n",
        }
        for name, content in bad.items():
            with self.subTest(name):
                self.write(self.ledger, content)
                with self.assertRaises(ap.ApprovalError):
                    self.open_store()

    def test_ledger_is_opened_append_only_compatible(self):
        import fcntl
        fd, _ = self.store._open_ledger()
        try:
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            self.assertTrue(flags & os.O_APPEND and flags & os.O_RDWR)
        finally:
            os.close(fd)
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        self.assertTrue(self.store.consume(g1))
        self.assertTrue(self.store.consume(g2))
        self.assertEqual(len(self.ledger_lines()), 3)
        self.open_store()

    def test_missing_ledger_is_never_recreated(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        os.unlink(self.ledger)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        self.assertFalse(os.path.exists(self.ledger))
        with self.assertRaises(ap.ApprovalError):
            self.store.consume(g)

    def test_init_refuses_existing_state(self):
        with self.assertRaises(ap.ApprovalError):
            ap.init_state(self.state, self.anchor_dir)


class AnchorTests(Base):
    """The anchor (separate directory) detects rollback of the ledger, also across restarts."""

    def test_anchor_tracks_consumption(self):
        g = self.issue()
        self.assertEqual(ap._read_anchor(self.anchor).count, 0)
        self.assertTrue(self.store.consume(g))
        a = ap._read_anchor(self.anchor)
        count, tip = a.count, a.tip
        self.assertEqual(count, 1)
        self.assertEqual(tip, ap._parse_ledger(self.read(self.ledger))[2][-1])

    def test_ledger_truncated_to_header_detected_after_restart(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        self.write(self.ledger, self.header())  # valid but rolled back
        os.chmod(self.ledger, 0o600)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()  # new process
        with self.assertRaises(ap.ApprovalError):
            self.store.consume(g)
        self.assertEqual(self.call(self.server())["content"][0]["text"], "approval required")
        self.assertEqual(self.calls, [])

    def test_restore_of_older_ledger_backup_detected(self):
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        self.assertTrue(self.store.consume(g1))
        backup = self.read(self.ledger)  # backup holds only g1
        self.assertTrue(self.store.consume(g2))
        self.write(self.ledger, backup)  # operator restores the ledger from backup
        os.chmod(self.ledger, 0o600)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        with self.assertRaises(ap.ApprovalError):
            self.store.consume(g2)  # g2 must not become usable again

    def test_whole_state_restore_without_anchor_is_detected_by_anchor(self):
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        self.assertTrue(self.store.consume(g1))
        snap_ledger, snap_grants = self.read(self.ledger), self.read(self.grants)
        self.assertTrue(self.store.consume(g2))
        self.write(self.ledger, snap_ledger)  # restore of the state dir only; anchor dir is not part of the backup
        self.write(self.grants, snap_grants)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()

    def test_missing_or_invalid_anchor_blocks(self):
        g = self.issue()
        for content in (None, b"", b"{}", b'{"version":1,"count":-1,"tip":"' + b"0" * 64 + b'"}', b'{"version":1,"count":0,"tip":"x"}'):
            if content is None:
                os.unlink(self.anchor)
            else:
                self.write(self.anchor, content)
                os.chmod(self.anchor, 0o600)
            with self.assertRaises(ap.ApprovalError):
                self.open_store()
            with self.assertRaises(ap.ApprovalError):
                self.store.find("alice", ACTION, "write", ARGS)
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g)
            self.assertEqual(self.call(self.server())["content"][0]["text"], "approval required")
        self.assertEqual(self.calls, [])

    def test_anchor_tip_mismatch_blocks(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        self.write(self.anchor, ap._anchor_doc(ap.Anchor(self.epoch, 1, "0" * 64)))
        with self.assertRaises(ap.ApprovalError):
            self.open_store()

    def test_anchor_restored_alone_is_harmless(self):
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        old_anchor = self.read(self.anchor)
        self.assertTrue(self.store.consume(g1))
        self.write(self.anchor, old_anchor)  # older anchor, newer ledger: nothing is re-opened
        store = self.open_store()
        self.assertIsNone(store.find("alice", ACTION, "write", {"a": 1}))  # g1 still consumed
        self.assertTrue(store.consume(g2))
        self.assertEqual(ap._read_anchor(self.anchor).count, 2)

    def test_crash_after_announcement_before_ledger_append_burns_grant_even_after_ledger_restore(self):
        g = self.issue()
        ledger_before = self.read(self.ledger)
        with mock.patch.object(ap.ApprovalStore, "_append", side_effect=ap.ApprovalError("crash")):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g)  # anchor announced the consumption, ledger append did not happen
        self.assertEqual(self.read(self.ledger), ledger_before)
        self.assertEqual(ap._read_anchor(self.anchor).pending[0], g.id)
        store = self.open_store()
        self.assertIsNone(store.find("alice", ACTION, "write", ARGS))  # burned
        self.assertFalse(store.consume(g))

    def test_crash_window_then_ledger_restore_does_not_reopen_grant(self):
        g = self.issue()
        ledger_before = self.read(self.ledger)
        real = ap.ApprovalStore._put_anchor
        calls = []

        def crash_on_commit(self_, a):
            calls.append(a)
            if len(calls) == 2:  # commit step: ledger already appended, anchor still pending
                raise ap.ApprovalError("crash")
            return real(self_, a)

        with mock.patch.object(ap.ApprovalStore, "_put_anchor", crash_on_commit):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g)
        self.write(self.ledger, ledger_before)  # operator restores the ledger to the anchor's last committed state
        os.chmod(self.ledger, 0o600)
        store = self.open_store()  # pending consumption still counts: no replay
        self.assertIsNone(store.find("alice", ACTION, "write", ARGS))
        self.assertFalse(store.consume(g))

    def test_pending_consumption_is_completed_by_next_consume(self):
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        with mock.patch.object(ap.ApprovalStore, "_append", side_effect=ap.ApprovalError("crash")):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g1)
        self.assertTrue(self.store.consume(g2))
        order = ap._parse_ledger(self.read(self.ledger))[1]
        self.assertEqual(order, [g1.id, g2.id])  # half-done consumption was completed first
        self.assertIsNone(ap._read_anchor(self.anchor).pending)
        self.assertEqual(ap._read_anchor(self.anchor).count, 2)

    def test_epoch_binds_state_so_restores_across_recovery_fail(self):
        g = self.issue()
        old_state = {n: self.read(os.path.join(self.state, n)) for n in (ap.GRANTS_NAME, ap.LEDGER_NAME)}
        self.assertTrue(self.store.consume(g))
        ap.recover(self.state, self.anchor_dir)
        new_epoch = self.epoch
        for label, grants_data, ledger_data in (
            ("pre-consume state restored after recovery", old_state[ap.GRANTS_NAME], old_state[ap.LEDGER_NAME]),
        ):
            with self.subTest(label):
                self.write(self.grants, grants_data)
                self.write(self.ledger, ledger_data)
                os.chmod(self.ledger, 0o600)
                os.chmod(self.grants, 0o600)
                with self.assertRaises(ap.ApprovalError):
                    self.open_store()  # old epoch vs. new anchor
                with self.assertRaises(ap.ApprovalError):
                    ap.issue_grant(self.state, self.anchor_dir, principal="alice", action=ACTION, approval_class="write", args=ARGS, ttl_seconds=5)
        self.assertNotEqual(new_epoch, ap.load_grants_doc(self.grants)[0])  # confirms the restore really took effect

    def test_grants_of_another_epoch_are_rejected(self):
        self.issue()
        doc = json.loads(self.read(self.grants))
        doc["epoch"] = "0" * 32
        self.write(self.grants, (json.dumps(doc) + "\n").encode())
        with self.assertRaises(ap.ApprovalError):
            self.store.find("alice", ACTION, "write", ARGS)

    def test_ledger_write_failure_after_announcement_burns_grant(self):
        g = self.issue()
        with mock.patch.object(ap.ApprovalStore, "_append", side_effect=ap.ApprovalError("disk")):
            r = self.call(self.server())
        self.assertTrue(r["isError"])
        self.assertEqual(self.calls, [])
        self.assertTrue(self.call(self.server(), rid=2)["isError"])
        self.assertEqual(self.calls, [])
        self.assertEqual(ap._read_anchor(self.anchor).pending[0], g.id)

    def test_announcement_write_failure_does_not_burn_and_blocks_handler(self):
        self.issue()
        with mock.patch.object(ap, "_replace_atomic", side_effect=OSError):
            r = self.call(self.server())
        self.assertTrue(r["isError"])
        self.assertEqual(self.calls, [])
        self.assertIn("approval-unavailable", self.outcomes())
        self.assertFalse(self.call(self.server(), rid=2)["isError"])  # nothing was announced: still usable

    def test_recover_resets_under_operator_control(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        self.write(self.ledger, self.header())
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        suffix = ap.recover(self.state, self.anchor_dir, now=self.now)
        self.assertTrue(os.path.exists(self.ledger + suffix) and os.path.exists(self.anchor + suffix))
        self.assertEqual(ap.load_grants(self.grants), [])  # every outstanding grant is invalid
        store = self.open_store()
        self.assertIsNone(store.find("alice", ACTION, "write", ARGS))
        with self.assertRaises(ap.ApprovalError):
            ap.init_state(self.state, self.anchor_dir)  # still no silent re-init of existing state
        new = self.issue()
        self.assertTrue(store.consume(new))
        self.assertFalse(store.consume(g))  # the pre-recovery grant stays dead

    def test_issue_and_recover_are_serialized(self):
        import time as _t
        done = []
        with ap._issue_lock(self.state):  # an issue in progress holds the lock
            t = threading.Thread(target=lambda: (ap.recover(self.state, self.anchor_dir), done.append(1)))
            t.start()
            _t.sleep(0.4)
            self.assertEqual(done, [])  # recover waits for the running issue
        t.join(5)
        self.assertEqual(done, [1])
        # and the other way round: an issue waits for a running recovery
        done.clear()
        with ap._issue_lock(self.state):
            t = threading.Thread(target=lambda: (self.issue(), done.append(1)))
            t.start()
            _t.sleep(0.4)
            self.assertEqual(done, [])
        t.join(5)
        self.assertEqual(done, [1])

    def test_recover_refused_while_service_runs(self):
        with ap.ServiceLock(self.state):
            with self.assertRaises(ap.ApprovalError):
                ap.recover(self.state, self.anchor_dir)
        self.assertEqual(len(self.ledger_lines()), 1)  # nothing was touched

    def test_pending_grant_cannot_replay_after_recovery(self):
        g = self.issue()
        other = self.open_store()
        pending = other.find("alice", ACTION, "write", ARGS)
        self.assertEqual(pending, g)
        self.assertTrue(self.store.consume(g))
        ap.recover(self.state, self.anchor_dir)
        self.assertFalse(other.consume(pending))
        self.assertEqual(len(self.ledger_lines()), 1)

    def test_consume_after_grant_removed_fails(self):
        g = self.issue()
        found = self.store.find("alice", ACTION, "write", ARGS)
        self.write(self.grants, ap._grants_doc(self.epoch, []))
        self.assertFalse(self.store.consume(found))
        self.assertEqual(found, g)


class RaceAndFailureTests(Base):
    def test_concurrent_consume_exactly_one_winner(self):
        g = self.issue()
        results, barrier = [], threading.Barrier(16)

        def worker():
            barrier.wait()
            results.append(self.store.consume(g))

        ts = [threading.Thread(target=worker) for _ in range(16)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count(True), 1)
        self.assertEqual(len(self.ledger_lines()), 2)
        self.assertEqual(ap._read_anchor(self.anchor).count, 1)

    def test_concurrent_calls_run_handler_once(self):
        self.issue()
        servers = [self.server() for _ in range(8)]
        barrier, out = threading.Barrier(8), []

        def worker(s):
            barrier.wait()
            out.append(self.call(s)["isError"])

        ts = [threading.Thread(target=worker, args=(s,)) for s in servers]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(out.count(False), 1)
        self.assertEqual(len(self.calls), 1)

    def test_authorized_audit_failure_prevents_handler_and_keeps_grant(self):
        self.issue()
        r = self.call(self.server(sink=Sink(fail_at=0)))
        self.assertEqual(r["content"][0]["text"], "audit unavailable")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.call(self.server(), rid=2)["isError"])

    def test_consumed_record_failure_prevents_handler_but_burns_grant(self):
        self.issue()
        r = self.call(self.server(sink=Sink(fail_at=1)))
        self.assertEqual(r["content"][0]["text"], "audit unavailable")
        self.assertEqual(self.calls, [])
        self.assertTrue(self.call(self.server(), rid=2)["isError"])

    def test_completion_audit_failure_withholds_result_but_grant_stays_consumed(self):
        self.issue()
        r = self.call(self.server(sink=Sink(fail_at=2)))
        self.assertEqual(r["content"][0]["text"], "audit unavailable")
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.call(self.server(), rid=2)["isError"])
        self.assertEqual(len(self.calls), 1)

    def test_ledger_write_failure_prevents_handler(self):
        self.issue()
        with mock.patch("homelab_commander.approvals.os.fsync", side_effect=OSError):
            r = self.call(self.server())
        self.assertTrue(r["isError"])
        self.assertEqual(self.calls, [])
        self.assertIn("approval-unavailable", self.outcomes())

    def test_handler_error_still_consumes(self):
        self.issue()
        tool = Tool(ACTION, "d", {"type": "object"}, lambda a: 1 / 0, read_only=False, approval_class="write")
        s = Server(POLICY, "alice", registry={ACTION: tool}, audit=Sink(), approvals=self.store)
        s.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT})
        s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(self.call(s)["content"][0]["text"], "tool failed")
        self.assertIsNone(self.store.find("alice", ACTION, "write", ARGS))


class ServiceTests(Base):
    """MCP -> approval service over a real Unix socket (same OS user in tests, so the
    separation check is disabled there and unit-tested on its own)."""

    def start(self, mcp_uid=None):
        # AF_UNIX paths are short; use a dedicated short temp dir
        self.sockdir = tempfile.mkdtemp(prefix="hc")
        self.addCleanup(shutil.rmtree, self.sockdir, True)
        path = os.path.join(self.sockdir, "a.sock")
        self.service = svc.Service(self.store, path, os.geteuid() if mcp_uid is None else mcp_uid, enforce_separation=False)
        t = threading.Thread(target=self.service.serve_forever, daemon=True)
        t.start()

        def stop():
            self.service.stopping = True
            t.join(3)
            self.service.close()

        self.addCleanup(stop)
        return svc.RemoteApprovals(path, timeout=2)

    def test_end_to_end_through_socket(self):
        g = self.issue()
        remote = self.start()
        s = self.server(store=remote)
        self.assertFalse(self.call(s)["isError"])
        self.assertEqual(self.calls, [ARGS])
        self.assertTrue(self.call(s, rid=2)["isError"])
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(remote.consume(g))

    def test_concurrent_calls_through_socket_run_once(self):
        self.issue()
        remote = self.start()
        servers = [self.server(store=remote) for _ in range(6)]
        barrier, out = threading.Barrier(6), []

        def worker(s):
            barrier.wait()
            out.append(self.call(s)["isError"])

        ts = [threading.Thread(target=worker, args=(s,)) for s in servers]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(out.count(False), 1)
        self.assertEqual(len(self.calls), 1)

    def test_wrong_peer_uid_is_refused(self):
        self.issue()
        remote = self.start(mcp_uid=os.geteuid() + 1)
        try:
            self.assertIsNone(remote.find("alice", ACTION, "write", ARGS))
        except ap.ApprovalError:
            pass  # service closed the connection before reading our request: also a refusal (race)
        s = self.server(store=remote)
        self.assertTrue(self.call(s)["isError"])
        self.assertEqual(self.calls, [])

    def test_service_down_or_garbage_denies(self):
        self.issue()
        gone = svc.RemoteApprovals(os.path.join(tempfile.gettempdir(), "no-such-approval.sock"), timeout=1)
        with self.assertRaises(ap.ApprovalError):
            gone.find("alice", ACTION, "write", ARGS)
        self.assertEqual(self.call(self.server(store=gone))["content"][0]["text"], "approval required")
        self.assertEqual(self.calls, [])

    def test_malformed_types_do_not_kill_the_service(self):
        self.issue()
        remote = self.start()
        for req in (
            {"op": "check", "principal": "alice", "action": ACTION, "class": [], "params_sha256": "0" * 64},
            {"op": "check", "principal": {}, "action": ACTION, "class": "write", "params_sha256": "0" * 64},
            {"op": "consume", "grant": {"id": "0" * 32, "principal": "alice", "action": ACTION, "class": [], "params_sha256": "0" * 64, "issued_at": 1, "expires_at": 2}},
            {"op": "consume", "grant": []},
        ):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(2)
                s.connect(self.service.path)
                s.sendall(json.dumps(req).encode() + b"\n")
                self.assertEqual(json.loads(s.recv(100).split(b"\n")[0]), {"ok": False}, req)
            self.assertEqual(svc.handle_request(self.store, json.dumps(req).encode()), {"ok": False})
        self.assertIsNotNone(remote.find("alice", ACTION, "write", ARGS))  # still serving valid requests

    def test_service_cannot_be_asked_to_issue_or_extend(self):
        self.issue()
        for req in (
            {"op": "issue", "principal": "alice", "action": ACTION},
            {"op": "extend", "id": "0" * 32},
            {"op": "check", "principal": "alice", "action": ACTION, "class": "write", "params_sha256": "0" * 64, "ttl": 99},
            {"op": "consume", "grant": {"id": "0" * 32}},
            {"op": "consume"},
            {"op": "check", "principal": "alice", "action": ACTION, "class": "root", "params_sha256": "0" * 64},
        ):
            self.assertEqual(svc.handle_request(self.store, json.dumps(req).encode()), {"ok": False}, req)
        self.assertEqual(svc.handle_request(self.store, b"\xff\xfe"), {"ok": False})
        self.assertEqual(svc.handle_request(self.store, b"[]"), {"ok": False})
        self.assertEqual(len(ap.load_grants(self.grants)), 1)  # unchanged
        self.assertEqual(len(self.ledger_lines()), 1)

    def test_consume_cannot_use_a_forged_grant(self):
        g = self.issue()
        forged = svc._grant_json(g) | {"expires_at": g.expires_at + 10}
        self.assertEqual(svc.handle_request(self.store, json.dumps({"op": "consume", "grant": forged}).encode()), {"ok": False})
        self.assertEqual(len(self.ledger_lines()), 1)

    def test_oversized_request_is_refused(self):
        self.issue()
        self.start()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(self.service.path)
            s.sendall(b"x" * (svc.MAX_REQUEST_BYTES + 100))
            self.assertEqual(json.loads(s.recv(100).split(b"\n")[0]), {"ok": False})

    def test_issuer_separation_enforced(self):
        with self.assertRaises(ap.ApprovalError):
            svc.check_separation(1000, 1000)
        svc.check_separation(1001, 1000)
        with self.assertRaises(ap.ApprovalError):
            svc.Service(self.store, os.path.join(tempfile.gettempdir(), "x.sock"), os.geteuid())

    def test_service_start_fails_closed_on_inconsistent_anchor(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        self.write(self.ledger, self.header())
        argv = ["--state-dir", self.state, "--anchor-dir", self.anchor_dir, "--socket", os.path.join(tempfile.gettempdir(), "y.sock"), "--mcp-uid", str(os.geteuid() + 1)]
        self.assertEqual(svc.main(argv), 2)

    def test_service_lock_prevents_second_instance(self):
        with ap.ServiceLock(self.state):
            argv = ["--state-dir", self.state, "--anchor-dir", self.anchor_dir, "--socket", os.path.join(tempfile.gettempdir(), "z.sock"), "--mcp-uid", str(os.geteuid() + 1)]
            self.assertEqual(svc.main(argv), 2)

    def test_mcp_env_only_knows_the_socket(self):
        self.assertIsNone(svc.store_from_env({}))
        r = svc.store_from_env({"HOMELAB_COMMANDER_APPROVAL_SOCKET": "/run/x.sock"})
        self.assertEqual(r.socket_path, "/run/x.sock")
        self.assertFalse(hasattr(r, "grants_path") or hasattr(r, "ledger_path") or hasattr(r, "anchor_path"))


class CliTests(Base):
    def run_cli(self, *argv, stdin=""):
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), mock.patch("builtins.print") as pr:
            rc = ap.main(["--state-dir", self.state, "--anchor-dir", self.anchor_dir, "--allow-file-anchor", *argv])
        return rc, pr

    def test_cli_issue(self):
        rc, pr = self.run_cli("issue", "--principal", "alice", "--action", ACTION, "--class", "write", "--ttl", "60", stdin=json.dumps(ARGS))
        self.assertEqual(rc, 0)
        self.assertEqual(pr.call_args[0][0], ap.load_grants(self.grants)[0].id)

    def test_cli_rejects_non_object_params(self):
        rc, _ = self.run_cli("issue", "--principal", "alice", "--action", ACTION, "--class", "write", "--ttl", "60", stdin="[1]")
        self.assertEqual(rc, 2)

    def test_cli_init_refuses_existing_and_recover_works(self):
        self.assertEqual(self.run_cli("init")[0], 2)
        self.issue()
        rc, pr = self.run_cli("recover")
        self.assertEqual(rc, 0)
        self.assertEqual(ap.load_grants(self.grants), [])


if __name__ == "__main__":
    unittest.main()
