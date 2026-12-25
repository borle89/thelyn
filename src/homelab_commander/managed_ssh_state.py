"""Managed SSH profile presentation, test evidence and precise revocation."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import fcntl
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import uuid

from . import host_client

_ENV = host_client._MANAGED_ENV
_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/=]+ commander-[A-Za-z0-9_.-]+")
_MARKER = b"thelyn-managed-key-absent\n"


def valid_name(value):
    return (isinstance(value, str) and 1 <= len(value) <= 120 and value == value.strip()
            and all(char.isprintable() for char in value))


def alias_for_name(name, *, nonce=None):
    if not valid_name(name):
        raise ValueError("Invalid SSH connection name")
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "connection"
    nonce = uuid.uuid4().hex[:12] if nonce is None else nonce
    if not isinstance(nonce, str) or not re.fullmatch(r"[a-f0-9]{12}", nonce):
        raise ValueError("Invalid SSH preparation nonce")
    return "ssh-" + slug + "-" + nonce


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_json(path, data):
    temporary = None
    try:
        fd, raw = tempfile.mkstemp(prefix=".ssh-state-", dir=path.parent)
        temporary = Path(raw)
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(data, ensure_ascii=False).encode())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_record(path):
    try:
        data = json.loads(host_client._read_private(path))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError, host_client.HostClientError):
        return {}


def _record_test(profile, ok):
    # The test is meaningful even when the status cache cannot be written.
    directory = profile.get("directory")
    if directory is not None:
        try:
            _atomic_json(directory / "test.json", {"status": "ok" if ok else "unconfirmed", "tested_at": _now()})
        except OSError:
            pass


def test(env, target):
    profile = host_client._managed_profiles(env).get(target)
    if profile is None:
        raise host_client.HostClientError("Managed SSH target is not configured")
    try:
        result = host_client._managed_read(target, profile, "health")
    except (OSError, ValueError, host_client.HostClientError):
        _record_test(profile, False)
        raise
    _record_test(profile, result.get("status") == "ok")
    return result


def _public_identity(directory, target):
    identity = directory / "identity"
    host_client._read_private(identity, read=False)
    try:
        result = subprocess.run(["ssh-keygen", "-y", "-f", str(identity)], capture_output=True,
                                check=True, timeout=5)
        fields = result.stdout.decode("ascii").split()
        if len(fields) < 2:
            raise ValueError
        public = f"{fields[0]} {fields[1]} commander-{target}"
        if not _KEY.fullmatch(public):
            raise ValueError
        return public
    except (OSError, ValueError, subprocess.SubprocessError):
        raise host_client.HostClientError("Managed SSH public identity unavailable") from None


def cleanup_command(user, public):
    """Remove only the exact installed key line and verify its absence."""
    if not host_client._SSH_USER.fullmatch(user) or not _KEY.fullmatch(public):
        raise ValueError("Invalid managed SSH cleanup identity")
    # Keep a nonstandard file/symlink untouched rather than replacing it.
    # This never edits a foreign entry, appends keys, or follows redirects.
    algorithm, material, _ = public.split()
    return (
        '[ "$(id -un)" = ' + shlex.quote(user) + ' ] || exit 1; '
        'f="$HOME/.ssh/authorized_keys"; '
        'key=' + shlex.quote(public) + '; '
        'if [ -L "$f" ] || { [ -e "$f" ] && [ ! -f "$f" ]; }; then exit 1; fi; '
        'if [ ! -e "$f" ]; then printf "%s\\n" thelyn-managed-key-absent; exit 0; fi; '
        'if grep -qxF -- "$key" "$f"; then '
        'tmp=$(mktemp "$HOME/.ssh/.thelyn-revoke.XXXXXX") || exit 1; '
        'trap \'rm -f -- "$tmp"\' EXIT; '
        'grep -vxF -- "$key" "$f" >"$tmp"; rc=$?; '
        '[ "$rc" -le 1 ] || exit 1; '
        'chmod --reference="$f" "$tmp" && mv -- "$tmp" "$f" || exit 1; '
        'fi; '
        'grep -qxF -- "$key" "$f"; rc=$?; '
        '[ "$rc" -eq 1 ] || exit 1; '
        'awk -v algorithm=' + shlex.quote(algorithm) + ' -v material=' + shlex.quote(material) +
        ' \'{ for (i=1; i<NF; i++) if ($i==algorithm && $(i+1)==material) found=1 } END { exit (found ? 1 : 0) }\' "$f" || exit 1; '
        'printf "%s\\n" thelyn-managed-key-absent'
    )


def _revoke_argv(target, profile, command):
    argv = host_client._managed_argv(target, profile, command)
    pos = argv.index("--")
    argv[pos:pos] = ["-o", "PreferredAuthentications=publickey",
                    "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
                    "-o", "ControlMaster=no", "-o", "ControlPath=none"]
    return argv


def _authentication_denied(target, profile):
    """Distinguish a fresh public-key rejection from a transport failure."""
    result = subprocess.run(_revoke_argv(target, profile, "id -un"), stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=10, env={**os.environ, "LC_ALL": "C"})
    prefix = f"{profile['user']}@{profile['host']}: Permission denied (".encode()
    return result.returncode == 255 and any(
        line.startswith(prefix) and line.endswith(b").")
        for line in result.stderr.splitlines()
    )


def _pending_profile(env, target):
    root = env.get(_ENV)
    if not root or not Path(root).exists():
        return None
    directory = host_client._private_directory(Path(root))
    for candidate in directory.glob(".revoked-*"):
        host_client._private_directory(candidate)
        record = _read_record(candidate / "revoke.json")
        if record.get("target") == target:
            return candidate, record
    return None


def revoke(env, target):
    root = env.get(_ENV)
    if not root or not Path(root).exists():
        raise host_client.HostClientError("Managed SSH target is not configured")
    directory = host_client._private_directory(Path(root))
    # Serialize retries across the Web and MCP processes, including profile
    # retirement and durable verification before deletion.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return _revoke_locked(env, target)
    finally:
        os.close(fd)


def _revoke_locked(env, target):
    profile = host_client._managed_profiles(env).get(target)
    if profile is not None:
        directory = profile["directory"]
        public = _public_identity(directory, target)
        cleanup_command(profile["user"], public)
        record = {"target": target, "name": profile.get("name", target), "host": profile["host"],
                  "user": profile["user"], "port": profile["port"], "revoked_at": _now(),
                  "remote_cleanup": "pending", "public_key": public,
                  "verification": "pending", "local_cleanup": "pending"}
        _atomic_json(directory / "revoke.json", record)
        revoked = directory.parent / (".revoked-" + uuid.uuid4().hex)
        directory.rename(revoked)
    else:
        existing = _pending_profile(env, target)
        if existing is None:
            raise host_client.HostClientError("Managed SSH target is not configured")
        revoked, record = existing
        if record.get("local_cleanup") != "pending":
            return _revoked_view(record)
    # Retired profiles are never available to normal SSH operations.
    profile = {key: record[key] for key in ("host", "user", "port")}
    profile["directory"] = revoked
    try:
        if record["remote_cleanup"] != "confirmed_absent":
            command = cleanup_command(record["user"], record["public_key"])
            reply = host_client._exchange(_revoke_argv(target, profile, command),
                                          b"", decode=False)
            if reply == _MARKER:
                record["remote_cleanup"] = "confirmed_absent"
                _atomic_json(revoked / "revoke.json", record)
        if record["remote_cleanup"] == "confirmed_absent" and record["verification"] != "denied":
            if _authentication_denied(target, profile):
                record["verification"] = "denied"
                _atomic_json(revoked / "revoke.json", record)
        if record["verification"] == "denied":
            for filename in ("identity", "identity.pub", "known_hosts", "target.json", "test.json"):
                (revoked / filename).unlink(missing_ok=True)
            record["local_cleanup"] = "complete"
            _atomic_json(revoked / "revoke.json", record)
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError, host_client.HostClientError):
        pass
    return _revoked_view(_read_record(revoked / "revoke.json"))


def _revoked_view(record):
    result = {key: record[key] for key in ("target", "name", "host", "user", "port", "revoked_at", "remote_cleanup")}
    # Older releases removed local keys even if the remote operation failed.
    result["verification"] = record.get("verification", "not_recorded")
    result["local_cleanup"] = record.get("local_cleanup", "legacy_removed")
    result["status"] = "revoked" if result["local_cleanup"] != "pending" else "pending"
    if record["remote_cleanup"] != "confirmed_absent":
        result["cleanup_command"] = cleanup_command(record["user"], record["public_key"])
    return result


def list_profiles(env):
    profiles = host_client._managed_profiles(env)
    items = []
    for alias, profile in sorted(profiles.items()):
        status = _read_record(profile["directory"] / "test.json")
        items.append({"target": alias, "name": profile.get("name", alias),
                      "host": profile["host"], "user": profile["user"], "port": profile["port"],
                      "managed": True, "status": status.get("status", "not_tested"),
                      "tested_at": status.get("tested_at")})
    for alias, endpoint in sorted(host_client.configured_hosts(env).items()):
        if alias not in profiles:
            items.append({"target": alias, "name": alias, "endpoint": endpoint, "managed": False,
                          "status": "configured", "tested_at": None})
    revoked = []
    root = env.get(_ENV)
    if root and Path(root).exists():
        directory = host_client._private_directory(Path(root))
        for candidate in directory.glob(".revoked-*"):
            try:
                host_client._private_directory(candidate)
                record = _read_record(candidate / "revoke.json")
                revoked.append(_revoked_view(record))
            except (OSError, ValueError, KeyError, TypeError, host_client.HostClientError):
                continue
    return {"items": items, "revoked": sorted(revoked, key=lambda row: row["revoked_at"], reverse=True)}
