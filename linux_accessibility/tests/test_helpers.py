from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import relay


def valid_frame() -> dict:
    return {
        "schema": 1,
        "target": relay.TARGET,
        "captured_at": 1_790_000_000,
        "application_owner": ":1.42",
        "application_pid": 219,
        "root_rect": [-20, 10, 900, 700],
        "message_rect": [210, 60, 680, 580],
        "rows": [{
            "text": "测试消息",
            "rect": [-5, 100, 260, 40],
            "object_path": "/org/a11y/atspi/accessible/12",
        }],
    }


class SchemaTests(unittest.TestCase):
    def test_accepts_valid_frame_and_offscreen_rectangles(self) -> None:
        checked = relay.validate_frame(valid_frame())
        self.assertEqual(checked["target"], relay.TARGET)
        self.assertEqual(checked["root_rect"], [-20, 10, 900, 700])

    def test_rejects_nonpositive_or_boolean_rectangle_values(self) -> None:
        zero_width = valid_frame()
        zero_width["message_rect"] = [0, 0, 0, 10]
        with self.assertRaises(relay.SchemaError):
            relay.validate_frame(zero_width)

        boolean_rect = valid_frame()
        boolean_rect["root_rect"] = [True, 0, 10, 10]
        with self.assertRaises(relay.SchemaError):
            relay.validate_frame(boolean_rect)

    def test_error_frame_contains_only_class_name(self) -> None:
        checked = relay.validate_frame({
            "schema": "error",
            "error": "TargetMismatch",
            "captured_at": 1_790_000_000,
        })
        self.assertEqual(checked["error"], "TargetMismatch")
        with self.assertRaises(relay.SchemaError):
            relay.validate_frame({
                "schema": "error",
                "error": "TargetMismatch: diagnostic",
                "captured_at": 1_790_000_000,
            })

    def test_oversized_line_is_rejected(self) -> None:
        with self.assertRaises(relay.FrameTooLarge):
            relay.parse_frame(b"{" + b" " * relay.MAX_FRAME_BYTES + b"}")


class AtomicWriteTests(unittest.TestCase):
    def test_replaces_file_atomically_with_json_and_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "atspi.json"
            path.write_text('{"old":true}\n', encoding="utf-8")
            relay.atomic_write_json(path, valid_frame())
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["schema"], 1)
            self.assertEqual(path.read_bytes()[-1:], b"\n")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
