from __future__ import annotations

from dataclasses import dataclass
from typing import Any

if __package__:
    from .semantic_desktop import (
        MOMENTS_WINDOW_TITLE,
        NodeAmbiguous,
        NodeNotFound,
        ReadbackMismatch,
        SemanticDesktop,
        SemanticDesktopError,
        UINode,
        WindowSnapshot,
        walk_nodes,
    )
else:
    from semantic_desktop import (
        MOMENTS_WINDOW_TITLE,
        NodeAmbiguous,
        NodeNotFound,
        ReadbackMismatch,
        SemanticDesktop,
        SemanticDesktopError,
        UINode,
        WindowSnapshot,
        walk_nodes,
    )


UI_STATE_CONFIRMATION = "ui-state-confirmed-not-server-acknowledged"
MAX_SCROLL_ATTEMPTS = 6
SCROLL_AMOUNT = 3


@dataclass(frozen=True)
class _MenuState:
    snapshot: WindowSnapshot
    row: UINode
    state_button: UINode
    comment_button: UINode

    @property
    def liked(self) -> bool:
        return self.state_button.name == "取消"


def _point_node(x: int, y: int) -> UINode:
    raw = {
        "role": "list item",
        "name": "",
        "text": "",
        "bounds": {"x": x, "y": y, "w": 1, "h": 1},
        "states": {"enabled": True},
        "children": [],
    }
    return UINode(
        role="list item",
        name="",
        text="",
        bounds={"x": x, "y": y, "w": 1, "h": 1},
        states={"enabled": True},
        depth=0,
        path=(),
        raw=raw,
    )


def _footer_point(row: UINode) -> tuple[int, int]:
    bounds = row.bounds
    if bounds is None or bounds["w"] <= 39 or bounds["h"] <= 9:
        raise SemanticDesktopError("朋友圈文章边界不足以定位操作按钮")
    return bounds["x"] + bounds["w"] - 39, bounds["y"] + bounds["h"] - 9


def _footer_visible(row: UINode, viewport: UINode) -> bool:
    if row.states.get("visible") is False or row.states.get("showing") is False:
        return False
    footer_x, footer_y = _footer_point(row)
    bounds = viewport.bounds
    if bounds is None:
        raise SemanticDesktopError("朋友圈列表缺少可滚动边界")
    return (
        bounds["x"] <= footer_x < bounds["x"] + bounds["w"]
        and bounds["y"] <= footer_y < bounds["y"] + bounds["h"]
    )


def _near_article(row: UINode, button: UINode) -> bool:
    row_bounds = row.bounds
    button_bounds = button.bounds
    if row_bounds is None or button_bounds is None:
        return False
    footer_x, footer_y = _footer_point(row)
    horizontal_gap = max(
        button_bounds["x"] - footer_x,
        footer_x - (button_bounds["x"] + button_bounds["w"]),
        0,
    )
    vertical_gap = max(
        button_bounds["y"] - footer_y,
        footer_y - (button_bounds["y"] + button_bounds["h"]),
        0,
    )
    return horizontal_gap <= 160 and vertical_gap <= 96


