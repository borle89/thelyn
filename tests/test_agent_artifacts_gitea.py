"""Configured HTTPS artifact sources use the verified gateway cache."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import Request

from homelab_commander.agent_artifacts import (
    ArtifactCache, ArtifactRef, ArtifactUnavailable,
    _PrivateReleaseRedirect, cache_from_env,
)


class ConfiguredArtifactTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        source = patch("homelab_commander.release_channels.PUBLIC_RELEASE_REPOSITORY", None)
        source.start()
        self.addCleanup(source.stop)

    origin = "https://gitea.example.invalid:8443"
    version = "v0.1.0-rc.2"
    platform = "linux-amd64"
    asset = b"synthetic-agent"
    digest = hashlib.sha256(asset).hexdigest()

    def ref(self, *, origin=None, credential_origin=None):
        return ArtifactRef(
            self.version, self.platform,
            (origin or self.origin) + "/owner/repo/releases/download/"
            + "host-agent-" + self.version + "/rootine-agent",
            self.digest, credential_ref="agent-release-read", credential_origin=credential_origin or self.origin,
        )

    def test_existing_github_schema_and_private_download(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            settings = {"directory": str(root / "legacy"), "public_origin": "https://thelyn.example.invalid",
                        "budget_bytes": 1000, "artifacts": [{
                            "version": self.version, "platform": self.platform, "sha256": self.digest,
                            "release_url": "https://github.com/org/repo/releases/download/" + self.version + "/agent",
                        }]}
            config = root / "artifacts.json"
            config.write_text(json.dumps(settings))
            env = {"HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG": str(config)}
            legacy = cache_from_env(env)
            self.assertIsNone(legacy.refs[self.version, self.platform].credential_ref)
            ref = self.ref()
            settings.update(directory=str(root / "private"),
                            artifacts=[vars(ref)])
            config.write_text(json.dumps(settings))
            with patch("homelab_commander.credentials.resolve_token", return_value="fixture-token") as token, \
                 patch("homelab_commander.agent_artifacts.build_opener") as build:
                opening = build.return_value.open
                opening.return_value = io.BytesIO(self.asset)
                cache = cache_from_env(env)
                result = cache.resolve(self.version, self.platform)
                token.assert_called_once_with("agent-release-read")
                request = opening.call_args.args[0]
                self.assertEqual(request.full_url, ref.release_url)
                self.assertEqual(request.get_header("Authorization"), "token fixture-token")
                self.assertEqual(result["artifact_url"], "https://thelyn.example.invalid/agent/artifacts/"
                                 + self.version + "/" + self.platform)
                self.assertEqual(result["sha256"], self.digest)
                self.assertNotIn("fixture-token", json.dumps(result))
                with cache.open_asset(self.version, self.platform) as stream:
                    self.assertEqual(stream.read(), self.asset)
                self.assertEqual(opening.call_count, 1)
                self.assertIsInstance(build.call_args.args[0], _PrivateReleaseRedirect)

    def test_origin_enforced_before_network(self):
        for origin in ("https://wrong.example.invalid:8443", "https://gitea.example.invalid",
                       "https://user:token@gitea.example.invalid:8443", "http://gitea.example.invalid:8443"):
            with self.assertRaises(ValueError):
                self.ref(origin=origin)

    def test_neutral_public_url_may_use_a_cdn(self):
        ref = ArtifactRef(self.version, self.platform,
                          "https://downloads.neutral.example.invalid/builds/linux/agent.bin?archive=2",
                          self.digest)
        from homelab_commander.agent_artifacts import _ReleaseRedirect
        cdn = "https://store.neutral-cdn.example.invalid/arbitrary/file"
        redirected = _ReleaseRedirect().redirect_request(Request(ref.release_url), None, 302, "", {}, cdn)
        self.assertEqual(redirected.full_url, cdn)
        self.assertIsNone(redirected.get_header("Authorization"))
        with tempfile.TemporaryDirectory() as work:
            cache = ArtifactCache(work, [ref], public_origin="https://thelyn.example.invalid",
                                  budget_bytes=1000, opener=lambda url, timeout: io.BytesIO(self.asset))
            with cache.open_asset(self.version, self.platform) as stream:
                self.assertEqual(stream.read(), self.asset)

    def test_redirect_cannot_forward_credentials_and_bad_bytes_are_not_cached(self):
        ref = self.ref()
        redirect = _PrivateReleaseRedirect()
        def next_request(target):
            return redirect.redirect_request(Request(ref.release_url, headers={"Authorization": "token fixture-token"}),
                                             None, 302, "", {}, target)
        self.assertEqual(next_request(self.origin + "/fresh-agent").get_header("Authorization"),
                         "token fixture-token")
        self.assertIsNone(next_request("https://external.example.invalid/agent").get_header("Authorization"))
        self.assertIsNone(next_request("https://gitea.example.invalid/agent").get_header("Authorization"))
        with self.assertRaises(ArtifactUnavailable):
            next_request("http://gitea.example.invalid/agent")
        with tempfile.TemporaryDirectory() as work:
            cache = ArtifactCache(work, [ref], public_origin="https://thelyn.example.invalid",
                                  budget_bytes=1000)
            with patch("homelab_commander.agent_artifacts._private_release_response",
                       return_value=io.BytesIO(b"bad")):
                with self.assertRaisesRegex(ArtifactUnavailable, "checksum mismatch"):
                    cache.resolve(self.version, self.platform)
            self.assertEqual(list(Path(work).glob("*.bin")), [])


class ConnectedReleaseTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        source = patch("homelab_commander.release_channels.PUBLIC_RELEASE_REPOSITORY", None)
        source.start()
        self.addCleanup(source.stop)

    def configured(self, directory, *, missing_digest=False, wrong_version=False, standard=False, branded=False):
        root = Path(directory)
        origin = "https://releases.example.invalid"
        version = "v0.1.0-rc.2"
        tag = "host-agent-" + version
        platform = "linux-amd64"
        binary = b"staged synthetic bytes"
        name = ("thelyn" if branded else "rootine") + "-host-agent-linux-amd64"
        digest = hashlib.sha256(binary).hexdigest()
        files = {
            "manifest.json": json.dumps({"version": "v0.1.0-rc.1" if wrong_version else version,
                "release_tag": tag, "artifacts": [{"platform": platform, "asset": name,
                    "sha256": digest, "size_bytes": len(binary)}]}).encode(),
            "SHA256SUMS": (f"{digest}  other\n" if missing_digest else f"{digest}  {name}\n").encode(),
            name: binary,
        }
        def url(filename):
            return f"{origin}/owner/repo/releases/download/{tag}/{filename}"
        release = {"tag_name": tag, "draft": False, "assets": [
            {"name": file, "size": len(data), "browser_download_url": url(file)}
            for file, data in files.items()]}
        config = root / "artifacts.json"
        config.write_text(json.dumps({
            "directory": str(root / "cache"), "public_origin": "https://gateway.example.invalid",
            "budget_bytes": 1000, "artifacts": [], "release_source": {"repository": "owner/repo"},
        }))
        env = {"HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG": str(config),
               "HOMELAB_COMMANDER_GITEA_URL": origin,
               "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "deployed-read-credential"}
        if standard:
            config.unlink()
            del env["HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG"]
            env.update(HOMELAB_COMMANDER_AGENT_RELEASE_REPOSITORY="owner/repo",
                       HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN="https://gateway.example.invalid")
        def response(ref, *, timeout):
            self.assertEqual(ref.credential_ref, "deployed-read-credential")
            self.assertEqual(ref.credential_origin, origin)
            return io.BytesIO(files[ref.release_url.rsplit("/", 1)[-1]])
        with patch("homelab_commander.gitea._get", return_value=release) as get, \
             patch("homelab_commander.agent_release_source._private_release_response", side_effect=response), \
             patch("homelab_commander.agent_artifacts._private_release_response", side_effect=response):
            cache = cache_from_env(env, state_dir=root if standard else None)
            if standard:
                self.assertEqual(cache.directory, root / "release-cache")
                self.assertEqual(cache.origin, "https://gateway.example.invalid")
            if missing_digest or wrong_version:
                with self.assertRaises(ArtifactUnavailable):
                    cache.resolve(version, platform)
                self.assertEqual(list((root / "cache").glob("*.bin")), [])
            else:
                result = cache.resolve(version, platform)
                self.assertEqual(result["artifact_url"], f"https://gateway.example.invalid/agent/artifacts/{version}/{platform}")
                self.assertEqual(result["sha256"], digest)
                with cache.open_asset(version, platform) as stream:
                    self.assertEqual(stream.read(), binary)
            get.assert_called_once_with(f"/repos/owner/repo/releases/tags/{tag}")

    def test_exact_connected_release_works_without_per_version_records(self):
        with tempfile.TemporaryDirectory() as work:
            self.configured(work)

    def test_branded_connected_release(self):
        with tempfile.TemporaryDirectory() as work:
            self.configured(work, branded=True)

    def test_standard_gateway_source_without_prebuilt_artifacts_json(self):
        with tempfile.TemporaryDirectory() as work:
            self.configured(work, standard=True)

    def test_missing_checksum_or_wrong_version_rejected(self):
        for kwargs in ({"missing_digest": True}, {"wrong_version": True}):
            with self.subTest(**kwargs), tempfile.TemporaryDirectory() as work:
                self.configured(work, **kwargs)


if __name__ == "__main__":
    unittest.main()
