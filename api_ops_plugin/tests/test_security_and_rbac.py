from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from _stubs import (
    FakeContext,
    FakeEvent,
    FakeFunctionTool,
    FakeProviderRequest,
    FakeToolSet,
    PLUGIN_DIR,
    install_astrbot_stubs,
)

install_astrbot_stubs()

from main import DEFAULT_PUBLIC_SYSTEM_PROMPT, Main  # noqa: E402
from security import (  # noqa: E402
    ADMIN_API_TOOLS,
    DESKTOP_TOOLS,
    FORBIDDEN_TIER3_ACTIONS,
    PUBLIC_API_TOOLS,
    REDACTED,
    SecretConfigError,
    classify_actor,
    load_api_ops_secrets,
    redact_obj,
    redact_secrets,
    require_privileged_private,
    strip_privileged_tools,
)


def _sample_secret_payload(base_url: str = "https://api.example.com") -> dict:
    return {
        "sub2api": {
            "base_url": base_url,
            "read_key": "sk-sub2-read-secret-123456",
            "write_key": "sk-sub2-write-secret-654321",
            "public_models": ["gpt-4o", "claude-3-7-sonnet"],
        },
        "newapi": {
            "base_url": "https://newapi.example.com",
            "admin_token": "sk-newapi-admin-token-998877",
            "user_id": "42",
            "public_models": ["gpt-4o"],
        },
        "owner_wxids": ["wxid_owner_1"],
    }


class SecurityAndRbacTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._old_data_dir = os.environ.get("API_OPS_DATA_DIR")
        self._old_secret_file = os.environ.get("API_OPS_SECRET_FILE")
        self._old_persona_file = os.environ.get("API_OPS_PUBLIC_PERSONA_FILE")

        os.environ["API_OPS_DATA_DIR"] = str(self.tmp_path / "data")
        secret_file = self.tmp_path / "api_ops.json"
        secret_file.write_text(json.dumps(_sample_secret_payload()), encoding="utf-8")
        os.environ["API_OPS_SECRET_FILE"] = str(secret_file)

    def tearDown(self) -> None:
        for key, old in (
            ("API_OPS_DATA_DIR", self._old_data_dir),
            ("API_OPS_SECRET_FILE", self._old_secret_file),
            ("API_OPS_PUBLIC_PERSONA_FILE", self._old_persona_file),
        ):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        self._tmp.cleanup()

    def test_classify_actor_roles_and_group_override(self) -> None:
        owners = {"wxid_owner_1"}

        owner_priv = classify_actor(
            FakeEvent(platform="wechat_desktop", sender_id="wxid_owner_1", is_admin=False),
            owner_wxids=owners,
        )
        self.assertEqual(owner_priv.role, "owner_private")
        self.assertTrue(owner_priv.is_privileged)

        webui = classify_actor(
            FakeEvent(platform="webchat", sender_id="admin", is_admin=True),
            owner_wxids=owners,
        )
        self.assertEqual(webui.role, "webui_admin")
        self.assertTrue(webui.is_privileged)

        friend = classify_actor(
            FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", is_admin=False),
            owner_wxids=owners,
        )
        self.assertEqual(friend.role, "public_user")
        self.assertFalse(friend.is_privileged)

        # Even if owner AND is_admin=True, any group marker forces group_chat!
        owner_in_group_id = classify_actor(
            FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                group_id="123456@chatroom",
                is_admin=True,
            ),
            owner_wxids=owners,
        )
        self.assertEqual(owner_in_group_id.role, "group_chat")
        self.assertFalse(owner_in_group_id.is_privileged)

        owner_in_group_umo = classify_actor(
            FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                group_id="",
                is_admin=True,
                unified_msg_origin="wechat_desktop:GroupMessage:room_99",
            ),
            owner_wxids=owners,
        )
        self.assertEqual(owner_in_group_umo.role, "group_chat")
        with self.assertRaisesRegex(PermissionError, "群聊"):
            require_privileged_private(
                FakeEvent(
                    platform="wechat_desktop",
                    sender_id="wxid_owner_1",
                    group_id="room@chatroom",
                    is_admin=True,
                ),
                owner_wxids=owners,
            )

    async def test_on_llm_request_physical_tool_and_persona_isolation(self) -> None:
        persona_file = self.tmp_path / "persona_public.json"
        persona_file.write_text(
            json.dumps({"persona_id": "微信助手", "system_prompt": "你是公开微信助手测试提示词。"}),
            encoding="utf-8",
        )
        os.environ["API_OPS_PUBLIC_PERSONA_FILE"] = str(persona_file)

        plugin = Main(
            context=FakeContext(),
            config={"owner_wxids": ["wxid_owner_1"], "watchdog_enabled": False},
        )
        await plugin.initialize()
        try:
            all_tools = sorted(DESKTOP_TOOLS | ADMIN_API_TOOLS | PUBLIC_API_TOOLS | {"api_ops_extra_priv"})

            # 1. Non-admin friend private chat: strips desktop + admin api_ops, sets 微信助手 prompt.
            req_friend = FakeProviderRequest(
                func_tool=FakeToolSet(list(all_tools)),
                system_prompt="微信管家原提示词",
            )
            await plugin.on_llm_request(
                FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", is_admin=False),
                req_friend,
            )
            self.assertEqual(req_friend.func_tool.names(), ["api_ops_public_status"])
            self.assertEqual(req_friend.system_prompt, "你是公开微信助手测试提示词。")

            # 2. Owner inside group chat: ALSO stripped & forced to 微信助手!
            req_group_owner = FakeProviderRequest(
                func_tool=FakeToolSet(list(all_tools)),
                system_prompt="微信管家原提示词",
            )
            await plugin.on_llm_request(
                FakeEvent(
                    platform="wechat_desktop",
                    sender_id="wxid_owner_1",
                    group_id="98765@chatroom",
                    is_admin=True,
                ),
                req_group_owner,
            )
            self.assertEqual(req_group_owner.func_tool.names(), ["api_ops_public_status"])
            self.assertEqual(req_group_owner.system_prompt, "你是公开微信助手测试提示词。")

            # 3. Fallback prompt when persona_public.json does not exist.
            os.environ["API_OPS_PUBLIC_PERSONA_FILE"] = str(self.tmp_path / "missing_persona.json")
            req_fallback = FakeProviderRequest(
                func_tool=FakeToolSet(list(all_tools)),
                system_prompt="微信管家原提示词",
            )
            await plugin.on_llm_request(
                FakeEvent(platform="wechat_desktop", sender_id="wxid_friend"),
                req_fallback,
            )
            self.assertEqual(req_fallback.system_prompt, DEFAULT_PUBLIC_SYSTEM_PROMPT)

            # 4. Owner private chat & WebUI admin keep all tools and 微信管家 prompt.
            req_owner = FakeProviderRequest(
                func_tool=FakeToolSet(list(all_tools)),
                system_prompt="微信管家原提示词",
            )
            await plugin.on_llm_request(
                FakeEvent(platform="wechat_desktop", sender_id="wxid_owner_1", is_admin=False),
                req_owner,
            )
            self.assertEqual(set(req_owner.func_tool.names()), set(all_tools))
            self.assertEqual(req_owner.system_prompt, "微信管家原提示词")

            req_webui = FakeProviderRequest(
                func_tool=FakeToolSet(list(all_tools)),
                system_prompt="微信管家原提示词",
            )
            await plugin.on_llm_request(
                FakeEvent(platform="webchat", sender_id="admin", is_admin=True),
                req_webui,
            )
            self.assertEqual(set(req_webui.func_tool.names()), set(all_tools))
            self.assertEqual(req_webui.system_prompt, "微信管家原提示词")
        finally:
            await plugin.terminate()

    async def test_public_persona_env_override_unset_default_and_invalid_fallbacks(self) -> None:
        real_persona_path = PLUGIN_DIR.parent / "persona_public.json"
        self.assertTrue(real_persona_path.is_file(), f"Missing real persona_public.json at {real_persona_path}")
        real_data = json.loads(real_persona_path.read_text(encoding="utf-8"))
        self.assertIsInstance(real_data, dict)
        self.assertIsInstance(real_data.get("system_prompt"), str)
        expected_real_prompt = real_data["system_prompt"].strip()
        self.assertTrue(expected_real_prompt)
        self.assertNotEqual(expected_real_prompt, DEFAULT_PUBLIC_SYSTEM_PROMPT)

        plugin = Main(
            context=FakeContext(),
            config={"owner_wxids": ["wxid_owner_1"], "watchdog_enabled": False},
        )
        await plugin.initialize()
        try:
            all_tools = sorted(DESKTOP_TOOLS | ADMIN_API_TOOLS | PUBLIC_API_TOOLS)

            # (a) Explicit override pointing to nonexistent, directory, invalid JSON,
            # non-dict JSON, missing/blank system_prompt, or non-string system_prompt
            # must fall back directly to DEFAULT_PUBLIC_SYSTEM_PROMPT without bypassing
            # to astrbot/persona_public.json.
            bad_cases: list[tuple[str, Path]] = [
                ("nonexistent", self.tmp_path / "does_not_exist.json"),
                ("directory", self.tmp_path),
            ]
            invalid_payloads: list[tuple[str, str]] = [
                ("invalid_json", "{not valid json"),
                ("non_dict_json", '["not-a-dict"]'),
                ("missing_prompt", json.dumps({"persona_id": "微信助手"})),
                ("empty_prompt", json.dumps({"system_prompt": ""})),
                ("blank_prompt", json.dumps({"system_prompt": "   \n\t  "})),
                ("int_prompt", json.dumps({"system_prompt": 123})),
                ("bool_prompt", json.dumps({"system_prompt": True})),
                ("list_prompt", json.dumps({"system_prompt": ["prompt"]})),
                ("null_prompt", json.dumps({"system_prompt": None})),
            ]
            for label, raw_text in invalid_payloads:
                bad_file = self.tmp_path / f"bad_{label}.json"
                bad_file.write_text(raw_text, encoding="utf-8")
                bad_cases.append((label, bad_file))

            for label, candidate_path in bad_cases:
                with self.subTest(case=label):
                    os.environ["API_OPS_PUBLIC_PERSONA_FILE"] = str(candidate_path)
                    self.assertEqual(plugin._get_public_system_prompt(), DEFAULT_PUBLIC_SYSTEM_PROMPT)
                    req = FakeProviderRequest(
                        func_tool=FakeToolSet(list(all_tools)),
                        system_prompt="微信管家原提示词",
                    )
                    await plugin.on_llm_request(
                        FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", is_admin=False),
                        req,
                    )
                    self.assertEqual(req.system_prompt, DEFAULT_PUBLIC_SYSTEM_PROMPT)
                    self.assertEqual(req.func_tool.names(), ["api_ops_public_status"])

            # (b) Valid explicit override loads and strips that custom file's system_prompt.
            custom_file = self.tmp_path / "custom_public.json"
            custom_file.write_text(
                json.dumps({"persona_id": "微信助手", "system_prompt": "  显式自定义公开提示词。  "}),
                encoding="utf-8",
            )
            os.environ["API_OPS_PUBLIC_PERSONA_FILE"] = str(custom_file)
            self.assertEqual(plugin._get_public_system_prompt(), "显式自定义公开提示词。")
            req_custom = FakeProviderRequest(
                func_tool=FakeToolSet(list(all_tools)),
                system_prompt="微信管家原提示词",
            )
            await plugin.on_llm_request(
                FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", is_admin=False),
                req_custom,
            )
            self.assertEqual(req_custom.system_prompt, "显式自定义公开提示词。")
            self.assertEqual(req_custom.func_tool.names(), ["api_ops_public_status"])

            # (c) Unset and whitespace-only API_OPS_PUBLIC_PERSONA_FILE load real astrbot/persona_public.json.
            for env_label, env_value in (("unset", None), ("whitespace", "   \t  ")):
                with self.subTest(env=env_label):
                    if env_value is None:
                        os.environ.pop("API_OPS_PUBLIC_PERSONA_FILE", None)
                    else:
                        os.environ["API_OPS_PUBLIC_PERSONA_FILE"] = env_value
                    self.assertEqual(plugin._get_public_system_prompt(), expected_real_prompt)
                    req_default = FakeProviderRequest(
                        func_tool=FakeToolSet(list(all_tools)),
                        system_prompt="微信管家原提示词",
                    )
                    await plugin.on_llm_request(
                        FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", is_admin=False),
                        req_default,
                    )
                    self.assertEqual(req_default.system_prompt, expected_real_prompt)
                    self.assertEqual(req_default.func_tool.names(), ["api_ops_public_status"])
        finally:
            await plugin.terminate()

    async def test_group_chat_rejects_privileged_tools_and_commands(self) -> None:
        plugin = Main(
            context=FakeContext(),
            config={"owner_wxids": ["wxid_owner_1"]},
        )
        await plugin.initialize()
        try:
            owner_group_event = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                group_id="group@chatroom",
                is_admin=True,
                message_str="/sub2 status",
            )
            with self.assertRaisesRegex(PermissionError, "群聊"):
                await plugin.api_ops_system_status(owner_group_event)
            with self.assertRaisesRegex(PermissionError, "群聊"):
                await plugin.api_ops_sub2_toggle_account(owner_group_event, "acc-1", False)

            outputs = [msg async for msg in plugin.sub2_command(owner_group_event)]
            self.assertEqual(len(outputs), 1)
            self.assertIn("群聊", outputs[0])
            self.assertIn("私聊", outputs[0])

            # /api status for public user or group returns only sanitized public status.
            plugin._public_cache = type(plugin._public_cache)(
                lambda: _async_val({"online": True, "models": ["gpt-4o", "internal-only"], "accounts": [{"id": 1}]}),
                allowlist=["gpt-4o"],
            )
            api_outputs = [
                msg
                async for msg in plugin.api_command(
                    FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", message_str="/api status")
                )
            ]
            parsed = json.loads(api_outputs[0])
            self.assertEqual(parsed, {"online": True, "models": ["gpt-4o"]})
        finally:
            await plugin.terminate()

    def test_redactor_patterns_and_linear_time_no_redos(self) -> None:
        raw = (
            "x-api-key: my-super-secret-sub2-key\n"
            "Authorization: Bearer tok-very-secret-999\n"
            "New-Api-User: 1001\n"
            "key=sk-proj-abcdef1234567890\n"
            '{"api_key": "json-key-123", "password": "pw-secret", "token": "t-98765"}\n'
            "literal=customLiteralSecretValue"
        )
        redacted = redact_secrets(raw, extra_secrets=["customLiteralSecretValue"])
        for leaked in (
            "my-super-secret-sub2-key",
            "tok-very-secret-999",
            "1001",
            "sk-proj-abcdef1234567890",
            "json-key-123",
            "pw-secret",
            "t-98765",
            "customLiteralSecretValue",
        ):
            self.assertNotIn(leaked, redacted)
        self.assertIn(REDACTED, redacted)

        obj = redact_obj(
            {
                "headers": {"x-api-key": "abc", "New-Api-User": "7"},
                "nested": [{"admin_token": "tok123", "ok": True}],
                "msg": "Bearer secretToken1234",
            }
        )
        self.assertEqual(obj["headers"]["x-api-key"], REDACTED)
        self.assertEqual(obj["headers"]["New-Api-User"], REDACTED)
        self.assertEqual(obj["nested"][0]["admin_token"], REDACTED)
        self.assertTrue(obj["nested"][0]["ok"])
        self.assertNotIn("secretToken1234", obj["msg"])

        # Adversarial long input must run in linear O(n) time (< 0.25s for 200KB+).
        adversarial = ("token" + " " * 100) * 1000 + "Bearer " + ("a" * 100_000)
        start = time.perf_counter()
        out = redact_secrets(adversarial)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.25)
        self.assertIn(REDACTED, out)

    async def test_redactor_masks_key_quoted_headers_and_long_sk_linear_time(self) -> None:
        # New API /api/token/ "key" field in both redact_obj and redact_secrets + list_tokens tool.
        token_payload = {"items": [{"id": 1, "name": "tok", "key": "7a8b9c0d1e2f3a4b5c6d", "token_key": "tk_123", "secret_key": "sk_raw_abc"}]}
        obj = redact_obj(token_payload)
        self.assertEqual(obj["items"][0]["key"], REDACTED)
        self.assertEqual(obj["items"][0]["token_key"], REDACTED)
        self.assertEqual(obj["items"][0]["secret_key"], REDACTED)

        raw_json = json.dumps(token_payload)
        redacted_json = redact_secrets(raw_json)
        self.assertNotIn("7a8b9c0d1e2f3a4b5c6d", redacted_json)
        self.assertNotIn("tk_123", redacted_json)
        self.assertNotIn("sk_raw_abc", redacted_json)

        # Unquoted key + quoted value, quoted Bearer, standalone quoted Bearer, and >259-char sk-.
        long_sk = "sk-" + ("Z" * 300)
        samples = [
            'x-api-key: "raw_secret_value_999"',
            "x-api-key='raw_secret_value_888'",
            'Authorization: Bearer "raw_bearer_token_999"',
            'Authorization: "Bearer raw_bearer_token_777"',
            'Bearer "raw_bearer_token_666"',
            f"token is {long_sk}",
        ]
        for sample in samples:
            masked = redact_secrets(sample)
            self.assertNotIn("raw_secret_value", masked, sample)
            self.assertNotIn("raw_bearer_token", masked, sample)
            self.assertNotIn("ZZZZZZZZ", masked, sample)
            self.assertIn(REDACTED, masked, sample)

        # Ensure non-secret hyphenated header like idempotency_key is not broken by bare key.
        idem = redact_secrets('{"idempotency_key": "idem-123456"}')
        self.assertIn("idem-123456", idem)

        # End-to-end tool output redaction on api_ops_newapi_list_tokens.
        plugin = Main(context=FakeContext(), config={"owner_wxids": ["wxid_owner_1"]})
        await plugin.initialize()
        try:
            async def fake_list_tokens(page: int = 0, page_size: int = 50):
                return {"items": [{"id": 1, "name": "tok", "key": "7a8b9c0d1e2f3a4b5c6d"}]}

            plugin._newapi.list_tokens = fake_list_tokens  # type: ignore[method-assign]
            res = await plugin.api_ops_newapi_list_tokens(
                FakeEvent(platform="wechat_desktop", sender_id="wxid_owner_1")
            )
            self.assertNotIn("7a8b9c0d1e2f3a4b5c6d", res)
            self.assertEqual(json.loads(res)["items"][0]["key"], REDACTED)
        finally:
            await plugin.terminate()

        # Pathological 100KB+ unclosed quotes and long sk- must remain strictly O(n).
        for patho in (
            'x-api-key: "' + ("a" * 130_000),
            'Authorization: Bearer "' + ("b" * 130_000),
            'x-api-key: "' + ("\\" * 130_001),
            'Authorization: Bearer "' + ("\\\"" * 65_000),
            ("x-api-key " * 15_000) + 'x-api-key: "' + ("\\" * 5_000),
            "sk-" + ("Z" * 130_000),
        ):
            t0 = time.perf_counter()
            masked_p = redact_secrets(patho)
            dt = time.perf_counter() - t0
            self.assertLess(dt, 0.25)
            self.assertTrue(len(masked_p) > 0)

    def test_redactor_unclosed_quotes_over_4096_and_preserves_non_secrets(self) -> None:
        # Unclosed double/single quotes from HTTP truncation or malformed logs.
        s1 = redact_secrets('{"error":"bad","x-api-key":"raw_truncated_secret_999')
        self.assertNotIn("raw_truncated_secret_999", s1)
        self.assertIn(REDACTED, s1)

        s2 = redact_secrets("x-api-key: 'raw_unclosed_single_999")
        self.assertNotIn("raw_unclosed_single_999", s2)
        self.assertIn(REDACTED, s2)

        s3 = redact_secrets('Authorization: Bearer "raw_truncated_bearer_999')
        self.assertNotIn("raw_truncated_bearer_999", s3)
        self.assertIn("Authorization: Bearer ", s3)
        self.assertIn(REDACTED, s3)

        # Authorization: Bearer "" must NOT backtrack to redact "Bearer" itself.
        s3_empty = redact_secrets('Authorization: Bearer ""')
        self.assertEqual(s3_empty, 'Authorization: Bearer ""')

        # >4096-char JSON secret and >4096-char Authorization Bearer sk-... must leave zero tail chars.
        long_json = redact_secrets('{"api_key": "' + ("S" * 5000) + '"}')
        self.assertNotIn("SSSS", long_json)
        self.assertEqual(long_json, f'{{"api_key": "{REDACTED}"}}')

        long_bearer = redact_secrets("Authorization: Bearer sk-" + ("A" * 5000))
        self.assertNotIn("AAAA", long_bearer)
        self.assertEqual(long_bearer, f"Authorization: Bearer {REDACTED}")

        # Non-secret fields remain intact.
        non_secrets = (
            '{"idempotency_key": "idem-keep-me-1234", '
            '"Idempotency-Key": "idem-header-5678", '
            '"prompt_tokens": 120, '
            '"completion_tokens": 45, '
            '"total_tokens": 165, '
            '"public_key": "pk_not_secret"}'
        )
        preserved = redact_secrets(non_secrets)
        self.assertEqual(preserved, non_secrets)

    def test_strip_privileged_tools_supports_dict_and_property_toolsets(self) -> None:
        class DictToolSet:
            def __init__(self, names: list[str]) -> None:
                self.tools = {n: FakeFunctionTool(name=n) for n in names}

            def remove_tool(self, name: str) -> None:
                self.tools.pop(name, None)

        class PropNamesToolSet:
            def __init__(self, names: list[str]) -> None:
                self._names = list(names)

            @property
            def names(self) -> list[str]:
                return list(self._names)

            def remove_tool(self, name: str) -> None:
                self._names = [n for n in self._names if n != name]

        public_actor = classify_actor(
            FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", is_admin=False),
            owner_wxids={"wxid_owner_1"},
        )
        initial = ["wechat_agent", "api_ops_system_status", "api_ops_new_tool", "api_ops_public_status", "weather"]

        dict_ts = DictToolSet(initial)
        removed_dict = strip_privileged_tools(dict_ts, public_actor)
        self.assertEqual(set(removed_dict), {"wechat_agent", "api_ops_system_status", "api_ops_new_tool"})
        self.assertEqual(set(dict_ts.tools.keys()), {"api_ops_public_status", "weather"})

        prop_ts = PropNamesToolSet(initial)
        removed_prop = strip_privileged_tools(prop_ts, public_actor)
        self.assertEqual(set(removed_prop), {"wechat_agent", "api_ops_system_status", "api_ops_new_tool"})
        self.assertEqual(prop_ts.names, ["api_ops_public_status", "weather"])

    async def test_command_message_str_fallback_quotes_and_fetch_public_status_health_flags(self) -> None:
        plugin = Main(context=FakeContext(), config={"owner_wxids": ["wxid_owner_1"]})
        await plugin.initialize()
        try:
            # 1. /sub2 enable without positional args uses event.message_str.
            ev_sub2_enable = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str="/sub2   enable   acc_msg",
            )
            out_sub2 = [m async for m in plugin.sub2_command(ev_sub2_enable)]
            parsed_sub2 = json.loads(out_sub2[0])
            self.assertEqual(parsed_sub2["status"], "pending_confirmation")
            self.assertEqual(parsed_sub2["action"], "sub2_toggle_account")
            self.assertEqual(parsed_sub2["target_id"], "acc_msg")

            # 2. /newapi enable with quoted target via message_str fallback.
            ev_newapi_enable = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str='/newapi   enable   "chan_99"',
            )
            out_newapi = [m async for m in plugin.newapi_command(ev_newapi_enable)]
            parsed_newapi = json.loads(out_newapi[0])
            self.assertEqual(parsed_newapi["status"], "pending_confirmation")
            self.assertEqual(parsed_newapi["action"], "newapi_toggle_channel")
            self.assertEqual(parsed_newapi["target_id"], "chan_99")

            # 3. /api bogus_subcmd returns error rather than falling through to status.
            ev_api_bogus = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str="/api bogus_subcmd",
            )
            out_bogus = [m async for m in plugin.api_command(ev_api_bogus)]
            self.assertEqual(out_bogus[0], "当前仅支持 /api status。")

            # 4. /sub2 redeem with quoted code containing spaces parses intact.
            ev_redeem = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str='/sub2 redeem "CODE 1" acc_1',
            )
            out_redeem = [m async for m in plugin.sub2_command(ev_redeem)]
            parsed_redeem = json.loads(out_redeem[0])
            self.assertEqual(parsed_redeem["action"], "sub2_redeem_code")
            self.assertEqual(parsed_redeem["target_id"], "acc_1")

            # 4b. Unmatched quote falls back safely to raw.split() without raising ValueError.
            ev_unclosed = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str='/sub2 enable "acc_unclosed',
            )
            out_unclosed = [m async for m in plugin.sub2_command(ev_unclosed)]
            parsed_unclosed = json.loads(out_unclosed[0])
            self.assertEqual(parsed_unclosed["action"], "sub2_toggle_account")
            self.assertEqual(parsed_unclosed["target_id"], '"acc_unclosed')

            # 5. _fetch_public_status treats {"ok": False} / {"success": False} as offline.
            async def sub2_bad_health():
                return {"ok": False, "message": "unhealthy"}

            async def sub2_models():
                return ["gpt-4o"]

            async def newapi_bad_health():
                return {"success": False, "message": "down"}

            async def newapi_models():
                return ["o3-mini"]

            plugin._sub2.health_check = sub2_bad_health  # type: ignore[method-assign]
            plugin._sub2.list_models = sub2_models  # type: ignore[method-assign]
            plugin._newapi.health_check = newapi_bad_health  # type: ignore[method-assign]
            plugin._newapi.list_models = newapi_models  # type: ignore[method-assign]
            status_both_down = await plugin._fetch_public_status()
            self.assertEqual(status_both_down, {"online": False, "models": []})

            # /api with empty subcmd defaults to status cleanly.
            ev_api_empty = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_friend",
                message_str="/api",
            )
            out_empty = [m async for m in plugin.api_command(ev_api_empty)]
            self.assertEqual(json.loads(out_empty[0]), {"online": False, "models": []})
        finally:
            await plugin.terminate()

    def test_secret_loader_fail_closed_and_repr_masked(self) -> None:
        with self.assertRaises(SecretConfigError):
            load_api_ops_secrets(self.tmp_path / "does_not_exist.json")

        bad_json = self.tmp_path / "bad.json"
        bad_json.write_text("{not valid json", encoding="utf-8")
        with self.assertRaises(SecretConfigError):
            load_api_ops_secrets(bad_json)

        http_url_file = self.tmp_path / "http.json"
        http_url_file.write_text(
            json.dumps(_sample_secret_payload(base_url="http://insecure.example.com")),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(SecretConfigError, "https://"):
            load_api_ops_secrets(http_url_file)

        missing_field = self.tmp_path / "missing.json"
        payload = _sample_secret_payload()
        del payload["sub2api"]["read_key"]
        missing_field.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(SecretConfigError):
            load_api_ops_secrets(missing_field)

        loaded = load_api_ops_secrets()
        rendered = repr(loaded)
        self.assertNotIn("sk-sub2-read-secret-123456", rendered)
        self.assertNotIn("sk-sub2-write-secret-654321", rendered)
        self.assertNotIn("sk-newapi-admin-token-998877", rendered)
        self.assertNotIn("42", rendered)
        self.assertIn(REDACTED, rendered)

    def test_no_tier3_forbidden_tools_no_bridge_import_no_httpx(self) -> None:
        registered_tools = {
            name: getattr(Main, name)
            for name in dir(Main)
            if hasattr(getattr(Main, name), "_astrbot_llm_tool")
        }
        registered_tool_names = {
            getattr(fn, "_astrbot_llm_tool") for fn in registered_tools.values()
        }
        self.assertEqual(registered_tool_names, PUBLIC_API_TOOLS | ADMIN_API_TOOLS)

        # Ensure zero Tier 3 tools/methods exist anywhere in api_ops_plugin source.
        forbidden_tokens = ("accounts_export", "export_accounts", "batch_delete", "batch_clear", "raw_api", "raw_request")
        for py_file in PLUGIN_DIR.rglob("*.py"):
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    else:
                        names = [node.module or ""]
                    for mod in names:
                        self.assertNotIn("bridge_plugin", mod, f"{py_file} imports bridge_plugin")
                        self.assertNotIn("httpx", mod, f"{py_file} imports httpx")
            if py_file.parent == PLUGIN_DIR:
                for fn_name in forbidden_tokens:
                    self.assertNotIn(f"def {fn_name}", source)
        self.assertTrue({"accounts_export", "batch_delete", "raw_api"}.issubset(FORBIDDEN_TIER3_ACTIONS))

    def test_redact_secrets_masks_naked_jwt(self) -> None:
        jwt_tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
        raw = f"upstream rejected credentials: {jwt_tok} (retry later)"
        masked = redact_secrets(raw)
        self.assertNotIn(jwt_tok, masked)
        self.assertNotIn("eyJhbGci", masked)
        self.assertIn(REDACTED, masked)

        nested = redact_obj({"detail": f"error {jwt_tok}", "items": [jwt_tok]})
        self.assertNotIn(jwt_tok, json.dumps(nested))


async def _async_val(val):
    return val


if __name__ == "__main__":
    unittest.main()
