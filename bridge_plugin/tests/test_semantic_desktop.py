from __future__ import annotations

import sys
import unittest
from unittest.mock import AsyncMock
from pathlib import Path
from typing import Any


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from semantic_desktop import (  # noqa: E402
    NodeAmbiguous,
    ReadbackMismatch,
    SemanticDesktop,
    query_nodes,
)


def node(
    role: str,
    name: str = "",
    *,
    text: str = "",
    bounds: tuple[int, int, int, int] | None = None,
    states: dict[str, Any] | None = None,
    children: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "role": role,
        "name": name,
        "text": text,
        "bounds": (
            {"x": bounds[0], "y": bounds[1], "w": bounds[2], "h": bounds[3]}
            if bounds
            else None
        ),
        "states": states or {},
        "children": children or [],
    }


def enabled(**changes: bool) -> dict[str, bool]:
    states = {"enabled": True}
    states.update(changes)
    return states


def root(*children: dict[str, Any]) -> dict[str, Any]:
    return node(
        "frame",
        "微信",
        bounds=(100, 50, 400, 400),
        children=list(children),
    )


def window(window_id: int, title: str) -> dict[str, Any]:
    return {
        "id": window_id,
        "title": title,
        "app_id": "wechat",
        "focused": window_id == 1,
        "rect": [300, 10, 800, 800],
    }


