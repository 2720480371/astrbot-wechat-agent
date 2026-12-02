"""Opaque-box E2E tests for Features F7 & F8 (`api_ops_plugin` clients, secrets, redaction, public cache, and watchdog)."""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web

from tests_e2e.harness import (
    ConfigSandbox,
    FakeAiohttpClientSession,
    LocalAiohttpTestServer,
    RecordedHttpRequest,
    StubContext,
    StubMessageType,
    astrbot_runtime_stub,
    make_event,
    mock_aiohttp_session,
)


async def _collect_command_texts(agen) -> list[str]:
    outputs: list[str] = []
    async for res in agen:
        outputs.append(res.get_plain_text())
    return outputs


def _default_api_routes(req: RecordedHttpRequest) -> dict[str, object]:
    url = req.url
    if req.method == "GET" and url.endswith("/health"):
        return {"status": 200, "json": {"status": "ok", "ok": True}}
    if req.method == "GET" and url.endswith("/api/v1/admin/groups/all"):
        return {
            "status": 200,
            "json": {"data": ["gpt-4o", "claude-3-7-sonnet", "internal-admin-model"]},
        }
    if req.method == "GET" and "/api/v1/admin/accounts" in url:
        return {"status": 200, "json": {"items": [{"id": "acc-1", "enabled": True}]}}
    if req.method == "PUT" and "/api/v1/admin/accounts/" in url:
        return {"status": 200, "json": {"ok": True, "updated": req.json_body}}
    if req.method == "POST" and url.endswith("/api/v1/admin/redeem-codes/create-and-redeem"):
        return {"status": 200, "json": {"ok": True, "redeemed": req.json_body}}
    if req.method == "GET" and url.endswith("/api/status"):
        return {"status": 200, "json": {"success": True}}
    if req.method == "GET" and url.endswith("/api/models"):
        return {"status": 200, "json": {"data": ["gpt-4o", "internal-admin-model"]}}
    if req.method == "GET" and "/api/channel/" in url:
        return {"status": 200, "json": {"success": True, "items": [{"id": 1}]}}
    if req.method == "GET" and "/api/token/" in url:
        return {"status": 200, "json": {"success": True, "items": [{"id": 1}]}}
    return {"status": 404, "json": {"error": f"unhandled {req.method} {url}"}}


class _FailingSendContext(StubContext):
    """StubContext subclass simulating transient send_message errors and False returns."""

    def __init__(self, outcomes: list[object]) -> None:
        super().__init__()
        self._outcomes = list(outcomes)

    async def send_message(self, session, message_chain) -> bool:
        outcome = self._outcomes.pop(0) if self._outcomes else True
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is False:
            return False
        return await super().send_message(session, message_chain)


class _ApiOpsClientsWatchdogE2EBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.sandbox = ConfigSandbox()
        self.addCleanup(self.sandbox.cleanup)
        self.sandbox.write_api_ops_secrets()


# ---------------------------------------------------------------------------
# Feature F7 — Clients, Secrets & Redaction (6 Tier 1 + 6 Tier 2)
# ---------------------------------------------------------------------------


