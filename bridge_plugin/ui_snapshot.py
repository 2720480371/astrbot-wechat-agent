from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from numbers import Real
from typing import Any

try:
    from .wechat_config import TARGET
except ImportError:  # pragma: no cover - direct module loading in AstrBot
    from wechat_config import TARGET


_Bounds = tuple[float, float, float, float]

_TIME_TOKEN = r"(?:[01]?\d|2[0-3])[:：][0-5]\d(?::[0-5]\d)?"
_DATE_TOKEN = (
    r"(?:(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日?"
    r"|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{1,2}[-/.]\d{1,2}(?:[-/.]\d{2,4})?"
    r"|今天|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天])"
)
_DATE_OR_TIME = re.compile(
    rf"^(?:(?:今天|昨天|前天|上午|下午|中午|晚上|凌晨)\s*)?"
    rf"(?:{_DATE_TOKEN}(?:\s*{_TIME_TOKEN})?|{_TIME_TOKEN})$"
)


@dataclass(frozen=True)
class UISnapshot:
    window_id: int
    target_verified: bool
    messages: list[str]
    draft: str
    send_enabled: bool
    input_point: tuple[int, int] | None
    target_row_point: tuple[int, int] | None
    window_pid: int | None = None


def _name(node: Mapping[str, Any]) -> str:
    value = node.get("name")
    return value if isinstance(value, str) else ""


def _role(node: Mapping[str, Any]) -> str:
    value = node.get("role")
    return value if isinstance(value, str) else ""


def _walk(
    node: Mapping[str, Any],
    ancestors: tuple[Mapping[str, Any], ...] = (),
) -> Iterator[tuple[Mapping[str, Any], tuple[Mapping[str, Any], ...]]]:
    yield node, ancestors
    children = node.get("children")
    if not isinstance(children, list):
        return
    for child in children:
        if isinstance(child, Mapping):
            yield from _walk(child, ancestors + (node,))


def _outermost_matches(
    records: list[
        tuple[Mapping[str, Any], tuple[Mapping[str, Any], ...]]
    ],
    predicate: Any,
) -> list[Mapping[str, Any]]:
    matches = [
        (node, ancestors)
        for node, ancestors in records
        if predicate(node)
    ]
    match_ids = {id(node) for node, _ in matches}
    return [
        node
        for node, ancestors in matches
        if not any(id(ancestor) in match_ids for ancestor in ancestors)
    ]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _rect(value: Any) -> _Bounds | None:
    if isinstance(value, Mapping):
        values = (
            value.get("x"),
            value.get("y"),
            value.get("w"),
            value.get("h"),
        )
    elif (
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes, bytearray))
        and len(value) == 4
    ):
        values = tuple(value)
    else:
        return None

    parsed = tuple(_number(part) for part in values)
    if any(part is None for part in parsed):
        return None
    x, y, w, h = (part for part in parsed if part is not None)
    if w <= 0 or h <= 0:
        return None
    return x, y, w, h


def _node_bounds(node: Mapping[str, Any] | None) -> _Bounds | None:
    return _rect(node.get("bounds")) if node is not None else None


def _window_mapper(
    payload: Mapping[str, Any],
) -> Any:
    window = _rect(payload.get("rect"))
    tree = payload.get("tree")
    root = _node_bounds(tree) if isinstance(tree, Mapping) else None
    if window is None or root is None:
        return None

    wx, wy, ww, wh = window
    rx, ry, rw, rh = root

    def map_point(point: tuple[float, float]) -> tuple[int, int] | None:
        x, y = point
        if not (rx <= x <= rx + rw and ry <= y <= ry + rh):
            return None
        screen_x = wx + ((x - rx) * ww / rw)
        screen_y = wy + ((y - ry) * wh / rh)
        return round(screen_x), round(screen_y)

    return map_point


def _center(bounds: _Bounds) -> tuple[float, float]:
    x, y, w, h = bounds
    return x + w / 2, y + h / 2


