# Release evidence and verification

Release evidence lets operators connect a binary or container to a specific version of the source and verify what was actually tested. A source build or an unsigned local test result is not proof of an official published artifact.

## What to look for in a published release

- Source tag and commit, release version and date, plus user-facing change notes.
- Exact container image names and immutable OCI digests, including supported image platforms.
- Standalone Agent and other downloadable assets, with a SHA-256 checksum manifest (the Agent release builder already emits `SHA256SUMS`).
- Signature material, public verification key or documented trust identity, signature format and exact verification steps for the released artifacts.
- A machine-readable software bill of materials (SBOM) covering each distributed container image and standalone binary/package. The SBOM must describe the actual built artifact, not just declared top-level dependencies. SPDX or CycloneDX are suitable formats. Identify it by matching artifact digest and record the generation tool/version.
- A release acceptance report identifying tested source revision, image/asset digests, test results (including skips), tested platform, installation, upgrade and recovery results, and remaining limitations.

## Verify the files

Download the checksum manifest, its signature and the assets from the corresponding official release. First follow the release's documented signature verification instructions using its independently trusted public verification key or identity. Then on Linux, in the directory containing the files named by the manifest:

```sh
sha256sum -c SHA256SUMS
```

For container images use the release's exact registry and digest reference rather than a mutable tag alone:

```sh
docker pull REGISTRY/OWNER/IMAGE@sha256:DIGEST
```

Replace the example references with the published values. Verify the associated signature according to the release instructions. A matching checksum alone detects differences from the manifest, not whether the manifest is authentic.

## Current availability

The [published v1.0.1 release](https://github.com/borle89/thelyn/releases/tag/v1.0.1) includes the Ed25519 public key, signed SHA-256 checksum manifest, matching container SBOMs, release evidence and exact verification instructions. Follow the [quickstart verification steps](QUICKSTART.md#verify-the-published-release) before installing that image pair. For later releases, verify the corresponding artifacts rather than reusing evidence from a different build.

See [container release acceptance](CONTAINER-RELEASE.md#public-release-acceptance) and the [changelog](../CHANGELOG.md).
