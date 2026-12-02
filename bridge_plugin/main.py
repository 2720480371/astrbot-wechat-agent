from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import sys
from typing import Any

from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from mcp.types import CallToolResult, ImageContent

if __package__:
    from .pelorus_client import PelorusClient, validate_action
    from .listener_runtime import DesktopListener
    from .runtime_bridge import get_runtime_bridge, parse_adapter_mode
else:
    from pelorus_client import PelorusClient, validate_action
    from listener_runtime import DesktopListener
    from runtime_bridge import get_runtime_bridge, parse_adapter_mode


def _is_partial_astrbot_stub() -> bool:
    astrbot_mod = sys.modules.get("astrbot")
    return (
        astrbot_mod is not None
        and getattr(astrbot_mod, "__file__", None) is None
        and "astrbot.api.platform" not in sys.modules
    )


if not _is_partial_astrbot_stub() and os.getenv("WECHAT_ADAPTER_MODE", "platform").strip().lower() != "legacy":
    if __package__:
        from . import wechat_platform_adapter as _wechat_platform_adapter  # noqa: F401
    else:
        import wechat_platform_adapter as _wechat_platform_adapter  # noqa: F401


WEBCHAT_PLATFORM = "webchat"


def _admin_only() -> bool:
    value = os.getenv("ADMIN_ONLY", "true").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError("ADMIN_ONLY 必须是 true 或 false")


