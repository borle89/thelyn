"""Presentation labels never determine external actor authorization."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from homelab_commander.actor_display import actor_label
from homelab_commander.ai_clients import AiClients
from homelab_commander.http_mcp_identity import external_actor
from homelab_commander.policy_runtime import Actor, Role
from homelab_commander.web_triage import actor_display
from homelab_commander.web_ui import _actor_markup


class ActorDisplayTest(unittest.TestCase):
    def test_registered_oidc_and_token_labels_across_views(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = AiClients(Path(directory) / 'clients')
            operator = Actor('operator:test', Role.OPERATOR)
            token, _ = registry.create_token(operator, 'Same name')
            verified = SimpleNamespace(claims={'iss': 'https://issuer.example'}, client_id='client', subject='subject')
            old = external_actor(verified).identity
            registered = registry.register_oidc(operator, 'Same name', issuer=verified.claims['iss'], oauth_client='client', subject='subject')
            names = registry.identity_names(operator)
            for identity in ('ai:' + token, 'ai:' + registered, old):
                self.assertEqual(registry.identity_metadata(operator, identity), ('Same name', True))
                self.assertEqual(actor_label(identity, names.get, lambda en, de: en), 'Same name')
                self.assertEqual(actor_display(names, lambda en, de: de)(identity), 'Same name')
                markup = _actor_markup(identity, names)
                self.assertIn('Same name', markup)
                self.assertNotIn(identity, markup)
            registry.revoke(operator, registered)
            self.assertEqual(registry.identity_metadata(operator, old), ('Same name', False))
            self.assertEqual(actor_label(old, registry.identity_names(operator).get, lambda en, de: de), 'Same name (widerrufen)')

    def test_fallbacks_and_escaping(self):
        for identity in ('oidc:' + 'a' * 43, 'ai:' + 'a' * 32):
            self.assertEqual(actor_label(identity, None, lambda en, de: en), 'Unidentified connection')
            self.assertEqual(actor_display({}, lambda en, de: de)(identity), 'Nicht zugeordnete Verbindung')
            markup = _actor_markup(identity, {identity: ('<client>', True)})
            self.assertIn('&lt;client&gt;', markup)
            self.assertNotIn(identity, markup)
            self.assertNotIn(identity, _actor_markup(identity, {}))
        self.assertEqual(actor_label('ce-operator:1', None, lambda en, de: de), 'Betreiber')

    def test_registered_revocation_takes_precedence_over_legacy_display_name(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = AiClients(Path(directory) / 'clients')
            operator = Actor('operator:test', Role.OPERATOR)
            verified = SimpleNamespace(claims={'iss': 'https://issuer.example'}, client_id='client', subject='subject')
            legacy = external_actor(verified)
            registry.label_legacy_identity(operator, legacy.identity, 'Old name')
            self.assertTrue(registry.legacy_oidc_allowed(legacy))
            client = registry.register_oidc(operator, 'Registered name', issuer=verified.claims['iss'],
                                            oauth_client=verified.client_id, subject=verified.subject)
            registry.revoke(operator, client)
            self.assertFalse(registry.legacy_oidc_allowed(legacy))
            self.assertEqual(registry.identity_metadata(operator, legacy.identity), ('Registered name', False))
            self.assertEqual(actor_label(legacy.identity, registry.identity_names(operator).get,
                                         lambda en, de: en), 'Registered name (revoked)')
