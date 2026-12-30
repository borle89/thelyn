"""Optional OIDC access beside the existing operator credential."""
from __future__ import annotations

import asyncio
import sys
from contextlib import AsyncExitStack, asynccontextmanager
import hmac
import json
from urllib.parse import urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp_proxy.proxy_server import create_proxy_server
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
import uvicorn

from .http_oidc import OidcSettings, OidcTokenVerifier


def _mcp_request(payload: object, *, execution_allowed: bool) -> bool:
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return False
    if payload.get("method") in ("initialize", "notifications/initialized", "ping", "tools/list"):
        return True
    args = payload.get("params")
    if payload.get("method") != "tools/call" or not isinstance(args, dict):
        return False
    name = args.get("name")
    return isinstance(name, str) and bool(name) and (name == "operation_discover" or execution_allowed)


class CatalogGate:
    def __init__(self, verifier, operator_token, operator_handler, catalog_handler, execute_scope=None,
                 identity_handler=None, identity_observer=None, client_registry=None, legacy_compatibility=False):
        self.verifier, self.operator_token = verifier, operator_token
        self.operator_handler, self.catalog_handler = operator_handler, catalog_handler
        self.execute_scope = execute_scope
        # Optional trusted identity-aware route; existing transport is unchanged.
        self.identity_handler = identity_handler
        self.identity_observer = identity_observer
        self.client_registry = client_registry
        self.legacy_compatibility = legacy_compatibility
        if client_registry is not None and identity_handler is None:
            raise ValueError("registered clients require trusted identity routing")

    async def dispatch(self, scope, receive, send):
        if scope["type"] != "http":
            return
        if scope["path"] != "/mcp":
            return await Response(status_code=404)(scope, receive, send)
        request = Request(scope, receive)
        headers = request.headers.getlist("authorization")
        if len(headers) != 1:
            return await self.unauthorized(scope, receive, send)
        scheme, _, value = headers[0].partition(" ")
        if scheme.lower() != "bearer" or not value.isascii():
            return await self.unauthorized(scope, receive, send)
        if hmac.compare_digest(value, self.operator_token):
            return await self.operator_handler(scope, receive, send)
        actor = None
        verified = None
        if self.client_registry is not None:
            from .ai_clients import ClientRegistryError
            try:
                actor = self.client_registry.authenticate_token(value)
            except ClientRegistryError:
                return await Response(status_code=503)(scope, receive, send)
        if actor is None:
            verified = await self.verifier.verify_token(value) if self.verifier is not None else None
            if verified is None:
                return await self.unauthorized(scope, receive, send)
            if self.client_registry is not None:
                try:
                    actor = self.client_registry.resolve_oidc(verified)
                    if actor is None and (not self.legacy_compatibility or self.client_registry.has_oidc(verified)):
                        return await self.unauthorized(scope, receive, send)
                except ClientRegistryError:
                    return await Response(status_code=503)(scope, receive, send)
        if request.method != "POST":
            return await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
        # Keep catalog sessions separate (stateless) and forward explicitly parsed JSON.
        try:
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 1024 * 1024:
                    return await Response(status_code=413)(scope, receive, send)
            payload = json.loads(body)
        except (UnicodeError, ValueError):
            return await Response(status_code=400)(scope, receive, send)
        # Named CLI tokens use the agreed central operation policy; the
        # existing verified OAuth scope distinction is retained.
        execution_allowed = (verified is None and actor is not None) or (
            verified is not None and self.execute_scope is not None and self.execute_scope in verified.scopes)
        if not _mcp_request(payload, execution_allowed=execution_allowed):
            return await JSONResponse({"error": "scope_limited_to_catalog"}, status_code=403)(scope, receive, send)
        clean = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
        # Do not forward the user's OAuth token or an operator session ID.
        forwarded = {**scope, "headers": [(k, v) for k, v in scope["headers"]
                                          if k.lower() not in (b"authorization", b"mcp-session-id", b"content-length")]}
        forwarded["headers"].append((b"content-length", str(len(clean)).encode("ascii")))
        first = True
        async def replay():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": clean, "more_body": False}
            return await receive()
        if self.identity_handler is not None:
            from .http_mcp_identity import external_actor
            try:
                if actor is None:
                    actor = external_actor(verified)
            except (ValueError, AttributeError, TypeError):
                return await self.unauthorized(scope, receive, send)
            # Pass the server-authenticated identity as an in-process value,
            # never as a public HTTP header or request parameter.
            if self.identity_observer is not None:
                self.identity_observer(actor, verified.expires_at if verified is not None else None)
            return await self.identity_handler(actor, forwarded, replay, send)
        return await self.catalog_handler(forwarded, replay, send)

    @staticmethod
    async def unauthorized(scope, receive, send):
        await Response("Unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)


def serve(settings: OidcSettings | None, operator_token: str, authority: str, host: str, port: int,
          environ: dict[str, str], webhook=None, *, identity_handler=None, policy_runtime=None, registered_clients=False, legacy_compatibility=False):
    resource_host = urlsplit(settings.resource).netloc.removesuffix(":443") if settings else authority.removesuffix(":443")
    if authority.removesuffix(":443") != resource_host:
        raise ValueError("OAuth resource does not match the HTTP authority")
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[authority, resource_host, resource_host + ":443", "127.0.0.1:*", "localhost:*"],
        allowed_origins=["https://" + resource_host, "http://127.0.0.1:*", "http://localhost:*"],
    )
    verifier = OidcTokenVerifier(settings) if settings else None
    params = StdioServerParameters(command="homelab-commander-mcp", env=environ)
    delegate = None
    identity_observer = None
    runtime_route = None
    client_registry = None
    if registered_clients and policy_runtime is None:
        raise ValueError("registered clients require trusted runtime")
    if policy_runtime is not None:
        from .policy_http_runtime import IdentityRuntimeRoute
        if identity_handler is not None:
            raise ValueError("choose one trusted identity handler")
        client_registry = policy_runtime.clients if registered_clients else None
        from .policy_startup import LEGACY_HTTP
        runtime_route = IdentityRuntimeRoute(policy_runtime,environ,security,client_registry=client_registry,
                                             legacy_actor=LEGACY_HTTP if legacy_compatibility else None,
                                             legacy_compatibility=legacy_compatibility)
        # Keep the existing shared bearer/session transport, but execute every
        # operation as its own external actor rather than a human operator.
        if legacy_compatibility:
            params = StdioServerParameters(command=sys.executable,
                       args=["-m", "homelab_commander.policy_child"],
                       env=policy_runtime.child_env(environ, LEGACY_HTTP))
        identity_handler = runtime_route.dispatch
        identity_observer = runtime_route.observe

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal delegate
        async with AsyncExitStack() as stack:
            r1, w1 = await stack.enter_async_context(stdio_client(params))
            op_client = await stack.enter_async_context(ClientSession(r1, w1))
            async with asyncio.timeout(15):
                operator = await create_proxy_server(op_client)
            op = StreamableHTTPSessionManager(operator, security_settings=security)
            cat = None
            if settings:
                r2, w2 = await stack.enter_async_context(stdio_client(params))
                read_client = await stack.enter_async_context(ClientSession(r2, w2))
                async with asyncio.timeout(15):
                    catalog = await create_proxy_server(read_client)
                cat = StreamableHTTPSessionManager(catalog, json_response=True, stateless=True, security_settings=security)
            await stack.enter_async_context(op.run())
            if cat is not None:
                await stack.enter_async_context(cat.run())
            delegate = CatalogGate(verifier, operator_token, op.handle_request,
                                   cat.handle_request if cat else None,
                                   settings.execute_scope if settings else None,
                                   identity_handler=identity_handler, identity_observer=identity_observer,
                                   client_registry=client_registry, legacy_compatibility=legacy_compatibility)
            if runtime_route is not None:
                await stack.enter_async_context(runtime_route.running())
            from .extensions import background_tasks
            from .web_core_reads import web_reads

            triage = triage_sink = core_update = update_sink = None
            if policy_runtime is not None and environ.get("HOMELAB_COMMANDER_WEB_CORE_SOCKET"):
                from .policy_startup import CE_OPERATOR
                triage, triage_sink = policy_runtime.triage_operator(CE_OPERATOR, environ)
                core_update, update_sink = policy_runtime.core_update_operator(CE_OPERATOR,environ)
                if update_sink is not None:
                    stack.callback(update_sink.close)
                if triage_sink is not None:
                    stack.callback(triage_sink.close)
            await stack.enter_async_context(web_reads(op_client, environ, triage=triage, core_update=core_update))
            async with background_tasks(environ, op_client):
                yield

    app = Starlette(lifespan=lifespan)

    async def asgi(scope, receive, send):
        if scope["type"] == "http" and delegate is not None:
            if webhook is not None and scope["path"].startswith("/webhooks/"):
                return await webhook(scope, receive, send)
            return await delegate.dispatch(scope, receive, send)
        return await app(scope, receive, send)

    uvicorn.run(asgi, host=host, port=port, access_log=False, lifespan="on")
