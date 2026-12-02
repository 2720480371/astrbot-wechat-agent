from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
import re
from pathlib import Path
import time
import uuid
from dataclasses import asdict
from typing import Any
from xml.etree import ElementTree

if __package__:
    from .listener_runtime import save_json, Waiting, ManualSendDeferred, settings
    from .native_client import NativeClient, NativeSendUnavailable
    from .pelorus_client import PelorusClient, select_wechat_window
    from .ui_snapshot import count_target_rows, parse_snapshot
    from .wechat_config import TARGET
else:
    from listener_runtime import save_json, Waiting, ManualSendDeferred, settings
    from native_client import NativeClient, NativeSendUnavailable
    from pelorus_client import PelorusClient, select_wechat_window
    from ui_snapshot import count_target_rows, parse_snapshot
    from wechat_config import TARGET


NEWLINE_KEY = "shift+return"
VALID_SEND_TRANSPORTS = frozenset({"auto", "native", "ui"})


def parse_send_transport(value: str | None = None) -> str:
    raw = os.getenv("WECHAT_SEND_TRANSPORT") if value is None else value
    if raw is None or not str(raw).strip():
        return "auto"
    normalized = str(raw).strip().lower()
    if normalized in VALID_SEND_TRANSPORTS:
        return normalized
    raise ValueError(f"WECHAT_SEND_TRANSPORT 必须是 auto、native 或 ui，收到: {raw!r}")


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


@asynccontextmanager
async def _use_client(client):
    if hasattr(client, "__aenter__") and hasattr(client, "__aexit__"):
        async with client as managed:
            yield managed
    else:
        yield client


async def _act_non_coord(client, action: str, arguments: dict) -> dict:
    if isinstance(client, PelorusClient):
        return await client.act(action, arguments, skip_desktop_check=True)
    return await client.act(action, arguments)


async def _type_multiline(client, text: str) -> None:
    """Type text safely; encode newlines via Shift+Return instead of raw Return."""
    if "\n" not in text:
        await _act_non_coord(client, "type", {"text": text})
        return
    lines = text.split("\n")
    last_idx = len(lines) - 1
    for idx, line in enumerate(lines):
        if line:
            await _act_non_coord(client, "type", {"text": line})
        if idx < last_idx:
            await _act_non_coord(client, "key", {"keys": NEWLINE_KEY})


