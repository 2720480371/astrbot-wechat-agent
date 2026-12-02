from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from pelorus_client import (  # noqa: E402
    PelorusClient,
    PelorusError,
    PelorusTimeout,
    validate_action,
)


PNG = b"\x89PNG\r\n\x1a\nfake-png"


class FakePelorusServer:
    def __init__(self, responses: dict[tuple[str, str], list[dict]]):
        self.responses = responses
        self.requests: list[dict] = []
        self.response_index: dict[tuple[str, str], int] = {}
        self.lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                owner.handle(self, "GET")

            def do_POST(self) -> None:
                owner.handle(self, "POST")

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> FakePelorusServer:
        self.thread.start()
        return self

    def __exit__(self, *args) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        payload = json.loads(raw) if raw else None
        key = (method, handler.path)
        with self.lock:
            self.requests.append(
                {
                    "method": method,
                    "path": handler.path,
                    "payload": payload,
                    "auth": handler.headers.get("Authorization"),
                }
            )
            index = self.response_index.get(key, 0)
            self.response_index[key] = index + 1
            response = self.responses[key][min(index, len(self.responses[key]) - 1)]
        if "sleep" in response:
            time.sleep(response["sleep"])
        body = json.dumps(
            response.get("json", {}),
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            handler.send_response(response.get("status", 200))
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass


class PelorusClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.credentials = PLUGIN_DIR / "tests" / ".fake-wechat.env"
        self.credentials.write_text(
            "CUSTOM_USER=test-user\nPASSWORD=test-password\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.credentials.unlink(missing_ok=True)

    async def test_observe_uses_desktop_then_explicit_wechat_look(self) -> None:
        responses = {
            ("GET", "/api/pelorus/desktop"): [
                {
                    "json": {
                        "wm": True,
                        "focus": 42,
                        "outputs": [{"name": "primary", "rect": [0, 0, 1280, 720]}],
                        "windows": [
                            {
                                "id": 7,
                                "title": "Terminal",
                                "app_id": "terminal",
                                "focused": False,
                            },
                            {
                                "id": 42,
                                "title": "微信",
                                "app_id": "wechat",
                                "focused": True,
                            },
                        ],
                    }
                }
            ],
            ("POST", "/api/pelorus/tool"): [
                {
                    "json": {
                        "failed": False,
                        "text": 'Window #42 "微信":\nbutton [e12]',
                    }
                }
            ],
        }
        with FakePelorusServer(responses) as server:
            client = PelorusClient(server.url, self.credentials)
            text = await client.observe()

        self.assertIn("#42 微信", text)
        self.assertIn("[e12]", text)
        self.assertEqual(
            [request["payload"] for request in server.requests],
            [
                None,
                {"name": "look", "arguments": {"window": 42}},
            ],
        )

    async def test_action_whitelist_rejects_unsafe_actions_and_url_fields(self) -> None:
        illegal = [
            ("shell", {"command": "id"}),
            ("launch", {"app": "firefox"}),
            ("window", {"window": 42, "action": "close"}),
            ("look", {"window": 42}),
            ("click", {"at": [1, 2], "url": "https://example.com"}),
            ("key", {"keys": "Return", "command": "id"}),
            ("key", {"keys": "ctrl+alt+t"}),
            ("type", {"text": "test", "at": [1, 2]}),
            ("click", {"ref": 42}),
        ]
        for action, arguments in illegal:
            with self.subTest(action=action, arguments=arguments):
                with self.assertRaises(PelorusError):
                    validate_action(action, arguments)

    async def test_action_stops_before_write_when_focus_or_coordinates_are_wrong(self) -> None:
        cases = [(7, {"keys": "Escape"}, "key", "焦点"),
                 (42, {"at": [0, 0]}, "click", "窗口之外")]
        for focus, arguments, action, error in cases:
            with self.subTest(focus=focus, action=action):
                responses = {("GET", "/api/pelorus/desktop"): [{"json": {
                    "focus": focus, "windows": [{"id": 42, "title": "微信",
                        "app_id": "wechat", "rect": [100, 100, 400, 300]}]}}]}
                with FakePelorusServer(responses) as server:
                    client = PelorusClient(server.url, self.credentials)
                    with self.assertRaisesRegex(PelorusError, error):
                        await client.act(action, arguments)
                self.assertEqual(len(server.requests), 1)

    async def test_failed_true_is_an_explicit_error(self) -> None:
        responses = {
            ("POST", "/api/pelorus/tool"): [
                {"json": {"failed": True, "text": "stale reference"}}
            ]
        }
        with FakePelorusServer(responses) as server:
            client = PelorusClient(server.url, self.credentials)
            with self.assertRaisesRegex(PelorusError, "stale reference"):
                await client.call_tool(
                    "click",
                    {"ref": "e3"},
                    write=True,
                )
        self.assertEqual(len(server.requests), 1)

    async def test_non_2xx_is_an_explicit_error(self) -> None:
        responses = {
            ("GET", "/api/pelorus/desktop"): [
                {"status": 503, "json": {"error": "accessibility unavailable"}}
            ]
        }
        with FakePelorusServer(responses) as server:
            client = PelorusClient(server.url, self.credentials)
            with self.assertRaisesRegex(PelorusError, "HTTP 503"):
                await client.desktop()
        self.assertEqual(len(server.requests), 1)

    async def test_write_timeout_is_not_retried_and_says_observe_first(self) -> None:
        responses = {
            ("POST", "/api/pelorus/tool"): [
                {"json": {"failed": False, "text": "late"}, "sleep": 0.25}
            ]
        }
        with FakePelorusServer(responses) as server:
            client = PelorusClient(server.url, self.credentials)
            with self.assertRaisesRegex(PelorusTimeout, "先调用 wechat_observe"):
                await client.call_tool(
                    "key",
                    {"keys": "Return"},
                    timeout=0.05,
                    write=True,
                )
            await asyncio.sleep(0.3)
            self.assertEqual(len(server.requests), 1)

    async def test_screenshot_returns_png_bytes_instead_of_base64(self) -> None:
        import base64

        responses = {
            ("GET", "/api/pelorus/desktop"): [
                {
                    "json": {
                        "wm": True,
                        "windows": [
                            {
                                "id": 9,
                                "title": "微信",
                                "app_id": "wechat",
                                "focused": True,
                            }
                        ],
                    }
                }
            ],
            ("POST", "/api/pelorus/tool"): [
                {
                    "json": {
                        "failed": False,
                        "text": "微信截图",
                        "image": base64.b64encode(PNG).decode("ascii"),
                    }
                }
            ],
        }
        with FakePelorusServer(responses) as server:
            client = PelorusClient(server.url, self.credentials)
            window_id, image = await client.screenshot_current_wechat()

        self.assertEqual(window_id, 9)
        self.assertEqual(image, PNG)
        self.assertEqual(
            server.requests[-1]["payload"],
            {"name": "screenshot", "arguments": {}},
        )

    async def test_context_manager_reuses_session_and_skip_desktop_check(self) -> None:
        responses = {
            ("GET", "/api/pelorus/desktop"): [
                {
                    "json": {
                        "wm": True,
                        "focus": 9,
                        "windows": [
                            {
                                "id": 9,
                                "title": "微信",
                                "app_id": "wechat",
                                "rect": [0, 0, 1000, 700],
                                "focused": True,
                            }
                        ],
                    }
                }
            ],
            ("POST", "/api/pelorus/tool"): [
                {"json": {"failed": False, "text": "ok"}}
            ],
        }
        with FakePelorusServer(responses) as server:
            async with PelorusClient(server.url, self.credentials) as client:
                await client.act("type", {"text": "hello"}, skip_desktop_check=True)
                await client.act("key", {"keys": "shift+return"}, skip_desktop_check=True)
                # Coordinate action still enforces desktop/bounds check even with skip_desktop_check=True
                await client.act("click", {"at": [100, 100]}, skip_desktop_check=True)

        paths = [(req["method"], req["path"]) for req in server.requests]
        self.assertEqual(
            paths,
            [
                ("POST", "/api/pelorus/tool"),
                ("POST", "/api/pelorus/tool"),
                ("GET", "/api/pelorus/desktop"),
                ("POST", "/api/pelorus/tool"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
