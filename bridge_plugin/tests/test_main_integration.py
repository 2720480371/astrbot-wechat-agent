from __future__ import annotations

import os
import sys
import types
import unittest
from pathlib import Path


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


class FakeImage:
    def __init__(self, data: bytes) -> None:
        self.data = data

    @classmethod
    def fromBytes(cls, data: bytes) -> FakeImage:
        return cls(data)


class FakeMessageChain:
    def __init__(self, chain: list | None = None) -> None:
        self.chain = chain or []

    def base64_image(self, data: str) -> FakeMessageChain:
        import base64

        self.chain.append(FakeImage(base64.b64decode(data)))
        return self


class FakeImageContent:
    def __init__(self, *, type: str, data: str, mimeType: str) -> None:
        self.type = type
        self.data = data
        self.mimeType = mimeType


class FakeCallToolResult:
    def __init__(self, *, content: list) -> None:
        self.content = content


class FakeStar:
    def __init__(self, context, config=None) -> None:
        self.context = context


class FakeFilter:
    @staticmethod
    def command(name=None):
        return FakeFilter.llm_tool(name)

    @staticmethod
    def llm_tool(name=None):
        def decorator(function):
            return function

        return decorator


def install_astrbot_stubs() -> None:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    components = types.ModuleType("astrbot.api.message_components")
    star = types.ModuleType("astrbot.api.star")

    event.AstrMessageEvent = object
    event.MessageChain = FakeMessageChain
    event.filter = FakeFilter()
    components.Image = FakeImage
    star.Context = object
    star.Star = FakeStar

    astrbot.api = api
    api.event = event
    api.message_components = components
    api.star = star
    mcp = types.ModuleType("mcp")
    mcp_types = types.ModuleType("mcp.types")
    mcp_types.CallToolResult = FakeCallToolResult
    mcp_types.ImageContent = FakeImageContent
    mcp.types = mcp_types
    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.message_components": components,
            "astrbot.api.star": star,
            "mcp": mcp,
            "mcp.types": mcp_types,
        }
    )


install_astrbot_stubs()

from main import Main  # noqa: E402


PNG = b"\x89PNG\r\n\x1a\nfake-png"


class FakeClient:
    async def observe(self) -> str:
        return "当前窗口"

    async def screenshot_current_wechat(self) -> tuple[int, bytes]:
        return 42, PNG


class FakeEvent:
    def __init__(self, *, platform: str = "webchat", admin: bool = True) -> None:
        self.platform = platform
        self.admin = admin
        self.sent = []

    def get_platform_name(self) -> str:
        return self.platform

    def is_admin(self) -> bool:
        return self.admin

    async def send(self, message) -> None:
        self.sent.append(message)


class MainIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        os.environ["ADMIN_ONLY"] = "true"
        self.plugin = Main(context=object())
        self.plugin._client = lambda: FakeClient()

    async def test_screenshot_is_sent_and_returned_as_native_image_content(self) -> None:
        import base64

        event = FakeEvent()
        before = self.plugin._bridge.manual_until
        result = await self.plugin.wechat_screenshot(event)
        self.assertEqual(self.plugin._bridge.manual_until, before)

        self.assertEqual(len(event.sent), 1)
        image = event.sent[0].chain[0]
        self.assertIsInstance(image, FakeImage)
        self.assertEqual(image.data, PNG)
        self.assertIsInstance(result, FakeCallToolResult)
        image_result = result.content[0]
        self.assertIsInstance(image_result, FakeImageContent)
        self.assertEqual(image_result.type, "image")
        self.assertEqual(image_result.mimeType, "image/png")
        self.assertEqual(base64.b64decode(image_result.data), PNG)

    async def test_non_webchat_and_non_admin_are_rejected_before_api(self) -> None:
        with self.assertRaisesRegex(PermissionError, "webchat"):
            await self.plugin.wechat_observe(FakeEvent(platform="aiocqhttp"))
        with self.assertRaisesRegex(PermissionError, "管理员"):
            await self.plugin.wechat_observe(FakeEvent(admin=False))

    async def test_observation_does_not_extend_manual_pause(self) -> None:
        before = self.plugin._bridge.manual_until
        for _ in range(3):
            self.assertEqual(await self.plugin.wechat_observe(FakeEvent()), "当前窗口")
        self.assertEqual(self.plugin._bridge.manual_until, before)


if __name__ == "__main__":
    unittest.main()
