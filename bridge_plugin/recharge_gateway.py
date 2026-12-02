from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PIL import Image

if __package__:
    from .desktop_control import _use_client
    from .listener_runtime import save_json
    from .semantic_desktop import (
        NodeAmbiguous,
        NodeNotFound,
        SemanticDesktop,
        UINode,
        WindowSnapshot,
        walk_nodes,
    )
    from .ui_snapshot import parse_snapshot
else:
    from desktop_control import _use_client
    from listener_runtime import save_json
    from semantic_desktop import (
        NodeAmbiguous,
        NodeNotFound,
        SemanticDesktop,
        UINode,
        WindowSnapshot,
        walk_nodes,
    )
    from ui_snapshot import parse_snapshot


RECEIPT_LABELS = frozenset({"确认收款", "收款"})
RECEIPT_POLL_SECONDS = 5.0
MANUAL_WAIT_SECONDS = 60.0


class RechargeGatewayError(RuntimeError):
    """A recharge transfer could not be proven safe to receive."""


def _card_point(image: bytes, snapshot: WindowSnapshot, row: UINode) -> list[int]:
    """Linux 4.1.13 exposes full-width rows; locate the orange card inside the verified row."""
    root = snapshot.tree["tree"]["bounds"]
    bounds = row.bounds
    rect = snapshot.window["rect"]
    sx, sy = rect[2] / root["w"], rect[3] / root["h"]
    x = round(rect[0] + (bounds["x"] - root["x"]) * sx)
    y = round(rect[1] + (bounds["y"] - root["y"]) * sy)
    box = (x, y, round(x + bounds["w"] * sx), round(y + bounds["h"] * sy))
    with Image.open(io.BytesIO(image)) as screen:
        if not (0 <= box[0] < box[2] <= screen.width and 0 <= box[1] < box[3] <= screen.height):
            raise RechargeGatewayError("转账行不在实时截图范围内")
        crop = screen.crop(box).convert("RGB")
    mask = Image.new("L", crop.size)
    mask.putdata([255 if 180 <= r <= 250 and 100 <= g <= 185 and 15 <= b <= 90
                  and r > g > b else 0 for r, g, b in crop.getdata()])
    card = mask.getbbox()
    if card is None:
        raise RechargeGatewayError("已核验转账行中未找到橙色转账卡片")
    width, height = card[2] - card[0], card[3] - card[1]
    pixels = mask.crop(card)
    if width < 120 or height < 60 or pixels.histogram()[255] / (width * height) < 0.8:
        raise RechargeGatewayError("转账卡片视觉边界不明确，未点击")
    return [box[0] + (card[0] + card[2]) // 2, box[1] + (card[1] + card[3]) // 2]


class RechargeWatchStore:
    """Persist group-issued payer watches used for recharge transfer intake."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._watches: list[dict[str, Any]] = []
        self._load()
        self._prune()

    def _load(self) -> None:
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise TypeError("recharge-watch.json 顶层必须是对象")
        watches = raw.get("watches")
        if not isinstance(watches, list):
            raise TypeError("recharge-watch.json.watches 必须是列表")
        loaded: list[dict[str, Any]] = []
        for item in watches:
            if not isinstance(item, Mapping):
                raise TypeError("recharge-watch.json.watches 成员必须是对象")
            payer = item.get("payer")
            group = item.get("group")
            expires_at = item.get("expires_at")
            created_at = item.get("created_at", 0)
            if (
                not isinstance(payer, str)
                or not payer
                or not isinstance(group, str)
                or not group
                or not _is_int(expires_at)
                or not _is_int(created_at)
            ):
                raise ValueError("recharge-watch.json 包含无效 watch")
            loaded.append(
                {
                    "payer": payer,
                    "group": group,
                    "expires_at": expires_at,
                    "created_at": created_at,
                }
            )
        self._watches = loaded

    def _save(self) -> None:
        save_json(self.path, {"watches": [dict(item) for item in self._watches]})

    def _prune(self, *, now: float | None = None) -> None:
        with self._lock:
            cutoff = time.time() if now is None else now
            active = [item for item in self._watches if item["expires_at"] > cutoff]
            changed = active != self._watches
            self._watches = active
            if changed:
                self._save()

    def add(self, payer: str, group: str, expires_at: int) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            self._load()
            self._prune(now=now)
            existing = next(
                (
                    item
                    for item in self._watches
                    if item["payer"] == payer and item["group"] == group
                ),
                None,
            )
            if existing is None:
                existing = {
                    "payer": payer,
                    "group": group,
                    "expires_at": expires_at,
                    "created_at": now,
                }
                self._watches.append(existing)
            else:
                existing["expires_at"] = max(existing["expires_at"], expires_at)
            self._save()
            return dict(existing)

    def records(self, *, now: float | None = None) -> list[dict[str, Any]]:
        self._prune(now=now)
        with self._lock:
            return [dict(item) for item in self._watches]

    def matching(
        self,
        *,
        payer: str,
        group: str | None = None,
    ) -> dict[str, Any] | None:
        records = [
            item
            for item in self.records()
            if item["payer"] == payer and (group is None or item["group"] == group)
        ]
        return max(records, key=lambda item: item["expires_at"]) if records else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _transfer(message: Mapping[str, Any]) -> Mapping[str, Any] | None:
    app_message = message.get("app_message")
    if message.get("type") != 49 or not isinstance(app_message, Mapping):
        return None
    if app_message.get("type") != 2000:
        return None
    transfer = app_message.get("transfer")
    return transfer if isinstance(transfer, Mapping) else None


def is_recharge_transfer(message: Any) -> bool:
    return isinstance(message, Mapping) and _transfer(message) is not None


def _normalized(value: str) -> str:
    return " ".join(value.replace("￥", "¥").split())


def _node_text(node: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for item in walk_nodes(node):
        parts.extend(part for part in (item.name, item.text) if part)
    return _normalized("\n".join(parts))


def _contains_amount(text: str, amount: str) -> bool:
    target = _normalized(amount)
    if not target:
        return False
    start = 0
    while True:
        index = text.find(target, start)
        if index < 0:
            return False
        before = text[index - 1] if index else ""
        after_index = index + len(target)
        after = text[after_index] if after_index < len(text) else ""
        if (
            not before.isdigit()
            and not after.isdigit()
            and before != "."
            and after != "."
        ):
            return True
        start = index + 1


def _contains_transfer_text(node: Mapping[str, Any], amount: str, memo: str) -> bool:
    text = _node_text(node)
    memo_text = _normalized(memo)
    memo_values = {memo_text, *(f"{label}{sep}{memo_text}" for label in ("备注", "转账备注", "转账说明")
                                for sep in (":", "：", ": ", "： "))}
    exact_memo = any(
        (_normalized(value) in memo_values or memo_text in _normalized(value).split())
        for item in walk_nodes(node) for value in (item.name, item.text) if value
    )
    return _contains_amount(text, amount) and exact_memo


def _rows(root: Mapping[str, Any], amount: str, memo: str) -> list[UINode]:
    return [
        node
        for node in walk_nodes(root)
        if node.role == "list item"
        and node.bounds is not None
        and node.states.get("enabled") is True
        and _contains_transfer_text(node.raw, amount, memo)
    ]


def _receipt_buttons(root: Mapping[str, Any]) -> list[UINode]:
    return [
        node
        for node in walk_nodes(root)
        if node.role == "button"
        and _normalized(node.name or node.text) in RECEIPT_LABELS
        and node.bounds is not None
        and node.states.get("enabled") is True
    ]


def _is_ancestor_path(ancestor: tuple[int, ...], descendant: tuple[int, ...]) -> bool:
    return ancestor == descendant[: len(ancestor)]


def _detail_for_button(
    root: Mapping[str, Any],
    button: UINode,
    amount: str,
    memo: str,
) -> UINode | None:
    candidates = [
        node
        for node in walk_nodes(root)
        if _is_ancestor_path(node.path, button.path)
        and node.role != "list item"
        and not any(child.role == "list item" for child in walk_nodes(node.raw))
        and _contains_transfer_text(node.raw, amount, memo)
    ]
    return max(candidates, key=lambda node: len(node.path), default=None)


def _resolve_display_name(payload: Any, session_id: str) -> str:
    if not isinstance(payload, Mapping):
        raise RechargeGatewayError("原生 resolve 响应不是对象")
    resolved = payload.get("resolve")
    if resolved is None:
        resolved = payload
    if not isinstance(resolved, Mapping):
        raise RechargeGatewayError("原生响应缺少 resolve")
    if resolved.get("username") != session_id:
        raise RechargeGatewayError("原生 resolve 返回了其他会话")
    display_name = payload.get("display_name") or resolved.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        raise RechargeGatewayError("原生 resolve 缺少 display_name")
    return display_name


def _messages(payload: Mapping[str, Any], session_id: str) -> list[dict[str, Any]]:
    if payload.get("username") != session_id:
        raise RechargeGatewayError("原生 messages 返回了其他会话")
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise RechargeGatewayError("原生 messages 响应缺少消息列表")
    return [dict(item) for item in messages if isinstance(item, Mapping)]


def _unique_unclaimed(
    messages: list[dict[str, Any]],
    *,
    transfer_id: str,
    payer: str,
    receiver: str,
    amount: str,
    memo: str,
) -> dict[str, Any]:
    received_ids = {
        transfer.get("transferid") for item in messages
        if (transfer := _transfer(item)) is not None
        and transfer.get("paysubtype") == "3" and transfer.get("receiver_username") == receiver
        and item.get("sender") == receiver and item.get("direction") == "outgoing"
        and _is_int(item.get("server_id")) and item["server_id"] > 0
    }
    matches = [
        item
        for item in messages
        if (transfer := _transfer(item)) is not None
        and transfer.get("receiver_username") == receiver
        and transfer.get("paysubtype") == "1"
        and transfer.get("feedesc") == amount
        and transfer.get("pay_memo") == memo
        and transfer.get("transferid") not in received_ids
    ]
    if not matches:
        raise RechargeGatewayError("原生消息中没有该未领取转账")
    if len(matches) != 1:
        raise RechargeGatewayError("相同金额和备注的未领取转账不唯一")
    if matches[0].get("sender") != payer or _transfer(matches[0]).get("transferid") != transfer_id:
        raise RechargeGatewayError("界面目标与原生 transferid 不一致")
    return matches[0]


class RechargeGateway:
    """Receive one uniquely matched transfer and prove it from native data."""

    def __init__(self, bridge: Any, native: Any, watches: RechargeWatchStore) -> None:
        self.bridge = bridge
        self.native = native
        self.watches = watches

    async def _resolve(
        self,
        session_id: str,
        payload: Mapping[str, Any] | None = None,
    ) -> str:
        if payload is None:
            payload = await self.native.query("messages", target=session_id, limit=1)
        return _resolve_display_name(payload, session_id)

    async def _read_messages(
        self,
        session_id: str,
        self_id: str,
    ) -> tuple[list[dict[str, Any]], Mapping[str, Any]]:
        payload = await self.native.query("messages", target=session_id, limit=100)
        if not isinstance(payload, Mapping):
            raise RechargeGatewayError("原生 messages 响应不是对象")
        if payload.get("self_username") != self_id:
            raise RechargeGatewayError("原生微信账号与 self_id 不一致")
        return _messages(payload, session_id), payload

    @staticmethod
    def _detail_controls(
        snapshot: WindowSnapshot,
        amount: str,
        memo: str,
    ) -> tuple[UINode, UINode]:
        root = snapshot.tree["tree"]
        buttons = _receipt_buttons(root)
        if not buttons:
            raise NodeNotFound("转账详情没有 enabled 的收款按钮")
        if len(buttons) != 1:
            raise NodeAmbiguous("转账详情中的收款按钮不唯一")
        detail = _detail_for_button(root, buttons[0], amount, memo)
        if detail is None:
            raise RechargeGatewayError("转账详情未同时回读金额和备注")
        return detail, buttons[0]

    async def _wait_detail(
        self,
        semantic: SemanticDesktop,
        control: Any,
        display_name: str,
        amount: str,
        memo: str,
        main_snapshot: WindowSnapshot,
    ) -> tuple[WindowSnapshot, UINode]:
        deadline = asyncio.get_running_loop().time() + semantic.wait_seconds
        while True:
            try:
                snapshot = await self._detail_snapshot(semantic.client, main_snapshot)
                _, button = self._detail_controls(snapshot, amount, memo)
            except NodeNotFound:
                button = None
            if button is not None:
                tree = await semantic.client._request_json(
                    "GET", f"/api/pelorus/window/{main_snapshot.window['id']}/tree",
                )
                parsed = parse_snapshot(tree, target_name=display_name)
                if parsed.draft or parsed.send_enabled:
                    raise RechargeGatewayError("转账详情存在人工草稿，拒绝点击收款")
                if not parsed.target_verified or parsed.window_id != main_snapshot.window["id"]:
                    raise RechargeGatewayError("转账所属聊天身份发生变化")
                return snapshot, button
            if asyncio.get_running_loop().time() >= deadline:
                raise RechargeGatewayError("转账详情金额、备注或收款按钮读回超时")
            await asyncio.sleep(0.15)

    async def _detail_snapshot(self, client, main: WindowSnapshot) -> WindowSnapshot:
        desktop = await client.desktop()
        candidates = [w for w in desktop["windows"]
                      if w["id"] == desktop.get("focus") and w.get("app_id") == "wechat"
                      and w.get("pid") == main.window.get("pid") and w["id"] != main.window["id"]]
        if not candidates:
            raise NodeNotFound("当前微信进程的转账详情窗口尚未出现")
        if len(candidates) != 1:
            raise NodeAmbiguous("当前微信进程的转账详情窗口不唯一")
        window = candidates[0]
        result = await self.native.controls(window_rect=window["rect"], main_window_rect=main.window["rect"])
        if result.get("truncated"):
            raise RechargeGatewayError("转账详情控件树被截断")
        tree = SemanticDesktop._normalize_controls(result["tree"])
        return WindowSnapshot(window=window, tree={"id": window["id"], "tree": tree})

    async def _wait_receipt(
        self,
        *,
        session_id: str,
        self_id: str,
        transfer_id: str,
        after_local_id: int,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + RECEIPT_POLL_SECONDS
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RechargeGatewayError("点击收款后 5 秒内未取得原生收款回执")
            messages, _ = await asyncio.wait_for(
                self._read_messages(session_id, self_id),
                timeout=remaining,
            )
            matches = []
            for message in messages:
                transfer = _transfer(message)
                if (
                    transfer
                    and transfer.get("transferid") == transfer_id
                    and transfer.get("receiver_username") == self_id
                    and transfer.get("paysubtype") == "3"
                    and message.get("direction") == "outgoing"
                    and message.get("sender") == self_id
                    and _is_int(message.get("server_id")) and message["server_id"] > 0
                    and _is_int(message.get("local_id")) and message["local_id"] > after_local_id
                ):
                    matches.append(message)
            if len(matches) > 1:
                raise RechargeGatewayError("原生收款回执不唯一")
            if matches:
                receipt_id = matches[0].get("id")
                if not isinstance(receipt_id, str) or not receipt_id:
                    raise RechargeGatewayError("原生收款回执缺少消息 id")
                return matches[0]
            await asyncio.sleep(min(0.2, max(0, deadline - asyncio.get_running_loop().time())))

    async def receive(
        self,
        message: Mapping[str, Any],
        *,
        session_id: str,
        self_id: str,
    ) -> dict[str, Any]:
        transfer = _transfer(message)
        if transfer is None:
            raise ValueError("message 不是原生 type49/app_message.type2000 转账")
        payer = message.get("sender")
        if not isinstance(payer, str) or not payer:
            raise ValueError("转账消息缺少 sender")
        if session_id.endswith("@chatroom"):
            watch = self.watches.matching(payer=payer, group=session_id)
        else:
            if session_id != payer:
                raise ValueError("私聊转账的 session_id 必须等于 payer")
            watch = self.watches.matching(payer=payer)
        if watch is None:
            raise RechargeGatewayError("payer 没有匹配的有效 recharge watch")
        transfer_id = transfer.get("transferid")
        amount = transfer.get("feedesc")
        memo = transfer.get("pay_memo")
        if not isinstance(transfer_id, str) or not transfer_id:
            raise ValueError("转账消息缺少 transferid")
        if not isinstance(amount, str) or not amount:
            raise ValueError("转账消息缺少 feedesc")
        if not isinstance(memo, str) or not memo:
            raise ValueError("转账消息缺少 pay_memo")
        if transfer.get("receiver_username") != self_id:
            raise ValueError("转账 receiver_username 与 self_id 不一致")
        if transfer.get("paysubtype") != "1":
            raise ValueError("仅可领取 paysubtype=1 的转账")

        control = self.bridge.desktop_control
        if time.monotonic() < self.bridge.manual_until:
            raise RechargeGatewayError("人工操作正在使用微信，未领取转账")
        if control is None:
            raise RechargeGatewayError("DesktopControl 尚未初始化")
        if control.pending:
            raise RechargeGatewayError("存在未核对 outbox 操作，拒绝领取")
        listener = getattr(self.bridge, "_listener", None)
        if listener is not None and getattr(listener.state, "pending", None):
            raise RechargeGatewayError("存在未核对监听发送，拒绝领取")

        initial, initial_payload = await self._read_messages(session_id, self_id)
        _unique_unclaimed(
            initial,
            transfer_id=transfer_id,
            payer=payer,
            receiver=self_id,
            amount=amount,
            memo=memo,
        )
        display_name = await self._resolve(session_id, initial_payload)

        async with _use_client(self.bridge._client()) as client:
            navigation = await control.navigate(client, display_name)
            semantic = SemanticDesktop(client, native=self.native)
            snapshot = await semantic.snapshot("微信")
            if snapshot.window["id"] != navigation.window_id:
                raise RechargeGatewayError("转账消息窗口身份变化，未点击")
            rows = _rows(snapshot.tree["tree"], amount, memo)
            if not rows:
                raise NodeNotFound("无法定位金额和备注匹配的转账消息行")
            if len(rows) != 1:
                raise NodeAmbiguous("金额和备注相同的未领取转账消息行不唯一")

            image_window, image = await client.screenshot_current_wechat()
            if image_window != snapshot.window["id"]:
                raise RechargeGatewayError("转账卡片截图窗口身份发生变化")
            point = _card_point(image, snapshot, rows[0])
            await client.act("click", {"at": point})
            detail_snapshot, button = await self._wait_detail(
                semantic,
                control,
                display_name,
                amount,
                memo,
                snapshot,
            )

            before_click, _ = await self._read_messages(session_id, self_id)
            _unique_unclaimed(
                before_click,
                transfer_id=transfer_id,
                payer=payer,
                receiver=self_id,
                amount=amount,
                memo=memo,
            )
            after_local_id = max(item["local_id"] for item in before_click)
            detail_snapshot = await self._detail_snapshot(client, snapshot)
            _, button = self._detail_controls(detail_snapshot, amount, memo)
            main_tree = await client._request_json("GET", f"/api/pelorus/window/{snapshot.window['id']}/tree")
            focused = parse_snapshot(main_tree, target_name=display_name)
            if not focused.target_verified or focused.draft or focused.send_enabled:
                raise RechargeGatewayError("点击前窗口、焦点或人工草稿发生变化")
            await semantic.click_node(detail_snapshot, button)

            receipt = await self._wait_receipt(
                session_id=session_id,
                self_id=self_id,
                transfer_id=transfer_id,
                after_local_id=after_local_id,
            )
            cleanup: dict[str, Any] = {
                "target": "transfer_detail",
                "detail_window_id": detail_snapshot.window["id"],
            }
            try:
                completed = await self._detail_snapshot(client, snapshot)
                cleanup["detail_window_id"] = completed.window["id"]
                close = [
                    node for node in walk_nodes(completed.tree["tree"])
                    if node.role == "button"
                    and node.name == "关闭"
                    and node.states.get("enabled")
                ]
                if len(close) != 1:
                    raise RechargeGatewayError("收款已确认，但详情窗口关闭控件不唯一，请人工核对")
                await semantic.click_node(completed, close[0])
                cleanup["status"] = "close_dispatched"
            except Exception as exc:
                cleanup.update(
                    status="failed",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
        return {
            "transfer_id": transfer_id,
            "receiver": self_id,
            "amount_cny": amount,
            "memo": memo,
            "evidence": "native-transfer-received",
            "receipt_message_id": receipt["id"],
            "detail_cleanup": cleanup,
        }


async def receive_recharge_transfer(
    bridge: Any,
    native: Any,
    watches: RechargeWatchStore,
    message: Mapping[str, Any],
    *,
    session_id: str,
    self_id: str,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + MANUAL_WAIT_SECONDS
    while True:
        async with bridge.operation_lock:
            remaining = bridge.manual_until - time.monotonic()
            if remaining <= 0:
                return await RechargeGateway(bridge, native, watches).receive(
                    message, session_id=session_id, self_id=self_id,
                )
        # Wait only before entering the receipt operation; never repeat a click.
        wait = min(remaining, deadline - asyncio.get_running_loop().time())
        if wait <= 0:
            raise RechargeGatewayError("等待人工操作释放超时，尚未进入收款操作")
        await asyncio.sleep(wait)
