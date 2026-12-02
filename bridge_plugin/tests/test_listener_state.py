from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PLUGIN_DIR = (
    Path(__file__).resolve().parents[1]
)
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import listener_state
from listener_state import (  # noqa: E402
    PendingSendExistsError,
    ReplyNotVisibleError,
    StateFormatError,
    StateVersionError,
)


class ListenerStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.state_path = (
            Path(self.temporary_directory.name) / "state" / "listener.json"
        )

    def test_baseline_keeps_duplicate_candidates_until_commit(self) -> None:
        state = listener_state.ListenerState(self.state_path)

        self.assertEqual(state.candidates(["历史一", "历史二"]), [])
        self.assertEqual(
            state.candidates(["历史一", "历史二", "相同", "相同"]),
            ["相同", "相同"],
        )
        self.assertEqual(
            state.processed_messages,
            ("历史一", "历史二"),
        )
        self.assertEqual(
            state.candidates(["历史一", "历史二", "相同", "相同"]),
            ["相同", "相同"],
        )

        state.commit_observed(["历史一", "历史二", "相同", "相同"])
        self.assertEqual(state.candidates(["相同", "相同", "后续"]), ["后续"])
        self.assertEqual(
            state.processed_messages,
            ("历史一", "历史二", "相同", "相同"),
        )

    def test_seed_anchor_returns_only_messages_after_last_anchor(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        state.seed_anchor("此前测试发送")

        visible = ["更早", "此前测试发送", "左侧一", "左侧二", "此前测试发送", "左侧三"]
        self.assertEqual(state.candidates(visible), ["左侧三"])
        self.assertFalse(state.initialized)

        restarted = listener_state.ListenerState(self.state_path)
        self.assertEqual(restarted.candidates(visible), ["左侧三"])

    def test_window_truncation_uses_longest_tail_to_head_overlap(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        state.candidates(["1", "2", "3", "4"])

        self.assertEqual(
            state.candidates(["3", "4", "左侧新增", "左侧新增"]),
            ["左侧新增", "左侧新增"],
        )
        self.assertEqual(
            state.candidates(["左侧新增", "左侧新增", "另一条"]),
            ["左侧新增", "左侧新增", "另一条"],
        )

    def test_pending_survives_restart_and_blocks_resend(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        before_send = ["历史", "左侧请求"]
        state.candidates(before_send)
        state.start_send(before_send, "唯一回复", ["左侧请求"])

        restarted = listener_state.ListenerState(self.state_path)
        self.assertEqual(restarted.pending["reply"], "唯一回复")
        self.assertEqual(restarted.pending["incoming"], ["左侧请求"])
        with self.assertRaises(PendingSendExistsError):
            restarted.start_send(before_send, "不得重发", ["左侧请求"])
        self.assertEqual(restarted.pending["reply"], "唯一回复")

        after_send = ["历史", "左侧请求", "唯一回复"]
        restarted.confirm_sent(after_send, "唯一回复")
        self.assertIsNone(restarted.pending)
        self.assertEqual(restarted.last_reply, "唯一回复")
        self.assertEqual(
            listener_state.ListenerState(self.state_path).pending,
            None,
        )

    def test_confirm_requires_reply_in_new_tail(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        before_send = ["此前回复"]
        state.candidates(before_send)
        state.start_send(before_send, "此前回复", ["新请求"])

        with self.assertRaises(ReplyNotVisibleError):
            state.confirm_sent(before_send, "此前回复")
        self.assertIsNotNone(state.pending)
        self.assertEqual(state.processed_messages, ("此前回复",))

        state.confirm_sent(["此前回复", "其他消息", "此前回复"], "此前回复")
        self.assertIsNone(state.pending)
        self.assertEqual(
            state.processed_messages,
            ("此前回复", "其他消息", "此前回复"),
        )

    def test_opt_in_cursor_keeps_messages_seen_during_generation(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        processed = ["历史", "左侧请求"]
        state.candidates(processed)
        final_visible = [*processed, "生成期间入站"]

        state.start_send(
            final_visible,
            "模型回复",
            ["左侧请求"],
            processed_messages=processed,
        )

        self.assertEqual(state.processed_messages, tuple(processed))
        self.assertEqual(state.pending["messages"], final_visible)
        self.assertEqual(state.pending["processed_messages"], processed)

    def test_opt_in_confirmation_only_commits_prefix_when_input_was_unprocessed(
        self,
    ) -> None:
        state = listener_state.ListenerState(self.state_path)
        processed = ["历史", "左侧请求"]
        final_visible = [*processed, "生成期间入站"]
        state.candidates(processed)
        state.start_send(
            final_visible,
            "模型回复",
            ["左侧请求"],
            processed_messages=processed,
        )
        after_send = [*final_visible, "模型回复", "发送期间入站"]

        state.confirm_sent(after_send, "模型回复")

        self.assertIsNone(state.pending)
        self.assertEqual(state.last_reply, "模型回复")
        self.assertEqual(state.processed_messages, tuple(processed))
        self.assertEqual(
            state.candidates(after_send),
            ["生成期间入站", "模型回复", "发送期间入站"],
        )

    def test_opt_in_pending_survives_restart_for_confirmation(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        processed = ["历史", "左侧请求"]
        state.candidates(processed)
        state.start_send(
            processed,
            "模型回复",
            ["左侧请求"],
            processed_messages=processed,
        )

        restarted = listener_state.ListenerState(self.state_path)
        self.assertEqual(restarted.pending["processed_messages"], processed)
        visible = [*processed, "模型回复", "回复后入站"]
        restarted.confirm_sent(visible, "模型回复")

        self.assertEqual(
            restarted.processed_messages,
            (*processed, "模型回复"),
        )
        self.assertEqual(restarted.candidates(visible), ["回复后入站"])

    def test_opt_in_duplicate_bodies_are_counted_as_separate_messages(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        pending_messages = ["请求", "相同正文"]
        state.candidates(["请求"])
        state.start_send(
            pending_messages,
            "相同正文",
            ["请求"],
            processed_messages=pending_messages,
        )

        after_send = [*pending_messages, "相同正文"]
        state.confirm_sent(after_send, "相同正文")

        self.assertEqual(state.processed_messages, tuple(after_send))
        self.assertEqual(
            state.candidates([*after_send, "相同正文"]),
            ["相同正文"],
        )

    def test_start_send_rejects_empty_or_non_prefix_processed_messages(
        self,
    ) -> None:
        state = listener_state.ListenerState(self.state_path)
        messages = ["一", "二"]

        with self.assertRaises(ValueError):
            state.start_send(
                messages,
                "回复",
                ["一"],
                processed_messages=[],
            )
        with self.assertRaises(ValueError):
            state.start_send(
                messages,
                "回复",
                ["一"],
                processed_messages=["二"],
            )
        with self.assertRaises(ValueError):
            state.start_send(
                messages,
                "回复",
                ["一"],
                processed_messages=["一", "不存在的第三项"],
            )

        self.assertIsNone(state.pending)
        self.assertFalse(self.state_path.exists())

    def test_legacy_pending_without_processed_messages_keeps_old_semantics(
        self,
    ) -> None:
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "initialized": True,
                    "processed_messages": ["历史", "请求"],
                    "anchor": None,
                    "pending": {
                        "messages": ["历史", "请求"],
                        "reply": "旧回复",
                        "incoming": ["请求"],
                    },
                    "last_reply": None,
                    "last_error": None,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        state = listener_state.ListenerState(self.state_path)
        self.assertEqual(
            set(state.pending),
            {"messages", "reply", "incoming"},
        )
        visible = ["历史", "请求", "旧回复", "旧回复之后"]
        state.confirm_sent(visible, "旧回复")

        self.assertEqual(state.processed_messages, tuple(visible))
        self.assertIsNone(state.pending)

    def test_opting_in_without_parameter_does_not_add_pending_field(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        state.candidates(["历史"])
        state.start_send(["历史", "请求"], "回复", ["请求"])

        self.assertEqual(
            set(state.pending),
            {"messages", "reply", "incoming"},
        )
        parsed = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(parsed["pending"]),
            {"messages", "reply", "incoming"},
        )

    def test_opt_in_pending_rejects_empty_processed_messages_on_load(self) -> None:
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "initialized": True,
                    "processed_messages": ["请求"],
                    "anchor": None,
                    "pending": {
                        "messages": ["请求"],
                        "processed_messages": [],
                        "reply": "回复",
                        "incoming": ["请求"],
                    },
                    "last_reply": None,
                    "last_error": None,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with self.assertRaises(StateFormatError):
            listener_state.ListenerState(self.state_path)

    def test_failure_persists_sanitized_reason_without_moving_cursor(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        state.candidates(["历史"])
        state.candidates(["历史", "新增"])

        state.record_failure(
            "模型超时 token=top-secret Authorization: Bearer abc123"
        )

        restarted = listener_state.ListenerState(self.state_path)
        self.assertEqual(restarted.processed_messages, ("历史",))
        self.assertIn("模型超时", restarted.last_error)
        self.assertNotIn("top-secret", restarted.last_error)
        self.assertNotIn("abc123", restarted.last_error)
        self.assertEqual(restarted.candidates(["历史", "新增"]), ["新增"])

    def test_atomic_write_keeps_previous_valid_file_on_replace_failure(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        state.candidates(["已提交"])
        original = self.state_path.read_text(encoding="utf-8")

        with mock.patch.object(
            listener_state.os,
            "replace",
            side_effect=OSError("replace failed"),
        ):
            with self.assertRaises(OSError):
                state.commit_observed(["已提交", "未提交"])

        self.assertEqual(self.state_path.read_text(encoding="utf-8"), original)
        self.assertEqual(state.processed_messages, ("已提交",))
        self.assertEqual(list(self.state_path.parent.glob("*.tmp")), [])
        parsed = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["version"], listener_state.STATE_VERSION)

    def test_processed_history_keeps_only_latest_100_messages(self) -> None:
        state = listener_state.ListenerState(self.state_path)
        messages = [f"消息{index}" for index in range(130)]

        state.candidates(messages)

        self.assertEqual(len(state.processed_messages), 100)
        self.assertEqual(state.processed_messages[0], "消息30")
        self.assertEqual(state.processed_messages[-1], "消息129")

    def test_rejects_unknown_state_version(self) -> None:
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text('{"version": 999}\n', encoding="utf-8")

        with self.assertRaises(StateVersionError):
            listener_state.ListenerState(self.state_path)


if __name__ == "__main__":
    unittest.main()
