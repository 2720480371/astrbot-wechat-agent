from __future__ import annotations

import base64

try:
    from .wechat_config import TARGET
except ImportError:  # pragma: no cover - direct module loading in AstrBot
    from wechat_config import TARGET


def tool(name, description, properties=None, required=()):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties or {},
                            "required": list(required), "additionalProperties": False}}


STRING = {"type": "string"}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 100}
TOOLS = [
    tool("wechat_status", "后台监听和原生数据状态"),
    tool("wechat_read_messages", "读取原生消息ID、发送者、方向和正文，文字不使用截图",
         {"target": STRING, "limit": LIMIT}, ("target",)),
    tool("wechat_contacts", "读取当前账号联系人", {"limit": LIMIT}),
    tool("wechat_sessions", "读取当前账号会话", {"limit": LIMIT}),
    tool("wechat_read_moments", "读取微信本机缓存的朋友圈，可能需要先在微信刷新",
         {"limit": LIMIT}),
    tool("wechat_sns_errors", "读取本机朋友圈失败记录；错误类型只表示客户端记录，不推断服务端根因", {"limit": LIMIT}),
    tool("wechat_security_notices", "以原生文字读取微信团队的官方提醒，包括新设备朋友圈限制；不操作提醒中的链接", {"limit": LIMIT}),
    tool("wechat_read_profile", "读取当前登录账号自己的昵称、微信号等本地资料；此工具不修改头像或昵称"),
    tool("wechat_set_moment_like", "设置朋友圈点赞状态，可重复调用同一目标状态；需原生朋友圈ID及控件树完整行名，结果仅核实界面和本地缓存",
         {"moment_id": STRING, "exact_row_name": STRING, "liked": {"type": "boolean"}},
         ("moment_id", "exact_row_name", "liked")),
    tool("wechat_window_controls", "按当前微信窗口ID读取底层无障碍树，校验进程及窗口位置，无需截图",
         {"window_id": {"type": "integer", "minimum": 1}}, ("window_id",)),
    tool("wechat_open_moments", "通过实时控件打开微信朋友圈"),
    tool("wechat_publish_moment", "发布带图片的朋友圈；图片为微信容器内绝对路径，同request_id禁止重复发布",
         {"request_id": STRING, "image_path": STRING, "caption": STRING}, ("request_id", "image_path", "caption")),
    tool("wechat_send_text", "向目标发送文字；同一request_id禁止重复发送，结果以原生出站消息记录核对",
         {"request_id": {"type": "string", "format": "uuid"}, "target": STRING, "text": STRING},
         ("request_id", "target", "text")),
    tool("wechat_reconcile_send", "只核对已提交发送，不重新输入或发送", {"request_id": STRING}, ("request_id",)),
    tool("wechat_cancel_unsubmitted", "核实目标和草稿后取消尚未按发送键的armed请求；不清空草稿，不能取消submitted_unknown",
         {"request_id": STRING}, ("request_id",)),
    tool("wechat_outbox", "查询发件操作状态，不返回正文"),
    tool("wechat_listener_control", "查看、暂停、恢复和核对后台监听",
         {"action": {"type": "string", "enum": ["status", "pause", "resume", "check"]}}, ("action",)),
    tool("wechat_observe", "获取微信当前窗口结构与控件"),
    tool("wechat_screenshot", "仅在需要理解图片时获取微信截图"),
    tool("wechat_action", "单次微信低层控件操作，结果不明不重复提交",
         {"action": {"type": "string", "enum": ["click", "type", "key", "scroll", "drag"]},
          "arguments": {"type": "object"}}, ("action", "arguments")),
]


async def dispatch(plugin, name: str, arguments: dict):
    native = plugin._native
    control = plugin._control
    if name == "wechat_status":
        return plugin._listener.report()
    queries = {"wechat_read_messages": "messages", "wechat_contacts": "contacts",
               "wechat_sessions": "sessions", "wechat_read_moments": "moments", "wechat_sns_errors": "sns_errors"}
    if name in queries:
        return await native.query(queries[name], **arguments)
    if name == "wechat_security_notices":
        return await native.query("messages", target="weixin", limit=arguments.get("limit", 10))
    if name == "wechat_read_profile":
        current = await native.query("messages", target=TARGET, limit=1)
        profile = await native.query("contacts", target=current["self_username"], limit=1)
        return {"self_username": current["self_username"], "profile": profile["contacts"][0],
                "source": "native-local-contact", "profile_write_implemented": False}
    if name == "wechat_send_text":
        plugin._manual_operation()
        return await control.send_text(**arguments)
    if name == "wechat_publish_moment":
        plugin._manual_operation()
        return await control.publish_moment(**arguments)
    if name == "wechat_set_moment_like":
        plugin._manual_operation()
        return await control.set_moment_like(**arguments)
    if name == "wechat_reconcile_send":
        return await control.reconcile(**arguments)
    if name == "wechat_cancel_unsubmitted":
        return await control.cancel_unsubmitted(**arguments)
    if name == "wechat_outbox":
        return {key: {"request_id": key, "phase": row["phase"], "target": row["target"]}
                for key, row in control.records.items()}
    if name == "wechat_listener_control":
        action = arguments["action"]
        listener = plugin._listener
        if action == "pause":
            listener.set_enabled(False)
        elif action == "resume":
            if control.pending or listener.state.pending:
                raise ValueError("存在未核对发送")
            listener.set_enabled(True)
        elif action == "check":
            await listener.reconcile()
        elif action != "status":
            raise ValueError("未知监听操作")
        return listener.report()
    if name not in {item["name"] for item in TOOLS}:
        raise ValueError("未知工具")
    if name in {"wechat_open_moments", "wechat_action"}:
        plugin._manual_operation()
    async with plugin._operation_lock:
        client = plugin._client()
        if name == "wechat_window_controls":
            from .semantic_desktop import SemanticDesktop
            desktop = await client.desktop()
            candidates = [item for item in desktop.get("windows", []) if item.get("id") == arguments["window_id"]
                          and str(item.get("app_id", "")).lower() == "wechat"]
            if len(candidates) != 1:
                raise ValueError("未唯一匹配当前微信窗口")
            main = await SemanticDesktop(client)._window("微信", desktop=desktop)
            return {"window": candidates[0], **await native.controls(
                window_rect=candidates[0]["rect"], main_window_rect=main["rect"],
            )}
        if name == "wechat_observe":
            return await client.observe()
        if name == "wechat_open_moments":
            from .semantic_desktop import SemanticDesktop
            snapshot = await SemanticDesktop(client, native=native).open_moments()
            return {"window": snapshot.window, "tree": snapshot.tree}
        if name == "wechat_screenshot":
            from mcp.types import CallToolResult, ImageContent
            _, image = await client.screenshot_current_wechat()
            return CallToolResult(content=[ImageContent(type="image", mimeType="image/png",
                                                        data=base64.b64encode(image).decode())])
        if name == "wechat_action":
            if control.pending:
                raise ValueError("存在未核对发送，先核对发件箱")
            return await client.act(**arguments)
    raise ValueError("未实现工具")
