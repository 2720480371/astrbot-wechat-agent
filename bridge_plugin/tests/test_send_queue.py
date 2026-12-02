from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from desktop_control import DesktopControl  # noqa: E402
from listener_runtime import Waiting, ManualSendDeferred  # noqa: E402
from runtime_bridge import RuntimeBridge  # noqa: E402
from send_queue import (  # noqa: E402
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    SendQueue,
    TokenBucket,
    split_message_chunks,
)
from ui_snapshot import UISnapshot  # noqa: E402
from wechat_config import TARGET  # noqa: E402


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class TokenBucketTests(unittest.TestCase):
    def test_refill_wait_time_and_consume(self) -> None:
        clock = FakeClock(10.0)
        bucket = TokenBucket(rate=0.5, capacity=2.0, clock=clock)
        self.assertEqual(bucket.wait_time(1.0), 0.0)
        self.assertTrue(bucket.consume(1.0))
        self.assertTrue(bucket.consume(1.0))
        self.assertFalse(bucket.consume(1.0))
        self.assertAlmostEqual(bucket.wait_time(1.0), 2.0)
        clock.now += 1.0
        self.assertAlmostEqual(bucket.wait_time(1.0), 1.0)
        clock.now += 1.0
        self.assertEqual(bucket.wait_time(1.0), 0.0)
        self.assertTrue(bucket.consume(1.0))

    def test_invalid_parameters_rejected(self) -> None:
        with self.assertRaises(ValueError):
            TokenBucket(rate=0, capacity=1)
        with self.assertRaises(ValueError):
            TokenBucket(rate=1, capacity=0)
        bucket = TokenBucket(rate=1.0, capacity=1.0)
        with self.assertRaises(ValueError):
            bucket.wait_time(2.0)


class SplitMessageChunksTests(unittest.TestCase):
    def test_splits_cleanly_without_losing_characters(self) -> None:
        para = ("第一句。第二句！\n" * 8) + ("第三段内容 " * 15)
        chunks = split_message_chunks(para, max_chars=45)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(c) <= 45 for c in chunks))
        self.assertTrue(all(c.strip() for c in chunks))
        self.assertEqual("".join(chunks), para)

    def test_hard_splits_long_unbroken_token_without_loss(self) -> None:
        text = "A" * 125
        chunks = split_message_chunks(text, max_chars=50)
        self.assertEqual([len(c) for c in chunks], [50, 50, 25])
        self.assertEqual("".join(chunks), text)

    def test_rejects_empty_or_nul_text(self) -> None:
        for bad in ("", "   \n ", "\x00hello"):
            with self.assertRaises(ValueError):
                split_message_chunks(bad)

    def test_never_emits_whitespace_only_chunks_on_leading_trailing_or_gap_whitespace(self) -> None:
        cases = [
            " " * 1500 + "实际内容",
            "a" * 1495 + "\n" + " " * 10,
            "hello" + " " * 3000 + "world",
            "\n\n" * 800 + "正文片段\n" + "\t " * 800,
        ]
        for payload in cases:
            chunks = split_message_chunks(payload, max_chars=1500)
            self.assertGreaterEqual(len(chunks), 1)
            self.assertTrue(all(len(c) <= 1500 for c in chunks))
            self.assertTrue(all(c.strip() != "" for c in chunks))


class SendQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        RuntimeBridge.reset_for_tests()

    def tearDown(self) -> None:
        RuntimeBridge.reset_for_tests()

    async def test_manual_pause_defers_unsent_request_without_dropping_or_spending_tokens(self) -> None:
        clock = FakeClock()
        attempts = []

        async def sender(req_id, target, text):
            attempts.append((req_id, target, text))
            if len(attempts) == 1:
                raise ManualSendDeferred(clock() + 45)
            return {"phase": "confirmed"}

        queue = SendQueue(sender=sender, clock=clock, sleeper=clock.sleep,
                          min_delay=0, max_delay=0, global_capacity=1, session_capacity=1)
        try:
            reply = await queue.enqueue("wxid_target", "充值结果", request_id="00000000-0000-4000-8000-000000000099")
            self.assertEqual(reply["phase"], "confirmed")
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0], attempts[1])
            self.assertEqual(clock.now, 145)
        finally:
            await queue.stop()

    async def test_unknown_send_failure_is_never_requeued(self) -> None:
        sender = mock.AsyncMock(side_effect=Waiting("已投递但结果不明，禁止重发"))
        queue = SendQueue(sender=sender, min_delay=0, max_delay=0)
        try:
            with self.assertRaisesRegex(Waiting, "结果不明"):
                await queue.enqueue("wxid_target", "充值结果")
            self.assertEqual(sender.await_count, 1)
        finally:
            await queue.stop()

    async def test_priority_ordering_and_fifo_tie_breaking(self) -> None:
        clock = FakeClock()
        sent: list[tuple[str, str, str]] = []

        async def sender(req_id: str, target: str, text: str) -> dict:
            sent.append((req_id, target, text))
            return {"request_id": req_id, "phase": "confirmed", "text": text}

        queue = SendQueue(
            sender=sender,
            global_rate=100.0,
            global_capacity=100.0,
            session_rate=100.0,
            session_capacity=100.0,
            min_delay=1.2,
            max_delay=3.5,
            clock=clock,
            sleeper=clock.sleep,
            rng=lambda a, b: 1.5,
        )
        try:
            f_low = queue.enqueue("wxid_a", "low-1", priority=PRIORITY_LOW)
            f_norm1 = queue.enqueue("wxid_b", "norm-1", priority=PRIORITY_NORMAL)
            f_norm2 = queue.enqueue("wxid_c", "norm-2", priority=PRIORITY_NORMAL)
            f_high = queue.enqueue("wxid_d", "high-1", priority=PRIORITY_HIGH)

            await asyncio.gather(f_low, f_norm1, f_norm2, f_high)
            self.assertEqual(
                [text for _, _, text in sent],
                ["high-1", "norm-1", "norm-2", "low-1"],
            )
            self.assertEqual(clock.sleeps, [1.5, 1.5, 1.5, 1.5])
        finally:
            await queue.stop()

    async def test_per_session_rate_limit_defers_without_blocking_other_sessions(self) -> None:
        clock = FakeClock(0.0)
        sent: list[tuple[float, str, str]] = []

        async def sender(req_id: str, target: str, text: str) -> dict:
            sent.append((clock.now, target, text))
            return {"phase": "confirmed", "text": text}

        queue = SendQueue(
            sender=sender,
            global_rate=10.0,
            global_capacity=10.0,
            session_rate=0.1,
            session_capacity=1.0,
            min_delay=0.0,
            max_delay=0.0,
            clock=clock,
            sleeper=clock.sleep,
            rng=lambda a, b: 0.0,
        )
        try:
            a1 = queue.enqueue("wxid_a", "a-1")
            a2 = queue.enqueue("wxid_a", "a-2")
            b1 = queue.enqueue("wxid_b", "b-1")
            await asyncio.gather(a1, a2, b1)

            # b-1 must execute at t=0.0 without waiting 10s for a-2's depleted session bucket!
            self.assertEqual([(t, tgt, txt) for t, tgt, txt in sent], [
                (0.0, "wxid_a", "a-1"),
                (0.0, "wxid_b", "b-1"),
                (10.0, "wxid_a", "a-2"),
            ])
        finally:
            await queue.stop()

    async def test_human_delay_clamped_and_multi_chunk_deterministic_ids(self) -> None:
        clock = FakeClock(0.0)
        sent: list[tuple[str, str, str]] = []

        async def sender(req_id: str, target: str, text: str) -> dict:
            sent.append((req_id, target, text))
            return {"request_id": req_id, "phase": "confirmed", "text": text}

        queue = SendQueue(
            sender=sender,
            global_rate=10.0,
            global_capacity=10.0,
            session_rate=10.0,
            session_capacity=10.0,
            min_delay=1.2,
            max_delay=3.5,
            max_chunk_chars=10,
            clock=clock,
            sleeper=clock.sleep,
            rng=lambda a, b: 9.9,  # intentionally above max_delay to verify clamping
        )
        try:
            base_id = "00000000-0000-4000-8000-000000000099"
            res = await queue.enqueue("wxid_a", "第一句内容。\n第二句内容。", request_id=base_id)
            self.assertEqual(len(res), 2)
            self.assertEqual(len(sent), 2)
            self.assertNotEqual(sent[0][0], sent[1][0])
            self.assertEqual("".join(item[2] for item in sent), "第一句内容。\n第二句内容。")
            self.assertEqual(clock.sleeps, [3.5, 3.5])
        finally:
            await queue.stop()

    async def test_exception_isolation_and_stop_cancels_pending(self) -> None:
        clock = FakeClock(0.0)

        async def flaky_sender(req_id: str, target: str, text: str) -> dict:
            if text == "boom":
                raise RuntimeError("transient error")
            return {"phase": "confirmed", "text": text}

        queue = SendQueue(
            sender=flaky_sender,
            global_rate=10.0,
            global_capacity=10.0,
            session_rate=10.0,
            session_capacity=10.0,
            min_delay=0.0,
            max_delay=0.0,
            clock=clock,
            sleeper=clock.sleep,
            rng=lambda a, b: 0.0,
        )
        try:
            f_bad = queue.enqueue("wxid_a", "boom")
            f_ok = queue.enqueue("wxid_b", "good")
            with self.assertRaisesRegex(RuntimeError, "transient error"):
                await f_bad
            self.assertEqual((await f_ok)["text"], "good")

            # Whitespace-heavy payloads never dispatch whitespace-only chunks to sender
            sent_chunks: list[str] = []

            async def strict_sender(req_id: str, target: str, text: str) -> dict:
                if not text.strip():
                    raise ValueError("无效的消息正文")
                sent_chunks.append(text)
                return {"phase": "confirmed", "text": text}

            queue.sender = strict_sender
            res_lead = await queue.enqueue("wxid_b", " " * 1500 + "实际内容")
            res_trail = await queue.enqueue("wxid_b", "a" * 1495 + "\n" + " " * 10)
            self.assertEqual(res_lead["text"], "实际内容")
            self.assertIn("a" * 1495, res_trail["text"])
            self.assertTrue(all(c.strip() != "" for c in sent_chunks))

            # Now test stop() cancelling queued futures
            gate = asyncio.Event()

            async def blocking_sender(req_id: str, target: str, text: str) -> dict:
                await gate.wait()
                return {"phase": "confirmed"}

            queue.sender = blocking_sender
            f_blocked = queue.enqueue("wxid_c", "in-flight")
            f_queued = queue.enqueue("wxid_d", "waiting")
            await asyncio.sleep(0)
            await queue.stop()
            self.assertTrue(f_blocked.cancelled())
            self.assertTrue(f_queued.cancelled())
        finally:
            await queue.stop()

    async def test_desktop_control_platform_mode_honors_manual_until_and_pending_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            native = mock.AsyncMock()
            native.query = mock.AsyncMock(
                return_value={
                    "display_name": "测试好友",
                    "username": "wxid_friend",
                    "self_username": "wxid_self",
                    "messages": [{"local_id": 5, "direction": "incoming", "type": 1, "text": "hi"}],
                }
            )
            fake_client = SimpleNamespace(act=mock.AsyncMock(return_value={"failed": False}))
            bridge = RuntimeBridge.instance()
            bridge.data_dir = data_dir
            bridge.adapter_mode = "platform"
            bridge.native_client = native
            plugin = SimpleNamespace(
                _listener=SimpleNamespace(
                    config_path=data_dir / "listener.json",
                    manual_until=0.0,
                    state=SimpleNamespace(pending=None),
                    set_enabled=mock.Mock(),
                ),
                _client=lambda: fake_client,
            )
            # Even with listener enabled=False (platform mode default), bypass_legacy_listener_check=True proceeds
            (data_dir / "listener.json").write_text(
                json.dumps({"target": TARGET, "enabled": False, "interval_seconds": 1}),
                encoding="utf-8",
            )
            bridge._plugin = plugin
            control = DesktopControl(bridge, native, data_dir)
            bridge.desktop_control = control

            snap = UISnapshot(
                window_id=8,
                target_verified=True,
                messages=[],
                draft="",
                send_enabled=False,
                input_point=(900, 450),
                target_row_point=None,
            )

            async def fake_snapshot(client, target):
                # After typing, drafted snapshot has the typed text
                if fake_client.act.await_args_list and fake_client.act.await_args_list[-1].args[0] == "type":
                    return UISnapshot(8, True, [], "你好", True, (900, 450), None)
                return snap

            control.navigate = mock.AsyncMock(return_value=snap)
            control.snapshot = mock.AsyncMock(side_effect=fake_snapshot)

            # 1. Manual yield blocks automatic platform-mode send
            bridge.mark_manual(45.0)
            with self.assertRaises(Waiting):
                await control.send_text(
                    "00000000-0000-4000-8000-000000000101",
                    "wxid_friend",
                    "你好",
                    automatic=True,
                    bypass_legacy_listener_check=True,
                )

            # 2. Clearing manual_until allows platform-mode send even when listener.json enabled=False
            bridge.manual_until = 0.0
            plugin._listener.manual_until = 0.0

            async def send_and_confirm(action, args):
                if action == "key":
                    native.query.return_value["messages"].append(
                        {"local_id": 6, "direction": "outgoing", "type": 1, "text": "你好", "server_id": "srv-6"}
                    )
                return {"failed": False}

            fake_client.act = mock.AsyncMock(side_effect=send_and_confirm)
            queue = SendQueue(
                desktop_control=control,
                global_rate=10.0,
                global_capacity=10.0,
                session_rate=10.0,
                session_capacity=10.0,
                min_delay=0.0,
                max_delay=0.0,
                rng=lambda a, b: 0.0,
            )
            try:
                res = await queue.enqueue("wxid_friend", "你好")
                self.assertEqual(res["phase"], "confirmed")
                self.assertEqual(res["message"]["server_id"], "srv-6")
            finally:
                await queue.stop()

            # 3. Unconfirmed outbox record blocks new sends even with bypass_legacy_listener_check=True
            control.records["00000000-0000-4000-8000-000000000202"] = {
                "phase": "submitted_unknown",
                "target": "wxid_friend",
            }
            with self.assertRaisesRegex(Waiting, "存在未核对发送"):
                await control.send_text(
                    "00000000-0000-4000-8000-000000000303",
                    "wxid_friend",
                    "禁止重发",
                    automatic=True,
                    bypass_legacy_listener_check=True,
                )

    async def test_init_validates_max_chunk_chars_and_external_cancel_before_during_delay(self) -> None:
        for bad_chunk in (0, -5, True, False, 1.5):
            with self.assertRaises(ValueError):
                SendQueue(max_chunk_chars=bad_chunk)  # type: ignore[arg-type]

        sent: list[tuple[str, str]] = []
        delay_started = asyncio.Event()
        release_delay = asyncio.Event()

        async def slow_sleeper(delay: float) -> None:
            delay_started.set()
            await release_delay.wait()

        async def fake_sender(req_id: str, target: str, text: str) -> dict:
            sent.append((target, text))
            return {"request_id": req_id, "phase": "confirmed"}

        queue = SendQueue(
            sender=fake_sender,
            global_rate=100.0,
            global_capacity=100.0,
            session_rate=100.0,
            session_capacity=100.0,
            min_delay=1.0,
            max_delay=1.0,
            sleeper=slow_sleeper,
            rng=lambda a, b: 1.0,
        )
        try:
            # 1. Cancel item A before worker runs -> never hits sender
            fut_pre_cancel = queue.enqueue("wxid_pre", "cancelled-before-run")
            fut_pre_cancel.cancel()

            # 2. Item B enters delay, cancel B during delay -> never hits sender
            fut_mid_cancel = queue.enqueue("wxid_mid", "cancelled-during-delay")
            await asyncio.wait_for(delay_started.wait(), timeout=2.0)
            fut_mid_cancel.cancel()
            release_delay.set()

            # 3. Item C queued after -> still delivers cleanly
            fut_ok = queue.enqueue("wxid_ok", "deliver-me")
            res = await asyncio.wait_for(fut_ok, timeout=2.0)
            self.assertEqual(res["phase"], "confirmed")
            self.assertEqual(sent, [("wxid_ok", "deliver-me")])
        finally:
            await queue.stop()

    async def test_respect_elapsed_gap_skips_idle_delay_and_enforces_burst_gap(self) -> None:
        clock = FakeClock(100.0)
        sleeps: list[float] = []
        sent: list[str] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(round(delay, 3))
            clock.now += delay
            await asyncio.sleep(0)

        async def fake_sender(req_id: str, target: str, text: str) -> dict:
            sent.append(text)
            return {"request_id": req_id, "phase": "confirmed"}

        queue = SendQueue(
            sender=fake_sender,
            global_rate=100.0,
            global_capacity=100.0,
            session_rate=100.0,
            session_capacity=100.0,
            min_delay=2.0,
            max_delay=2.0,
            respect_elapsed_gap=True,
            clock=clock,
            sleeper=fake_sleep,
            rng=lambda a, b: 2.0,
        )
        try:
            # First send after startup/idle -> 0 dead wait
            await queue.enqueue("wxid_owner", "first")
            self.assertEqual(sleeps, [])

            # Burst send 0.5s later -> waits remaining 1.5s
            clock.now += 0.5
            await queue.enqueue("wxid_owner", "second")
            self.assertEqual(sleeps, [1.5])

            # Long idle (10s after previous send) -> 0 dead wait
            clock.now += 10.0
            await queue.enqueue("wxid_owner", "third")
            self.assertEqual(sleeps, [1.5])
            self.assertEqual(sent, ["first", "second", "third"])
        finally:
            await queue.stop()


if __name__ == "__main__":
    unittest.main()
