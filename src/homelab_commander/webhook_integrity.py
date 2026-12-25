"""Optional read-only verification of the signed candidate's own Python package."""
from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile

from . import __version__

MANIFEST_ENV = "HOMELAB_COMMANDER_INTEGRITY_MANIFEST"
PUBLIC_ENV = "HOMELAB_COMMANDER_INTEGRITY_PUBLIC_KEY"
SOURCE_ENV = "HOMELAB_COMMANDER_INTEGRITY_SOURCE_SHA"
INSTANCE_ENV = "HOMELAB_COMMANDER_INTEGRITY_INSTANCE"
INTERVAL_SECONDS = 3600
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?")
_RELATIVE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*\.py")
_MAX_MARKER = 4 * 1024 * 1024


class VerificationUnavailable(ValueError):
    """Fixed verification reason; never expose protected input paths or raw errors."""


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _bounded_read(path, limit):
    with Path(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("input too large")
    return raw


def verify_marker(marker, public_key, expected_sha, installed_version):
    """Verify an actual Ed25519 envelope; never trust unsigned file hashes.

    Returns the signed release's runtime inventory and its canonical digest.
    Existing signed markers lacking runtime inventory are supported as an
    unavailable baseline, not a corrupt signature or a changed runtime.
    """
    if not expected_sha or not _SHA.fullmatch(expected_sha):
        raise VerificationUnavailable("expected_source_identity_unavailable")
    if not public_key:
        raise VerificationUnavailable("trusted_public_key_unavailable")
    try:
        envelope = json.loads(_bounded_read(marker, _MAX_MARKER))
        manifest = envelope["manifest"]
        signature = base64.b64decode(envelope["signature"], validate=True)
        if not isinstance(manifest, dict) or envelope["algorithm"] != "Ed25519" or len(signature) != 64:
            raise ValueError
        key = _bounded_read(public_key, 16384)
        payload = canonical(manifest)
    except FileNotFoundError:
        raise VerificationUnavailable("signature_or_key_missing") from None
    except (OSError, ValueError, UnicodeError, KeyError, TypeError):
        raise VerificationUnavailable("signature_or_manifest_unavailable") from None
    try:
        with tempfile.TemporaryDirectory(prefix="thelyn-integrity-") as directory:
            folder = Path(directory)
            pub, msg, sig = (folder / name for name in ("public", "manifest", "signature"))
            pub.write_bytes(key)
            msg.write_bytes(payload)
            sig.write_bytes(signature)
            der = subprocess.run(
                ["openssl", "pkey", "-pubin", "-in", str(pub), "-outform", "DER"],
                capture_output=True, check=False, timeout=10,
            )
            # Existing release signer is Ed25519; fingerprint must match the configured public key.
            if (der.returncode or len(der.stdout) != 44
                    or not der.stdout.startswith(bytes.fromhex("302a300506032b6570032100"))
                    or hashlib.sha256(der.stdout).hexdigest() != envelope.get("key_sha256")):
                raise VerificationUnavailable("trusted_key_mismatch")
            verified = subprocess.run(
                ["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", str(pub),
                 "-in", str(msg), "-sigfile", str(sig)],
                capture_output=True, check=False, timeout=10,
            )
            if verified.returncode:
                raise VerificationUnavailable("signature_verification_failed")
    except (OSError, subprocess.SubprocessError):
        raise VerificationUnavailable("signature_verifier_unavailable") from None
    # Cryptographic validity is separate from checking the intended artifact.
    try:
        version = manifest["intended_versions"]["commander"]
        if (manifest.get("schema") != 1 or manifest.get("state") != "verified-private-fixture"
                or manifest["source_sha"] != expected_sha or manifest["candidate_id"] != "rc-" + expected_sha
                or not _VERSION.fullmatch(version) or not _VERSION.fullmatch(installed_version)
                or version.removeprefix("v") != installed_version.removeprefix("v")):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise VerificationUnavailable("signed_artifact_identity_mismatch") from None
    runtime = manifest.get("runtime_files")
    if runtime is None:
        return None, None
    if not isinstance(runtime, list) or not runtime:
        raise ValueError("runtime inventory unavailable")
    entries = {}
    for item in runtime:
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise ValueError("runtime inventory unavailable")
        path, digest = item["path"], item["sha256"]
        if not isinstance(path, str) or not _RELATIVE.fullmatch(path) or not isinstance(digest, str) or not _DIGEST.fullmatch(digest) or path in entries:
            raise ValueError("runtime inventory unavailable")
        entries[path] = digest
    return entries, hashlib.sha256(payload).hexdigest()


def observe_file(root, relative, expected):
    """Read an immutable package member only, not operator config or a host path."""
    root = Path(root).resolve()
    name = root.joinpath(*PurePosixPath(relative).parts)
    fd = None
    try:
        if not name.resolve().is_relative_to(root) or name.is_symlink():
            return "outgoing-worker.runtime_file_unavailable"
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 16 * 1024 * 1024:
            return "outgoing-worker.runtime_file_unavailable"
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                return "outgoing-worker.runtime_file_unavailable"
            observed = hashlib.sha256(raw).hexdigest()
    except (OSError, RuntimeError):
        return "outgoing-worker.runtime_file_unavailable"
    finally:
        if fd is not None:
            os.close(fd)
    return None if observed == expected else "outgoing-worker.runtime_digest_mismatch"


def collect(box, environ=None, *, package_root=None, installed_version=None):
    """One optional actual observation, no activation, no new admission gate."""
    env = os.environ if environ is None else environ
    marker = env.get(MANIFEST_ENV)
    if not marker:
        return "not configured"
    # The existing deployment uses one outgoing worker. A stable instance alias can
    # distinguish additional independently executing workers sharing one outbox.
    # Only its internal fingerprint is persisted, never the configured alias itself.
    instance = env.get(INSTANCE_ENV) or "outgoing-worker"
    monitor = hashlib.sha256(instance.encode()).hexdigest()
    if installed_version is None:
        try:
            installed_version = importlib.metadata.version("homelab-commander")
        except importlib.metadata.PackageNotFoundError:
            installed_version = __version__
    version = installed_version
    release = version if isinstance(version, str) and _VERSION.fullmatch(version) else None
    try:
        entries, baseline = verify_marker(marker, env.get(PUBLIC_ENV), env.get(SOURCE_ENV), version)
    except VerificationUnavailable as exc:
        box.observe_integrity_signature(monitor, str(exc), release)
        return "signature verification unavailable"
    except ValueError:
        # Valid signature, but no usable runtime-file baseline. Never turn
        # malformed signed inventory into an unsigned comparison.
        box.observe_integrity_signature(monitor, None, release)
        return "signed runtime inventory unavailable"
    box.observe_integrity_signature(monitor, None, release)
    if entries is None:
        return "signed runtime inventory unavailable"
    root = package_root if package_root is not None else Path(__file__).parent
    results = [("homelab_commander/" + path, observe_file(root, path, digest))
               for path, digest in sorted(entries.items())]
    box.observe_integrity_runtime(monitor, baseline, results)
    return "runtime discrepancy observed" if any(category for _, category in results) else "verified"
