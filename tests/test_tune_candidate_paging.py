import asyncio
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from homelab_commander import host_client, tune_candidates, web_tune


def candidates(count):
    return [dict(name=f"pkg{i:03}", installed_version="1", available_version="2") for i in range(count)]


def report(rows, truncated=False):
    return dict(status="checked_cached", manager="apt", metadata="local_cache", packages=rows, truncated=truncated)


class CandidatePagingTests(unittest.TestCase):
    def test_select_later_page(self):
        snapshot = dict(status="checked_cached", evidence_state="fresh", connection="connected", report=report(candidates(120)))
        page = host_client._candidate_page(snapshot, 100)
        self.assertEqual(page["report"]["total"], 120)
        self.assertEqual(len(page["report"]["packages"]), 20)
        html = web_tune.render(["host"], "host", page, "token", lambda en, de: en, package_apply=True)
        self.assertIn('value="pkg119"', html)
        self.assertIn("Total candidates: 120", html)
        self.assertIn('candidate_offset=0', html)
        class Server:
            def invoke_operator(self, operation, params):
                self.operation, self.params = operation, params
                return {"isError": False, "content": [{"text": '{"status":"accepted","job_id":"' + "a" * 32 + '"}'}]}
        server = Server()
        web_tune.start_package_job(server, "ssh:host", "a" * 32, "selected", ["pkg119"])
        self.assertEqual(server.params["packages"], ["pkg119"])

    def test_native_pages_and_legacy_partial(self):
        rows = candidates(120)
        class Gateway:
            async def request(self, identity, req, expected=None):
                offset = req["offset"]
                return {**report(rows[offset:offset+100], offset + 100 < len(rows)), "offset": offset, "total": 120, "revision": "a" * 64}
        cache = object.__new__(tune_candidates.TuneCandidates)
        cache.gateway = Gateway()
        full = asyncio.run(cache._pages("host", object(), report(rows[:100], True)))
        self.assertEqual(full, report(rows))
        class Legacy:
            async def request(self, *args, **kwargs):
                return {"status": "invalid_arguments"}
        cache.gateway = Legacy()
        partial = report(rows[:100], True)
        self.assertEqual(asyncio.run(cache._pages("host", object(), partial)), partial)
        self.assertIsNone(host_client._candidate_page({"report": partial}, 0)["report"]["total"])

    def test_ssh_full_cache_and_later_page(self):
        from homelab_commander import ssh_packages
        output = "".join(f"pkg{i:03}/stable 2 amd64 [upgradable from: 1]\n" for i in range(120))
        with tempfile.TemporaryDirectory() as directory:
            profile = {"directory": Path(directory)}
            with patch.object(host_client, "_managed_argv", return_value=[]), patch.object(host_client, "_exchange", side_effect=[b"ID=ubuntu\n\n__HC_EXIT_0\n", (output + "\n__HC_EXIT_0\n").encode(), b"\n__HC_EXIT_1\n", b"\n__HC_EXIT_1\n"]):
                found = ssh_packages.check("box", profile, full=True)
            ssh_packages.record(profile, found)
            page = host_client._candidate_page(ssh_packages.snapshot(profile), 100)["report"]
            self.assertEqual((page["total"], page["packages"][-1]["name"]), (120, "pkg119"))

    def test_changed_revision_rejected(self):
        class Gateway:
            async def request(self, identity, req, expected=None):
                offset = req["offset"]
                return {**report(candidates(100) if not offset else candidates(20), not offset), "offset": offset, "total": 120, "revision": ("a" if not offset else "b") * 64}
        cache = object.__new__(tune_candidates.TuneCandidates)
        cache.gateway = Gateway()
        self.assertEqual(asyncio.run(cache._pages("host", object(), report(candidates(100), True)))["status"], "unavailable")