class StaticClient:
    def __init__(self, tree: dict[str, Any]) -> None:
        self.current_tree = tree
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def desktop(self) -> dict[str, Any]:
        return {"windows": [window(1, "微信")]}

    async def _request_json(
        self,
        method: str,
        path: str,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {"id": 1, "tree": self.current_tree}

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "type":
            for child in self.current_tree["children"]:
                if child.get("states", {}).get("editable"):
                    child["text"] = arguments["text"]
        return {"failed": False, "text": "Done."}


class SemanticQueryTests(unittest.TestCase):
    def test_query_matches_exact_or_substring_without_duplicating_descendants(self) -> None:
        tree = root(
            node(
                "button",
                "朋友圈",
                children=[node("button", "朋友圈")],
            ),
            node("text", text="正文", states=enabled(editable=True)),
        )
        self.assertEqual(
            [item.name for item in query_nodes(tree, role="button", target="朋友", exact=False)],
            ["朋友圈", "朋友圈"],
        )
        self.assertEqual(
            [item.text for item in query_nodes(tree, role="text", target="正文")],
            ["正文"],
        )


class SemanticActionTests(unittest.IsolatedAsyncioTestCase):
    async def test_popup_uses_bounds_matched_native_root_instead_of_pelorus_main_tree(self):
        client = StaticClient(root())
        popup = window(2, "wechat")
        client.desktop = AsyncMock(return_value={"windows": [window(1, "微信"), popup]})
        native = type("Native", (), {})()
        native.controls = AsyncMock(return_value={"truncated": False, "tree": {
            "role": "filler", "name": "", "bounds": [150, 5, 400, 400],
            "visible": True, "states": ["enabled", "visible", "showing"], "children": [{
                "role": "push button", "name": "资料", "bounds": [200, 30, 80, 20],
                "visible": True, "states": ["enabled", "visible", "showing"],
            }],
        }})
        semantic = SemanticDesktop(client, native=native)
        await semantic.click_text("资料", window_title="wechat")
        self.assertEqual(client.calls, [("click", {"at": [480, 80]})])
        native.controls.assert_awaited_once_with(window_rect=popup["rect"], main_window_rect=window(1, "微信")["rect"])
        native.controls.return_value["truncated"] = True
        with self.assertRaises(ReadbackMismatch):
            await semantic.click_text("资料", window_title="wechat")
        self.assertEqual(len(client.calls), 1)

    async def test_click_maps_tree_bounds_to_screen_coordinates(self) -> None:
        button = node("button", "目标", bounds=(200, 150, 80, 20), states=enabled())
        client = StaticClient(root(button))
        semantic = SemanticDesktop(client)
        await semantic.click_text("目标")
        self.assertEqual(client.calls, [("click", {"at": [580, 230]})])

    async def test_ambiguous_click_is_rejected_before_write(self) -> None:
        client = StaticClient(
            root(
                node("button", "重复", bounds=(120, 100, 20, 20), states=enabled()),
                node("button", "重复", bounds=(160, 100, 20, 20), states=enabled()),
            )
        )
        with self.assertRaises(NodeAmbiguous):
            await SemanticDesktop(client).click_text("重复")
        self.assertEqual(client.calls, [])

    async def test_fill_input_requires_exact_tree_readback(self) -> None:
        client = StaticClient(
            root(
                node(
                    "text",
                    bounds=(300, 300, 100, 30),
                    states=enabled(editable=True),
                ),
                node(
                    "text",
                    bounds=(300, 340, 100, 30),
                    states=enabled(editable=False),
                ),
            )
        )
        result = await SemanticDesktop(client).fill_input("已验证")
        self.assertEqual(result["value"], "已验证")
        self.assertEqual(
            [name for name, _ in client.calls],
            ["click", "type"],
        )


class PublishClient:
    def __init__(self) -> None:
        self.stage = "main"
        self.file_value = ""
        self.caption = ""
        self.calls: list[str] = []

    async def desktop(self) -> dict[str, Any]:
        windows = [window(1, "微信")]
        if self.stage != "main":
            windows.append(window(2, "朋友圈"))
        if self.stage in {"dialog", "dialog_filled"}:
            windows.append(window(3, "选择文件"))
        return {"windows": windows}

    async def _request_json(
        self,
        method: str,
        path: str,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if path.endswith("/1/tree"):
            return {
                "id": 1,
                "tree": root(
                    node(
                        "button",
                        "朋友圈",
                        bounds=(120, 150, 40, 20),
                        states=enabled(),
                    )
                ),
            }
        if path.endswith("/3/tree"):
            return {
                "id": 3,
                "tree": root(
                    node(
                        "text",
                        text=self.file_value,
                        bounds=(120, 250, 180, 20),
                        states=enabled(editable=True),
                    )
                ),
            }
        if self.stage in {"main", "moments"}:
            children = [
                node(
                    "button",
                    "发表",
                    bounds=(200, 70, 40, 20),
                    states=enabled(),
                ),
                node(
                    "list",
                    "朋友圈",
                    children=[
                        node("list item", "旧内容", bounds=(120, 120, 260, 80)),
                        node("list item", "更旧内容", bounds=(120, 210, 260, 80)),
                    ],
                ),
            ]
        elif self.stage in {"dialog", "dialog_filled"}:
            children = [node("button", "取消", bounds=(120, 300, 50, 20), states=enabled())]
        elif self.stage in {"composer", "editor_focused", "caption"}:
            children = [
                node(
                    "button",
                    "发表",
                    bounds=(200, 70, 40, 20),
                    states=enabled(),
                ),
                node(
                    "text",
                    text=self.caption,
                    bounds=(120, 130, 260, 80),
                    states=enabled(editable=True),
                ),
                node("label", "公开", bounds=(280, 230, 30, 20)),
                node(
                    "button",
                    "发表",
                    bounds=(150, 280, 112, 30),
                    states=enabled(),
                ),
            ]
        else:
            children = [
                node(
                    "button",
                    "发表",
                    bounds=(200, 70, 40, 20),
                    states=enabled(),
                ),
                node(
                    "list",
                    "朋友圈",
                    children=[
                        node("list item", "", bounds=(120, 120, 260, 80)),
                        node("list item", "旧内容", bounds=(120, 210, 260, 80)),
                        node("list item", "更旧内容", bounds=(120, 300, 260, 80)),
                    ],
                ),
            ]
        return {"id": 2, "tree": root(*children)}

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append(name)
        if name == "click":
            if self.stage == "main":
                self.stage = "moments"
            elif self.stage == "moments":
                self.stage = "dialog"
            elif self.stage == "dialog":
                self.stage = "dialog"
            elif self.stage == "composer":
                self.stage = "editor_focused"
            elif self.stage == "caption":
                self.stage = "published"
        elif name == "type":
            if self.stage == "dialog":
                self.file_value = arguments["text"]
                self.stage = "dialog_filled"
            elif self.stage == "editor_focused":
                self.caption = arguments["text"]
                self.stage = "caption"
        elif name == "key" and self.stage == "dialog_filled":
            self.stage = "composer"
        return {"failed": False, "text": "Done."}


class MomentsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_reads_new_moment_row_after_composer_closes(self) -> None:
        client = PublishClient()
        result = await SemanticDesktop(client, wait_seconds=0.5).publish_moment(
            "/config/Desktop/test.png",
            "结构树发布测试",
        )
        self.assertEqual(result.window_id, 2)
        self.assertEqual(result.privacy, "公开")
        self.assertEqual(result.row_count_before, 2)
        self.assertEqual(result.row_count_after, 3)
        self.assertEqual(
            client.calls,
            ["click", "click", "click", "type", "key", "click", "type", "click"],
        )


if __name__ == "__main__":
    unittest.main()