def _map_bounds_center(
    bounds: _Bounds | None,
    mapper: Any,
) -> tuple[int, int] | None:
    if bounds is None or mapper is None:
        return None
    return mapper(_center(bounds))


def _state_is_true(node: Mapping[str, Any], key: str) -> bool:
    states = node.get("states")
    if not isinstance(states, Mapping):
        return False
    return states.get(key) is True


def _edge_right(bounds: _Bounds) -> float:
    x, _, w, _ = bounds
    return x + w


def _edge_bottom(bounds: _Bounds) -> float:
    _, y, _, h = bounds
    return y + h


def _horizontal_overlap(left: _Bounds, right: _Bounds) -> bool:
    lx, _, lw, _ = left
    rx, _, rw, _ = right
    return min(lx + lw, rx + rw) > max(lx, rx)


def _select_editor(
    text_nodes: list[Mapping[str, Any]],
    target_name: str,
    message_bounds: _Bounds | None,
    send_bounds: _Bounds | None,
) -> Mapping[str, Any] | None:
    if not text_nodes:
        return None

    scored: list[tuple[int, int, Mapping[str, Any]]] = []
    for index, node in enumerate(text_nodes):
        bounds = _node_bounds(node)
        score = 100 if _name(node) == target_name else 0
        if _state_is_true(node, "editable"):
            score += 30

        if message_bounds is not None and bounds is not None:
            if (
                _horizontal_overlap(message_bounds, bounds)
                and bounds[1] >= _edge_bottom(message_bounds)
            ):
                score += 80
            elif bounds[1] < message_bounds[1]:
                score -= 100

        if send_bounds is not None and bounds is not None:
            if _horizontal_overlap(send_bounds, bounds):
                score += 10
            if bounds[1] <= _edge_bottom(send_bounds):
                score += 10
        scored.append((score, index, node))

    scored.sort(key=lambda item: item[0], reverse=True)
    best_score = scored[0][0]
    best = [item for item in scored if item[0] == best_score]
    if len(best) == 1:
        return best[0][2]

    exact = [node for node in text_nodes if _name(node) == target_name]
    editable = [
        node for node in text_nodes if _state_is_true(node, "editable")
    ]
    if len(text_nodes) == 1:
        return text_nodes[0]
    if len(exact) == 1 and not editable:
        return exact[0]
    if len(editable) == 1 and not exact:
        return editable[0]
    return None


def _fallback_input_point(
    message_bounds: _Bounds | None,
    send_bounds: _Bounds | None,
) -> tuple[float, float] | None:
    if message_bounds is None or send_bounds is None:
        return None
    mx, my, mw, mh = message_bounds
    _, send_y, _, send_h = send_bounds
    message_bottom = my + mh
    send_bottom = send_y + send_h
    if send_y < message_bottom or send_bottom <= message_bottom:
        return None

    # The messages' horizontal span defines the chat column; the vertical gap
    # between that list and the send control is the editor region.
    return mx + mw / 2, message_bottom + (send_y - message_bottom) / 2


def _target_row_matches(node: Mapping[str, Any], target_name: str) -> bool:
    if _role(node) != "list item":
        return False
    name = _name(node)
    if not name:
        return False
    first_line = name.splitlines()[0].strip()
    return first_line == target_name or first_line.startswith(target_name + " ")


def _is_date_or_time_only(text: str) -> bool:
    return _DATE_OR_TIME.fullmatch(" ".join(text.split())) is not None


def count_target_rows(payload: Mapping[str, Any], target_name: str) -> int:
    """Count matching conversation rows in the visible left-side 会话 list."""
    if not isinstance(payload, Mapping):
        raise TypeError("Pelorus snapshot 顶层必须是对象")
    target = target_name.strip()
    if not target:
        raise ValueError("target_name 不能为空")
    tree = payload.get("tree")
    if not isinstance(tree, Mapping):
        return 0
    records = list(_walk(tree))
    conversation_lists = _outermost_matches(
        records,
        lambda node: _role(node) == "list" and _name(node) == "会话",
    )
    if len(conversation_lists) != 1:
        return 0
    return sum(
        1
        for node, _ in _walk(conversation_lists[0])
        if _target_row_matches(node, target)
    )


