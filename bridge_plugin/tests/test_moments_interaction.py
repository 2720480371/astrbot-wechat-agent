from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from moments_interaction import (
    UI_STATE_CONFIRMATION,
    MomentsInteraction,
)
from semantic_desktop import (
    NodeAmbiguous,
    ReadbackMismatch,
    SemanticDesktop,
)


def node(
    role: str,
    name: str = "",
    *,
    bounds: tuple[int, int, int, int] | None = None,
    states: dict[str, Any] | None = None,
    children: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "role": role,
        "name": name,
        "text": "",
        "bounds": (
            {"x": bounds[0], "y": bounds[1], "w": bounds[2], "h": bounds[3]}
            if bounds
            else None
        ),
        "states": states or {},
        "children": children or [],
    }


def window() -> dict[str, Any]:
    return {
        "id": 2,
        "title": "朋友圈",
        "app_id": "wechat",
        "focused": True,
        "rect": [0, 0, 600, 500],
    }


class MomentsClient:
    def __init__(
        self,
        articles: list[tuple[str, int]],
        *,
        liked: bool = False,
        state_changes: bool = True,
        scroll_delta: int = -120,
    ) -> None:
        self.articles = articles
        self.liked = liked
        self.state_changes = state_changes
        self.scroll_delta = scroll_delta
        self.menu_open = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def desktop(self) -> dict[str, Any]:
        return {"windows": [window()]}

    async def _request_json(
        self,
        method: str,
        path: str,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        children: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        for name, y in self.articles:
            article = node("list item", name, bounds=(40, y, 438, 245))
            comment = node("list item", "评论区", bounds=(40, y + 245, 438, 40))
            rows.extend((article, comment))
        viewport = node(
            "list",
            "朋友圈",
            bounds=(20, 40, 500, 220),
            children=rows,
        )
        children.append(viewport)
        if self.menu_open:
            _, article_y = self.articles[0]
            footer_y = article_y + 245 - 9
            children.extend(
                (
                    node(
                        "button",
                        "取消" if self.liked else "赞",
                        bounds=(320, footer_y - 30, 60, 28),
                        states={"enabled": True},
                    ),
                    node(
                        "button",
                        "评论",
                        bounds=(390, footer_y - 30, 60, 28),
                        states={"enabled": True},
                    ),
                )
            )
        return {
            "id": 2,
            "tree": node(
                "frame",
                "朋友圈",
                bounds=(0, 0, 600, 500),
                children=children,
            ),
        }

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "scroll":
            self.articles = [
                (article_name, y + self.scroll_delta)
                for article_name, y in self.articles
            ]
        elif name == "click":
            x, y = arguments["at"]
            article_y = self.articles[0][1]
            # Pelorus rounds the logical footer anchor's screen mapping.
            footer = (440, article_y + 245 - 9)
            state_point = (350, footer[1] - 16)
            if (x, y) == footer:
                self.menu_open = True
            elif self.menu_open and (x, y) == state_point and self.state_changes:
                self.liked = not self.liked
            elif x < 100:
                self.menu_open = False
        return {"failed": False, "text": "Done."}


class MomentsInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_exact_row_name_fails_before_menu_click(self) -> None:
        client = MomentsClient(
            [
                ("同名文章正文", 20),
                ("同名文章正文", 300),
            ]
        )
        interaction = MomentsInteraction(SemanticDesktop(client, wait_seconds=0.01))
        with self.assertRaises(NodeAmbiguous):
            await interaction.set_like("同名文章正文", True)
        self.assertEqual(client.calls, [])

    async def test_offscreen_footer_scrolls_then_confirms_like(self) -> None:
        client = MomentsClient([("目标文章正文", 210)])
        interaction = MomentsInteraction(SemanticDesktop(client, wait_seconds=0.01))
        result = await interaction.set_like("目标文章正文", True)
        scrolls = [args for name, args in client.calls if name == "scroll"]
        self.assertEqual(len(scrolls), 2)
        self.assertTrue(all(args["direction"] == "down" for args in scrolls))
        self.assertEqual(
            result,
            {
                "row_text": "目标文章正文",
                "desired": True,
                "changed": True,
                "confirmation": UI_STATE_CONFIRMATION,
            },
        )

    async def test_desired_state_is_idempotent_without_state_click(self) -> None:
        client = MomentsClient([("已赞文章正文", 20)], liked=True)
        interaction = MomentsInteraction(SemanticDesktop(client, wait_seconds=0.01))
        result = await interaction.set_like("已赞文章正文", True)
        state_points = [
            args["at"]
            for name, args in client.calls
            if name == "click" and args["at"] == [350, 20 + 245 - 25]
        ]
        self.assertEqual(state_points, [])
        self.assertFalse(result["changed"])

    async def test_unchanged_readback_fails_without_retrying_state_click(self) -> None:
        client = MomentsClient(
            [("状态不变文章正文", 20)],
            state_changes=False,
        )
        interaction = MomentsInteraction(SemanticDesktop(client, wait_seconds=0.01))
        with self.assertRaises(ReadbackMismatch):
            await interaction.set_like("状态不变文章正文", True)
        state_points = [
            args["at"]
            for name, args in client.calls
            if name == "click" and args["at"] == [350, 20 + 245 - 25]
        ]
        self.assertEqual(state_points, [[350, 240]])


if __name__ == "__main__":
    unittest.main()
