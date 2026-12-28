"""Approval rendering regressions without an HTTP listener."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from homelab_commander.ai_clients import AiClients
from homelab_commander.approvals import params_digest
from homelab_commander.http_mcp_identity import external_actor
from homelab_commander.policy_runtime import Actor, Request, Role, Scope
from homelab_commander.semantic_approvals import SemanticApprovalQueue
from homelab_commander.web_policy import PolicyPages

OP = Actor("operator:test", Role.OPERATOR)


class ApprovalDisplayTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = Path(self.temp.name)
        self.registry = AiClients(folder / "clients")
        self.queue = SemanticApprovalQueue(folder / "queue", clock=lambda: 100)
        self.pages = PolicyPages(None, self.queue, OP, client_registry=self.registry)

    def park(self, actor, args):
        return self.queue.park(Request(actor, Scope.CONNECTED_SYSTEM, "host-agent.exec", "host:lab",
                                       params_digest(args), ("shell.command",)), args)

    def test_names_and_redacted_visible_command(self):
        client, _ = self.registry.create_token(OP, "Kitchen assistant")
        actor = Actor("ai:" + client, Role.EXTERNAL)
        self.park(actor, {"argv": ["systemctl", "restart", "secret-argument"], "other": "fixture-secret"})
        body = self.pages.approvals("csrf", "en")
        self.assertIn("Kitchen assistant", body)
        self.assertNotIn(actor.identity, body)
        self.assertNotIn("Client identity", body)
        self.assertIn("Command: <code>systemctl restart [redacted]</code>", body)
        self.assertNotIn("secret-argument", body)
        self.assertNotIn("fixture-secret", body)
        self.assertIn("Target: host:lab", body)
        self.assertIn("Waiting for decision", body)
        self.assertIn("data-approval-refresh", body)

    def test_notification_resolves_identity_and_redacts_arguments(self):
        client, _ = self.registry.create_token(OP, "Kitchen assistant")
        actor = Actor("ai:" + client, Role.EXTERNAL)
        self.park(actor, {"argv": ["systemctl", "restart", "secret-argument"]})
        row = self.queue.waiting(OP)[0]
        details = self.pages.notification_details(row, "en")
        self.assertEqual(details["initiator"], "Kitchen assistant")
        self.assertEqual(details["target"], "host:lab")
        self.assertEqual(details["command"], "systemctl restart [redacted]")
        self.assertNotIn("secret-argument", str(details))
        self.assertNotIn(actor.identity, str(details))

    def test_legacy_oidc_mapping_and_unknown(self):
        identity = SimpleNamespace(claims={"iss": "https://issuer.example"}, client_id="client", subject="subject")
        actor = external_actor(identity)
        self.park(actor, {"shell": "docker restart private"})
        body = self.pages.approvals("csrf", "de")
        self.assertIn("Nicht zugeordnete Verbindung", body)
        self.assertNotIn("<details><summary>Client-Identit", body)
        # Legacy naming still needs an opaque value in its hidden form, never visible text.
        self.assertIn('name="identity" value="' + actor.identity + '"', body)
        self.assertNotIn(">" + actor.identity + "<", body)
        self.registry.register_oidc(OP, "Mapped client", issuer=identity.claims["iss"], oauth_client="client", subject="subject")
        mapped = self.pages.approvals("csrf", "en")
        self.assertIn("Mapped client", mapped)
        self.assertNotIn(actor.identity, mapped)
        wrong = external_actor(SimpleNamespace(claims=identity.claims, client_id="client", subject="other"))
        self.assertIsNone(self.registry.identity_metadata(OP, wrong.identity))

    def test_display_mapping_keeps_legacy_authorization(self):
        from homelab_commander.web_ai_clients import AiClientPages
        identity = SimpleNamespace(claims={"iss": "https://issuer.example"}, client_id="client", subject="subject")
        actor = external_actor(identity)
        self.park(actor, {"shell": "true"})
        self.assertTrue(self.registry.legacy_oidc_allowed(actor))
        self.assertIn("Unidentified connection", self.pages.approvals("csrf", "en"))
        AiClientPages(self.registry, OP).apply({"command": "label-legacy", "identity": actor.identity, "label": "Chat app"})
        self.assertTrue(self.registry.legacy_oidc_allowed(actor))
        self.assertIsNone(self.registry.resolve_oidc(identity))
        self.assertIn("Chat app", self.pages.approvals("csrf", "de"))
        self.assertEqual(self.pages.notification_details(self.queue.waiting(OP)[0], "de")["initiator"], "Chat app")
        self.assertIn("Chat app", AiClientPages(self.registry, OP).page("csrf", "de"))

    def test_actual_status_and_no_replay(self):
        actor = Actor("ai:" + self.registry.create_token(OP, "Named")[0], Role.EXTERNAL)
        job = self.park(actor, {"argv": ["docker", "restart", "app"]})
        self.queue.decide(OP, job, approve=True)
        self.assertIn("Approved; waiting to start", self.pages.approvals("x", "en"))
        self.queue.claim(actor, job)
        self.assertIn("Started; outcome not yet known", self.pages.approvals("x", "en"))
        self.assertIsNone(self.queue.claim(actor, job))
        self.queue.finish(actor, job, success=True)
        self.assertIn("Completed", self.pages.approvals("x", "en"))
        denied = self.park(actor, {"argv": ["docker", "stop", "app"]})
        self.queue.decide(OP, denied, approve=False)
        self.assertIn("Abgelehnt", self.pages.approvals("x", "de"))
