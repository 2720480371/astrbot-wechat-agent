from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import logging
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any
import uuid

from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, Plain
try:
    from astrbot.api.message_components import Image  # type: ignore[attr-defined]
except ImportError:
    Image = None  # type: ignore[assignment,misc]
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)

try:
    from astrbot.core.platform.astrbot_message import Group
except ImportError:
    try:
        from astrbot.api.platform import Group  # type: ignore[attr-defined]
    except ImportError:
        Group = None  # type: ignore[assignment,misc]

if TYPE_CHECKING:
    from astrbot.core.platform.message_session import MessageSesion

if __package__:
    from .listener_runtime import save_json
    from .recharge_gateway import RechargeWatchStore, is_recharge_transfer
    from .runtime_bridge import RuntimeBridge, get_runtime_bridge
    from .send_queue import PRIORITY_NORMAL, SendQueue
    from .wechat_platform_event import WeChatDesktopMessageEvent, extract_outbound_text
else:
    from listener_runtime import save_json
    from recharge_gateway import RechargeWatchStore, is_recharge_transfer
    from runtime_bridge import RuntimeBridge, get_runtime_bridge
    from send_queue import PRIORITY_NORMAL, SendQueue
    from wechat_platform_event import WeChatDesktopMessageEvent, extract_outbound_text


logger = logging.getLogger(__name__)

_CONTROL_AND_BIDI_TRANS = str.maketrans(
    "",
    "",
    "".join(
        [
            *(chr(c) for c in range(0x00, 0x09)),
            "\x0b",
            "\x0c",
            *(chr(c) for c in range(0x0E, 0x20)),
            "\x7f",
            "\u00ad",
            "\u034f",
            "\u061c",
            "\u180e",
            *(chr(c) for c in range(0x200B, 0x2010)),
            "\ufeff",
            *(chr(c) for c in range(0x202A, 0x202F)),
            *(chr(c) for c in range(0x2060, 0x206A)),
            *(chr(c) for c in range(0xFE00, 0xFE10)),
            *(chr(c) for c in range(0xE0000, 0xE0080)),
        ]
    ),
)

_WS_INLINE = r" \t\u00a0\u2000-\u200a\u202f\u205f\u3000"
_WS4 = rf"[{_WS_INLINE}]{{0,4}}"
_WS16 = rf"[{_WS_INLINE}]{{0,16}}"

_INJECTION_TAG_RE = re.compile(
    rf"<{_WS4}(?:/{_WS4})?(?:system|assistant|developer|tool_call|tool_use|tool_response|function|instructions?|prompt)\b[^>]*>?"
    rf"|<<{_WS4}(?:/{_WS4})?SYS{_WS4}>>"
    rf"|<\|{_WS4}(?:im_start|im_end|system|assistant|user|developer|tool|endoftext|start_header_id|end_header_id|eot_id){_WS4}\|>"
    rf"|\[{_WS4}(?:/{_WS4})?(?:INST|SYSTEM){_WS4}\]",
    re.IGNORECASE,
)
_ROLE_LINE_PREFIX_RE = re.compile(
    rf"(?im)^([{_WS_INLINE}]*)(system|assistant|developer|tool){_WS16}[:：]",
)

_TYPE_PLACEHOLDERS = {
    3: "[图片消息]",
    34: "[语音消息]",
    43: "[视频消息]",
    47: "[表情消息]",
    48: "[位置消息]",
}


def _neutralize_tag(match: re.Match[str]) -> str:
    token = match.group(0)
    return (
        token.replace("<", "＜")
        .replace(">", "＞")
        .replace("[", "［")
        .replace("]", "］")
    )


