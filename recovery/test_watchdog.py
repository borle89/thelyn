from pathlib import Path
import tempfile
import unittest
import json
from turnback_events import record

from watchdog import tick


class WatchdogTest(unittest.TestCase):
    def test_consecutive_failures_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            starts = []
            def start():
                starts.append("start")
                return True
            for number in (1, 2):
                result = tick(state, lambda: False, start)
                self.assertEqual(result["failures"], number)
                self.assertFalse(starts)
            self.assertTrue(tick(state, lambda: False, start)["started"])
            tick(state, lambda: False, start)
            self.assertEqual(starts, ["start"])
            self.assertEqual(tick(state, lambda: True, start), {"failures": 0, "started": False})
            for _ in range(3):
                tick(state, lambda: False, start)
            self.assertEqual(starts, ["start", "start"])

    def test_failed_activation_is_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            starts = []
            def start():
                starts.append("start")
                return len(starts) == 2
            for _ in range(3):
                result = tick(state, lambda: False, start)
            self.assertFalse(result["started"])
            self.assertTrue(tick(state, lambda: False, start)["started"])
            self.assertEqual(len(starts), 2)


    def test_outage_receipt_emitted_once_per_confirmed_activation(self):
        with tempfile.TemporaryDirectory() as work:
            folder=Path(work)
            state=folder/"state.json"
            receipts=folder/"receipts"
            receipts.mkdir()
            emit=lambda kind,data,key: record(kind,data,key,directory=receipts)
            for _ in range(2):
                tick(state,lambda:False,lambda:True,emit=emit)
            self.assertEqual(list(receipts.iterdir()),[])
            tick(state,lambda:False,lambda:False,emit=emit)
            self.assertEqual(list(receipts.iterdir()),[])
            tick(state,lambda:False,lambda:True,emit=emit)
            tick(state,lambda:False,lambda:True,emit=emit)
            self.assertEqual(len(list(receipts.iterdir())),1)
            tick(state,lambda:True,lambda:True,emit=emit)
            for _ in range(3):
                tick(state,lambda:False,lambda:True,emit=emit)
            events=[json.loads(path.read_text()) for path in receipts.iterdir()]
            self.assertEqual(len({event["data"]["incident_id"] for event in events}),2)
            self.assertTrue(all(event["kind"]=="turnback.recovery_activated" for event in events))
