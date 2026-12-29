import unittest
from homelab_commander.ssh_packages import enrich_apt_policy
from homelab_commander.tune_candidates import valid_report, category_counts
from homelab_commander.host_client import _candidate_page

class TuneProvenanceTests(unittest.TestCase):
    def test_exact_available_version_and_unknown(self):
        rows = [dict(name=name, installed_version="1", available_version="2")
                for name in ("docker-ce", "mixed", "pve-name", "unseen")]
        enrich_apt_policy(rows, """docker-ce:
  Version table:
     2 500
        500 https://download.docker.com/linux/debian stable amd64 Packages
     1 500
        500 https://security.debian.org/debian-security stable amd64 Packages
mixed:
  Version table:
     2 500
        500 https://private:secret@download.proxmox.com/debian stable amd64 Packages
        500 https://private.example/debian stable amd64 Packages
pve-name:
  Version table:
     2 500
        500 https://deb.debian.org/debian stable amd64 Packages
""")
        self.assertEqual(rows[0]["category"], "docker")
        self.assertEqual(rows[1]["category"], "unknown")
        self.assertNotIn("origin", rows[1])
        self.assertEqual(rows[2]["category"], "linux")
        self.assertNotIn("category", rows[3])
        self.assertEqual(category_counts(rows), dict(linux=1, proxmox=0, docker=1, container=0, unknown=2))

    def test_full_counts_and_legacy_unknown(self):
        rows = [dict(name=f"p{i}", installed_version="1", available_version="2") for i in range(120)]
        rows[0].update(category="linux", origin="deb.debian.org")
        report = dict(status="checked_cached", manager="apt", metadata="local_cache", packages=rows, truncated=False)
        self.assertTrue(valid_report(report))
        page = _candidate_page(dict(report=report), 100)["report"]
        self.assertEqual(page["total"], 120)
        self.assertEqual(page["category_counts"]["unknown"], 119)
        self.assertEqual(len(page["packages"]), 20)
        report["truncated"] = True
        self.assertNotIn("category_counts", _candidate_page(dict(report=report), 0)["report"])
