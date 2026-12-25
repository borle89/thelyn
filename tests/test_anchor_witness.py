"""Independent anchor witness (docs/WEB-OPERATIONS.md): joint restore, missing/inconsistent anchor, restart,
crash windows, replay and unauthorized access. The witness runs as a separate service object on a real
Unix socket with its own private directory; in this test environment all parties share one OS user
(the separation check is disabled and unit-tested), so *real* OS/volume isolation is NOT tested here."""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

import test_approvals as ta
from homelab_commander import anchor_witness as aw
from homelab_commander import approval_service as svc
from homelab_commander import approvals as ap

ARGS = ta.ARGS


def serve(service, addcleanup):
    t = threading.Thread(target=service.serve_forever, daemon=True)
    t.start()

    def stop():
        service.stopping = True
        t.join(3)
        service.close()

    addcleanup(stop)
    return stop


class WitnessBase(ta.Base):
    def setUp(self):  # replaces Base.setUp: witness backend instead of the anchor directory
        self.tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.wdir = os.path.join(self.tmp, "witness")
        self.anchor_dir = os.path.join(self.tmp, "fileanchor")  # unused by the witness; keeps Base helpers valid
        for d in (self.state, self.wdir, self.anchor_dir):
            os.mkdir(d, 0o700)
        self.sockdir = tempfile.mkdtemp(prefix="hw")
        self.addCleanup(shutil.rmtree, self.sockdir, True)
        self.wsock = os.path.join(self.sockdir, "w.sock")
        self.now = 1_000_000.0
        self.wstore = aw.WitnessStore(self.wdir)
        self.wstore.init()
        self.start_witness()
        self.backend = aw.WitnessAnchorBackend(self.wsock)
        ap.init_state(self.state, self.backend)
        self.store = self.open_store()
        self.calls = []

    def start_witness(self, uid=None):
        self.witness = svc.Service(aw.WitnessStore(self.wdir), self.wsock, os.geteuid() if uid is None else uid,
                                   enforce_separation=False, handler=aw.handle_request)
        self._stop_witness = serve(self.witness, self.addCleanup)

    def stop_witness(self):
        self._stop_witness()

    def open_store(self):
        return ap.ApprovalStore(self.state, aw.WitnessAnchorBackend(self.wsock), clock=lambda: self.now)

    def issue(self, principal="alice", action=ta.ACTION, cls="write", args=ARGS, ttl=60):
        return ap.issue_grant(self.state, self.backend, principal=principal, action=action, approval_class=cls,
                              args=args, ttl_seconds=ttl, now=self.now)

    def witness_doc(self):
        return json.loads(self.read(os.path.join(self.wdir, aw.WITNESS_NAME)))

    def raw(self, req, path=None):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(path or self.wsock)
            s.sendall(req if isinstance(req, bytes) else json.dumps(req).encode() + b"\n")
            return json.loads(s.recv(4096).split(b"\n")[0])
        except OSError:  # refused by closing the connection before/while we write: also a refusal
            return {"ok": False}
        finally:
            s.close()


