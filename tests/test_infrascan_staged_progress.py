"""Staged inventory progress must never promote discarded page-local counts."""
import json
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from homelab_commander import infrascan, web_progress


def source(label, items, *, status="complete", **extra):
    return {"source": label, "target": "local", "status": status, "truncated": False,
            "items": items, **extra}


def row(identity, kind="host"):
    return {"id": identity, "native_id": identity, "kind": kind}


class StagedProgressTests(TestCase):
    def assert_public_events(self, events):
        for event in events:
            self.assertNotIn("retained_prefix", event)
            self.assertTrue(set(event) <= {"counts", "incomplete", "step", "status"}, event)
            self.assertNotIn("fixture-host-secret", json.dumps(event))

    def test_confirmed_installation_source_is_published_before_delayed_gateway(self):
        env = {infrascan.INSTALL_HOST_PROFILE_ENV: "/fixture-profile",
               "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/fixture-gateway"}
        events, reads = [], []
        local = source("installation.host", [row("fixture-host-secret")])
        unavailable = source("host-agent.profiles", [], status="unavailable")
        def gateway(*args, **kwargs):
            self.assertEqual(events, [{"counts": {"host": 1}, "incomplete": False}])
            return unavailable
        def read(request):
            reads.append(request)
            return infrascan.snapshot(env, **request["parameters"])
        with patch.object(infrascan, "_installation_host_source", return_value=local), \
             patch.object(infrascan, "_agent_profile_source", side_effect=gateway) as refresh, \
             web_progress.observe(events.append):
            result = infrascan.collect_inventory(read, refresh=True)
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual(len(reads), 1)
        self.assertEqual(result["sources"], [local, unavailable])
        self.assertEqual(events, [{"counts": {"host": 1}, "incomplete": False},
                                  {"counts": {"host": 1}, "incomplete": True}])
        self.assert_public_events(events)

    def test_oversized_initial_fleet_never_publishes_discarded_page_counts(self):
        targets = {f"target-{i:02}": {"socket": f"/socket-{i}"} for i in range(60)}
        records = [{"id": f"{i:064x}", "names": ["x" * 128], "state": "running"} for i in range(256)]
        env = {infrascan.DOCKER_TARGETS_ENV: "/fixture"}
        events, requests = [], []
        def read(request):
            result = infrascan.snapshot(env, **request["parameters"])
            requests.append((request, result.get("next_global_cursor")))
            return result
        with patch.object(infrascan, "read_docker_targets", return_value=targets), \
             patch.object(infrascan, "target_context", return_value=nullcontext()), \
             patch.object(infrascan.Docker, "list_containers", return_value=records) as provider, \
             web_progress.observe(events.append):
            result = infrascan.collect_inventory(read)
            observed_calls = provider.call_count
        self.assertTrue(requests[0][1], "initial oversized response must fall back globally")
        values = [event["counts"]["container"] for event in events if "container" in event.get("counts", {})]
        self.assertEqual(values[0:2], [256, 256], "first source, then actual retained response")
        self.assertEqual(values, sorted(values), "must not show a discarded multi-source count")
        self.assertEqual(values[-1], 60 * 256)
        self.assertEqual(len(result["sources"]), 60)
        self.assert_public_events(events)
        with patch.object(infrascan, "read_docker_targets", return_value=targets), \
             patch.object(infrascan, "target_context", return_value=nullcontext()), \
             patch.object(infrascan.Docker, "list_containers", return_value=records) as provider:
            infrascan.collect_inventory(lambda request: infrascan.snapshot(env, **request["parameters"]))
        self.assertEqual(provider.call_count, observed_calls, "progress must not add provider reads")

    def test_oversized_first_source_only_reports_returned_byte_split_rows(self):
        target = "a" * 12000
        targets = {target: {"socket": "/fixture"}}
        records = [{"id": f"{i:064x}", "names": ["x"], "state": "running"} for i in range(250)]
        env = {infrascan.DOCKER_TARGETS_ENV: "/fixture"}
        events, pages = [], []
        def read(request):
            result = infrascan.snapshot(env, **request["parameters"])
            pages.append(result)
            return result
        with patch.object(infrascan, "read_docker_targets", return_value=targets), \
             patch.object(infrascan, "target_context", return_value=nullcontext()), \
             patch.object(infrascan.Docker, "list_containers", return_value=records), \
             web_progress.observe(events.append):
            result = infrascan.collect_inventory(read)
        self.assertTrue(pages[0].get("next_global_cursor"))
        first_count = len(pages[0]["sources"][0]["items"])
        self.assertLess(first_count, 250)
        values = [event["counts"]["container"] for event in events]
        self.assertEqual(values[0], first_count)
        self.assertEqual(values[-1], 250)
        self.assertEqual(values, sorted(values))
        self.assertEqual(result["sources"][0]["status"], "complete")
        self.assert_public_events(events)

    def test_map_continuations_deduplicate_and_preserve_revision_or_unavailable(self):
        key_a, key_b = "docker|a", "docker|b"
        a = dict(source("docker", [row("same", "container")], status="partial",
                        page_revision="r1", next_cursor="a"), target="a", truncated=True)
        b = dict(source("docker", [row("same", "container")], status="partial",
                        page_revision="r1", next_cursor="b"), target="b", truncated=True)
        events, calls = [], []
        def read(request):
            calls.append(request["parameters"])
            web_progress.emit(counts={"container": 999}, incomplete=False, retained_prefix=True)
            if len(calls) == 1:
                return {"version": 1, "sources": [a,b], "next_cursor": {key_a:"a",key_b:"b"}}
            return {"version": 1, "sources": [
                dict(source("docker", [row("new", "container")], page_revision="r2"),target="a"),
                dict(source("docker", [], status="unavailable"),target="b")]}
        # A mocked initial page below cannot advertise a retained prefix: simulate
        # only continuation frames with the hint to ensure they are suppressed.
        def guarded(request):
            if not calls:
                calls.append(request["parameters"])
                web_progress.emit(counts={"container": 999}, incomplete=False)
                return {"version":1,"sources":[a,b],"next_cursor":{key_a:"a",key_b:"b"}}
            return read(request)
        with web_progress.observe(events.append):
            result = infrascan.collect_inventory(guarded)
        self.assertEqual(calls, [{}, {"cursors": {key_a:"a",key_b:"b"}}])
        self.assertEqual([e["counts"] for e in events], [{"container":1},{"container":2}])
        self.assertTrue(all(e["incomplete"] for e in events))
        self.assertEqual([s["status"] for s in result["sources"]], ["partial","partial"])
        self.assert_public_events(events)

    def test_refresh_batch_does_not_publish_unmerged_local_counts_or_repeat_refresh(self):
        local = source("installation.host", [row("fixture-host-secret")])
        profile = dict(source("host-agent.profiles", [row("profile")],
                    refresh={"status":"completed","attempted":1,"updated":1,"next_cursor":"p"}), target="enrolled")
        events, calls = [], []
        def read(request):
            params = request["parameters"]
            calls.append(params)
            if len(calls) == 1:
                web_progress.emit(counts={"host":1}, incomplete=False, retained_prefix=True)
                return {"version":1,"sources":[local,profile],"next_refresh_cursor":"p"}
            web_progress.emit(counts={"host":999}, incomplete=False, retained_prefix=True)
            if len(calls) == 2:
                return {"version":1,"sources":[dict(profile,items=[],refresh={"status":"completed","attempted":1,"updated":1})]}
            return {"version":1,"sources":[local,dict(profile,refresh={"status":"completed"},items=[row("profile"),row("second")])]}
        with web_progress.observe(events.append):
            result = infrascan.collect_inventory(read, refresh=True)
        self.assertEqual(calls, [{"refresh_profiles":True},
            {"refresh_profiles":True,"refresh_cursor":"p","cursors":{"host-agent.profiles|enrolled":""}}, {}])
        self.assertEqual([e["counts"] for e in events], [{"host":1},{"host":2}])
        self.assertEqual(result["sources"][1]["refresh"]["attempted"], 2)
        self.assertEqual(web_progress.counts(result["sources"])[0], {"host":3})
        self.assert_public_events(events)
