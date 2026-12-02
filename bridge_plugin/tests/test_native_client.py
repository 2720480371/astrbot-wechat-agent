from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest import mock


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from native_client import NativeClient


class NativeClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_sns_errors_uses_existing_method_contract(self) -> None:
        client = NativeClient(Path("/tmp/native.sock"))
        client.query = mock.AsyncMock(return_value={"errors": []})

        result = await client.sns_errors(limit=7)

        self.assertEqual(result, {"errors": []})
        client.query.assert_awaited_once_with("sns_errors", target="*", limit=7)

    async def test_controls_sends_only_explicit_geometry_and_optional_pid(self) -> None:
        client = NativeClient(Path("/tmp/native.sock"))
        probe_result = {"schema": 1, "tree": {"role": "filler"}, "truncated": False}
        client.query = mock.AsyncMock(return_value=probe_result)

        result = await client.controls(
            window_rect=(10, 20, 300, 400),
            main_window_rect=(0, 0, 1100, 590),
            application_pid=215,
        )

        self.assertIs(result, probe_result)
        client.query.assert_awaited_once_with(
            "controls",
            window_rect=[10, 20, 300, 400],
            main_window_rect=[0, 0, 1100, 590],
            application_pid=215,
        )


if __name__ == "__main__":
    unittest.main()
