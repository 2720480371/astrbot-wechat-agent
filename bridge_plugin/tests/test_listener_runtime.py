from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from listener_runtime import DesktopListener, TARGET, Waiting, parse_decision, settings
from ui_snapshot import UISnapshot


PNG = b"\x89PNG\r\n\x1a\nfake-png"


class FakeClient:
    def __init__(self):
        self.window_id = 8
        self.messages = ["旧消息", "你好"]
        self.draft = ""
        self.actions = []
        self.screenshot_windows = []
        self.after_send = []
        self.during_type = []
        self.before_send = []
        self.fail_after_send = False
        self.visible_limit = None

    async def call_tool(self, name, arguments):
        self.assert_action_name = name
        self.screenshot_windows.append(arguments["window"])
        return {"image": base64.b64encode(PNG).decode("ascii")}

    async def act(self, action, arguments):
        self.actions.append((action, arguments))
        if action == "type":
            self.draft = arguments["text"]
            self.messages.extend(self.during_type)
            self.during_type = []
        if action == "key":
            if self.fail_after_send:
                raise TimeoutError("send status unknown")
            self.messages.extend(self.before_send)
            self.before_send = []
            self.messages.append(self.draft)
            self.messages.extend(self.after_send)
            self.draft = ""
        return {"failed": False}

    def snapshot(self, window_id=None):
        return UISnapshot(
            self.window_id if window_id is None else window_id,
            True,
            list(self.messages[-self.visible_limit:] if self.visible_limit else self.messages),
            self.draft,
            bool(self.draft),
            (900, 450),
            (500, 450),
        )


class ListenerRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.client = FakeClient()
        self.plugin = SimpleNamespace(_operation_lock=asyncio.Lock(), _client=lambda: self.client,
                                      logger=logging.getLogger("listener-test"))
        self.listener = DesktopListener(self.plugin, Path(self.temp.name))
        self.listener.state.commit_observed(["旧消息"])
        self.listener.set_enabled(True)
        self.generations = 0

        async def read(client):
            return client.snapshot()

        async def generate(candidates, snapshot, image):
            self.generations += 1
            return {"incoming": list(candidates), "reply": "你好，我在。"}

        self.real_generate = self.listener.generate
        self.listener.read_snapshot = read
        self.listener.generate = generate

    def test_settings_accept_one_second_and_reject_zero(self):
        path = Path(self.temp.name) / "settings.json"
        path.write_text(
            json.dumps({"enabled": False, "target": TARGET, "interval_seconds": 1}),
            encoding="utf-8",
        )
        self.assertEqual(settings(path)["interval_seconds"], 1)
        path.write_text(
            json.dumps({"enabled": False, "target": TARGET, "interval_seconds": 0}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "1 到 300"):
            settings(path)

    async def test_run_subtracts_processing_time_from_interval(self):
        sleeps = mock.AsyncMock(side_effect=[None, asyncio.CancelledError()])

        async def tick():
            return None

        self.listener.tick = tick
        with mock.patch("listener_runtime.asyncio.sleep", sleeps), \
                mock.patch(
                    "listener_runtime.settings",
                    return_value={"enabled": True, "interval_seconds": 1},
                ), \
                mock.patch(
                    "listener_runtime.time.monotonic",
                    side_effect=[10.0, 10.4],
                ):
            with self.assertRaises(asyncio.CancelledError):
                await self.listener.run()
        self.assertAlmostEqual(sleeps.await_args_list[1].args[0], 0.6)

    async def test_run_keeps_sixty_second_error_backoff(self):
        sleeps = mock.AsyncMock(side_effect=[None, asyncio.CancelledError()])

        async def tick():
            raise RuntimeError("boom")

        self.listener.tick = tick
        with mock.patch("listener_runtime.asyncio.sleep", sleeps), \
                mock.patch(
                    "listener_runtime.settings",
                    return_value={"enabled": True, "interval_seconds": 1},
                ):
            with self.assertRaises(asyncio.CancelledError):
                await self.listener.run()
        self.assertAlmostEqual(sleeps.await_args_list[1].args[0], 60)

    async def test_successful_reply_is_not_reprocessed_as_new_message(self):
        await self.listener.tick()
        self.assertEqual(self.client.messages[-1], "你好，我在。")
        self.assertIsNone(self.listener.state.pending)
        self.assertEqual(self.listener.status["reply_count"], 1)
        await self.listener.tick()
        self.assertEqual(self.generations, 1)
        self.assertEqual(sum(action == "key" for action, _ in self.client.actions), 1)

    async def test_pause_during_generation_prevents_any_write(self):
        async def generate(*args):
            self.listener.set_enabled(False)
            return {"incoming": ["你好"], "reply": "你好"}
        self.listener.generate = generate
        with self.assertRaises(Waiting):
            await self.listener.tick()
        self.assertEqual(self.client.actions, [])
        self.assertEqual(list(self.listener.state.processed_messages), ["旧消息"])

    async def test_manual_operation_prevents_background_writes(self):
        self.listener.mark_manual()
        with self.assertRaises(Waiting):
            await self.listener.tick()
        self.assertEqual(self.client.actions, [])

    async def test_new_message_during_generation_does_not_discard_generated_reply(self):
        async def generate(*args):
            self.client.messages.append("还有一件事")
            return {"incoming": ["你好"], "reply": "你好"}
        self.listener.generate = generate
        await self.listener.tick()
        self.assertEqual(self.client.messages[-1], "你好")
        self.assertEqual(self.listener.state.processed_messages, ("旧消息", "你好"))
        self.assertIsNone(self.listener.state.pending)
        captured = []

        async def next_batch(candidates, snapshot, image):
            captured.extend(candidates)
            return {"incoming": ["还有一件事"], "reply": "请说"}

        self.listener.generate = next_batch
        await self.listener.tick()
        self.assertEqual(captured, ["还有一件事", "你好"])
        self.assertEqual(self.client.messages[-1], "请说")

    async def test_arrival_while_typing_remains_for_next_batch(self):
        self.client.during_type = ["输入期间到达"]
        await self.listener.tick()
        self.assertEqual(self.listener.state.processed_messages, ("旧消息", "你好"))
        self.assertEqual(self.listener.state.candidates(self.client.messages),
                         ["输入期间到达", "你好，我在。"])
        self.assertEqual(self.listener.report()["last_delivery"],
                         "ui-visible-not-server-acknowledged")

    async def test_arrival_just_before_reply_remains_for_next_batch(self):
        self.client.before_send = ["发出前到达"]
        await self.listener.tick()
        self.assertEqual(self.listener.state.processed_messages, ("旧消息", "你好"))
        self.assertEqual(self.listener.state.candidates(self.client.messages),
                         ["发出前到达", "你好，我在。"])

    async def test_history_replacement_during_generation_still_blocks_writes(self):
        async def generate(*args):
            self.client.messages = ["其他历史"]
            return {"incoming": ["你好"], "reply": "你好"}

        self.listener.generate = generate
        with self.assertRaisesRegex(Waiting, "替换或滚动"):
            await self.listener.tick()
        self.assertEqual(self.client.actions, [])

    async def test_history_replacement_during_typing_blocks_enter(self):
        original_act = self.client.act

        async def act(action, arguments):
            result = await original_act(action, arguments)
            if action == "type":
                self.client.messages = ["被替换的历史"]
            return result

        self.client.act = act
        with self.assertRaisesRegex(Waiting, "草稿复核.*替换或滚动"):
            await self.listener.tick()
        self.assertEqual([a for a, _ in self.client.actions], ["click", "type"])
        self.assertIsNone(self.listener.state.pending)

    async def test_viewport_advance_during_generation_keeps_the_batch(self):
        self.client.messages = ["历史一", "历史二", "你好"]
        self.client.visible_limit = 3
        self.listener.state.commit_observed(["历史一", "历史二"])

        async def generate(*args):
            self.client.messages.append("后来问题")
            return {"incoming": ["你好"], "reply": "第一批回复"}

        self.listener.generate = generate
        await self.listener.tick()
        self.assertEqual(self.client.messages[-1], "第一批回复")
        self.assertIsNone(self.listener.state.pending)
        self.assertEqual(self.listener.state.processed_messages, ("历史一", "历史二", "你好"))

    async def test_viewport_advance_during_typing_keeps_later_message(self):
        self.client.messages = ["历史一", "历史二", "你好"]
        self.client.visible_limit = 3
        self.client.during_type = ["后来问题"]
        self.listener.state.commit_observed(["历史一", "历史二"])
        await self.listener.tick()
        self.assertIsNone(self.listener.state.pending)
        self.assertEqual(self.listener.state.processed_messages, ("历史一", "历史二", "你好"))

    async def test_own_reply_advancing_viewport_is_confirmed_without_reprocessing(self):
        self.client.messages = ["历史一", "历史二", "你好"]
        self.client.visible_limit = 3
        self.listener.state.commit_observed(["历史一", "历史二"])
        await self.listener.tick()
        self.assertIsNone(self.listener.state.pending)
        await self.listener.tick()
        self.assertEqual(self.generations, 1)
        self.assertEqual(self.listener.state.processed_messages,
                         ("历史一", "历史二", "你好", "你好，我在。"))

    def test_viewport_overlap_rejects_single_or_ambiguous_anchors(self):
        cases = [
            (["一", "二"], ["二", "新增"]),
            (["历史", "相同", "相同"], ["相同", "相同", "新增"]),
            (["历史", "甲", "乙", "甲", "乙"], ["甲", "乙", "甲", "乙", "新增"]),
        ]
        for previous, current in cases:
            with self.subTest(previous=previous), self.assertRaises(Waiting):
                self.listener.merge_visible_history(previous, current, "复核")

    async def test_legacy_pending_reconcile_keeps_incoming_before_reply(self):
        self.listener.state.start_send(["旧消息", "你好"], "原回复", ["你好"])
        self.client.messages = ["旧消息", "你好", "后来问题", "原回复", "又一条"]
        await self.listener.reconcile()
        self.assertIsNone(self.listener.state.pending)
        self.assertEqual(self.listener.state.processed_messages, ("旧消息", "你好"))
        self.assertEqual(self.listener.state.candidates(self.client.messages),
                         ["后来问题", "原回复", "又一条"])

    async def test_immediate_send_confirmation_has_no_fixed_sleep(self):
        with mock.patch("listener_runtime.asyncio.sleep", new_callable=mock.AsyncMock) as sleep:
            await self.listener.tick()
        sleep.assert_not_awaited()

    async def test_delayed_ui_confirmation_rechecks_without_resending(self):
        original_read = self.listener.read_snapshot
        hidden_reads = 0

        async def read(client):
            nonlocal hidden_reads
            result = await original_read(client)
            if any(action == "key" for action, _ in client.actions) and hidden_reads < 2:
                hidden_reads += 1
                return UISnapshot(8, True, ["旧消息", "你好"], "", False,
                                  (900, 450), (500, 450))
            return result

        self.listener.read_snapshot = read
        with mock.patch("listener_runtime.asyncio.sleep", new_callable=mock.AsyncMock) as sleep:
            await self.listener.tick()
        self.assertEqual(sleep.await_count, 2)
        self.assertEqual(sum(a == "key" for a, _ in self.client.actions), 1)
        self.assertIsNone(self.listener.state.pending)

    async def test_window_crop_and_timing_metrics_are_recorded(self):
        await self.listener.tick()
        self.assertEqual(self.client.screenshot_windows, [8])
        timing = self.listener.report()["last_timing_ms"]
        self.assertEqual(set(timing), {
            "snapshot", "screenshot", "model",
            "pre_send", "send_confirm", "total",
        })
        for value in timing.values():
            self.assertIsInstance(value, int)
            self.assertGreaterEqual(value, 0)
        self.assertEqual(self.listener.report()["last_candidate_count"], 1)
        self.assertIsNotNone(self.listener.report()["last_detected_at"])

    async def test_idle_poll_preserves_last_message_timing(self):
        await self.listener.tick()
        report = self.listener.report()
        timing = dict(report["last_timing_ms"])
        detected_at = report["last_detected_at"]
        await self.listener.tick()
        self.assertEqual(self.listener.report()["last_timing_ms"], timing)
        self.assertEqual(self.listener.report()["last_detected_at"], detected_at)
        self.assertEqual(self.listener.report()["last_candidate_count"], 1)
        self.assertIsInstance(self.listener.report()["last_poll_ms"], int)

    async def test_llm_generate_uses_low_effort_and_twelve_recent_messages(self):
        persona_manager = SimpleNamespace(
            get_persona=mock.AsyncMock(
                return_value=SimpleNamespace(system_prompt="原样人格")
            )
        )
        llm_generate = mock.AsyncMock(
            return_value=SimpleNamespace(
                completion_text=(
                    '{"target_verified":true,"confidence":"high",'
                    '"incoming_indices":[0],"reply":"收到"}'
                )
            )
        )
        self.plugin.context = SimpleNamespace(
            persona_manager=persona_manager,
            get_config=lambda: {
                "agent_runner": {"config": {"model": {"provider_id": "provider"}}}
            },
            llm_generate=llm_generate,
        )
        snapshot = UISnapshot(
            8, True, [f"消息{index}" for index in range(20)],
            "", False, (900, 450), (500, 450),
        )
        decision = await self.real_generate(["新消息"], snapshot, PNG)
        self.assertEqual(decision["reply"], "收到")
        kwargs = llm_generate.await_args.kwargs
        self.assertEqual(kwargs["reasoning_effort"], "low")
        self.assertEqual(kwargs["system_prompt"], "原样人格")
        self.assertIn(f"“{TARGET}”", kwargs["prompt"])
        self.assertNotIn("消息7", kwargs["prompt"])
        self.assertIn("消息8", kwargs["prompt"])

    async def test_window_change_before_send_blocks_writes(self):
        async def generate(*args):
            self.client.window_id = 9
            return {"incoming": ["你好"], "reply": "你好"}

        self.listener.generate = generate
        with self.assertRaisesRegex(Waiting, "窗口已变化"):
            await self.listener.tick()
        self.assertEqual(self.client.actions, [])

    async def test_window_change_after_typing_blocks_send(self):
        snapshots = iter([
            self.client.snapshot(),
            self.client.snapshot(),
            self.client.snapshot(window_id=9),
        ])

        async def read(client):
            return next(snapshots)

        self.listener.read_snapshot = read
        with self.assertRaisesRegex(Waiting, "草稿复核.*窗口已变化"):
            await self.listener.tick()
        self.assertEqual([action for action, _ in self.client.actions], ["click", "type"])
        self.assertIsNone(self.listener.state.pending)

    async def test_window_change_after_send_keeps_pending(self):
        reads = 0

        async def read(client):
            nonlocal reads
            reads += 1
            return self.client.snapshot(window_id=9 if reads == 4 else 8)

        self.listener.read_snapshot = read
        with self.assertRaisesRegex(Waiting, "发送结果复核.*窗口已变化"):
            await self.listener.tick()
        self.assertIsNotNone(self.listener.state.pending)
        self.assertEqual(sum(action == "key" for action, _ in self.client.actions), 1)

    async def test_incoming_after_reply_is_not_committed_with_reply(self):
        self.client.after_send = ["后来消息"]
        await self.listener.tick()
        self.assertEqual(
            tuple(self.listener.state.processed_messages),
            ("旧消息", "你好", "你好，我在。"),
        )
        candidates = []

        async def generate(items, snapshot, image):
            candidates.extend(items)
            return {"incoming": [], "reply": ""}

        self.listener.generate = generate
        await self.listener.tick()
        self.assertEqual(candidates, ["后来消息"])

    async def test_old_reply_duplicate_does_not_confirm_send(self):
        self.client.messages = ["旧消息", "你好", "重复正文"]
        self.listener.state.commit_observed(["旧消息"])

        async def generate(candidates, snapshot, image):
            return {"incoming": list(candidates), "reply": "重复正文"}

        self.listener.generate = generate
        await self.listener.tick()
        self.assertEqual(
            self.listener.state.processed_messages,
            ("旧消息", "你好", "重复正文", "重复正文"),
        )

    async def test_incoming_without_reply_does_not_advance_cursor(self):
        self.plugin.context = SimpleNamespace(
            persona_manager=SimpleNamespace(
                get_persona=mock.AsyncMock(
                    return_value=SimpleNamespace(system_prompt="人格")
                )
            ),
            get_config=lambda: {
                "agent_runner": {"config": {"model": {"provider_id": "provider"}}}
            },
            llm_generate=mock.AsyncMock(
                return_value=SimpleNamespace(
                    completion_text=(
                        '{"target_verified":true,"confidence":"high",'
                        '"incoming_indices":[0],"reply":""}'
                    )
                )
            ),
        )
        self.listener.generate = self.real_generate
        with self.assertRaisesRegex(ValueError, "必须返回回复正文"):
            await self.listener.tick()
        self.assertEqual(self.listener.state.processed_messages, ("旧消息",))

    async def test_unknown_send_status_keeps_pending_and_never_resends(self):
        self.client.fail_after_send = True
        with self.assertRaises(TimeoutError):
            await self.listener.tick()
        self.assertIsNotNone(self.listener.state.pending)
        actions = list(self.client.actions)
        await self.listener.tick()
        self.assertFalse(self.listener.report()["enabled"])
        self.assertEqual(self.client.actions, actions)

    async def test_own_new_message_is_observed_without_reply(self):
        async def generate(*args):
            self.generations += 1
            return {"incoming": [], "reply": ""}
        self.listener.generate = generate
        await self.listener.tick()
        await self.listener.tick()
        self.assertEqual(self.generations, 1)
        self.assertEqual(self.client.actions, [])

    async def test_local_own_direction_skips_all_model_requests(self):
        with mock.patch("local_direction.classify_candidates", return_value=["outgoing"]):
            await self.listener.tick()
        self.assertEqual(self.generations, 0)
        self.assertEqual(self.client.actions, [])
        self.assertEqual(self.listener.state.processed_messages, ("旧消息", "你好"))
        self.assertEqual(self.listener.report()["last_model_kind"], "skipped-own-messages")

    async def test_local_incoming_routes_to_text_without_visual_model(self):
        self.listener.generate_text = mock.AsyncMock(
            return_value={"incoming": ["你好"], "reply": "文字回复"}
        )
        with mock.patch("local_direction.classify_candidates", return_value=["incoming"]):
            await self.listener.tick()
        self.assertEqual(self.generations, 0)
        self.listener.generate_text.assert_awaited_once()
        self.assertEqual(self.client.messages[-1], "文字回复")
        self.assertEqual(self.listener.report()["last_direction_source"], "atspi-local-pixels")

    async def test_missing_or_corrupt_accessibility_data_falls_back_to_vision(self):
        (Path(self.temp.name) / "atspi.json").write_text("broken", encoding="utf-8")
        await self.listener.tick()
        self.assertEqual(self.generations, 1)
        self.assertEqual(self.listener.report()["last_model_kind"], "vision")

    async def test_text_generation_retains_persona_but_sends_no_image_or_tools(self):
        generate = mock.AsyncMock(return_value=SimpleNamespace(completion_text=" 收到 "))
        self.plugin.context = SimpleNamespace(
            persona_manager=SimpleNamespace(get_persona=mock.AsyncMock(
                return_value=SimpleNamespace(system_prompt="原人格")
            )),
            get_config=lambda: {"agent_runner": {"config": {"model": {"provider_id": "provider"}}}},
            llm_generate=generate,
        )
        result = await self.listener.generate_text(["你好"], self.client.snapshot())
        self.assertEqual(result, {"incoming": ["你好"], "reply": "收到"})
        kwargs = generate.await_args.kwargs
        self.assertEqual(kwargs["system_prompt"], "原人格")
        self.assertEqual(kwargs["reasoning_effort"], "low")
        self.assertNotIn("image_urls", kwargs)
        self.assertNotIn("tools", kwargs)
        generate.return_value = SimpleNamespace(completion_text="")
        with self.assertRaises(ValueError):
            await self.listener.generate_text(["你好"], self.client.snapshot())

    async def test_history_without_cursor_overlap_does_not_replay(self):
        self.client.messages = ["之前某天的消息"]
        with self.assertRaises(Waiting):
            await self.listener.tick()
        self.assertEqual(self.generations, 0)

    def test_uncertain_or_self_message_decisions_cannot_send(self):
        bad = [
            '{"target_verified":false,"confidence":"high","incoming_indices":[0],"reply":"x"}',
            '{"target_verified":true,"confidence":"low","incoming_indices":[0],"reply":"x"}',
            '{"target_verified":true,"confidence":"high","incoming_indices":[],"reply":"x"}',
            '{"target_verified":true,"confidence":"high","incoming_indices":[9],"reply":"x"}',
            '{"target_verified":true,"confidence":"high","incoming_indices":[0],"reply":""}',
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_decision(text, ["你好"])


if __name__ == "__main__":
    unittest.main()
