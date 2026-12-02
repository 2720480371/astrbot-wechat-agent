from __future__ import annotations

import io
import sys
import unittest
from dataclasses import replace
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from local_direction import TARGET, classify_candidates
from ui_snapshot import UISnapshot

BACKGROUND = (30, 30, 31)
INCOMING = (47, 47, 48)
OUTGOING = (53, 210, 141)
ROOT_RECT = [100.0, 50.0, 900.0, 500.0]
MESSAGE_RECT = [170.0, 100.0, 724.0, 360.0]
CAPTURED_AT = 1_000.0


def make_case(
    messages: list[str],
    directions: list[str],
    *,
    scale: float = 2.0,
    theme: tuple[tuple[int, int, int], tuple[int, int, int]] = (
        INCOMING,
        OUTGOING,
    ),
    include_time: bool = False,
) -> tuple[dict, UISnapshot, bytes]:
    rows: list[dict] = []
    for index, message in enumerate(messages):
        rows.append(
            {
                "text": message,
                "rect": [
                    MESSAGE_RECT[0],
                    110.0 + index * 72.0,
                    MESSAGE_RECT[2],
                    55.0,
                ],
                "object_path": f"/org/a11y/atspi/accessible/{index + 1}",
            }
        )
    if include_time:
        rows.insert(
            1,
            {
                "text": "12:30",
                "rect": [MESSAGE_RECT[0], 162.0, MESSAGE_RECT[2], 18.0],
                "object_path": "/org/a11y/atspi/accessible/time",
            },
        )

    payload = {
        "schema": 1,
        "target": TARGET,
        "captured_at": CAPTURED_AT,
        "application_owner": ":1.0",
        "application_pid": 219,
        "root_rect": list(ROOT_RECT),
        "message_rect": list(MESSAGE_RECT),
        "rows": rows,
    }
    snapshot = UISnapshot(
        window_id=7,
        target_verified=True,
        messages=list(messages),
        draft="",
        send_enabled=False,
        input_point=None,
        target_row_point=None,
        window_pid=219,
    )

    image = Image.new(
        "RGB",
        (round(ROOT_RECT[2] * scale), round(ROOT_RECT[3] * scale)),
        BACKGROUND,
    )
    draw = ImageDraw.Draw(image)
    message_left = round((MESSAGE_RECT[0] - ROOT_RECT[0]) * scale)
    message_right = round(
        (MESSAGE_RECT[0] + MESSAGE_RECT[2] - ROOT_RECT[0]) * scale
    )
    for index, direction in enumerate(directions):
        top = round((110.0 + index * 72.0 - ROOT_RECT[1]) * scale)
        bottom = round((165.0 + index * 72.0 - ROOT_RECT[1]) * scale)
        color = theme[0] if direction == "incoming" else theme[1]
        if direction == "incoming":
            bubble = (
                message_left + round(88 * scale),
                top + round(4 * scale),
                message_left + round(330 * scale),
                bottom - round(4 * scale),
            )
        else:
            bubble = (
                message_right - round(330 * scale),
                top + round(4 * scale),
                message_right - round(88 * scale),
                bottom - round(4 * scale),
            )
        draw.rectangle(bubble, fill=color)

    output = io.BytesIO()
    image.save(output, format="PNG")
    return payload, snapshot, output.getvalue()


