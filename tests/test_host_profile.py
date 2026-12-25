import copy
import sqlite3
import unittest

from homelab_commander.host_profile import HostProfiles, valid_profile


def fixture():
    return {
        "schema_version": 1, "agent_version": "v0.1.0", "platform": "linux/arm64",
        "os": {"status": "observed", "source": "os-release", "distribution": "debian",
               "version": "13", "name": "Debian GNU/Linux 13"},
        "cpu": {"status": "partial", "source": "runtime-and-proc-cpuinfo",
                "logical_cpus": 4, "model": None},
        "memory": {"status": "observed", "source": "proc-meminfo", "total_bytes": 2147483648},
        "disks": {"status": "partial", "source": "sysfs-block-and-statfs", "root_total_bytes": None,
                  "items": [{"name": "sda", "size_bytes": 1073741824, "rotational": None}]},
        "network": {"status": "observed", "source": "net-interfaces",
                    "interfaces": [{"name": "eth0", "up": True, "mtu": 1500,
                                    "addresses": ["192.0.2.5/24", "2001:db8::5/64"],
                                    "addresses_complete": True}]},
        "package_managers": {"status": "observed", "source": "standard-linux-executable-paths",
                             "detected": ["apt-get"]},
        "runtimes": {"status": "not_detected", "source": "standard-linux-executable-paths", "detected": []},
    }


class HostProfileTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("CREATE TABLE agent(agent_id TEXT PRIMARY KEY); "
                              "INSERT INTO agent VALUES ('a'), ('b');")
        self.profile = HostProfiles(self.db, lambda: 1000)

    def test_persistence_identity_isolation_and_stale_state(self):
        self.assertEqual(self.profile.snapshot("a"), {
            "profile": None, "profile_observed_at": None, "profile_status": "unknown"})
        data = fixture()
        self.assertTrue(valid_profile(data))
        self.assertTrue(self.profile.accept("a", data))
        self.assertFalse(self.profile.accept("not-enrolled", data))
        self.assertEqual(self.profile.snapshot("b")["profile_status"], "unknown")
        self.assertEqual(self.profile.snapshot("a", current=True)["profile"], data)
        self.assertEqual(self.profile.snapshot("a", current=True)["profile_status"], "observed")
        reopened = HostProfiles(self.db)
        self.assertEqual(reopened.snapshot("a")["profile_status"], "stale")
        self.assertEqual(reopened.snapshot("a")["profile_observed_at"], "1970-01-01T00:16:40+00:00")

    def test_invalid_profiles_do_not_overwrite_evidence(self):
        data = fixture()
        self.assertTrue(self.profile.accept("a", data))
        mutations = [
            lambda d: d.update({"agent_id": "b"}),
            lambda d: d["network"]["interfaces"][0].update(addresses=["not-an-ip"]),
            lambda d: d["network"]["interfaces"][0].update(password="secret"),
            lambda d: d["disks"]["items"][0].update(size_bytes=-1),
            lambda d: d["memory"].update(total_bytes=True),
            lambda d: d["runtimes"].update(detected=["not-a-runtime"]),
            lambda d: d["cpu"].update(model="x" * 161),
            lambda d: d["network"].update(interfaces=d["network"]["interfaces"] * 33),
        ]
        for mutate in mutations:
            broken = copy.deepcopy(data)
            mutate(broken)
            self.assertFalse(valid_profile(broken))
            self.assertFalse(self.profile.accept("a", broken))
            self.assertEqual(self.profile.snapshot("a")["profile"], data)

    def test_development_agent_and_unknown_group(self):
        data = fixture()
        data["agent_version"] = "dev"
        data["memory"] = {"status": "unknown", "source": "proc-meminfo", "total_bytes": None}
        self.assertTrue(valid_profile(data))
