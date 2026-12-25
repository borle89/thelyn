"""Identity-bound HTTP proxy session and durable continuation worker.

Used only with a trusted PolicyRuntime. One stateless proxy child per
verified OAuth request preserves the existing catalog transport behavior
without sharing actor context. No public private-resume method.
"""
from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp_proxy.proxy_server import create_proxy_server
from .policy_runtime import Role


class IdentityRuntimeRoute:
    def __init__(self,runtime,environ,security,*,clock=time.time,poll_seconds=1,client_registry=None,legacy_actor=None,legacy_compatibility=False):
        self.runtime,self.environ,self.security=runtime,environ,security
        self.clock,self.poll_seconds=clock,poll_seconds
        self.client_registry=client_registry
        self.legacy_actor=legacy_actor
        self.legacy_compatibility=legacy_compatibility
        # Authenticated contexts expire; no stored credentials or inferred
        # re-authentication after bridge restart. Revocable client registry
        # integration remains a prerequisite for general deployment.
        self.current={}

    def observe(self,actor,expires_at):
        if actor.role is Role.EXTERNAL and (isinstance(expires_at,int) or
                (expires_at is None and self.client_registry is not None)):
            self.current[actor]=expires_at

    def _registry_bound(self, actor):
        return self.client_registry is not None and (not self.legacy_compatibility or actor.identity.startswith("ai:"))

    def _active(self, actor):
        if self._registry_bound(actor):
            return self.client_registry.active(actor)
        if self.client_registry is not None and actor.identity.startswith("oidc:"):
            return self.client_registry.legacy_oidc_allowed(actor)
        return True

    async def dispatch(self,actor,scope,receive,send):
        if not self._active(actor):
            from starlette.responses import Response
            return await Response(status_code=401)(scope,receive,send)
        params=StdioServerParameters(command=sys.executable,
                    args=["-m","homelab_commander.policy_child"],
                    env=self.runtime.child_env(self.environ,actor,registered_client=self._registry_bound(actor)))
        async with stdio_client(params) as (read,write):
            async with ClientSession(read,write) as client:
                async with asyncio.timeout(15):
                    proxy=await create_proxy_server(client)
                manager=StreamableHTTPSessionManager(proxy,json_response=True,
                    stateless=True,security_settings=self.security)
                async with manager.run():
                    await manager.handle_request(scope,receive,send)

    async def continue_once(self):
        now=int(self.clock())
        self.current={actor:expiry for actor,expiry in self.current.items() if expiry is None or expiry>now}
        if self.client_registry is not None:
            self.current={actor:expiry for actor,expiry in self.current.items() if self._active(actor)}
            # Stable, revocable static-token identities can resume approved
            # jobs after a bridge restart even without another client request.
            self.current.update({actor:None for actor in self.client_registry.active_tokens()})
        if self.legacy_actor is not None:
            self.current[self.legacy_actor] = None
        for actor,expiry in list(self.current.items()):
            for job in self.runtime.queue.approved_for(actor):
                if ((expiry is not None and int(self.clock())>=expiry) or
                        not self._active(actor)):
                    break
                # Only a trusted private child startup accepts this job id.
                process=await asyncio.create_subprocess_exec(sys.executable,
                        "-m","homelab_commander.policy_child",
                        env=self.runtime.child_env(self.environ,actor,resume_job=job,
                            registered_client=self._registry_bound(actor)),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,stderr=None)
                try:
                    await process.wait()
                except asyncio.CancelledError:
                    if process.returncode is None:
                        process.terminate()
                        await process.wait()
                    raise

    @asynccontextmanager
    async def running(self):
        async def loop():
            while True:
                try:
                    await self.continue_once()
                except (OSError,ValueError):
                    # No queue mutation or automatic replay on unavailable
                    # state. A later poll can see still-approved requests.
                    pass
                await asyncio.sleep(self.poll_seconds)
        task=asyncio.create_task(loop())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
