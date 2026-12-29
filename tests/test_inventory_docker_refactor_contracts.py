"""Characterize the Docker creation and inventory paging contracts."""
import json
import unittest
from unittest.mock import Mock, patch

from homelab_commander.docker import Docker, DockerError
from homelab_commander.docker_creation import prepare_creation
from homelab_commander.infrascan_paging import InventoryPage, collect_pages, _global_token, _source_key


class CreationContracts(unittest.TestCase):
    def test_exact_wire_payload_for_prepared_options(self):
        image = "sha256:" + "a" * 64
        network = Mock(return_value={"Name": "net", "Id": "network-id", "Driver": "bridge"})
        volume = Mock(return_value={"CreatedAt": "now", "Driver": "local", "Scope": "local"})
        plan = prepare_creation("test", image, resolve_network=network, resolve_volume=volume,
                                network="net", volume="data", destination="/data", read_only=True,
                                command=["echo", "ready"], environment={"Z": "2", "A": "1"},
                                restart_policy="unless-stopped",
                                ports=[{"container": 80, "host": 8080}],
                                healthcheck={"command": ["true"], "interval_seconds": 5})
        self.assertEqual(plan.payload, {
            "Image": image, "Cmd": ["echo", "ready"], "Env": ["A=1", "Z=2"],
            "ExposedPorts": {"80/tcp": {}}, "Healthcheck": {"Test": ["CMD", "true"], "Interval": 5000000000},
            "NetworkingConfig": {"EndpointsConfig": {"net": {"NetworkID": "network-id"}}},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"},
                           "PortBindings": {"80/tcp": [{"HostIp": "", "HostPort": "8080"}]},
                           "NetworkMode": "net", "Mounts": [{"Type": "volume", "Source": "data",
                           "Target": "/data", "ReadOnly": True, "VolumeOptions": {"NoCopy": True}}]}})
        network.assert_called_once_with("net")
        volume.assert_called_once_with("data")

    def test_invalid_input_never_writes_and_wrong_receipt_never_retries(self):
        client = Docker()
        image = "sha256:" + "a" * 64
        with patch.object(client, "_request") as request:
            with self.assertRaisesRegex(DockerError, "Invalid Docker port binding"):
                client.create_container("test", image, ports=[{"container": 0, "host": 8080}])
            request.assert_not_called()
            request.return_value = {"Id": "b" * 64}
            with patch.object(client, "_inspect", return_value=(
                    {"id": "b" * 64, "names": ["different"], "state": "created", "running": False},
                    {"Image": image})):
                with self.assertRaisesRegex(DockerError, "creation not verified"):
                    client.create_container("test", image)
            request.assert_called_once_with("POST", "/containers/create?name=test", (201,), payload={"Image": image})


class InventoryContracts(unittest.TestCase):
    def test_global_cursor_round_trip(self):
        key = _source_key("docker", "office rack")
        row = "docker/office%20rack/container/abc"
        token = _global_token(key, row, single=True)
        page = InventoryPage(cursors=None, refresh_profiles=False, refresh_cursor="", global_cursor=token)
        self.assertFalse(page.wanted("docker", "other"))
        self.assertTrue(page.wanted("docker", "office rack"))
        self.assertEqual(page.after("docker", "office rack"), row)
        self.assertEqual(json.loads(token)[0], "v2")

    def test_revision_change_is_partial_even_when_last_page_is_complete(self):
        key = _source_key("docker", "local")
        initial = {"version": 1, "sources": [{"source": "docker", "target": "local",
                    "status": "partial", "truncated": True, "items": [{"id": "a"}],
                    "page_revision": "one", "next_cursor": "a"}], "next_cursor": {key: "a"}}
        final = {"version": 1, "sources": [{"source": "docker", "target": "local",
                    "status": "complete", "truncated": False, "items": [{"id": "b"}],
                    "page_revision": "two"}]}
        read = Mock(return_value=final)
        publish = Mock()
        result = collect_pages(initial, read, publish, None)
        read.assert_called_once_with({"operation": "infrascan.snapshot", "parameters": {"cursors": {key: "a"}}})
        self.assertEqual(result["sources"], [{"source": "docker", "target": "local",
                         "status": "partial", "truncated": False, "items": [{"id": "a"}, {"id": "b"}]}])
        publish.assert_called_once_with(result["sources"], pending=False)
