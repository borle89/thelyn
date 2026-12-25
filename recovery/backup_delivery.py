"""Turnback one-time discovery and daily encrypted backup delivery over existing SSH."""
import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import encrypted_recovery as encrypted
import rootine_recovery as recovery

SHA = re.compile(r"[a-f0-9]{64}\Z")


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def describe(root):
    root = recovery.directory(Path(root))
    generations = recovery.directory(root / "generations")
    certificate = (root / "keys" / "recipient.pem").read_text()
    return {"protocol": 1, "root": str(root), "generations": str(generations),
            "recipient_certificate": certificate}


def receive(root, checksum, stream):
    """Stream only ciphertext into independent storage; publish after checksum validation."""
    if not SHA.fullmatch(checksum):
        raise recovery.RecoveryError("invalid_checksum")
    destination = recovery.directory(Path(root) / "generations")
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        staged = Path(tmp) / "incoming.cms"
        with staged.open("xb") as file:
            shutil.copyfileobj(stream, file, 1024 * 1024)
            file.flush()
            os.fsync(file.fileno())
        generation = encrypted.publish(staged, checksum, destination)
    return {"sha256": checksum, "generation": generation.name}


class SSHTransport:
    """Reuse the configured SSH identity, target alias and host-key verification."""
    def __init__(self, target, script, transport_kind="commander-ssh"):
        self.target = target
        self.script = script
        self.transport_kind = transport_kind

    def call(self, operation, root, checksum=None, archive=None):
        args = ["python3", self.script, operation, str(root)]
        if checksum is not None:
            args.append(checksum)
        try:
            if self.transport_kind == "commander-ssh":
                from homelab_commander import host_client
                try:
                    command = host_client._managed_argv(self.target, host_client._managed_profiles()[self.target], shlex.join(args))
                except host_client.HostClientError as exc:
                    raise recovery.RecoveryError("configured_ssh_unavailable") from exc
            elif self.transport_kind == "ssh":
                command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                           "-o", "StrictHostKeyChecking=yes", "-o", "ClearAllForwardings=yes",
                           "--", self.target, shlex.join(args)]
            else:
                raise recovery.RecoveryError("unsupported_transport")
            with open(archive, "rb") if archive else open(os.devnull, "rb") as stream:
                result = subprocess.run(command, stdin=stream, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, check=True, timeout=3600)
            return json.loads(result.stdout)
        except (OSError, ValueError, KeyError, ImportError, RuntimeError, subprocess.SubprocessError) as exc:
            raise recovery.RecoveryError("delivery_not_confirmed") from exc


