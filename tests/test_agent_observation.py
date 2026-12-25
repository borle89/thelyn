import sqlite3
import unittest

from homelab_commander.agent_observation import AgentObservations, is_list, is_start


class AgentObservationTests(unittest.TestCase):
    def test_persists_and_scopes_deduplication(self):
        db = sqlite3.connect(":memory:")
        store = AgentObservations(db)
        event = {"id": "1" * 32, "watch_id": "2" * 32, "unit": "pihole-FTL.service",
                 "observed_at": "2026-12-21T12:31:30.000000001Z", "state": "failed"}
        batch = {"type": "observation_events", "events": [event], "discarded": 4}
        self.assertEqual(store.accept("alpha", batch), [event["id"]])
        self.assertEqual(store.accept("alpha", batch), [event["id"]])
        self.assertEqual(store.list("alpha", event["watch_id"], 20),
                         {"events": [event], "discarded_on_agent": 4})
        self.assertEqual(store.list("beta", event["watch_id"], 20)["events"], [])
        with self.assertRaises(ValueError):
            store.accept("alpha", {**batch, "events": [{**event, "state": "active"}]})
        with self.assertRaises(ValueError):
            store.accept("alpha", {**batch, "events": [{**event, "details": "raw log"}]})
        self.assertEqual(store.list("alpha", event["watch_id"], 20)["events"], [event])
        db.close()

    def test_manual_observation_contract(self):
        request = {"operation": "observation_start", "watch_id": "a" * 32, "unit": "dbus.service",
                   "duration_seconds": 15}
        self.assertTrue(is_start(request))
        self.assertFalse(is_start({**request, "duration_seconds": True}))
        self.assertFalse(is_start({**request, "unit": "--runtime.service"}))
        self.assertFalse(is_start({**request, "auto": True}))
        self.assertTrue(is_list({"operation": "observation_events", "watch_id": None, "limit": 20}))
