from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _astrbot_stub import ensure_astrbot_stubs  # noqa: E402

ensure_astrbot_stubs()

from astrbot.api.event import MessageChain  # noqa: E402
from astrbot.api.message_components import Plain  # noqa: E402
from astrbot.api.platform import AstrBotMessage, MessageType, PlatformMetadata  # noqa: E402
from desktop_control import DesktopControl  # noqa: E402
from listener_runtime import Waiting  # noqa: E402
from native_client import NativeSendUnavailable  # noqa: E402
from runtime_bridge import RuntimeBridge  # noqa: E402
from send_queue import SendQueue  # noqa: E402
from wechat_platform_event import (  # noqa: E402
    WeChatDesktopMessageEvent,
    extract_stream_flush_chunk,
)


class _FakeNativeWithSend:
    supports_native_send = True

    def __init__(self) -> None:
        self.messages = [
            {"local_id": 10, "direction": "incoming", "type": 1, "text": "hi"}
        ]
        self.next_id = 11
        self.send_calls: list[tuple[str, str]] = []
        self.mode = "ok"

    async def query(self, method: str, **arguments) -> dict:
        return {
            "display_name": "示例联系人",
            "username": "wxid_owner",
            "self_username": "wxid_self",
            "messages": list(self.messages),
        }

    async def send_text(self, target: str, text: str) -> dict:
        self.send_calls.append((target, text))
        if self.mode == "pre_send_fail":
            raise NativeSendUnavailable("ContactNotFound: not found", dispatched=False)
        if self.mode == "timeout_sent":
            # Message actually arrived in DB even though RPC timed out
            self.messages.append(
                {
                    "local_id": self.next_id,
                    "direction": "outgoing",
                    "type": 1,
                    "text": text,
                    "server_id": "srv-timeout-ok",
                }
            )
            self.next_id += 1
            raise NativeSendUnavailable("NativeSendTimeout: wait", dispatched=True)
        if self.mode == "timeout_unrecorded":
            raise NativeSendUnavailable("NativeSendTimeout: unknown", dispatched=True)

        self.messages.append(
            {
                "local_id": self.next_id,
                "direction": "outgoing",
                "type": 1,
                "text": text,
                "server_id": f"srv-{self.next_id}",
            }
        )
        self.next_id += 1
        return {"ok": True, "dispatched": True, "transport": "native_executor", "elapsed_ms": 18.2}


class DesktopControlNativeSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name)
        self._orig_env = os.environ.copy()
        RuntimeBridge.reset_for_tests()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        RuntimeBridge.reset_for_tests()
        self.temp.cleanup()

    def _make_control(self, native: _FakeNativeWithSend) -> tuple[DesktopControl, mock.Mock]:
        bridge = RuntimeBridge.instance()
        bridge.data_dir = self.data_dir
        pelorus_factory = mock.Mock()
        bridge._plugin = SimpleNamespace(_listener=None, _client=pelorus_factory)
        control = DesktopControl(bridge, native, self.data_dir)
        return control, pelorus_factory

    async def test_native_send_skips_pelorus_completely_and_confirms_in_wcdb(self) -> None:
        os.environ["WECHAT_SEND_TRANSPORT"] = "native"
        native = _FakeNativeWithSend()
        control, pelorus_factory = self._make_control(native)

        res = await control.send_text(
            "00000000-0000-4000-8000-000000000001",
            "wxid_owner",
            "原生直发\n第二行 🚀",
            automatic=True,
            bypass_legacy_listener_check=True,
        )
        self.assertEqual(res["phase"], "confirmed")
        self.assertEqual(res["transport"], "native_executor")
        self.assertEqual(res["message"]["server_id"], "srv-11")
        self.assertEqual(native.send_calls, [("wxid_owner", "原生直发\n第二行 🚀")])
        pelorus_factory.assert_not_called()

    async def test_native_mode_fails_closed_without_ui_on_error(self) -> None:
        os.environ["WECHAT_SEND_TRANSPORT"] = "native"
        native = _FakeNativeWithSend()
        control, pelorus_factory = self._make_control(native)

        # 1. Pre-send error -> cancelled_not_submitted cleanly
        native.mode = "pre_send_fail"
        req1 = "00000000-0000-4000-8000-000000000002"
        with self.assertRaises(Waiting):
            await control.send_text(req1, "wxid_owner", "fail", automatic=True, bypass_legacy_listener_check=True)
        self.assertEqual(control.records[req1]["phase"], "cancelled_not_submitted")
        self.assertFalse(control.pending)
        pelorus_factory.assert_not_called()

        # 2. Ambiguous dispatched=True where message DID reach WCDB -> recovers to confirmed!
        native.mode = "timeout_sent"
        req2 = "00000000-0000-4000-8000-000000000003"
        res2 = await control.send_text(req2, "wxid_owner", "recovered", automatic=True, bypass_legacy_listener_check=True)
        self.assertEqual(res2["phase"], "confirmed")
        self.assertEqual(res2["message"]["server_id"], "srv-timeout-ok")
        pelorus_factory.assert_not_called()

        # 3. Ambiguous dispatched=True unrecorded -> remains submitted_unknown (blocks resend)
        native.mode = "timeout_unrecorded"
        req3 = "00000000-0000-4000-8000-000000000004"
        with mock.patch("desktop_control.time.monotonic", side_effect=[0.0, 0.0, 10.0]):
            with self.assertRaisesRegex(Waiting, "禁止重发"):
                await control.send_text(req3, "wxid_owner", "ambiguous", automatic=True, bypass_legacy_listener_check=True)
        self.assertEqual(control.records[req3]["phase"], "submitted_unknown")
        self.assertTrue(control.pending)
        pelorus_factory.assert_not_called()


class IncrementalStreamingTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_stream_flush_chunk_rules(self) -> None:
        # Hold short buffer
        chunk, rest = extract_stream_flush_chunk("你好", first_chunk=True)
        self.assertEqual((chunk, rest), ("", "你好"))

        # Hold pure JSON
        chunk, rest = extract_stream_flush_chunk('{"a": 1}\n\n', first_chunk=True)
        self.assertEqual((chunk, rest), ("", '{"a": 1}\n\n'))

        # Hold incomplete code fence
        chunk, rest = extract_stream_flush_chunk("```python\nprint(1)\n\n", first_chunk=True)
        self.assertEqual(chunk, "")

        # Flush paragraph break >= 12 trimmed chars
        chunk, rest = extract_stream_flush_chunk("📊 系统状态全部正常，均在线。\n\nSub2API共有", first_chunk=True)
        self.assertEqual(chunk, "📊 系统状态全部正常，均在线。\n\n")
        self.assertEqual(rest, "Sub2API共有")

        # Flush long sentence boundary on first chunk (>= 60 chars)
        long_sent = "这是一条足够长而且语义完整的第一句话用来测试实时分段流式刷新功能，保证首屏秒出不卡顿。" * 2 + "下一句"
        chunk, rest = extract_stream_flush_chunk(long_sent, first_chunk=True)
        self.assertTrue(chunk.endswith("。"))
        self.assertEqual(rest, "下一句")

    async def test_send_streaming_dispatches_first_paragraph_before_generator_ends(self) -> None:
        sent_order: list[str] = []
        first_sent = asyncio.Event()
        release_second = asyncio.Event()

        async def sender(req_id: str, target: str, text: str) -> dict:
            sent_order.append(text)
            if len(sent_order) == 1:
                first_sent.set()
            return {"request_id": req_id, "phase": "confirmed", "text": text}

        queue = SendQueue(
            sender=sender,
            global_rate=100.0,
            global_capacity=100.0,
            session_rate=100.0,
            session_capacity=100.0,
            min_delay=0.0,
            max_delay=0.0,
            rng=lambda a, b: 0.0,
        )
        abm = AstrBotMessage()
        abm.type = MessageType.FRIEND_MESSAGE
        abm.session_id = "wxid_owner"
        abm.message_str = "ping"
        ev = WeChatDesktopMessageEvent(
            "ping",
            abm,
            PlatformMetadata(name="wechat_desktop", description="x", id="wechat_desktop"),
            "wxid_owner",
            send_queue=queue,
            target_username="wxid_owner",
        )

        async def live_stream():
            yield MessageChain([Plain("- **第一段**：系统状态全部正常，所有服务在线。\n\n")])
            await release_second.wait()
            yield MessageChain([Plain("第二段补充完成 ✅")])

        stream_task = asyncio.create_task(ev.send_streaming(live_stream(), use_fallback=True))
        try:
            # First bubble MUST be sent BEFORE live_stream receives release_second!
            await asyncio.wait_for(first_sent.wait(), timeout=2.0)
            self.assertEqual(sent_order, ["• 第一段：系统状态全部正常，所有服务在线。"])
            release_second.set()
            await asyncio.wait_for(stream_task, timeout=2.0)
            self.assertEqual(
                sent_order,
                ["• 第一段：系统状态全部正常，所有服务在线。", "第二段补充完成 ✅"],
            )
        finally:
            await queue.stop()


if __name__ == "__main__":
    unittest.main()
