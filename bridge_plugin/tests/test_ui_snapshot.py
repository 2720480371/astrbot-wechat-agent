from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from ui_snapshot import UISnapshot, parse_snapshot  # noqa: E402
from wechat_config import TARGET  # noqa: E402


ROOT_BOUNDS = {"x": 236, "y": 0, "w": 880, "h": 472}
WINDOW_RECT = {"x": 295, "y": 0, "w": 1100, "h": 590}


def make_node(
    role: str,
    name: str | None = None,
    *,
    text: str | None = None,
    bounds: dict[str, int] | None = None,
    states: dict[str, bool] | None = None,
    children: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "role": role,
        "name": name,
        "text": text,
        "states": states or {},
        "bounds": bounds,
        "children": children or [],
        "target": None,
    }


def payload_with(*children: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": 8,
        "rect": WINDOW_RECT,
        "title": "微信",
        "tree": {
            "bounds": ROOT_BOUNDS,
            "children": list(children),
        },
    }


class UISnapshotTests(unittest.TestCase):
    def test_actual_tree_uses_message_list_and_scaled_current_editor(self) -> None:
        header = make_node(
            "label",
            TARGET,
            children=[make_node("label", TARGET)],
        )
        conversations = make_node(
            "list",
            "会话",
            children=[
                make_node(
                    "list item",
                    f"{TARGET}\n[1条] \n你好\n02:17\n",
                    bounds={"x": 250, "y": 20, "w": 200, "h": 40},
                ),
                make_node(
                    "list item",
                    f"其它会话\n{TARGET} 只是预览\n02:18\n",
                ),
            ],
        )
        message_list = make_node(
            "list",
            "消息",
            bounds={"x": 557, "y": 80, "w": 542, "h": 260},
            children=[
                make_node("list item", "11月30日"),
                make_node("list item", "02:13"),
                make_node("list item", "你好"),
                make_node("list item", "你好"),
                make_node("list item", "02:17"),
            ],
        )
        editor = make_node(
            "text",
            TARGET,
            text=None,
            states={"editable": True},
            bounds={"x": 557, "y": 340, "w": 542, "h": 79},
        )
        send = make_node(
            "button",
            "发送",
            states={"enabled": False},
            bounds={"x": 1100, "y": 420, "w": 80, "h": 40},
        )

        snapshot = parse_snapshot(
            payload_with(header, conversations, message_list, editor, send)
        )

        self.assertEqual(
            snapshot,
            UISnapshot(
                window_id=8,
                target_verified=True,
                messages=["你好", "你好"],
                draft="",
                send_enabled=False,
                input_point=(1035, 474),
                target_row_point=(438, 50),
            ),
        )
        self.assertFalse(hasattr(snapshot, "direction"))

    def test_wrong_header_still_reports_current_draft_without_target_approval(self) -> None:
        wrong_header = make_node("label", "小号")
        conversations = make_node(
            "list",
            "会话",
            children=[
                make_node(
                    "list item",
                    f"{TARGET}\n[1条] \n还在预览\n02:13\n",
                    bounds={"x": 250, "y": 20, "w": 200, "h": 40},
                ),
                make_node("list item", "小号\n[1条] \n当前\n02:14\n"),
            ],
        )
        message_list = make_node(
            "list",
            "消息",
            bounds={"x": 557, "y": 80, "w": 542, "h": 260},
            children=[make_node("list item", "当前会话内容")],
        )
        search = make_node(
            "text",
            TARGET,
            text="旧搜索词",
            states={"editable": True},
            bounds={"x": 557, "y": 8, "w": 542, "h": 36},
        )
        current_editor = make_node(
            "text",
            "小号",
            text="另一个会话的草稿",
            states={"editable": False},
            bounds={"x": 557, "y": 340, "w": 542, "h": 79},
        )
        send = make_node(
            "button",
            "发送",
            states={"enabled": True},
            bounds={"x": 1100, "y": 420, "w": 80, "h": 40},
        )

        snapshot = parse_snapshot(
            payload_with(
                wrong_header,
                conversations,
                message_list,
                search,
                current_editor,
                send,
            )
        )

        self.assertFalse(snapshot.target_verified)
        self.assertEqual(snapshot.messages, ["当前会话内容"])
        self.assertEqual(snapshot.draft, "另一个会话的草稿")
        self.assertTrue(snapshot.send_enabled)
        self.assertEqual(snapshot.input_point, (1035, 474))
        self.assertEqual(snapshot.target_row_point, (438, 50))

    def test_missing_editor_bounds_uses_chat_geometry_without_fixed_coordinates(self) -> None:
        header = make_node("label", TARGET)
        messages = make_node(
            "list",
            "消息",
            bounds={"x": 557, "y": 80, "w": 542, "h": 260},
            children=[],
        )
        editor = make_node(
            "text",
            TARGET,
            text="待发送",
            states={"editable": True},
        )
        send = make_node(
            "button",
            "发送",
            states={"enabled": True},
            bounds={"x": 1100, "y": 420, "w": 80, "h": 40},
        )

        snapshot = parse_snapshot(payload_with(header, messages, editor, send))

        self.assertEqual(snapshot.draft, "待发送")
        self.assertEqual(snapshot.input_point, (1035, 475))

    def test_duplicate_target_rows_fail_closed_for_pointer(self) -> None:
        conversations = make_node(
            "list",
            "会话",
            children=[
                make_node("list item", f"{TARGET}\n第一条\n02:13\n"),
                make_node("list item", f"{TARGET} 第二条\n02:14\n"),
                make_node("list item", f"{TARGET}2\n不应匹配\n"),
            ],
        )

        snapshot = parse_snapshot(payload_with(make_node("label", TARGET), conversations))

        self.assertIsNone(snapshot.target_row_point)
        self.assertFalse(snapshot.target_verified)
        self.assertEqual(snapshot.messages, [])

    def test_incomplete_tree_still_extracts_draft_and_enabled_state_safely(self) -> None:
        tree = {
            "bounds": None,
            "children": [
                make_node("label", TARGET),
                make_node(
                    "list",
                    "消息",
                    children=[
                        make_node("list item", "02:13"),
                        make_node("list item", "只有一条正文"),
                        make_node("list item", "2026年11月30日"),
                    ],
                ),
                make_node(
                    "text",
                    TARGET,
                    text="缺坐标草稿",
                    states={"editable": False},
                ),
                make_node("button", "发送", states={"enabled": True}),
            ],
        }
        payload = {
            "id": 8,
            "rect": WINDOW_RECT,
            "tree": tree,
        }

        snapshot = parse_snapshot(payload)

        self.assertTrue(snapshot.target_verified)
        self.assertEqual(snapshot.messages, ["只有一条正文"])
        self.assertEqual(snapshot.draft, "缺坐标草稿")
        self.assertTrue(snapshot.send_enabled)
        self.assertIsNone(snapshot.input_point)
        self.assertIsNone(snapshot.target_row_point)

    def test_invalid_window_id_is_an_explicit_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "窗口 id"):
            parse_snapshot({"id": "8", "tree": {"children": []}})


if __name__ == "__main__":
    unittest.main()