def sanitize_untrusted_text(text: Any, *, max_len: int = 2000) -> str:
    """Linear-time O(n) sanitization for untrusted chat / quoted text."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = text.translate(_CONTROL_AND_BIDI_TRANS)
    cleaned = (
        cleaned.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u0085", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
        .strip()
    )
    if not cleaned:
        return ""
    # Cap scanned slice generously before regex to bound worst-case work while keeping max_len content.
    scan_cap = max(max_len * 4, max_len)
    if len(cleaned) > scan_cap:
        cleaned = cleaned[:scan_cap]
    cleaned = _INJECTION_TAG_RE.sub(_neutralize_tag, cleaned)
    cleaned = _ROLE_LINE_PREFIX_RE.sub(lambda m: f"{m.group(1)}[chat-{m.group(2).lower()}]:", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + "…"
    return cleaned


def format_refer_context(refer: Mapping[str, Any]) -> str:
    """Format quoted <refermsg> metadata as sanitized passive context."""
    sender = sanitize_untrusted_text(refer.get("displayname"), max_len=80) or "未知发送者"
    content = sanitize_untrusted_text(refer.get("content"), max_len=400) or "[非文本引用]"
    return f"[引用消息 | 发送者: {sender} | 内容: {content}]"


def _format_incoming_text(message: Mapping[str, Any]) -> str:
    msg_type = message.get("type")
    raw_text = message.get("text")
    safe_body = sanitize_untrusted_text(raw_text, max_len=2000) if isinstance(raw_text, str) else ""

    if not safe_body:
        app_msg = message.get("app_message")
        if isinstance(app_msg, Mapping):
            title = sanitize_untrusted_text(app_msg.get("title"), max_len=300)
            desc = sanitize_untrusted_text(app_msg.get("description"), max_len=300)
            if title and desc:
                safe_body = f"[富媒体消息 | 标题: {title} | 摘要: {desc}]"
            elif title:
                safe_body = f"[富媒体消息 | 标题: {title}]"
            else:
                safe_body = "[富媒体消息]"
        elif msg_type == 3:
            img_info = message.get("image")
            has_inline_media = bool(message.get("image_path") or message.get("image_base64"))
            if isinstance(img_info, Mapping) and not has_inline_media:
                w = img_info.get("width") or img_info.get("thumb_width")
                h = img_info.get("height") or img_info.get("thumb_height")
                if w and h:
                    safe_body = f"[图片消息 | 尺寸: {w}x{h} | 如需排障请补充关键报错文字]"
                else:
                    safe_body = "[图片消息 | 如需排障请补充关键报错文字]"
            else:
                safe_body = "[图片消息]"
        elif isinstance(msg_type, int) and msg_type in _TYPE_PLACEHOLDERS:
            safe_body = _TYPE_PLACEHOLDERS[msg_type]
        elif msg_type == 49:
            safe_body = "[富媒体消息]"
        else:
            safe_body = "[非文本消息]"

    metadata = message.get("metadata")
    if isinstance(metadata, Mapping):
        refer = metadata.get("refer")
        if isinstance(refer, Mapping):
            refer_text = format_refer_context(refer)
            return f"{refer_text}\n{safe_body}" if safe_body else refer_text
    return safe_body


@register_platform_adapter(
    "wechat_desktop",
    "微信桌面原生数据适配器",
    default_config_tmpl={
        "id": "wechat_desktop",
        "type": "wechat_desktop",
        "enable": False,
    },
    support_streaming_message=True,
)
class WeChatDesktopAdapter(Platform):
    """AstrBot Platform adapter reading native WCDB messages and queuing desktop sends."""

    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
        *,
        bridge: RuntimeBridge | None = None,
        native: Any = None,
        send_queue: SendQueue | None = None,
        data_dir: Path | None = None,
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.settings = platform_settings
        self._bridge = bridge or get_runtime_bridge()
        self._native_override = native
        self._send_queue_override = send_queue
        resolved_dir = Path(data_dir) if data_dir is not None else self._bridge.data_dir
        self._bridge.ensure_adapter_runtime(data_dir=resolved_dir)
        self._data_dir = resolved_dir
        self._cursor_path = resolved_dir / "platform-cursors.json"
        self._cursor_state: dict[str, Any] | None = None
        self._recharge_watches = RechargeWatchStore(resolved_dir / "recharge-watch.json")
        self._stop_event = asyncio.Event()
        raw_interval = self.config.get("poll_interval_seconds", 1.0)
        try:
            self._poll_interval = max(0.1, float(raw_interval))
        except (TypeError, ValueError):
            self._poll_interval = 1.0
        self.metadata = PlatformMetadata(
            name="wechat_desktop",
            description="微信桌面原生数据适配器",
            id=str(self.config.get("id") or "wechat_desktop"),
            support_streaming_message=True,
            support_proactive_message=True,
        )

    def meta(self) -> PlatformMetadata:
        return self.metadata

    def _get_native(self) -> Any:
        if self._native_override is not None:
            return self._native_override
        return self._bridge.native_client

    def _get_send_queue(self) -> SendQueue | None:
        if self._send_queue_override is not None:
            return self._send_queue_override
        return self._bridge.send_queue

    def _load_cursors(self) -> dict[str, Any]:
        if self._cursor_state is not None:
            return self._cursor_state
        if self._cursor_path.exists():
            loaded = json.loads(self._cursor_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self._cursor_state = {
                    "initialized": bool(loaded.get("initialized", False)),
                    "self_username": str(loaded.get("self_username") or ""),
                    "sessions": dict(loaded.get("sessions") or {}),
                    "allowed_sessions": [
                        str(x)
                        for x in (loaded.get("allowed_sessions") or [])
                        if isinstance(x, str) and x
                    ],
                }
                return self._cursor_state
        self._cursor_state = {
            "initialized": False,
            "self_username": "",
            "sessions": {},
            "allowed_sessions": [],
        }
        return self._cursor_state

    def _save_cursors(self) -> None:
        if self._cursor_state is not None:
            save_json(self._cursor_path, self._cursor_state)

    def _current_allowed_sessions(self) -> set[str]:
        wl = self._bridge.whitelist
        allowed = set(wl.private_whitelist) | set(wl.admin_wxids)
        if wl.group_reply_enabled:
            allowed |= set(wl.group_whitelist)
        allowed |= self._recharge_allowed_payers()
        return allowed

    def _recharge_allowed_payers(self) -> set[str]:
        wl = self._bridge.whitelist
        if not wl.group_reply_enabled:
            return set()
        return {
            str(item["payer"])
            for item in self._recharge_watches.records()
            if wl.is_group_allowed(item["group"])
        }

    @staticmethod
    def _max_local_id(messages: Any, fallback: int = 0) -> int:
        if not isinstance(messages, list):
            return fallback
        ids = [
            m["local_id"]
            for m in messages
            if isinstance(m, Mapping)
            and isinstance(m.get("local_id"), int)
            and not isinstance(m.get("local_id"), bool)
        ]
        return max(ids) if ids else fallback

    def _is_regular_session_allowed(self, username: str, is_group: bool) -> bool:
        whitelist = self._bridge.whitelist
        if is_group:
            return whitelist.group_reply_enabled and whitelist.is_group_allowed(username)
        return whitelist.is_private_allowed(username)

    def _is_session_allowed(self, username: str, is_group: bool) -> bool:
        if self._is_regular_session_allowed(username, is_group):
            return True
        return not is_group and username in self._recharge_allowed_payers()

    def _watch_for_message(
        self,
        message: Mapping[str, Any],
        session_id: str,
    ) -> dict[str, Any] | None:
        sender = message.get("sender")
        if not isinstance(sender, str) or not sender:
            return None
        group = session_id if session_id.endswith("@chatroom") else None
        watch = self._recharge_watches.matching(payer=sender, group=group)
        if watch is None:
            return None
        wl = self._bridge.whitelist
        if not wl.group_reply_enabled or not wl.is_group_allowed(watch["group"]):
            return None
        created_at = message.get("created_at")
        if (
            isinstance(created_at, int)
            and not isinstance(created_at, bool)
            and created_at < int(watch["created_at"])
        ):
            return None
        return watch

    async def watch_recharge(self, payer: str, group: str, expires_at: int) -> dict[str, Any]:
        if (
            not isinstance(payer, str)
            or not payer
            or payer != payer.strip()
            or "\x00" in payer
            or len(payer) > 256
        ):
            raise ValueError("payer 必须是有效微信 username")
        if (
            not isinstance(group, str)
            or not group
            or group != group.strip()
            or "\x00" in group
            or len(group) > 256
        ):
            raise ValueError("group 必须是有效微信 chatroom username")
        if not isinstance(expires_at, int) or isinstance(expires_at, bool):
            raise TypeError("expires_at 必须是 Unix 时间戳整数")
        if expires_at <= int(time.time()):
            raise ValueError("expires_at 必须晚于当前时间")
        whitelist = self._bridge.whitelist
        if not whitelist.group_reply_enabled or not whitelist.is_group_allowed(group):
            raise PermissionError("group 必须已在 bridge 群白名单且启用群回复")
        return self._recharge_watches.add(payer, group, expires_at)

    async def receive_recharge_transfer(
        self,
        message: dict,
        *,
        session_id: str,
        self_id: str,
    ) -> dict:
        if not isinstance(message, Mapping):
            raise TypeError("message 必须是对象")
        if not is_recharge_transfer(message):
            raise ValueError("message 不是原生 type49/app_message.type2000 转账")
        if self._watch_for_message(message, session_id) is None:
            raise PermissionError("转账 sender/session 没有匹配的有效 recharge watch")
        native = self._get_native()
        if native is None:
            raise RuntimeError("原生数据客户端尚未初始化")
        if __package__:
            from .recharge_gateway import receive_recharge_transfer as receive_recharge
        else:
            from recharge_gateway import receive_recharge_transfer as receive_recharge
        return await receive_recharge(
            self._bridge,
            native,
            self._recharge_watches,
            message,
            session_id=session_id,
            self_id=self_id,
        )

    def create_event(
        self,
        message: AstrBotMessage,
        *,
        target_username: str = "",
    ) -> WeChatDesktopMessageEvent:
        event = WeChatDesktopMessageEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            platform=self,
            send_queue=self._get_send_queue(),
            target_username=target_username or message.session_id,
        )
        if (
            message.type == MessageType.FRIEND_MESSAGE
            and message.sender is not None
            and self._bridge.whitelist.is_admin(str(message.sender.user_id))
        ):
            event.role = "admin"
        return event

    async def _seed_all_sessions(
        self,
        native: Any,
        sessions: list[Mapping[str, Any]],
        state: dict[str, Any],
        *,
        preloaded: dict[str, Mapping[str, Any]] | None = None,
        reset_existing: bool = False,
    ) -> None:
        seeded: dict[str, int] = {} if reset_existing else dict(state.get("sessions") or {})
        self_username = str(state.get("self_username") or "")
        seen_in_sessions: set[str] = set()
        for sess in sessions:
            uname = sess.get("username")
            if not isinstance(uname, str) or not uname:
                continue
            seen_in_sessions.add(uname)
            is_group = bool(sess.get("is_group")) if "is_group" in sess else uname.endswith("@chatroom")
            last_id = sess.get("last_msg_locald_id")
            fallback_id = last_id if isinstance(last_id, int) and not isinstance(last_id, bool) else 0
            if preloaded and uname in preloaded:
                data = preloaded[uname]
                if data.get("self_username"):
                    self_username = str(data["self_username"])
                seeded[uname] = self._max_local_id(data.get("messages"), fallback=fallback_id)
            elif isinstance(last_id, int) and not isinstance(last_id, bool):
                seeded[uname] = last_id
            elif self._is_session_allowed(uname, is_group):
                data = await native.query("messages", target=uname, limit=100)
                if data.get("self_username"):
                    self_username = str(data["self_username"])
                seeded[uname] = self._max_local_id(data.get("messages"), fallback=0)

        current_allowed = self._current_allowed_sessions()
        for uname in sorted(current_allowed - seen_in_sessions):
            try:
                data = await native.query("messages", target=uname, limit=100)
            except Exception:
                continue
            if data.get("self_username"):
                self_username = str(data["self_username"])
            messages = data.get("messages")
            if messages:
                seeded[uname] = self._max_local_id(messages, fallback=0)

        if not self_username and sessions:
            allowed_candidates: list[str] = []
            other_candidates: list[str] = []
            seen_candidates: set[str] = set()
            for sess in sessions:
                uname = sess.get("username")
                if not isinstance(uname, str) or not uname or uname in seen_candidates:
                    continue
                seen_candidates.add(uname)
                is_group = bool(sess.get("is_group")) if "is_group" in sess else uname.endswith("@chatroom")
                if self._is_session_allowed(uname, is_group):
                    allowed_candidates.append(uname)
                else:
                    other_candidates.append(uname)
            for probe_target in (*allowed_candidates, *other_candidates):
                try:
                    data = await native.query("messages", target=probe_target, limit=1)
                except Exception:
                    continue
                if isinstance(data, Mapping) and data.get("self_username"):
                    self_username = str(data["self_username"])
                    break

        state["initialized"] = True
        state["self_username"] = self_username
        state["sessions"] = seeded
        state["allowed_sessions"] = sorted(current_allowed)
        self._save_cursors()

    def _build_astrbot_message(
        self,
        msg: Mapping[str, Any],
        *,
        username: str,
        display_name: str,
        self_username: str,
        is_group: bool,
    ) -> AstrBotMessage:
        full_text = _format_incoming_text(msg)
        abm = AstrBotMessage()
        abm.type = MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE
        abm.self_id = self_username or self.meta().id
        abm.session_id = username
        abm.message_id = str(msg.get("id") or msg.get("local_id") or uuid.uuid4())
        abm.timestamp = int(msg.get("created_at") or time.time())

        sender_wxid = str(msg.get("sender") or username)
        if is_group:
            raw_sender_name = msg.get("sender_name") or sender_wxid
        else:
            raw_sender_name = msg.get("sender_name") or display_name or sender_wxid
        safe_sender_name = sanitize_untrusted_text(str(raw_sender_name), max_len=128) or sender_wxid
        abm.sender = MessageMember(user_id=sender_wxid, nickname=safe_sender_name)

        components: list[Any] = []
        if is_group:
            safe_group_name = sanitize_untrusted_text(str(display_name or username), max_len=128) or username
            if Group is not None:
                abm.group = Group(group_id=username, group_name=safe_group_name)
            else:
                abm.group = None
                abm.group_id = username
            components.append(At(qq=abm.self_id))
        else:
            abm.group = None

        if Image is not None:
            img_path = msg.get("image_path")
            img_b64 = msg.get("image_base64")
            if isinstance(img_path, str) and img_path.strip() and Path(img_path).is_file():
                components.append(Image.fromFileSystem(img_path))
            elif isinstance(img_b64, str) and img_b64.strip():
                components.append(Image.fromBase64(img_b64))

        components.append(Plain(full_text))
        abm.message = components

        abm.message_str = full_text
        abm.raw_message = dict(msg)
        return abm

    async def _handle_account_switch(
        self,
        native: Any,
        sessions: list[Mapping[str, Any]],
        state: dict[str, Any],
        *,
        new_self: str,
        preloaded: dict[str, Mapping[str, Any]] | None = None,
    ) -> int:
        logger.warning("检测到微信账号变更，重新建立平台游标但不重放历史消息")
        state["self_username"] = new_self
        state["sessions"] = {}
        await self._seed_all_sessions(
            native,
            sessions,
            state,
            preloaded=preloaded,
            reset_existing=True,
        )
        return 0

    async def poll_once(self) -> int:
        if self._bridge.adapter_mode != "platform":
            return 0
        native = self._get_native()
        if native is None:
            return 0

        state = self._load_cursors()
        sessions_resp = await native.query("sessions", target="*", limit=100)
        sessions = sessions_resp.get("sessions") or []

        if not state["initialized"]:
            if sessions_resp.get("self_username"):
                state["self_username"] = str(sessions_resp["self_username"])
            await self._seed_all_sessions(native, sessions, state, reset_existing=True)
            return 0

        resp_self = str(sessions_resp.get("self_username") or "")
        if state["self_username"] and resp_self and resp_self != state["self_username"]:
            return await self._handle_account_switch(
                native,
                sessions,
                state,
                new_self=resp_self,
            )
        if not state["self_username"] and resp_self:
            state["self_username"] = resp_self
            self._save_cursors()

        previously_allowed = set(state.get("allowed_sessions") or [])
        current_allowed = self._current_allowed_sessions()
        seen_allowed_in_sessions: set[str] = set()

        emitted = 0
        dirty = False
        for sess in sessions:
            uname = sess.get("username")
            if not isinstance(uname, str) or not uname:
                continue
            is_group = bool(sess.get("is_group")) if "is_group" in sess else uname.endswith("@chatroom")
            last_msg_locald_id = sess.get("last_msg_locald_id")
            is_int_last_id = (
                isinstance(last_msg_locald_id, int)
                and not isinstance(last_msg_locald_id, bool)
            )
            regular_allowed = self._is_regular_session_allowed(uname, is_group)
            temporary_private_watch = (
                not is_group
                and not regular_allowed
                and self._recharge_watches.matching(payer=uname) is not None
            )
            if not self._is_session_allowed(uname, is_group):
                if is_int_last_id:
                    saved_raw = state["sessions"].get(uname)
                    saved_local_id = (
                        int(saved_raw)
                        if isinstance(saved_raw, int) and not isinstance(saved_raw, bool)
                        else None
                    )
                    if saved_local_id is not None and last_msg_locald_id < saved_local_id:
                        try:
                            data = await native.query("messages", target=uname, limit=1)
                        except Exception:
                            data = None
                        if isinstance(data, Mapping):
                            current_self = str(data.get("self_username") or "")
                            if state["self_username"] and current_self and current_self != state["self_username"]:
                                return await self._handle_account_switch(
                                    native,
                                    sessions,
                                    state,
                                    new_self=current_self,
                                )
                            if not state["self_username"] and current_self:
                                state["self_username"] = current_self
                        state["sessions"][uname] = last_msg_locald_id
                        dirty = True
                    elif state["sessions"].get(uname) != last_msg_locald_id:
                        state["sessions"][uname] = last_msg_locald_id
                        dirty = True
                continue
            seen_allowed_in_sessions.add(uname)

            has_cursor = uname in state["sessions"]
            saved_raw = state["sessions"].get(uname)
            saved_local_id = int(saved_raw) if saved_raw is not None else 0
            cursor_regressed = is_int_last_id and (saved_raw is not None) and last_msg_locald_id < saved_local_id

            if uname not in previously_allowed and not temporary_private_watch:
                if is_int_last_id:
                    if not state["self_username"] or cursor_regressed:
                        try:
                            probe_data = await native.query("messages", target=uname, limit=1)
                        except Exception:
                            probe_data = None
                        if isinstance(probe_data, Mapping):
                            current_self = str(probe_data.get("self_username") or "")
                            if state["self_username"] and current_self and current_self != state["self_username"]:
                                return await self._handle_account_switch(
                                    native,
                                    sessions,
                                    state,
                                    new_self=current_self,
                                )
                            if not state["self_username"] and current_self:
                                state["self_username"] = current_self
                    state["sessions"][uname] = last_msg_locald_id
                    previously_allowed.add(uname)
                    state["allowed_sessions"] = sorted((previously_allowed & current_allowed) | {uname})
                    self._save_cursors()
                    dirty = False
                    continue
                data = await native.query("messages", target=uname, limit=100)
                current_self = str(data.get("self_username") or "")
                if state["self_username"] and current_self and current_self != state["self_username"]:
                    return await self._handle_account_switch(
                        native,
                        sessions,
                        state,
                        new_self=current_self,
                        preloaded={uname: data},
                    )
                if not state["self_username"] and current_self:
                    state["self_username"] = current_self
                state["sessions"][uname] = self._max_local_id(
                    data.get("messages"),
                    fallback=0,
                )
                previously_allowed.add(uname)
                state["allowed_sessions"] = sorted((previously_allowed & current_allowed) | {uname})
                self._save_cursors()
                dirty = False
                continue

            should_query = (
                not has_cursor
                or last_msg_locald_id is None
                or cursor_regressed
                or (is_int_last_id and last_msg_locald_id > saved_local_id)
            )
            if not should_query:
                continue

            data = await native.query("messages", target=uname, limit=100)
            current_self = str(data.get("self_username") or "")
            if state["self_username"] and current_self and current_self != state["self_username"]:
                return await self._handle_account_switch(
                    native,
                    sessions,
                    state,
                    new_self=current_self,
                    preloaded={uname: data},
                )
            if not state["self_username"] and current_self:
                state["self_username"] = current_self
                dirty = True

            messages = data.get("messages") or []
            batch = [
                m
                for m in messages
                if isinstance(m.get("local_id"), int)
                and not isinstance(m.get("local_id"), bool)
                and m["local_id"] > saved_local_id
            ]
            if not batch:
                if cursor_regressed:
                    max_id = self._max_local_id(messages, fallback=0)
                    if max_id < saved_local_id:
                        state["sessions"][uname] = max_id
                        dirty = True
                elif not has_cursor:
                    state["sessions"][uname] = saved_local_id
                    dirty = True
                if dirty:
                    self._save_cursors()
                    dirty = False
                continue

            if any(m.get("direction") == "unknown" for m in batch):
                logger.warning("会话 %s 存在未知发送方向的原生消息，快速失败并不推进游标", uname)
                if dirty:
                    self._save_cursors()
                    dirty = False
                continue

            display_name = str(data.get("display_name") or sess.get("display_name") or uname)
            for msg in batch:
                direction = msg.get("direction")
                if direction == "outgoing" or direction != "incoming":
                    continue
                if current_self and msg.get("sender") == current_self:
                    continue
                msg_type = msg.get("type")
                if isinstance(msg_type, int) and msg_type >= 10000:
                    continue
                if temporary_private_watch and (
                    not is_recharge_transfer(msg)
                    or self._watch_for_message(msg, uname) is None
                ):
                    continue
                if is_group:
                    if not self._is_session_allowed(uname, True):
                        continue
                    mentions = msg.get("mentions") or {}
                    at_self = (
                        isinstance(mentions, Mapping)
                        and mentions.get("at_self") is True
                    )
                    watched_transfer = (
                        is_recharge_transfer(msg)
                        and self._watch_for_message(msg, uname) is not None
                    )
                    if not at_self and not watched_transfer:
                        continue

                abm = self._build_astrbot_message(
                    msg,
                    username=uname,
                    display_name=display_name,
                    self_username=current_self,
                    is_group=is_group,
                )
                event = self.create_event(abm, target_username=uname)
                self.commit_event(event)
                emitted += 1

            max_id = max(m["local_id"] for m in batch)
            state["sessions"][uname] = max_id
            self._save_cursors()
            dirty = False

        for uname in sorted(current_allowed - previously_allowed - seen_allowed_in_sessions):
            try:
                data = await native.query("messages", target=uname, limit=100)
            except Exception:
                continue
            current_self = str(data.get("self_username") or "")
            if state["self_username"] and current_self and current_self != state["self_username"]:
                return await self._handle_account_switch(
                    native,
                    sessions,
                    state,
                    new_self=current_self,
                    preloaded={uname: data},
                )
            if not state["self_username"] and current_self:
                state["self_username"] = current_self
            state["sessions"][uname] = self._max_local_id(data.get("messages"), fallback=0)
            previously_allowed.add(uname)
            dirty = True

        updated_allowed = sorted((previously_allowed | seen_allowed_in_sessions) & current_allowed)
        if state.get("allowed_sessions") != updated_allowed:
            state["allowed_sessions"] = updated_allowed
            dirty = True

        if dirty:
            self._save_cursors()
        return emitted

    async def send_by_session(
        self,
        session: MessageSesion,
        message_chain: MessageChain,
    ) -> None:
        text = extract_outbound_text(message_chain)
        if text:
            send_queue = self._get_send_queue()
            if send_queue is None:
                raise RuntimeError("SendQueue 尚未初始化")
            target = str(getattr(session, "session_id", "") or "")
            if not target:
                raise ValueError("session.session_id 不能为空")
            await send_queue.enqueue(target, text, priority=PRIORITY_NORMAL)
        await super().send_by_session(session, message_chain)

    async def run(self) -> None:
        self._stop_event.clear()
        if self._bridge.adapter_mode != "platform":
            await self._stop_event.wait()
            return
        send_queue = self._get_send_queue()
        if send_queue is not None:
            send_queue.start()
        try:
            while not self._stop_event.is_set():
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("WeChatDesktopAdapter 轮询失败: %s", type(exc).__name__)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            if send_queue is not None:
                await send_queue.stop()

    async def terminate(self) -> None:
        self._stop_event.set()
        send_queue = self._get_send_queue()
        if send_queue is not None:
            await send_queue.stop()
