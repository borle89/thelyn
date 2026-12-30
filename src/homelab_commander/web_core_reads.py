"""Let the separate Web container use the running Thelyn's read-only views."""
from contextlib import asynccontextmanager
import asyncio
import errno
import json
import os
from pathlib import Path
import socket
import stat
from secrets import token_urlsafe

SOCKET_ENV = "HOMELAB_COMMANDER_WEB_CORE_SOCKET"
_REQUEST = 8192
_RESPONSE = 4 * 1024 * 1024


def _path(env):
    raw = env.get(SOCKET_ENV)
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError("Thelyn Web core socket must have an absolute path")
    return path


def actions(env):
    path = _path(env)
    if path is None:
        return None

    def request(data):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                from . import web_progress
                if web_progress.active() and (data.get("operation") == "infrascan.snapshot" or
                                              str(data.get("triage_operation", "")).startswith("diagnosis.")):
                    data = {**data, "progress": True}
                conn.settimeout(1 if data == {"session_generation": True} else 90 if data.get("progress") and data.get("operation")=="infrascan.snapshot"
                                else 90 if "core_update" in data else 60 if "triage_operation" in data else 16)
                conn.connect(str(path))
                conn.sendall(json.dumps(data).encode() + b"\n")
                with conn.makefile("rb") as stream:
                    while True:
                        response = stream.readline(_RESPONSE + 1)
                        if not response or len(response) > _RESPONSE:
                            break
                        frame = json.loads(response)
                        if not isinstance(frame, dict) or set(frame) != {"progress"}:
                            break
                        if isinstance(frame["progress"], dict):
                            web_progress.emit(**frame["progress"])
            if not response or len(response) > _RESPONSE:
                raise ValueError("invalid core Web response")
            reply = json.loads(response)
            if not isinstance(reply, dict) or set(reply) != {"result"}:
                raise ValueError("core Web read unavailable")
            return reply["result"]
        except (OSError, ValueError, UnicodeError) as error:
            raise OSError("Thelyn Web core read unavailable") from error

    return (lambda: request({"catalog": True})), request


def triage_actions(env):
    """Reuse the existing operator-owned Web/core socket for the manual form."""
    core = actions(env)
    if core is None:
        return None
    _, request = core
    return (lambda: request({"triage_catalog": True}),
            lambda args: request({"triage_operation": args["operation"], "parameters": args["parameters"]}))


def core_update_action(env):
    core=actions(env)
    if core is None:
        return None
    _, request=core
    def submit(channel,version):
        return request({"core_update":{"channel":channel,"version":version}})
    def available():
        try:
            return request({"core_update_available":True}).get("available") is True
        except (OSError,ValueError,TypeError):
            return False
    submit.available=available
    return submit


def _payload(response):
    if getattr(response, "isError", False) or len(response.content) != 1:
        raise ValueError("invalid core result")
    value = json.loads(response.content[0].text)
    if not isinstance(value, dict):
        raise ValueError("invalid core result")
    return value


async def core_result(client, request, triage=None, core_update=None):
    if request == {"core_update_available":True}:
        return {"available":core_update is not None}
    if isinstance(request,dict) and set(request)=={"core_update"}:
        args=request["core_update"]
        if core_update is None or not isinstance(args,dict) or set(args)!={"channel","version"} or not all(isinstance(v,str) for v in args.values()):
            raise ValueError("Core update unavailable")
        return await asyncio.to_thread(core_update,args["channel"],args["version"])
    if request == {"triage_catalog": True}:
        if triage is None:
            raise ValueError("manual diagnosis unavailable")
        return await asyncio.to_thread(triage[0])
    if isinstance(request, dict) and set(request) == {"triage_operation", "parameters"}:
        from .web_triage import MANUAL_PROBES
        allowed = {"diagnosis." + name for name in MANUAL_PROBES} | {"diagnosis.result", "diagnosis.history"}
        operation = request["triage_operation"]
        if triage is None or not isinstance(operation, str) or operation not in allowed or not isinstance(request["parameters"], dict):
            raise ValueError("manual diagnosis unavailable")
        return await asyncio.to_thread(triage[1], {"operation":operation,"parameters":request["parameters"]})
    from .web_ui import _web_routes
    catalog = _payload(await client.call_tool("operation_discover", {}))
    if request == {"catalog": True}:
        return catalog
    if (not isinstance(request, dict) or set(request) != {"operation", "parameters"}
            or not isinstance(request["operation"], str)
            or not isinstance(request["parameters"], dict)):
        raise ValueError("invalid core Web read")
    tool = _web_routes(catalog).get(request["operation"])
    if tool is None:
        raise ValueError("operation is not marked for Web reads")
    from . import web_progress
    callback = web_progress.current_callback()
    if request["operation"] == "infrascan.snapshot" and callback is not None:
        async def report(_progress, _total, message):
            try:
                event = json.loads(message)
                if isinstance(event, dict):
                    callback(event)
            except (TypeError, ValueError):
                pass
        return _payload(await client.call_tool(tool, request, progress_callback=report))
    return _payload(await client.call_tool(tool, request))


@asynccontextmanager
async def web_reads(client, env, *, triage=None, core_update=None):
    path = _path(env)
    if path is None:
        yield
        return
    generation = token_urlsafe(24)

    async def send(writer, result):
        writer.write(json.dumps(result, ensure_ascii=True).encode() + b"\n")
        await writer.drain()

    async def handle(reader, writer):
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if not line or len(line) > _REQUEST:
                    raise ValueError("invalid core Web request")
                request = json.loads(line)
                streaming = isinstance(request, dict) and request.pop("progress", False) is True
                if request == {"session_generation": True} and not streaming:
                    result = {"result": {"generation": generation}}
                elif streaming:
                    from . import web_progress
                    loop = asyncio.get_running_loop()
                    queue = asyncio.Queue()
                    def report(event):
                        loop.call_soon_threadsafe(queue.put_nowait, event)
                    async def execute():
                        with web_progress.observe(report):
                            return await core_result(client, request, triage, core_update)
                    task = asyncio.create_task(execute())
                    # The execution is never repeated because the browser disconnected.
                    try:
                        while not task.done():
                            try:
                                event = await asyncio.wait_for(queue.get(), timeout=.1)
                                await send(writer, {"progress":event})
                            except asyncio.TimeoutError:
                                pass
                        while not queue.empty():
                            await send(writer, {"progress":queue.get_nowait()})
                        result = {"result": await task}
                    except (OSError, BrokenPipeError):
                        await task
                        return
                else:
                    result = {"result": await core_result(client, request, triage, core_update)}
            except Exception:
                result = {"error": "Thelyn Web read unavailable"}
            await send(writer, result)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (BrokenPipeError, OSError):
                pass

    if path.exists() or path.is_symlink():
        previous = path.lstat()
        if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
            raise ValueError("Thelyn Web core socket path is already in use")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            try:
                probe.connect(str(path))
            except OSError as error:
                if error.errno != errno.ECONNREFUSED:
                    raise
            else:
                raise ValueError("Thelyn Web core socket is already running")
        if path.lstat().st_ino != previous.st_ino:
            raise ValueError("Thelyn Web core socket changed")
        path.unlink()
    server = await asyncio.start_unix_server(handle, path=path, limit=_REQUEST)
    inode = path.stat().st_ino
    try:
        # Same operator UID / shared state transport as the existing Agent socket.
        path.chmod(0o600)
        yield
    finally:
        server.close()
        await server.wait_closed()
        try:
            if path.lstat().st_ino == inode:
                path.unlink()
        except FileNotFoundError:
            pass
