from __future__ import annotations

import asyncio
import hmac
import inspect
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from aiohttp import web
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent, Tool


MCP_PORT = 6190
MCP_PATH = "/mcp"
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")

ToolDispatcher = Callable[[str, dict[str, Any]], Awaitable[Any]]
Bind = str | tuple[str, int]


def _normalize_bind(bind: Bind, allow_container_bind: bool = False) -> tuple[str, int]:
    if isinstance(bind, str):
        host, separator, port_text = bind.rpartition(":")
        if not separator or not port_text.isdigit():
            raise ValueError("bind 必须是 host:6190")
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        port = int(port_text)
    else:
        if len(bind) != 2:
            raise ValueError("bind 必须是 (host, 6190)")
        host, port = bind

    host = host.strip().lower()
    if host not in LOOPBACK_HOSTS and not (allow_container_bind and host == "0.0.0.0"):
        raise ValueError("MCP 仅允许 localhost、127.0.0.1、::1 或显式容器监听地址")
    if isinstance(port, bool) or not isinstance(port, int) or port != MCP_PORT:
        raise ValueError("MCP 只允许使用端口 6190")
    return host, port


def _host_header(host: str) -> str:
    return f"[{host}]:{MCP_PORT}" if ":" in host else f"{host}:{MCP_PORT}"


def _origin(host: str) -> str:
    return f"http://{_host_header(host)}"


def _load_tools(tools: Sequence[Tool | Mapping[str, Any]]) -> list[Tool]:
    if isinstance(tools, (str, bytes)) or not isinstance(tools, Sequence):
        raise TypeError("tools 必须是工具描述列表")

    normalized: list[Tool] = []
    names: set[str] = set()
    for item in tools:
        tool = item if isinstance(item, Tool) else Tool.model_validate(dict(item))
        if tool.name in names:
            raise ValueError(f"工具名重复: {tool.name}")
        names.add(tool.name)
        normalized.append(tool)
    return normalized


