"""Regression coverage for inventory continuations and large release listings."""
import io
import json
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from homelab_commander import infrascan
from homelab_commander.agent_release_source import connected_release_source
from homelab_commander.release_check import fetch_releases


class InventoryContinuationTests(TestCase):
    def collect(self, targets, records, *, trace):
        env = {infrascan.DOCKER_TARGETS_ENV: "/fixture"}
        def read(request):
            self.assertLessEqual(len(json.dumps(request).encode()), 8192)
            result = infrascan.snapshot(env, **request["parameters"])
            self.assertLess(len(json.dumps(result).encode()), 4 * 1024 * 1024)
            trace.append((request, result.get("next_cursor"), result.get("next_global_cursor")))
            return result
        with patch.object(infrascan, "read_docker_targets", return_value=targets), \
             patch.object(infrascan, "target_context", return_value=nullcontext()), \
             patch.object(infrascan.Docker, "list_containers", return_value=records):
            return infrascan.collect_inventory(read)

    def test_map_to_global_transition_retains_pending_peers(self):
        targets = {f"target-{i:02}": {"socket": f"/socket-{i}"} for i in range(36)}
        records = [{"id": f"{i:064x}", "names": ["x" if i < 256 else "x" * 128],
                    "state": "running"} for i in range(512)]
        trace = []
        result = self.collect(targets, records, trace=trace)
        self.assertTrue(trace[0][1])
        self.assertTrue(any(cursor and req["parameters"].get("cursors")
                            for req, _, cursor in trace)
                        or any(req["parameters"].get("cursors") and follow
                               and len(follow) < len(req["parameters"]["cursors"])
                               for req, follow, _ in trace), "must traverse the map continuation")
        self.assertEqual(len(result["sources"]), 36)
        for source in result["sources"]:
            self.assertEqual(len({row["id"] for row in source["items"]}), 512)
            self.assertEqual(len(source["items"]), 512)
            self.assertEqual(source["status"], "complete")

    def test_long_target_name_compact_global_cursor(self):
        targets = {"a" * 4100: {"socket": "/fixture"}}
        records = [{"id": f"{i:064x}", "names": ["x"], "state": "running"} for i in range(257)]
        trace = []
        result = self.collect(targets, records, trace=trace)
        self.assertTrue(trace[0][2])
        self.assertLess(len(trace[0][2]), 256)
        self.assertEqual(len(result["sources"][0]["items"]), 257)
        self.assertEqual(result["sources"][0]["status"], "complete")

    def test_byte_split_stable_revision_remains_complete(self):
        targets = {"a" * 12000: {"socket": "/fixture"}}
        records = [{"id": f"{i:064x}", "names": ["x"], "state": "running"} for i in range(250)]
        trace = []
        result = self.collect(targets, records, trace=trace)
        self.assertTrue(trace[0][2], "must split an otherwise complete source by bytes")
        source = result["sources"][0]
        self.assertEqual(len({row["id"] for row in source["items"]}), 250)
        self.assertEqual(source["status"], "complete")
        self.assertFalse(source["truncated"])

    def test_unfinished_refresh_cannot_become_complete_on_final_page(self):
        def read(request):
            if not request["parameters"].get("cursors"):
                return {"version": 1, "sources": [{"source": "host-agent.profiles", "target": "enrolled",
                        "status": "partial", "truncated": True, "items": [{"id": "a"}],
                        "refresh": {"status": "in_progress", "attempted": 1},
                        "next_cursor": "a"}], "next_cursor": {"host-agent.profiles|enrolled": "a"}}
            return {"version": 1, "sources": [{"source": "host-agent.profiles", "target": "enrolled",
                    "status": "complete", "truncated": False, "items": [{"id": "b"}]}]}
        source = infrascan.collect_inventory(read, refresh=True)["sources"][0]
        self.assertEqual(source["refresh"]["status"], "in_progress")
        self.assertEqual(source["status"], "partial")
        self.assertEqual(len(source["items"]), 2)


class ReleaseCatalogPaginationTests(TestCase):
    def test_public_catalog_terminates_after_1000_full_rows(self):
        seen = []
        def opener(request, timeout):
            p = int(request.full_url.split("page=")[-1])
            seen.append(p)
            rows = [{"tag_name": f"v1.0.{i}", "draft": False, "assets": []}
                    for i in range((p-1)*100, min(p*100, 1000))]
            return io.BytesIO(json.dumps(rows).encode())
        self.assertEqual(len(fetch_releases("https://example.test/releases", opener)), 1000)
        self.assertEqual(seen, list(range(1, 12)))

    def test_connected_catalog_terminates_after_1000_full_rows(self):
        seen = []
        def get(path):
            p = int(path.split("page=")[-1])
            seen.append(p)
            return [{"tag_name": f"v1.0.{i}", "draft": False, "assets": []}
                    for i in range((p-1)*50, min(p*50, 1000))]
        env = {"HOMELAB_COMMANDER_GITEA_URL": "https://repository.example.invalid",
               "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "fixture"}
        with patch("homelab_commander.gitea._get", side_effect=get):
            self.assertEqual(len(connected_release_source({"repository": "owner/repo"}, env).release_catalog()), 1000)
        self.assertEqual(seen, list(range(1, 22)))

    def test_public_catalog_repeated_page_reports_failure(self):
        rows = [{"tag_name": f"v1.0.{i}", "draft": False, "assets": []} for i in range(100)]
        with self.assertRaisesRegex(ValueError, "repeated a page"):
            fetch_releases("https://example.test/releases", lambda *_args, **_kw: io.BytesIO(json.dumps(rows).encode()))