class MomentsInteraction:
    """基于结构树和已验证几何锚执行、读回朋友圈互动。"""

    def __init__(self, semantic: SemanticDesktop) -> None:
        self.semantic = semantic

    async def set_like(self, exact_row_name: str, liked: bool) -> dict[str, Any]:
        """设置单篇文章点赞状态，并且不宣称服务端已确认。"""
        if (
            not isinstance(exact_row_name, str)
            or not exact_row_name.strip()
            or "\x00" in exact_row_name
        ):
            raise ValueError("exact_row_name 必须是非空且不含 NUL 的精确行文本")
        if not isinstance(liked, bool):
            raise TypeError("liked 必须是布尔值")

        located = await self._locate_visible(exact_row_name)
        menu = await self._open_menu(exact_row_name, located=located)
        menu_open = True
        try:
            if menu.liked == liked:
                return self._result(exact_row_name, liked, changed=False)

            await self.semantic.click_node(menu.snapshot, menu.state_button)
            await self._click_blank(menu.snapshot, menu.row)
            menu_open = False

            reopened = await self._open_menu(exact_row_name)
            menu_open = True
            try:
                if reopened.liked != liked:
                    raise ReadbackMismatch("点赞菜单状态读回未变为目标状态")
                return self._result(exact_row_name, liked, changed=True)
            finally:
                await self._click_blank(reopened.snapshot, reopened.row)
                menu_open = False
        finally:
            if menu_open:
                await self._click_blank(menu.snapshot, menu.row)

    @staticmethod
    def _result(
        exact_row_name: str,
        liked: bool,
        *,
        changed: bool,
    ) -> dict[str, Any]:
        return {
            "row_text": exact_row_name,
            "desired": liked,
            "changed": changed,
            "confirmation": UI_STATE_CONFIRMATION,
        }

    async def _locate_visible(
        self,
        exact_row_name: str,
    ) -> tuple[WindowSnapshot, UINode, UINode]:
        snapshot = await self.semantic.open_moments()
        for scrolls_used in range(MAX_SCROLL_ATTEMPTS + 1):
            row, viewport = self._locate_article(snapshot, exact_row_name)
            if _footer_visible(row, viewport):
                return snapshot, row, viewport
            if scrolls_used == MAX_SCROLL_ATTEMPTS:
                break

            footer_x, footer_y = _footer_point(row)
            viewport_bounds = viewport.bounds
            if viewport_bounds is None:
                raise SemanticDesktopError("朋友圈列表缺少可滚动边界")
            if not (
                viewport_bounds["x"]
                <= footer_x
                < viewport_bounds["x"] + viewport_bounds["w"]
            ):
                raise ReadbackMismatch("文章操作锚不在朋友圈列表横向范围内")
            direction = (
                "down"
                if footer_y >= viewport_bounds["y"] + viewport_bounds["h"]
                else "up"
            )
            self._check_write_result(
                await self.semantic.client.call_tool(
                    "scroll",
                    {
                        "at": self.semantic._screen_point(snapshot, viewport),
                        "direction": direction,
                        "amount": SCROLL_AMOUNT,
                    },
                    write=True,
                )
            )
            snapshot = await self.semantic.snapshot(MOMENTS_WINDOW_TITLE)
        raise ReadbackMismatch(
            f"滚动 {MAX_SCROLL_ATTEMPTS} 次后文章操作锚仍不在朋友圈列表内"
        )

    @staticmethod
    def _locate_article(
        snapshot: WindowSnapshot,
        exact_row_name: str,
    ) -> tuple[UINode, UINode]:
        root = snapshot.tree["tree"]
        matches = [
            item
            for item in walk_nodes(root)
            if item.role == "list item" and item.name == exact_row_name
            and item.states.get("visible") is not False
        ]
        if not matches:
            raise NodeNotFound("朋友圈中没有完整精确匹配的文章行")
        if len(matches) != 1:
            raise NodeAmbiguous("朋友圈中完整精确匹配的文章行不唯一")

        row = matches[0]
        if row.bounds is None:
            raise SemanticDesktopError("目标文章行缺少边界")
        nodes_by_path = {item.path: item for item in walk_nodes(root)}
        parent = nodes_by_path.get(row.path[:-1])
        if parent is None or not row.path:
            raise ReadbackMismatch("目标文章行没有所属列表")
        viewport: UINode | None = None
        for depth in range(len(row.path) - 1, -1, -1):
            ancestor = nodes_by_path.get(row.path[:depth])
            if (
                ancestor is not None
                and ancestor.role == "list"
                and ancestor.bounds is not None
                and ancestor.states.get("visible") is not False
                and ancestor.states.get("showing") is not False
            ):
                viewport = ancestor
                break
        if viewport is None:
            raise ReadbackMismatch("目标文章行没有带边界的列表视口")
        return row, viewport

    async def _open_menu(
        self,
        exact_row_name: str,
        *,
        located: tuple[WindowSnapshot, UINode, UINode] | None = None,
    ) -> _MenuState:
        if located is None:
            located = await self._locate_visible(exact_row_name)
        snapshot, row, _ = located
        await self._click_footer(snapshot, row)
        return await self._read_menu(exact_row_name)

    async def _click_footer(
        self,
        snapshot: WindowSnapshot,
        row: UINode,
    ) -> None:
        footer_x, footer_y = _footer_point(row)
        result = await self.semantic.click_node(
            snapshot,
            _point_node(footer_x, footer_y),
        )
        self._check_write_result(result)

    async def _click_blank(
        self,
        snapshot: WindowSnapshot,
        row: UINode,
    ) -> None:
        bounds = row.bounds
        if bounds is None:
            raise SemanticDesktopError("目标文章行缺少边界")
        blank_x = bounds["x"] + min(39, max(1, bounds["w"] // 2))
        blank_y = bounds["y"] + bounds["h"] - min(9, max(1, bounds["h"] // 2))
        result = await self.semantic.click_node(
            snapshot,
            _point_node(blank_x, blank_y),
        )
        self._check_write_result(result)

    async def _read_menu(self, exact_row_name: str) -> _MenuState:
        async def read() -> _MenuState:
            snapshot = await self.semantic.snapshot(MOMENTS_WINDOW_TITLE)
            root = snapshot.tree["tree"]
            rows = [
                item
                for item in walk_nodes(root)
                if item.role == "list item"
                and item.name == exact_row_name
                and item.states.get("visible") is not False
                and item.states.get("showing") is not False
            ]
            if len(rows) != 1:
                raise ReadbackMismatch("打开菜单后无法唯一重定位目标文章行")
            row = rows[0]
            nearby_buttons = [
                item
                for item in walk_nodes(root)
                if item.role == "button"
                and item.name in {"赞", "取消", "评论"}
                and item.bounds is not None
                and item.states.get("enabled") is True
                and _near_article(row, item)
            ]
            state_buttons = [
                item for item in nearby_buttons if item.name in {"赞", "取消"}
            ]
            comment_buttons = [
                item for item in nearby_buttons if item.name == "评论"
            ]
            if len(state_buttons) != 1 or len(comment_buttons) != 1:
                raise ReadbackMismatch("文章操作菜单没有唯一的赞/取消和评论按钮")
            return _MenuState(
                snapshot=snapshot,
                row=row,
                state_button=state_buttons[0],
                comment_button=comment_buttons[0],
            )

        return await self.semantic._wait_for(read, lambda _: True, "朋友圈点赞菜单")

    @staticmethod
    def _check_write_result(result: dict[str, Any]) -> None:
        if result.get("failed") is True:
            raise SemanticDesktopError("Pelorus 写入动作失败")
