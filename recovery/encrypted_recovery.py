"""Encrypted Turnback generations for independent backup/restore."""
import argparse
from contextlib import contextmanager
import datetime
import fcntl
import getpass
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

import rootine_recovery as recovery

GENERATION = re.compile(r"turnback-\d{8}T\d{12}Z\.cms\Z")


def openssl(*args, passphrase=None):
    if passphrase is not None and (not passphrase or "\n" in passphrase or "\r" in passphrase):
        raise recovery.RecoveryError("invalid_passphrase")
    try:
        subprocess.run(["openssl", *map(str, args)], check=True,
                       input=(passphrase + "\n").encode() if passphrase is not None else b"",
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise recovery.RecoveryError("crypto_failed") from exc


def init_keypair(destination, passphrase):
    """Create the encrypted private key and public certificate together."""
    destination = Path(destination)
    if destination.exists():
        raise recovery.RecoveryError("keypair_exists")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "keypair"
        stage.mkdir(mode=0o700)
        openssl("req", "-x509", "-newkey", "rsa:3072", "-keyout", stage / "private.pem",
                "-out", stage / "recipient.pem", "-days", "3650", "-subj",
                "/CN=Turnback Backup Recipient", "-passout", "stdin", passphrase=passphrase)
        (stage / "private.pem").chmod(0o600)
        recovery._rename_no_replace(stage, destination)


def digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def seal(source, certificate, target):
    """Create a verified encrypted archive without needing the recovery passphrase."""
    target = Path(target)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp)
        bundle = stage / "bundle"
        recovery.create(source, bundle)
        recovery.verify(bundle)
        plain = stage / "bundle.tar"
        with tarfile.open(plain, "w") as archive:
            for item in sorted(bundle.iterdir()):
                archive.add(item, arcname=item.name)
        encrypted = stage / "backup.cms"
        openssl("cms", "-encrypt", "-binary", "-aes-256-gcm", "-stream",
                "-in", plain, "-outform", "DER", "-out", encrypted, certificate)
        encrypted.chmod(0o600)
        with encrypted.open("rb") as stream:
            os.fsync(stream.fileno())
        recovery._rename_no_replace(encrypted, target)
    return digest(target)


@contextmanager
def decrypted_bundle(encrypted, keypair, passphrase, scratch):
    """Yield only an authenticated, manifest-verified bundle inside private staging."""
    keypair = Path(keypair)
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        stage = Path(tmp)
        plain = stage / "bundle.tar"
        openssl("cms", "-decrypt", "-binary", "-inform", "DER", "-in", encrypted,
                "-recip", keypair / "recipient.pem", "-inkey", keypair / "private.pem",
                "-passin", "stdin", "-out", plain, passphrase=passphrase)
        bundle = stage / "bundle"
        bundle.mkdir(mode=0o700)
        with tarfile.open(plain) as archive:
            seen = set()
            for item in archive.getmembers():
                parts = Path(item.name).parts
                if (not parts or item.name.startswith("/") or ".." in parts
                        or item.name in seen or not (item.isdir() or item.isfile())
                        or parts[0] not in {recovery.MANIFEST, recovery.PAYLOAD}):
                    raise recovery.RecoveryError("invalid_archive")
                seen.add(item.name)
            def safe_member(member, destination):
                checked = tarfile.data_filter(member, destination)
                # Retain ordinary modes for our already-validated regular
                # files/directories. Never restore archived ownership or special bits.
                return checked.replace(mode=member.mode & 0o777)
            archive.extractall(bundle, filter=safe_member)
        count = recovery.verify(bundle)
        yield bundle, count


def verify_encrypted(encrypted, keypair, passphrase, scratch):
    with decrypted_bundle(encrypted, keypair, passphrase, scratch) as (_, count):
        return count


def restore(encrypted, keypair, passphrase, target):
    """Explicit restore into a NEW destination after authenticated decryption."""
    target = Path(target)
    with decrypted_bundle(encrypted, keypair, passphrase, target.parent) as (bundle, _):
        return recovery.restore(bundle, target)


def publish(encrypted, expected_sha256, destination):
    """Receive a completed generation; retain two only after byte verification."""
    destination = Path(destination)
    with (destination / ".turnback.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(dir=destination) as tmp:
            stage = Path(tmp) / "incoming"
            shutil.copyfile(encrypted, stage)
            stage.chmod(0o600)
            if digest(stage) != expected_sha256:
                raise recovery.RecoveryError("transfer_digest_mismatch")
            with stage.open("rb") as stream:
                os.fsync(stream.fileno())
            # A lost receipt may cause the identical encrypted generation to be retried.
            for previous in destination.iterdir():
                if GENERATION.fullmatch(previous.name) and previous.is_file() and not previous.is_symlink() and digest(previous) == expected_sha256:
                    return previous
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            target = destination / ("turnback-" + stamp + ".cms")
            recovery._rename_no_replace(stage, target)
            fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
                generations = sorted(p for p in destination.iterdir() if GENERATION.fullmatch(p.name)
                                     and p.is_file() and not p.is_symlink())
                for old in generations[:-2]:
                    old.unlink()
                os.fsync(fd)
            finally:
                os.close(fd)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    for action, parameters in (("init", ("destination",)), ("seal", ("source", "certificate", "target")),
                               ("publish", ("encrypted", "expected_sha256", "destination")),
                               ("restore", ("encrypted", "keypair", "target"))):
        command = subs.add_parser(action)
        for parameter in parameters:
            command.add_argument(parameter, type=str if parameter == "expected_sha256" else Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "init":
            secret = getpass.getpass("Recovery passphrase: ")
            if secret != getpass.getpass("Confirm recovery passphrase: "):
                raise recovery.RecoveryError("passphrase_mismatch")
            init_keypair(args.destination, secret)
        elif args.action == "seal":
            print(seal(args.source, args.certificate, args.target))
        elif args.action == "publish":
            print(publish(args.encrypted, args.expected_sha256, args.destination).name)
        else:
            print(restore(args.encrypted, args.keypair, getpass.getpass("Recovery passphrase: "), args.target))
    except (OSError, recovery.RecoveryError, tarfile.TarError):
        print("Turnback operation failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