class SharedRestoreTests(WitnessBase):
    def test_joint_restore_of_state_dir_is_detected(self):
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        self.assertTrue(self.store.consume(g1))
        snap = (self.read(self.ledger), self.read(self.grants))
        self.assertTrue(self.store.consume(g2))
        self.write(self.ledger, snap[0])  # whole state restored to an older backup; the witness is not part of it
        self.write(self.grants, snap[1])
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        with self.assertRaises(ap.ApprovalError):  # running store: every lookup and consume is blocked too
            self.store.find("alice", ta.ACTION, "write", {"a": 2})
        with self.assertRaises(ap.ApprovalError):
            self.store.consume(g2)

    def test_restore_to_before_first_consumption_cannot_replay(self):
        g = self.issue()
        snap = (self.read(self.ledger), self.read(self.grants))
        self.assertTrue(self.store.consume(g))
        self.write(self.ledger, snap[0])
        self.write(self.grants, snap[1])
        with self.assertRaises(ap.ApprovalError):
            self.open_store().find("alice", ta.ACTION, "write", ARGS)

    def test_file_anchor_does_not_detect_joint_restore_which_is_why_it_is_not_production(self):
        """Documented limitation of FileAnchorBackend (same user/host): restoring ledger+anchor together
        reopens the grant. Pinned here so nobody mistakes the file anchor for the independent one."""
        d = os.path.join(self.tmp, "fa")
        os.mkdir(d, 0o700)
        state2 = os.path.join(self.tmp, "state2")
        os.mkdir(state2, 0o700)
        ap.init_state(state2, d)
        g = ap.issue_grant(state2, d, principal="alice", action=ta.ACTION, approval_class="write", args=ARGS, ttl_seconds=60, now=self.now)
        files = [os.path.join(state2, ap.LEDGER_NAME), os.path.join(d, ap.ANCHOR_NAME)]
        snap = [self.read(f) for f in files]
        store = ap.ApprovalStore(state2, d, clock=lambda: self.now)
        self.assertTrue(store.consume(g))
        for f, data in zip(files, snap):
            self.write(f, data)
        self.assertTrue(ap.ApprovalStore(state2, d, clock=lambda: self.now).consume(g))  # replay: NOT detected

    def restore_witness(self, data):
        path = os.path.join(self.wdir, aw.WITNESS_NAME)
        self.write(path, data)
        os.chmod(path, 0o600)

    def test_witness_rolled_back_alone_without_pending_is_detected_at_once(self):
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        old = self.read(os.path.join(self.wdir, aw.WITNESS_NAME))
        self.assertTrue(self.store.consume(g1))
        self.restore_witness(old)  # witness older than the ledger, no announcement pending
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        with self.assertRaises(ap.ApprovalError):
            self.store.find("alice", ta.ACTION, "write", {"a": 2})
        with self.assertRaises(ap.ApprovalError):
            self.store.consume(g2)

    def test_witness_rolled_back_two_entries_behind_is_detected_even_with_pending(self):
        g1, g2, g3 = (self.issue(args={"a": i}) for i in (1, 2, 3))
        with mock.patch.object(ap.ApprovalStore, "_append", side_effect=ap.ApprovalError("crash")):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g1)  # witness now holds g1 as pending
        snap = self.read(os.path.join(self.wdir, aw.WITNESS_NAME))
        store = self.open_store()
        self.assertTrue(store.consume(g2))  # completes g1, consumes g2
        self.assertTrue(store.consume(g3))
        self.restore_witness(snap)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()

    def test_pending_snapshot_restored_with_ledger_one_ahead_is_indistinguishable_from_a_crash(self):
        """Known limit (docs/WEB-OPERATIONS.md): a witness restored to 'announcement pending' while the ledger already
        holds exactly that entry looks like the legal crash state. No replay results: the announced grant stays
        consumed, other grants stay single-use. Detecting every witness-only rollback would need another design."""
        g1, g2 = self.issue(args={"a": 1}), self.issue(args={"a": 2})
        real = ap.ApprovalStore._put_anchor
        n = []

        def crash_on_commit(self_, a):
            n.append(a)
            if len(n) == 2:
                raise ap.ApprovalError("crash")
            return real(self_, a)

        with mock.patch.object(ap.ApprovalStore, "_put_anchor", crash_on_commit):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g1)  # ledger has g1, witness: pending g1
        snap = self.read(os.path.join(self.wdir, aw.WITNESS_NAME))
        store = self.open_store()
        self.assertFalse(store.consume(g1))  # only completes the pending g1 in the witness (ledger: g1, committed)
        self.restore_witness(snap)  # witness back to 'g1 pending, count 0'
        store = self.open_store()  # ledger exactly one entry (g1) ahead: looks like the legal crash state
        self.assertFalse(store.consume(g1))  # no replay of the announced grant
        self.assertIsNone(store.find("alice", ta.ACTION, "write", {"a": 1}))
        self.assertTrue(store.consume(g2))  # other grants keep working, exactly once
        self.assertFalse(store.consume(g2))
        g3 = self.issue(args={"a": 3})
        self.assertTrue(store.consume(g3))
        self.assertFalse(store.consume(g3))