class TestApiOpsF7ClientsSecretsRedactionTier1(_ApiOpsClientsWatchdogE2EBase):
    """Tier 1 happy-path tests for clients, User-Agent, auth headers, redactor, and circuit breaker (F7)."""

    async def test_f7_t1_01_secrets_loaded_from_env_and_user_agent_sent(self) -> None:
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
                        await plugin.api_ops_system_status(owner_ev)
                        await _collect_command_texts(plugin.sub2_command(owner_ev, "accounts"))
                        await _collect_command_texts(plugin.newapi_command(owner_ev, "channels"))

                        self.assertGreaterEqual(len(recorded), 4)
                        for req in recorded:
                            self.assertTrue(
                                req.url.startswith("https://sub2api.example.invalid/")
                                or req.url.startswith("https://newapi.example.invalid/")
                            )
                            self.assertEqual(
                                req.headers["User-Agent"], "AstrBot-WeChat-ApiOps/1.0"
                            )
                            self.assertEqual(req.headers["Accept"], "application/json")
                    finally:
                        await plugin.terminate()

    async def test_f7_t1_02_sub2_dual_key_read_write_separation_and_idempotency_key(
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
                        await _collect_command_texts(plugin.sub2_command(owner_ev, "accounts"))
                        await _collect_command_texts(plugin.sub2_command(owner_ev, "models"))

                        c_enable = json.loads(
                            (
                                await _collect_command_texts(
                                    plugin.sub2_command(owner_ev, "enable", "acc-1")
                                )
                            )[0]
                        )["confirmation_code"]
                        await _collect_command_texts(plugin.confirm_command(owner_ev, c_enable))

                        c_redeem = json.loads(
                            await plugin.api_ops_sub2_redeem_code(owner_ev, "C1", "acc-1")
                        )["confirmation_code"]
                        await _collect_command_texts(plugin.confirm_command(owner_ev, c_redeem))

                        self.assertEqual(len(recorded), 4)
                        self.assertEqual(recorded[0].method, "GET")
                        self.assertEqual(recorded[0].headers["x-api-key"], "sub2-scoped-read-key")
                        self.assertNotIn("Idempotency-Key", recorded[0].headers)

                        self.assertEqual(recorded[1].method, "GET")
                        self.assertEqual(recorded[1].headers["x-api-key"], "sub2-scoped-read-key")
                        self.assertNotIn("Idempotency-Key", recorded[1].headers)

                        self.assertEqual(recorded[2].method, "PUT")
                        self.assertEqual(recorded[2].headers["x-api-key"], "sub2-primary-write-key")

                        self.assertEqual(recorded[3].method, "POST")
                        self.assertEqual(recorded[3].headers["x-api-key"], "sub2-primary-write-key")
                        self.assertTrue(recorded[3].headers.get("Idempotency-Key"))
                    finally:
                        await plugin.terminate()

    async def test_f7_t1_03_newapi_client_over_real_local_aiohttp_test_server(self) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.clients import NewApiClient

            def _handler(request: web.Request, rec: RecordedHttpRequest) -> web.StreamResponse:
                del rec
                if request.path == "/api/status":
                    return web.json_response({"success": True})
                if request.path == "/api/channel/":
                    if request.method == "GET":
                        return web.json_response({"success": True, "items": [{"id": 3}]})
                    return web.json_response({"success": True, "updated": True})
                if request.path == "/api/channel/3/status":
                    return web.json_response({"success": True, "updated": True})
                return web.json_response({"error": "not found"}, status=404)

            async with LocalAiohttpTestServer(_handler) as server:
                client = NewApiClient(
                    base_url=server.url,
                    admin_token="sk-loopback-admin-999",
                    user_id="42",
                    allow_insecure_http_for_tests=True,
                )
                try:
                    health = await client.health_check()
                    channels = await client.list_channels()
                    cleared = await client.clear_channel_error("3")
                    updated = await client.set_channel_enabled("3", False)

                    self.assertTrue(health["success"])
                    self.assertEqual(channels["items"][0]["id"], 3)
                    self.assertTrue(cleared["updated"])
                    self.assertTrue(updated["updated"])

                    self.assertEqual(len(server.requests), 4)
                    for rec in server.requests:
                        self.assertEqual(
                            rec.headers["Authorization"], "Bearer sk-loopback-admin-999"
                        )
                        self.assertEqual(rec.headers["New-Api-User"], "42")
                        self.assertEqual(
                            rec.headers["User-Agent"], "AstrBot-WeChat-ApiOps/1.0"
                        )
                    self.assertEqual(server.requests[2].method, "POST")
                    self.assertTrue(
                        server.requests[2].url.endswith("/api/channel/3/status")
                    )
                    self.assertEqual(server.requests[2].json_body, {"status": 1})
                    self.assertEqual(server.requests[3].method, "POST")
                    self.assertTrue(server.requests[3].url.endswith("/api/channel/3/status"))
                    self.assertEqual(
                        server.requests[3].json_body, {"status": 2}
                    )
                finally:
                    await client.close()

    async def test_f7_t1_04_redactor_masks_secrets_in_responses_and_audit_while_keeping_benign_fields(
        self,
    ) -> None:
        def _routes(req: RecordedHttpRequest) -> dict[str, object]:
            if req.method == "GET" and "/api/token/" in req.url:
                return {
                    "status": 200,
                    "json": {
                        "items": [
                            {
                                "id": 1,
                                "name": "tok",
                                "key": "raw-newapi-key-val",
                                "token_key": "tk_raw",
                                "prompt_tokens": 120,
                                "idempotency_key": "idem-keep-1",
                            }
                        ]
                    },
                }
            if req.method == "GET" and "/api/v1/admin/accounts" in req.url:
                return {
                    "status": 200,
                    "json": {
                        "items": [
                            {
                                "id": "a1",
                                "api_key": "sk-proj-secret-123456",
                                "note": "Bearer tok-secret-777 sub2-scoped-read-key",
                                "public_key": "pk_keep_1",
                            }
                        ]
                    },
                }
            if req.method == "POST" and req.url.endswith("/api/token/"):
                return {
                    "status": 200,
                    "json": {
                        "id": 99,
                        "key": "sk-created-token-secret-888",
                        "public_key": "pk_keep_2",
                    },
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
                        tok_raw = await plugin.api_ops_newapi_list_tokens(owner_ev)
                        tok_data = json.loads(tok_raw)
                        tok_item = tok_data["items"][0]
                        self.assertEqual(tok_item["key"], "[REDACTED]")
                        self.assertEqual(tok_item["token_key"], "[REDACTED]")
                        self.assertEqual(tok_item["prompt_tokens"], 120)
                        self.assertEqual(tok_item["idempotency_key"], "idem-keep-1")
                        self.assertNotIn("raw-newapi-key-val", tok_raw)
                        self.assertNotIn("tk_raw", tok_raw)

                        acc_raw = (
                            await _collect_command_texts(plugin.sub2_command(owner_ev, "accounts"))
                        )[0]
                        acc_item = json.loads(acc_raw)["items"][0]
                        self.assertEqual(acc_item["api_key"], "[REDACTED]")
                        self.assertEqual(acc_item["public_key"], "pk_keep_1")
                        self.assertNotIn("sk-proj-secret-123456", acc_raw)
                        self.assertNotIn("tok-secret-777", acc_raw)
                        self.assertNotIn("sub2-scoped-read-key", acc_raw)

                        code = json.loads(
                            await plugin.api_ops_newapi_create_token(owner_ev, "pub-tok")
                        )["confirmation_code"]
                        created_raw = (
                            await _collect_command_texts(plugin.confirm_command(owner_ev, code))
                        )[0]
                        self.assertNotIn("sk-created-token-secret-888", created_raw)
                        audits = self.sandbox.read_audit_jsonl()
                        self.assertEqual(audits[0]["result"]["key"], "[REDACTED]")
                        self.assertEqual(audits[0]["result"]["public_key"], "pk_keep_2")
                    finally:
                        await plugin.terminate()

    async def test_f7_t1_05_circuit_breaker_closed_open_half_open_recovery(self) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.clients import (
                ApiOpsClientError,
                CircuitBreaker,
                CircuitOpenError,
                Sub2ApiClient,
            )

            now = [100.0]
            mode = ["fail"]

            def _handler(req: RecordedHttpRequest) -> dict[str, object]:
                del req
                if mode[0] == "fail":
                    return {"status": 503, "text": "service unavailable"}
                return {"status": 200, "json": {"ok": True}}

            session = FakeAiohttpClientSession(_handler)
            breaker = CircuitBreaker(
                failure_threshold=3,
                recovery_timeout=30.0,
                clock=lambda: now[0],
            )
            client = Sub2ApiClient(
                base_url="https://sub2.example.invalid",
                read_key="rk-1",
                circuit_breaker=breaker,
                session=session,
            )
            for _ in range(3):
                with self.assertRaises(ApiOpsClientError):
                    await client.health_check()

            self.assertEqual(breaker.state, "open")
            self.assertEqual(len(session.requests), 3)

            with self.assertRaises(CircuitOpenError):
                await client.health_check()
            self.assertEqual(len(session.requests), 3)

            now[0] += 30.0
            self.assertEqual(breaker.state, "half_open")
            mode[0] = "ok"
            res = await client.health_check()
            self.assertEqual(res, {"ok": True})
            self.assertEqual(breaker.state, "closed")
            self.assertEqual(len(session.requests), 4)

    async def test_f7_t1_06_error_body_redacted_before_400_char_snippet_truncation(self) -> None:
        long_secret = "Z" * 450
        err_body = (
            '{"err":"fail","x-api-key":"'
            + long_secret
            + '", "msg": "Bearer secretToken999"}'
        )

        def _routes(req: RecordedHttpRequest) -> dict[str, object]:
            if req.method == "GET" and "/api/channel/" in req.url:
                return {"status": 500, "text": err_body}
            return _default_api_routes(req)

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod
                    from api_ops_plugin.clients import ApiOpsClientError

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        owner_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_owner",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        with self.assertRaises(ApiOpsClientError) as err_ctx:
                            await plugin.api_ops_newapi_list_channels(owner_ev)
                        err_msg = str(err_ctx.exception)
                        self.assertIn("HTTP 500", err_msg)
                        self.assertIn("[REDACTED]", err_msg)
                        self.assertNotIn("ZZZZ", err_msg)
                        self.assertNotIn("secretToken999", err_msg)

                        cmd_msg = (
                            await _collect_command_texts(
                                plugin.newapi_command(owner_ev, "channels")
                            )
                        )[0]
                        self.assertIn("HTTP 500", cmd_msg)
                        self.assertIn("[REDACTED]", cmd_msg)
                        self.assertNotIn("ZZZZ", cmd_msg)
                        self.assertNotIn("secretToken999", cmd_msg)
                    finally:
                        await plugin.terminate()


class TestApiOpsF7ClientsSecretsRedactionTier2(_ApiOpsClientsWatchdogE2EBase):
    """Tier 2 boundary, fail-closed, timeout, cancellation, and ReDoS tests (F7)."""

    async def test_f7_t2_01_secret_fail_closed_cases_and_repr_masking(self) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin import main as main_mod
            from api_ops_plugin.security import SecretConfigError, load_api_ops_secrets

            missing_file = self.sandbox.root / "missing_secrets.json"
            with self.assertRaises(SecretConfigError):
                load_api_ops_secrets(missing_file)

            bad_json = self.sandbox.root / "bad.json"
            bad_json.write_text("{invalid", encoding="utf-8")
            with self.assertRaises(SecretConfigError):
                load_api_ops_secrets(bad_json)

            http_file = self.sandbox.root / "http_secrets.json"
            http_file.write_text(
                json.dumps(
                    {
                        "sub2api": {"base_url": "http://sub2.invalid", "read_key": "rk"},
                        "newapi": {
                            "base_url": "https://new.invalid",
                            "admin_token": "tok",
                            "user_id": "1",
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(SecretConfigError):
                load_api_ops_secrets(http_file)

            missing_rk = self.sandbox.root / "missing_rk.json"
            missing_rk.write_text(
                json.dumps(
                    {
                        "sub2api": {"base_url": "https://sub2.invalid"},
                        "newapi": {
                            "base_url": "https://new.invalid",
                            "admin_token": "tok",
                            "user_id": "1",
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(SecretConfigError):
                load_api_ops_secrets(missing_rk)

            missing_uid = self.sandbox.root / "missing_uid.json"
            missing_uid.write_text(
                json.dumps(
                    {
                        "sub2api": {"base_url": "https://sub2.invalid", "read_key": "rk"},
                        "newapi": {
                            "base_url": "https://new.invalid",
                            "admin_token": "tok",
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(SecretConfigError):
                load_api_ops_secrets(missing_uid)

            loaded = load_api_ops_secrets(self.sandbox.api_ops_file)
            rep = repr(loaded)
            self.assertIn("[REDACTED]", rep)
            self.assertNotIn("sub2-scoped-read-key", rep)
            self.assertNotIn("sub2-primary-write-key", rep)
            self.assertNotIn("newapi-admin-token-placeholder", rep)
            self.assertNotIn("user_id='1'", rep)

            with self.sandbox.apply_env(API_OPS_SECRET_FILE=str(missing_file)):
                plugin = main_mod.Main(StubContext(), {"owner_wxids": ["wxid_owner"]})
                await plugin.initialize()
                try:
                    owner_ev = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_owner",
                        message_type=StubMessageType.FRIEND_MESSAGE,
                    )
                    sub2_msg = (
                        await _collect_command_texts(plugin.sub2_command(owner_ev, "status"))
                    )[0]
                    self.assertTrue(sub2_msg)
                    with self.assertRaises(RuntimeError):
                        await plugin.api_ops_system_status(owner_ev)
                finally:
                    await plugin.terminate()

    async def test_f7_t2_02_insecure_http_and_unsafe_path_segments_rejected_before_io(
        self,
    ) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.clients import NewApiClient, Sub2ApiClient

            with self.assertRaises(ValueError) as e1:
                Sub2ApiClient(base_url="http://api.example.com", read_key="k1")
            self.assertIn("https://", str(e1.exception))

            with self.assertRaises(ValueError) as e2:
                NewApiClient(
                    base_url="http://api.example.com", admin_token="t1", user_id="1"
                )
            self.assertIn("https://", str(e2.exception))

            session = FakeAiohttpClientSession(_default_api_routes)
            sub2 = Sub2ApiClient(
                base_url="https://sub2.example.invalid",
                read_key="rk",
                write_key="wk",
                session=session,
            )
            newapi = NewApiClient(
                base_url="https://newapi.example.invalid",
                admin_token="tok",
                user_id="1",
                session=session,
            )
            with self.assertRaises(ValueError) as e3:
                await sub2.set_account_enabled("../etc", True)
            self.assertIn("格式无效", str(e3.exception))
            with self.assertRaises(ValueError) as e4:
                await newapi.test_channel("1/../../admin")
            self.assertIn("格式无效", str(e4.exception))
            with self.assertRaises(ValueError) as e5:
                await newapi.set_token_enabled("", True)
            self.assertIn("格式无效", str(e5.exception))
            self.assertEqual(session.requests, [])

    async def test_f7_t2_03_sub2_empty_write_key_never_falls_back_to_read_key(self) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.clients import ClientAuthError, NewApiClient, Sub2ApiClient

            session = FakeAiohttpClientSession(_default_api_routes)
            sub2 = Sub2ApiClient(
                base_url="https://sub2.example.invalid",
                read_key="read-only-key",
                write_key="",
                session=session,
            )
            health = await sub2.health_check()
            self.assertEqual(health, {"status": "ok", "ok": True})
            self.assertEqual(len(session.requests), 1)
            self.assertEqual(session.requests[0].headers["x-api-key"], "read-only-key")

            for coro in (
                sub2.set_account_enabled("acc-1", False),
                sub2.update_account("acc-1", weight=1),
                sub2.redeem_code("C1", idempotency_key="i1"),
            ):
                with self.assertRaises(ClientAuthError):
                    await coro
            self.assertEqual(len(session.requests), 1)

            with self.assertRaises(ClientAuthError):
                NewApiClient(
                    base_url="https://newapi.example.invalid",
                    admin_token="",
                    user_id="1",
                )
            with self.assertRaises(ClientAuthError):
                NewApiClient(
                    base_url="https://newapi.example.invalid",
                    admin_token="tok",
                    user_id="",
                )

    async def test_f7_t2_04_timeouts_never_auto_retry_and_respect_read_vs_health_timeouts(
        self,
    ) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.clients import (
                DEFAULT_HEALTH_TIMEOUT,
                DEFAULT_READ_TIMEOUT,
                ApiOpsClientError,
                NewApiClient,
                Sub2ApiClient,
            )

            self.assertEqual(DEFAULT_READ_TIMEOUT, 10.0)
            self.assertEqual(DEFAULT_HEALTH_TIMEOUT, 20.0)

            sub2_sess = FakeAiohttpClientSession([{"sleep": 0.5}])
            sub2 = Sub2ApiClient(
                base_url="https://sub2.example.invalid",
                read_key="rk",
                write_key="wk",
                read_timeout=0.05,
                health_timeout=0.1,
                session=sub2_sess,
            )
            with self.assertRaises(ApiOpsClientError) as e1:
                await sub2.set_account_enabled("acc-1", False)
            self.assertIn("超时", str(e1.exception))
            self.assertIn("未自动重试", str(e1.exception))
            self.assertEqual(len(sub2_sess.requests), 1)
            self.assertAlmostEqual(sub2_sess.requests[0].timeout.total, 0.05)

            new_sess = FakeAiohttpClientSession([{"sleep": 0.5}])
            newapi = NewApiClient(
                base_url="https://newapi.example.invalid",
                admin_token="tok",
                user_id="1",
                read_timeout=0.05,
                health_timeout=0.1,
                session=new_sess,
            )
            with self.assertRaises(ApiOpsClientError) as e2:
                await newapi.set_channel_enabled("1", False)
            self.assertIn("超时", str(e2.exception))
            self.assertIn("未自动重试", str(e2.exception))
            self.assertEqual(len(new_sess.requests), 1)
            self.assertAlmostEqual(new_sess.requests[0].timeout.total, 0.05)

            ok_sess = FakeAiohttpClientSession(_default_api_routes)
            sub2_ok = Sub2ApiClient(
                base_url="https://sub2.example.invalid",
                read_key="rk",
                write_key="wk",
                read_timeout=0.05,
                health_timeout=0.1,
                session=ok_sess,
            )
            new_ok = NewApiClient(
                base_url="https://newapi.example.invalid",
                admin_token="tok",
                user_id="1",
                read_timeout=0.05,
                health_timeout=0.1,
                session=ok_sess,
            )
            await sub2_ok.health_check()
            await new_ok.health_check()
            await sub2_ok.list_models()
            self.assertAlmostEqual(ok_sess.requests[0].timeout.total, 0.1)
            self.assertAlmostEqual(ok_sess.requests[1].timeout.total, 0.1)
            self.assertAlmostEqual(ok_sess.requests[2].timeout.total, 0.05)

    async def test_f7_t2_05_half_open_probe_concurrency_cancellation_release_and_reopen(
        self,
    ) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.clients import (
                ApiOpsClientError,
                CircuitBreaker,
                CircuitOpenError,
                Sub2ApiClient,
            )

            now = [0.0]
            probe_started = asyncio.Event()
            mode = ["fail502"]

            async def _handler(req: RecordedHttpRequest) -> dict[str, object]:
                del req
                if mode[0] == "slow":
                    probe_started.set()
                    await asyncio.sleep(1.0)
                    return {"status": 200, "json": {"ok": True}}
                if mode[0] == "ok":
                    return {"status": 200, "json": {"ok": True}}
                return {"status": 502, "text": "bad gateway"}

            session = FakeAiohttpClientSession(_handler)
            breaker = CircuitBreaker(
                failure_threshold=2,
                recovery_timeout=10.0,
                clock=lambda: now[0],
            )
            client = Sub2ApiClient(
                base_url="https://sub2.example.invalid",
                read_key="rk",
                circuit_breaker=breaker,
                session=session,
            )

            for _ in range(2):
                with self.assertRaises(ApiOpsClientError):
                    await client.health_check()
            self.assertEqual(breaker.state, "open")

            now[0] += 10.0
            self.assertEqual(breaker.state, "half_open")
            mode[0] = "slow"
            task1 = asyncio.create_task(client.health_check())
            await probe_started.wait()

            with self.assertRaises(CircuitOpenError) as err_ctx:
                await client.health_check()
            self.assertIn("半开探测中", str(err_ctx.exception))

            task1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task1

            self.assertEqual(breaker.state, "half_open")
            mode[0] = "ok"
            self.assertEqual(await client.health_check(), {"ok": True})
            self.assertEqual(breaker.state, "closed")

            mode[0] = "fail502"
            for _ in range(2):
                with self.assertRaises(ApiOpsClientError):
                    await client.health_check()
            self.assertEqual(breaker.state, "open")

            now[0] += 10.0
            self.assertEqual(breaker.state, "half_open")
            with self.assertRaises(ApiOpsClientError):
                await client.health_check()
            self.assertEqual(breaker.state, "open")

    async def test_f7_t2_06_redactor_unclosed_quotes_empty_bearer_nested_and_linear_redos(
        self,
    ) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.security import redact_obj, redact_secrets

            unclosed_json = '{"x-api-key":"raw_trunc'
            r1 = redact_secrets(unclosed_json)
            self.assertNotIn("raw_trunc", r1)
            self.assertIn("[REDACTED]", r1)

            unclosed_bearer = "Bearer 'unclosed_secret_val"
            r2 = redact_secrets(unclosed_bearer)
            self.assertNotIn("unclosed_secret_val", r2)
            self.assertIn("[REDACTED]", r2)

            empty_bearer = 'Authorization: Bearer ""'
            r3 = redact_secrets(empty_bearer)
            self.assertEqual(r3, 'Authorization: Bearer ""')

            long_val = "S" * 5200
            r4 = redact_secrets(
                f'{{"secret":"{long_val}"}} Bearer sk-longtestkey123456'
            )
            self.assertNotIn("SSSS", r4)
            self.assertNotIn("sk-longtestkey123456", r4)

            nested = {
                "nested": [
                    {
                        "password": "pw1",
                        "admin_token": "tok1",
                        "key": "k1",
                        "safe": "hello",
                    }
                ]
            }
            red_nested = redact_obj(nested)
            self.assertEqual(red_nested["nested"][0]["password"], "[REDACTED]")
            self.assertEqual(red_nested["nested"][0]["admin_token"], "[REDACTED]")
            self.assertEqual(red_nested["nested"][0]["key"], "[REDACTED]")
            self.assertEqual(red_nested["nested"][0]["safe"], "hello")

            pathological = 'Bearer "' + ("a\\" * 65_000)
            t0 = time.perf_counter()
            red_path = redact_secrets(pathological)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.5)
            self.assertIn("[REDACTED]", red_path)


# ---------------------------------------------------------------------------
# Feature F8 — Public Cache & Watchdog (6 Tier 1 + 6 Tier 2)
# ---------------------------------------------------------------------------


class TestApiOpsF8PublicCacheAndWatchdogTier1(_ApiOpsClientsWatchdogE2EBase):
    """Tier 1 happy-path tests for 60s PublicStatusCache, single-flight, and Watchdog (F8)."""

    async def test_f8_t1_01_public_status_returns_strict_sanitized_allowed_models(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(
                        StubContext(),
                        {"public_model_allowlist": ["gpt-4o", "claude-3-7-sonnet"]},
                    )
                    await plugin.initialize()
                    try:
                        friend_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_friend",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                            message_str="/api status",
                        )
                        tool_res = json.loads(await plugin.api_ops_public_status(friend_ev))
                        cmd_res = json.loads(
                            (await _collect_command_texts(plugin.api_command(friend_ev, "status")))[0]
                        )
                        for res in (tool_res, cmd_res):
                            self.assertEqual(set(res.keys()), {"online", "models"})
                            self.assertTrue(res["online"])
                            self.assertEqual(
                                res["models"], ["gpt-4o", "claude-3-7-sonnet"]
                            )
                            self.assertNotIn("internal-admin-model", res["models"])
                    finally:
                        await plugin.terminate()

    async def test_f8_t1_02_60s_ttl_cache_avoids_duplicate_upstream_requests_and_returns_copies(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(
                        StubContext(),
                        {"public_cache_ttl_seconds": 60, "public_model_allowlist": ["gpt-4o"]},
                    )
                    await plugin.initialize()
                    try:
                        friend_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_friend",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        first = json.loads(await plugin.api_ops_public_status(friend_ev))
                        self.assertEqual(len(recorded), 4)
                        first["models"].append("tampered")

                        for _ in range(3):
                            r_tool = json.loads(await plugin.api_ops_public_status(friend_ev))
                            r_cmd = json.loads(
                                (
                                    await _collect_command_texts(
                                        plugin.api_command(friend_ev, "status")
                                    )
                                )[0]
                            )
                            self.assertEqual(r_tool, {"online": True, "models": ["gpt-4o"]})
                            self.assertEqual(r_cmd, {"online": True, "models": ["gpt-4o"]})
                        self.assertEqual(len(recorded), 4)
                    finally:
                        await plugin.terminate()

    async def test_f8_t1_03_single_flight_coalesces_10_concurrent_cold_calls(self) -> None:
        def _slow_routes(req: RecordedHttpRequest) -> dict[str, object]:
            base = _default_api_routes(req)
            return {"sleep": 0.05, **base}

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_slow_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(
                        StubContext(),
                        {"public_model_allowlist": ["gpt-4o", "claude-3-7-sonnet"]},
                    )
                    await plugin.initialize()
                    try:
                        friend_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_friend",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        results = await asyncio.gather(
                            *[plugin.api_ops_public_status(friend_ev) for _ in range(10)]
                        )
                        parsed = [json.loads(r) for r in results]
                        expected = {
                            "online": True,
                            "models": ["gpt-4o", "claude-3-7-sonnet"],
                        }
                        self.assertTrue(all(item == expected for item in parsed))
                        self.assertEqual(len(recorded), 4)
                    finally:
                        await plugin.terminate()

    async def test_f8_t1_04_watchdog_defaults_to_disabled_at_plugin_and_class_levels(
        self,
    ) -> None:
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_default_api_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod
                    from api_ops_plugin.watchdog import ApiOpsWatchdog

                    for cfg in ({}, {"watchdog_enabled": False}):
                        ctx = StubContext()
                        plugin = main_mod.Main(ctx, cfg)
                        await plugin.initialize()
                        try:
                            await asyncio.sleep(0.05)
                            self.assertEqual(recorded, [])
                            self.assertEqual(ctx.sent_messages, [])
                        finally:
                            await plugin.terminate()

                    ctx_cls = StubContext()

                    async def _never_called():
                        raise AssertionError("check_fn must not run when disabled")

                    wd = ApiOpsWatchdog(
                        ctx_cls,
                        check_fn=_never_called,
                        alert_session="wechat_desktop:FriendMessage:wxid_owner",
                    )
                    self.assertFalse(wd.enabled)
                    self.assertFalse(wd.start())
                    self.assertFalse(wd.running)
                    res = await wd.run_once()
                    self.assertEqual(
                        res,
                        {
                            "enabled": False,
                            "checked": False,
                            "alerts_sent": 0,
                            "targets": {},
                        },
                    )
                    self.assertEqual(ctx_cls.sent_messages, [])

    async def test_f8_t1_05_watchdog_alerts_owner_private_chat_on_failure_and_recovery(
        self,
    ) -> None:
        sub2_ok = [False]

        def _routes(req: RecordedHttpRequest) -> dict[str, object]:
            if req.url.endswith("/health"):
                return (
                    {"status": 200, "json": {"status": "ok", "ok": True}}
                    if sub2_ok[0]
                    else {"status": 503, "text": "down"}
                )
            if req.url.endswith("/api/status"):
                return {"status": 200, "json": {"success": True}}
            return _default_api_routes(req)

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod
                    from api_ops_plugin.clients import NewApiClient, Sub2ApiClient
                    from api_ops_plugin.watchdog import ApiOpsWatchdog

                    ctx_main = StubContext()
                    plugin = main_mod.Main(
                        ctx_main,
                        {
                            "watchdog_enabled": True,
                            "watchdog_alert_session": "wechat_desktop:FriendMessage:wxid_owner",
                            "watchdog_cooldown_seconds": 600,
                        },
                    )
                    await plugin.initialize()
                    try:
                        await asyncio.sleep(0.05)
                        self.assertEqual(len(ctx_main.sent_messages), 1)
                        sess, chain = ctx_main.sent_messages[0]
                        self.assertEqual(sess, "wechat_desktop:FriendMessage:wxid_owner")
                        self.assertIn("sub2api", chain.get_plain_text())
                        self.assertIn("健康检查异常", chain.get_plain_text())
                    finally:
                        await plugin.terminate()

                    now = [1000.0]
                    ctx_wd = StubContext()
                    sub2 = Sub2ApiClient(
                        base_url="https://sub2api.example.invalid",
                        read_key="rk",
                    )
                    newapi = NewApiClient(
                        base_url="https://newapi.example.invalid",
                        admin_token="tok",
                        user_id="1",
                    )
                    wd = ApiOpsWatchdog(
                        ctx_wd,
                        sub2_client=sub2,
                        newapi_client=newapi,
                        enabled=True,
                        cooldown_seconds=600.0,
                        alert_session="wechat_desktop:FriendMessage:wxid_owner",
                        clock=lambda: now[0],
                    )
                    try:
                        r1 = await wd.run_once()
                        self.assertEqual(r1["alerts_sent"], 1)
                        self.assertEqual(len(ctx_wd.sent_messages), 1)
                        self.assertIn("健康检查异常", ctx_wd.sent_messages[0][1].get_plain_text())

                        sub2_ok[0] = True
                        now[0] += 10.0
                        r2 = await wd.run_once()
                        self.assertEqual(r2["alerts_sent"], 1)
                        self.assertEqual(len(ctx_wd.sent_messages), 2)
                        self.assertIn(
                            "[API 运维恢复] sub2api 已恢复正常。",
                            ctx_wd.sent_messages[1][1].get_plain_text(),
                        )
                    finally:
                        await sub2.close()
                        await newapi.close()

    async def test_f8_t1_06_allowlist_precedence_secret_union_vs_config_override_vs_unfiltered(
        self,
    ) -> None:
        self.sandbox.write_api_ops_secrets(
            sub2api={"public_models": ["m1", "m2"]},
            newapi={"public_models": ["m2", "m3"]},
        )

        def _routes(req: RecordedHttpRequest) -> dict[str, object]:
            if req.url.endswith("/health"):
                return {"status": 200, "json": {"status": "ok", "ok": True}}
            if req.url.endswith("/api/status"):
                return {"status": 200, "json": {"success": True}}
            if req.url.endswith("/api/v1/admin/groups/all") or req.url.endswith("/api/models"):
                return {"status": 200, "json": {"data": ["m1", "m2", "m3"]}}
            return _default_api_routes(req)

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    friend_ev = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_friend",
                        message_type=StubMessageType.FRIEND_MESSAGE,
                    )

                    p_secret = main_mod.Main(StubContext(), {"public_model_allowlist": []})
                    await p_secret.initialize()
                    try:
                        res_a = json.loads(await p_secret.api_ops_public_status(friend_ev))
                        self.assertEqual(res_a, {"online": True, "models": ["m1", "m2", "m3"]})
                    finally:
                        await p_secret.terminate()

                    p_cfg = main_mod.Main(StubContext(), {"public_model_allowlist": ["m2"]})
                    await p_cfg.initialize()
                    try:
                        res_b = json.loads(await p_cfg.api_ops_public_status(friend_ev))
                        self.assertEqual(res_b, {"online": True, "models": ["m2"]})
                    finally:
                        await p_cfg.terminate()

        self.sandbox.write_api_ops_secrets(
            sub2api={"public_models": []},
            newapi={"public_models": []},
        )
        with self.sandbox.apply_env():
            with mock_aiohttp_session(_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    friend_ev = make_event(
                        platform_name="wechat_desktop",
                        sender_id="wxid_friend",
                        message_type=StubMessageType.FRIEND_MESSAGE,
                    )
                    p_empty = main_mod.Main(StubContext(), {"public_model_allowlist": []})
                    await p_empty.initialize()
                    try:
                        res_c = json.loads(await p_empty.api_ops_public_status(friend_ev))
                        self.assertEqual(res_c, {"online": True, "models": ["m1", "m2", "m3"]})
                    finally:
                        await p_empty.terminate()


class TestApiOpsF8PublicCacheAndWatchdogTier2(_ApiOpsClientsWatchdogE2EBase):
    """Tier 2 boundary, TTL expiry, failure isolation, cooldown, and loop resilience tests (F8)."""

    async def test_f8_t2_01_ttl_expiry_refresh_and_http200_ok_false_health_filtering(
        self,
    ) -> None:
        real_monotonic = time.monotonic
        offset = [0.0]
        phase = [1]

        def _routes(req: RecordedHttpRequest) -> dict[str, object]:
            if phase[0] == 1:
                if req.url.endswith("/health"):
                    return {"status": 200, "json": {"status": "ok", "ok": True}}
                if req.url.endswith("/api/status"):
                    return {"status": 200, "json": {"success": True}}
                if req.url.endswith("/api/v1/admin/groups/all") or req.url.endswith("/api/models"):
                    return {"status": 200, "json": {"data": ["gpt-4o"]}}
            elif phase[0] == 2:
                if req.url.endswith("/health"):
                    return {"status": 200, "json": {"status": "error", "ok": False}}
                if req.url.endswith("/api/status"):
                    return {"status": 200, "json": {"success": True}}
                if req.url.endswith("/api/v1/admin/groups/all"):
                    return {"status": 200, "json": {"data": ["should-skip"]}}
                if req.url.endswith("/api/models"):
                    return {"status": 200, "json": {"data": ["o3-mini"]}}
            else:
                if req.url.endswith("/health"):
                    return {"status": 200, "json": {"status": "error", "ok": False}}
                if req.url.endswith("/api/status"):
                    return {"status": 200, "json": {"success": False}}
                return {"status": 200, "json": {"data": ["should-skip"]}}
            return _default_api_routes(req)

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_routes) as recorded:
                with patch.object(time, "monotonic", lambda: real_monotonic() + offset[0]):
                    with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                        from api_ops_plugin import main as main_mod

                        plugin = main_mod.Main(
                            StubContext(), {"public_cache_ttl_seconds": 60}
                        )
                        await plugin.initialize()
                        try:
                            friend_ev = make_event(
                                platform_name="wechat_desktop",
                                sender_id="wxid_friend",
                                message_type=StubMessageType.FRIEND_MESSAGE,
                            )
                            r1 = json.loads(await plugin.api_ops_public_status(friend_ev))
                            self.assertEqual(r1, {"online": True, "models": ["gpt-4o"]})
                            self.assertEqual(len(recorded), 4)

                            phase[0] = 2
                            offset[0] += 61.0
                            r2 = json.loads(await plugin.api_ops_public_status(friend_ev))
                            self.assertEqual(r2, {"online": True, "models": ["o3-mini"]})

                            phase[0] = 3
                            offset[0] += 61.0
                            r3 = json.loads(await plugin.api_ops_public_status(friend_ev))
                            self.assertEqual(r3, {"online": False, "models": []})
                        finally:
                            await plugin.terminate()

    async def test_f8_t2_02_upstream_failure_does_not_poison_cache_or_leak_secrets(
        self,
    ) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.public_cache import PublicStatusCache

            now = [50.0]
            calls = [0]

            async def _fetcher():
                calls[0] += 1
                if calls[0] == 1:
                    raise RuntimeError("boom sk-secret-123")
                return {"online": True, "models": ["gpt-4o"]}

            cache = PublicStatusCache(_fetcher, ttl_seconds=60.0, clock=lambda: now[0])
            r1 = await cache.get_status()
            self.assertEqual(r1, {"online": False, "models": []})
            r2 = await cache.get_status()
            self.assertEqual(r2, {"online": True, "models": ["gpt-4o"]})
            self.assertEqual(calls[0], 2)

        def _err_routes(req: RecordedHttpRequest) -> dict[str, object]:
            del req
            return {"exc": aiohttp.ClientConnectionError("sk-secret-999")}

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_err_routes):
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod

                    plugin = main_mod.Main(StubContext(), {})
                    await plugin.initialize()
                    try:
                        friend_ev = make_event(
                            platform_name="wechat_desktop",
                            sender_id="wxid_friend",
                            message_type=StubMessageType.FRIEND_MESSAGE,
                        )
                        raw = await plugin.api_ops_public_status(friend_ev)
                        self.assertEqual(json.loads(raw), {"online": False, "models": []})
                        self.assertNotIn("sk-secret-999", raw)
                    finally:
                        await plugin.terminate()

    async def test_f8_t2_03_watchdog_cooldown_deduplication_and_exact_boundary(self) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.watchdog import ApiOpsWatchdog

            now = [1000.0]
            ctx = StubContext()

            async def _failing():
                return {"sub2api": {"ok": False, "detail": "down"}}

            wd = ApiOpsWatchdog(
                ctx,
                check_fn=_failing,
                enabled=True,
                cooldown_seconds=600.0,
                alert_session="wechat_desktop:FriendMessage:wxid_owner",
                clock=lambda: now[0],
            )
            r1 = await wd.run_once()
            self.assertEqual(r1["alerts_sent"], 1)
            self.assertEqual(len(ctx.sent_messages), 1)

            now[0] = 1300.0
            r2 = await wd.run_once()
            self.assertEqual(r2["alerts_sent"], 0)
            self.assertEqual(len(ctx.sent_messages), 1)

            now[0] = 1600.0
            r3 = await wd.run_once()
            self.assertEqual(r3["alerts_sent"], 1)
            self.assertEqual(len(ctx.sent_messages), 2)

    async def test_f8_t2_04_watchdog_rejects_empty_malformed_and_group_alert_sessions(
        self,
    ) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.watchdog import ApiOpsWatchdog

            async def _failing():
                return {"sub2api": {"ok": False, "detail": "down"}}

            group_sessions = {
                "wechat_desktop:GroupMessage:123@chatroom",
                "webchat:GroupMessage:room1",
                "12345@chatroom",
            }
            for bad_session in ("", "no_colon_session", *sorted(group_sessions)):
                ctx = StubContext()
                wd = ApiOpsWatchdog(
                    ctx,
                    check_fn=_failing,
                    enabled=True,
                    alert_session=bad_session,
                )
                res = await wd.run_once()
                self.assertEqual(res["alerts_sent"], 0)
                self.assertEqual(ctx.sent_messages, [])
                if bad_session in group_sessions:
                    self.assertTrue(res["rejected_group_session"])

    async def test_f8_t2_05_watchdog_defers_state_commit_on_send_failure_and_loop_survives_errors(
        self,
    ) -> None:
        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin.watchdog import ApiOpsWatchdog

            now = [100.0]
            healthy = [False]

            async def _check():
                return {
                    "sub2api": {
                        "ok": healthy[0],
                        "detail": "" if healthy[0] else "timeout",
                    }
                }

            ctx = _FailingSendContext(
                outcomes=[RuntimeError("network blip"), True, False, True]
            )
            wd = ApiOpsWatchdog(
                ctx,
                check_fn=_check,
                enabled=True,
                cooldown_seconds=600.0,
                alert_session="wechat_desktop:FriendMessage:wxid_owner",
                clock=lambda: now[0],
            )
            with self.assertRaises(RuntimeError):
                await wd.run_once()
            self.assertEqual(ctx.sent_messages, [])

            now[0] += 5.0
            r_retry_outage = await wd.run_once()
            self.assertEqual(r_retry_outage["alerts_sent"], 1)
            self.assertEqual(len(ctx.sent_messages), 1)
            self.assertIn("健康检查异常", ctx.sent_messages[0][1].get_plain_text())

            healthy[0] = True
            now[0] += 5.0
            r_rec_fail = await wd.run_once()
            self.assertEqual(r_rec_fail["alerts_sent"], 0)
            self.assertEqual(len(ctx.sent_messages), 1)

            now[0] += 5.0
            r_rec_ok = await wd.run_once()
            self.assertEqual(r_rec_ok["alerts_sent"], 1)
            self.assertEqual(len(ctx.sent_messages), 2)
            self.assertIn("已恢复正常", ctx.sent_messages[1][1].get_plain_text())

            loop_ctx = _FailingSendContext(outcomes=[RuntimeError("first tick err"), True])

            async def _loop_fail():
                return {"sub2api": {"ok": False, "detail": "down"}}

            loop_wd = ApiOpsWatchdog(
                loop_ctx,
                check_fn=_loop_fail,
                enabled=True,
                interval_seconds=1.0,
                cooldown_seconds=600.0,
                alert_session="wechat_desktop:FriendMessage:wxid_owner",
            )
            self.assertTrue(loop_wd.start())
            try:
                await asyncio.sleep(0.05)
                self.assertTrue(loop_wd.running)
            finally:
                await loop_wd.stop()
            self.assertFalse(loop_wd.running)

    async def test_f8_t2_06_watchdog_redacts_alerts_and_terminate_stops_loop_cleanly(
        self,
    ) -> None:
        def _routes(req: RecordedHttpRequest) -> dict[str, object]:
            if req.url.endswith("/health"):
                return {
                    "status": 502,
                    "text": "x-api-key: sk-leak-watch-999 Bearer tok-watch-888 sub2-scoped-read-key",
                }
            if req.url.endswith("/api/status"):
                return {"status": 200, "json": {"success": True}}
            return _default_api_routes(req)

        with self.sandbox.apply_env():
            with mock_aiohttp_session(_routes) as recorded:
                with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                    from api_ops_plugin import main as main_mod
                    from api_ops_plugin.clients import Sub2ApiClient
                    from api_ops_plugin.watchdog import ApiOpsWatchdog

                    ctx_wd = StubContext()
                    sub2 = Sub2ApiClient(
                        base_url="https://sub2api.example.invalid",
                        read_key="sub2-scoped-read-key",
                    )
                    wd = ApiOpsWatchdog(
                        ctx_wd,
                        sub2_client=sub2,
                        enabled=True,
                        alert_session="wechat_desktop:FriendMessage:wxid_owner",
                        extra_secrets=("sub2-scoped-read-key",),
                    )
                    try:
                        res = await wd.run_once()
                        self.assertEqual(res["alerts_sent"], 1)
                        delivered = ctx_wd.sent_messages[0][1].get_plain_text()
                        self.assertIn("[REDACTED]", delivered)
                        self.assertNotIn("sk-leak-watch-999", delivered)
                        self.assertNotIn("tok-watch-888", delivered)
                        self.assertNotIn("sub2-scoped-read-key", delivered)
                    finally:
                        await sub2.close()

                    recorded.clear()
                    ctx_main = StubContext()
                    plugin = main_mod.Main(
                        ctx_main,
                        {
                            "watchdog_enabled": True,
                            "watchdog_alert_session": "wechat_desktop:FriendMessage:wxid_owner",
                        },
                    )
                    await plugin.initialize()
                    await asyncio.sleep(0.05)
                    hits_before_stop = len(recorded)
                    self.assertGreaterEqual(hits_before_stop, 2)
                    self.assertEqual(len(ctx_main.sent_messages), 1)

                    await plugin.terminate()
                    await asyncio.sleep(0.05)
                    self.assertEqual(len(recorded), hits_before_stop)
                    watchdog_tasks = [
                        t
                        for t in asyncio.all_tasks()
                        if not t.done() and "_run_loop" in repr(t.get_coro())
                    ]
                    self.assertEqual(watchdog_tasks, [])


if __name__ == "__main__":
    unittest.main()