def parse_snapshot(
    payload: Mapping[str, Any],
    target_name: str = TARGET,
) -> UISnapshot:
    """Parse one Pelorus window tree without inferring message direction.

    Ambiguous controls fail closed: duplicate matching headers make
    ``target_verified`` false, duplicate matching rows and unlocatable
    controls produce ``None`` coordinates. Callers must check
    ``target_verified`` before switching conversations.
    """

    if not isinstance(payload, Mapping):
        raise TypeError("Pelorus snapshot 顶层必须是对象")
    target = target_name.strip()
    if not target:
        raise ValueError("target_name 不能为空")

    window_id = payload.get("id")
    if not isinstance(window_id, int) or isinstance(window_id, bool):
        raise ValueError("Pelorus snapshot 缺少有效整数窗口 id")

    tree = payload.get("tree")
    if not isinstance(tree, Mapping):
        return UISnapshot(window_id, False, [], "", False, None, None)

    records = list(_walk(tree))

    def in_conversation_list(
        node: Mapping[str, Any],
        ancestors: tuple[Mapping[str, Any], ...],
    ) -> bool:
        return any(
            _role(ancestor) == "list" and _name(ancestor) in {"消息", "会话"}
            for ancestor in ancestors
        )

    header_matches = _outermost_matches(
        records,
        lambda node: _role(node) == "label" and _name(node) == target,
    )
    header_ids = {id(node) for node in header_matches}
    header_matches = [
        (node, ancestors)
        for node, ancestors in records
        if id(node) in header_ids and not in_conversation_list(node, ancestors)
    ]
    target_verified = len(header_matches) == 1

    message_lists = _outermost_matches(
        records,
        lambda node: _role(node) == "list" and _name(node) == "消息",
    )
    messages: list[str] = []
    message_bounds = (
        _node_bounds(message_lists[0]) if len(message_lists) == 1 else None
    )
    if len(message_lists) == 1:
        for node, _ in _walk(message_lists[0]):
            if _role(node) != "list item":
                continue
            text = _name(node).strip()
            if text and not _is_date_or_time_only(text):
                messages.append(text)

    conversation_lists = _outermost_matches(
        records,
        lambda node: _role(node) == "list" and _name(node) == "会话",
    )
    target_rows: list[Mapping[str, Any]] = []
    if len(conversation_lists) == 1:
        target_rows = [
            node
            for node, _ in _walk(conversation_lists[0])
            if _target_row_matches(node, target)
        ]
    if len(target_rows) > 1:
        target_verified = False

    send_buttons = _outermost_matches(
        records,
        lambda node: _role(node) == "button" and _name(node) == "发送",
    )
    send_button = send_buttons[0] if len(send_buttons) == 1 else None
    send_enabled = (
        _state_is_true(send_button, "enabled")
        if send_button is not None
        else False
    )
    send_bounds = _node_bounds(send_button)

    text_nodes = [
        node for node, _ in records if _role(node) == "text"
    ]
    editor = _select_editor(
        text_nodes,
        target,
        message_bounds,
        send_bounds,
    )
    draft_value = editor.get("text") if editor is not None else None
    draft = draft_value if isinstance(draft_value, str) else ""

    mapper = _window_mapper(payload)
    input_point = _map_bounds_center(_node_bounds(editor), mapper)
    if input_point is None and mapper is not None:
        fallback = _fallback_input_point(message_bounds, send_bounds)
        input_point = mapper(fallback) if fallback is not None else None

    target_row_point = (
        _map_bounds_center(_node_bounds(target_rows[0]), mapper)
        if len(target_rows) == 1
        else None
    )

    return UISnapshot(
        window_id=window_id,
        target_verified=target_verified,
        messages=messages,
        draft=draft,
        send_enabled=send_enabled,
        input_point=input_point,
        target_row_point=target_row_point,
    )
