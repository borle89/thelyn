"""Independent, offline Thelyn file-state recovery."""
import argparse
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile

VERSION = 1
PAYLOAD = "data"
MANIFEST = "manifest.json"


class RecoveryError(Exception):
    """Fixed diagnostic not containing private source names."""


def fail(code):
    raise RecoveryError(code)


def directory(path):
    if not stat.S_ISDIR(path.lstat().st_mode):
        fail("not_a_directory")
    return path.resolve(strict=True)


def valid_name(name):
    if not isinstance(name, str) or "\\" in name or "\x00" in name:
        return False
    p = PurePosixPath(name)
    return bool(p.parts) and not p.is_absolute() and ".." not in p.parts and str(p) == name


def walk(root):
    for base, directories, files in os.walk(root, followlinks=False, onerror=_walk_error):
        for name in sorted(directories) + sorted(files):
            p = Path(base) / name
            relative = p.relative_to(root).as_posix()
            if not valid_name(relative):
                fail("invalid_path")
            st = p.lstat()
            if stat.S_ISDIR(st.st_mode):
                yield relative, p, "directory"
            elif stat.S_ISREG(st.st_mode):
                yield relative, p, "file"
            else:
                fail("unsupported_entry")


def _walk_error(_):
    fail("io_error")


def _open(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            fail("unsupported_entry")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _fingerprint(source, dest=None):
    digest = hashlib.sha256()
    size = 0
    with _open(source) as inp:
        start = os.fstat(inp.fileno())
        out = dest.open("xb") if dest is not None else None
        try:
            while chunk := inp.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
                if out is not None:
                    out.write(chunk)
            if out is not None:
                out.flush()
                os.fchmod(out.fileno(), stat.S_IMODE(start.st_mode) & 0o777)
                os.fsync(out.fileno())
        finally:
            if out is not None:
                out.close()
        end = os.fstat(inp.fileno())
        if size != start.st_size or (start.st_size, start.st_mtime_ns, start.st_ctime_ns) != (
            end.st_size, end.st_mtime_ns, end.st_ctime_ns
        ):
            fail("source_changed")
    return size, digest.hexdigest()


def _inventory(source, dest=None):
    entries = {}
    directory_modes = []
    for relative, p, kind in walk(source):
        output = dest / relative if dest is not None else None
        if kind == "directory":
            if output is not None:
                output.mkdir(mode=0o700)
                directory_modes.append((output, p.stat().st_mode & 0o777))
            entries[relative] = {"type": kind}
        else:
            size, digest = _fingerprint(p, output)
            entries[relative] = {"type": kind, "size": size, "sha256": digest}
    # Apply ordinary directory modes after copying children. This retains
    # app-required private directories without blocking a read-only directory copy.
    for output, mode in reversed(directory_modes):
        output.chmod(mode)
    return entries


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            fail("duplicate_manifest_key")
        out[key] = value
    return out


def _manifest(bundle):
    if {p.name for p in bundle.iterdir()} != {PAYLOAD, MANIFEST}:
        fail("invalid_bundle_layout")
    try:
        with _open(bundle / MANIFEST) as f:
            d = json.load(f, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        fail("invalid_manifest")
    if not isinstance(d, dict) or set(d) != {"version", "entries"}:
        fail("invalid_manifest")
    if type(d["version"]) is not int or d["version"] != VERSION:
        fail("unsupported_version")
    entries = d["entries"]
    if not isinstance(entries, dict):
        fail("invalid_manifest")
    for name, row in entries.items():
        if not valid_name(name) or not isinstance(row, dict):
            fail("invalid_manifest")
        if row == {"type": "directory"}:
            continue
        if (set(row) != {"type", "size", "sha256"} or row["type"] != "file"
                or type(row["size"]) is not int or row["size"] < 0
                or not isinstance(row["sha256"], str)
                or re.fullmatch(r"[a-f0-9]{64}", row["sha256"]) is None):
            fail("invalid_manifest")
    return entries


def _rename_no_replace(source, dest):
    # A regular rename may silently replace a concurrent empty destination.
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        fail("atomic_publish_unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(dest), 1):
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            fail("destination_exists")
        if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            fail("atomic_publish_unavailable")
        fail("io_error")


def _publish(source, target, action):
    target = directory(target.parent) / target.name
    if target.is_relative_to(source):
        fail("destination_overlaps_source")
    if os.path.lexists(target):
        fail("destination_exists")
    with tempfile.TemporaryDirectory(prefix=".rootine-recovery-", dir=target.parent) as temp:
        stage = Path(temp) / "output"
        stage.mkdir(mode=0o700)
        result = action(stage)
        _rename_no_replace(stage, target)
        return result


def create(source, target):
    source = directory(source)

    def stage_bundle(stage):
        payload = stage / PAYLOAD
        payload.mkdir()
        entries = _inventory(source, payload)
        with (stage / MANIFEST).open("x", encoding="utf-8") as f:
            json.dump({"version": VERSION, "entries": entries}, f, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        return len(entries)

    return _publish(source, target, stage_bundle)


def verify(bundle):
    bundle = directory(bundle)
    expected = _manifest(bundle)
    if _inventory(directory(bundle / PAYLOAD)) != expected:
        fail("payload_mismatch")
    return len(expected)


def restore(bundle, target):
    bundle = directory(bundle)
    expected = _manifest(bundle)
    payload = directory(bundle / PAYLOAD)

    def stage_restore(stage):
        # Check the bytes actually copied; verification is not a separate
        # read that could disagree with the restored image.
        if _inventory(payload, stage) != expected:
            fail("payload_mismatch")
        return len(expected)

    return _publish(bundle, target, stage_restore)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    for name, path in (("create", "source"), ("verify", "bundle"), ("restore", "bundle")):
        command = subs.add_parser(name)
        command.add_argument(path, type=Path)
        if name != "verify":
            command.add_argument("target", type=Path)
    args = parser.parse_args(argv)
    previous = os.umask(0o077)
    try:
        if args.action == "create":
            count = create(args.source, args.target)
        elif args.action == "restore":
            count = restore(args.bundle, args.target)
        else:
            count = verify(args.bundle)
    except RecoveryError as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}))
        return 1
    except OSError:
        print(json.dumps({"status": "error", "reason": "io_error"}))
        return 1
    finally:
        os.umask(previous)
    print(json.dumps({"status": "ok", "operation": args.action, "entries": count}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
