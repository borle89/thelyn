"""Thelyn's on-demand Host Agent artifact cache; Release URLs remain server-side."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
_DIGEST = re.compile(r"[a-f0-9]{64}")


class ArtifactUnavailable(RuntimeError):
    """Fixed errors suitable for the caller; do not expose upstream responses."""


@dataclass(frozen=True)
class ArtifactRef:
    version: str
    platform: str
    release_url: str
    sha256: str
    credential_ref: str | None = None
    credential_origin: str | None = None
    size_bytes: int | None = None

    def __post_init__(self):
        if not (_KEY.fullmatch(self.version) and _KEY.fullmatch(self.platform)
                and _DIGEST.fullmatch(self.sha256)):
            raise ValueError("invalid agent artifact reference")
        if self.size_bytes is not None and (type(self.size_bytes) is not int or self.size_bytes < 1):
            raise ValueError("invalid agent artifact size")
        parsed = urlsplit(self.release_url)
        if (_release_origin(parsed) is None or not parsed.path.startswith("/")
                or parsed.path == "/" or parsed.fragment):
            raise ValueError("expected an HTTPS artifact URL")
        if (self.credential_ref is None) != (self.credential_origin is None):
            raise ValueError("artifact credentials require a reference and HTTPS origin")
        if self.credential_ref is not None:
            origin = urlsplit(self.credential_origin)
            if (not _KEY.fullmatch(self.credential_ref) or _release_origin(origin) is None
                    or origin.path not in ("", "/") or origin.query or origin.fragment
                    or _release_origin(origin) != _release_origin(parsed)):
                raise ValueError("artifact credential origin mismatch")


def _release_origin(parsed):
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or not parsed.hostname):
        return None
    try:
        host = parsed.hostname
        if ":" in host:
            host = str(ipaddress.IPv6Address(host))
        elif not re.fullmatch(r"[a-z0-9.-]+", host, re.I):
            return None
        port = parsed.port
        if port == 0:
            return None
        return host, 443 if port is None else port
    except ValueError:
        return None


class _PrivateReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target_origin = _release_origin(urlsplit(newurl))
        if target_origin is None:
            raise ArtifactUnavailable("agent artifact download redirect is not HTTPS")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and target_origin != _release_origin(urlsplit(req.full_url)):
            redirected.remove_header("Authorization")
        return redirected


def _private_release_response(ref, *, timeout):
    from .credentials import resolve_token
    from .proxmox import ProxmoxError

    if _release_origin(urlsplit(ref.release_url)) != _release_origin(urlsplit(ref.credential_origin)):
        raise ArtifactUnavailable("private agent artifact origin mismatch")
    try:
        token = resolve_token(ref.credential_ref)
    except (OSError, ProxmoxError):
        raise ArtifactUnavailable("private agent artifact credential unavailable") from None
    request = Request(ref.release_url, headers={"Authorization": "token " + token,
                                    "Accept": "application/octet-stream"})
    return build_opener(_PrivateReleaseRedirect()).open(request, timeout=timeout)


class _ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ArtifactUnavailable("agent artifact download redirect is not HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ArtifactCache:
    def __init__(self, directory, refs, *, public_origin, budget_bytes, opener=None, resolve_ref=None):
        self.directory = Path(directory)
        self.refs = {}
        self.resolve_ref = resolve_ref
        for ref in refs:
            if (ref.version, ref.platform) in self.refs:
                raise ValueError("duplicate agent artifact reference")
            self.refs[ref.version, ref.platform] = ref
        parsed = urlsplit(public_origin)
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("expected an HTTP(S) agent cache origin")
        if type(budget_bytes) is not int or budget_bytes < 1:
            raise ValueError("agent artifact cache budget must be positive")
        self.origin = public_origin.rstrip("/")
        self.budget = budget_bytes
        self.opener = opener or build_opener(_ReleaseRedirect()).open
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    @staticmethod
    def _key(ref):
        return f"{ref.version}:{ref.platform}:{ref.sha256}"

    @contextmanager
    def _lock(self, name, mode):
        try:
            fd = os.open(self.directory / name,
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise ArtifactUnavailable("agent artifact cache lock unavailable") from None
        try:
            fcntl.flock(fd, mode)
            yield
        finally:
            os.close(fd)

    def _get_ref(self, version, platform):
        try:
            return self.refs[version, platform]
        except KeyError:
            if self.resolve_ref is None or not _KEY.fullmatch(version) or not _KEY.fullmatch(platform):
                raise ArtifactUnavailable("agent artifact version/platform not configured") from None
        ref = self.resolve_ref(version, platform)
        if not isinstance(ref, ArtifactRef) or (ref.version, ref.platform) != (version, platform):
            raise ArtifactUnavailable("agent artifact release reference mismatch")
        return ref

    @staticmethod
    def _valid(path, digest):
        try:
            with path.open("rb") as stream:
                return hmac.compare_digest(hashlib.file_digest(stream, "sha256").hexdigest(), digest)
        except FileNotFoundError:
            return False

    def _remove_for_budget(self, key, required, *, allow_partial=False):
        items = []
        for entry in self.directory.glob("*.bin"):
            items.append((entry.stat().st_mtime_ns, entry, entry.stat().st_size))
        total = sum(size for _, _, size in items)
        for _, entry, size in sorted(items):
            if total + required <= self.budget:
                return
            if entry.stem == key:
                continue
            try:
                with self._lock(entry.stem + ".lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                    entry.unlink()
                    total -= size
            except BlockingIOError:
                continue
        if total + required > self.budget and not allow_partial:
            raise ArtifactUnavailable("agent cache budget unavailable: artifacts are pinned")

    def _clean_interrupted_downloads(self):
        # The global lock makes an interrupted stager's unverified file unowned.
        for partial in self.directory.glob(".download-*"):
            partial.unlink()

    def _ensure(self, ref, key):
        final = self.directory / (key + ".bin")
        if self._valid(final, ref.sha256):
            final.touch()
            return final
        with self._lock(key + ".lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
            final.unlink(missing_ok=True)
            partial = None
            try:
                digest = hashlib.sha256()
                count = 0
                response = (_private_release_response(ref, timeout=30)
                            if ref.credential_ref is not None else self.opener(ref.release_url, timeout=30))
                with response as reply:
                    with tempfile.NamedTemporaryFile(prefix=".download-", dir=self.directory,
                                                     delete=False) as out:
                        partial = Path(out.name)
                        while chunk := reply.read(131072):
                            count += len(chunk)
                            if ref.size_bytes is not None and count > ref.size_bytes:
                                raise ArtifactUnavailable("agent artifact size mismatch")
                            if count > self.budget:
                                raise ArtifactUnavailable("agent artifact exceeds cache budget")
                            # Count the unverified staging file in the same disk budget.
                            self._remove_for_budget(key, count)
                            digest.update(chunk)
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                if ref.size_bytes is not None and count != ref.size_bytes:
                    raise ArtifactUnavailable("agent artifact size mismatch")
                if not count or not hmac.compare_digest(digest.hexdigest(), ref.sha256):
                    raise ArtifactUnavailable("agent artifact checksum mismatch")
                os.replace(partial, final)
                return final
            except ArtifactUnavailable:
                raise
            except OSError:
                raise ArtifactUnavailable("agent artifact download or cache write failed") from None
            finally:
                if partial is not None:
                    partial.unlink(missing_ok=True)

    @contextmanager
    def pin(self, version, platform):
        """Keep staged/in-use bytes until the caller closes this context."""
        with self._pin_ref(self._get_ref(version, platform)) as path:
            yield path

    @contextmanager
    def _pin_ref(self, ref):
        from contextlib import ExitStack
        key = self._key(ref)
        with ExitStack() as held:
            with self._lock(".cache.lock", fcntl.LOCK_EX):
                self._clean_interrupted_downloads()
                try:
                    path = self._ensure(ref, key)
                except BlockingIOError:
                    raise ArtifactUnavailable("invalid agent artifact is currently pinned") from None
                held.enter_context(self._lock(key + ".lock", fcntl.LOCK_SH))
            yield path

    @contextmanager
    def open_asset(self, version, platform):
        with self.pin(version, platform) as path, path.open("rb") as stream:
            yield stream

    def resolve(self, version, platform):
        ref = self._get_ref(version, platform)
        with self._pin_ref(ref):
            return {"version": version,
                    "artifact_url": f"{self.origin}/agent/artifacts/{quote(version, safe='')}/{quote(platform, safe='')}",
                    "sha256": ref.sha256}

    def prune(self):
        """Remove least-recently-used unpinned bytes until within budget."""
        with self._lock(".cache.lock", fcntl.LOCK_EX):
            self._clean_interrupted_downloads()
            self._remove_for_budget("", 0, allow_partial=True)


def connected_release_config(env):
    """Identify the deployment's release repository without embedding credentials."""
    repository = env.get("HOMELAB_COMMANDER_AGENT_RELEASE_REPOSITORY")
    if not repository:
        return None
    target = env.get("HOMELAB_COMMANDER_AGENT_RELEASE_TARGET")
    return {"repository": repository, **({"target": target} if target else {})}