class DesktopControl:
    """One desktop lock and one durable journal for MCP and native listening."""

    def __init__(self, plugin, native, directory: Path):
        self.plugin = plugin
        self.native = native
        self.path = directory / "agent-outbox.json"
        self.records = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self._last_target_row_count = 0

    @property
    def pending(self) -> bool:
        # Administrator closure preserves an unknown outcome and its request-id tombstone.
        return any(row["phase"] not in {"confirmed", "cancelled_not_submitted", "closed_unknown"} for row in self.records.values())

    async def snapshot(self, client, target: str):
        desktop = await client.desktop()
        window = select_wechat_window(desktop)
        if desktop.get("focus") != window["id"]:
            raise Waiting("微信窗口尚未处于前台")
        tree = await client._request_json("GET", f'/api/pelorus/window/{window["id"]}/tree')
        self._last_target_row_count = count_target_rows(tree, target)
        return parse_snapshot(tree, target_name=target)

    async def navigate(self, client, target: str):
        self._last_target_row_count = 0
        snapshot = await self.snapshot(client, target)
        if snapshot.draft or snapshot.send_enabled:
            raise Waiting("当前存在人工草稿")
        if snapshot.target_verified:
            return snapshot
        if snapshot.target_row_point is None:
            if self._last_target_row_count > 1:
                raise Waiting("存在多个同名会话，禁止自动切换")
            await client.act("key", {"keys": "ctrl+f"})
            await client.act("type", {"text": target, "replace": True})
            await asyncio.sleep(0.35)
            self._last_target_row_count = 0
            snapshot = await self.snapshot(client, target)
            if snapshot.target_row_point is None and self._last_target_row_count > 1:
                raise Waiting("存在多个同名会话，禁止自动切换")
        if snapshot.target_row_point is None:
            raise Waiting("无法唯一定位目标会话")
        await client.act("click", {"at": list(snapshot.target_row_point)})
        await asyncio.sleep(0.2)
        snapshot = await self.snapshot(client, target)
        if not snapshot.target_verified or snapshot.draft or snapshot.send_enabled:
            raise Waiting("目标会话或空草稿未核实")
        return snapshot

    def persist(self) -> None:
        save_json(self.path, self.records)

    async def send_text(
        self,
        request_id: str,
        target: str,
        text: str,
        *,
        automatic: bool = False,
        bypass_legacy_listener_check: bool = False,
    ) -> dict:
        request_id = str(uuid.UUID(request_id))
        if not isinstance(target, str) or not target.strip() or len(target) > 256:
            raise ValueError("目标不能为空")
        if not isinstance(text, str) or not text.strip() or len(text) > 10000 or "\x00" in text:
            raise ValueError("无效的消息正文")
        text = _normalize_newlines(text)
        fingerprint = hashlib.sha256(json.dumps([target, text], ensure_ascii=False).encode()).hexdigest()
        async with self.plugin._operation_lock:
            if request_id in self.records:
                record = self.records[request_id]
                if record["fingerprint"] != fingerprint:
                    raise ValueError("request_id 已用于另一条消息")
                return self.result(request_id, record)
            listener = self.plugin._listener
            manual_until = max(
                getattr(listener, "manual_until", 0.0) if listener else 0.0,
                getattr(self.plugin, "manual_until", 0.0),
            )
            if automatic and time.monotonic() < manual_until:
                raise ManualSendDeferred(manual_until)
            if (automatic and not bypass_legacy_listener_check and listener
                    and not settings(listener.config_path)["enabled"]):
                raise Waiting("监听已暂停，未开始输入")
            if self.pending or (listener and listener.state.pending):
                raise Waiting("存在未核对发送，请先查询发件记录")
            before = await self.native.query("messages", target=target, limit=10)
            display = before["display_name"]
            transport = parse_send_transport()
            can_native = (
                transport == "native"
                or (
                    transport == "auto"
                    and (
                        isinstance(self.native, NativeClient)
                        or getattr(self.native, "supports_native_send", False) is True
                    )
                )
            )
            if can_native:
                native_result = await self._send_via_native(
                    request_id=request_id,
                    fingerprint=fingerprint,
                    target=target,
                    display=display,
                    before=before,
                    text=text,
                    transport=transport,
                    listener=listener,
                    bypass_legacy_listener_check=bypass_legacy_listener_check,
                )
                if native_result is not None:
                    return native_result
            async with _use_client(self.plugin._client()) as client:
                snapshot = await self.navigate(client, display)
                if snapshot.input_point is None:
                    raise Waiting("未找到消息输入框")
                record = {"phase": "armed", "fingerprint": fingerprint, "target": target,
                          "username": before["username"], "self_username": before["self_username"],
                          "text": text,
                          "display_name": display,
                          "before_local_id": max((m["local_id"] for m in before["messages"]), default=0),
                          "window_id": snapshot.window_id, "created_at": time.time()}
                self.records[request_id] = record
                self.persist()
                try:
                    await client.act("click", {"at": list(snapshot.input_point)})
                    await _type_multiline(client, text)
                    drafted = await self.snapshot(client, display)
                    if (not drafted.target_verified or drafted.window_id != snapshot.window_id
                            or _normalize_newlines(drafted.draft) != text or not drafted.send_enabled):
                        raise Waiting("输入后的完整草稿或目标发生变化")
                    record["phase"] = "submitted_unknown"
                    self.persist()
                    await _act_non_coord(client, "key", {"keys": "Return"})
                    deadline = time.monotonic() + 6
                    while True:
                        found = await self._find_confirmation(record)
                        if found:
                            record.update(phase="confirmed", message=found)
                            self.persist()
                            return self.result(request_id, record)
                        if time.monotonic() >= deadline:
                            raise Waiting("数据库尚未确认本账号的新发消息，禁止重发")
                        await asyncio.sleep(0.08)
                except BaseException:
                    self.persist()
                    if listener and not bypass_legacy_listener_check:
                        listener.set_enabled(False)
                    raise

    async def _send_via_native(
        self,
        *,
        request_id: str,
        fingerprint: str,
        target: str,
        display: str,
        before: dict,
        text: str,
        transport: str,
        listener: Any,
        bypass_legacy_listener_check: bool,
    ) -> dict | None:
        """Try UI-free native executor send. Returns result dict or None for auto fallback."""
        record = {
            "phase": "armed",
            "transport": "native_executor",
            "fingerprint": fingerprint,
            "target": target,
            "username": before["username"],
            "self_username": before["self_username"],
            "text": text,
            "display_name": display,
            "before_local_id": max((m["local_id"] for m in before["messages"]), default=0),
            "window_id": None,
            "created_at": time.time(),
        }
        self.records[request_id] = record
        self.persist()
        try:
            try:
                if not hasattr(self.native, "send_text"):
                    raise NativeSendUnavailable("NativeClient 未提供 send_text", dispatched=False)
                native_reply = await self.native.send_text(before["username"], text)
            except NativeSendUnavailable as exc:
                if not exc.dispatched:
                    if transport == "auto":
                        self.records.pop(request_id, None)
                        self.persist()
                        return None
                    record["phase"] = "cancelled_not_submitted"
                    record["error"] = str(exc)
                    self.persist()
                    raise Waiting(f"原生发信未提交: {exc}") from exc
                record["phase"] = "submitted_unknown"
                record["native_error"] = str(exc)
                self.persist()
            except BaseException as exc:
                record["phase"] = "submitted_unknown"
                record["native_error"] = str(exc)
                self.persist()
                raise
            else:
                record["phase"] = "submitted_unknown"
                if isinstance(native_reply, dict):
                    record["native_reply"] = {
                        k: v
                        for k, v in native_reply.items()
                        if k in {"ok", "transport", "elapsed_ms", "executor_tid"}
                    }
                self.persist()

            deadline = time.monotonic() + 6.0
            while True:
                found = await self._find_confirmation(record, message_limit=10)
                if found:
                    record.update(phase="confirmed", message=found)
                    self.persist()
                    return self.result(request_id, record)
                if time.monotonic() >= deadline:
                    raise Waiting("数据库尚未确认本账号的新发消息，禁止重发")
                await asyncio.sleep(0.05)
        except BaseException:
            self.persist()
            if listener and not bypass_legacy_listener_check:
                listener.set_enabled(False)
            raise

    async def _find_confirmation(self, record: dict, *, message_limit: int = 100):
        self_username = record.get("self_username")
        if not isinstance(self_username, str) or not self_username:
            return None
        if record.get("kind") == "moment":
            owner = await self.native.query("messages", target=TARGET, limit=1)
            if owner.get("self_username") != self_username:
                return None
            data = await self.native.query("moments", target="*", limit=100)
            matches = []
            before_tids = {str(int(tid) & (2**64 - 1)) for tid in record["before_tids"]}
            for item in data["moments"]:
                if str(int(item["tid"]) & (2**64 - 1)) in before_tids or item["user_name"] != record["username"]:
                    continue
                try:
                    content = ElementTree.fromstring(item["content"]).findtext(".//contentDesc")
                except (ElementTree.ParseError, TypeError):
                    continue
                if content == record["text"]:
                    matches.append(item)
            return matches[0] if len(matches) == 1 else None
        data = await self.native.query("messages", target=record["username"], limit=int(message_limit))
        if data.get("self_username") != self_username:
            return None
        matches = [m for m in data["messages"] if m["local_id"] > record["before_local_id"]
                   and m["direction"] == "outgoing" and m["type"] == 1
                   and _normalize_newlines(str(m["text"] or "")) == record["text"]]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def result(request_id: str, record: dict) -> dict:
        message = record.get("message")
        if record.get("kind") == "moment":
            return {"request_id": request_id, "phase": record["phase"],
                    "operation": "publish_moment", "moment": message,
                    "ui_result": record.get("ui_result"),
                    "observed_errors": record.get("observed_errors", []),
                    "delivery": "local-sns-recorded" if message else "unknown"}
        payload = {"request_id": request_id, "phase": record["phase"], "target": record["target"],
                "message": message,
                "delivery": ("local-database-server-id-recorded" if message and message.get("server_id")
                             else "local-database-outgoing-recorded" if message else "unknown")}
        if record.get("transport"):
            payload["transport"] = record["transport"]
        return payload

    async def reconcile(self, request_id: str) -> dict:
        async with self.plugin._operation_lock:
            record = self.records[request_id]
            if record["phase"] not in {"confirmed", "cancelled_not_submitted"}:
                found = await self._find_confirmation(record)
                if found:
                    record.update(phase="confirmed", message=found)
                    self.persist()
                elif record.get("kind") == "moment":
                    await self._check_moment_failure(record)
            return self.result(request_id, record)

    async def cancel_unsubmitted(self, request_id: str) -> dict:
        """Explicitly release only a request known not to have pressed Return."""
        async with self.plugin._operation_lock:
            record = self.records[request_id]
            if record["phase"] != "armed":
                raise ValueError("只能取消尚未提交的 armed 请求，结果不明的发送不能取消")
            if await self._find_confirmation(record):
                raise ValueError("已有对应出站记录，请使用核对工具")
            snapshot = await self.snapshot(self.plugin._client(), record.get("display_name", record["target"]))
            if not snapshot.target_verified or snapshot.draft not in ("", record["text"]):
                raise Waiting("目标或草稿不匹配，不能释放未提交请求")
            record["phase"] = "cancelled_not_submitted"
            self.persist()
            return self.result(request_id, record)

    async def publish_moment(self, request_id: str, image_path: str, caption: str) -> dict:
        request_id = str(uuid.UUID(request_id))
        if not isinstance(caption, str) or not caption.strip() or len(caption) > 2000:
            raise ValueError("无效的朋友圈正文")
        if not isinstance(image_path, str) or not image_path.startswith("/") or "\x00" in image_path:
            raise ValueError("图片需是微信容器内的绝对路径")
        fingerprint = hashlib.sha256(json.dumps(["moment", image_path, caption], ensure_ascii=False).encode()).hexdigest()
        async with self.plugin._operation_lock:
            if request_id in self.records:
                record = self.records[request_id]
                if record["fingerprint"] != fingerprint:
                    raise ValueError("request_id 已用于另一操作")
                return self.result(request_id, record)
            if self.pending or (self.plugin._listener and self.plugin._listener.state.pending):
                raise Waiting("存在未核对操作")
            if __package__:
                from .semantic_desktop import SemanticDesktop
            else:
                from semantic_desktop import SemanticDesktop
            owner = await self.native.query("messages", target=TARGET, limit=1)
            before = await self.native.query("moments", target="*", limit=100)
            errors = await self.native.sns_errors(limit=100)
            record = {"kind": "moment", "phase": "submitted_unknown", "fingerprint": fingerprint,
                      "target": "朋友圈", "username": owner["self_username"],
                      "self_username": owner["self_username"], "text": caption.strip(),
                      "before_tids": [item["tid"] for item in before["moments"]],
                      "before_error_id": max((item["local_id"] for item in errors["errors"]), default=0),
                      "created_at": time.time()}
            self.records[request_id] = record
            self.persist()
            try:
                result = await SemanticDesktop(self.plugin._client(), native=self.native).publish_moment(image_path, caption)
                record["ui_result"] = asdict(result)
                deadline = time.monotonic() + 6
                found = await self._find_confirmation(record)
                while not found and time.monotonic() < deadline:
                    if await self._check_moment_failure(record):
                        break
                    await asyncio.sleep(0.2)
                    found = await self._find_confirmation(record)
                if found:
                    record.update(phase="confirmed", message=found)
                elif self.plugin._listener:
                    self.plugin._listener.set_enabled(False)
                self.persist()
                return self.result(request_id, record)
            except BaseException:
                self.persist()
                if self.plugin._listener:
                    self.plugin._listener.set_enabled(False)
                raise

    async def _check_moment_failure(self, record: dict) -> bool:
        if "before_error_id" not in record:
            return False
        data = await self.native.sns_errors(limit=100)
        matches = [item for item in data["errors"]
                   if item["local_id"] > record["before_error_id"]
                   and item["created_at"] >= int(record["created_at"])
                   and item["error_type"] == 7 and str(item["tid"]) == "0"]
        if matches:
            record["observed_errors"] = [{**item, "source": "native-sns-error",
                                          "association": "unproven-no-request-id"} for item in matches]
            self.persist()
            return True
        return False

    @staticmethod
    def _row_matches_moment(row_name: str, display: str, content: str) -> bool:
        # The client appends media and age to its accessible article label.
        prefix = " ".join((display + " " + content).split()) + " "
        normalized = " ".join(row_name.split())
        if not normalized.startswith(prefix):
            return False
        suffix = normalized[len(prefix):]
        return re.fullmatch(
            r"(?:包含[0-9]+张图片 |包含[0-9]+个视频 )?"
            r"(?:刚刚|[0-9]+分钟前|[0-9]+小时前|[0-9]+天前|昨天|前天|"
            r"[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日)",
            suffix,
        ) is not None

    async def set_moment_like(self, moment_id: str, exact_row_name: str, liked: bool) -> dict:
        if (not isinstance(moment_id, str) or not moment_id.isascii() or not moment_id.isdecimal()
                or str(int(moment_id)) != moment_id or not 0 < int(moment_id) < 2**64):
            raise ValueError("moment_id 必须是原生读取返回的无符号十进制ID")
        if not isinstance(exact_row_name, str) or not exact_row_name.strip() or len(exact_row_name) > 10000:
            raise ValueError("需要控件树中完整的文章行文本")
        if not isinstance(liked, bool):
            raise ValueError("liked 必须是布尔值")
        if __package__:
            from .moments_interaction import MomentsInteraction
            from .semantic_desktop import SemanticDesktop
        else:
            from moments_interaction import MomentsInteraction
            from semantic_desktop import SemanticDesktop
        async with self.plugin._operation_lock:
            if self.pending or (self.plugin._listener and self.plugin._listener.state.pending):
                raise Waiting("存在未核对发送")
            data = await self.native.query("moments", target="*", limit=100)
            matches = [item for item in data["moments"] if item["tid"] == moment_id]
            if len(matches) != 1:
                raise Waiting("朋友圈ID未唯一匹配本机缓存")
            moment = matches[0]
            text = moment.get("content_text") or ""
            same_content = [item for item in data["moments"]
                            if item["user_name"] == moment["user_name"] and item.get("content_text") == text]
            if not text.strip() or len(same_content) != 1:
                raise Waiting("文章正文为空或重复，无法将界面行唯一对应到朋友圈ID")
            contact = await self.native.query("contacts", target=moment["user_name"], limit=1)
            display = contact["display_name"]
            if not self._row_matches_moment(exact_row_name, display, text):
                raise Waiting("朋友圈ID的作者/正文与精确界面行不符")
            result = await MomentsInteraction(SemanticDesktop(self.plugin._client(), native=self.native)).set_like(
                exact_row_name, liked,
            )
            after = await self.native.query("moments", target="*", limit=100)
            updated = next((item for item in after["moments"] if item["tid"] == moment_id), None)
            return {**result, "moment_id": moment_id,
                    "native_cache": {key: updated.get(key) for key in ("like_flag", "likes")} if updated else None,
                    "delivery": "ui-and-local-cache-only-not-server-acknowledged"}
