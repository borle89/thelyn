import unittest
from uuid import uuid4
from homelab_commander.web_progress import Jobs, observe, step, inventory

class LiveJobsTest(unittest.TestCase):
    def test_existing_job_snapshot_and_result(self):
        store=Jobs(); job=str(uuid4())
        self.assertTrue(store.begin(job,"diagnosis"))
        self.assertFalse(store.begin(job,"diagnosis"))
        with observe(lambda event:store.progress(job,event)):
            step("engine")
            self.assertEqual(store.snapshot(job)["steps"],{"engine":"running"})
            step("engine","works")
            inventory([{"status":"complete","items":[{"kind":"vm","id":"p/1"},{"kind":"vm","id":"p/1"}]},
                       {"status":"partial","items":[{"kind":"vm","id":"p/2"},{"kind":"container","id":"d/1"}]}])
        self.assertEqual(store.snapshot(job)["counts"],{"container":1,"vm":2})
        self.assertTrue(store.snapshot(job)["incomplete"])
        store.finish(job,303,"/operator/triage/start?result_id=fixture")
        self.assertEqual(store.result(job)[0],303)
        self.assertEqual(store.snapshot(job)["state"],"completed")
    def test_no_invented_bytes_or_status(self):
        store=Jobs(); job=str(uuid4()); store.begin(job,"update")
        store.progress(job,{"phase":"download","bytes":42})
        self.assertIsNone(store.snapshot(job)["total"])
        store.progress(job,{"phase":"download","bytes":42,"total":100})
        self.assertEqual(store.snapshot(job)["total"],100)
        store.progress(job,{"phase":"install"})
        self.assertIsNone(store.snapshot(job)["total"])
        store.finish(job,502)
        self.assertEqual(store.snapshot(job)["state"],"failed")

    def test_docker_download_counts_only_actual_reported_bytes(self):
        from homelab_commander.docker_images import DownloadProgress
        events=[]
        with observe(events.append):
            tracker=DownloadProgress()
            tracker.record({"id":"one","status":"Pulling fs layer"})
            tracker.record({"id":"two","status":"Pulling fs layer"})
            tracker.record({"id":"one","status":"Downloading","progressDetail":{"current":10,"total":20}})
            self.assertIsNone(events[-1]["total"])
            tracker.record({"id":"two","status":"Already exists"})
            self.assertEqual((events[-1]["bytes"],events[-1]["total"]),(10,20))
            tracker.record({"id":"one","status":"Extracting","progressDetail":{"current":500,"total":900}})
            self.assertEqual((events[-1]["bytes"],events[-1]["total"]),(20,20))

    def test_real_stdio_inventory_progress_counts_without_names(self):
        import os,json,subprocess,sys
        from pathlib import Path
        from datetime import datetime,timezone
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as work:
            profile=Path(work)/"profile.json"
            profile.write_text(json.dumps({"schema_version":1,"scope":"installation-os",
                "observed_at":datetime.now(timezone.utc).isoformat(),"hostname":"fixture-host",
                "operating_system":"Debian","platform":"x86_64","logical_cpus":4,
                "memory_bytes":1000,"root_total_bytes":10000,"runtimes":["docker"],"package_managers":["apt-get"]}))
            env={k:v for k,v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
            env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1]/"src"),
                       HOMELAB_COMMANDER_INSTALL_HOST_PROFILE=str(profile),
                       HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET=str(Path(work)/"absent.sock"))
            messages=[
                {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}},
                {"jsonrpc":"2.0","method":"notifications/initialized"},
                {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"operation_query",
                    "arguments":{"operation":"infrascan.snapshot","parameters":{"refresh_profiles":True}},
                    "_meta":{"progressToken":"fixture-progress"}}}]
            run=subprocess.run([sys.executable,"-B","-m","homelab_commander.server"],cwd=work,env=env,
                input="".join(json.dumps(m)+"\n" for m in messages),text=True,capture_output=True,timeout=10)
            self.assertEqual(run.returncode,0,run.stderr)
            frames=list(map(json.loads,run.stdout.splitlines()))
            progress=[f["params"] for f in frames if f.get("method")=="notifications/progress"]
            self.assertEqual([f["progress"] for f in progress],[1,2])
            self.assertTrue(all(f["progressToken"]=="fixture-progress" for f in progress))
            payloads = [json.loads(f["message"]) for f in progress]
            self.assertEqual(payloads,
                [{"counts":{"host":1},"incomplete":False,"retained_prefix":True},
                 {"counts":{"host":1},"incomplete":True}])
            # Older external progress consumers can ignore the additive hint:
            # the previous count/incomplete values, tokens and ordering are unchanged.
            self.assertEqual([{k: e[k] for k in ("counts", "incomplete")} for e in payloads],
                [{"counts":{"host":1},"incomplete":False},{"counts":{"host":1},"incomplete":True}])
            jobs = Jobs(); key = str(uuid4()); jobs.begin(key, "inventory")
            jobs.progress(key, payloads[0])
            self.assertEqual(jobs.snapshot(key)["counts"], {"host":1})
            self.assertNotIn("retained_prefix", jobs.snapshot(key))
            self.assertNotIn("fixture-host",json.dumps(progress))
            self.assertEqual(frames[-1]["id"],2)
            self.assertFalse(frames[-1]["result"]["isError"])

    def test_production_javascript_behavior_when_node_available(self):
        import shutil,subprocess
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from homelab_commander.web_progress import SCRIPT
        node=shutil.which("node")
        if not node:self.skipTest("Node runtime unavailable")
        with TemporaryDirectory() as work:
            script=Path(work)/"progress.js"
            script.write_text(SCRIPT)
            harness=Path(__file__).with_name("web_progress_browser_harness.cjs")
            result=subprocess.run([node,str(harness),str(script)],text=True,capture_output=True,timeout=10)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_last_completed_scan_counts_survive_view_reload_without_new_scan(self):
        from homelab_commander.web_progress import inventory_summary
        jobs=Jobs()
        jobs.remember_inventory([{"status":"complete","items":[{"kind":"vm","id":"vm/1"},{"kind":"vm","id":"vm/2"}]}])
        cached=jobs.last_inventory()
        self.assertEqual(cached,({"vm":2},False))
        changed=[{"status":"complete","items":[{"kind":"vm","id":"vm/3"}]}]
        self.assertIn("VMs: 2",inventory_summary(changed,lambda en,de:en,confirmed=cached))
        self.assertNotIn("VMs: 1",inventory_summary(changed,lambda en,de:en,confirmed=cached))
        jobs.remember_inventory(changed)
        self.assertEqual(jobs.last_inventory(),({"vm":1},False))
