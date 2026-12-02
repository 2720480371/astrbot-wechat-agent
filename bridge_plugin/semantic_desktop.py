from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

if __package__:
    from .pelorus_client import PelorusClient, PelorusError
else:
    from pelorus_client import PelorusClient, PelorusError


MAIN_WINDOW_TITLE = "微信"
MOMENTS_WINDOW_TITLE = "朋友圈"
FILE_DIALOG_TITLE = "选择文件"
DEFAULT_WAIT_SECONDS = 5.0


class SemanticDesktopError(PelorusError):
    """结构树查询或可回读动作未达到预期。"""


class NodeNotFound(SemanticDesktopError):
    """结构树中没有匹配控件。"""


class NodeAmbiguous(SemanticDesktopError):
    """结构树中匹配控件不唯一。"""


class ReadbackMismatch(SemanticDesktopError):
    """写动作后的结构树读回与预期不一致。"""


@dataclass(frozen=True)
class WindowSnapshot:
    window: dict[str, Any]
    tree: dict[str, Any]


@dataclass(frozen=True)
class UINode:
    role: str
    name: str
    text: str
    bounds: dict[str, int] | None
    states: dict[str, Any]
    depth: int
    path: tuple[int, ...]
    raw: Mapping[str, Any]


@dataclass(frozen=True)
class MomentsPublishResult:
    window_id: int
    caption: str
    image_path: str
    privacy: str
    row_count_before: int
    row_count_after: int
    confirmation: str = "ui-submitted-not-delivery-confirmed"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _bounds(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    values = {key: raw.get(key) for key in ("x", "y", "w", "h")}
    if not all(_is_int(value) for value in values.values()):
        return None
    x, y, w, h = (
        values["x"],
        values["y"],
        values["w"],
        values["h"],
    )
    if w <= 0 or h <= 0:
        return None
    return {"x": x, "y": y, "w": w, "h": h}


def walk_nodes(
    root: Mapping[str, Any],
    *,
    max_depth: int | None = None,
    path: tuple[int, ...] = (),
    depth: int = 0,
) -> Iterator[UINode]:
    """按 Pelorus 树顺序遍历，并保留兄弟索引路径。"""
    if not isinstance(root, Mapping):
        raise TypeError("结构树节点必须是对象")
    node = UINode(
        role=str(root.get("role") or ""),
        name=root.get("name") if isinstance(root.get("name"), str) else "",
        text=root.get("text") if isinstance(root.get("text"), str) else "",
        bounds=_bounds(root.get("bounds")),
        states=dict(root.get("states"))
        if isinstance(root.get("states"), Mapping)
        else {},
        depth=depth,
        path=path,
        raw=root,
    )
    yield node
    if max_depth is not None and depth >= max_depth:
        return
    children = root.get("children")
    if not isinstance(children, list):
        return
    for index, child in enumerate(children):
        if isinstance(child, Mapping):
            yield from walk_nodes(
                child,
                max_depth=max_depth,
                path=path + (index,),
                depth=depth + 1,
            )


def query_nodes(
    root: Mapping[str, Any],
    *,
    role: str | None = None,
    target: str | None = None,
    exact: bool = True,
    require_bounds: bool = False,
    enabled: bool | None = None,
    editable: bool | None = None,
) -> list[UINode]:
    """在单棵 Pelorus 树中查询节点；target 同时匹配 name 和 text。"""
    result: list[UINode] = []
    needle = target.strip() if isinstance(target, str) else None
    for node in walk_nodes(root):
        if role is not None and node.role != role:
            continue
        if needle is not None:
            values = (node.name, node.text)
            if exact:
                matched = needle in values
            else:
                matched = any(needle in value for value in values)
            if not matched:
                continue
        if require_bounds and node.bounds is None:
            continue
        if enabled is not None and node.states.get("enabled") is not enabled:
            continue
        if editable is not None and node.states.get("editable") is not editable:
            continue
        result.append(node)
    return result


class SemanticDesktop:
    """基于 Pelorus 结构树和可回读动作的微信桌面操作集。

    调用方持有全局操作锁，并负责暂停/恢复后台监听。本类不截屏，
    不执行 OCR，也不隐式重试写动作。
    """

    def __init__(
        self,
        client: PelorusClient,
        *,
        wait_seconds: float = DEFAULT_WAIT_SECONDS,
        native=None,
    ) -> None:
        if wait_seconds <= 0:
            raise ValueError("wait_seconds 必须大于 0")
        self.client = client
        self.wait_seconds = wait_seconds
        self.native = native

    async def _window(
        self,
        title: str,
        *,
        desktop: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = await self.client.desktop() if desktop is None else desktop
        candidates = [
            window
            for window in payload.get("windows", [])
            if isinstance(window, dict)
            and window.get("title") == title
            and _is_int(window.get("id"))
            and isinstance(window.get("rect"), list)
            and len(window["rect"]) == 4
        ]
        if not candidates:
            raise NodeNotFound(f"没有标题为“{title}”的窗口")
        if len(candidates) > 1:
            focused = [window for window in candidates if window.get("focused")]
            if len(focused) == 1:
                return focused[0]
            raise NodeAmbiguous(f"标题为“{title}”的窗口不唯一")
        return candidates[0]

    async def find_window(
        self,
        title: str = MAIN_WINDOW_TITLE,
    ) -> tuple[dict[str, Any], bool]:
        try:
            return await self._window(title), True
        except NodeNotFound:
            return await self._window(title), False

    async def snapshot(
        self,
        title: str = MAIN_WINDOW_TITLE,
        *,
        desktop: dict[str, Any] | None = None,
    ) -> WindowSnapshot:
        window = await self._window(title, desktop=desktop)
        if self.native is not None and title != MAIN_WINDOW_TITLE:
            main = await self._window(MAIN_WINDOW_TITLE)
            payload = await self.native.controls(
                window_rect=window["rect"], main_window_rect=main["rect"],
            )
            if payload.get("truncated"):
                raise ReadbackMismatch("底层控件树被截断，拒绝据此操作")
            root = self._normalize_controls(payload["tree"])
            if not _bounds(root.get("bounds")):
                raise ReadbackMismatch("底层窗口树缺少有效根边界")
            return WindowSnapshot(window=window, tree={"id": window["id"], "tree": root,
                                                       "source": "native-atspi"})
        tree = await self.client._request_json(
            "GET",
            f"/api/pelorus/window/{window['id']}/tree",
        )
        root = tree.get("tree")
        if not isinstance(root, dict):
            raise ReadbackMismatch(f"窗口“{title}”的结构树缺少根节点")
        if not _bounds(root.get("bounds")):
            raise ReadbackMismatch(f"窗口“{title}”的结构树缺少有效根边界")
        return WindowSnapshot(window=window, tree=tree)

    @staticmethod
    def _normalize_controls(node: dict[str, Any]) -> dict[str, Any]:
        bounds = node.get("bounds")
        states = node.get("states", [])
        role = node.get("role", "")
        return {
            "role": {"push button": "button", "entry": "text"}.get(role, role),
            "name": node.get("name", ""), "text": node.get("text", ""),
            "bounds": dict(zip(("x", "y", "w", "h"), bounds)) if bounds else None,
            "states": {"enabled": "enabled" in states and node.get("visible", False),
                       "editable": "editable" in states, "focused": "focused" in states,
                       "visible": "visible" in states, "showing": "showing" in states},
            "children": [SemanticDesktop._normalize_controls(child) for child in node.get("children", [])],
        }

    def _screen_point(
        self,
        snapshot: WindowSnapshot,
        node: UINode,
    ) -> list[int]:
        node_bounds = node.bounds
        root_bounds = _bounds(snapshot.tree["tree"].get("bounds"))
        rect = snapshot.window.get("rect")
        if node_bounds is None or root_bounds is None:
            raise SemanticDesktopError("控件没有可映射的结构树边界")
        if not (
            isinstance(rect, list)
            and len(rect) == 4
            and all(_is_int(value) for value in rect)
            and rect[2] > 0
            and rect[3] > 0
        ):
            raise SemanticDesktopError("窗口边界无效")
        x = node_bounds["x"] + node_bounds["w"] / 2
        y = node_bounds["y"] + node_bounds["h"] / 2
        screen_x = rect[0] + (
            (x - root_bounds["x"]) * rect[2] / root_bounds["w"]
        )
        screen_y = rect[1] + (
            (y - root_bounds["y"]) * rect[3] / root_bounds["h"]
        )
        point = [round(screen_x), round(screen_y)]
        if not (
            rect[0] <= point[0] < rect[0] + rect[2]
            and rect[1] <= point[1] < rect[1] + rect[3]
        ):
            raise SemanticDesktopError("结构树控件映射到了窗口外")
        return point

    async def click_node(self, snapshot: WindowSnapshot, node: UINode) -> dict[str, Any]:
        if not node.states.get("enabled", False):
            raise SemanticDesktopError("拒绝点击未启用控件")
        result = await self.client.call_tool(
            "click",
            {"at": self._screen_point(snapshot, node)},
            write=True,
        )
        if result.get("failed") is True:
            raise SemanticDesktopError("Pelorus 点击动作失败")
        return result

    async def click_text(
        self,
        target: str,
        *,
        window_title: str = MAIN_WINDOW_TITLE,
        role: str = "button",
        exact: bool = True,
    ) -> dict[str, Any]:
        if not target.strip():
            raise ValueError("target 不能为空")
        snapshot = await self.snapshot(window_title)
        matches = query_nodes(
            snapshot.tree["tree"],
            role=role,
            target=target,
            exact=exact,
            require_bounds=True,
            enabled=True,
        )
        if not matches:
            raise NodeNotFound(f"没有可点击的“{target}”")
        if len(matches) != 1:
            raise NodeAmbiguous(f"可点击的“{target}”不唯一")
        return await self.click_node(snapshot, matches[0])

    async def fill_input(
        self,
        value: str,
        *,
        window_title: str = MAIN_WINDOW_TITLE,
        target: str | None = None,
        replace: bool = True,
    ) -> dict[str, Any]:
        if "\x00" in value:
            raise ValueError("输入内容不能包含 NUL")
        snapshot = await self.snapshot(window_title)
        matches = query_nodes(
            snapshot.tree["tree"],
            role="text",
            target=target,
            require_bounds=True,
            enabled=True,
            editable=True,
        )
        if not matches:
            raise NodeNotFound(f"窗口“{window_title}”没有可填写的唯一输入框")
        if len(matches) != 1:
            raise NodeAmbiguous(f"窗口“{window_title}”的输入框不唯一")
        await self.click_node(snapshot, matches[0])
        await self.client.call_tool(
            "type",
            {"text": value, "replace": replace},
            write=True,
        )

        async def readback() -> dict[str, Any]:
            current = await self.snapshot(window_title)
            fields = query_nodes(
                current.tree["tree"],
                role="text",
                target=target,
                require_bounds=True,
                enabled=True,
                editable=True,
            )
            if len(fields) != 1:
                raise ReadbackMismatch("填写后无法唯一定位输入框")
            return {"value": fields[0].text, "window_id": current.window["id"]}

        def matches_readback(item: dict[str, Any]) -> bool:
            current = item["value"]
            if replace:
                return current == value
            return current.endswith(value)

        state = await self._wait_for(readback, matches_readback, "输入框内容")
        return state

    async def _wait_for(
        self,
        read: Callable[[], Any],
        predicate: Callable[[Any], bool],
        label: str,
    ) -> Any:
        deadline = asyncio.get_running_loop().time() + self.wait_seconds
        last: Any = None
        while True:
            try:
                last = await read()
            except (NodeNotFound, ReadbackMismatch) as error:
                last = error
            else:
                if predicate(last):
                    return last
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.15)
        raise ReadbackMismatch(f"{label}读回超时: {last!r}")

    async def open_moments(self) -> WindowSnapshot:
        try:
            return await self.snapshot(MOMENTS_WINDOW_TITLE)
        except NodeNotFound:
            pass
        await self.click_text("朋友圈")

        async def find() -> tuple[dict[str, Any], bool]:
            return await self.find_window(MOMENTS_WINDOW_TITLE)

        _, _ = await self._wait_for(find, lambda item: item[1], "朋友圈窗口")
        snapshot = await self.snapshot(MOMENTS_WINDOW_TITLE)
        if not query_nodes(snapshot.tree["tree"], role="list", target="朋友圈"):
            raise ReadbackMismatch("朋友圈窗口缺少“朋友圈”列表")
        if not query_nodes(
            snapshot.tree["tree"],
            role="button",
            target="发表",
            require_bounds=True,
        ):
            raise ReadbackMismatch("朋友圈窗口缺少“发表”按钮")
        return snapshot

    @staticmethod
    def _rows(tree: Mapping[str, Any]) -> list[tuple[str, tuple[int, int, int, int] | None]]:
        return [
            (
                node.name,
                (
                    node.bounds["x"],
                    node.bounds["y"],
                    node.bounds["w"],
                    node.bounds["h"],
                )
                if node.bounds
                else None,
            )
            for node in query_nodes(tree, role="list item")
        ]

    async def publish_moment(
        self,
        image_path: str,
        caption: str,
    ) -> MomentsPublishResult:
        """提交一条带图片的朋友圈；列表变化仅证明界面提交，调用方核对原生结果。"""
        image = image_path.strip()
        text = caption.strip()
        if not image or "\x00" in image:
            raise ValueError("image_path 必须是非空路径")
        if not text or "\x00" in text:
            raise ValueError("caption 必须是非空文本")

        moments = await self.open_moments()
        if query_nodes(moments.tree["tree"], role="text", editable=True):
            raise SemanticDesktopError("朋友圈已有编辑草稿，拒绝覆盖")
        before_rows = self._rows(moments.tree["tree"])

        entry_buttons = query_nodes(
            moments.tree["tree"],
            role="button",
            target="发表",
            require_bounds=True,
            enabled=True,
        )
        if not entry_buttons:
            raise NodeNotFound("朋友圈没有“发表”入口")
        entry = min(entry_buttons, key=lambda node: node.bounds["y"])
        await self.click_node(moments, entry)

        dialog = await self._wait_for(
            lambda: self._window(FILE_DIALOG_TITLE),
            lambda _: True,
            "图片选择器",
        )
        files = await self.snapshot(FILE_DIALOG_TITLE, desktop={
            "windows": [dialog],
        })
        fields = query_nodes(
            files.tree["tree"],
            role="text",
            require_bounds=True,
            enabled=True,
            editable=True,
        )
        if len(fields) != 1:
            raise NodeAmbiguous("图片选择器的文件名输入框不唯一")
        await self.click_node(files, fields[0])
        await self.client.call_tool(
            "type",
            {"text": image, "replace": True},
            write=True,
        )

        async def file_readback() -> str:
            current = await self.snapshot(FILE_DIALOG_TITLE)
            current_fields = query_nodes(
                current.tree["tree"],
                role="text",
                require_bounds=True,
                enabled=True,
                editable=True,
            )
            return current_fields[0].text if len(current_fields) == 1 else ""

        await self._wait_for(
            file_readback,
            lambda value: value == image,
            "图片路径",
        )
        await self.client.call_tool("key", {"keys": "Return"}, write=True)

        async def composer() -> WindowSnapshot:
            current = await self.snapshot(MOMENTS_WINDOW_TITLE)
            buttons = query_nodes(
                current.tree["tree"],
                role="button",
                target="发表",
                require_bounds=True,
                enabled=True,
            )
            editors = query_nodes(
                current.tree["tree"],
                role="text",
                require_bounds=True,
                enabled=True,
                editable=True,
            )
            if len(buttons) < 2 or len(editors) != 1:
                raise ReadbackMismatch("朋友圈编辑区尚未就绪")
            return current

        edited = await self._wait_for(
            composer,
            lambda _: True,
            "朋友圈编辑区",
        )
        editor = query_nodes(
            edited.tree["tree"],
            role="text",
            require_bounds=True,
            enabled=True,
            editable=True,
        )[0]
        await self.click_node(edited, editor)
        await self.client.call_tool(
            "type",
            {"text": text, "replace": True},
            write=True,
        )

        async def caption_ok() -> dict[str, Any]:
            current = await self.snapshot(MOMENTS_WINDOW_TITLE)
            editors = query_nodes(
                current.tree["tree"],
                role="text",
                require_bounds=True,
                enabled=True,
                editable=True,
            )
            return {
                "snapshot": current,
                "caption": editors[0].text if len(editors) == 1 else None,
            }

        state = await self._wait_for(
            caption_ok,
            lambda item: item["caption"] == text,
            "朋友圈正文",
        )
        edited = state["snapshot"]
        public_scope = query_nodes(
            edited.tree["tree"],
            role="label",
            target="公开",
        )
        if not public_scope:
            raise ReadbackMismatch("朋友圈可读回公开范围，未点击发布")
        privacy = "公开"
        buttons = query_nodes(
            edited.tree["tree"],
            role="button",
            target="发表",
            require_bounds=True,
            enabled=True,
        )
        publish = max(
            buttons,
            key=lambda node: node.bounds["w"] * node.bounds["h"],
        )
        await self.click_node(edited, publish)

        async def published() -> tuple[list[tuple[str, Any]], WindowSnapshot]:
            current = await self.snapshot(MOMENTS_WINDOW_TITLE)
            return self._rows(current.tree["tree"]), current

        rows, after = await self._wait_for(
            published,
            lambda item: item[0] != before_rows
            and not query_nodes(
                item[1].tree["tree"],
                role="text",
                editable=True,
            ),
            "朋友圈发布结果",
        )
        return MomentsPublishResult(
            window_id=after.window["id"],
            caption=text,
            image_path=image,
            privacy=privacy,
            row_count_before=len(before_rows),
            row_count_after=len(rows),
        )

    async def close_window(
        self,
        title: str,
        *,
        role: str = "button",
        target: str = "关闭",
    ) -> None:
        snapshot = await self.snapshot(title)
        matches = query_nodes(
            snapshot.tree["tree"],
            role=role,
            target=target,
            require_bounds=True,
            enabled=True,
        )
        if len(matches) != 1:
            raise NodeAmbiguous(f"窗口“{title}”的关闭控件不唯一")
        await self.click_node(snapshot, matches[0])

        async def absent() -> bool:
            try:
                await self._window(title)
            except NodeNotFound:
                return True
            return False

        await self._wait_for(absent, bool, f"关闭“{title}”")
