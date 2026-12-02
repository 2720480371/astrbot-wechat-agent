from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
for path in (str(PLUGIN_DIR), str(TESTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from _astrbot_stub import PLATFORM_REGISTRY, ensure_astrbot_stubs  # noqa: E402

ensure_astrbot_stubs()

from astrbot.api.event import MessageChain  # noqa: E402
from astrbot.api.message_components import At, Plain  # noqa: E402
from astrbot.api.platform import MessageType  # noqa: E402
from desktop_control import DesktopControl  # noqa: E402
from listener_runtime import Waiting  # noqa: E402
from runtime_bridge import RuntimeBridge, WhitelistStore, parse_adapter_mode  # noqa: E402
from send_queue import SendQueue  # noqa: E402
from wechat_config import TARGET  # noqa: E402
from wechat_platform_adapter import WeChatDesktopAdapter  # noqa: E402
from wechat_platform_event import WeChatDesktopMessageEvent, extract_outbound_text, format_wechat_plain_text  # noqa: E402


def _get_main_cls():
    from main import Main

    return Main


class FakeNative:
    def __init__(self) -> None:
        self.self_username = "wxid_self"
        self.sessions_list: list[dict] = []
        self.messages_by_target: dict[str, list[dict]] = {}
        self.display_names: dict[str, str] = {}
        self.queries: list[tuple[str, dict]] = []

    async def query(self, method: str, **kwargs):
        self.queries.append((method, kwargs))
        if method == "sessions":
            return {"target": "*", "sessions": [dict(s) for s in self.sessions_list]}
        if method == "messages":
            target = kwargs["target"]
            return {
                "target": target,
                "username": target,
                "self_username": self.self_username,
                "display_name": self.display_names.get(target, target),
                "is_group": target.endswith("@chatroom"),
                "messages": [dict(m) for m in self.messages_by_target.get(target, [])],
            }
        raise ValueError(f"unsupported method: {method}")


class FakeWebchatEvent:
    def __init__(self, *, platform: str = "webchat", admin: bool = True) -> None:
        self.platform = platform
        self.admin = admin

    def get_platform_name(self) -> str:
        return self.platform

    def is_admin(self) -> bool:
        return self.admin

    def plain_result(self, text: str) -> str:
        return text


class WeChatPlatformAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        RuntimeBridge.reset_for_tests()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self._orig_env = os.environ.copy()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        RuntimeBridge.reset_for_tests()

    def make_adapter(
        self,
        native: FakeNative,
        *,
        send_calls: list[tuple[str, str, str]] | None = None,
    ) -> tuple[WeChatDesktopAdapter, asyncio.Queue, RuntimeBridge]:
        queue: asyncio.Queue = asyncio.Queue()
        bridge = RuntimeBridge.instance()
        bridge.data_dir = self.data_dir
        recorded = send_calls if send_calls is not None else []

        async def sender(req_id: str, target: str, text: str) -> dict:
            recorded.append((req_id, target, text))
            return {"request_id": req_id, "phase": "confirmed", "target": target, "text": text}

        sq = SendQueue(
            sender=sender,
            global_rate=100.0,
            global_capacity=100.0,
            session_rate=100.0,
            session_capacity=100.0,
            min_delay=0.0,
            max_delay=0.0,
            rng=lambda a, b: 0.0,
        )
        adapter = WeChatDesktopAdapter(
            {"id": "wechat_desktop", "type": "wechat_desktop", "enable": True},
            {},
            queue,
            bridge=bridge,
            native=native,
            send_queue=sq,
            data_dir=self.data_dir,
        )
        return adapter, queue, bridge

    def test_adapter_registration_and_3arg_contract(self) -> None:
        self.assertIn("wechat_desktop", PLATFORM_REGISTRY)
        self.assertIs(PLATFORM_REGISTRY["wechat_desktop"]["cls"], WeChatDesktopAdapter)
        queue: asyncio.Queue = asyncio.Queue()
        adapter = WeChatDesktopAdapter(
            {"id": "wechat_desktop", "type": "wechat_desktop", "enable": True},
            {"poll": True},
            queue,
            data_dir=self.data_dir,
        )
        meta = adapter.meta()
        self.assertEqual(meta.id, "wechat_desktop")
        self.assertEqual(meta.name, "wechat_desktop")
        self.assertTrue(meta.support_streaming_message)
        self.assertTrue(meta.support_proactive_message)

    def test_parse_adapter_mode_fail_closed(self) -> None:
        os.environ.pop("WECHAT_ADAPTER_MODE", None)
        self.assertEqual(parse_adapter_mode(), "platform")
        self.assertEqual(parse_adapter_mode("  LEGACY "), "legacy")
        self.assertEqual(parse_adapter_mode("Platform"), "platform")
        for bad in ("", "   ", "hybrid", "auto"):
            with self.assertRaises(ValueError):
                parse_adapter_mode(bad)

    async def test_main_dual_mode_mutual_exclusion_and_mcp_preserved(self) -> None:
        os.environ["WECHAT_LISTENER_DIR"] = str(self.data_dir)
        os.environ["WECHAT_NATIVE_SOCKET"] = str(self.data_dir / "native.sock")
        os.environ["ADMIN_ONLY"] = "true"
        token_file = self.data_dir / "mcp-token"
        token_file.write_text("secret-token\n", encoding="utf-8")
        os.environ["WECHAT_MCP_TOKEN_FILE"] = str(token_file)

        Main = _get_main_cls()
        fake_mcp = SimpleNamespace(start=mock.AsyncMock(), stop=mock.AsyncMock())
        mcp_cls = mock.MagicMock(return_value=fake_mcp)
        fake_mcp_mod = SimpleNamespace(AgentMcpServer=mcp_cls)
        with mock.patch.dict(sys.modules, {"agent_mcp_server": fake_mcp_mod}):
            os.environ["WECHAT_ADAPTER_MODE"] = "platform"
            plugin = Main(context=object())
            await plugin.initialize()
            try:
                self.assertIsNone(plugin._listener.task)
                self.assertEqual(plugin._listener.status["phase"], "platform_mode")
                mcp_cls.assert_called_once()
                self.assertEqual(mcp_cls.call_args.kwargs["bind"], ("127.0.0.1", 6190))
                fake_mcp.start.assert_awaited_once()
                report = json.loads(await plugin._control_listener(FakeWebchatEvent(), "状态"))
                self.assertEqual(report["adapter_mode"], "platform")
            finally:
                await plugin.terminate()

        RuntimeBridge.reset_for_tests()
        with mock.patch.dict(sys.modules, {"agent_mcp_server": fake_mcp_mod}):
            os.environ["WECHAT_ADAPTER_MODE"] = "legacy"
            plugin_legacy = Main(context=object())
            await plugin_legacy.initialize()
            try:
                self.assertIsNotNone(plugin_legacy._listener.task)
                report = json.loads(await plugin_legacy._control_listener(FakeWebchatEvent(), "状态"))
                self.assertEqual(report["adapter_mode"], "legacy")
            finally:
                await plugin_legacy.terminate()

        RuntimeBridge.reset_for_tests()
        os.environ["WECHAT_ADAPTER_MODE"] = "invalid_mode"
        with self.assertRaises(ValueError):
            plugin_bad = Main(context=object())
            await plugin_bad.initialize()

    async def test_startup_seed_incremental_cursors_whitelist_and_loop_prevention(self) -> None:
        native = FakeNative()
        native.display_names["wxid_friend"] = "好友A"
        native.display_names["wxid_stranger"] = "陌生人"
        native.sessions_list = [
            {
                "username": "wxid_friend",
                "display_name": "好友A",
                "is_group": False,
                "last_msg_locald_id": 10,
                "last_msg_sender": "wxid_friend",
            },
            {
                "username": "wxid_stranger",
                "display_name": "陌生人",
                "is_group": False,
                "last_msg_locald_id": 5,
                "last_msg_sender": "wxid_stranger",
            },
            {
                "username": "wxid_admin",
                "display_name": "管理员",
                "is_group": False,
                "last_msg_locald_id": None,
                "last_msg_sender": None,
            },
        ]
        native.messages_by_target["wxid_admin"] = [
            {"id": "1", "local_id": 20, "direction": "incoming", "sender": "wxid_admin", "type": 1, "text": "历史管理员消息"}
        ]
        native.messages_by_target["wxid_friend"] = [
            {"id": "10", "local_id": 10, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "旧消息"}
        ]

        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_friend")
        bridge.whitelist.add_admin("wxid_admin")

        # 1. Startup seed: does NOT replay existing history
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        # Verify wxid_admin with None last_msg_locald_id was seeded to 20
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_friend"], 10)
        self.assertEqual(cursors["sessions"]["wxid_admin"], 20)

        # 2. Poll with no new messages: should NOT query messages for wxid_friend
        native.queries.clear()
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertEqual([q for q in native.queries if q[0] == "messages"], [("messages", {"target": "wxid_admin", "limit": 100})])

        # 3. Incoming + outgoing + self + system + stranger messages arrive
        native.sessions_list[0]["last_msg_locald_id"] = 14
        native.sessions_list[1]["last_msg_locald_id"] = 6
        native.messages_by_target["wxid_friend"].extend([
            {"id": "11", "local_id": 11, "direction": "outgoing", "sender": "wxid_self", "type": 1, "text": "我发的"},
            {"id": "12", "local_id": 12, "direction": "incoming", "sender": "wxid_self", "type": 1, "text": "冒充自己的"},
            {"id": "13", "local_id": 13, "direction": "incoming", "sender": "wxid_friend", "type": 10000, "text": "系统提示"},
            {"id": "14", "local_id": 14, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "在吗？"},
        ])
        native.messages_by_target["wxid_stranger"] = [
            {"id": "6", "local_id": 6, "direction": "incoming", "sender": "wxid_stranger", "type": 1, "text": "未授权消息"}
        ]

        self.assertEqual(await adapter.poll_once(), 1)
        event = queue.get_nowait()
        self.assertIsInstance(event, WeChatDesktopMessageEvent)
        self.assertEqual(event.get_platform_name(), "wechat_desktop")
        self.assertEqual(event.get_sender_id(), "wxid_friend")
        self.assertEqual(event.message_obj.type, MessageType.FRIEND_MESSAGE)
        self.assertEqual(event.message_str, "在吗？")
        self.assertTrue(queue.empty())

    async def test_unknown_direction_fails_closed_and_account_switch_reseeds(self) -> None:
        native = FakeNative()
        native.sessions_list = [
            {"username": "wxid_friend", "display_name": "好友", "is_group": False, "last_msg_locald_id": 1}
        ]
        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_friend")
        await adapter.poll_once()

        # Unknown direction does not emit or advance cursor
        native.sessions_list[0]["last_msg_locald_id"] = 2
        native.messages_by_target["wxid_friend"] = [
            {"id": "2", "local_id": 2, "direction": "unknown", "sender": None, "type": 1, "text": "方向未知"}
        ]
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_friend"], 1)

        # Establish known self_username first
        native.messages_by_target["wxid_friend"] = [
            {"id": "2", "local_id": 2, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "正常消息"}
        ]
        self.assertEqual(await adapter.poll_once(), 1)
        _ = queue.get_nowait()

        # Account switch re-seeds without replaying
        native.self_username = "wxid_other_account"
        native.sessions_list[0]["last_msg_locald_id"] = 50
        native.messages_by_target["wxid_friend"] = [
            {"id": "50", "local_id": 50, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "旧账号切换后的历史"}
        ]
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["self_username"], "wxid_other_account")
        self.assertEqual(cursors["sessions"]["wxid_friend"], 50)

    async def test_late_whitelist_and_outside_top100_do_not_replay_history(self) -> None:
        native = FakeNative()
        native.sessions_list = [
            {"username": "wxid_old_none", "display_name": "老联系人", "is_group": False, "last_msg_locald_id": None},
        ]
        native.messages_by_target["wxid_old_none"] = [
            {"id": "1", "local_id": 1, "direction": "incoming", "sender": "wxid_old_none", "type": 1, "text": "半年前的旧消息1"},
            {"id": "2", "local_id": 2, "direction": "incoming", "sender": "wxid_old_none", "type": 1, "text": "半年前的旧消息2"},
        ]
        native.messages_by_target["wxid_outside"] = [
            {"id": "48", "local_id": 48, "direction": "incoming", "sender": "wxid_outside", "type": 1, "text": "旧消息48"},
            {"id": "49", "local_id": 49, "direction": "incoming", "sender": "wxid_outside", "type": 1, "text": "旧消息49"},
        ]
        native.messages_by_target["wxid_outside_absent"] = [
            {"id": "88", "local_id": 88, "direction": "incoming", "sender": "wxid_outside_absent", "type": 1, "text": "旧消息88"},
        ]

        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_brand_new")

        # 1. Startup seed: wxid_old_none is NOT whitelisted and has last_msg_locald_id=None
        self.assertEqual(await adapter.poll_once(), 0)
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertNotIn("wxid_old_none", cursors["sessions"])
        self.assertEqual(cursors["allowed_sessions"], ["wxid_brand_new"])

        # 2. Late whitelist addition for wxid_old_none (None), wxid_outside (now in top-100),
        #    and wxid_outside_absent (still outside top-100 during this poll)
        bridge.whitelist.add_private("wxid_old_none")
        bridge.whitelist.add_private("wxid_outside")
        bridge.whitelist.add_private("wxid_outside_absent")
        native.sessions_list.append(
            {"username": "wxid_outside", "display_name": "百名外联系人", "is_group": False, "last_msg_locald_id": 49}
        )
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_old_none"], 2)
        self.assertEqual(cursors["sessions"]["wxid_outside"], 49)
        self.assertEqual(cursors["sessions"]["wxid_outside_absent"], 88)

        # 3. Subsequent new messages DO emit, and already-whitelisted wxid_brand_new emits its very first message
        native.sessions_list[0]["last_msg_locald_id"] = 3
        native.sessions_list[1]["last_msg_locald_id"] = 50
        native.sessions_list.append(
            {"username": "wxid_outside_absent", "display_name": "百名外后到达", "is_group": False, "last_msg_locald_id": 89}
        )
        native.sessions_list.append(
            {"username": "wxid_brand_new", "display_name": "新好友", "is_group": False, "last_msg_locald_id": 1}
        )
        native.messages_by_target["wxid_old_none"].append(
            {"id": "3", "local_id": 3, "direction": "incoming", "sender": "wxid_old_none", "type": 1, "text": "新消息3"}
        )
        native.messages_by_target["wxid_outside"].append(
            {"id": "50", "local_id": 50, "direction": "incoming", "sender": "wxid_outside", "type": 1, "text": "最新消息50"}
        )
        native.messages_by_target["wxid_outside_absent"].append(
            {"id": "89", "local_id": 89, "direction": "incoming", "sender": "wxid_outside_absent", "type": 1, "text": "新消息89"}
        )
        native.messages_by_target["wxid_brand_new"] = [
            {"id": "1", "local_id": 1, "direction": "incoming", "sender": "wxid_brand_new", "type": 1, "text": "初次见面"}
        ]
        self.assertEqual(await adapter.poll_once(), 4)
        emitted_texts = [queue.get_nowait().message_str for _ in range(4)]
        self.assertEqual(emitted_texts, ["新消息3", "最新消息50", "新消息89", "初次见面"])

    async def test_group_reply_toggle_does_not_replay_history_and_account_switch_clears_stale_cursors(self) -> None:
        native = FakeNative()
        native.self_username = "wxid_acct1"
        group_id = "888888@chatroom"
        native.sessions_list = [
            {"username": "wxid_friend", "display_name": "好友1", "is_group": False, "last_msg_locald_id": 500},
            {"username": "wxid_friend2", "display_name": "好友2", "is_group": False, "last_msg_locald_id": 600},
            {"username": group_id, "display_name": "测试群", "is_group": True, "last_msg_locald_id": None},
        ]
        native.messages_by_target["wxid_friend"] = [
            {"id": "500", "local_id": 500, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "历史"}
        ]
        native.messages_by_target[group_id] = [
            {
                "id": "10",
                "local_id": 10,
                "direction": "incoming",
                "sender": "wxid_member",
                "type": 1,
                "text": "@机器人 历史群消息",
                "mentions": {"at_user_ids": ["wxid_acct1"], "at_self": True, "at_all": False},
            }
        ]

        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_friend")
        bridge.whitelist.add_private("wxid_friend2")
        bridge.whitelist.add_group(group_id)
        self.assertEqual(await adapter.poll_once(), 0)

        # Establish self_username for acct1 via one new message on wxid_friend
        native.sessions_list[0]["last_msg_locald_id"] = 501
        native.messages_by_target["wxid_friend"].append(
            {"id": "501", "local_id": 501, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "触发记录self"}
        )
        self.assertEqual(await adapter.poll_once(), 1)
        _ = queue.get_nowait()

        # Toggle group_reply_enabled False -> True: must baseline-seed without replaying local_id=10
        bridge.whitelist.set_group_reply_enabled(True)
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"][group_id], 10)

        # New group @self message after toggle DOES emit
        native.messages_by_target[group_id].append(
            {
                "id": "11",
                "local_id": 11,
                "direction": "incoming",
                "sender": "wxid_member",
                "type": 1,
                "text": "@机器人 新群消息",
                "mentions": {"at_user_ids": ["wxid_acct1"], "at_self": True, "at_all": False},
            }
        )
        self.assertEqual(await adapter.poll_once(), 1)
        self.assertIn("新群消息", queue.get_nowait().message_str)

        # Switch to Account 2 where wxid_friend has smaller local_id (50 < 501) and wxid_friend2 does NOT exist
        native.self_username = "wxid_acct2"
        native.sessions_list = [
            {"username": "wxid_friend", "display_name": "好友1", "is_group": False, "last_msg_locald_id": 50},
        ]
        native.messages_by_target = {
            "wxid_friend": [
                {"id": "50", "local_id": 50, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "账号2旧消息"}
            ]
        }
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["self_username"], "wxid_acct2")
        self.assertEqual(cursors["sessions"]["wxid_friend"], 50)
        self.assertNotIn("wxid_friend2", cursors["sessions"])
        self.assertNotIn(group_id, cursors["sessions"])

    async def test_disallowed_integer_sessions_advance_cursor_without_replay(self) -> None:
        native = FakeNative()
        native.self_username = "wxid_self"
        group_id = "333333@chatroom"
        native.sessions_list = [
            {"username": "wxid_stranger", "display_name": "陌生人", "is_group": False, "last_msg_locald_id": 10},
            {"username": group_id, "display_name": "测试群", "is_group": True, "last_msg_locald_id": 10},
            {"username": "wxid_removed", "display_name": "曾授权好友", "is_group": False, "last_msg_locald_id": 10},
        ]
        native.messages_by_target["wxid_stranger"] = [
            {"id": "10", "local_id": 10, "direction": "incoming", "sender": "wxid_stranger", "type": 1, "text": "旧10"},
        ]
        native.messages_by_target[group_id] = [
            {
                "id": "10",
                "local_id": 10,
                "direction": "incoming",
                "sender": "wxid_member",
                "type": 1,
                "text": "@机器人 旧10",
                "mentions": {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
            }
        ]
        native.messages_by_target["wxid_removed"] = [
            {"id": "10", "local_id": 10, "direction": "incoming", "sender": "wxid_removed", "type": 1, "text": "旧10"},
        ]

        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_group(group_id)
        bridge.whitelist.add_private("wxid_removed")
        self.assertFalse(bridge.whitelist.group_reply_enabled)

        # Poll 1: startup seed
        self.assertEqual(await adapter.poll_once(), 0)
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["allowed_sessions"], ["wxid_removed"])

        # Remove wxid_removed before Poll 2
        bridge.whitelist.remove_private("wxid_removed")

        # Messages 11, 12 arrive during disallowed/disabled poll
        native.sessions_list[0]["last_msg_locald_id"] = 12
        native.sessions_list[1]["last_msg_locald_id"] = 12
        native.sessions_list[2]["last_msg_locald_id"] = 12
        native.messages_by_target["wxid_stranger"].extend([
            {"id": "11", "local_id": 11, "direction": "incoming", "sender": "wxid_stranger", "type": 1, "text": "未授权11"},
            {"id": "12", "local_id": 12, "direction": "incoming", "sender": "wxid_stranger", "type": 1, "text": "未授权12"},
        ])
        native.messages_by_target[group_id].extend([
            {
                "id": "11",
                "local_id": 11,
                "direction": "incoming",
                "sender": "wxid_member",
                "type": 1,
                "text": "@机器人 禁用11",
                "mentions": {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
            },
            {
                "id": "12",
                "local_id": 12,
                "direction": "incoming",
                "sender": "wxid_member",
                "type": 1,
                "text": "@机器人 禁用12",
                "mentions": {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
            },
        ])
        native.messages_by_target["wxid_removed"].extend([
            {"id": "11", "local_id": 11, "direction": "incoming", "sender": "wxid_removed", "type": 1, "text": "移出期11"},
            {"id": "12", "local_id": 12, "direction": "incoming", "sender": "wxid_removed", "type": 1, "text": "移出期12"},
        ])

        native.queries.clear()
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        # Disallowed sessions must NOT query messages when advancing cursor
        self.assertEqual([q for q in native.queries if q[0] == "messages"], [])
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_stranger"], 12)
        self.assertEqual(cursors["sessions"][group_id], 12)
        self.assertEqual(cursors["sessions"]["wxid_removed"], 12)
        self.assertEqual(cursors["allowed_sessions"], [])

        # Enable/whitelist all three -> Poll 3 must NOT replay 11 or 12
        bridge.whitelist.add_private("wxid_stranger")
        bridge.whitelist.set_group_reply_enabled(True)
        bridge.whitelist.add_private("wxid_removed")
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(cursors["allowed_sessions"]), sorted(["wxid_stranger", group_id, "wxid_removed"]))

        # New message 13 arrives on all three -> emits 3 events
        native.sessions_list[0]["last_msg_locald_id"] = 13
        native.sessions_list[1]["last_msg_locald_id"] = 13
        native.sessions_list[2]["last_msg_locald_id"] = 13
        native.messages_by_target["wxid_stranger"].append(
            {"id": "13", "local_id": 13, "direction": "incoming", "sender": "wxid_stranger", "type": 1, "text": "授权后13"}
        )
        native.messages_by_target[group_id].append(
            {
                "id": "13",
                "local_id": 13,
                "direction": "incoming",
                "sender": "wxid_member",
                "type": 1,
                "text": "@机器人 启用后13",
                "mentions": {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
            }
        )
        native.messages_by_target["wxid_removed"].append(
            {"id": "13", "local_id": 13, "direction": "incoming", "sender": "wxid_removed", "type": 1, "text": "加回后13"}
        )
        self.assertEqual(await adapter.poll_once(), 3)
        texts = [queue.get_nowait().message_str for _ in range(3)]
        self.assertEqual(texts, ["授权后13", "@机器人 启用后13", "加回后13"])

    async def test_startup_seeds_self_username_for_switch_before_msg_and_same_account_regression(self) -> None:
        # Case A: All sessions have integer last_msg_locald_id at startup; switch happens before ANY incoming msg
        native = FakeNative()
        native.self_username = "wxid_acct1"
        native.sessions_list = [
            {"username": "wxid_friend", "display_name": "好友1", "is_group": False, "last_msg_locald_id": 500},
            {"username": "wxid_friend2", "display_name": "好友2", "is_group": False, "last_msg_locald_id": 600},
        ]
        native.messages_by_target["wxid_friend"] = [
            {"id": "500", "local_id": 500, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "旧500"}
        ]
        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_friend")
        bridge.whitelist.add_private("wxid_friend2")

        self.assertEqual(await adapter.poll_once(), 0)
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["self_username"], "wxid_acct1")
        self.assertEqual(cursors["sessions"]["wxid_friend"], 500)
        self.assertEqual(cursors["sessions"]["wxid_friend2"], 600)

        # Immediately switch to Account 2 before any message on Account 1
        native.self_username = "wxid_acct2"
        native.sessions_list = [
            {"username": "wxid_friend", "display_name": "好友1", "is_group": False, "last_msg_locald_id": 50},
        ]
        native.messages_by_target = {
            "wxid_friend": [
                {"id": "50", "local_id": 50, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "账号2旧50"}
            ]
        }
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["self_username"], "wxid_acct2")
        self.assertEqual(cursors["sessions"]["wxid_friend"], 50)
        self.assertNotIn("wxid_friend2", cursors["sessions"])

        # Account 2 message 51 arrives and must NOT be dropped
        native.sessions_list[0]["last_msg_locald_id"] = 51
        native.messages_by_target["wxid_friend"].append(
            {"id": "51", "local_id": 51, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "账号2新51"}
        )
        self.assertEqual(await adapter.poll_once(), 1)
        self.assertEqual(queue.get_nowait().message_str, "账号2新51")

        # Case B: Same-account DB reset / cursor regression (501 -> 50, then 51 arrives)
        native.sessions_list[0]["last_msg_locald_id"] = 501
        native.messages_by_target["wxid_friend"].append(
            {"id": "501", "local_id": 501, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "重置前501"}
        )
        self.assertEqual(await adapter.poll_once(), 1)
        self.assertEqual(queue.get_nowait().message_str, "重置前501")

        # Same account wxid_acct2 experiences local DB reset down to 50
        native.sessions_list[0]["last_msg_locald_id"] = 50
        native.messages_by_target["wxid_friend"] = [
            {"id": "50", "local_id": 50, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "重建后基线50"}
        ]
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_friend"], 50)

        # Subsequent 51 on same account emits cleanly
        native.sessions_list[0]["last_msg_locald_id"] = 51
        native.messages_by_target["wxid_friend"].append(
            {"id": "51", "local_id": 51, "direction": "incoming", "sender": "wxid_friend", "type": 1, "text": "重建后新51"}
        )
        self.assertEqual(await adapter.poll_once(), 1)
        self.assertEqual(queue.get_nowait().message_str, "重建后新51")

    async def test_disallowed_session_cursor_regression_handles_account_switch_and_db_reset(self) -> None:
        native = FakeNative()
        native.self_username = "wxid_acct1"
        native.sessions_list = [
            {"username": "wxid_stranger", "display_name": "陌生人", "is_group": False, "last_msg_locald_id": 500},
            {"username": "wxid_friend", "display_name": "好友", "is_group": False, "last_msg_locald_id": 600},
        ]
        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_friend")
        self.assertEqual(await adapter.poll_once(), 0)

        # Same-account DB reset on disallowed session updates cursor to 50 without replay
        native.sessions_list[0]["last_msg_locald_id"] = 50
        self.assertEqual(await adapter.poll_once(), 0)
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_stranger"], 50)
        self.assertEqual(cursors["sessions"]["wxid_friend"], 600)

        # Account switch detected via cursor regression on disallowed session wipes stale allowed cursor
        native.self_username = "wxid_acct2"
        native.sessions_list = [
            {"username": "wxid_stranger", "display_name": "陌生人", "is_group": False, "last_msg_locald_id": 10},
        ]
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["self_username"], "wxid_acct2")
        self.assertEqual(cursors["sessions"]["wxid_stranger"], 10)
        self.assertNotIn("wxid_friend", cursors["sessions"])

    async def test_incremental_cursor_persistence_survives_mid_poll_crash(self) -> None:
        class CrashOnSecondNative(FakeNative):
            async def query(self, method: str, **kwargs):
                if method == "messages" and kwargs.get("target") == "wxid_b":
                    raise RuntimeError("simulated crash on session B")
                return await super().query(method, **kwargs)

        native = CrashOnSecondNative()
        native.sessions_list = [
            {"username": "wxid_a", "display_name": "A", "is_group": False, "last_msg_locald_id": 1},
            {"username": "wxid_b", "display_name": "B", "is_group": False, "last_msg_locald_id": 1},
        ]
        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_a")
        bridge.whitelist.add_private("wxid_b")
        await adapter.poll_once()

        native.sessions_list[0]["last_msg_locald_id"] = 2
        native.sessions_list[1]["last_msg_locald_id"] = 2
        native.messages_by_target["wxid_a"] = [
            {"id": "2", "local_id": 2, "direction": "incoming", "sender": "wxid_a", "type": 1, "text": "A的新消息"}
        ]
        with self.assertRaisesRegex(RuntimeError, "simulated crash"):
            await adapter.poll_once()

        self.assertEqual(queue.qsize(), 1)
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_a"], 2)

    async def test_whitelist_command_authorization_and_persistence(self) -> None:
        Main = _get_main_cls()
        os.environ["WECHAT_LISTENER_DIR"] = str(self.data_dir)
        os.environ["ADMIN_ONLY"] = "true"
        plugin = Main(context=object())

        with self.assertRaisesRegex(PermissionError, "webchat"):
            async for _ in plugin.whitelist_command(FakeWebchatEvent(platform="wechat_desktop"), "状态"):
                pass
        with self.assertRaisesRegex(PermissionError, "管理员"):
            async for _ in plugin.whitelist_command(FakeWebchatEvent(admin=False), "状态"):
                pass

        admin_ev = FakeWebchatEvent()
        outputs = [out async for out in plugin.whitelist_command(admin_ev, "添加私聊", "wxid_vip")]
        summary = json.loads(outputs[0])
        self.assertEqual(summary["private_whitelist"], ["wxid_vip"])
        self.assertFalse(summary["group_reply_enabled"])

        outputs = [out async for out in plugin.whitelist_command(admin_ev, "开启群回复")]
        self.assertTrue(json.loads(outputs[0])["group_reply_enabled"])

        reloaded = WhitelistStore(self.data_dir / "whitelist.json")
        self.assertEqual(reloaded.private_whitelist, ["wxid_vip"])
        self.assertTrue(reloaded.group_reply_enabled)

    async def test_event_send_streaming_and_adapter_send_by_session(self) -> None:
        native = FakeNative()
        sent_calls: list[tuple[str, str, str]] = []
        adapter, _, _ = self.make_adapter(native, send_calls=sent_calls)
        try:
            abm = adapter._build_astrbot_message(
                {"id": "1", "local_id": 1, "sender": "wxid_friend", "text": "你好"},
                username="wxid_friend",
                display_name="好友A",
                self_username="wxid_self",
                is_group=False,
            )
            ev = adapter.create_event(abm)
            await ev.send(MessageChain([At(qq="wxid_friend", name="好友A"), Plain("收到")]))
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][1], "wxid_friend")
            self.assertEqual(sent_calls[0][2], "@好友A 收到")
            self.assertEqual(len(ev.super_send_calls), 1)
            self.assertEqual(ev.super_send_calls[0].chain, [])

            async def gen():
                yield MessageChain([Plain("第一段")])
                yield MessageChain([Plain("第二段")])

            await ev.send_streaming(gen(), use_fallback=True)
            self.assertEqual(len(sent_calls), 2)
            self.assertEqual(sent_calls[1][2], "第一段第二段")
            self.assertEqual(len(ev.super_streaming_calls), 1)
        finally:
            await adapter.terminate()

    async def test_desktop_control_navigate_prefers_left_row_and_fails_closed_on_duplicates(self) -> None:
        native = FakeNative()
        bridge = RuntimeBridge.instance()
        control = DesktopControl(bridge, native, self.data_dir)

        def make_tree(rows: list[dict], header: str = "当前窗口") -> dict:
            return {
                "id": 8,
                "rect": {"x": 0, "y": 0, "w": 1000, "h": 600},
                "tree": {
                    "bounds": {"x": 0, "y": 0, "w": 1000, "h": 600},
                    "children": [
                        {"role": "label", "name": header, "children": []},
                        {"role": "list", "name": "会话", "children": rows},
                    ],
                },
            }

        # Case 1: single visible left row switches directly without ctrl+f
        single_row_tree = make_tree(
            [{"role": "list item", "name": f"{TARGET}\n消息预览", "bounds": {"x": 10, "y": 20, "w": 100, "h": 40}, "children": []}]
        )
        switched_tree = make_tree([], header=TARGET)
        client1 = SimpleNamespace(
            desktop=mock.AsyncMock(return_value={"focus": 8, "windows": [{"id": 8, "app_id": "wechat", "title": "微信"}]}),
            _request_json=mock.AsyncMock(side_effect=[single_row_tree, switched_tree]),
            act=mock.AsyncMock(return_value={"failed": False}),
        )
        snap = await control.navigate(client1, TARGET)
        self.assertTrue(snap.target_verified)
        self.assertEqual([call.args[0] for call in client1.act.await_args_list], ["click"])

        # Case 2: duplicate visible rows fail closed immediately WITHOUT ctrl+f
        dup_tree = make_tree(
            [
                {"role": "list item", "name": f"{TARGET}\n第一", "bounds": {"x": 10, "y": 20, "w": 100, "h": 40}, "children": []},
                {"role": "list item", "name": f"{TARGET} 备注\n第二", "bounds": {"x": 10, "y": 60, "w": 100, "h": 40}, "children": []},
            ]
        )
        client2 = SimpleNamespace(
            desktop=mock.AsyncMock(return_value={"focus": 8, "windows": [{"id": 8, "app_id": "wechat", "title": "微信"}]}),
            _request_json=mock.AsyncMock(return_value=dup_tree),
            act=mock.AsyncMock(return_value={"failed": False}),
        )
        with self.assertRaisesRegex(Waiting, "存在多个同名会话"):
            await control.navigate(client2, TARGET)
        client2.act.assert_not_awaited()

    async def test_same_tick_whitelist_with_existing_int_cursor_does_not_replay(self) -> None:
        native = FakeNative()
        native.self_username = "wxid_self"
        native.sessions_list = [
            {"username": "wxid_late", "display_name": "后加好友", "is_group": False, "last_msg_locald_id": 10},
        ]
        native.messages_by_target["wxid_late"] = [
            {"id": "10", "local_id": 10, "direction": "incoming", "sender": "wxid_late", "type": 1, "text": "旧消息10"},
        ]
        adapter, queue, bridge = self.make_adapter(native)
        self.assertEqual(await adapter.poll_once(), 0)

        # Message 11 arrives while disallowed, and admin adds wxid_late in the same tick before next poll.
        native.sessions_list[0]["last_msg_locald_id"] = 11
        native.messages_by_target["wxid_late"].append(
            {"id": "11", "local_id": 11, "direction": "incoming", "sender": "wxid_late", "type": 1, "text": "未授权期间11"}
        )
        bridge.whitelist.add_private("wxid_late")

        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["sessions"]["wxid_late"], 11)

        # Only message 12 arriving after whitelist enablement emits.
        native.sessions_list[0]["last_msg_locald_id"] = 12
        native.messages_by_target["wxid_late"].append(
            {"id": "12", "local_id": 12, "direction": "incoming", "sender": "wxid_late", "type": 1, "text": "授权后新12"}
        )
        self.assertEqual(await adapter.poll_once(), 1)
        self.assertEqual(queue.get_nowait().message_str, "授权后新12")

    async def test_startup_self_username_probe_skips_broken_and_empty_sessions(self) -> None:
        class BrokenFirstNative(FakeNative):
            async def query(self, method: str, **kwargs):
                if method == "messages":
                    target = kwargs.get("target")
                    if target == "wxid_broken_allowed":
                        raise RuntimeError("TargetNotFound")
                    if target == "wxid_empty_self":
                        return {"target": target, "self_username": "", "messages": []}
                return await super().query(method, **kwargs)

        native = BrokenFirstNative()
        native.self_username = "wxid_acct1"
        native.sessions_list = [
            {"username": "wxid_broken_allowed", "display_name": "坏会话", "is_group": False, "last_msg_locald_id": 5},
            {"username": "wxid_empty_self", "display_name": "空self", "is_group": False, "last_msg_locald_id": 6},
            {"username": "wxid_healthy_other", "display_name": "正常会话", "is_group": False, "last_msg_locald_id": 7},
        ]
        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_broken_allowed")
        bridge.whitelist.add_private("wxid_healthy_other")

        self.assertEqual(await adapter.poll_once(), 0)
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["self_username"], "wxid_acct1")

        # Subsequent account switch must be detected cleanly without replaying old history.
        native.self_username = "wxid_acct2"
        native.sessions_list = [
            {"username": "wxid_healthy_other", "display_name": "正常会话", "is_group": False, "last_msg_locald_id": 20},
        ]
        native.messages_by_target["wxid_healthy_other"] = [
            {"id": "20", "local_id": 20, "direction": "incoming", "sender": "wxid_healthy_other", "type": 1, "text": "账号2旧消息"}
        ]
        self.assertEqual(await adapter.poll_once(), 0)
        self.assertTrue(queue.empty())
        cursors = json.loads((self.data_dir / "platform-cursors.json").read_text(encoding="utf-8"))
        self.assertEqual(cursors["self_username"], "wxid_acct2")
        self.assertEqual(cursors["sessions"]["wxid_healthy_other"], 20)

    def test_create_event_elevates_admin_role_only_in_private_chat(self) -> None:
        native = FakeNative()
        adapter, _, bridge = self.make_adapter(native)
        bridge.whitelist.add_admin("wxid_owner")
        bridge.whitelist.add_private("wxid_guest")

        # 1. Admin wxid in FRIEND_MESSAGE -> role == "admin" (is_admin() True)
        abm_admin_private = adapter._build_astrbot_message(
            {"id": "1", "local_id": 1, "sender": "wxid_owner", "text": "查状态"},
            username="wxid_owner",
            display_name=TARGET,
            self_username="wxid_self",
            is_group=False,
        )
        ev_admin_private = adapter.create_event(abm_admin_private)
        self.assertEqual(ev_admin_private.role, "admin")
        self.assertTrue(ev_admin_private.is_admin())

        # 2. Admin wxid in GROUP_MESSAGE -> role == "member" (is_admin() False)
        abm_admin_group = adapter._build_astrbot_message(
            {
                "id": "2",
                "local_id": 2,
                "sender": "wxid_owner",
                "text": "@bot 查状态",
                "mentions": {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
            },
            username="12345@chatroom",
            display_name="测试群",
            self_username="wxid_self",
            is_group=True,
        )
        ev_admin_group = adapter.create_event(abm_admin_group)
        self.assertEqual(ev_admin_group.role, "member")
        self.assertFalse(ev_admin_group.is_admin())

        # 3. Non-admin whitelisted friend in FRIEND_MESSAGE -> role == "member"
        abm_guest_private = adapter._build_astrbot_message(
            {"id": "3", "local_id": 3, "sender": "wxid_guest", "text": "你好"},
            username="wxid_guest",
            display_name="好友",
            self_username="wxid_self",
            is_group=False,
        )
        ev_guest_private = adapter.create_event(abm_guest_private)
        self.assertEqual(ev_guest_private.role, "member")
        self.assertFalse(ev_guest_private.is_admin())

    async def test_desktop_control_send_text_handles_multiline_and_single_line(self) -> None:
        class StatefulWeChatNative(FakeNative):
            def __init__(self) -> None:
                super().__init__()
                self.self_username = "wxid_self"
                self.display_names["wxid_owner"] = TARGET
                self.messages_by_target["wxid_owner"] = [
                    {"id": "1", "local_id": 1, "direction": "incoming", "sender": "wxid_owner", "type": 1, "text": "hello"}
                ]
                self.next_local_id = 2

        native = StatefulWeChatNative()
        bridge = RuntimeBridge.instance()
        bridge.data_dir = self.data_dir
        plugin_stub = SimpleNamespace(
            _operation_lock=bridge.operation_lock,
            _listener=None,
            manual_until=0.0,
        )
        control = DesktopControl(plugin_stub, native, self.data_dir)
        draft_buf = [""]
        act_log: list[tuple[str, dict]] = []

        def make_tree() -> dict:
            cur = draft_buf[0]
            return {
                "id": 8,
                "rect": {"x": 0, "y": 0, "w": 1000, "h": 600},
                "tree": {
                    "bounds": {"x": 0, "y": 0, "w": 1000, "h": 600},
                    "children": [
                        {"role": "label", "name": TARGET, "children": []},
                        {"role": "list", "name": "消息", "bounds": {"x": 300, "y": 50, "w": 600, "h": 350}, "children": []},
                        {"role": "text", "text": cur, "bounds": {"x": 300, "y": 410, "w": 600, "h": 80}, "children": []},
                        {
                            "role": "button",
                            "name": "发送",
                            "states": {"enabled": bool(cur)},
                            "bounds": {"x": 850, "y": 500, "w": 60, "h": 30},
                            "children": [],
                        },
                    ],
                },
            }

        async def fake_act(action: str, args: dict) -> dict:
            act_log.append((action, dict(args)))
            if action == "type":
                draft_buf[0] += args["text"]
            elif action == "key":
                k = args["keys"]
                if k == "shift+return":
                    draft_buf[0] += "\n"
                elif k == "Return":
                    sent = draft_buf[0]
                    draft_buf[0] = ""
                    lid = native.next_local_id
                    native.next_local_id += 1
                    native.messages_by_target["wxid_owner"].append(
                        {
                            "id": str(100 + lid),
                            "local_id": lid,
                            "server_id": 100 + lid,
                            "direction": "outgoing",
                            "sender": "wxid_self",
                            "type": 1,
                            "text": sent,
                        }
                    )
            return {"failed": False}

        client = SimpleNamespace(
            desktop=mock.AsyncMock(return_value={"focus": 8, "windows": [{"id": 8, "app_id": "wechat", "title": "微信"}]}),
            _request_json=mock.AsyncMock(side_effect=lambda *a, **kw: make_tree()),
            act=mock.AsyncMock(side_effect=fake_act),
        )
        plugin_stub._client = lambda: client

        # 1. Multiline with blank line + \r\n normalization
        req1 = "11111111-1111-4111-8111-111111111111"
        res1 = await control.send_text(req1, "wxid_owner", "第一行\r\n\r\n第二行", automatic=True, bypass_legacy_listener_check=True)
        self.assertEqual(res1["phase"], "confirmed")
        self.assertEqual(res1["message"]["text"], "第一行\n\n第二行")
        self.assertEqual(
            act_log,
            [
                ("click", {"at": [600, 450]}),
                ("type", {"text": "第一行"}),
                ("key", {"keys": "shift+return"}),
                ("key", {"keys": "shift+return"}),
                ("type", {"text": "第二行"}),
                ("key", {"keys": "Return"}),
            ],
        )

        # 2. Single-line message uses single type without shift+return
        act_log.clear()
        req2 = "22222222-2222-4222-8222-222222222222"
        res2 = await control.send_text(req2, "wxid_owner", "单行消息", automatic=True, bypass_legacy_listener_check=True)
        self.assertEqual(res2["phase"], "confirmed")
        self.assertEqual(
            act_log,
            [
                ("click", {"at": [600, 450]}),
                ("type", {"text": "单行消息"}),
                ("key", {"keys": "Return"}),
            ],
        )

    def test_format_wechat_plain_text_cleans_markdown_and_keeps_json_and_ids(self) -> None:
        raw_md = (
            "### 状态总览\n"
            "- **/api 状态**: Sub2API、New API 健康检查均返回正常 (`ok`)。\n"
            "- ✅ 已连接账号 `wxid_example_account` 与密钥 `adm_sc_example__key`\n"
            "- **newapi 渠道**: 查看 [后台](https://newapi.example.com)\n"
            "```json\n"
            "hello\n"
            "```\n"
        )
        cleaned = format_wechat_plain_text(raw_md)
        self.assertEqual(
            cleaned,
            "📌 状态总览\n"
            "• /api 状态: Sub2API、New API 健康检查均返回正常 (ok)。\n"
            "✅ 已连接账号 wxid_example_account 与密钥 adm_sc_example__key\n"
            "• newapi 渠道: 查看 后台 (https://newapi.example.com)\n"
            "hello",
        )
        # Pure JSON slash command output stays untouched
        json_payload = '{"online": true, "models": ["gpt-6.1-sol"]}'
        self.assertEqual(format_wechat_plain_text(json_payload), json_payload)
        self.assertEqual(extract_outbound_text(MessageChain([Plain("**加粗** `code`")])), "加粗 code")

    async def test_image_message_formatting_and_optional_media_component(self) -> None:
        native = FakeNative()
        native.self_username = "wxid_self"
        adapter, queue, bridge = self.make_adapter(native)
        bridge.whitelist.add_private("wxid_friend")

        img_msg = {
            "id": "101",
            "local_id": 101,
            "direction": "incoming",
            "sender": "wxid_friend",
            "type": 3,
            "text": None,
            "image": {"width": 1280, "height": 720, "length": 88400},
        }
        abm = adapter._build_astrbot_message(
            img_msg,
            username="wxid_friend",
            display_name="好友",
            self_username="wxid_self",
            is_group=False,
        )
        self.assertIn("1280x720", abm.message_str)
        self.assertIn("请补充关键报错文字", abm.message_str)

        import wechat_platform_adapter as wpa

        class _FakeImageComp:
            def __init__(self, payload: str) -> None:
                self.payload = payload

            @classmethod
            def fromBase64(cls, b64: str):
                return cls(f"b64:{b64}")

        with mock.patch.object(wpa, "Image", _FakeImageComp):
            abm2 = adapter._build_astrbot_message(
                {**img_msg, "image_base64": "AAAA"},
                username="wxid_friend",
                display_name="好友",
                self_username="wxid_self",
                is_group=False,
            )
            self.assertEqual(abm2.message_str, "[图片消息]")
            self.assertEqual(len(abm2.message), 2)
            self.assertEqual(abm2.message[0].payload, "b64:AAAA")


if __name__ == "__main__":
    unittest.main()