class AgentMcpServer:
    """Run the agent's MCP endpoint in the plugin's existing asyncio process.

    ``dispatcher`` owns all business locking and returns a ``CallToolResult``,
    an MCP content sequence, a JSON-compatible mapping, or a string.
    """

    def __init__(
        self,
        bind: Bind,
        secret_file: str | Path,
        dispatcher: ToolDispatcher,
        tools: Sequence[Tool | Mapping[str, Any]],
        *,
        allow_container_bind: bool = False,
    ) -> None:
        self._host, self._port = _normalize_bind(bind, allow_container_bind)
        self._secret_file = Path(secret_file)
        if not callable(dispatcher):
            raise TypeError("dispatcher 必须可调用")
        call = getattr(dispatcher, "__call__", None)
        if not inspect.iscoroutinefunction(dispatcher) and not inspect.iscoroutinefunction(call):
            raise TypeError("dispatcher 必须是 async callable")
        self._dispatcher = dispatcher
        self._tools = _load_tools(tools)

        self._allowed_hosts = [_host_header(host) for host in LOOPBACK_HOSTS]
        self._allowed_origins = [_origin(host) for host in LOOPBACK_HOSTS]
        self._token = b""
        self._server = self._build_server()
        self._manager: StreamableHTTPSessionManager | None = None
        self._manager_task: asyncio.Task[None] | None = None
        self._manager_stop: asyncio.Event | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._running = False

    @property
    def url(self) -> str:
        return f"{_origin(self._host)}{MCP_PATH}"

    @property
    def running(self) -> bool:
        return self._running

    def _build_server(self) -> Server:
        server = Server("astrbot-wechat-agent", version="1.0.0")

        @server.list_tools()
        async def list_tools() -> list[Tool]:
            return list(self._tools)

        @server.call_tool()
        async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
            result = self._dispatcher(name, arguments)
            if not inspect.isawaitable(result):
                raise TypeError("dispatcher 必须返回可等待对象")
            value = await result
            if isinstance(value, str):
                return [TextContent(type="text", text=value)]
            return value

        return server

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._running:
                return
            self._token = self._read_token()
            manager = StreamableHTTPSessionManager(
                self._server,
                security_settings=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=list(self._allowed_hosts),
                    allowed_origins=list(self._allowed_origins),
                ),
            )
            manager_started = asyncio.Event()
            manager_stop = asyncio.Event()

            async def run_manager() -> None:
                async with manager.run():
                    manager_started.set()
                    await manager_stop.wait()

            manager_task = asyncio.create_task(
                run_manager(),
                name="wechat-agent-mcp-session-manager",
            )
            await manager_started.wait()
            if manager_task.done():
                await manager_task

            app = web.Application()
            app.router.add_route("*", MCP_PATH, self._handle_http)
            runner = web.AppRunner(app, access_log=None)
            try:
                await runner.setup()
                site = web.TCPSite(runner, self._host, self._port)
                await site.start()
            except BaseException:
                manager_stop.set()
                await manager_task
                await runner.cleanup()
                raise

            self._manager = manager
            self._manager_task = manager_task
            self._manager_stop = manager_stop
            self._runner = runner
            self._site = site
            self._running = True

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            if not self._running:
                return
            self._running = False
            site, runner = self._site, self._runner
            manager_task, manager_stop = self._manager_task, self._manager_stop
            self._site = None
            self._runner = None
            self._manager = None
            self._manager_task = None
            self._manager_stop = None
            try:
                if site is not None:
                    await site.stop()
                if manager_stop is not None:
                    manager_stop.set()
                if manager_task is not None:
                    await manager_task
            finally:
                if runner is not None:
                    await runner.cleanup()

    def _read_token(self) -> bytes:
        try:
            token = self._secret_file.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise RuntimeError("无法读取 MCP secret 文件") from error
        if not token:
            raise RuntimeError("MCP secret 文件为空")
        return token.encode("utf-8")

    def _authorized(self, request: web.Request) -> bool:
        authorization = request.headers.get("Authorization")
        if authorization is None:
            return False
        scheme, separator, credential = authorization.partition(" ")
        if not separator or scheme.lower() != "bearer" or not credential:
            return False
        if any(character.isspace() for character in credential):
            return False
        return hmac.compare_digest(credential.encode("utf-8"), self._token)

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        host = request.headers.get("Host", "").lower()
        if host not in self._allowed_hosts:
            raise web.HTTPMisdirectedRequest(text="Invalid Host header")

        origin = request.headers.get("Origin")
        if origin is not None and origin.lower() not in self._allowed_origins:
            raise web.HTTPForbidden(text="Invalid Origin header")

        if not self._authorized(request):
            return web.Response(
                status=401,
                text="Unauthorized",
                headers={
                    "WWW-Authenticate": 'Bearer realm="mcp"',
                    "Cache-Control": "no-store",
                },
            )

        manager = self._manager
        if manager is None:
            raise web.HTTPServiceUnavailable(text="MCP server is not running")
        return await self._asgi_request(request, manager)

    async def _asgi_request(
        self,
        request: web.Request,
        manager: StreamableHTTPSessionManager,
    ) -> web.StreamResponse:
        body = await request.read()
        body_sent = False

        async def receive() -> dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }
            while request.transport is not None and not request.transport.is_closing():
                await asyncio.sleep(0.05)
            return {"type": "http.disconnect"}

        response: web.StreamResponse | None = None
        response_complete = False

        async def send(message: dict[str, Any]) -> None:
            nonlocal response, response_complete
            message_type = message["type"]
            if message_type == "http.response.start":
                if response is not None:
                    raise RuntimeError("ASGI response started twice")
                headers = [
                    (key.decode("latin-1"), value.decode("latin-1"))
                    for key, value in message.get("headers", [])
                ]
                response = web.StreamResponse(
                    status=message["status"],
                    headers=headers,
                )
                await response.prepare(request)
                return
            if message_type == "http.response.body":
                if response is None or response_complete:
                    raise RuntimeError("ASGI response body received in invalid state")
                chunk = message.get("body", b"")
                if chunk:
                    await response.write(chunk)
                if not message.get("more_body", False):
                    await response.write_eof()
                    response_complete = True
                return
            raise RuntimeError(f"不支持的 ASGI 消息: {message_type}")

        peer = request.transport.get_extra_info("peername") if request.transport else None
        sockname = request.transport.get_extra_info("sockname") if request.transport else None
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": f"{request.version.major}.{request.version.minor}",
            "method": request.method,
            "scheme": request.scheme,
            "path": request.path,
            "raw_path": request.rel_url.raw_path.encode("utf-8"),
            "query_string": request.query_string.encode("ascii"),
            "root_path": "",
            "headers": [
                (key.lower().encode("latin-1"), value.encode("latin-1"))
                for key, value in request.headers.items()
            ],
            "client": peer[:2] if peer else None,
            "server": sockname[:2] if sockname else (self._host, self._port),
            "state": {},
        }
        await manager.handle_request(scope, receive, send)
        if response is None or not response_complete:
            raise RuntimeError("MCP ASGI 应用未完成响应")
        return response
