"""Outbound host-agent registry, WebSocket session and gateway service."""
from __future__ import annotations

import json
import os
import re
import time
from . import agent_observation
from .agent_link_codec import _decode_link, _encode_link
from .host_agent_protocol import (
    HostClientError, _agent_operation, _candidate_page, _is_docker_request,
    _is_file_transfer, _is_native_exec, _is_package_job, _is_service_status,
)

class AgentRegistry:
    def __init__(self, path, clock=None):
        import sqlite3
        self.db = sqlite3.connect(path)
        self.clock = clock or time.time
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS pairing(code_hash BLOB PRIMARY KEY, agent_id TEXT UNIQUE NOT NULL, expires REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS agent(agent_id TEXT PRIMARY KEY, public_key BLOB NOT NULL);"
        )

        from .agent_uninstall import AgentUninstall
        self.uninstalls = AgentUninstall(self.db)
        self.observations = agent_observation.AgentObservations(self.db)
        from .host_profile import HostProfiles
        self.profiles = HostProfiles(self.db, self.clock)

    def issue(self, agent_id, ttl=900):
        import hashlib
        import secrets
        if not isinstance(agent_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", agent_id):
            raise ValueError("invalid agent name")
        if type(ttl) is not int or not 1 <= ttl <= 900:
            raise ValueError("invalid expiration")
        code = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("DELETE FROM pairing WHERE expires<=?", (self.clock(),))
            if self.db.execute("SELECT 1 FROM agent WHERE agent_id=?", (agent_id,)).fetchone():
                raise ValueError("agent already enrolled")
            self.db.execute("INSERT INTO pairing VALUES (?,?,?)",
                            (hashlib.sha256(code.encode()).digest(), agent_id, self.clock() + ttl))
        return code

    def enroll(self, code, public_key):
        import hashlib
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        key = _decode_link(public_key, 32)
        Ed25519PublicKey.from_public_bytes(key)
        digest = hashlib.sha256(_encode_link(_decode_link(code, 32)).encode()).digest()
        with self.db:
            row = self.db.execute(
                "DELETE FROM pairing WHERE code_hash=? AND expires>? RETURNING agent_id",
                (digest, self.clock()),
            ).fetchone()
            if row is None:
                raise ValueError("enrollment rejected")
            self.db.execute("INSERT INTO agent VALUES (?,?)", (row[0], key))
        return row[0]

    def authenticate(self, agent_id, nonce, signature):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        if not isinstance(agent_id, str) or len(agent_id) > 63 or len(nonce) != 32:
            raise ValueError("authentication rejected")
        row = self.db.execute("SELECT public_key FROM agent WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise ValueError("authentication rejected")
        Ed25519PublicKey.from_public_bytes(row[0]).verify(
            _decode_link(signature, 64), b"commander-agent-wss-v1\x00" + nonce,
        )

class AgentGateway:
    def __init__(self, registry):
        self.registry = registry
        self.sessions = {}
        self.profile_sessions = {}

    async def accept(self, ws):
        import asyncio
        import secrets
        from aiohttp import WSMsgType
        from cryptography.exceptions import InvalidSignature
        nonce = secrets.token_bytes(32)
        await ws.send_json({"type": "challenge", "nonce": _encode_link(nonce),
                            "observations": True, "host_profiles": True})
        try:
            auth = await asyncio.wait_for(ws.receive_json(), 10)
            if (not isinstance(auth, dict) or set(auth) != {"type", "agent_id", "signature"}
                    or auth["type"] != "authenticate"):
                raise ValueError("invalid authentication")
            name = auth["agent_id"]
            self.registry.authenticate(name, nonce, auth["signature"])
        except (ValueError, TypeError, TimeoutError, InvalidSignature, RecursionError):
            await ws.close(code=1008, message=b"authentication rejected")
            return
        if name in self.sessions:
            await ws.close(code=1008, message=b"agent already connected")
            return
        entry = (ws, {}, asyncio.Lock())
        self.sessions[name] = entry
        try:
            await ws.send_json({"type": "ready", "agent_id": name})
            async for frame in ws:
                if frame.type != WSMsgType.TEXT:
                    break
                try:
                    data = json.loads(frame.data)
                except (ValueError, RecursionError):
                    data = None
                if isinstance(data, dict) and data.get("type") == "host_profile":
                    # The authenticated session determines the identity, not
                    # an agent-supplied ID. One accepted profile per connection.
                    if (set(data) == {"type", "profile"} and name not in self.profile_sessions
                            and self.registry.profiles.accept(name, data["profile"])):
                        self.profile_sessions[name] = entry
                    continue
                if isinstance(data, dict) and data.get("type") == "observation_events":
                    try:
                        ids = self.registry.observations.accept(name, data)
                    except (ValueError, TypeError):
                        await ws.close(code=1008, message=b"invalid observations")
                        break
                    await ws.send_json({"type": "observation_ack", "ids": ids})
                    continue
                if (not isinstance(data, dict)
                        or set(data) not in ({"type", "id", "result"}, {"type", "id", "error"})
                        or data["type"] != "result" or not isinstance(data["id"], str)):
                    await ws.close(code=1008, message=b"invalid result")
                    break
                future = entry[1].get(data["id"])
                if future is not None and not future.done():
                    future.set_result(data)
        finally:
            del self.sessions[name]
            self.profile_sessions.pop(name, None)
            for future in entry[1].values():
                if not future.done():
                    future.set_exception(HostClientError("Agent disconnected; result unknown"))

    async def request(self, name, request, *, expected=None):
        import asyncio
        import secrets
        _agent_operation(request)
        entry = self.sessions.get(name)
        if entry is None or (expected is not None and entry is not expected):
            raise HostClientError("Agent not connected")
        ws, pending, lock = entry
        async with lock:
            if self.sessions.get(name) is not entry:
                raise HostClientError("Agent not connected")
            identifier = secrets.token_urlsafe(16)
            future = asyncio.get_running_loop().create_future()
            pending[identifier] = future
            try:
                await ws.send_json({"type": "request", "id": identifier,
                                    "operation": request["operation"],
                                    "arguments": {k: v for k, v in request.items() if k != "operation"}})
                reply = await asyncio.wait_for(future, 40)
                if request == {"operation": "package_worker"} and reply.get("error") == "unsupported host-agent request":
                    return {"available": False}
                if request == {"operation": "package_check"} and reply.get("error") == "unsupported host-agent request":
                    raise HostClientError("Installed agent does not support native package checks")
                if _is_native_exec(request) and reply.get("error") == "unsupported host-agent request":
                    raise HostClientError("Installed agent does not support native host commands")
                if _is_file_transfer(request) and reply.get("error") == "unsupported host-agent request":
                    raise HostClientError("Installed agent does not support guarded file operations" if request["operation"] in ("file_effect", "file_create_guarded", "file_change_guarded") else "Installed agent does not support native file transfer")
                if _is_package_job(request) and not isinstance(reply.get("result"), dict):
                    error = reply.get("error")
                    reasons = {"unsupported host-agent request": "Installed agent does not support native package jobs",
                               "local package worker unavailable": "Native package worker is unavailable",
                               "local package job not accepted": "Host package job was not accepted",
                               "package job status unavailable": "Host package job status unavailable"}
                    raise HostClientError(reasons.get(error, "Host package operation did not succeed"))
                if not isinstance(reply.get("result"), dict):
                    raise HostClientError("Host operation did not succeed")
                return reply["result"]
            except (TimeoutError, ConnectionError):
                raise HostClientError("Agent result unknown") from None
            finally:
                pending.pop(identifier, None)
                if future.done() and not future.cancelled():
                    future.exception()
                elif not future.done():
                    future.cancel()

def make_agent_app(registry, gateway):
    from aiohttp import web
    app = web.Application(client_max_size=4096)

    async def enroll(request):
        try:
            body = await request.json()
            if isinstance(body, dict) and "uninstall_job" in body:
                result = registry.uninstalls.receipt(body)
                return web.json_response({"status": result["status"]}, headers={"Cache-Control": "no-store"})
            if not isinstance(body, dict) or set(body) != {"code", "public_key"}:
                raise ValueError("invalid enrollment")
            name = registry.enroll(body["code"], body["public_key"])
        except (ValueError, TypeError, RecursionError):
            return web.json_response({"error": "enrollment rejected"}, status=400,
                                     headers={"Cache-Control": "no-store"})
        return web.json_response({"agent_id": name}, status=201, headers={"Cache-Control": "no-store"})

    async def connect(request):
        ws = web.WebSocketResponse(max_msg_size=65536, heartbeat=30, compress=False)
        await ws.prepare(request)
        await gateway.accept(ws)
        return ws

    app.router.add_post("/agent/enroll", enroll)
    app.router.add_get("/agent/connect", connect)
    return app

async def serve_agent_gateway(registry, *, bind, port, tls, socket_path, artifact_cache=None):
    import asyncio
    from aiohttp import web
    from .agent_overview import AgentOverview, gateway_catalog_fetch
    from .agent_update import AgentUpdateJobs
    from .tune_candidates import TuneCandidates

    gateway = AgentGateway(registry)
    updates = None
    release_task = None
    profile_task = None
    outgoing_task = None
    outgoing_box = None
    outgoing_seeded = False
    # Outgoing notifications are optional. An unavailable notification state
    # must not prevent the agent gateway from starting.
    from . import platform_webhooks
    import logging
    import sqlite3
    try:
        outgoing_box = platform_webhooks.from_env()
        if outgoing_box is not None:
            known = {row[0] for row in registry.db.execute("SELECT agent_id FROM agent")}
            await asyncio.to_thread(outgoing_box.seed_agents, known)
            outgoing_seeded = True
    except (OSError, sqlite3.Error, ValueError):
        logging.getLogger(__name__).warning("Outgoing agent event state unavailable")
    tune_task = None
    tune_webhook_task = None
    tune_webhook_jobs = None
    if outgoing_box is not None:
        from .webhook_tune_jobs import PackageWebhookJobs
        try:
            tune_webhook_jobs = PackageWebhookJobs(gateway, outgoing_box)
        except (OSError, sqlite3.Error, ValueError):
            logging.getLogger(__name__).warning("Outgoing Tune package job evidence unavailable")
    tune = TuneCandidates(gateway)
    from .release_channels import ChannelStore, public_catalog_url
    database = registry.db.execute("PRAGMA database_list").fetchone()[2]
    channel_store = ChannelStore(database)
    overview = AgentOverview(gateway, gateway_catalog_fetch(os.environ, artifact_cache),
                             preview=os.environ.get("HOMELAB_COMMANDER_RELEASE_PREVIEW") == "1",
                             channel_store=channel_store, public_source=bool(public_catalog_url()))

    async def local_call(reader, writer):
        try:
            envelope = json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
            if not isinstance(envelope, dict) or set(envelope) != {"agent_id", "request"}:
                raise ValueError
            identity = envelope["agent_id"]
            if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", identity):
                raise ValueError
            request = envelope["request"]
            if (isinstance(request, dict) and set(request) <= {"operation", "cursor"}
                    and request.get("operation") in {"agent_targets", "package_targets"}):
                cursor = request.get("cursor", "")
                if not isinstance(cursor, str) or (cursor and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", cursor)):
                    raise ValueError("invalid agent cursor")
                identities = [row[0] for row in registry.db.execute(
                    "SELECT agent_id FROM agent WHERE agent_id > ? ORDER BY agent_id LIMIT 257", (cursor,))]
                if request["operation"] == "agent_targets":
                    removed = {name for name in registry.uninstalls.removed() if name > cursor}
                    page = sorted(set(identities) | removed)[:257]
                    reply = {"agents": [{"agent_id": identity, "connection": "connected" if identity in gateway.sessions else "offline"}
                                        for identity in page[:256] if identity not in removed],
                             "removed": [identity for identity in page[:256] if identity in removed]}
                else:
                    page = identities
                    reply = {"items": page[:256]}
                if len(page) > 256:
                    reply["next_cursor"] = page[255]
            elif request == {"operation": "release_channel_get"}:
                reply = overview.public_channel_status()
            elif (isinstance(request, dict) and set(request) == {"operation", "channel"}
                  and request["operation"] == "release_channel_save"):
                channel_store.save(request["channel"])
                reply = overview.public_channel_status()
            elif (isinstance(request, dict) and set(request) <= {"operation", "cursor"}
                  and request.get("operation") in {"agent_overview", "agent_overview_refresh",
                                                    "agent_profiles", "agent_profiles_refresh",
                                                    "agent_profiles_refresh_batch"}):
                cursor = request.get("cursor", "")
                if not isinstance(cursor, str) or (cursor and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", cursor)):
                    raise ValueError("invalid agent cursor")
                operation = request["operation"]
                if operation in {"agent_overview", "agent_overview_refresh"}:
                    if operation == "agent_overview_refresh":
                        await overview.refresh(force=True)
                    reply = await overview.snapshot(updates, cursor=cursor)
                elif operation == "agent_profiles_refresh_batch":
                    reply = await overview.refresh_profiles(force=True, cursor=cursor, paged=True)
                else:
                    refresh = (await overview.refresh_profiles(force=True, cursor=cursor, paged=True)
                               if operation == "agent_profiles_refresh" else None)
                    reply = overview.profile_inventory(cursor=cursor)
                    if refresh is not None:
                        reply["refresh"] = refresh
            elif request == {"operation": "uninstall_start"}:
                reply = await registry.uninstalls.start(gateway, identity)
            elif (isinstance(request, dict) and set(request)=={"operation","job_id"}
                  and request["operation"]=="uninstall_status"):
                reply = registry.uninstalls.get(identity, request["job_id"])
            elif (isinstance(request, dict) and request.get("operation") == "package_candidates"
                  and set(request) in ({"operation"}, {"operation", "offset"})):
                reply = _candidate_page(tune.snapshot(identity), request.get("offset", 0))
            elif request == {"operation": "package_check"}:
                report = await tune.refresh(identity, force=True)
                reply = dict(report)
                if len(report["packages"]) > 100:
                    reply["packages"] = report["packages"][:100]
                    reply["truncated"] = True
            elif request == {"operation": "installer_release"}:
                source = None if artifact_cache is None else getattr(artifact_cache, "resolve_ref", None)
                if source is None:
                    reply = {"configured": False}
                else:
                    from .agent_artifacts import ArtifactUnavailable
                    try:
                        bundles = await asyncio.to_thread(
                            source.latest_installation, overview.current_channel() if overview.public_source
                            else os.environ.get("HOMELAB_COMMANDER_RELEASE_PREVIEW") == "1")
                        reply = {"configured": True, "bundles": {}}
                        for platform, (agent, updater, inventory) in bundles.items():
                            origin = artifact_cache.origin
                            reply["bundles"][platform] = {
                                "bundle_url": f"{origin}/agent/artifacts/{agent.version}/{agent.platform}",
                                "digest": agent.sha256,
                                "updater_url": f"{origin}/agent/artifacts/{updater.version}/{updater.platform}",
                                "updater_digest": updater.sha256,
                                "inventory": inventory,
                            }
                    except ArtifactUnavailable:
                        raise HostClientError("No complete connected agent installation release could be confirmed") from None
            elif (request in ({"operation": "health"}, {"operation": "package_check"}, {"operation": "package_worker"}) or _is_service_status(request)
                    or agent_observation.is_start(request) or _is_file_transfer(request) or _is_package_job(request) or _is_native_exec(request) or _is_docker_request(request)):
                reply = await gateway.request(identity, request)
                if tune_webhook_jobs is not None and _is_package_job(request):
                    try:
                        tune_webhook_jobs.accepted(identity, request, reply)
                        if request["operation"] == "package_job_status" and not request.get("offset"):
                            tune_webhook_jobs.observe(identity, reply)
                    except (OSError, sqlite3.Error, ValueError, platform_webhooks.webhook_out.WebhookError):
                        logging.getLogger(__name__).warning("Outgoing Tune package job evidence unavailable")
            elif agent_observation.is_list(request):
                reply = registry.observations.list(identity, request["watch_id"], request["limit"])
            elif updates is not None and isinstance(request, dict):
                if set(request) == {"operation", "version"} and request["operation"] == "update_start":
                    if overview.public_source:
                        snapshot = await overview.snapshot(updates)
                        candidate = next((row for row in snapshot["items"] if row["agent_id"] == identity), None)
                        if (snapshot.get("public_channel") != overview.current_channel()
                                or candidate is None or candidate["available"] != request["version"]
                                or candidate["newer"] is not True):
                            raise HostClientError("No newer published Agent release in the selected channel")
                    reply = updates.start(identity, request["version"])
                elif set(request) == {"operation", "job_id"} and request["operation"] == "update_status":
                    reply = updates.status(identity, request["job_id"])
                else:
                    raise ValueError
            else:
                raise ValueError
            result = {"result": reply}
        except HostClientError as error:
            result = {"error": str(error)}
        except (ValueError, TypeError, RecursionError, TimeoutError):
            result = {"error": "Invalid gateway request"}
        try:
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    if socket_path.exists() or socket_path.is_symlink():
        raise ValueError("gateway socket path already exists")
    app = make_agent_app(registry, gateway)
    if artifact_cache is not None:
        from .agent_artifacts import add_artifact_route

        add_artifact_route(app, artifact_cache)
    runner = web.AppRunner(app, access_log=None)
    server = await asyncio.start_unix_server(local_call, path=socket_path, limit=65536)
    try:
        socket_path.chmod(0o600)
        if artifact_cache is not None:
            updates = AgentUpdateJobs(gateway, artifact_cache)
            updates.start_receipt_reconciliation()
        await runner.setup()
        site = web.TCPSite(runner, host=bind, port=port, ssl_context=tls)
        await site.start()
        release_task = asyncio.create_task(overview.run())
        profile_task = asyncio.create_task(overview.run_profiles())
        if outgoing_box is not None:
            outgoing_task = asyncio.create_task(platform_webhooks.run_agent_events(
                registry, gateway, overview, updates, outbox=outgoing_box, seeded=outgoing_seeded, tune=tune))
        tune_task = asyncio.create_task(tune.run())
        if tune_webhook_jobs is not None:
            tune_webhook_task = asyncio.create_task(tune_webhook_jobs.run())
        async with server:
            await server.serve_forever()
    finally:
        server.close()
        await server.wait_closed()
        if outgoing_task is not None:
            outgoing_task.cancel()
            await asyncio.gather(outgoing_task, return_exceptions=True)
        if release_task is not None:
            release_task.cancel()
            await asyncio.gather(release_task, return_exceptions=True)
        if tune_webhook_task is not None:
            tune_webhook_task.cancel()
            await asyncio.gather(tune_webhook_task, return_exceptions=True)
        if profile_task is not None:
            profile_task.cancel()
            await asyncio.gather(profile_task, return_exceptions=True)
        if tune_task is not None:
            tune_task.cancel()
            await asyncio.gather(tune_task, return_exceptions=True)
        if updates is not None:
            await updates.close()
        await runner.cleanup()
        socket_path.unlink(missing_ok=True)
