"""Fresh shared state is initialized once and never overwrites operator config."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from homelab_commander import webhook_defaults, webhooks, webhook_out, platform_webhooks
from homelab_commander.web_incoming_webhooks import IncomingWebhookEditor
from homelab_commander.web_outgoing_webhooks import OutgoingWebhookEditor, receiver_display

class WebhookDefaultTests(unittest.TestCase):
    def test_empty_config_shared_and_idempotent(self):
        with TemporaryDirectory() as work:
            directory=Path(work)/"state"
            a={webhook_defaults.DEFAULT_STATE_ENV:str(directory)}
            b=dict(a)
            webhook_defaults.configure(a)
            incoming=IncomingWebhookEditor.from_env(a)
            outgoing=OutgoingWebhookEditor.from_env(a)
            self.assertEqual(incoming.config()["routes"],{})
            self.assertEqual(outgoing.targets(),{})
            self.assertEqual(outgoing.store().history(),[])
            self.assertEqual(Path(a[webhooks.CONFIG]).stat().st_mode & 0o777,0o600)
            self.assertEqual(Path(a[webhook_out.ENV]).stat().st_mode & 0o777,0o600)
            user_data={"destinations":{"fixture":{"url":"https://example.invalid/no-send","events":[]}}}
            Path(a[webhook_out.ENV]).write_text(json.dumps(user_data))
            webhook_defaults.configure(b)
            self.assertEqual(a,b)
            self.assertEqual(outgoing.targets(),user_data["destinations"])
            self.assertFalse(outgoing.store().deliver_one())

    def test_preserve_explicit_paths_and_unconfigured_legacy_mode(self):
        with TemporaryDirectory() as work:
            directory=Path(work)/"state"
            custom={webhook_defaults.DEFAULT_STATE_ENV:str(directory),webhooks.CONFIG:"/configured/incoming.json",
                    webhook_out.ENV:"/configured/outgoing.json"}
            before=dict(custom)
            webhook_defaults.configure(custom)
            self.assertEqual(custom,before)
            self.assertEqual(list(directory.iterdir()),[])
            legacy={}
            webhook_defaults.configure(legacy)
            self.assertEqual(legacy,{})

    def test_receiver_presentation_hides_embedded_credentials(self):
        shown=receiver_display("https://user:pass@example.invalid:8443/path-secret?token=query-secret")
        self.assertEqual(shown,"https://example.invalid:8443/…?…")
        self.assertNotIn("secret",shown)
        self.assertNotIn("pass",shown)
