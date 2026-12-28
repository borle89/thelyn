"""Retention and polling against disposable inboxes."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander import monitoring_events, webhooks
from homelab_commander.web_incoming_webhooks import IncomingWebhookEditor, render


class Retention(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "inbox.sqlite"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"inbox": str(self.path), "routes": {
            "mon": {"monitoring": {"source_format": "kuma"}}, "legacy": {}}}))
        self.config.chmod(0o600)
        self.env = {webhooks.CONFIG: str(self.config)}
        self.box = webhooks.Inbox(self.path)
        self.box.initialize()

    def test_expiry_boundary_restart_and_polling(self):
        settings = webhooks.load_settings(self.env)
        first, _ = self.box.append("mon", None, b'{}')
        second, _ = self.box.append("mon", None, b'{}')
        legacy, _ = self.box.append("legacy", None, b'{}')
        with closing(self.box._connect()) as db, db:
            db.execute("UPDATE events SET received_at='2026-01-01T00:00:00+00:00' WHERE id IN (?,?)", (first['id'], legacy['id']))
            db.execute("UPDATE events SET received_at='2026-01-02T00:00:00+00:00' WHERE id=?", (second['id'],))
        self.box.prune(settings, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
        page = self.box.list("mon", 0, 1)
        self.assertTrue(page['cursor_expired'])
        self.assertEqual(page['expired_through'], 1)
        self.assertEqual(page['last_scanned'], 2)
        self.assertEqual(len(page['events']), 1)
        self.assertIsNotNone(self.box.read('legacy', legacy['id']))
        self.assertFalse(self.box.list('mon', 1, 10)['cursor_expired'])
        self.box.prune(settings, now=datetime(2026, 2, 2, tzinfo=timezone.utc))
        webhooks.Inbox(self.path).initialize()
        third, _ = webhooks.Inbox(self.path).append('mon', None, b'{}')
        self.assertEqual(third['seq'], 3)
        self.assertTrue(self.box.list('mon', 1, 10)['cursor_expired'])
        self.assertEqual(self.box.list('mon', 2, 10)['events'][0]['seq'], 3)
        with patch.dict('os.environ', self.env):
            result = monitoring_events.events('mon', after=1)
        self.assertTrue(result['cursor_expired'])
        self.assertEqual(result['last_scanned'], 3)

    def test_config_persistence_and_validation(self):
        editor = IncomingWebhookEditor(self.env)
        config = editor.config()
        editor.save({'csrf': ['x'], 'action': ['retention'], 'revision': [editor.revision(config)], 'retention_days': ['7']})
        self.assertEqual(webhooks.load_settings(self.env).retention_days, 7)
        config = editor.config()
        with self.assertRaises((ValueError, webhooks.WebhookError)):
            editor.save({'csrf': ['x'], 'action': ['retention'], 'revision': [editor.revision(config)], 'retention_days': ['0']})
        self.assertEqual(webhooks.load_settings(self.env).retention_days, 7)

    def test_gap_between_retained_receipts_preserves_pagination(self):
        receipts = [self.box.append('mon', None, b'{}')[0] for _ in range(3)]
        with closing(self.box._connect()) as db, db:
            db.execute("UPDATE events SET received_at='2026-01-01T00:00:00+00:00' WHERE id=?", (receipts[1]['id'],))
            db.execute("UPDATE events SET received_at='2026-02-01T00:00:00+00:00' WHERE id IN (?,?)", (receipts[0]['id'], receipts[2]['id']))
        self.box.prune(webhooks.load_settings(self.env), now=datetime(2026, 2, 2, tzinfo=timezone.utc))
        first = self.box.list('mon', 0, 1)
        self.assertTrue(first['cursor_expired'])
        self.assertEqual(first['expired_through'], 2)
        self.assertEqual(first['last_scanned'], 1)
        self.assertEqual(first['next_after'], 1)
        second = self.box.list('mon', first['next_after'], 1)
        self.assertTrue(second['cursor_expired'])
        self.assertEqual([row['seq'] for row in second['events']], [3])
        self.assertFalse(self.box.list('mon', 2, 1)['cursor_expired'])

    def test_retention_status_is_rendered_in_both_languages(self):
        editor = IncomingWebhookEditor(self.env)
        for translate, label in ((lambda en, de: en, "Retention days"),
                                 (lambda en, de: de, "Aufbewahrungstage")):
            page = render(editor, "token", translate)
            self.assertIn(label, page)
            self.assertIn('value="30"', page)

    def test_worker_retries_failures_on_hourly_interval(self):
        settings = webhooks.load_settings(self.env)
        class Stop:
            calls = 0
            def is_set(self):
                return self.calls >= 2
            def wait(self, seconds):
                self.assert_interval = seconds
                self.calls += 1
        stop = Stop()
        with patch.object(self.box, "prune", side_effect=[OSError(), None]) as prune:
            webhooks._retention_worker(self.box, settings, None, stop)
        self.assertEqual(prune.call_count, 2)
        self.assertEqual(stop.assert_interval, 3600)

    def test_pages_continue_after_filtered_or_unrecognized_receipts(self):
        for _ in range(3):
            self.box.append('mon', None, b'{}')
        with patch.dict('os.environ', self.env):
            first = monitoring_events.events('mon', limit=2)
            last = monitoring_events.events('mon', after=first['last_scanned'], limit=2)
        self.assertEqual(first['last_scanned'], 2)
        self.assertEqual(first['next_after'], 2)
        self.assertEqual(last['last_scanned'], 3)
        self.assertIsNone(last['next_after'])

    def test_history_worker_keeps_retention_gap_visible_across_cycles(self):
        from threading import Event
        from homelab_commander.history_store import Store
        from homelab_commander.history_worker import webhook_cycle
        store = Store(self.root / 'history.sqlite')
        unrelated = {'time': '2026-01-02T00:00:00+00:00', 'source': 'audit', 'kind': 'audit',
                     'target': None, 'actor': None, 'event': 'unrelated', 'outcome': 'ok'}
        store.save_events([unrelated])
        pages = iter([
            {'events': [], 'cursor_expired': True, 'next_after': None},
            {'events': [], 'cursor_expired': False, 'next_after': None},
        ])
        read = lambda request: next(pages)
        since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for _ in range(2):
            _, state = webhook_cycle(store, 'mon', '-', 'inbox', since, Event(), read)
            self.assertIn('receipts expired before collection', state)
        self.assertTrue(store.progress('webhook:mon')['retention_gap'])
        self.assertIn('receipts expired', store.collection_status()[0]['status'])
        self.assertEqual(store.page({}, limit=10)[0][0]['event'], 'unrelated')


if __name__ == '__main__':
    unittest.main()
