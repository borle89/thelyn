import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander.package_cli import PackageError, Packages


MCP_V1 = "sha256:" + "1" * 64
MCP_V2 = "sha256:" + "2" * 64
AGENT_V1 = "sha256:" + "3" * 64


class PackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.packages = Packages(root / "versions.json", root / "compose.yaml")
        self.registry = {"example/mcp:v1": MCP_V1, "example/mcp:v2": MCP_V2, "example/agent:v1": AGENT_V1}
        self.cache = {}

    def engine(self, args, **kwargs):
        if args[:4] == ["docker", "image", "inspect", "--format"]:
            ref = args[-1]
            found = self.cache.get(ref, ref if ref in self.cache.values() else None)
            return subprocess.CompletedProcess(args, 0 if found else 1, (found or "")+"\n")
        if args[:3] == ["docker", "image", "tag"]:
            self.cache[args[-1]] = args[-2]
        if args[-2] == "pull" and args[1] == "compose":
            var = {"mcp": "COMMANDER_MCP_IMAGE", "agent": "COMMANDER_AGENT_IMAGE"}[args[-1]]
            ref = kwargs["env"][var]
            self.cache[ref] = self.registry[ref]
        return subprocess.CompletedProcess(args, 0)

    def test_select_and_rollback_only_one_component(self):
        with patch("homelab_commander.package_cli.subprocess.run", side_effect=self.engine) as engine:
            self.packages.update("mcp", "example/mcp:v1")
            original_agent = self.packages.update("agent", "example/agent:v1")
            self.packages.update("mcp", "example/mcp:v2")
            self.packages.rollback("mcp")
            self.packages.run("mcp")
        self.assertEqual(self.packages.status()["agent"], original_agent)
        self.assertEqual(self.packages.status()["mcp"]["current_id"], MCP_V1)
        self.assertEqual(self.packages.status()["mcp"]["previous_id"], MCP_V2)
        args, opts = engine.call_args
        self.assertEqual(args[0][-7:], ["run", "--rm", "-T", "--no-deps", "--pull", "never", "mcp"])
        self.assertEqual(opts["env"]["COMMANDER_MCP_IMAGE"], MCP_V1)

    def test_retagged_image_does_not_replace_recorded_rollback(self):
        with patch("homelab_commander.package_cli.subprocess.run", side_effect=self.engine) as engine:
            self.packages.update("mcp", "example/mcp:v1")
            self.cache["cached:old"] = MCP_V1
            self.packages.update("mcp", "example/mcp:v2")
            self.cache["example/mcp:v1"] = MCP_V2
            self.packages.rollback("mcp")
            self.packages.run("mcp")
        args, opts = engine.call_args
        used = opts["env"]["COMMANDER_MCP_IMAGE"]
        self.assertNotEqual(used, "example/mcp:v1")
        self.assertEqual(used, MCP_V1)
        self.assertEqual(args[0][-3:], ["--pull", "never", "mcp"])

    def test_tag_moves_at_compose_dispatch_without_replacing_selected_bytes(self):
        def remap_on_run(args, **kwargs):
            if "run" in args:
                self.cache["example/mcp:v1"] = MCP_V2
                ref = kwargs["env"]["COMMANDER_MCP_IMAGE"]
                resolved = self.cache.get(ref, ref)
                self.assertEqual(resolved, MCP_V1)
            return self.engine(args, **kwargs)

        with patch("homelab_commander.package_cli.subprocess.run", side_effect=remap_on_run):
            self.packages.update("mcp", "example/mcp:v1")
            self.cache["keep:v1"] = MCP_V1
            self.packages.run("mcp")
        self.assertEqual(self.cache["example/mcp:v1"], MCP_V2)

    def test_missing_old_bytes_do_not_change_package_selection(self):
        with patch("homelab_commander.package_cli.subprocess.run", side_effect=self.engine):
            self.packages.update("mcp", "example/mcp:v1")
            self.packages.update("mcp", "example/mcp:v2")
            self.cache["example/mcp:v1"] = MCP_V2
            before = self.packages.path.read_bytes()
            with self.assertRaises(PackageError):
                self.packages.rollback("mcp")
        self.assertEqual(self.packages.path.read_bytes(), before)

    def test_cli_install_update_rollback_without_mcp_or_ai(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            command = root / "docker"
            log = root / "docker.log"
            command.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "with open(os.environ['COMMANDER_TEST_LOG'], 'a') as log:\n"
                "    log.write(json.dumps([sys.argv[1:], os.environ.get('COMMANDER_MCP_IMAGE')]) + '\\n')\n"
                "if sys.argv[1:3] == ['image', 'inspect']:\n"
                "    print('sha256:' + sys.argv[-1][-1] * 64)\n"
            )
            command.chmod(0o700)
            state = root / "versions.json"
            base = [sys.executable, "-B", "-m", "homelab_commander.package_cli",
                    "--state", str(state), "--compose", str(root / "compose.yaml"),
                    "--compose", str(root / "compose.local-docker.yaml")]
            env = {"PATH": str(root), "COMMANDER_TEST_LOG": str(log),
                   "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
            for args in (("install", "mcp", "example/mcp:v1"), ("update", "mcp", "example/mcp:v2"),
                         ("rollback", "mcp"), ("run", "mcp")):
                subprocess.run(base + list(args), cwd=root, env=env, check=True, capture_output=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(sum(call[0][-2:] == ["pull", "mcp"] for call in calls), 2)
            self.assertEqual(calls[-1][1], MCP_V1)
            prefix = ["compose", "-f", str(root / "compose.yaml"),
                      "-f", str(root / "compose.local-docker.yaml")]
            self.assertTrue(all(call[0][:5] == prefix for call in calls if call[0][0] == "compose"))
            self.assertEqual(json.loads(state.read_text())["mcp"]["current_id"], MCP_V1)

    def test_failed_pull_leaves_current_selection_unchanged(self):
        with patch("homelab_commander.package_cli.subprocess.run", side_effect=self.engine) as engine:
            self.packages.update("mcp", "example/mcp:v1")
            initial = self.packages.path.read_bytes()
            engine.side_effect = subprocess.CalledProcessError(1, "docker")
            with self.assertRaises(subprocess.CalledProcessError):
                self.packages.update("mcp", "example/mcp:v2")
        self.assertEqual(self.packages.path.read_bytes(), initial)

    def test_select_pr_images_and_roll_back_without_pull(self):
        revisions = {MCP_V1: "a" * 40, MCP_V2: "b" * 40, AGENT_V1: "c" * 40}
        self.cache.update(self.registry)

        def engine(args, **kwargs):
            if args[:5] == ["docker", "image", "inspect", "--format", "{{json .}}"]:
                image_id = self.cache.get(args[-1])
                data = {"Id": image_id, "Config": {"Labels": {
                    "org.opencontainers.image.revision": revisions.get(image_id)}}}
                return subprocess.CompletedProcess(args, 0 if image_id else 1, json.dumps(data))
            return self.engine(args, **kwargs)

        with patch("homelab_commander.package_cli.subprocess.run", side_effect=engine) as call:
            agent = self.packages.update("agent", "example/agent:v1", local=True, expected_revision="c" * 40)
            self.packages.update("mcp", "example/mcp:v1", local=True, expected_revision="a" * 40)
            initial = self.packages.path.read_bytes()
            for image, wrong in (("example/mcp:v2", "d" * 40), ("example/mcp:missing", "b" * 40)):
                with self.assertRaises(PackageError):
                    self.packages.update("mcp", image, local=True, expected_revision=wrong)
                self.assertEqual(self.packages.path.read_bytes(), initial)
            self.packages.update("mcp", "example/mcp:v2", local=True, expected_revision="b" * 40)
            self.cache["keep:old"] = MCP_V1
            self.cache["example/mcp:v1"] = MCP_V2
            self.packages.rollback("mcp", local=True)
            self.packages.run("mcp")
            self.assertFalse(any(c.args[0][:2] == ["docker", "compose"] and "pull" in c.args[0]
                                 for c in call.call_args_list))
            self.assertEqual(call.call_args.kwargs["env"]["COMMANDER_MCP_IMAGE"], MCP_V1)
        self.assertEqual(self.packages.status()["agent"], agent)
        self.assertEqual(self.packages.status()["mcp"]["current_id"], MCP_V1)

    def test_offline_rollback_missing_previous_image_does_not_pull(self):
        with patch("homelab_commander.package_cli.subprocess.run", side_effect=self.engine) as call:
            self.packages.update("mcp", "example/mcp:v1")
            self.packages.update("mcp", "example/mcp:v2")
            del self.cache["example/mcp:v1"]
            original = self.packages.path.read_bytes()
            call.reset_mock()
            with self.assertRaises(PackageError):
                self.packages.rollback("mcp", local=True)
            self.assertFalse(any(c.args[0][:2] == ["docker", "compose"] for c in call.call_args_list))
            self.assertEqual(self.packages.path.read_bytes(), original)


class SelfUpdateQueueTests(unittest.TestCase):
    def test_submit_process_and_status(self):
        from homelab_commander.package_cli import self_update_operations, run_update_job, Packages
        from unittest.mock import patch
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as work:
            queue = Path(work) / "update.request"
            repo = "registry.example/commander"
            digest = "sha256:" + "a" * 64
            catalog = self_update_operations({
                "HOMELAB_COMMANDER_SELF_UPDATE_QUEUE": str(queue),
                "HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY": repo,
                "HOMELAB_COMMANDER_DOCKER_SOCKET": "/fixture/local.sock",
            })
            status = catalog["read"][0][2]
            submit = catalog["write"][0][2]
            self.assertEqual(status()["status"], "idle")
            def inspect_after_pull(_client, method, path, expected):
                self.assertEqual(status()["status"], "idle")
                self.assertFalse(queue.exists())
                self.assertEqual((method, path, expected),
                                 ("GET", f"/images/{repo}@{digest}/json", (200,)))
                return {"Id": digest, "RepoDigests": [f"{repo}@{digest}"]}

            with (patch("homelab_commander.docker_images._registry_header", return_value="auth-fixture") as auth,
                  patch("homelab_commander.docker_images._pull_stream") as pull,
                  patch("homelab_commander.docker.Docker._request", autospec=True,
                        side_effect=inspect_after_pull)):
                self.assertEqual(submit(digest)["status"], "queued")
                self.assertEqual(submit(digest)["status"], "busy")
                auth.assert_called_once_with("registry.example")
                pull.assert_called_once()
                client, query, credential = pull.call_args.args
                self.assertEqual(client.socket_path, "/fixture/local.sock")
                self.assertEqual(query, {"fromImage": f"{repo}@{digest}"})
                self.assertEqual(credential, "auth-fixture")
            with patch.object(Packages, "update_live", return_value={"status": "rolled_back"}) as update:
                out = run_update_job(Packages(Path(work) / "state", ()), queue, repo)
                update.assert_called_once_with(repo + "@" + digest)
            self.assertEqual(out["status"], "rolled_back")
            self.assertEqual(status()["status"], "rolled_back")

    def test_submit_fails_without_queue_if_registry_pull_fails(self):
        from homelab_commander.docker import DockerError
        from homelab_commander.package_cli import self_update_operations

        with tempfile.TemporaryDirectory() as work:
            queue = Path(work) / "update.request"
            repo = "registry.example/commander"
            digest = "sha256:" + "a" * 64
            env = {"HOMELAB_COMMANDER_SELF_UPDATE_QUEUE": str(queue),
                   "HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY": repo,
                   "HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG": "/fixture/targets.json",
                   "HOMELAB_COMMANDER_DOCKER_SOCKET": "/fixture/wrong.sock"}
            operations = self_update_operations(env)
            submit = operations["write"][0][2]
            targets = {"local": {"socket": "/fixture/worker.sock"},
                       "other": {"socket": "/fixture/other.sock"}}
            with (patch("homelab_commander.docker.read_docker_targets", return_value=targets),
                  patch("homelab_commander.docker_images.pull_image",
                        side_effect=DockerError("backend data must not be returned")) as pull):
                self.assertEqual(submit(digest), {"status": "failed_before_switch",
                    "phase": "image_prefetch", "reason": "image_not_confirmed"})
                pull.assert_called_once()
                client, image = pull.call_args.args
                self.assertEqual(client.socket_path, "/fixture/worker.sock")
                self.assertEqual(image, f"{repo}@{digest}")
            self.assertFalse(queue.exists())
            self.assertEqual(operations["read"][0][2](), {"status": "idle"})

            for targets in ({"only-other": {"socket": "/fixture/other.sock"}},
                            {"local": {"url": "https://remote.example"}}):
                with (self.subTest(targets=targets),
                      patch("homelab_commander.docker.read_docker_targets", return_value=targets),
                      patch("homelab_commander.docker_images.pull_image") as pull):
                    self.assertEqual(submit(digest), {"status": "failed_before_switch",
                        "phase": "image_prefetch", "reason": "local_docker_unavailable"})
                    pull.assert_not_called()
                    self.assertFalse(queue.exists())

    def test_public_update_keeps_registry_digest_and_local_identity_distinct(self):
        manifest = "sha256:" + "a" * 64
        ref = "registry.example/commander@" + manifest
        old = "sha256:" + "b" * 64
        for new in (manifest, "sha256:" + "c" * 64):
            with self.subTest(local_id=new), tempfile.TemporaryDirectory() as work:
                packages = Packages(Path(work) / "state", ())
                old_state = {"mcp": {"current": "registry.example/commander@" + old,
                                     "current_id": old, "previous": None}}
                packages._write(old_state)
                with patch.object(packages, "_identity", side_effect=lambda image: new if image == ref else image), \
                     patch.object(packages, "_compose") as compose, \
                     patch.object(packages, "_update_companions", return_value={}), \
                     patch("subprocess.check_output", side_effect=["1"*64, new+" healthy"]):
                    result = packages.update_live(ref)
                self.assertEqual(result["status"], "healthy")
                self.assertEqual(packages.status()["mcp"]["current"], ref)
                self.assertEqual(packages.status()["mcp"]["current_id"], new)
                self.assertEqual(compose.call_args_list[0].args, ("mcp",ref,"pull"))
                self.assertEqual(compose.call_args_list[1].args[1],new)

    def test_bad_health_restores_exact_image_without_committing_state(self):
        from homelab_commander.package_cli import Packages
        from unittest.mock import patch
        from pathlib import Path
        import tempfile

        old = "sha256:" + "a" * 64
        new = "sha256:" + "b" * 64
        ref = "registry.example/commander@" + new
        old_state = {"mcp": {"current": "registry.example/commander@" + old,
                             "current_id": old, "previous": None}}
        with tempfile.TemporaryDirectory() as work:
            packages = Packages(Path(work) / "state", ())
            packages._write(old_state)
            with patch.object(packages, "_identity", side_effect=lambda image: new if image == ref else image), \
                 patch.object(packages, "_compose") as compose, \
                 patch("subprocess.check_output", side_effect=["1"*64, new+" unhealthy", "2"*64, old+" healthy"]):
                result = packages.update_live(ref)
            self.assertEqual(result["status"], "rolled_back")
            self.assertEqual(compose.call_args.args[1], old)
            self.assertEqual(packages.status(), old_state)

class CompanionWorkerUpdateTests(unittest.TestCase):
    def run_update(self, work, services, *, workers=(), readbacks=(), failed=(), config_error=False):
        root=Path(work)
        manifest=root/"compose.yml"
        manifest.write_text("services: {}\n")
        old=MCP_V1;new=MCP_V2;ref="registry.example/commander@"+new
        packages=Packages(root/"selection.json",manifest)
        packages._write({"mcp":{"current":"registry.example/commander@"+old,
                                "current_id":old,"previous":None}})
        results=["1"*64,new+" healthy"]
        results.append(subprocess.CalledProcessError(1,["config"]) if config_error else json.dumps({"services":services}))
        results.extend(readbacks)
        commands=[]
        def worker_run(cmd,**kwargs):
            commands.append((cmd,kwargs))
            # The existing selected Core package must be committed before any
            # independent worker recreation, not rolled back because of it.
            self.assertEqual(packages._read()["mcp"]["current_id"],new)
            self.assertEqual(kwargs["env"]["COMMANDER_MCP_IMAGE"],new)
            self.assertEqual(cmd,["docker","compose","-f",str(manifest),
                                  "up","-d","--no-deps","--pull","never",cmd[-1]])
            if cmd[-1] in failed:
                raise subprocess.CalledProcessError(1,cmd)
            return subprocess.CompletedProcess(cmd,0)
        with patch.object(packages,"_identity",side_effect=lambda image:new if image==ref else image), \
             patch.object(packages,"_compose") as core, \
             patch("subprocess.check_output",side_effect=results) as readback, \
             patch("subprocess.run",side_effect=worker_run):
            result=packages.update_live(ref)
        self.assertEqual(result["status"],"healthy")
        self.assertEqual(result["image_id"],new)
        self.assertEqual(packages.status()["mcp"]["current_id"],new)
        self.assertEqual(core.call_count,2) # pull and activate, never companion-induced rollback
        self.assertEqual([cmd[-1] for cmd,_ in commands],list(workers))
        return result["companions"],[call.args[0] for call in readback.call_args_list]

    def test_absent_workers_and_similar_service_names_are_not_touched(self):
        with tempfile.TemporaryDirectory() as work:
            result,calls=self.run_update(work,{"mcp":{"image":MCP_V2},
                                            "web-ui":{"image":MCP_V2},"webhook-out-other":{"image":MCP_V2}})
        self.assertEqual(result,{"webhook-out":{"status":"not_configured"},"history":{"status":"not_configured"}})
        self.assertEqual(len(calls),3)

    def test_updates_only_exact_same_package_service_and_verifies_image_running(self):
        with tempfile.TemporaryDirectory() as work:
            result,calls=self.run_update(work,{"mcp":{"image":MCP_V2},"webhook-out":{"image":MCP_V2},
                            "history":{"image":"operator/custom:v1"},"web-ui":{"image":MCP_V2}},
                            workers=["webhook-out"],readbacks=["2"*64,MCP_V2+" true"])
        self.assertEqual(result["webhook-out"],{"status":"updated","image_id":MCP_V2})
        self.assertEqual(result["history"],{"status":"not_same_package"})
        self.assertEqual(calls[-2][-1],"webhook-out")
        self.assertEqual(calls[-1][-1],"2"*64)

    def test_worker_failure_and_running_image_mismatch_keep_core_success(self):
        with tempfile.TemporaryDirectory() as work:
            result,_=self.run_update(work,{"webhook-out":{"image":MCP_V2},"history":{"image":MCP_V2}},
                           workers=["webhook-out","history"],failed=["webhook-out"],
                           readbacks=["3"*64,MCP_V1+" true"])
        self.assertEqual(result,{"webhook-out":{"status":"unconfirmed","reason":"recreate_failed"},
                                 "history":{"status":"unconfirmed","reason":"running_image_unconfirmed"}})

    def test_both_workers_success_and_stopped_worker_is_not_success(self):
        with tempfile.TemporaryDirectory() as work:
            result,_=self.run_update(work,{"webhook-out":{"image":MCP_V2},"history":{"image":MCP_V2}},
                          workers=["webhook-out","history"],readbacks=["4"*64,MCP_V2+" true","5"*64,MCP_V2+" false"])
        self.assertEqual(result["webhook-out"]["status"],"updated")
        self.assertEqual(result["history"]["status"],"unconfirmed")

    def test_composerender_failure_does_not_change_successful_core(self):
        with tempfile.TemporaryDirectory() as work:
            result,_=self.run_update(work,{},config_error=True)
        self.assertEqual(result["webhook-out"],{"status":"unconfirmed","reason":"compose_config_unavailable"})
        self.assertEqual(result["history"],result["webhook-out"])

    def test_rollback_does_not_recreate_companions(self):
        old=MCP_V1;new=MCP_V2;ref="registry.example/commander@"+new
        with tempfile.TemporaryDirectory() as work:
            package=Packages(Path(work)/"state",())
            before={"mcp":{"current":"registry.example/commander@"+old,"current_id":old,"previous":None}}
            package._write(before)
            with patch.object(package,"_identity",side_effect=lambda image:new if image==ref else image), \
                 patch.object(package,"_compose"),patch.object(package,"_update_companions") as workers, \
                 patch("subprocess.check_output",side_effect=["1"*64,new+" unhealthy","2"*64,old+" healthy"]):
                result=package.update_live(ref)
            self.assertEqual(result,{"status":"rolled_back"})
            self.assertEqual(package.status(),before)
            workers.assert_not_called()

    def test_result_file_preserves_separate_worker_outcome(self):
        from homelab_commander.package_cli import run_update_job
        with tempfile.TemporaryDirectory() as work:
            root=Path(work);queue=root/"request.json";repo="registry.example/commander"
            Packages(queue,())._write({"status":"queued","image":repo+"@"+MCP_V2})
            result={"status":"healthy","image_id":MCP_V2,"companions":{
                "webhook-out":{"status":"unconfirmed","reason":"recreate_failed"},
                "history":{"status":"updated","image_id":MCP_V2}}}
            package=Packages(root/"state",())
            with patch.object(package,"update_live",return_value=result):
                actual=run_update_job(package,queue,repo)
            self.assertEqual(actual,result)
            self.assertEqual(json.loads(queue.with_suffix(".result").read_text())["companions"],result["companions"])
