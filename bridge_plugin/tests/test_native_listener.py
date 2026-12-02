from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from listener_runtime import TARGET, Waiting
from native_listener import NativeListener


REQUEST_ID = "00000000-0000-4000-8000-000000000001"


class FakeNative:
    def __init__(self) -> None:
        self.self_username = "wxid_self"
        self.username = "wxid_friend"
        self.display_name = "测试联系人"
        self.messages: list[dict] = []
        self.queries: list[dict] = []

    async def query(self, method: str, **arguments):
        self.queries.append({"method": method, **arguments})
        return {
            "self_username": self.self_username,
            "username": self.username,
            "display_name": self.display_name,
            "messages": [dict(message) for message in self.messages],
        }

    def append_message(
        self,
        text: str,
        *,
        direction: str,
        message_type: int = 1,
        local_id: int | None = None,
    ) -> dict:
        if local_id is None:
            local_id = max(
                (message["local_id"] for message in self.messages),
                default=0,
            ) + 1
        message = {
            "id": f"message-{local_id}",
            "local_id": local_id,
            "direction": direction,
            "type": message_type,
            "text": text,
        }
        self.messages.append(message)
        return message


class FakeControl:
    def __init__(self, native: FakeNative) -> None:
        self.native = native
        self.records: dict[str, dict] = {}
        self.send_calls: list[tuple[str, str, str]] = []

    @property
    def pending(self) -> bool:
        return any(record["phase"] != "confirmed" for record in self.records.values())

    async def send_text(self, request_id: str, target: str, text: str, *, automatic=False) -> dict:
        self.send_calls.append((request_id, target, text))
        message = self.native.append_message(text, direction="outgoing")
        self.records[request_id] = {"phase": "confirmed", "message": message}
        return {
            "request_id": request_id,
            "phase": "confirmed",
            "target": target,
            "message": message,
            "delivery": "local-database-server-id-recorded",
        }


class FakePersonaManager:
    async def get_persona(self, name: str):
        return SimpleNamespace(system_prompt=f"{name}的系统提示")


class FakeContext:
    def __init__(self) -> None:
        self.persona_manager = FakePersonaManager()
        self.model_calls: list[dict] = []
        self.model_reply = "收到"
        self.on_model = None

    async def llm_generate(self, **arguments):
        self.model_calls.append(arguments)
        if self.on_model is not None:
            await self.on_model()
        return SimpleNamespace(completion_text=self.model_reply)

    def get_config(self) -> dict:
        return {
            "agent_runner": {
                "config": {
                    "model": {
                        "provider_id": "fake-provider",
                    },
                },
            },
        }


class FakePlugin:
    def __init__(self, native: FakeNative, control: FakeControl) -> None:
        self._native = native
        self._control = control
        self._operation_lock = asyncio.Lock()
        self.context = FakeContext()
        self.logger = logging.getLogger("native-listener-test")
        self._listener = None
        self.client_calls = 0

    def _client(self):
        self.client_calls += 1
        raise AssertionError("纯文字监听不得访问桌面控制客户端")


class NativeListenerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.native = FakeNative()
        self.control = FakeControl(self.native)
        self.plugin = FakePlugin(self.native, self.control)

    def make_listener(self) -> NativeListener:
        listener = NativeListener(self.plugin, self.directory)
        listener.set_enabled(True)
        listener.screenshot_window = mock.AsyncMock(
            side_effect=AssertionError("纯文字监听不得截图"),
        )
        self.plugin._listener = listener
        return listener

    def write_cursor(
        self,
        local_id: int,
        *,
        request_id: str | None = None,
        batch_end: int | None = None,
    ) -> None:
        cursor = {
            "identity": [self.native.self_username, self.native.username],
            "local_id": local_id,
        }
        if request_id is not None:
            cursor["request_id"] = request_id
        if batch_end is not None:
            cursor["batch_end"] = batch_end
        (self.directory / "native-cursor.json").write_text(
            json.dumps(cursor, ensure_ascii=False),
            encoding="utf-8",
        )

    def prompt_payload(self, index: int) -> dict:
        prompt = self.plugin.context.model_calls[index]["prompt"]
        return json.loads(prompt.split("\n", 1)[1])

    async def test_text_incoming_avoids_vision_and_own_outgoing_skips_model(self) -> None:
        self.write_cursor(10)
        self.native.append_message("旧消息", direction="incoming", local_id=10)
        self.native.append_message("你好", direction="incoming", local_id=11)
        listener = self.make_listener()

        await listener.tick()

        self.assertEqual(len(self.plugin.context.model_calls), 1)
        self.assertNotIn("image_urls", self.plugin.context.model_calls[0])
        self.assertEqual(listener.screenshot_window.await_count, 0)
        self.assertEqual(self.plugin.client_calls, 0)
        self.assertEqual(listener.status["last_model_kind"], "text")
        self.assertEqual(len(self.control.send_calls), 1)
        self.assertEqual(self.control.send_calls[0][1], TARGET)
        self.assertEqual(self.control.send_calls[0][2], "收到")
        self.assertIn(f"“{TARGET}”", self.plugin.context.model_calls[0]["prompt"])
        self.assertEqual(listener.report()["text_uses_vision"], False)

        cursor = json.loads(listener.cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(cursor["local_id"], 11)
        self.assertNotIn("request_id", cursor)
        self.assertNotIn("batch_end", cursor)

        await listener.tick()

        self.assertEqual(len(self.plugin.context.model_calls), 1)
        self.assertEqual(len(self.control.send_calls), 1)
        cursor = json.loads(listener.cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(cursor["local_id"], 12)
        self.assertEqual(listener.screenshot_window.await_count, 0)

    async def test_first_seed_does_not_replay_visible_history(self) -> None:
        self.native.append_message("历史入站", direction="incoming")
        self.native.append_message("历史出站", direction="outgoing")
        listener = self.make_listener()

        await listener.tick()

        self.assertEqual(self.plugin.context.model_calls, [])
        self.assertEqual(self.control.send_calls, [])
        cursor = json.loads(listener.cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(cursor["local_id"], 2)

        self.native.append_message("新消息", direction="incoming")
        await listener.tick()

        self.assertEqual(len(self.plugin.context.model_calls), 1)
        self.assertEqual(
            [message["local_id"] for message in self.prompt_payload(0)["incoming"]],
            [3],
        )
        self.assertEqual(listener.screenshot_window.await_count, 0)

    async def test_message_during_model_call_is_left_for_next_batch(self) -> None:
        self.write_cursor(10)
        self.native.append_message("旧消息", direction="outgoing", local_id=10)
        self.native.append_message("第一批", direction="incoming", local_id=11)
        listener = self.make_listener()
        self.plugin.context.model_reply = "第一批回复"

        async def append_during_model() -> None:
            if len(self.plugin.context.model_calls) == 1:
                self.native.append_message("模型期间到达", direction="incoming")

        self.plugin.context.on_model = append_during_model
        await listener.tick()

        cursor = json.loads(listener.cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(cursor["local_id"], 11)

        await listener.tick()

        self.assertEqual(len(self.plugin.context.model_calls), 2)
        self.assertEqual(
            [message["local_id"] for message in self.prompt_payload(1)["incoming"]],
            [12],
        )
        self.assertEqual(self.prompt_payload(1)["incoming"][0]["text"], "模型期间到达")
        self.assertEqual(listener.screenshot_window.await_count, 0)

    async def test_pause_during_model_call_sends_nothing_and_keeps_cursor(self) -> None:
        self.write_cursor(10)
        self.native.append_message("旧消息", direction="incoming", local_id=10)
        self.native.append_message("待回复", direction="incoming", local_id=11)
        listener = self.make_listener()

        async def pause_listener() -> None:
            listener.set_enabled(False)

        self.plugin.context.on_model = pause_listener

        with self.assertRaisesRegex(Waiting, "暂停"):
            await listener.tick()

        self.assertEqual(len(self.plugin.context.model_calls), 1)
        self.assertEqual(self.control.send_calls, [])
        self.assertEqual(listener.screenshot_window.await_count, 0)
        cursor = json.loads(listener.cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(cursor["local_id"], 10)
        self.assertNotIn("request_id", cursor)

    async def test_restart_confirmed_request_advances_cursor_without_model(self) -> None:
        self.write_cursor(10, request_id=REQUEST_ID, batch_end=11)
        self.native.append_message("旧消息", direction="incoming", local_id=10)
        self.native.append_message("已处理", direction="incoming", local_id=11)
        self.control.records[REQUEST_ID] = {
            "phase": "confirmed",
            "message": {"local_id": 12, "direction": "outgoing"},
        }
        listener = self.make_listener()

        await listener.tick()

        self.assertEqual(self.plugin.context.model_calls, [])
        self.assertEqual(self.control.send_calls, [])
        self.assertEqual(listener.screenshot_window.await_count, 0)
        cursor = json.loads(listener.cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(cursor["local_id"], 11)
        self.assertNotIn("request_id", cursor)
        self.assertNotIn("batch_end", cursor)

    async def test_restart_unknown_request_stays_paused_without_replay(self) -> None:
        self.write_cursor(10, request_id=REQUEST_ID, batch_end=11)
        self.native.append_message("旧消息", direction="incoming", local_id=10)
        self.native.append_message("发送结果未知", direction="incoming", local_id=11)
        self.control.records[REQUEST_ID] = {
            "phase": "submitted_unknown",
            "message": None,
        }
        listener = self.make_listener()

        await listener.tick()
        await listener.tick()

        self.assertEqual(self.plugin.context.model_calls, [])
        self.assertEqual(self.control.send_calls, [])
        self.assertEqual(self.native.queries, [])
        self.assertEqual(listener.screenshot_window.await_count, 0)
        self.assertEqual(listener.status["phase"], "needs_attention")
        self.assertFalse(listener.report()["enabled"])
        cursor = json.loads(listener.cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(cursor["local_id"], 10)
        self.assertEqual(cursor["request_id"], REQUEST_ID)
        self.assertEqual(cursor["batch_end"], 11)
        self.assertEqual(
            self.control.records[REQUEST_ID]["phase"],
            "submitted_unknown",
        )


if __name__ == "__main__":
    unittest.main()
