from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from homelab_commander.api_tools import Binding, bindings
from homelab_commander.tools import REGISTRY
from homelab_commander.policy_runtime import (
    Actor, ConsumedApproval, DecisionAdapter, Outcome, PolicyStateError,
    PolicyStore, Request, Role, Scope,
)


OPERATOR = Actor("operator:fixture", Role.OPERATOR)
CLIENT = Actor("client:fixture", Role.EXTERNAL)
INTERNAL = Actor("service:fixture", Role.INTERNAL)


class DurablePolicyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "policy.sqlite3"
        self.now = 100
        self.store = PolicyStore(self.path, clock=lambda: self.now)
        self.adapter = DecisionAdapter(self.store)
        self.binding = next(b for b in bindings(REGISTRY).values()
                            if b.id == "proxmox.proxmox_guest_power")

    def request(self, actor=CLIENT, scope=Scope.CONNECTED_SYSTEM, *, target="fixture",
                action="start"):
        return Request.from_binding(actor, scope, self.binding,
                                    {"action": action, "target": target}, target=target)

    def test_persistent_revision_and_no_overwrite(self):
        v1 = Path(self.temp.name) / "legacy.json"
        v1.write_text('{"version":1,"identities":{}}')
        first = self.store.set_category(OPERATOR, 0, "virtualization", ask=False)
        second = self.store.set_action(OPERATOR, first.revision, "guest.start", forbidden=True)
        other = PolicyStore(self.path, clock=lambda: self.now)
        self.assertEqual(other.snapshot(), second)
        self.assertEqual(v1.read_text(), '{"version":1,"identities":{}}')
        with self.assertRaises(PolicyStateError):
            other.set_category(OPERATOR, first.revision, "virtualization", ask=True)
        self.assertEqual(other.snapshot(), second)
        with self.assertRaises(ValueError):
            other.set_action(OPERATOR, second.revision, "guest.start", ask="yes")
        self.assertEqual(other.snapshot(), second)

    def test_durable_pause_expiry_and_stop(self):
        request = self.request()
        self.assertEqual(self.adapter.decide(request), Outcome.ASK)
        pause = self.store.start_pause(OPERATOR, 0, 60)
        other = PolicyStore(self.path, clock=lambda: self.now)
        self.assertEqual(other.snapshot().pause_until, 160)
        adapter = DecisionAdapter(other)
        self.now = 159
        self.assertEqual(adapter.decide(request), Outcome.ALLOW)
        self.now = 160
        self.assertEqual(adapter.decide(request), Outcome.ASK)
        self.now = 161
        resumed = other.start_pause(OPERATOR, pause.revision, 60)
        self.assertEqual(adapter.decide(request), Outcome.ALLOW)
        other.stop_pause(OPERATOR, resumed.revision)
        self.assertEqual(adapter.decide(request), Outcome.ASK)

    def test_external_cannot_edit_or_activate_pause(self):
        for actor in (CLIENT, INTERNAL):
            for call in (
                lambda: self.store.start_pause(actor, 0, 3600),
                lambda: self.store.stop_pause(actor, 0),
                lambda: self.store.set_action(actor, 0, "guest.start", ask=False),
                lambda: self.store.set_category(actor, 0, "virtualization", forbidden=True),
            ):
                with self.assertRaises(PermissionError):
                    call()
        self.assertEqual(self.store.snapshot().revision, 0)
        for invalid in (False, 0, -1, 1.5, 2**64):
            with self.assertRaises(ValueError):
                self.store.start_pause(OPERATOR, 0, invalid)

    def test_actor_scope_and_ui_deliberate(self):
        self.assertEqual(self.adapter.decide(self.request(), operator_deliberate=True), Outcome.ASK)
        self.assertEqual(self.adapter.decide(self.request(OPERATOR), operator_deliberate=True), Outcome.ALLOW)
        self.assertEqual(self.adapter.decide(self.request(OPERATOR)), Outcome.ASK)
        for scope in (Scope.PLATFORM_READ, Scope.APPROVAL_REQUEST, Scope.PAUSE_REQUEST):
            self.assertEqual(self.adapter.decide(self.request(scope=scope)), Outcome.ALLOW)
        self.assertEqual(self.adapter.decide(self.request(scope=Scope.PLATFORM_WRITE)),
                         Outcome.DENY)
        for actor in (OPERATOR, INTERNAL):
            self.assertEqual(self.adapter.decide(self.request(actor, Scope.PLATFORM_WRITE)),
                             Outcome.ALLOW)
        with self.assertRaises(ValueError):
            self.request(scope="platform_read")

    def test_receipt_identity_target_digest_expiration_and_forbidden(self):
        request = self.request()
        receipt = ConsumedApproval(request, OPERATOR, 150)
        self.assertEqual(self.adapter.decide(request, consumed_approval=receipt), Outcome.ALLOW)
        for different in (self.request(Actor("client:other", Role.EXTERNAL)),
                          self.request(target="other"), self.request(action="shutdown"),
                          replace(request, operation_id="different")):
            self.assertEqual(self.adapter.decide(different, consumed_approval=receipt), Outcome.ASK)
        self.assertEqual(self.adapter.decide(request,
                         consumed_approval=replace(receipt, approving_operator=CLIENT)), Outcome.ASK)
        self.now = 150
        self.assertEqual(self.adapter.decide(request, consumed_approval=receipt), Outcome.ASK)
        self.now = 100
        s = self.store.set_action(OPERATOR, 0, "guest.start", forbidden=True)
        self.store.start_pause(OPERATOR, s.revision, 60)
        self.assertEqual(self.adapter.decide(request, consumed_approval=receipt), Outcome.DENY)
        self.assertEqual(self.adapter.decide(self.request(OPERATOR), operator_deliberate=True),
                         Outcome.DENY)

    def test_read_no_prompt(self):
        b = next(b for b in bindings(REGISTRY).values()
                 if b.id == "proxmox.proxmox_guest_status")
        r = Request.from_binding(CLIENT, Scope.CONNECTED_SYSTEM, b, {"target": "fixture"},
                                 target="fixture")
        self.assertEqual(r.actions, ())
        self.assertEqual(self.adapter.decide(r), Outcome.ALLOW)


if __name__ == "__main__":
    unittest.main()
