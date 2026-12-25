import unittest
from unittest.mock import call, patch

from homelab_commander.docker import Docker, DockerError


ID = "a" * 64


def response(running):
    return {"Id": ID, "Name": "/fixture", "Config": {"Env": ["FIXTURE=do-not-return"]},
            "State": {"Status": "running" if running else "exited", "Running": running}}


class DockerTests(unittest.TestCase):
    def setUp(self):
        self.client = Docker("/tmp/docker-test.sock")

    def test_remove_stopped_container_preserves_volumes_and_checks_absence(self):
        with patch.object(self.client, "_request", side_effect=[response(False), None, None]) as request:
            self.assertEqual(self.client.remove_container(ID), {"id": ID, "removed": True})
        self.assertEqual(request.call_args_list, [
            call("GET", f"/containers/{ID}/json", (200,)),
            call("DELETE", f"/containers/{ID}?force=false&v=false", (204,), decode=False),
            call("GET", f"/containers/{ID}/json", (404,), decode=False),
        ])

    def test_remove_running_container_and_short_id_are_refused(self):
        with patch.object(self.client, "_request", return_value=response(True)) as request:
            for selector in ("fixture", ID):
                with self.assertRaises(DockerError):
                    self.client.remove_container(selector)
            request.assert_called_once_with("GET", f"/containers/{ID}/json", (200,))

    def test_remove_incomplete_readback_is_indeterminate(self):
        with patch.object(self.client, "_request", side_effect=[response(False), None, DockerError("not gone")]):
            with self.assertRaisesRegex(DockerError, "removal not confirmed"):
                self.client.remove_container(ID)

    def test_list_does_not_expose_backend_fields(self):
        item = {"Id": ID, "Names": ["/fixture"], "State": "exited", "Labels": {"fixture": "not-returned"}}
        with patch.object(self.client, "_request", return_value=[item]) as request:
            self.assertEqual(self.client.list_containers(),
                             [{"id": ID, "names": ["fixture"], "state": "exited"}])
            request.assert_called_once_with("GET", "/containers/json?all=1", (200,))

    def test_start_and_stop_use_resolved_id_and_check_result(self):
        for verb, desired in (("start", True), ("stop", False)):
            with self.subTest(verb=verb), patch.object(
                    self.client, "_request", side_effect=[response(not desired), None, response(desired)]) as request:
                result = getattr(self.client, verb)("fixture")
                self.assertEqual(request.call_args_list, [
                    call("GET", "/containers/fixture/json", (200,)),
                    call("POST", f"/containers/{ID}/{verb}", (204, 304), decode=False),
                    call("GET", f"/containers/{ID}/json", (200,)),
                ])
                self.assertEqual(result["running"], desired)
                self.assertNotIn("FIXTURE", str(result))

    def test_unknown_identity_or_invalid_selector_does_not_start(self):
        with patch.object(self.client, "_request", return_value=response(False)) as request:
            with self.assertRaises(DockerError):
                self.client.start("../fixture")
            request.assert_not_called()
            with self.assertRaises(DockerError):
                self.client.start("different")
            request.assert_called_once()

    def test_start_with_unconfirmed_running_state_fails(self):
        with patch.object(self.client, "_request", side_effect=[response(False), None, response(False)]):
            with self.assertRaisesRegex(DockerError, "did not confirm"):
                self.client.start("fixture")

    def test_selected_log_stream_is_read_from_immutable_id(self):
        text = b"ready\npassword=hunter-fixture\n"
        frame = bytes([1, 0, 0, 0]) + len(text).to_bytes(4, "big") + text
        inspected = response(True)
        inspected["Config"]["Tty"] = False
        with patch.object(self.client, "_request", side_effect=[inspected, frame]) as request:
            self.assertEqual(self.client.logs("fixture", 5)["logs"], "ready\npassword=[redacted]\n")
        self.assertIn(f"/containers/{ID}/logs", request.call_args.args[1])
        self.assertNotIn("details", request.call_args.args[1])

    def test_storage_and_network_inventory_do_not_include_unrequested_options(self):
        with patch.object(self.client, "_request", side_effect=[
                [{"Id": "network", "Name": "demo", "Options": {"fixture": "hidden"}}],
                {"Volumes": [{"Name": "state", "Driver": "local", "Mountpoint": "/unreturned"}]}]):
            self.assertEqual(self.client.networks(), [{"Id": "network", "Name": "demo"}])
            self.assertEqual(self.client.volumes(), [{"Name": "state", "Driver": "local"}])

    def test_network_change_uses_ids_and_checks_membership(self):
        nid = "b" * 64
        before = {"Id": nid, "Name": "demo", "Containers": {}}
        after = {"Id": nid, "Name": "demo", "Containers": {ID: {}}}
        with patch.object(self.client, "_request", side_effect=[response(True), before, None, after]) as request:
            self.assertTrue(self.client.change_network("demo", "fixture", "connect")["attached"])
        self.assertIn(call("POST", f"/networks/{nid}/connect", (200,), decode=False,
                           payload={"Container": ID}), request.call_args_list)

    def test_volume_creation_returns_verified_identity(self):
        with patch.object(self.client, "_request", side_effect=[
                {"Name": "state"}, {"Name": "state", "Driver": "local"}]) as request:
            self.assertEqual(self.client.create_volume("state"), {"Name": "state", "Driver": "local"})
        self.assertEqual(request.call_args_list, [
            call("POST", "/volumes/create", (201,), payload={"Name": "state"}),
            call("GET", "/volumes/state", (200,)),
        ])

    def test_create_container_binds_api_returned_id_and_local_image_without_start(self):
        image = "sha256:" + "b" * 64
        inspect = response(False)
        inspect["Image"] = image
        inspect["State"]["Status"] = "created"
        with patch.object(self.client, "_request", side_effect=[{"Id": ID}, inspect]) as request:
            self.assertFalse(self.client.create_container("fixture", image)["running"])
        self.assertEqual(request.call_args_list, [
            call("POST", "/containers/create?name=fixture", (201,), payload={"Image": image}),
            call("GET", f"/containers/{ID}/json", (200,)),
        ])

    def test_restart_checks_same_identity_and_new_start(self):
        before, after = response(True), response(True)
        before["State"]["StartedAt"], after["State"]["StartedAt"] = "previous-start", "new-start"
        with patch.object(self.client, "_request", side_effect=[before, None, after]) as request:
            self.assertTrue(self.client.restart("fixture")["running"])
        self.assertEqual(request.call_args_list, [
            call("GET", "/containers/fixture/json", (200,)),
            call("POST", f"/containers/{ID}/restart", (204,), decode=False),
            call("GET", f"/containers/{ID}/json", (200,)),
        ])
        with patch.object(self.client, "_request", side_effect=[before, None, before]) as request:
            with self.assertRaisesRegex(DockerError, "restart not confirmed"):
                self.client.restart("fixture")
            self.assertEqual(request.call_count, 3)

    def test_create_verifies_configured_network_and_named_volume_without_starting(self):
        image = "sha256:" + "b" * 64
        net = {"Id": "c" * 64, "Name": "demo", "Driver": "bridge", "Containers": {}}
        volume = {"Name": "db", "CreatedAt": "fixture", "Driver": "local"}
        inspect = response(False)
        inspect.update(Image=image, HostConfig={"NetworkMode": "demo"},
                       Mounts=[{"Type": "volume", "Name": "db", "Destination": "/data", "RW": False}])
        inspect["State"]["Status"] = "created"
        with patch.object(self.client, "_request", side_effect=[net, volume, {"Id": ID}, inspect, net, volume]) as request:
            found = self.client.create_container("fixture", image, network="demo", volume="db",
                                                 destination="/data", read_only=True)
        self.assertEqual(found["configured_network"], "demo")
        self.assertEqual(found["configured_volume"]["name"], "db")
        submits = [call for call in request.call_args_list if call.args[0] == "POST"]
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0].args[1], "/containers/create?name=fixture")
        self.assertTrue(submits[0].kwargs["payload"]["HostConfig"]["Mounts"][0]["ReadOnly"])


    def test_create_container_accepts_and_verifies_launch_options(self):
        image = "sha256:" + "b" * 64
        inspect = response(False)
        inspect["Image"] = image
        inspect["State"]["Status"] = "created"
        inspect["Config"] = {"Cmd": ["sleep", "180"], "Env": ["FIXTURE=do-not-return", "PATH=/bin"]}
        inspect["HostConfig"] = {"RestartPolicy": {"Name": "unless-stopped"}}
        with patch.object(self.client, "_request", side_effect=[{"Id": ID}, inspect]) as request:
            found = self.client.create_container(
                "fixture", image, command=["sleep", "180"],
                environment={"FIXTURE": "do-not-return"}, restart_policy="unless-stopped")
        self.assertNotIn("do-not-return", str(found))
        self.assertEqual(request.call_args_list, [
            call("POST", "/containers/create?name=fixture", (201,), payload={
                "Image": image, "Cmd": ["sleep", "180"], "Env": ["FIXTURE=do-not-return"],
                "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
            }),
            call("GET", f"/containers/{ID}/json", (200,)),
        ])

    def test_create_invalid_launch_options_are_rejected_before_request(self):
        image = "sha256:" + "b" * 64
        with patch.object(self.client, "_request") as request:
            for opts in ({"command": "sleep 180"}, {"environment": {"A=B": "value"}},
                         {"restart_policy": "other"}):
                with self.assertRaises(DockerError):
                    self.client.create_container("fixture", image, **opts)
            request.assert_not_called()


    def test_create_verifies_ports_healthcheck_and_multiple_volumes(self):
        image = "sha256:" + "b" * 64
        identity = {"CreatedAt": "fixture", "Driver": "local", "Scope": "local"}
        bindings = {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}
        probe = {"Test": ["CMD", "true"], "Interval": 2_000_000_000}
        inspect = response(False)
        inspect["State"]["Status"] = "created"
        inspect.update(Image=image, Config={"Healthcheck": probe},
                       HostConfig={"PortBindings": bindings}, Mounts=[
                           {"Type": "volume", "Name": "data", "Destination": "/data", "RW": True},
                           {"Type": "volume", "Name": "cfg", "Destination": "/cfg", "RW": False},
                       ])
        with patch.object(self.client, "_existing_volume", return_value=identity) as volume, patch.object(
                self.client, "_request", side_effect=[{"Id": ID}, inspect]) as request:
            found = self.client.create_container(
                "fixture", image, ports=[{"container": 80, "host": 8080, "ip": "127.0.0.1"}],
                volumes=[{"name": "data", "destination": "/data"},
                         {"name": "cfg", "destination": "/cfg", "read_only": True}],
                healthcheck={"command": ["true"], "interval_seconds": 2})
        written = request.call_args_list[0].kwargs["payload"]
        self.assertEqual(written["ExposedPorts"], {"80/tcp": {}})
        self.assertEqual(written["HostConfig"]["PortBindings"], bindings)
        self.assertEqual(written["Healthcheck"], probe)
        self.assertEqual(len(written["HostConfig"]["Mounts"]), 2)
        self.assertEqual(volume.call_args_list, [call("data"), call("cfg"), call("data"), call("cfg")])
        self.assertFalse(found["running"])

    def test_create_rejects_bad_port_healthcheck_or_duplicate_mount_before_write(self):
        image = "sha256:" + "b" * 64
        with patch.object(self.client, "_existing_volume", return_value={}), patch.object(
                self.client, "_request") as request:
            for opts in ({"ports": [{"container": 80, "host": 70000}]},
                         {"healthcheck": {"command": []}},
                         {"volumes": [{"name": "a", "destination": "/data"},
                                      {"name": "b", "destination": "/data"}]}):
                with self.assertRaises(DockerError):
                    self.client.create_container("fixture", image, **opts)
            request.assert_not_called()

    def test_exec_passes_raw_argv_to_selected_container_and_checks_exit(self):
        exec_id = "b" * 64
        argv = ["sh", "-c", 'printf "%s" "$1"', "probe", "a; b ' c"]

        def frame(stream, payload):
            return bytes((stream, 0, 0, 0)) + len(payload).to_bytes(4, "big") + payload

        raw = frame(1, b"ok") + frame(2, b"warning") + frame(1, b"\n")
        status = {"ID": exec_id, "ContainerID": ID, "Running": False, "ExitCode": 12}
        with patch.object(self.client, "_request", side_effect=[
                response(True), {"Id": exec_id}, raw, status]) as request:
            self.assertEqual(self.client.exec_container("fixture", argv), {
                "id": ID, "exec_id": exec_id, "exit_code": 12, "stdout": "ok\n", "stderr": "warning"})
        self.assertEqual(request.call_args_list, [
            call("GET", "/containers/fixture/json", (200,)),
            call("POST", f"/containers/{ID}/exec", (201,), payload={
                "Cmd": argv, "AttachStdout": True, "AttachStderr": True, "Tty": False}),
            call("POST", f"/exec/{exec_id}/start", (200,), decode=None, payload={"Detach": False, "Tty": False}),
            call("GET", f"/exec/{exec_id}/json", (200,)),
        ])

    def test_exec_does_not_start_for_wrong_identity_or_retry_uncertain_result(self):
        from homelab_commander.docker import _exec_streams

        with patch.object(self.client, "_request", return_value=response(False)) as request:
            with self.assertRaises(DockerError):
                self.client.exec_container("fixture", ["true"])
            request.assert_called_once()
        exec_id = "b" * 64
        status = {"ID": exec_id, "ContainerID": "c" * 64, "Running": False, "ExitCode": 0}
        with patch.object(self.client, "_request", side_effect=[
                response(True), {"Id": exec_id}, b"", status]) as request:
            with self.assertRaisesRegex(DockerError, "completion not confirmed"):
                self.client.exec_container("fixture", ["true"])
            self.assertEqual(request.call_count, 4)
        with self.assertRaisesRegex(DockerError, "Incomplete"):
            _exec_streams(b"\x01\0\0\0\0\0\0\x06hi")
