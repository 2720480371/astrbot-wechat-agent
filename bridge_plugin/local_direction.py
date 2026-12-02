from __future__ import annotations

import io
import math
import re
import time
import warnings
from collections.abc import Sequence
from numbers import Real
from typing import Any

from PIL import Image

try:
    from .ui_snapshot import UISnapshot, _is_date_or_time_only
    from .wechat_config import TARGET
except ImportError:  # pragma: no cover - direct module loading in AstrBot
    from ui_snapshot import UISnapshot, _is_date_or_time_only
    from wechat_config import TARGET


_MAX_AGE_SECONDS = 2.0
_MAX_FUTURE_SECONDS = 0.25
_MAX_TEXT_LENGTH = 500

_BACKGROUND = (30, 30, 31)
_INCOMING = (47, 47, 48)
_OUTGOING = (53, 210, 141)
_COLOR_TOLERANCE = 3

_MIN_ANCHOR_PIXELS = 100
_MIN_ANCHOR_FRACTION = 0.15
_MIN_BACKGROUND_FRACTION = 0.10
_MIN_ROW_HEIGHT = 20

_PLACEHOLDER = re.compile(
    r"^[\[【<]"
    r"(?:图片|照片|语音|音频|视频|文件|表情|动画表情|链接|卡片|"
    r"位置|转账|红包|小程序|聊天记录|名片|"
    r"image|photo|voice|audio|video|file|sticker|emoji|link|card)"
    r"[\]】>]$",
    re.IGNORECASE,
)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _rect(value: Any) -> tuple[float, float, float, float] | None:
    if (
        not isinstance(value, Sequence)
        or isinstance(value, (str, bytes, bytearray))
        or len(value) != 4
    ):
        return None
    parsed = tuple(_number(part) for part in value)
    if any(part is None for part in parsed):
        return None
    x, y, width, height = (part for part in parsed if part is not None)
    if width <= 0 or height <= 0:
        return None
    return x, y, width, height


def _inside(
    inner: tuple[float, float, float, float],
    outer: tuple[float, float, float, float],
) -> bool:
    ix, iy, iw, ih = inner
    ox, oy, ow, oh = outer
    return (
        ix >= ox
        and iy >= oy
        and ix + iw <= ox + ow
        and iy + ih <= oy + oh
    )