def render_avatar_only(messages: list[str]) -> bytes:
    image = Image.new(
        "RGB",
        (round(ROOT_RECT[2] * 2), round(ROOT_RECT[3] * 2)),
        BACKGROUND,
    )
    draw = ImageDraw.Draw(image)
    left = round((MESSAGE_RECT[0] - ROOT_RECT[0]) * 2)
    right = round(
        (MESSAGE_RECT[0] + MESSAGE_RECT[2] - ROOT_RECT[0]) * 2
    )
    for index, _ in enumerate(messages):
        top = round((110.0 + index * 72.0 - ROOT_RECT[1]) * 2)
        bottom = round((165.0 + index * 72.0 - ROOT_RECT[1]) * 2)
        draw.rectangle(
            (left + 48, top + 8, left + 128, bottom - 8),
            fill=OUTGOING,
        )
        draw.rectangle(
            (right - 128, top + 8, right - 48, bottom - 8),
            fill=OUTGOING,
        )
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class LocalDirectionTests(unittest.TestCase):
    def test_snapshot_process_must_match_accessibility_application(self) -> None:
        payload, snapshot, image = make_case(["左边"], ["incoming"])
        self.assertIsNone(classify_candidates(
            payload, replace(snapshot, window_pid=220), ["左边"], image, now=CAPTURED_AT,
        ))
        self.assertEqual(classify_candidates(
            payload, replace(snapshot, window_pid=219), ["左边"], image, now=CAPTURED_AT,
        ), ["incoming"])

    def test_scaled_image_and_both_directions(self) -> None:
        for scale in (1.0, 2.0):
            with self.subTest(scale=scale):
                payload, snapshot, image = make_case(
                    ["左边", "右边"],
                    ["incoming", "outgoing"],
                    scale=scale,
                )
                self.assertEqual(
                    classify_candidates(
                        payload,
                        snapshot,
                        ["左边", "右边"],
                        image,
                        now=CAPTURED_AT + 1.0,
                    ),
                    ["incoming", "outgoing"],
                )

    def test_duplicate_text_uses_tail_positions(self) -> None:
        payload, snapshot, image = make_case(
            ["重复", "重复"],
            ["incoming", "outgoing"],
            include_time=True,
        )
        self.assertEqual(
            classify_candidates(
                payload,
                snapshot,
                ["重复", "重复"],
                image,
                now=CAPTURED_AT,
            ),
            ["incoming", "outgoing"],
        )

    def test_candidate_must_be_exact_suffix(self) -> None:
        payload, snapshot, image = make_case(
            ["甲", "乙", "丙"],
            ["incoming", "outgoing", "incoming"],
        )
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["甲", "乙"],
                image,
                now=CAPTURED_AT,
            )
        )

    def test_expired_future_and_wrong_target_are_rejected(self) -> None:
        payload, snapshot, image = make_case(["消息"], ["incoming"])
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["消息"],
                image,
                now=CAPTURED_AT + 2.1,
            )
        )
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["消息"],
                image,
                now=CAPTURED_AT - 0.26,
            )
        )
        snapshot = replace(snapshot, target_verified=False)
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["消息"],
                image,
                now=CAPTURED_AT,
            )
        )

    def test_placeholder_multiline_and_overlong_are_rejected(self) -> None:
        samples = ["[图片]", "第一行\n第二行", "长" * 501]
        for sample in samples:
            with self.subTest(sample=sample[:12]):
                payload, snapshot, image = make_case(
                    [sample],
                    ["incoming"],
                )
                self.assertIsNone(
                    classify_candidates(
                        payload,
                        snapshot,
                        [sample],
                        image,
                        now=CAPTURED_AT,
                    )
                )

    def test_mixed_unknown_candidate_rejects_whole_batch(self) -> None:
        payload, snapshot, image = make_case(
            ["正文", "[语音]"],
            ["incoming", "outgoing"],
        )
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["正文", "[语音]"],
                image,
                now=CAPTURED_AT,
            )
        )

    def test_wrong_history_is_rejected(self) -> None:
        payload, snapshot, image = make_case(["当前"], ["incoming"])
        snapshot = replace(snapshot, messages=["旧消息", "当前"])
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["当前"],
                image,
                now=CAPTURED_AT,
            )
        )

    def test_too_little_visible_row_is_rejected(self) -> None:
        payload, snapshot, image = make_case(["裁剪"], ["incoming"])
        payload["rows"][0]["rect"][1] = 451.0
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["裁剪"],
                image,
                now=CAPTURED_AT,
            )
        )

    def test_green_avatar_is_not_outgoing_bubble(self) -> None:
        payload, snapshot, _ = make_case(["消息"], ["outgoing"])
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["消息"],
                render_avatar_only(["消息"]),
                now=CAPTURED_AT,
            )
        )

    def test_long_gray_bubble_uses_message_background_fallback(self) -> None:
        payload, snapshot, image = make_case(
            ["长灰气泡"],
            ["incoming"],
            scale=2.0,
        )
        opened = Image.open(io.BytesIO(image)).convert("RGB")
        draw = ImageDraw.Draw(opened)
        left = round((MESSAGE_RECT[0] - ROOT_RECT[0]) * 2)
        right = round(
            (MESSAGE_RECT[0] + MESSAGE_RECT[2] - ROOT_RECT[0]) * 2
        )
        top = round((110.0 - ROOT_RECT[1]) * 2)
        bottom = round((165.0 - ROOT_RECT[1]) * 2)
        draw.rectangle(
            (left + 88 * 2, top + 8, right - 176, bottom - 8),
            fill=INCOMING,
        )
        output = io.BytesIO()
        opened.save(output, format="PNG")
        self.assertEqual(
            classify_candidates(
                payload,
                snapshot,
                ["长灰气泡"],
                output.getvalue(),
                now=CAPTURED_AT,
            ),
            ["incoming"],
        )

    def test_unknown_theme_wrong_size_and_bad_png_are_rejected(self) -> None:
        payload, snapshot, image = make_case(["消息"], ["incoming"])
        unknown = Image.new("RGB", (1800, 1000), (12, 12, 12))
        unknown_output = io.BytesIO()
        unknown.save(unknown_output, format="PNG")
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["消息"],
                unknown_output.getvalue(),
                now=CAPTURED_AT,
            )
        )

        wrong_size = Image.new("RGB", (1200, 300), BACKGROUND)
        wrong_output = io.BytesIO()
        wrong_size.save(wrong_output, format="PNG")
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["消息"],
                wrong_output.getvalue(),
                now=CAPTURED_AT,
            )
        )
        self.assertIsNone(
            classify_candidates(
                payload,
                snapshot,
                ["消息"],
                b"not a png",
                now=CAPTURED_AT,
            )
        )
        self.assertTrue(image.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
