from __future__ import annotations

import sys
import io
import asyncio
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image, ImageDraw

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import recharge_gateway
from recharge_gateway import (
    RechargeGateway,
    RechargeGatewayError,
    _contains_transfer_text,
    _card_point,
    _unique_unclaimed,
)
from semantic_desktop import WindowSnapshot, walk_nodes


def transfer_message(*, sender="payer", subtype="1", local_id=10):
    return {
        "id": str(100 + local_id), "type": 49, "sender": sender,
        "direction": "outgoing" if sender == "bot" else "incoming",
        "local_id": local_id, "server_id": 100 + local_id,
        "app_message": {"type": 2000, "transfer": {
            "transferid": "transfer-1", "receiver_username": "bot",
            "paysubtype": subtype, "feedesc": "￥10.01", "pay_memo": "alice",
        }},
    }


class RechargeGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_pause_waits_without_holding_desktop_lock_or_starting_receipt(self):
        bridge = SimpleNamespace(operation_lock=asyncio.Lock(), manual_until=time.monotonic() + 0.03)
        with patch.object(RechargeGateway, "receive", new_callable=AsyncMock, return_value={"receipt": "verified"}) as receive:
            task = asyncio.create_task(recharge_gateway.receive_recharge_transfer(
                bridge, object(), object(), transfer_message(), session_id="payer", self_id="bot"))
            await asyncio.sleep(0.005)
            receive.assert_not_awaited()
            self.assertFalse(bridge.operation_lock.locked())
            self.assertEqual(await task, {"receipt": "verified"})
            receive.assert_awaited_once()

    async def test_continued_manual_pause_times_out_before_any_receipt_attempt(self):
        bridge = SimpleNamespace(operation_lock=asyncio.Lock(), manual_until=time.monotonic() + 1)
        with patch.object(RechargeGateway, "receive", new_callable=AsyncMock) as receive, patch.object(recharge_gateway, "MANUAL_WAIT_SECONDS", 0.01):
            with self.assertRaisesRegex(RechargeGatewayError, "尚未进入收款"):
                await recharge_gateway.receive_recharge_transfer(
                    bridge, object(), object(), transfer_message(), session_id="payer", self_id="bot")
            receive.assert_not_awaited()

    def test_full_width_row_clicks_actual_card_not_row_center(self):
        image = Image.new("RGB", (1910, 982), (30, 30, 30))
        ImageDraw.Draw(image).rectangle((465, 523, 770, 632), fill=(235, 150, 45))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        root = {"bounds": {"x": 0, "y": 0, "w": 1528, "h": 786}}
        row = next(walk_nodes({"role": "list item", "bounds": {"x": 301, "y": 387, "w": 1226, "h": 128}}))
        snapshot = WindowSnapshot(window={"rect": [0, 0, 1910, 982]}, tree={"tree": root})
        point = _card_point(buffer.getvalue(), snapshot, row)
        self.assertTrue(465 <= point[0] <= 770 and 523 <= point[1] <= 632)
        ImageDraw.Draw(image).rectangle((465, 523, 770, 632), fill=(30, 30, 30))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        with self.assertRaises(RechargeGatewayError):
            _card_point(buffer.getvalue(), snapshot, row)

    async def test_receipt_must_be_new_self_outgoing_and_have_server_id(self):
        valid = transfer_message(sender="bot", subtype="3", local_id=12)
        invalid_receipts = [
            transfer_message(sender="payer", subtype="3", local_id=11),
            {**valid, "server_id": 0},
            {**valid, "server_id": None},
            {**valid, "local_id": 10},
        ]
        for invalid in invalid_receipts:
            with self.subTest(receipt=invalid):
                gateway = RechargeGateway(None, None, None)
                gateway._read_messages = AsyncMock(side_effect=[
                    ([invalid], {}),
                    ([valid], {}),
                ])
                result = await gateway._wait_receipt(
                    session_id="payer", self_id="bot", transfer_id="transfer-1", after_local_id=10,
                )
                self.assertIs(result, valid)
                self.assertEqual(gateway._read_messages.await_count, 2)

    async def test_missing_receipt_still_stops_receive(self):
        gateway = RechargeGateway(None, None, None)
        gateway._read_messages = AsyncMock(return_value=([], {}))
        with patch.object(recharge_gateway, "RECEIPT_POLL_SECONDS", 0.001):
            with self.assertRaises(RechargeGatewayError):
                await gateway._wait_receipt(
                    session_id="payer",
                    self_id="bot",
                    transfer_id="transfer-1",
                    after_local_id=10,
                )
        self.assertEqual(gateway._read_messages.await_count, 1)

    async def test_receipt_survives_detail_close_failure_with_diagnostics(self):
        message = transfer_message()
        receipt = transfer_message(sender="bot", subtype="3", local_id=11)
        detail_tree = {"role": "root", "children": [{
            "role": "panel",
            "children": [
                {"role": "label", "name": "￥10.01"},
                {"role": "label", "name": "alice"},
                {
                    "role": "button",
                    "name": "确认收款",
                    "bounds": {"x": 10, "y": 10, "w": 80, "h": 30},
                    "states": {"enabled": True},
                },
            ],
        }]}
        main_tree = {"role": "root", "children": [{
            "role": "list item",
            "name": "向机器人转账￥10.01 alice 微信转账",
            "bounds": {"x": 20, "y": 20, "w": 300, "h": 80},
            "states": {"enabled": True},
        }]}
        main_snapshot = WindowSnapshot(
            window={"id": 1, "pid": 42, "rect": [0, 0, 400, 300], "title": "微信"},
            tree={"tree": main_tree},
        )
        detail_snapshot = WindowSnapshot(
            window={"id": 2, "pid": 42, "rect": [0, 0, 400, 300], "title": "微信"},
            tree={"tree": detail_tree},
        )
        completed_snapshot = WindowSnapshot(
            window=detail_snapshot.window,
            tree={"tree": {"role": "root", "children": [{
                "role": "button",
                "name": "关闭",
                "bounds": {"x": 350, "y": 10, "w": 30, "h": 30},
                "states": {"enabled": True},
            }]}},
        )
        clicked = []

        async def click_node(_semantic, _snapshot, node):
            clicked.append(node.name)
            if node.name == "关闭":
                raise RuntimeError("close click failed")
            return {"ok": True}

        native = AsyncMock()
        native.query.return_value = {
            "self_username": "bot",
            "username": "payer",
            "display_name": "payer",
            "messages": [message],
        }
        client = SimpleNamespace(
            act=AsyncMock(return_value={"ok": True}),
            screenshot_current_wechat=AsyncMock(return_value=(1, b"image")),
            _request_json=AsyncMock(return_value={}),
        )
        control = SimpleNamespace(
            pending=False,
            navigate=AsyncMock(return_value=SimpleNamespace(window_id=1)),
        )
        bridge = SimpleNamespace(
            manual_until=0,
            desktop_control=control,
            _listener=None,
            _client=lambda: client,
        )
        watches = SimpleNamespace(matching=MagicMock(return_value={"payer": "payer"}))
        gateway = RechargeGateway(bridge, native, watches)
        gateway._wait_detail = AsyncMock(return_value=(detail_snapshot, None))
        gateway._detail_snapshot = AsyncMock(side_effect=[detail_snapshot, completed_snapshot])
        gateway._wait_receipt = AsyncMock(return_value=receipt)

        with (
            patch.object(recharge_gateway.SemanticDesktop, "snapshot", return_value=main_snapshot),
            patch.object(recharge_gateway.SemanticDesktop, "click_node", new=click_node),
            patch.object(recharge_gateway, "_card_point", return_value=[100, 100]),
            patch.object(
                recharge_gateway,
                "parse_snapshot",
                return_value=SimpleNamespace(target_verified=True, draft=False, send_enabled=False),
            ),
        ):
            result = await gateway.receive(message, session_id="payer", self_id="bot")

        self.assertEqual(result["evidence"], "native-transfer-received")
        self.assertEqual(result["receipt_message_id"], receipt["id"])
        self.assertEqual(result["detail_cleanup"], {
            "target": "transfer_detail",
            "detail_window_id": 2,
            "status": "failed",
            "error_type": "RuntimeError",
            "error": "close click failed",
        })
        self.assertEqual(clicked, ["确认收款", "关闭"])
        self.assertEqual(native.query.await_count, 2)
        self.assertEqual(
            [call.args[:1] for call in native.query.await_args_list],
            [("messages",), ("messages",)],
        )
        gateway._wait_receipt.assert_awaited_once_with(
            session_id="payer",
            self_id="bot",
            transfer_id="transfer-1",
            after_local_id=10,
        )

    def test_same_amount_memo_from_different_payers_is_ambiguous(self):
        with self.assertRaises(RechargeGatewayError):
            _unique_unclaimed(
                [transfer_message(), transfer_message(sender="another-payer", local_id=11)],
                transfer_id="transfer-1", payer="payer", receiver="bot", amount="￥10.01", memo="alice",
            )

    def test_old_received_card_does_not_block_next_same_amount_transfer(self):
        old = transfer_message()
        receipt = transfer_message(sender="bot", subtype="3", local_id=11)
        current = transfer_message(local_id=12)
        current["app_message"]["transfer"]["transferid"] = "transfer-2"
        found = _unique_unclaimed(
            [old, receipt, current], transfer_id="transfer-2", payer="payer",
            receiver="bot", amount="￥10.01", memo="alice",
        )
        self.assertIs(found, current)

    def test_memo_substring_does_not_match_another_account(self):
        root = {"name": "", "role": "list item", "children": [
            {"role": "label", "name": "￥10.01"},
            {"role": "label", "name": "alice-other"},
        ]}
        self.assertFalse(_contains_transfer_text(root, "￥10.01", "alice"))
        root["children"][1]["name"] = "alice"
        self.assertTrue(_contains_transfer_text(root, "￥10.01", "alice"))
        composite = {"role": "list item", "name": "向机器人转账￥10.01 alice 微信转账"}
        self.assertTrue(_contains_transfer_text(composite, "￥10.01", "alice"))
        composite["name"] = "向机器人转账￥10.01 alice-other 微信转账"
        self.assertFalse(_contains_transfer_text(composite, "￥10.01", "alice"))
