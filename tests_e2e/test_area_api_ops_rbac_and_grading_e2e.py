"""Opaque-box E2E tests for Features F5 & F6 (`api_ops_plugin` RBAC, channel/persona isolation, 3-tier grading, and confirmation flow)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from tests_e2e.harness import (
    ConfigSandbox,
    RecordedHttpRequest,
    StubContext,
    StubMessageType,
    StubProviderRequest,
    StubToolSet,
    astrbot_runtime_stub,
    make_event,
    mock_aiohttp_session,
    temp_environ,
)


def _all_tool_names(security_mod: object) -> list[str]:
    return [
        *sorted(security_mod.ADMIN_API_TOOLS),
        *sorted(security_mod.DESKTOP_TOOLS),
        *sorted(security_mod.PUBLIC_API_TOOLS),
        "weather",
    ]


def _make_toolset(names: list[str], stub_tool_cls: type) -> StubToolSet:
    return StubToolSet(tools=[stub_tool_cls(name=n) for n in names])


async def _collect_command_texts(agen) -> list[str]:
    outputs: list[str] = []
    async for res in agen:
        outputs.append(res.get_plain_text())
    return outputs


def _default_api_routes(req: RecordedHttpRequest) -> dict[str, object]:
    url = req.url
    if req.method == "GET" and url.endswith("/health"):
        return {"status": 200, "json": {"status": "ok", "ok": True, "version": "1.0"}}
    if req.method == "GET" and url.endswith("/api/v1/admin/groups/all"):
        return {"status": 200, "json": {"data": ["gpt-4o", "claude-3-7-sonnet"]}}
    if req.method == "GET" and "/api/v1/admin/accounts" in url:
        return {"status": 200, "json": {"items": [{"id": "acc-1", "enabled": True}]}}
    if req.method == "PUT" and "/api/v1/admin/accounts/" in url:
        return {"status": 200, "json": {"ok": True, "updated": req.json_body}}
    if req.method == "POST" and url.endswith("/api/v1/admin/redeem-codes/create-and-redeem"):
        return {"status": 200, "json": {"ok": True, "redeemed": req.json_body}}
    if req.method == "GET" and url.endswith("/api/status"):
        return {"status": 200, "json": {"success": True, "data": {"status": "healthy"}}}
    if req.method == "GET" and url.endswith("/api/models"):
        return {"status": 200, "json": {"data": ["gpt-4o"]}}
    if req.method == "GET" and "/api/channel/test/" in url:
        return {"status": 200, "json": {"success": True, "latency_ms": 42}}
    if req.method == "POST" and url.endswith("/status") and "/api/channel/" in url:
        return {"status": 200, "json": {"success": True, "cleared": True, "updated": req.json_body}}
    if req.method == "GET" and "/api/channel/" in url:
        return {"status": 200, "json": {"success": True, "items": [{"id": 1, "status": 1}]}}
    if req.method == "PUT" and url.endswith("/api/channel/"):
        return {"status": 200, "json": {"success": True, "updated": req.json_body}}
    if req.method == "GET" and "/api/token/" in url:
        return {"status": 200, "json": {"success": True, "items": [{"id": 1, "name": "tok-1"}]}}
    if req.method == "POST" and url.endswith("/api/token/"):
        return {"status": 200, "json": {"success": True, "created": req.json_body}}
    if req.method == "PUT" and url.endswith("/api/token/"):
        return {"status": 200, "json": {"success": True, "updated": req.json_body}}
    return {"status": 404, "json": {"error": f"unhandled {req.method} {url}"}}


class _ApiOpsPluginE2EBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.sandbox = ConfigSandbox()
        self.addCleanup(self.sandbox.cleanup)
        self.sandbox.write_api_ops_secrets()
        self.persona_path = self.sandbox.root / "persona_public.json"
        self.persona_path.write_text(
            json.dumps(
                {
                    "persona_id": "微信助手",
                    "system_prompt": "你是微信助手，仅限公开查询。",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


# ---------------------------------------------------------------------------
# Feature F5 — RBAC & Channel/Persona Isolation (6 Tier 1 + 6 Tier 2)
# ---------------------------------------------------------------------------


class TestApiOpsF5RbacAndIsolationTier1(_ApiOpsPluginE2EBase):
    """Tier 1 happy-path tests for RBAC, channel isolation, and dual-persona isolation (F5)."""

    async def test_f5_t1_01_owner_private_retains_admin_tools_and_butler_prompt(self) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from astrbot.core.agent.tool import FunctionTool
                from api_ops_plugin import main as main_mod, security as sec_mod

                ctx = StubContext()
                plugin = main_mod.Main(ctx, {})
                await plugin.initialize()
                try:
                    expected_tools = _all_tool_names(sec_mod)
                    req = StubProviderRequest(
                        func_tool=_make_toolset(expected_tools, FunctionTool),
                        system_prompt="微信管家提示词",
                    )
                    ev = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_owner",
                        message_type=StubMessageType.FRIEND_MESSAGE,
                        is_admin=False,
                    )
                    await plugin.on_llm_request(ev, req)
                    self.assertEqual(sorted(req.func_tool.names()), sorted(expected_tools))
                    self.assertEqual(req.system_prompt, "微信管家提示词")
                finally:
                    await plugin.terminate()

    async def test_f5_t1_02_webui_admin_retains_admin_tools_and_prompt(self) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from astrbot.core.agent.tool import FunctionTool
                from api_ops_plugin import main as main_mod, security as sec_mod

                ctx = StubContext()
                plugin = main_mod.Main(ctx, {})
                await plugin.initialize()
                try:
                    expected_tools = _all_tool_names(sec_mod)
                    req = StubProviderRequest(
                        func_tool=_make_toolset(expected_tools, FunctionTool),
                        system_prompt="微信管家提示词",
                    )
                    ev = make_event(
                        platform_name="webchat",
                        sender_id="admin_panel",
                        message_type=StubMessageType.FRIEND_MESSAGE,
                        is_admin=True,
                    )
                    await plugin.on_llm_request(ev, req)
                    self.assertEqual(sorted(req.func_tool.names()), sorted(expected_tools))
                    self.assertEqual(req.system_prompt, "微信管家提示词")
                finally:
                    await plugin.terminate()

    async def test_f5_t1_03_non_admin_private_strips_admin_and_desktop_tools_and_forces_public_persona(
        self,
    ) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from astrbot.core.agent.tool import FunctionTool
                from api_ops_plugin import main as main_mod, security as sec_mod

                ctx = StubContext()
                plugin = main_mod.Main(ctx, {})
                await plugin.initialize()
                try:
                    req = StubProviderRequest(
                        func_tool=_make_toolset(_all_tool_names(sec_mod), FunctionTool),
                        system_prompt="微信管家提示词",
                    )
                    ev = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_friend_99",
                        message_type=StubMessageType.FRIEND_MESSAGE,
                        is_admin=False,
                    )
                    await plugin.on_llm_request(ev, req)
                    remaining = set(req.func_tool.names())
                    self.assertEqual(remaining, {"api_ops_public_status", "weather"})
                    self.assertTrue(remaining.isdisjoint(sec_mod.ADMIN_API_TOOLS))
                    self.assertTrue(remaining.isdisjoint(sec_mod.DESKTOP_TOOLS))
                    self.assertEqual(req.system_prompt, "你是微信助手，仅限公开查询。")
                finally:
                    await plugin.terminate()

    async def test_f5_t1_04_group_chat_strips_tools_and_forces_public_persona_even_for_owner(
        self,
    ) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from astrbot.core.agent.tool import FunctionTool
                from api_ops_plugin import main as main_mod, security as sec_mod

                ctx = StubContext()
                plugin = main_mod.Main(ctx, {})
                await plugin.initialize()
                try:
                    req = StubProviderRequest(
                        func_tool=_make_toolset(_all_tool_names(sec_mod), FunctionTool),
                        system_prompt="微信管家提示词",
                    )
                    ev = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_owner",
                        group_id="998877@chatroom",
                        message_type=StubMessageType.GROUP_MESSAGE,
                        is_admin=True,
                    )
                    await plugin.on_llm_request(ev, req)
                    remaining = set(req.func_tool.names())
                    self.assertEqual(remaining, {"api_ops_public_status", "weather"})
                    self.assertTrue(remaining.isdisjoint(sec_mod.ADMIN_API_TOOLS))
                    self.assertTrue(remaining.isdisjoint(sec_mod.DESKTOP_TOOLS))
                    self.assertEqual(req.system_prompt, "你是微信助手，仅限公开查询。")
                finally:
                    await plugin.terminate()

    async def test_f5_t1_05_owner_admin_llm_tools_rejected_in_group_with_zero_upstream_calls(
        self,
    ) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        group_owner = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            group_id="12345@chatroom",
                            message_type=StubMessageType.GROUP_MESSAGE,
                            is_admin=True,
                        )
                        calls = [
                            plugin.api_ops_system_status(group_owner),
                            plugin.api_ops_sub2_list_accounts(group_owner),
                            plugin.api_ops_newapi_list_channels(group_owner),
                            plugin.api_ops_sub2_toggle_account(group_owner, "acc-1", False),
                            plugin.api_ops_newapi_toggle_channel(group_owner, "1", False),
                        ]
                        for coro in calls:
                            with self.assertRaises(PermissionError) as ctx_err:
                                await coro
                            msg = str(ctx_err.exception)
                            self.assertIn("群聊", msg)
                            self.assertIn("私聊", msg)
                        self.assertEqual(recorded, [])
                    finally:
                        await plugin.terminate()

    async def test_f5_t1_06_privileged_commands_rejected_in_group_while_api_status_returns_public_only(
        self,
    ) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        group_owner = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            group_id="12345@chatroom",
                            message_type=StubMessageType.GROUP_MESSAGE,
                            is_admin=True,
                            message_str="/sub2 status",
                        )
                        for coro_gen in (
                            plugin.sub2_command(group_owner, "status"),
                            plugin.newapi_command(group_owner, "channels"),
                            plugin.confirm_command(group_owner, "123456"),
                            plugin.cancel_command(group_owner),
                        ):
                            texts = await _collect_command_texts(coro_gen)
                            self.assertEqual(len(texts), 1)
                            self.assertIn("群聊", texts[0])
                            self.assertIn("私聊", texts[0])
                        self.assertEqual(recorded, [])

                        friend_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_friend",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            is_admin=False,
                            message_str="/api status",
                        )
                        for ev in (friend_ev, group_owner):
                            api_texts = await _collect_command_texts(
                                plugin.api_command(ev, "status")
                            )
                            self.assertEqual(len(api_texts), 1)
                            payload = json.loads(api_texts[0])
                            self.assertEqual(set(payload.keys()), {"online", "models"})
                            self.assertTrue(payload["online"])
                            self.assertEqual(
                                payload["models"], ["gpt-4o", "claude-3-7-sonnet"]
                            )
                    finally:
                        await plugin.terminate()


class TestApiOpsF5RbacAndIsolationTier2(_ApiOpsPluginE2EBase):
    """Tier 2 boundary & adversarial isolation tests (F5)."""

    async def test_f5_t2_01_none_func_tool_and_missing_or_corrupt_persona_file_fallback(
        self,
    ) -> None:
        missing_persona = self.sandbox.root / "nonexistent_persona.json"
        corrupt_persona = self.sandbox.root / "corrupt_persona.json"
        corrupt_persona.write_text("{bad json", encoding="utf-8")

        for persona_candidate in (missing_persona, corrupt_persona):
            with self.sandbox.apply_env(
                API_OPS_PUBLIC_PERSONA_FILE=str(persona_candidate)
            ):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        for ev in (
                            make_event(
                                platform_name="wechat_desktop",
                                sender_id="wxid_friend",
                                message_type=StubMessageType.FRIEND_MESSAGE,
                            ),
                            make_event(
                                platform_name="wechat_desktop",
                                sender_id="wxid_owner",
                                group_id="room@chatroom",
                                message_type=StubMessageType.GROUP_MESSAGE,
                                is_admin=True,
                            ),
                        ):
                            req = StubProviderRequest(
                                func_tool=None,
                                system_prompt="微信管家",
                            )
                            await plugin.on_llm_request(ev, req)
                            self.assertIsNone(req.func_tool)
                            self.assertIn("微信助手", req.system_prompt)
                    finally:
                        await plugin.terminate()

    async def test_f5_t2_02_non_owner_private_friend_rejected_across_all_14_admin_tools_and_commands(
        self,
    ) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod, security as sec_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        friend_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_friend",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            is_admin=False,
                        )
                        tool_invocations = {
                            "api_ops_system_status": lambda: plugin.api_ops_system_status(friend_ev),
                            "api_ops_sub2_list_accounts": lambda: plugin.api_ops_sub2_list_accounts(friend_ev),
                            "api_ops_sub2_list_models": lambda: plugin.api_ops_sub2_list_models(friend_ev),
                            "api_ops_newapi_list_channels": lambda: plugin.api_ops_newapi_list_channels(friend_ev),
                            "api_ops_newapi_check_channel": lambda: plugin.api_ops_newapi_check_channel(friend_ev, "1"),
                            "api_ops_newapi_clear_channel_error": lambda: plugin.api_ops_newapi_clear_channel_error(friend_ev, "1"),
                            "api_ops_newapi_list_tokens": lambda: plugin.api_ops_newapi_list_tokens(friend_ev),
                            "api_ops_sub2_toggle_account": lambda: plugin.api_ops_sub2_toggle_account(friend_ev, "a1", True),
                            "api_ops_sub2_update_account": lambda: plugin.api_ops_sub2_update_account(friend_ev, "a1", concurrency=2),
                            "api_ops_sub2_redeem_code": lambda: plugin.api_ops_sub2_redeem_code(friend_ev, "CODE-1"),
                            "api_ops_newapi_toggle_channel": lambda: plugin.api_ops_newapi_toggle_channel(friend_ev, "1", True),
                            "api_ops_newapi_update_channel": lambda: plugin.api_ops_newapi_update_channel(friend_ev, "1", weight=5),
                            "api_ops_newapi_create_token": lambda: plugin.api_ops_newapi_create_token(friend_ev, "t1"),
                            "api_ops_newapi_toggle_token": lambda: plugin.api_ops_newapi_toggle_token(friend_ev, "1", True),
                        }
                        self.assertEqual(set(tool_invocations.keys()), set(sec_mod.ADMIN_API_TOOLS))
                        for name, fn in tool_invocations.items():
                            with self.subTest(tool=name):
                                with self.assertRaises(PermissionError) as err_ctx:
                                    await fn()
                                self.assertIn("仅限主人私聊或 WebUI 管理员", str(err_ctx.exception))

                        for cmd_gen in (
                            plugin.sub2_command(friend_ev, "accounts"),
                            plugin.newapi_command(friend_ev, "tokens"),
                            plugin.confirm_command(friend_ev, "123456"),
                            plugin.cancel_command(friend_ev),
                        ):
                            texts = await _collect_command_texts(cmd_gen)
                            self.assertEqual(len(texts), 1)
                            self.assertIn("仅限主人私聊或 WebUI 管理员", texts[0])
                        self.assertEqual(recorded, [])
                    finally:
                        await plugin.terminate()

    async def test_f5_t2_03_spoofed_platform_and_non_admin_webchat_rejected(self) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from astrbot.core.agent.tool import FunctionTool
                from api_ops_plugin import main as main_mod, security as sec_mod

                plugin = main_mod.Main(StubContext(), {})
                await plugin.initialize()
                try:
                    spoofed_events = [
                        make_event(
                            platform_name="telegram",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            is_admin=True,
                        ),
                        make_event(
                            platform_name="webchat",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            is_admin=False,
                        ),
                    ]
                    for ev in spoofed_events:
                        req = StubProviderRequest(
                            func_tool=_make_toolset(_all_tool_names(sec_mod), FunctionTool),
                            system_prompt="微信管家",
                        )
                        await plugin.on_llm_request(ev, req)
                        self.assertEqual(set(req.func_tool.names()), {"api_ops_public_status", "weather"})
                        self.assertEqual(req.system_prompt, "你是微信助手，仅限公开查询。")
                        with self.assertRaises(PermissionError):
                            await plugin.api_ops_system_status(ev)
                        texts = await _collect_command_texts(plugin.sub2_command(ev, "status"))
                        self.assertEqual(len(texts), 1)
                        self.assertIn("仅限主人私聊或 WebUI 管理员", texts[0])
                finally:
                    await plugin.terminate()

    async def test_f5_t2_04_group_session_detected_via_umo_or_session_id_even_when_group_id_empty(
        self,
    ) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from astrbot.core.agent.tool import FunctionTool
                from api_ops_plugin import main as main_mod, security as sec_mod

                plugin = main_mod.Main(StubContext(), {})
                await plugin.initialize()
                try:
                    group_via_umo = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_owner",
                        group_id="",
                        session_id="room_via_umo",
                        message_type=StubMessageType.GROUP_MESSAGE,
                        is_admin=True,
                    )
                    group_via_chatroom_session = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_owner",
                        group_id="",
                        session_id="999@chatroom",
                        message_type=StubMessageType.FRIEND_MESSAGE,
                        is_admin=True,
                    )
                    for ev in (group_via_umo, group_via_chatroom_session):
                        req = StubProviderRequest(
                            func_tool=_make_toolset(_all_tool_names(sec_mod), FunctionTool),
                            system_prompt="微信管家",
                        )
                        await plugin.on_llm_request(ev, req)
                        self.assertEqual(set(req.func_tool.names()), {"api_ops_public_status", "weather"})
                        self.assertEqual(req.system_prompt, "你是微信助手，仅限公开查询。")
                        with self.assertRaises(PermissionError) as err_ctx:
                            await plugin.api_ops_sub2_list_accounts(ev)
                        self.assertIn("群聊", str(err_ctx.exception))
                        texts = await _collect_command_texts(plugin.newapi_command(ev, "status"))
                        self.assertIn("群聊", texts[0])
                finally:
                    await plugin.terminate()

    async def test_f5_t2_05_dynamic_future_api_ops_tools_default_stripped(self) -> None:
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from astrbot.core.agent.tool import FunctionTool
                from api_ops_plugin import main as main_mod, security as sec_mod

                plugin = main_mod.Main(StubContext(), {})
                await plugin.initialize()
                try:
                    tool_names = [*_all_tool_names(sec_mod), "api_ops_extra_admin_tool"]
                    for ev in (
                        make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_friend",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        ),
                        make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            group_id="room@chatroom",
                            message_type=StubMessageType.GROUP_MESSAGE,
                            is_admin=True,
                        ),
                    ):
                        req = StubProviderRequest(
                            func_tool=_make_toolset(tool_names, FunctionTool),
                            system_prompt="微信管家",
                        )
                        await plugin.on_llm_request(ev, req)
                        self.assertEqual(
                            set(req.func_tool.names()),
                            {"api_ops_public_status", "weather"},
                        )
                finally:
                    await plugin.terminate()

    async def test_f5_t2_06_blank_owner_wxids_never_match_empty_sender_id(self) -> None:
        self.sandbox.write_api_ops_secrets(owner_ids=["wxid_from_secret", "  ", ""])
        with self.sandbox.apply_env(API_OPS_PUBLIC_PERSONA_FILE=str(self.persona_path)):
            with mock_aiohttp_session(_default_api_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from astrbot.core.agent.tool import FunctionTool
                    from api_ops_plugin import main as main_mod, security as sec_mod

                    plugin = main_mod.Main(
                        StubContext(),
                        {"owner_wxids": ["wxid_from_cfg", ""]},
                    )
                    await plugin.initialize()
                    try:
                        for valid_owner in ("wxid_from_secret", "wxid_from_cfg"):
                            ev = make_event(
                                platform_name="wechat_desktop",
                                sender_id=valid_owner,
                                message_type=StubMessageType.FRIEND_MESSAGE,
                                is_admin=False,
                            )
                            req = StubProviderRequest(
                                func_tool=_make_toolset(_all_tool_names(sec_mod), FunctionTool),
                                system_prompt="微信管家",
                            )
                            await plugin.on_llm_request(ev, req)
                            self.assertIn("api_ops_system_status", req.func_tool.names())
                            res_json = json.loads(await plugin.api_ops_system_status(ev))
                            self.assertTrue(res_json["sub2api"]["ok"])

                        empty_sender = make_event(
                            platform_name="wechat_desktop",
                            sender_id="",
                            session_id="anon_session",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            is_admin=False,
                        )
                        req_anon = StubProviderRequest(
                            func_tool=_make_toolset(_all_tool_names(sec_mod), FunctionTool),
                            system_prompt="微信管家",
                        )
                        await plugin.on_llm_request(empty_sender, req_anon)
                        self.assertEqual(
                            set(req_anon.func_tool.names()),
                            {"api_ops_public_status", "weather"},
                        )
                        with self.assertRaises(PermissionError):
                            await plugin.api_ops_system_status(empty_sender)
                    finally:
                        await plugin.terminate()


# ---------------------------------------------------------------------------
# Feature F6 — 3-Tier Grading & /确认 Flow (6 Tier 1 + 6 Tier 2)
# ---------------------------------------------------------------------------


class TestApiOpsF6GradingAndConfirmTier1(_ApiOpsPluginE2EBase):
    """Tier 1 happy-path tests for 3-tier grading, /确认, /取消, and audit.jsonl (F6)."""

    async def test_f6_t1_01_tier1_read_and_health_commands_and_tools_execute_directly(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        webui_ev = make_event(
                            platform_name="webchat",
                            sender_id="admin",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            is_admin=True,
                        )

                        api_out = json.loads(
                            (await _collect_command_texts(plugin.api_command(owner_ev, "status")))[0]
                        )
                        self.assertIn("sub2api", api_out)
                        self.assertIn("newapi", api_out)
                        self.assertTrue(api_out["sub2api"]["ok"])
                        self.assertTrue(api_out["newapi"]["ok"])

                        for gen in (
                            plugin.sub2_command(owner_ev, "status"),
                            plugin.sub2_command(owner_ev, "accounts"),
                            plugin.sub2_command(owner_ev, "models"),
                            plugin.newapi_command(webui_ev, "status"),
                            plugin.newapi_command(webui_ev, "channels"),
                            plugin.newapi_command(webui_ev, "tokens"),
                            plugin.newapi_command(webui_ev, "check", "1"),
                            plugin.newapi_command(webui_ev, "clear", "1"),
                        ):
                            texts = await _collect_command_texts(gen)
                            self.assertEqual(len(texts), 1)
                            data = json.loads(texts[0])
                            self.assertNotEqual(data.get("status"), "pending_confirmation")

                        check_res = json.loads(
                            await plugin.api_ops_newapi_check_channel(owner_ev, "1")
                        )
                        self.assertTrue(check_res["success"])
                        clear_res = json.loads(
                            await plugin.api_ops_newapi_clear_channel_error(owner_ev, "1")
                        )
                        self.assertTrue(clear_res["cleared"])

                        paths = [(r.method, r.url) for r in recorded]
                        self.assertTrue(any(m == "GET" and u.endswith("/health") for m, u in paths))
                        self.assertTrue(any(m == "GET" and "/api/v1/admin/accounts" in u for m, u in paths))
                        self.assertTrue(any(m == "GET" and u.endswith("/api/v1/admin/groups/all") for m, u in paths))
                        self.assertTrue(any(m == "GET" and u.endswith("/api/status") for m, u in paths))
                        self.assertTrue(any(m == "GET" and "/api/channel/" in u for m, u in paths))
                        self.assertTrue(any(m == "GET" and "/api/token/" in u for m, u in paths))
                        self.assertTrue(any(m == "GET" and u.endswith("/api/channel/test/1") for m, u in paths))
                        self.assertTrue(any(m == "POST" and u.endswith("/api/channel/1/status") for m, u in paths))

                        audits = self.sandbox.read_audit_jsonl()
                        self.assertEqual(len(audits), 2)
                        for entry in audits:
                            self.assertEqual(entry["tier"], "tier1")
                            self.assertEqual(entry["status"], "success")
                            self.assertEqual(entry["action"], "newapi_clear_channel_error")
                            self.assertEqual(entry["target_id"], "1")
                    finally:
                        await plugin.terminate()

    async def test_f6_t1_02_tier2_commands_and_tools_prepare_6digit_confirmation_without_writes(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        cmd_cases = [
                            (plugin.sub2_command(owner_ev, "enable", "acc-1"), "acc-1"),
                            (plugin.sub2_command(owner_ev, "disable", "acc-2"), "acc-2"),
                            (plugin.sub2_command(owner_ev, "redeem", "CODE-9", "acc-3"), "acc-3"),
                            (plugin.newapi_command(owner_ev, "enable", "11"), "11"),
                            (plugin.newapi_command(owner_ev, "disable", "12"), "12"),
                            (plugin.newapi_command(owner_ev, "token_enable", "21"), "21"),
                            (plugin.newapi_command(owner_ev, "token_disable", "22"), "22"),
                        ]
                        for gen, target in cmd_cases:
                            payload = json.loads((await _collect_command_texts(gen))[0])
                            self.assertEqual(payload["status"], "pending_confirmation")
                            self.assertRegex(payload["confirmation_code"], r"^\d{6}$")
                            self.assertEqual(payload["ttl_seconds"], 60)
                            self.assertEqual(payload["target_id"], target)
                            self.assertIn("/确认", payload["instruction"])

                        tool_cases = [
                            (plugin.api_ops_sub2_toggle_account(owner_ev, "acc-10", False), "acc-10"),
                            (plugin.api_ops_sub2_update_account(owner_ev, "acc-11", concurrency=3, weight=2), "acc-11"),
                            (plugin.api_ops_sub2_redeem_code(owner_ev, "CODE-X", "acc-12"), "acc-12"),
                            (plugin.api_ops_newapi_toggle_channel(owner_ev, "31", True), "31"),
                            (plugin.api_ops_newapi_update_channel(owner_ev, "32", weight=5, priority=1, quota=100), "32"),
                            (plugin.api_ops_newapi_create_token(owner_ev, "my-tok", remain_quota=500), "my-tok"),
                            (plugin.api_ops_newapi_toggle_token(owner_ev, "41", False), "41"),
                        ]
                        for coro, target in tool_cases:
                            payload = json.loads(await coro)
                            self.assertEqual(payload["status"], "pending_confirmation")
                            self.assertRegex(payload["confirmation_code"], r"^\d{6}$")
                            self.assertEqual(payload["ttl_seconds"], 60)
                            self.assertEqual(payload["target_id"], target)
                            self.assertIn("/确认", payload["instruction"])

                        self.assertEqual(recorded, [])
                    finally:
                        await plugin.terminate()

    async def test_f6_t1_03_sub2_confirm_executes_deterministically_with_write_key_and_idempotency(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    ctx = StubContext()
                    plugin = main_mod.Main(ctx, {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        p1 = json.loads(
                            await plugin.api_ops_sub2_toggle_account(owner_ev, "acc-7", False)
                        )
                        p2 = json.loads(
                            await plugin.api_ops_sub2_update_account(
                                owner_ev, "acc-7", concurrency=5, weight=10
                            )
                        )
                        p3 = json.loads(
                            await plugin.api_ops_sub2_redeem_code(
                                owner_ev, "REDEEM-ABC", "acc-7"
                            )
                        )

                        for prep in (p1, p2, p3):
                            code = prep["confirmation_code"]
                            confirm_ev = make_event(
                                platform_name="wechat_desktop",
                                sender_id="wxid_owner",
                                message_type=StubMessageType.FRIEND_MESSAGE,
                                message_str=f"/确认 {code}",
                            )
                            res = json.loads(
                                (await _collect_command_texts(plugin.confirm_command(confirm_ev)))[0]
                            )
                            self.assertEqual(res["status"], "executed")
                            self.assertEqual(res["target_id"], "acc-7")

                        self.assertEqual(ctx.llm_calls, [])
                        self.assertEqual(len(recorded), 3)
                        audits = self.sandbox.read_audit_jsonl()
                        self.assertEqual(len(audits), 3)

                        self.assertEqual(recorded[0].method, "PUT")
                        self.assertTrue(recorded[0].url.endswith("/api/v1/admin/accounts/acc-7"))
                        self.assertEqual(recorded[0].json_body, {"status": "disabled"})
                        self.assertEqual(recorded[0].headers["x-api-key"], "sub2-primary-write-key")
                        self.assertEqual(
                            recorded[0].headers["Idempotency-Key"],
                            audits[0]["idempotency_key"],
                        )

                        self.assertEqual(recorded[1].method, "PUT")
                        self.assertEqual(recorded[1].json_body, {"concurrency": 5, "weight": 10})
                        self.assertEqual(
                            recorded[1].headers["Idempotency-Key"],
                            audits[1]["idempotency_key"],
                        )

                        self.assertEqual(recorded[2].method, "POST")
                        self.assertTrue(recorded[2].url.endswith("/api/v1/admin/redeem-codes/create-and-redeem"))
                        self.assertEqual(
                            recorded[2].json_body,
                            {"code": "REDEEM-ABC", "account_id": "acc-7"},
                        )
                        self.assertEqual(recorded[2].headers["x-api-key"], "sub2-primary-write-key")
                        self.assertTrue(recorded[2].headers.get("Idempotency-Key"))
                        self.assertEqual(
                            recorded[2].headers["Idempotency-Key"],
                            audits[2]["idempotency_key"],
                        )
                    finally:
                        await plugin.terminate()

    async def test_f6_t1_04_newapi_confirm_executes_with_int_coercion_and_auth_headers(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    ctx = StubContext()
                    plugin = main_mod.Main(ctx, {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        preps = [
                            json.loads(
                                await plugin.api_ops_newapi_toggle_channel(owner_ev, "15", True)
                            ),
                            json.loads(
                                await plugin.api_ops_newapi_update_channel(
                                    owner_ev, "15", weight=8, priority=2, quota=500
                                )
                            ),
                            json.loads(
                                await plugin.api_ops_newapi_create_token(
                                    owner_ev, "svc-tok", remain_quota=1000, models="gpt-4o"
                                )
                            ),
                            json.loads(
                                await plugin.api_ops_newapi_toggle_token(owner_ev, "9", False)
                            ),
                        ]
                        for prep in preps:
                            out = json.loads(
                                (
                                    await _collect_command_texts(
                                        plugin.confirm_command(owner_ev, prep["confirmation_code"])
                                    )
                                )[0]
                            )
                            self.assertEqual(out["status"], "executed")

                        self.assertEqual(ctx.llm_calls, [])
                        self.assertEqual(len(recorded), 4)
                        for req in recorded:
                            self.assertEqual(
                                req.headers["Authorization"],
                                "Bearer newapi-admin-token-placeholder",
                            )
                            self.assertEqual(req.headers["New-Api-User"], "1")

                        self.assertEqual(recorded[0].method, "POST")
                        self.assertTrue(recorded[0].url.endswith("/api/channel/15/status"))
                        self.assertEqual(recorded[0].json_body, {"status": 1})

                        self.assertEqual(recorded[1].method, "PUT")
                        self.assertEqual(
                            recorded[1].json_body,
                            {"id": 15, "weight": 8, "priority": 2, "quota": 500},
                        )

                        self.assertEqual(recorded[2].method, "POST")
                        self.assertTrue(recorded[2].url.endswith("/api/token/"))
                        self.assertEqual(
                            recorded[2].json_body,
                            {
                                "name": "svc-tok",
                                "remain_quota": 1000,
                                "unlimited_quota": False,
                                "models": "gpt-4o",
                            },
                        )

                        self.assertEqual(recorded[3].method, "PUT")
                        self.assertTrue(recorded[3].url.endswith("/api/token/"))
                        self.assertEqual(recorded[3].json_body, {"id": 9, "status": 2})
                    finally:
                        await plugin.terminate()

    async def test_f6_t1_05_cancel_single_and_all_prevents_confirmation_execution(self) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        c1 = json.loads(
                            await plugin.api_ops_sub2_toggle_account(owner_ev, "acc-a", False)
                        )["confirmation_code"]
                        c2 = json.loads(
                            await plugin.api_ops_sub2_toggle_account(owner_ev, "acc-b", False)
                        )["confirmation_code"]

                        cancel1 = (
                            await _collect_command_texts(plugin.cancel_command(owner_ev, c1))
                        )[0]
                        self.assertIn("已取消", cancel1)
                        self.assertIn(c1, cancel1)

                        confirm1 = (
                            await _collect_command_texts(plugin.confirm_command(owner_ev, c1))
                        )[0]
                        self.assertIn("无效、已过期或已使用", confirm1)

                        cancel_all = (
                            await _collect_command_texts(plugin.cancel_command(owner_ev))
                        )[0]
                        self.assertIn("已取消", cancel_all)
                        self.assertIn(c2, cancel_all)

                        confirm2 = (
                            await _collect_command_texts(plugin.confirm_command(owner_ev, c2))
                        )[0]
                        self.assertIn("无效、已过期或已使用", confirm2)
                        self.assertEqual(recorded, [])
                    finally:
                        await plugin.terminate()

    async def test_f6_t1_06_audit_jsonl_records_success_cancelled_and_redacted_error(
        self,
    ) -> None:
        def _routes(req: RecordedHttpRequest) -> dict[str, object]:
            if req.method == "POST" and req.url.endswith("/api/channel/8/status"):
                return {
                    "status": 500,
                    "text": "upstream err Authorization: Bearer newapi-admin-token-placeholder x-api-key=sub2-primary-write-key",
                }
            return _default_api_routes(req)

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        c_ok = json.loads(
                            await plugin.api_ops_sub2_redeem_code(
                                owner_ev, "REDEEM-SECRET", "acc-1"
                            )
                        )["confirmation_code"]
                        ok_text = (
                            await _collect_command_texts(plugin.confirm_command(owner_ev, c_ok))
                        )[0]
                        self.assertEqual(json.loads(ok_text)["status"], "executed")

                        c_cancel = json.loads(
                            await plugin.api_ops_sub2_toggle_account(owner_ev, "acc-2", False)
                        )["confirmation_code"]
                        await _collect_command_texts(plugin.cancel_command(owner_ev, c_cancel))

                        c_fail = json.loads(
                            await plugin.api_ops_newapi_toggle_channel(owner_ev, "8", False)
                        )["confirmation_code"]
                        fail_text = (
                            await _collect_command_texts(plugin.confirm_command(owner_ev, c_fail))
                        )[0]
                        self.assertTrue(fail_text.startswith("执行失败:"))
                        self.assertNotIn("newapi-admin-token-placeholder", fail_text)

                        self.assertTrue(self.sandbox.audit_jsonl.is_file())
                        entries = self.sandbox.read_audit_jsonl()
                        self.assertEqual(len(entries), 3)

                        self.assertEqual(entries[0]["tier"], "tier2")
                        self.assertEqual(entries[0]["status"], "success")
                        self.assertEqual(entries[0]["action"], "sub2_redeem_code")
                        self.assertTrue(entries[0]["idempotency_key"])

                        self.assertEqual(entries[1]["tier"], "tier2")
                        self.assertEqual(entries[1]["status"], "cancelled")

                        self.assertEqual(entries[2]["tier"], "tier2")
                        self.assertEqual(entries[2]["status"], "error")
                        self.assertIn("[REDACTED]", entries[2]["error"])

                        raw_audit = self.sandbox.audit_jsonl.read_text(encoding="utf-8")
                        self.assertNotIn("sub2-primary-write-key", raw_audit)
                        self.assertNotIn("newapi-admin-token-placeholder", raw_audit)
                    finally:
                        await plugin.terminate()


class TestApiOpsF6GradingAndConfirmTier2(_ApiOpsPluginE2EBase):
    """Tier 2 boundary & security tests for confirmation store & tier enforcement (F6)."""

    async def test_f6_t2_01_expired_confirmation_after_60s_fails_without_execution(
        self,
    ) -> None:
        real_monotonic = time.monotonic
        offset = [0.0]

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with patch.object(time, "monotonic", lambda: real_monotonic() + offset[0]):
                    with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                        from api_ops_plugin import main as main_mod

                        plugin = main_mod.Main(StubContext(), {})
                        await plugin.initialize()
                        try:
                            owner_ev = make_event(
                                platform_name="wechat_desktop",
                                sender_id="wxid_owner",
                                message_type=StubMessageType.FRIEND_MESSAGE,
                            )
                            prep = json.loads(
                                (
                                    await _collect_command_texts(
                                        plugin.sub2_command(owner_ev, "enable", "acc-exp")
                                    )
                                )[0]
                            )
                            code = prep["confirmation_code"]
                            offset[0] += 60.5
                            msg = (
                                await _collect_command_texts(plugin.confirm_command(owner_ev, code))
                            )[0]
                            self.assertIn("已过期", msg)
                            self.assertEqual(recorded, [])
                            self.assertEqual(self.sandbox.read_audit_jsonl(), [])
                        finally:
                            await plugin.terminate()

    async def test_f6_t2_02_wrong_6digit_code_fails_without_clobbering_valid_entry(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        real_code = json.loads(
                            (
                                await _collect_command_texts(
                                    plugin.sub2_command(owner_ev, "disable", "acc-safe")
                                )
                            )[0]
                        )["confirmation_code"]
                        wrong_code = "000000" if real_code != "000000" else "999999"

                        wrong_msg = (
                            await _collect_command_texts(
                                plugin.confirm_command(owner_ev, wrong_code)
                            )
                        )[0]
                        self.assertIn("无效、已过期或已使用", wrong_msg)
                        self.assertEqual(recorded, [])

                        ok_msg = json.loads(
                            (
                                await _collect_command_texts(
                                    plugin.confirm_command(owner_ev, real_code)
                                )
                            )[0]
                        )
                        self.assertEqual(ok_msg["status"], "executed")
                        self.assertEqual(len(recorded), 1)
                        self.assertTrue(
                            recorded[0].url.endswith("/api/v1/admin/accounts/acc-safe")
                        )
                    finally:
                        await plugin.terminate()

    async def test_f6_t2_03_actor_id_binding_rejects_other_owner_on_confirm_and_cancel(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner1 = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        owner2 = make_event(
                            platform_name="wechat_desktop",
                            sender_id="astrbot",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        code = json.loads(
                            (
                                await _collect_command_texts(
                                    plugin.newapi_command(owner1, "disable", "7")
                                )
                            )[0]
                        )["confirmation_code"]

                        m1 = (
                            await _collect_command_texts(plugin.confirm_command(owner2, code))
                        )[0]
                        m2 = (
                            await _collect_command_texts(plugin.cancel_command(owner2, code))
                        )[0]
                        self.assertIn("操作者或平台不匹配", m1)
                        self.assertIn("操作者或平台不匹配", m2)
                        self.assertEqual(recorded, [])

                        ok = json.loads(
                            (
                                await _collect_command_texts(plugin.confirm_command(owner1, code))
                            )[0]
                        )
                        self.assertEqual(ok["status"], "executed")
                        self.assertEqual(len(recorded), 1)
                    finally:
                        await plugin.terminate()

    async def test_f6_t2_04_platform_binding_rejects_cross_platform_even_with_same_sender_id(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        wechat_owner = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        webui_same_sender = make_event(
                            platform_name="webchat",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            is_admin=True,
                        )
                        code = json.loads(
                            (
                                await _collect_command_texts(
                                    plugin.sub2_command(wechat_owner, "enable", "acc-plat")
                                )
                            )[0]
                        )["confirmation_code"]

                        cross_msg = (
                            await _collect_command_texts(
                                plugin.confirm_command(webui_same_sender, code)
                            )
                        )[0]
                        self.assertIn("操作者或平台不匹配", cross_msg)
                        self.assertEqual(recorded, [])

                        ok = json.loads(
                            (
                                await _collect_command_texts(
                                    plugin.confirm_command(wechat_owner, code)
                                )
                            )[0]
                        )
                        self.assertEqual(ok["status"], "executed")
                        self.assertEqual(len(recorded), 1)
                    finally:
                        await plugin.terminate()

    async def test_f6_t2_05_concurrent_confirm_single_use_and_malformed_codes(self) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        code = json.loads(
                            await plugin.api_ops_sub2_redeem_code(owner_ev, "CODE-RACE", "acc-9")
                        )["confirmation_code"]

                        async def _attempt() -> str:
                            return (
                                await _collect_command_texts(plugin.confirm_command(owner_ev, code))
                            )[0]

                        results = await asyncio.gather(*[_attempt() for _ in range(10)])
                        executed = [r for r in results if '"status": "executed"' in r]
                        rejected = [r for r in results if "无效、已过期或已使用" in r]
                        self.assertEqual(len(executed), 1)
                        self.assertEqual(len(rejected), 9)
                        redeem_hits = [r for r in recorded if r.url.endswith("/api/v1/admin/redeem-codes/create-and-redeem")]
                        self.assertEqual(len(redeem_hits), 1)

                        replay = (
                            await _collect_command_texts(plugin.confirm_command(owner_ev, code))
                        )[0]
                        self.assertIn("无效、已过期或已使用", replay)

                        empty_msg = (
                            await _collect_command_texts(plugin.confirm_command(owner_ev, ""))
                        )[0]
                        self.assertIn("用法", empty_msg)

                        for bad_code in ("abc123", "12345"):
                            bad_msg = (
                                await _collect_command_texts(
                                    plugin.confirm_command(owner_ev, bad_code)
                                )
                            )[0]
                            self.assertIn("6 位数字", bad_msg)
                    finally:
                        await plugin.terminate()

    async def test_f6_t2_06_tier3_absent_from_registered_tools_and_command_validation_edge_cases(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)) as registry:
                    from api_ops_plugin import main as main_mod, security as sec_mod

                    registered_tools = {
                        entry["tool_name"]
                        for entry in registry.handlers
                        if entry["kind"] == "llm_tool"
                    }
                    self.assertEqual(
                        registered_tools,
                        set(sec_mod.PUBLIC_API_TOOLS) | set(sec_mod.ADMIN_API_TOOLS),
                    )
                    self.assertTrue(registered_tools.isdisjoint(sec_mod.FORBIDDEN_TIER3_ACTIONS))
                    for forbidden in sec_mod.FORBIDDEN_TIER3_ACTIONS:
                        self.assertFalse(any(forbidden in t for t in registered_tools))

                    with self.assertRaises(PermissionError):
                        store = sec_mod.ConfirmationStore()
                        await store.create(
                            actor_id="wxid_owner",
                            platform="wechat_desktop",
                            action="accounts_export",
                            target_id="*",
                        )

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        self.assertEqual(
                            (await _collect_command_texts(plugin.api_command(owner_ev, "bogus")))[0],
                            "当前仅支持 /api status。",
                        )
                        self.assertIn(
                            "用法:",
                            (await _collect_command_texts(plugin.sub2_command(owner_ev, "enable")))[0],
                        )
                        self.assertIn(
                            "不支持的 /sub2 子命令",
                            (await _collect_command_texts(plugin.sub2_command(owner_ev, "bogus")))[0],
                        )
                        self.assertIn(
                            "用法:",
                            (await _collect_command_texts(plugin.newapi_command(owner_ev, "check")))[0],
                        )
                        self.assertIn(
                            "不支持的 /newapi 子命令",
                            (await _collect_command_texts(plugin.newapi_command(owner_ev, "bogus")))[0],
                        )
                        # Default empty /sub2 defaults to status (Tier 1)
                        sub2_default = json.loads(
                            (await _collect_command_texts(plugin.sub2_command(owner_ev)))[0]
                        )
                        self.assertTrue(sub2_default["ok"])

                        with self.assertRaises(ValueError):
                            await plugin.api_ops_sub2_update_account(owner_ev, "acc-1", None, None)
                        with self.assertRaises(ValueError):
                            await plugin.api_ops_newapi_update_channel(
                                owner_ev, "1", None, None, None
                            )
                    finally:
                        await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
