from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Literal

if __package__:
    from .listener_runtime import save_json
else:
    from listener_runtime import save_json


AdapterMode = Literal["platform", "legacy"]


def parse_adapter_mode(value: str | None = None) -> AdapterMode:
    """Parse WECHAT_ADAPTER_MODE strictly; fail closed on invalid values."""
    raw = os.getenv("WECHAT_ADAPTER_MODE") if value is None else value
    if raw is None:
        return "platform"
    if not isinstance(raw, str):
        raise ValueError(f"WECHAT_ADAPTER_MODE 必须是 platform 或 legacy，收到: {raw!r}")
    normalized = raw.strip().lower()
    if normalized == "platform":
        return "platform"
    if normalized == "legacy":
        return "legacy"
    raise ValueError(f"WECHAT_ADAPTER_MODE 必须是 platform 或 legacy，收到: {raw!r}")


def _validate_wechat_id(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 256 or "\x00" in cleaned:
        raise ValueError(f"{label} 无效")
    return cleaned


def _dedupe_str_list(items: Any, label: str) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError(f"{label} 必须是列表")
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = _validate_wechat_id(item, label)
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


class WhitelistStore:
    """Atomic JSON-persisted whitelist and group-reply toggle."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.private_whitelist: list[str] = []
        self.group_whitelist: list[str] = []
        self.admin_wxids: list[str] = []
        self.group_reply_enabled: bool = False
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("whitelist.json 顶层必须是对象")
        self.private_whitelist = _dedupe_str_list(raw.get("private_whitelist", []), "private_whitelist")
        self.group_whitelist = _dedupe_str_list(raw.get("group_whitelist", []), "group_whitelist")
        self.admin_wxids = _dedupe_str_list(raw.get("admin_wxids", []), "admin_wxids")
        group_reply = raw.get("group_reply_enabled", False)
        if not isinstance(group_reply, bool):
            raise ValueError("group_reply_enabled 必须是布尔值")
        self.group_reply_enabled = group_reply

    def save(self) -> None:
        save_json(self.path, self.summary())

    def is_private_allowed(self, wxid: str) -> bool:
        if not isinstance(wxid, str):
            return False
        cleaned = wxid.strip()
        if not cleaned:
            return False
        return cleaned in self.private_whitelist or cleaned in self.admin_wxids

    def is_group_allowed(self, chatroom_id: str) -> bool:
        if not isinstance(chatroom_id, str):
            return False
        cleaned = chatroom_id.strip()
        if not cleaned:
            return False
        return cleaned in self.group_whitelist

    def is_admin(self, wxid: str) -> bool:
        if not isinstance(wxid, str):
            return False
        cleaned = wxid.strip()
        return bool(cleaned) and cleaned in self.admin_wxids

    def _add_to(self, target_list: list[str], value: str, label: str) -> bool:
        cleaned = _validate_wechat_id(value, label)
        if cleaned in target_list:
            return False
        target_list.append(cleaned)
        self.save()
        return True

    def _remove_from(self, target_list: list[str], value: str, label: str) -> bool:
        cleaned = _validate_wechat_id(value, label)
        if cleaned not in target_list:
            return False
        target_list.remove(cleaned)
        self.save()
        return True

    def add_private(self, wxid: str) -> bool:
        return self._add_to(self.private_whitelist, wxid, "wxid")

    def remove_private(self, wxid: str) -> bool:
        return self._remove_from(self.private_whitelist, wxid, "wxid")

    def add_group(self, chatroom_id: str) -> bool:
        return self._add_to(self.group_whitelist, chatroom_id, "chatroom_id")

    def remove_group(self, chatroom_id: str) -> bool:
        return self._remove_from(self.group_whitelist, chatroom_id, "chatroom_id")

    def add_admin(self, wxid: str) -> bool:
        return self._add_to(self.admin_wxids, wxid, "admin_wxid")

    def remove_admin(self, wxid: str) -> bool:
        return self._remove_from(self.admin_wxids, wxid, "admin_wxid")

    def set_group_reply_enabled(self, enabled: bool) -> bool:
        if not isinstance(enabled, bool):
            raise ValueError("group_reply_enabled 必须是布尔值")
        changed = self.group_reply_enabled is not enabled
        self.group_reply_enabled = enabled
        if changed or not self.path.exists():
            self.save()
        return changed

    def summary(self) -> dict[str, Any]:
        return {
            "private_whitelist": list(self.private_whitelist),
            "group_whitelist": list(self.group_whitelist),
            "admin_wxids": list(self.admin_wxids),
            "group_reply_enabled": bool(self.group_reply_enabled),
        }


class RuntimeBridge:
    """Process-wide singleton coordinating Star plugin and WeChatDesktopAdapter."""

    _instance: RuntimeBridge | None = None
    _singleton_lock = threading.Lock()

    def __init__(self) -> None:
        self.operation_lock: asyncio.Lock = asyncio.Lock()
        self.adapter_mode: AdapterMode = parse_adapter_mode()
        self.data_dir: Path = Path(
            os.getenv("WECHAT_LISTENER_DIR", "/AstrBot/data/plugin_data/wechat_desktop")
        )
        self.native_client: Any = None
        self.desktop_control: Any = None
        self.send_queue: Any = None
        self._whitelist: WhitelistStore | None = None
        self._custom_whitelist: bool = False
        self.manual_until: float = 0.0
        self._plugin: Any = None

    @classmethod
    def instance(cls) -> RuntimeBridge:
        with cls._singleton_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset_for_tests(cls) -> None:
        with cls._singleton_lock:
            inst = cls._instance
            if inst is not None and inst.send_queue is not None:
                stop_sync = getattr(inst.send_queue, "stop_nowait", None)
                if callable(stop_sync):
                    stop_sync()
            cls._instance = None

    @property
    def _operation_lock(self) -> asyncio.Lock:
        return self.operation_lock

    @property
    def _listener(self) -> Any:
        if self._plugin is None:
            return None
        return getattr(self._plugin, "_listener", None)

    @property
    def whitelist(self) -> WhitelistStore:
        if self._whitelist is None:
            self._whitelist = WhitelistStore(self.data_dir / "whitelist.json")
        return self._whitelist

    @whitelist.setter
    def whitelist(self, store: WhitelistStore) -> None:
        self._whitelist = store
        self._custom_whitelist = True

    def mark_manual(self, seconds: float = 45.0) -> float:
        deadline = time.monotonic() + float(seconds)
        self.manual_until = max(self.manual_until, deadline)
        listener = self._listener
        if listener is not None:
            if hasattr(listener, "mark_manual") and seconds == 45.0:
                listener.mark_manual()
            if hasattr(listener, "manual_until"):
                listener.manual_until = max(float(listener.manual_until), self.manual_until)
        return self.manual_until

    def _client(self) -> Any:
        if self._plugin is not None:
            return self._plugin._client()
        if __package__:
            from .pelorus_client import PelorusClient
        else:
            from pelorus_client import PelorusClient
        api_url = os.getenv("WECHAT_API_URL", "").strip()
        creds_file = os.getenv("WECHAT_CREDENTIALS_FILE", "").strip()
        if not api_url:
            raise RuntimeError("缺少环境变量 WECHAT_API_URL")
        if not creds_file:
            raise RuntimeError("缺少环境变量 WECHAT_CREDENTIALS_FILE")
        return PelorusClient(api_url, Path(creds_file))

    def ensure_adapter_runtime(
        self,
        *,
        data_dir: Path | None = None,
        native_socket: Path | None = None,
    ) -> tuple[Any, Any, Any]:
        if data_dir is not None:
            resolved_dir = Path(data_dir)
            if resolved_dir != self.data_dir:
                self.data_dir = resolved_dir
                if not self._custom_whitelist:
                    self._whitelist = WhitelistStore(self.data_dir / "whitelist.json")
        if native_socket is None:
            socket_env = os.getenv("WECHAT_NATIVE_SOCKET", "").strip()
            if socket_env:
                native_socket = Path(socket_env)
        if native_socket is not None and self.native_client is None:
            if __package__:
                from .native_client import NativeClient
            else:
                from native_client import NativeClient
            self.native_client = NativeClient(Path(native_socket))
        if self.native_client is not None and self.desktop_control is None:
            if __package__:
                from .desktop_control import DesktopControl
            else:
                from desktop_control import DesktopControl
            self.desktop_control = DesktopControl(self, self.native_client, self.data_dir)
        if self.desktop_control is not None and self.send_queue is None:
            if __package__:
                from .send_queue import SendQueue
            else:
                from send_queue import SendQueue
            self.send_queue = SendQueue(
                desktop_control=self.desktop_control,
                global_rate=1.0,
                global_capacity=8.0,
                session_rate=0.6,
                session_capacity=6.0,
                min_delay=0.35,
                max_delay=0.85,
                respect_elapsed_gap=True,
            )
        return self.native_client, self.desktop_control, self.send_queue

    def attach_plugin(
        self,
        plugin: Any,
        *,
        data_dir: Path | None = None,
        native_socket: Path | None = None,
        adapter_mode: str | None = None,
    ) -> None:
        self._plugin = plugin
        if adapter_mode is not None:
            self.adapter_mode = parse_adapter_mode(adapter_mode)
        self.ensure_adapter_runtime(data_dir=data_dir, native_socket=native_socket)
        plugin._operation_lock = self.operation_lock
        plugin._native = self.native_client
        plugin._control = self.desktop_control

    async def shutdown(self) -> None:
        if self.send_queue is not None:
            await self.send_queue.stop()


def get_runtime_bridge() -> RuntimeBridge:
    return RuntimeBridge.instance()