class MissingOrInconsistentAnchorTests(WitnessBase):
    def test_witness_down_blocks_everything_and_handler_never_runs(self):
        self.issue()
        self.stop_witness()
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        s = self.server()
        self.assertTrue(self.call(s)["isError"])
        self.assertEqual(self.calls, [])

    def test_witness_unreachable_after_start_blocks_check_and_consume(self):
        g = self.issue()
        self.stop_witness()
        with self.assertRaises(ap.ApprovalError):
            self.store.find("alice", ta.ACTION, "write", ARGS)
        with self.assertRaises(ap.ApprovalError):
            self.store.consume(g)

    def test_witness_state_missing_or_invalid_blocks(self):
        self.issue()
        path = os.path.join(self.wdir, aw.WITNESS_NAME)
        good = self.read(path)
        for bad in (b"", b"garbage", b'{"version":1}', good.replace(b'"count": 0', b'"count": -1'), good.replace(b"epoch", b"epox")):
            self.write(path, bad)
            with self.assertRaises(ap.ApprovalError, msg=bad):
                self.open_store()
        os.unlink(path)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()

    def test_witness_state_of_wrong_permissions_blocks(self):
        os.chmod(os.path.join(self.wdir, aw.WITNESS_NAME), 0o644)
        with self.assertRaises(ap.ApprovalError):
            self.open_store()

    def test_witness_epoch_or_tip_mismatch_blocks(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        path = os.path.join(self.wdir, aw.WITNESS_NAME)
        doc = self.witness_doc()
        for key, val in (("epoch", "0" * 32), ("tip", "f" * 64)):
            bad = json.loads(json.dumps(doc))
            bad["anchor"][key] = val
            self.write(path, json.dumps(bad).encode())
            with self.assertRaises(ap.ApprovalError, msg=key):
                self.open_store()

    def test_garbage_from_the_witness_blocks(self):
        d = tempfile.mkdtemp(prefix="hg")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "g.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(p)
        srv.listen(4)
        self.addCleanup(srv.close)

        def junk():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                c.sendall(b'{"ok": true, "anchor": {"version": 1}}\n')
                c.close()

        threading.Thread(target=junk, daemon=True).start()
        with self.assertRaises(ap.ApprovalError):
            ap.ApprovalStore(self.state, aw.WitnessAnchorBackend(p))


class RestartAndCrashWindowTests(WitnessBase):
    def test_restart_of_store_and_witness_keeps_state_and_replay_denied(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        self.stop_witness()
        self.start_witness()  # new witness process on the same private directory
        store = self.open_store()
        self.assertIsNone(store.find("alice", ta.ACTION, "write", ARGS))
        self.assertFalse(store.consume(g))

    def test_crash_after_announcement_before_ledger_append_burns_grant_even_after_ledger_restore(self):
        g = self.issue()
        before = self.read(self.ledger)
        with mock.patch.object(ap.ApprovalStore, "_append", side_effect=ap.ApprovalError("crash")):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g)
        self.assertEqual(self.witness_doc()["anchor"]["pending"]["id"], g.id)
        self.write(self.ledger, before)
        os.chmod(self.ledger, 0o600)
        store = self.open_store()
        self.assertIsNone(store.find("alice", ta.ACTION, "write", ARGS))
        self.assertFalse(store.consume(g))

    def test_crash_before_commit_then_ledger_restore_does_not_reopen_grant(self):
        g = self.issue()
        before = self.read(self.ledger)
        real, n = ap.ApprovalStore._put_anchor, []

        def crash_on_commit(self_, a):
            n.append(a)
            if len(n) == 2:
                raise ap.ApprovalError("crash")
            return real(self_, a)

        with mock.patch.object(ap.ApprovalStore, "_put_anchor", crash_on_commit):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g)
        self.write(self.ledger, before)
        os.chmod(self.ledger, 0o600)
        store = self.open_store()
        self.assertIsNone(store.find("alice", ta.ACTION, "write", ARGS))
        self.assertFalse(store.consume(g))

    def test_lost_announcement_reply_burns_grant_and_blocks_handler(self):
        """Witness stored the announcement but the answer was lost (worst crash window): grant is burned,
        handler does not run, nothing is replayable afterwards."""
        g = self.issue()
        real = aw.WitnessAnchorBackend.write
        n = []

        def lose_reply(self_, a):
            real(self_, a)
            n.append(a)
            if len(n) == 1:
                raise ap.ApprovalError("reply lost")

        with mock.patch.object(aw.WitnessAnchorBackend, "write", lose_reply):
            with self.assertRaises(ap.ApprovalError):
                self.store.consume(g)
        store = self.open_store()
        self.assertIsNone(store.find("alice", ta.ACTION, "write", ARGS))
        self.assertFalse(store.consume(g))
        self.assertEqual(self.calls, [])

    def test_announcement_refused_by_witness_does_not_consume_and_blocks_handler(self):
        self.issue()
        s = self.server()
        with mock.patch.object(aw.WitnessAnchorBackend, "write", side_effect=ap.ApprovalError("down")):
            self.assertTrue(self.call(s)["isError"])
        self.assertEqual(self.calls, [])
        self.assertFalse(self.call(s, rid=2)["isError"])  # nothing was burned; witness back


