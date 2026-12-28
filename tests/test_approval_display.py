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
        self.assertIn("Command: <code>systemctl restart [redacted]</code>", body)
        self.assertNotIn("secret-argument", body)
        self.assertNotIn("fixture-secret", body)
        self.assertIn("Target: host:lab", body)
        self.assertIn("Waiting for decision", body)
        self.assertIn("data-approval-refresh", body)

    def test_legacy_oidc_mapping_and_unknown(self):
        identity = SimpleNamespace(claims={"iss": "https://issuer.example"}, client_id="client", subject="subject")
        actor = external_actor(identity)
        self.park(actor, {"shell": "docker restart private"})
        body = self.pages.approvals("csrf", "de")
        self.assertIn("Unbenannter OIDC-Client", body)
        self.assertIn("<details><summary>Client-Identit", body)
        self.registry.register_oidc(OP, "Mapped client", issuer=identity.claims["iss"], oauth_client="client", subject="subject")
        self.assertIn("Mapped client", self.pages.approvals("csrf", "en"))
        wrong = external_actor(SimpleNamespace(claims=identity.claims, client_id="client", subject="other"))
        self.assertIsNone(self.registry.identity_metadata(OP, wrong.identity))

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