def cache_from_env(env, *, state_dir=None):
    """Explicit configuration wins; otherwise reuse the already connected repository."""
    from . import release_channels
    if release_channels.public_catalog_url():
        # Public distribution uses only the one public repository; a private
        # connected source may never satisfy a public release selection.
        origin = env.get("HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN")
        if state_dir is None or not origin:
            return None
        from .public_release_source import public_release_source
        return ArtifactCache(Path(state_dir) / "release-cache-public", [], public_origin=origin,
                             budget_bytes=128 * 1024 * 1024,
                             resolve_ref=public_release_source(release_channels.PUBLIC_RELEASE_REPOSITORY))
    config = env.get("HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG")
    if not config:
        connected = connected_release_config(env)
        if connected is None:
            return None
        origin = env.get("HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN")
        if state_dir is None or not Path(state_dir).is_absolute() or not origin:
            raise ValueError("connected agent artifact cache needs the existing gateway state and install origin")
        from .agent_release_source import connected_release_source
        return ArtifactCache(Path(state_dir) / "release-cache", [], public_origin=origin,
                             budget_bytes=128 * 1024 * 1024, resolve_ref=connected_release_source(connected, env))
    path = Path(config)
    if not path.is_absolute():
        raise ValueError("agent artifact configuration path must be absolute")
    raw = json.loads(path.read_text(encoding="utf-8"))
    required = {"directory", "public_origin", "budget_bytes", "artifacts"}
    if not isinstance(raw, dict) or not required <= raw.keys() <= required | {"release_source"}:
        raise ValueError("invalid agent artifact configuration")
    if not Path(raw["directory"]).is_absolute() or not isinstance(raw["artifacts"], list):
        raise ValueError("invalid agent artifact configuration")
    refs = [ArtifactRef(**item) for item in raw["artifacts"]]
    resolve_ref = None
    if "release_source" in raw:
        from .agent_release_source import connected_release_source
        resolve_ref = connected_release_source(raw["release_source"], env)
    return ArtifactCache(raw["directory"], refs, public_origin=raw["public_origin"],
                         budget_bytes=raw["budget_bytes"], resolve_ref=resolve_ref)


def add_artifact_route(app, cache):
    """Expose the exact archived artifact from cache; never send its origin URL."""
    import asyncio
    from aiohttp import web

    async def download(request):
        version, platform = request.match_info["version"], request.match_info["platform"]
        manager = cache.open_asset(version, platform)
        enter = asyncio.create_task(asyncio.to_thread(manager.__enter__))
        try:
            stream = await asyncio.shield(enter)
        except ArtifactUnavailable:
            raise web.HTTPNotFound() from None
        except asyncio.CancelledError:
            try:
                await enter
            except ArtifactUnavailable:
                pass
            else:
                await asyncio.to_thread(manager.__exit__, None, None, None)
            raise
        try:
            response = web.StreamResponse(headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(os.fstat(stream.fileno()).st_size),
                "Cache-Control": "no-store",
            })
            await response.prepare(request)
            while chunk := await asyncio.to_thread(stream.read, 131072):
                await response.write(chunk)
            await response.write_eof()
            return response
        finally:
            await asyncio.to_thread(manager.__exit__, None, None, None)

    app.router.add_get("/agent/artifacts/{version}/{platform}", download, allow_head=False)