class ReplayAndEndToEndTests(WitnessBase):
    def test_replay_denied_and_concurrent_consume_has_one_winner(self):
        g = self.issue()
        out, barrier = [], threading.Barrier(8)

        def w():
            st = self.open_store()
            barrier.wait()
            try:
                out.append(st.consume(g))
            except ap.ApprovalError:
                out.append(False)

        ts = [threading.Thread(target=w) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(out.count(True), 1)
        self.assertFalse(self.open_store().consume(g))

    def test_full_chain_mcp_to_approvald_to_witness(self):
        g = self.issue()
        asock = os.path.join(self.sockdir, "a.sock")
        service = svc.Service(self.store, asock, os.geteuid(), enforce_separation=False)
        serve(service, self.addCleanup)
        remote = svc.RemoteApprovals(asock, timeout=3)
        s = self.server(store=remote)
        self.assertFalse(self.call(s)["isError"])
        self.assertTrue(self.call(s, rid=2)["isError"])
        self.assertEqual(self.calls, [ARGS])
        self.assertEqual(self.witness_doc()["anchor"]["count"], 1)
        self.assertFalse(remote.consume(g))


class UnauthorizedAccessTests(WitnessBase):
    def test_wrong_peer_uid_is_refused_and_state_unchanged(self):
        self.stop_witness()
        self.start_witness(uid=os.geteuid() + 1)
        before = self.read(os.path.join(self.wdir, aw.WITNESS_NAME))
        self.assertEqual(self.raw({"op": "get"}), {"ok": False})
        a = ap.anchor_from_obj(self.witness_doc()["anchor"])
        self.assertEqual(self.raw({"op": "put", "anchor": ap._anchor_obj(a)}), {"ok": False})
        self.assertEqual(self.read(os.path.join(self.wdir, aw.WITNESS_NAME)), before)

    def test_no_operation_resets_inits_or_changes_epoch_over_the_socket(self):
        before = self.read(os.path.join(self.wdir, aw.WITNESS_NAME))
        a = ap._anchor_obj(ap.fresh_anchor("a" * 32))
        for req in ({"op": "reset"}, {"op": "init"}, {"op": "put", "anchor": a}, {"op": "get", "x": 1}, {"op": "put"},
                    {"op": "put", "anchor": a, "x": 1}, [], "x", {"op": ["get"]}):
            self.assertEqual(self.raw(req), {"ok": False}, req)
        for junk in (b"not json\n", b"\xff\xfe\n", b"[" * 5000 + b"\n", b"x" * 5000):
            try:
                self.assertEqual(self.raw(junk), {"ok": False})
            except (OSError, ValueError):
                pass  # refused by closing; also fine
        self.assertEqual(self.read(os.path.join(self.wdir, aw.WITNESS_NAME)), before)
        self.assertEqual(self.raw({"op": "get"})["ok"], True)  # still alive

    def test_counter_never_decreases_and_only_protocol_moves_are_accepted(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        cur = ap.anchor_from_obj(self.witness_doc()["anchor"])
        self.assertEqual(cur.count, 1)
        tip0 = ap._chain0(cur.epoch)
        gid = "1" * 32
        good_chain = ap.hashlib.sha256((cur.tip + gid).encode()).hexdigest()
        bad = [
            ap.Anchor(cur.epoch, 0, tip0),                                  # decrease
            ap.Anchor(cur.epoch, 2, "e" * 64),                              # jump without announcement
            ap.Anchor(cur.epoch, 1, cur.tip, (gid, "c" * 64)),              # announcement with a wrong chain
            ap.Anchor("b" * 32, 1, cur.tip),                                # other epoch
            ap.Anchor(cur.epoch, 1, "d" * 64),                              # tip rewritten
        ]
        for a in bad:
            self.assertEqual(self.raw({"op": "put", "anchor": ap._anchor_obj(a)}), {"ok": False}, a)
        self.assertEqual(self.raw({"op": "put", "anchor": ap._anchor_obj(cur)}), {"ok": True})  # idempotent resend
        ann = ap.Anchor(cur.epoch, 1, cur.tip, (gid, good_chain))
        self.assertEqual(self.raw({"op": "put", "anchor": ap._anchor_obj(ann)}), {"ok": True})
        other = ap.Anchor(cur.epoch, 1, cur.tip, ("2" * 32, ap.hashlib.sha256((cur.tip + "2" * 32).encode()).hexdigest()))
        self.assertEqual(self.raw({"op": "put", "anchor": ap._anchor_obj(other)}), {"ok": False})  # replace pending
        self.assertEqual(self.raw({"op": "put", "anchor": ap._anchor_obj(cur)}), {"ok": False})  # un-announce
        self.assertEqual(ap.anchor_from_obj(self.witness_doc()["anchor"]), ann)

    def test_transition_table(self):
        e = "a" * 32
        a0 = ap.fresh_anchor(e)
        pid = "3" * 32
        chain = ap.hashlib.sha256((a0.tip + pid).encode()).hexdigest()
        ann = ap.Anchor(e, 0, a0.tip, (pid, chain))
        done = ap.Anchor(e, 1, chain)
        self.assertTrue(ap.valid_transition(a0, a0))
        self.assertTrue(ap.valid_transition(a0, ann))
        self.assertTrue(ap.valid_transition(ann, done))
        self.assertFalse(ap.valid_transition(a0, done))  # no commit without announcement
        self.assertFalse(ap.valid_transition(done, ann))
        self.assertFalse(ap.valid_transition(done, a0))
        self.assertFalse(ap.valid_transition(ann, a0))
        self.assertFalse(ap.valid_transition(ann, ap.Anchor(e, 1, "9" * 64)))

    def test_witness_must_not_run_as_its_client_user(self):
        with self.assertRaises(ap.ApprovalError):
            svc.Service(aw.WitnessStore(self.wdir), os.path.join(self.sockdir, "x.sock"), os.geteuid(), handler=aw.handle_request)

    def test_witness_directory_must_be_private(self):
        d = os.path.join(self.tmp, "open")
        os.mkdir(d)
        os.chmod(d, 0o755)  # independent of the umask of the runner
        with self.assertRaises(ap.ApprovalError):
            aw.WitnessStore(d)


class RecoveryTests(WitnessBase):
    def test_recover_needs_a_freshly_reset_witness(self):
        g = self.issue()
        self.assertTrue(self.store.consume(g))
        with self.assertRaises(ap.ApprovalError):
            ap.recover(self.state, self.backend)  # witness still at count 1: refused, nothing touched
        self.assertTrue(os.path.exists(self.ledger))
        self.assertEqual(ap.load_grants(self.grants)[0].id, g.id)

    def test_controlled_recovery_after_witness_reset(self):
        g = self.issue(args={"a": 1})
        self.assertTrue(self.store.consume(g))
        old = (self.read(self.ledger), self.read(self.grants))
        self.wstore.reset()  # witness operator, local CLI
        ap.recover(self.state, self.backend)
        self.assertEqual(ap.load_grants(self.grants), [])
        store = self.open_store()
        g2 = self.issue(args={"a": 2})
        self.assertTrue(store.consume(g2))
        self.write(self.ledger, old[0])  # old state copy: other epoch than the witness
        self.write(self.grants, old[1])
        with self.assertRaises(ap.ApprovalError):
            self.open_store()
        retired = [n for n in os.listdir(self.wdir) if ".retired-" in n]
        self.assertEqual(len(retired), 1)  # evidence kept

    def test_witness_reset_alone_blocks_old_ledger(self):
        self.issue()
        self.wstore.reset()
        with self.assertRaises(ap.ApprovalError):
            self.open_store()


class CliTests(WitnessBase):
    def run_cli(self, *argv, stdin=""):
        import io
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), mock.patch("builtins.print") as pr:
            rc = ap.main(["--state-dir", self.state, *argv])
        return rc, pr

    def test_file_anchor_needs_explicit_acknowledgement(self):
        rc, _ = self.run_cli("--anchor-dir", self.anchor_dir, "recover")
        self.assertEqual(rc, 2)
        self.assertTrue(os.path.exists(self.ledger))

    def test_service_cli_refuses_file_anchor_without_acknowledgement(self):
        rc = svc.main(["--state-dir", self.state, "--anchor-dir", self.anchor_dir, "--socket", os.path.join(self.sockdir, "n.sock"), "--mcp-uid", "12345"])
        self.assertEqual(rc, 2)

    def test_exactly_one_anchor_source(self):
        with self.assertRaises(SystemExit):
            self.run_cli("--anchor-dir", self.anchor_dir, "--witness-socket", self.wsock, "recover")
        with self.assertRaises(SystemExit):
            self.run_cli("recover")

    def test_issue_via_cli_with_witness(self):
        rc, pr = self.run_cli("--witness-socket", self.wsock, "issue", "--principal", "alice", "--action", ta.ACTION,
                              "--class", "write", "--ttl", "60", stdin=json.dumps(ARGS))
        self.assertEqual(rc, 0)
        self.assertEqual(pr.call_args[0][0], ap.load_grants(self.grants)[0].id)

    def test_witness_cli_init_reset(self):
        d = os.path.join(self.tmp, "w2")
        os.mkdir(d, 0o700)
        with mock.patch("builtins.print"):
            self.assertEqual(aw.main(["--dir", d, "init"]), 0)
            self.assertEqual(aw.main(["--dir", d, "init"]), 2)  # never overwrites
            self.assertEqual(aw.main(["--dir", d, "reset"]), 0)
        self.assertEqual(len([n for n in os.listdir(d) if ".retired-" in n]), 1)
        self.assertEqual(aw.main(["--dir", os.path.join(self.tmp, "nodir"), "init"]), 2)

    def test_witness_serve_refuses_missing_state(self):
        d = os.path.join(self.tmp, "w3")
        os.mkdir(d, 0o700)
        self.assertEqual(aw.main(["--dir", d, "serve", "--socket", os.path.join(self.sockdir, "s.sock"), "--approval-uid", "99999"]), 2)


if __name__ == "__main__":
    unittest.main()
