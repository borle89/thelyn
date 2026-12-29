"""Characterize the module boundaries extracted from accepted CE 1.1.1."""
import unittest
from homelab_commander import host_client, host_agent_gateway, host_agent_protocol
from homelab_commander.agent_artifacts import ArtifactUnavailable
from homelab_commander.agent_release_metadata import verified_asset_digest
from homelab_commander.agent_update_receipt import receipt_outcome

class RefactorContracts(unittest.TestCase):
    def test_compatibility_exports(self):
        for name in ("AgentRegistry", "AgentGateway", "make_agent_app", "serve_agent_gateway"):
            self.assertIs(getattr(host_client, name), getattr(host_agent_gateway, name))
        for name in ("HostClientError", "_agent_operation", "_valid_exec_arguments", "_candidate_page"):
            self.assertIs(getattr(host_client, name), getattr(host_agent_protocol, name))

    def test_exact_metadata_contract(self):
        asset = "rootine-host-agent-linux-amd64"
        metadata = dict(version="0.2.1", release_tag="host-agent-0.2.1",
                        artifacts=[dict(platform="linux-amd64", asset=asset, size_bytes=17, sha256="a"*64)])
        selection = dict(version="0.2.1", tag="host-agent-0.2.1", machine="linux-amd64",
                         updater=False, asset=asset, candidates={asset:{"size":17}})
        matching = "a"*64 + "  " + asset
        self.assertEqual(verified_asset_digest(metadata, matching, **selection),"a"*64)
        for sums in ("b"*64 + "  " + asset, matching+"\n"+matching):
            with self.assertRaises(ArtifactUnavailable):
                verified_asset_digest(metadata, sums, **selection)
        with self.assertRaises(ArtifactUnavailable):
            verified_asset_digest(metadata, matching, **{**selection,"version":"0.2.2"})

    def test_receipt_contract(self):
        row = dict(job_id="job",version="0.2.1",sha256="a"*64,status="succeeded")
        self.assertEqual(receipt_outcome(row,"job","0.2.1","a"*64),"succeeded")
        self.assertIsNone(receipt_outcome(row,"another","0.2.1","a"*64))
        self.assertIsNone(receipt_outcome(dict(row,status="queued"),"job","0.2.1","a"*64))
        self.assertIsNone(receipt_outcome(dict(row,status="rolled_back"),"job","0.2.1","a"*64))
        self.assertEqual(receipt_outcome(dict(row,status="rolled_back",previous_sha256="b"*64),
                                         "job","0.2.1","a"*64),"rolled_back")

    def test_existing_update_wire_shape_excludes_cache_metadata(self):
        from homelab_commander.agent_update import build_update_request
        artifact = {"version": "0.2.1", "artifact_url": "https://example.test/agent",
                    "sha256": "a" * 64, "credential_ref": "unused"}
        self.assertEqual(build_update_request(artifact, "0.2.1", "linux-amd64"), {
            "operation": "update", "version": "0.2.1",
            "artifact_url": "https://example.test/agent", "sha256": "a" * 64,
            "inventory": {"schema_version": 1, "version": "0.2.1", "platform": "linux-amd64",
                          "files": [{"path": "rootine-host-agent", "sha256": "a" * 64}]}})