def _intersect(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> tuple[float, float, float, float] | None:
    x1 = max(first[0], second[0])
    y1 = max(first[1], second[1])
    x2 = min(first[0] + first[2], second[0] + second[2])
    y2 = min(first[1] + first[3], second[1] + second[3])
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2 - x1, y2 - y1


def _is_plain_candidate(text: str) -> bool:
    return (
        bool(text.strip())
        and len(text) <= _MAX_TEXT_LENGTH
        and "\n" not in text
        and "\r" not in text
        and _PLACEHOLDER.fullmatch(text.strip()) is None
    )


def _matches_color(pixel: tuple[int, int, int], color: tuple[int, int, int]) -> bool:
    return all(
        abs(actual - expected) <= _COLOR_TOLERANCE
        for actual, expected in zip(pixel, color)
    )


def _pixels(
    image: Image.Image,
    box: tuple[int, int, int, int],
) -> list[tuple[int, int, int]]:
    cropped = image.crop(box)
    getter = getattr(cropped, "get_flattened_data", cropped.getdata)
    return list(getter())


def _color_fraction(
    pixels: Sequence[tuple[int, int, int]],
    color: tuple[int, int, int],
) -> tuple[int, float]:
    count = sum(_matches_color(pixel, color) for pixel in pixels)
    return count, count / len(pixels)


def _has_bubble_color(
    pixels: Sequence[tuple[int, int, int]],
    color: tuple[int, int, int],
) -> bool:
    count, fraction = _color_fraction(pixels, color)
    return count >= _MIN_ANCHOR_PIXELS and fraction >= _MIN_ANCHOR_FRACTION


def _has_central_background(pixels: Sequence[tuple[int, int, int]]) -> bool:
    count, fraction = _color_fraction(pixels, _BACKGROUND)
    return count >= _MIN_ANCHOR_PIXELS and fraction >= _MIN_ANCHOR_FRACTION


def _classify_candidates(
    payload: dict,
    snapshot: UISnapshot,
    candidates: list[str],
    image: bytes,
    now: float | None,
) -> list[str] | None:
    if not isinstance(payload, dict) or not isinstance(snapshot, UISnapshot):
        return None
    if snapshot.target_verified is not True:
        return None
    if not isinstance(snapshot.messages, list) or not all(
        isinstance(message, str) for message in snapshot.messages
    ):
        return None
    if not isinstance(candidates, list) or not all(
        isinstance(candidate, str) for candidate in candidates
    ):
        return None
    if not all(_is_plain_candidate(candidate) for candidate in candidates):
        return None
    if candidates and snapshot.messages[-len(candidates) :] != candidates:
        return None

    if (
        payload.get("schema") != 1
        or isinstance(payload.get("schema"), bool)
        or payload.get("target") != TARGET
    ):
        return None
    owner = payload.get("application_owner")
    if not isinstance(owner, str) or not owner:
        return None
    pid = payload.get("application_pid")
    if (snapshot.window_pid is None or isinstance(pid, bool)
            or not isinstance(pid, int) or pid != snapshot.window_pid):
        return None

    captured_at = _number(payload.get("captured_at"))
    current_time = _number(time.time() if now is None else now)
    if captured_at is None or current_time is None:
        return None
    age = current_time - captured_at
    if age > _MAX_AGE_SECONDS or age < -_MAX_FUTURE_SECONDS:
        return None

    root_rect = _rect(payload.get("root_rect"))
    message_rect = _rect(payload.get("message_rect"))
    if root_rect is None or message_rect is None or not _inside(message_rect, root_rect):
        return None

    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        return None
    rows: list[tuple[str, tuple[float, float, float, float]]] = []
    object_paths: set[str] = set()
    for raw_row in raw_rows:
        if not isinstance(raw_row, dict):
            return None
        text = raw_row.get("text")
        rect = _rect(raw_row.get("rect"))
        object_path = raw_row.get("object_path")
        if (
            not isinstance(text, str)
            or rect is None
            or not isinstance(object_path, str)
            or not object_path
            or object_path in object_paths
        ):
            return None
        object_paths.add(object_path)
        stripped = text.strip()
        if stripped and not _is_date_or_time_only(stripped):
            rows.append((stripped, rect))

    if [text for text, _ in rows] != snapshot.messages:
        return None
    if len(candidates) > len(rows):
        return None
    candidate_rows = rows[len(rows) - len(candidates) :] if candidates else []

    if not isinstance(image, (bytes, bytearray, memoryview)):
        return None
    if not bytes(image).startswith(b"\x89PNG\r\n\x1a\n"):
        return None

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(bytes(image))) as opened:
            if opened.format != "PNG":
                return None
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > 50_000_000:
                return None
            opened.load()
            frame = opened.convert("RGB")
    if not frame.size[0] or not frame.size[1]:
        return None

    root_x, root_y, root_width, root_height = root_rect
    root_aspect = root_width / root_height
    image_aspect = frame.size[0] / frame.size[1]
    if abs(image_aspect / root_aspect - 1.0) > 0.02:
        return None

    scale_x = frame.size[0] / root_width
    scale_y = frame.size[1] / root_height

    def mapped_rect(
        rect: tuple[float, float, float, float],
    ) -> tuple[int, int, int, int]:
        x, y, w, h = rect
        left = round((x - root_x) * scale_x)
        top = round((y - root_y) * scale_y)
        right = round((x + w - root_x) * scale_x)
        bottom = round((y + h - root_y) * scale_y)
        return left, top, right, bottom

    message_left, message_top, message_right, message_bottom = mapped_rect(
        message_rect
    )
    message_pixels = _pixels(
        frame,
        (message_left, message_top, message_right, message_bottom),
    )
    _, background_fraction = _color_fraction(message_pixels, _BACKGROUND)
    background_verified = background_fraction >= _MIN_BACKGROUND_FRACTION

    directions: list[str] = []
    for _, row_rect in candidate_rows:
        visible = _intersect(row_rect, message_rect)
        if visible is None:
            return None
        left, top, right, bottom = mapped_rect(visible)
        if right - left <= 0 or bottom - top < _MIN_ROW_HEIGHT:
            return None

        anchor_top, anchor_bottom = top, bottom
        anchor_start = round(80 * scale_x)
        anchor_middle = round(115 * scale_x)
        anchor_end = round(80 * scale_x)
        anchor_far_edge = round(115 * scale_x)
        left_anchor = _pixels(
            frame,
            (
                left + anchor_start,
                anchor_top,
                left + anchor_middle,
                anchor_bottom,
            ),
        )
        right_anchor = _pixels(
            frame,
            (
                right - anchor_far_edge,
                anchor_top,
                right - anchor_end,
                anchor_bottom,
            ),
        )
        if not left_anchor or not right_anchor:
            return None

        incoming = _has_bubble_color(left_anchor, _INCOMING)
        outgoing = _has_bubble_color(right_anchor, _OUTGOING)
        if incoming == outgoing:
            return None

        central_left = left + round((right - left) * 0.4)
        central_right = left + round((right - left) * 0.6)
        central_pixels = _pixels(
            frame,
            (central_left, top, central_right, bottom),
        )
        if not central_pixels:
            return None
        if not background_verified and not _has_central_background(central_pixels):
            return None

        directions.append("incoming" if incoming else "outgoing")

    return directions


def classify_candidates(
    payload: dict,
    snapshot: UISnapshot,
    candidates: list[str],
    image: bytes,
    *,
    now: float | None = None,
) -> list[str] | None:
    """Classify visible plain-text candidates, returning ``None`` on ambiguity."""

    try:
        return _classify_candidates(payload, snapshot, candidates, image, now)
    except Exception:  # noqa: BLE001
        return None
