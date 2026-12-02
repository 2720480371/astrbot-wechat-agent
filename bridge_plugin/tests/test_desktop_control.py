from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop_control import DesktopControl
from listener_runtime import Waiting
from ui_snapshot import UISnapshot
from wechat_config import TARGET


REQUEST_ID = "00000000-0000-4000-8000-000000000001"
SECOND_REQUEST_ID = "00000000-0000-4000-8000-000000000002"


class FakeNative:
    def __init__(self) -> None:
        self.display_name = "测试联系人"
        self.username = "wxid_test"
        self.self_username = "wxid_self"
        self.messages = [
            {
                "local_id": 1,
                "direction": "incoming",
                "type": 1,
                "text": "历史消息",
            }
        ]
        self.queries: list[dict] = []
        self.next_local_id = 2

    async def query(self, method: str, **arguments):
        self.queries.append({"method": method, **arguments})
        return {
            "display_name": self.display_name,
            "username": self.username,
            "self_username": self.self_username,
            "messages": [dict(message) for message in self.messages],
        }

    def append_message(
        self,
        text: str,
        *,
        direction: str = "outgoing",
        server_id: str | None = "server-1",
    ) -> dict:
        message = {
            "local_id": self.next_local_id,
            "direction": direction,
            "type": 1,
            "text": text,
        }
        self.next_local_id += 1
        if server_id is not None:
            message["server_id"] = server_id
        self.messages.append(message)
        return message


class FakeClient:
    def __init__(self, native: FakeNative) -> None:
        self.native = native
        self.draft = ""
        self.actions: list[tuple[str, dict]] = []
        self.emit_on_send: dict | None = None
        self.emissions_by_text: dict[str, dict] = {}
        self.type_started = asyncio.Event()
        self.release_type: asyncio.Event | None = None

    async def act(self, action: str, arguments: dict):
        self.actions.append((action, arguments))
        if action == "type":
            self.draft = arguments["text"]
            self.type_started.set()
            if self.release_type is not None:
                await self.release_type.wait()
        elif action == "key":
            emission = self.emissions_by_text.get(self.draft, self.emit_on_send)
            if emission is not None:
                self.native.append_message(**emission)
            self.draft = ""
        return {"failed": False}


class DesktopControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.native = FakeNative()
        self.client = FakeClient(self.native)
        self.plugin = SimpleNamespace(
            _operation_lock=asyncio.Lock(),
            _client=lambda: self.client,
            _listener=None,
        )
        self.control = DesktopControl(
            self.plugin,
            self.native,
            Path(self.temp.name),
        )

        async def navigate(client, target):
            return self.visible_snapshot()

        async def snapshot(client, target):
            return self.visible_snapshot()

        self.control.navigate = mock.AsyncMock(side_effect=navigate)
        self.control.snapshot = mock.AsyncMock(side_effect=snapshot)

    def visible_snapshot(self) -> UISnapshot:
        return UISnapshot(
            window_id=8,
            target_verified=True,
            messages=[],
            draft=self.client.draft,
            send_enabled=bool(self.client.draft),
            input_point=(900, 450),
            target_row_point=None,
        )

    def action_count(self, name: str) -> int:
        return sum(action == name for action, _ in self.client.actions)

    async def test_same_request_id_replay_does_not_repeat_desktop_input(self):
        self.client.emit_on_send = {
            "text": "收到",
            "direction": "outgoing",
            "server_id": "server-1",
        }

        first = await self.control.send_text(REQUEST_ID, "目标", "收到")
        replay = await self.control.send_text(REQUEST_ID, "目标", "收到")

        self.assertEqual(first, replay)
        self.assertEqual(first["phase"], "confirmed")
        self.assertEqual(first["message"]["server_id"], "server-1")
        persisted = json.loads(
            (Path(self.temp.name) / "agent-outbox.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            persisted[REQUEST_ID]["self_username"],
            self.native.self_username,
        )
        self.assertEqual(
            first["delivery"],
            "local-database-server-id-recorded",
        )
        self.assertEqual(self.action_count("type"), 1)
        self.assertEqual(self.action_count("key"), 1)

    async def test_same_request_id_with_different_content_is_rejected(self):
        self.client.emit_on_send = {"text": "第一条", "server_id": "server-1"}
        await self.control.send_text(REQUEST_ID, "目标", "第一条")
        actions_before = list(self.client.actions)

        with self.assertRaisesRegex(ValueError, "request_id 已用于另一条消息"):
            await self.control.send_text(REQUEST_ID, "目标", "第二条")

        self.assertEqual(self.client.actions, actions_before)
        self.assertEqual(self.action_count("type"), 1)
        self.assertEqual(self.action_count("key"), 1)

    async def test_concurrent_sends_share_the_operation_lock(self):
        self.client.release_type = asyncio.Event()
        self.client.emissions_by_text = {
            "第一条": {"text": "第一条", "server_id": "server-1"},
            "第二条": {"text": "第二条", "server_id": "server-2"},
        }
        first_task = asyncio.create_task(
            self.control.send_text(REQUEST_ID, "目标", "第一条")
        )
        await self.client.type_started.wait()

        async def send_second():
            return await self.control.send_text(
                SECOND_REQUEST_ID,
                "目标",
                "第二条",
            )

        second_task = asyncio.create_task(send_second())
        await asyncio.sleep(0)
        self.assertEqual(len(self.native.queries), 1)
        self.assertFalse(second_task.done())

        self.client.release_type.set()
        first, second = await asyncio.gather(first_task, second_task)

        self.assertEqual(first["message"]["text"], "第一条")
        self.assertEqual(second["message"]["text"], "第二条")
        self.assertEqual(
            [action for action, _ in self.client.actions],
            ["click", "type", "key", "click", "type", "key"],
        )

    async def test_same_text_incoming_message_cannot_confirm_send(self):
        record = {
            "username": self.native.username,
            "self_username": self.native.self_username,
            "text": "收到",
            "before_local_id": 1,
        }
        self.native.append_message(
            "收到",
            direction="incoming",
            server_id="incoming-server-id",
        )

        self.assertIsNone(await self.control._find_confirmation(record))

    async def test_new_outgoing_message_with_server_id_confirms(self):
        self.native.append_message(
            "收到",
            direction="outgoing",
            server_id="server-42",
        )
        self.control.records[REQUEST_ID] = {
            "phase": "submitted_unknown",
            "fingerprint": "unused-before-confirmation",
            "target": "目标",
            "username": self.native.username,
            "self_username": self.native.self_username,
            "text": "收到",
            "before_local_id": 1,
            "window_id": 8,
            "created_at": 0,
        }
        self.control.persist()

        result = await self.control.reconcile(REQUEST_ID)

        self.assertEqual(result["phase"], "confirmed")
        self.assertEqual(result["message"]["server_id"], "server-42")
        self.assertEqual(
            result["delivery"],
            "local-database-server-id-recorded",
        )

    async def test_same_text_under_different_self_account_is_not_confirmed(self) -> None:
        self.native.append_message("收到", server_id="new-account-server-id")
        self.control.records[REQUEST_ID] = {
            "phase": "submitted_unknown",
            "fingerprint": "unused-before-confirmation",
            "target": "目标",
            "username": self.native.username,
            "self_username": "wxid_previous_account",
            "text": "收到",
            "before_local_id": 1,
            "window_id": 8,
            "created_at": 0,
        }

        result = await self.control.reconcile(REQUEST_ID)

        self.assertEqual(result["phase"], "submitted_unknown")
        self.assertIsNone(result["message"])

    async def test_legacy_pending_record_without_identity_is_not_confirmed(self) -> None:
        self.native.append_message("收到", server_id="new-server-id")
        self.control.records[REQUEST_ID] = {
            "phase": "submitted_unknown",
            "fingerprint": "unused-before-confirmation",
            "target": "目标",
            "username": self.native.username,
            "text": "收到",
            "before_local_id": 1,
            "window_id": 8,
            "created_at": 0,
        }

        result = await self.control.reconcile(REQUEST_ID)

        self.assertEqual(result["phase"], "submitted_unknown")
        self.assertIsNone(result["message"])

    async def test_confirmed_legacy_record_returns_without_identity_check(self) -> None:
        message = {"local_id": 2, "direction": "outgoing", "text": "收到"}
        self.control.records[REQUEST_ID] = {
            "phase": "confirmed",
            "fingerprint": "legacy-fingerprint",
            "target": "目标",
            "username": self.native.username,
            "text": "收到",
            "before_local_id": 1,
            "message": message,
            "created_at": 0,
        }

        result = await self.control.reconcile(REQUEST_ID)

        self.assertEqual(result["phase"], "confirmed")
        self.assertEqual(result["message"], message)
        self.assertEqual(self.native.queries, [])

    async def test_restart_keeps_unknown_send_and_blocks_resend(self):
        with mock.patch(
            "desktop_control.time.monotonic",
            side_effect=[0.0, 6.0],
        ):
            with self.assertRaisesRegex(Waiting, "禁止重发"):
                await self.control.send_text(REQUEST_ID, "目标", "收到")

        persisted = json.loads(
            (Path(self.temp.name) / "agent-outbox.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(persisted[REQUEST_ID]["phase"], "submitted_unknown")

        restarted_native = FakeNative()
        restarted_client = FakeClient(restarted_native)
        restarted_plugin = SimpleNamespace(
            _operation_lock=asyncio.Lock(),
            _client=lambda: restarted_client,
            _listener=None,
        )
        restarted = DesktopControl(
            restarted_plugin,
            restarted_native,
            Path(self.temp.name),
        )
        self.assertTrue(restarted.pending)

        replay = await restarted.send_text(REQUEST_ID, "目标", "收到")
        self.assertEqual(replay["phase"], "submitted_unknown")
        with self.assertRaisesRegex(Waiting, "存在未核对发送"):
            await restarted.send_text(SECOND_REQUEST_ID, "目标", "重发")
        self.assertEqual(restarted_client.actions, [])

    async def test_admin_closed_unknown_survives_restart_without_replay_and_allows_new_send(self):
        with mock.patch("desktop_control.time.monotonic", side_effect=[0.0, 6.0]):
            with self.assertRaisesRegex(Waiting, "禁止重发"):
                await self.control.send_text(REQUEST_ID, "目标", "收到")

        self.control.records[REQUEST_ID].update(
            phase="closed_unknown", closure_reason="管理员核对后放弃旧回复，结果不明，禁止重发",
        )
        self.control.persist()
        restarted = DesktopControl(self.plugin, self.native, Path(self.temp.name))
        restarted.navigate = self.control.navigate
        restarted.snapshot = self.control.snapshot
        self.assertFalse(restarted.pending)
        actions_before = list(self.client.actions)
        replay = await restarted.send_text(REQUEST_ID, "目标", "收到")
        self.assertEqual(replay["phase"], "closed_unknown")
        self.assertEqual(replay["delivery"], "unknown")
        self.assertEqual(self.client.actions, actions_before)
        self.assertEqual((await restarted.reconcile(REQUEST_ID))["phase"], "closed_unknown")

        self.client.emit_on_send = {"text": "新的通知", "server_id": "new-server-id"}
        result = await restarted.send_text(SECOND_REQUEST_ID, "目标", "新的通知")
        self.assertEqual(result["phase"], "confirmed")
        self.assertEqual(restarted.records[REQUEST_ID]["phase"], "closed_unknown")

        self.native.append_message("收到", server_id="late-server-id")
        late = await restarted.reconcile(REQUEST_ID)
        self.assertEqual(late["phase"], "confirmed")
        self.assertEqual(late["message"]["server_id"], "late-server-id")

    async def test_cancel_armed_releases_pending_without_sending_or_clearing_draft(self):
        self.client.draft = "未提交的正文"
        self.control.records[REQUEST_ID] = {
            "phase": "armed", "target": "目标", "username": self.native.username,
            "self_username": self.native.self_username,
            "text": self.client.draft, "before_local_id": 1,
        }
        result = await self.control.cancel_unsubmitted(REQUEST_ID)
        self.assertEqual(result["phase"], "cancelled_not_submitted")
        self.assertFalse(self.control.pending)
        self.assertEqual(self.client.draft, "未提交的正文")
        self.assertEqual(self.client.actions, [])
        self.control.records[REQUEST_ID]["phase"] = "submitted_unknown"
        with self.assertRaises(ValueError):
            await self.control.cancel_unsubmitted(REQUEST_ID)

    async def test_automatic_send_rechecks_manual_yield_inside_lock(self):
        config = Path(self.temp.name) / "listener.json"
        config.write_text(json.dumps({"target": TARGET, "enabled": True}), encoding="utf-8")
        self.plugin._listener = SimpleNamespace(config_path=config, manual_until=float("inf"))
        with self.assertRaises(Waiting):
            await self.control.send_text(REQUEST_ID, "目标", "暂不发送", automatic=True)
        self.assertFalse(self.control.records)
        self.assertFalse(self.client.actions)

    def test_moment_body_prefix_does_not_select_a_different_longer_post(self):
        self.assertFalse(self.control._row_matches_moment("好友 今天很开心 包含1张图片 8天前 ", "好友", "今天"))
        self.assertFalse(self.control._row_matches_moment("好友 今天 开心 包含1张图片 8天前 ", "好友", "今天"))
        self.assertTrue(self.control._row_matches_moment("好友 今天 包含1张图片 8天前 ", "好友", "今天"))
        self.assertFalse(self.control._row_matches_moment("其他人 今天 包含1张图片 8天前 ", "好友", "今天"))

    async def test_unassociated_photo_error_does_not_finalize_or_release_unknown_post(self):
        record = {"kind": "moment", "phase": "submitted_unknown", "target": "朋友圈",
                  "created_at": 100.1, "before_error_id": 1}
        self.control.records[REQUEST_ID] = record
        self.native.sns_errors = mock.AsyncMock(return_value={"errors": [
            {"local_id": 2, "created_at": 101, "error_type": 7, "tid": "0"},
        ]})
        self.assertTrue(await self.control._check_moment_failure(record))
        self.assertEqual(record["phase"], "submitted_unknown")
        self.assertTrue(self.control.pending)
        self.assertEqual(record["observed_errors"][0]["association"], "unproven-no-request-id")
        self.assertEqual(self.control.result(REQUEST_ID, record)["delivery"], "unknown")

    async def test_old_signed_moment_id_is_not_misidentified_as_new_after_upgrade(self):
        record = {"kind": "moment", "self_username": "wxid_self", "username": "wxid_self",
                  "before_tids": ["-2"], "text": "同一条旧朋友圈"}
        self.native.query = mock.AsyncMock(side_effect=[
            {"self_username": "wxid_self"},
            {"moments": [{"tid": "18446744073709551614", "user_name": "wxid_self",
                          "content": "<TimelineObject><contentDesc>同一条旧朋友圈</contentDesc></TimelineObject>"}]},
        ])
        self.assertIsNone(await self.control._find_confirmation(record))


if __name__ == "__main__":
    unittest.main()