class Main(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self._bridge = get_runtime_bridge()
        self._operation_lock = self._bridge.operation_lock
        self._listener: DesktopListener | None = None
        self._mcp_server = None
        self._native = None
        self._control = None

    async def initialize(self) -> None:
        mode = parse_adapter_mode()
        self._bridge.adapter_mode = mode
        data = Path(os.getenv("WECHAT_LISTENER_DIR", "/AstrBot/data/plugin_data/wechat_desktop"))
        native_socket_raw = os.getenv("WECHAT_NATIVE_SOCKET", "").strip()
        native_socket = Path(native_socket_raw) if native_socket_raw else None
        self._bridge.attach_plugin(
            self,
            data_dir=data,
            native_socket=native_socket,
            adapter_mode=mode,
        )
        if self._native is not None:
            if __package__:
                from .native_listener import NativeListener
            else:
                from native_listener import NativeListener
            self._listener = NativeListener(self, data, Path("/AstrBot/data/dahao-send-verification.json"))
        else:
            self._listener = DesktopListener(self, data, Path("/AstrBot/data/dahao-send-verification.json"))
        if os.getenv("WECHAT_MCP_TOKEN_FILE"):
            if __package__:
                from .agent_mcp_server import AgentMcpServer
                from .agent_tools import TOOLS, dispatch
            else:
                from agent_mcp_server import AgentMcpServer
                from agent_tools import TOOLS, dispatch
            if self._native is None:
                raise RuntimeError("AgentMCP 需要原生数据服务")
            async def dispatcher(name, arguments):
                return await dispatch(self, name, arguments)
            self._mcp_server = AgentMcpServer(
                bind=(os.getenv("WECHAT_MCP_BIND", "127.0.0.1"), 6190),
                secret_file=Path(os.environ["WECHAT_MCP_TOKEN_FILE"]),
                dispatcher=dispatcher, tools=TOOLS,
                allow_container_bind=True,
            )
            await self._mcp_server.start()
        if mode == "platform":
            if not _is_partial_astrbot_stub():
                if __package__:
                    from . import wechat_platform_adapter as _adapter  # noqa: F401
                else:
                    import wechat_platform_adapter as _adapter  # noqa: F401
            self._listener.update_status(
                "platform_mode",
                "WECHAT_ADAPTER_MODE=platform，已由 WeChatDesktopAdapter 接管",
            )
        else:
            await self._listener.start()

    async def terminate(self) -> None:
        if self._listener:
            await self._listener.stop()
        if self._mcp_server:
            await self._mcp_server.stop()
        await self._bridge.shutdown()

    def _manual_operation(self) -> None:
        self._bridge.mark_manual()

    async def _control_listener(self, event: AstrMessageEvent, action: str) -> str:
        self._authorize(event)
        if not self._listener:
            raise RuntimeError("后台监听尚未初始化")
        aliases = {"状态": "status", "暂停": "pause", "停止": "pause", "恢复": "resume", "开启": "resume", "核对": "check"}
        action = aliases.get(action.strip(), action.strip().lower())
        if action == "pause":
            self._listener.set_enabled(False)
        elif action == "resume":
            if self._listener.state.pending or (self._control and self._control.pending):
                raise RuntimeError("存在待核对发送，请先使用“微信监听 核对”，禁止重复发送")
            self._listener.set_enabled(True)
        elif action == "check":
            await self._listener.reconcile()
        elif action != "status":
            raise ValueError("只支持状态、暂停、恢复、核对")
        report = dict(self._listener.report())
        report["adapter_mode"] = self._bridge.adapter_mode
        return json.dumps(report, ensure_ascii=False)

    @filter.command("微信监听")
    async def listener_command(self, event: AstrMessageEvent, action: str = "状态"):
        result = await self._control_listener(event, action)
        yield event.plain_result(result)

    @filter.command("微信白名单")
    async def whitelist_command(self, event: AstrMessageEvent, action: str = "状态", target: str = ""):
        self._authorize(event)
        normalized = action.strip()
        lowered = normalized.lower()
        store = self._bridge.whitelist
        if normalized in {"状态", ""} or lowered == "status":
            pass
        elif normalized in {"添加私聊"} or lowered == "add_private":
            store.add_private(target)
        elif normalized in {"移除私聊", "删除私聊"} or lowered == "remove_private":
            store.remove_private(target)
        elif normalized in {"添加群聊"} or lowered == "add_group":
            store.add_group(target)
        elif normalized in {"移除群聊", "删除群聊"} or lowered == "remove_group":
            store.remove_group(target)
        elif normalized in {"添加管理员"} or lowered == "add_admin":
            store.add_admin(target)
        elif normalized in {"移除管理员", "删除管理员"} or lowered == "remove_admin":
            store.remove_admin(target)
        elif normalized in {"开启群回复"} or lowered == "enable_group":
            store.set_group_reply_enabled(True)
        elif normalized in {"关闭群回复"} or lowered == "disable_group":
            store.set_group_reply_enabled(False)
        else:
            raise ValueError("只支持 状态、添加私聊、移除私聊、添加群聊、移除群聊、添加管理员、移除管理员、开启群回复、关闭群回复")
        yield event.plain_result(json.dumps(store.summary(), ensure_ascii=False))

    @filter.llm_tool(name="wechat_listener_control")
    async def wechat_listener_control(self, event: AstrMessageEvent, action: str = "status") -> str:
        """查看、暂停、恢复 WECHAT_TARGET 后台监听，或核对上次未确认发送。暂停/恢复立即持久化，无需重启。

        Args:
            action(string): status 查看状态；pause 暂停；resume 恢复；check 只核对未确认发送、不重发。
        """
        return await self._control_listener(event, action)

    @staticmethod
    def _authorize(event: AstrMessageEvent) -> None:
        # AstrMessageEvent.get_platform_name() is the platform adapter name.
        if event.get_platform_name() != WEBCHAT_PLATFORM:
            raise PermissionError("微信桌面工具仅允许来自 webchat 平台的调用")
        if _admin_only() and not event.is_admin():
            raise PermissionError("微信桌面工具默认仅允许 webchat 管理员调用")

    @staticmethod
    def _required_env(name: str) -> str:
        value = os.getenv(name, "").strip()
        if not value:
            raise RuntimeError(f"缺少环境变量 {name}")
        return value

    def _client(self) -> PelorusClient:
        return PelorusClient(
            self._required_env("WECHAT_API_URL"),
            Path(self._required_env("WECHAT_CREDENTIALS_FILE")),
        )

    @filter.llm_tool(name="wechat_observe")
    async def wechat_observe(self, event: AstrMessageEvent) -> str:
        """观察微信桌面和当前微信窗口。先调用本工具看清窗口、控件与焦点状态，再决定后续操作。"""
        self._authorize(event)
        async with self._operation_lock:
            self._authorize(event)
            return await self._client().observe()

    @filter.llm_tool(name="wechat_agent")
    async def wechat_agent(self, event: AstrMessageEvent, tool: str, arguments: dict) -> str:
        """调用微信 AgentMCP 的结构化能力。文字读取和收发不需要截图。

        Args:
            tool(string): wechat_status、wechat_read_messages、wechat_contacts、wechat_sessions、wechat_read_moments、wechat_send_text、wechat_reconcile_send、wechat_outbox；先用 list 查询当前所有工具与参数。
            arguments(object): 按工具schema传入参数。发送需request_id(UUID)、target(唯一名称或wxid)、text；相同request_id重放只返回原结果。读取消息需target、可选limit。
        """
        self._authorize(event)
        if self._native is None:
            raise RuntimeError("原生数据服务尚未配置")
        from .agent_tools import TOOLS, dispatch
        if tool == "list":
            return json.dumps(TOOLS, ensure_ascii=False)
        if tool == "wechat_screenshot":
            raise ValueError("图片请使用 wechat_screenshot 工具")
        from jsonschema import validate
        schema = next((item["inputSchema"] for item in TOOLS if item["name"] == tool), None)
        if schema is None:
            raise ValueError("未知工具")
        validate(arguments, schema)
        result = await dispatch(self, tool, arguments)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    @filter.llm_tool(name="wechat_screenshot")
    async def wechat_screenshot(
        self,
        event: AstrMessageEvent,
    ) -> CallToolResult:
        """截取微信所在的完整桌面，图片坐标就是 click.at 的屏幕坐标。同时将截图发送到当前 webchat 并作为原生图像返回模型。"""
        self._authorize(event)
        async with self._operation_lock:
            self._authorize(event)
            window_id, image = await self._client().screenshot_current_wechat()
            image_base64 = base64.b64encode(image).decode("ascii")
            await event.send(MessageChain().base64_image(image_base64))
            return CallToolResult(
                content=[
                    ImageContent(
                        type="image",
                        data=image_base64,
                        mimeType="image/png",
                    )
                ]
            )

    @filter.llm_tool(name="wechat_action")
    async def wechat_action(
        self,
        event: AstrMessageEvent,
        action: str,
        arguments: dict,
    ) -> str:
        """执行微信桌面的单个低层交互。

        Args:
            action(string): 只能是 click、type、key、scroll、drag；不允许 shell、launch、window、look 或 URL。
            arguments(object): click 用 {"ref":"e41"} 或 {"at":[x,y]}；type 用 {"text":"内容","ref":"e41","replace":false,"enter":false}，无 ref 时输入到当前焦点；key 用 {"keys":"Escape"} 或 {"keys":"ctrl+f"}；scroll 用 {"direction":"down","at":[x,y],"amount":3}；drag 用 {"from":[x,y],"to":[x,y]}。动作前必须先观察，结果不明时先观察、不要重复写动作。
        """
        self._authorize(event)
        self._manual_operation()
        async with self._operation_lock:
            self._authorize(event)
            if self._control and self._control.pending:
                raise RuntimeError("存在未核对发送，请先核对发件箱")
            checked = validate_action(action, arguments)
            result = await self._client().act(
                action,
                checked,
            )
            text = str(result.get("text") or "动作已完成。")
            return (
                f"动作 `{action}` 已提交。\n{text}\n"
                "请先调用 wechat_observe 核对界面；不要因结果不明而自动重试。"
            )