def register(state, source, sqlite_paths, remote_root, target, script, transport, transport_kind="commander-ssh"):
    """Store a public descriptor once using the already authenticated connection."""
    state = recovery.directory(Path(state))
    source = recovery.directory(Path(source))
    if state.is_relative_to(source):
        raise recovery.RecoveryError("state_overlaps_source")
    with (state / ".backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        registration = state / "registration.json"
        if registration.exists():
            raise recovery.RecoveryError("already_registered")
        found = transport.call("describe", remote_root)
        if (not isinstance(found, dict) or set(found) != {"protocol", "root", "generations", "recipient_certificate"}
                or found["protocol"] != 1
                or not isinstance(found["root"], str) or not Path(found["root"]).is_absolute()
                or found["generations"] != str(Path(found["root"]) / "generations")
                or not isinstance(found["recipient_certificate"], str)):
            raise recovery.RecoveryError("invalid_registration")
        certificate = state / "recipient.pem"
        certificate.write_text(found["recipient_certificate"])
        try:
            encrypted.openssl("x509", "-in", certificate, "-noout")
        except recovery.RecoveryError:
            certificate.unlink(missing_ok=True)
            raise
        for name in sqlite_paths:
            if not recovery.valid_name(name) or not (source / name).is_file():
                raise recovery.RecoveryError("invalid_sqlite_path")
        write_json(registration, {"source": str(source), "sqlite_paths": sqlite_paths,
                                  "remote_root": found["root"], "target": target,
                                  "script": script, "transport": transport_kind})


def snapshot(source, destination, sqlite_paths):
    """Copy stable exported files; use native online backup for explicitly listed SQLite databases."""
    destination.mkdir(mode=0o700)
    dbs = set(sqlite_paths)
    excluded = {name + suffix for name in dbs for suffix in ("-wal", "-shm", "-journal")}
    seen = set()
    directory_modes = []
    for relative, path, kind in recovery.walk(source):
        if relative in excluded:
            continue
        target = destination / relative
        if kind == "directory":
            target.mkdir(mode=0o700)
            directory_modes.append((target, path.stat().st_mode & 0o777))
        elif relative in dbs:
            incoming = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            try:
                outgoing = sqlite3.connect(target)
                try:
                    incoming.backup(outgoing)
                finally:
                    outgoing.close()
            finally:
                incoming.close()
            target.chmod(path.stat().st_mode & 0o777)
            seen.add(relative)
        else:
            recovery._fingerprint(path, target)
    for output, mode in reversed(directory_modes):
        output.chmod(mode)
    if seen != dbs:
        raise recovery.RecoveryError("sqlite_snapshot_missing")


def daily(state, transport, today=None, force=False, request_id=None):
    """Retain a pending encrypted archive until its receipt is confirmed."""
    state = recovery.directory(Path(state))
    today = today or datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    with (state / ".backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads((state / "registration.json").read_text())
        record_path = state / "last-success.json"
        pending = state / "pending.cms"
        pending_request = state / "pending-request.json"
        try:
            previous = json.loads(record_path.read_text())
        except FileNotFoundError:
            previous = {}
        # A committed receipt may survive a crash before pending cleanup.
        if pending.exists() and previous.get("sha256") == encrypted.digest(pending):
            pending.unlink()
            pending_request.unlink(missing_ok=True)
        if request_id and previous.get("request_id") == request_id:
            return {"status": "already_completed", **previous}
        if previous.get("day") == today and not force and not pending.exists():
            return {"status": "already_completed", **previous}
        while True:
            if not pending.exists():
                write_json(pending_request, {"request_id": request_id})
                with tempfile.TemporaryDirectory(dir=state) as tmp:
                    exported = Path(tmp) / "snapshot"
                    snapshot(Path(config["source"]), exported, config["sqlite_paths"])
                    encrypted.seal(exported, state / "recipient.pem", pending)
            try:
                pending_id = json.loads(pending_request.read_text()).get("request_id")
            except FileNotFoundError:
                pending_id = None  # pending archive from an older sender version
            checksum = encrypted.digest(pending)
            receipt = transport.call("receive", config["remote_root"], checksum, pending)
            if (not isinstance(receipt, dict) or set(receipt) != {"sha256", "generation"}
                    or receipt["sha256"] != checksum
                    or not isinstance(receipt["generation"], str)
                    or not encrypted.GENERATION.fullmatch(receipt["generation"])):
                raise recovery.RecoveryError("delivery_not_confirmed")
            record = {"day": today, **receipt, "request_id": pending_id}
            write_json(record_path, record)
            pending.unlink()
            pending_request.unlink(missing_ok=True)
            # A pre-update/manual request needs a fresh snapshot, not merely a
            # receipt for a previously interrupted scheduled backup.
            if request_id and pending_id != request_id:
                continue
            return {"status": "delivered", **record}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("describe", "receive"):
        command = sub.add_parser(name)
        command.add_argument("root", type=Path)
        if name == "receive":
            command.add_argument("checksum")
    command = sub.add_parser("register")
    command.add_argument("state", type=Path)
    command.add_argument("source", type=Path)
    command.add_argument("--target", required=True)
    command.add_argument("--remote-root", required=True)
    command.add_argument("--remote-script", required=True)
    command.add_argument("--sqlite", action="append", default=[])
    command.add_argument("--transport", choices=("commander-ssh", "ssh"), default="commander-ssh")
    command = sub.add_parser("daily")
    command.add_argument("state", type=Path)
    command.add_argument("--force", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "describe":
            result = describe(args.root)
        elif args.action == "receive":
            result = receive(args.root, args.checksum, sys.stdin.buffer)
        elif args.action == "register":
            transport = SSHTransport(args.target, args.remote_script, args.transport)
            register(args.state, args.source, args.sqlite, args.remote_root,
                     args.target, args.remote_script, transport, args.transport)
            result = {"status": "registered"}
        else:
            config = json.loads((args.state / "registration.json").read_text())
            transport = SSHTransport(config["target"], config["script"], config["transport"])
            result = daily(args.state, transport, force=args.force)
        print(json.dumps(result))
        return 0
    except (OSError, recovery.RecoveryError, sqlite3.Error, ValueError, KeyError, TypeError):
        print(json.dumps({"status": "error", "reason": "backup_operation_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
