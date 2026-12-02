from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web

from _stubs import create_ephemeral_tls_contexts, install_astrbot_stubs

install_astrbot_stubs()

from clients import (  # noqa: E402
    ApiOpsClientError,
    CircuitBreaker,
    CircuitOpenError,
    ClientAuthError,
    NewApiClient,
    Sub2ApiClient,
    USER_AGENT,
)
from public_cache import PublicStatusCache  # noqa: E402


class FakeClock:
    def __init__(self, initial: float = 500.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ClientsAndCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.server_ssl, self.client_ssl = create_ephemeral_tls_contexts(self.tmp_path)

        self.captured_requests: list[dict] = []
        self.fail_status: int | None = None
        self.fail_body: str | None = None
        self.slow_delay: float = 0.0

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle_request)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner,
            "127.0.0.1",
            0,
            ssl_context=self.server_ssl,
        )
        await self._site.start()
        port = self._site._server.sockets[0].getsockname()[1]
        self.base_url = f"https://127.0.0.1:{port}"

    async def asyncTearDown(self) -> None:
        await self._runner.cleanup()
        self._tmp.cleanup()

    async def _handle_request(self, request: web.Request) -> web.Response:
        body_text = await request.text()
        self.captured_requests.append(
            {
                "method": request.method,
                "path": request.path,
                "headers": dict(request.headers),
                "body": body_text,
            }
        )
        if self.slow_delay > 0:
            await asyncio.sleep(self.slow_delay)
        if self.fail_status is not None:
            return web.Response(
                status=self.fail_status,
                text=(
                    self.fail_body
                    if self.fail_body is not None
                    else "upstream error x-api-key: sk-sub2-read-key-123456 sk-newapi-admin-777"
                ),
            )
        if request.path == "/health":
            return web.json_response({"status": "ok", "ok": True, "version": "1.0"})
        if request.path == "/api/v1/admin/groups/all":
            return web.json_response(
                {"data": [{"id": "gpt-4o"}, {"id": "claude-3-7-sonnet"}]}
            )
        if request.path == "/api/v1/admin/accounts":
            return web.json_response({"items": [{"id": "acc-1", "enabled": True}]})
        if request.path.startswith("/api/v1/admin/accounts/"):
            return web.json_response({"ok": True, "updated": True})
        if request.path == "/api/v1/admin/redeem-codes/create-and-redeem":
            return web.json_response({"ok": True, "redeemed": True})
        if request.path == "/api/status":
            return web.json_response({"success": True, "data": {"system_name": "newapi"}})
        if request.path == "/api/models":
            return web.json_response({"data": ["gpt-4o", "o3-mini"]})
        if request.path == "/api/channel/":
            return web.json_response({"success": True, "data": [{"id": 1, "status": 1}]})
        if request.path == "/api/channel/1/status":
            return web.json_response({"success": True})
        if request.path == "/api/token/":
            return web.json_response({"success": True, "data": []})
        return web.json_response({"ok": True})

    def test_https_enforced_by_default(self) -> None:
        with self.assertRaisesRegex(ValueError, "https://"):
            Sub2ApiClient(base_url="http://127.0.0.1:8080", read_key="sk-read-123456")
        with self.assertRaisesRegex(ValueError, "https://"):
            NewApiClient(
                base_url="http://127.0.0.1:8080",
                admin_token="sk-admin-123456",
                user_id="1",
            )

    async def test_http_200_business_rejection_is_redacted_and_never_retried(self) -> None:
        self.fail_status = 200
        self.fail_body = '{"success":false,"message":"denied sk-newapi-admin-777"}'
        client = NewApiClient(base_url=self.base_url, admin_token="sk-newapi-admin-777",
                              user_id="1", ssl_context=self.client_ssl)
        try:
            with self.assertRaises(ApiOpsClientError) as caught:
                await client.credit_user_quota(2, 75000)
            self.assertNotIn("sk-newapi-admin-777", str(caught.exception))
            self.assertEqual(len(self.captured_requests), 1)
            self.assertEqual(client.breaker.failure_count, 1)
        finally:
            await client.close()

    async def test_quota_credit_requires_explicit_success_before_confirming_money_write(self) -> None:
        self.fail_status = 200
        client = NewApiClient(base_url=self.base_url, admin_token="sk-newapi-admin-777",
                              user_id="1", ssl_context=self.client_ssl)
        try:
            self.fail_body = '{"message":"ambiguous response"}'
            with self.assertRaisesRegex(ApiOpsClientError, "未明确返回"):
                await client.credit_user_quota(2, 75000)
            self.assertEqual(len(self.captured_requests), 1)
            self.fail_body = '{"success":true,"message":""}'
            self.assertTrue((await client.credit_user_quota(2, 75000))["success"])
            self.assertEqual(json.loads(self.captured_requests[-1]["body"]),
                             {"id": 2, "action": "add_quota", "mode": "add", "value": 75000})
        finally:
            await client.close()

    async def test_sub2_balance_credit_obeys_business_code_and_keeps_idempotency(self) -> None:
        self.fail_status = 200
        client = Sub2ApiClient(base_url=self.base_url, read_key="read-secret", write_key="write-secret",
                               ssl_context=self.client_ssl)
        try:
            for body in ('{"code":403,"message":"denied"}', '{"code":false}', '{}'):
                self.fail_body = body
                with self.assertRaisesRegex(ApiOpsClientError, "未明确返回成功"):
                    await client.credit_user_balance(1, 1, notes="test", idempotency_key="order-id")
            self.fail_body = '{"code":0,"data":{"id":1}}'
            result = await client.credit_user_balance(1, 1, notes="test", idempotency_key="order-id")
            self.assertEqual(result["code"], 0)
            self.assertEqual(len(self.captured_requests), 4)
            self.assertTrue(all(x["headers"]["Idempotency-Key"] == "order-id" for x in self.captured_requests))
        finally:
            await client.close()

    async def test_sub2_dual_slot_keys_headers_and_idempotency(self) -> None:
        sub2 = Sub2ApiClient(
            base_url=self.base_url,
            read_key="sk-sub2-read-key-123456",
            write_key="sk-sub2-write-key-654321",
            ssl_context=self.client_ssl,
        )
        try:
            await sub2.health_check()
            models = await sub2.list_models()
            self.assertEqual(models, ["gpt-4o", "claude-3-7-sonnet"])
            await sub2.set_account_enabled("acc-1", False)
            await sub2.redeem_code("CODE-1", idempotency_key="idem-uuid-1", account_id="acc-1")

            self.assertEqual(len(self.captured_requests), 4)
            # Reads use read_key and custom User-Agent.
            self.assertEqual(self.captured_requests[0]["headers"]["User-Agent"], USER_AGENT)
            self.assertEqual(self.captured_requests[0]["headers"]["x-api-key"], "sk-sub2-read-key-123456")
            self.assertEqual(self.captured_requests[1]["headers"]["x-api-key"], "sk-sub2-read-key-123456")
            # Writes use write_key and Idempotency-Key.
            self.assertEqual(self.captured_requests[2]["method"], "PUT")
            self.assertEqual(self.captured_requests[2]["headers"]["x-api-key"], "sk-sub2-write-key-654321")
            self.assertEqual(json.loads(self.captured_requests[2]["body"]), {"status": "disabled"})
            self.assertEqual(self.captured_requests[3]["method"], "POST")
            self.assertEqual(self.captured_requests[3]["path"], "/api/v1/admin/redeem-codes/create-and-redeem")
            self.assertEqual(self.captured_requests[3]["headers"]["x-api-key"], "sk-sub2-write-key-654321")
            self.assertEqual(self.captured_requests[3]["headers"]["Idempotency-Key"], "idem-uuid-1")
        finally:
            await sub2.close()

        # Missing write_key MUST fail closed on write and NEVER fall back to read_key.
        read_only_sub2 = Sub2ApiClient(
            base_url=self.base_url,
            read_key="sk-sub2-read-only-123456",
            write_key="",
            ssl_context=self.client_ssl,
        )
        try:
            await read_only_sub2.health_check()
            before_count = len(self.captured_requests)
            with self.assertRaises(ClientAuthError):
                await read_only_sub2.set_account_enabled("acc-1", True)
            with self.assertRaises(ClientAuthError):
                await read_only_sub2.redeem_code("CODE-1", idempotency_key="idem-2")
            self.assertEqual(len(self.captured_requests), before_count)
        finally:
            await read_only_sub2.close()

    async def test_find_recharge_user_exact_identity_safety_for_both_sites(self) -> None:
        clients = [
            (
                Sub2ApiClient(
                    base_url=self.base_url,
                    read_key="sk-sub2-read-key-123456",
                    ssl_context=self.client_ssl,
                ),
                "list_users",
                {"page": 1, "page_size": 100},
            ),
            (
                NewApiClient(
                    base_url=self.base_url,
                    admin_token="sk-newapi-admin-777",
                    user_id="88",
                    ssl_context=self.client_ssl,
                ),
                "search_users",
                {"page": 0, "page_size": 100},
            ),
        ]

        def payload(*users: dict, total: int | None = None) -> dict:
            data = {"items": list(users)}
            if total is not None:
                data["total"] = total
            return {"data": data}

        async def assert_lookup(
            client: Sub2ApiClient | NewApiClient,
            search_method: str,
            expected_page_args: dict,
            search_payload: dict,
            identity: str,
        ) -> dict | None:
            mock_search = AsyncMock(return_value=search_payload)
            with patch.object(client, search_method, new=mock_search):
                result = await client.find_recharge_user(identity)
            if search_method == "list_users":
                mock_search.assert_awaited_once_with(
                    search=identity.strip(),
                    **expected_page_args,
                )
            else:
                mock_search.assert_awaited_once_with(
                    identity.strip(),
                    **expected_page_args,
                )
            return result

        try:
            for client, search_method, expected_page_args in clients:
                email_user = {"id": 1, "username": "", "email": "tester@example.com"}
                self.assertEqual(
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        payload(email_user, total=1),
                        "tester@example.com",
                    ),
                    email_user,
                )
                self.assertEqual(
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        payload(email_user, total=1),
                        "TESTER@EXAMPLE.COM",
                    ),
                    email_user,
                )

                case_user = {"id": 2, "username": "Alice", "email": ""}
                self.assertIsNone(
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        payload(case_user, total=1),
                        "alice",
                    )
                )

                dual_match_user = {
                    "id": 3,
                    "username": "Case@Example.com",
                    "email": "case@example.com",
                }
                self.assertEqual(
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        payload(dual_match_user, {"id": 4, "username": "other"}, total=2),
                        "Case@Example.com",
                    ),
                    dual_match_user,
                )

                collision = payload(
                    {"id": 5, "username": "", "email": "collision@example.com"},
                    {"id": 6, "username": "", "email": "COLLISION@EXAMPLE.COM"},
                    total=2,
                )
                with self.assertRaisesRegex(ApiOpsClientError, "无法证明唯一|多个精确匹配|非唯一"):
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        collision,
                        "collision@example.com",
                    )

                self.assertIsNone(
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        payload({"id": 7, "username": "someone", "email": "other@example.com"}, total=1),
                        "missing@example.com",
                    )
                )

                with self.assertRaisesRegex(ApiOpsClientError, "无法证明唯一"):
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        payload(email_user, total=101),
                        "tester@example.com",
                    )
                with self.assertRaisesRegex(ApiOpsClientError, "无法证明唯一"):
                    await assert_lookup(
                        client,
                        search_method,
                        expected_page_args,
                        payload(
                            *[
                                {"id": item_id, "username": f"user-{item_id}", "email": ""}
                                for item_id in range(100)
                            ],
                            total=100,
                        ),
                        "missing",
                    )
        finally:
            for client, _, _ in clients:
                await client.close()

    def test_extract_model_names_from_sub2api_groups_payload(self) -> None:
        extracted = Sub2ApiClient._extract_model_names(
            [
                {
                    "id": 1,
                    "name": "cc max（特惠）",
                    "platform": "anthropic",
                    "model_routing": {"claude-sonnet-4-5": ["claude-3-7-sonnet"]},
                    "model_allowlist": {"claude-opus-4": True, "blocked-model": False},
                    "default_mapped_model": "claude-haiku-4-5",
                },
                {
                    "id": 19,
                    "name": "GPT-Plus",
                    "platform": "openai",
                    "supported_models": ["gpt-4o", "o3-mini"],
                },
            ]
        )
        self.assertEqual(
            extracted,
            ["claude-sonnet-4-5", "claude-opus-4", "claude-haiku-4-5", "gpt-4o", "o3-mini"],
        )
        self.assertNotIn("cc max（特惠）", extracted)
        self.assertNotIn("GPT-Plus", extracted)
        self.assertNotIn("blocked-model", extracted)

    async def test_newapi_headers_timeout_no_retry_and_error_redaction(self) -> None:
        newapi = NewApiClient(
            base_url=self.base_url,
            admin_token="sk-newapi-admin-777",
            user_id="88",
            read_timeout=0.15,
            health_timeout=20.0,
            ssl_context=self.client_ssl,
        )
        try:
            await newapi.health_check()
            await newapi.clear_channel_error("1")
            await newapi.set_channel_enabled("1", True)
            self.assertEqual(
                self.captured_requests[0]["headers"]["Authorization"],
                "Bearer sk-newapi-admin-777",
            )
            self.assertEqual(self.captured_requests[0]["headers"]["New-Api-User"], "88")
            self.assertEqual(self.captured_requests[0]["headers"]["User-Agent"], USER_AGENT)

            # Error responses redact secrets.
            self.fail_status = 500
            with self.assertRaises(ApiOpsClientError) as ctx:
                await newapi.list_channels()
            self.assertNotIn("sk-newapi-admin-777", str(ctx.exception))
            self.assertNotIn("sk-sub2-read-key-123456", str(ctx.exception))

            # Long HTTP 500 JSON secret spanning past 400-char snippet boundary is masked before truncation.
            self.fail_body = '{"msg":"err","x-api-key":"' + ("Q" * 420) + '"}'
            with self.assertRaises(ApiOpsClientError) as ctx_long:
                await newapi.list_channels()
            self.assertNotIn("QQQQ", str(ctx_long.exception))
            self.assertIn("[REDACTED]", str(ctx_long.exception))
            self.fail_body = None

            # Timeout on write does NOT auto-retry (only 1 request sent).
            self.fail_status = None
            self.slow_delay = 0.4
            before = len(self.captured_requests)
            with self.assertRaisesRegex(ApiOpsClientError, "超时"):
                await newapi.set_channel_enabled("1", False)
            self.assertEqual(len(self.captured_requests) - before, 1)
        finally:
            await newapi.close()

    async def test_circuit_breaker_transitions_and_client_integration(self) -> None:
        clock = FakeClock(10.0)
        breaker = CircuitBreaker(failure_threshold=3, recovery_timeout=30.0, clock=clock)
        sub2 = Sub2ApiClient(
            base_url=self.base_url,
            read_key="sk-sub2-read-key-123456",
            circuit_breaker=breaker,
            ssl_context=self.client_ssl,
        )
        try:
            self.fail_status = 503
            for _ in range(3):
                with self.assertRaises(ApiOpsClientError):
                    await sub2.health_check()
            self.assertEqual(breaker.state, "open")

            # Fast-fail without hitting upstream while open.
            before = len(self.captured_requests)
            with self.assertRaises(CircuitOpenError):
                await sub2.health_check()
            self.assertEqual(len(self.captured_requests), before)

            # Advance past recovery_timeout -> half_open probe succeeds -> closed.
            clock.advance(30.0)
            self.assertEqual(breaker.state, "half_open")
            self.fail_status = None
            res = await sub2.health_check()
            self.assertTrue(res["ok"])
            self.assertEqual(breaker.state, "closed")
        finally:
            await sub2.close()

    async def test_circuit_breaker_half_open_cancellation_releases_probe_slot(self) -> None:
        clock = FakeClock(10.0)
        breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=clock)
        sub2 = Sub2ApiClient(
            base_url=self.base_url,
            read_key="sk-sub2-read-key-123456",
            circuit_breaker=breaker,
            ssl_context=self.client_ssl,
        )
        try:
            self.fail_status = 503
            for _ in range(2):
                with self.assertRaises(ApiOpsClientError):
                    await sub2.health_check()
            self.assertEqual(breaker.state, "open")

            # Enter half_open and cancel the in-flight probe task.
            clock.advance(10.0)
            self.assertEqual(breaker.state, "half_open")
            self.fail_status = None
            self.slow_delay = 0.5
            task = asyncio.create_task(sub2.health_check())
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            # Probe slot must be released so the subsequent probe succeeds and closes the breaker.
            self.slow_delay = 0.0
            res = await sub2.health_check()
            self.assertTrue(res["ok"])
            self.assertEqual(breaker.state, "closed")
        finally:
            await sub2.close()

    async def test_public_cache_ttl_single_flight_and_sanitization(self) -> None:
        clock = FakeClock(100.0)
        fetch_calls = 0

        async def slow_fetch() -> dict:
            nonlocal fetch_calls
            fetch_calls += 1
            await asyncio.sleep(0.05)
            return {
                "online": True,
                "models": ["gpt-4o", "claude-3-7-sonnet", "internal-admin-model"],
                "accounts": [{"id": "acc-1", "secret": "sk-leak"}],
                "channels": [{"id": 1}],
                "balance": 9999.9,
            }

        cache = PublicStatusCache(
            slow_fetch,
            ttl_seconds=60.0,
            allowlist=["gpt-4o", "claude-3-7-sonnet"],
            clock=clock,
        )

        # 10 concurrent callers on cold cache trigger strictly 1 upstream fetch.
        results = await asyncio.gather(*[cache.get_status() for _ in range(10)])
        self.assertEqual(fetch_calls, 1)
        expected = {"online": True, "models": ["gpt-4o", "claude-3-7-sonnet"]}
        for item in results:
            self.assertEqual(item, expected)
            self.assertEqual(set(item.keys()), {"online", "models"})

        # Within 60s TTL -> cached, no additional fetch.
        clock.advance(59.0)
        self.assertEqual(await cache.get_status(), expected)
        self.assertEqual(fetch_calls, 1)

        # At 60s TTL expiry -> refreshes once.
        clock.advance(1.0)
        self.assertEqual(await cache.get_status(), expected)
        self.assertEqual(fetch_calls, 2)

    async def test_public_cache_set_allowlist_invalidates_stale_models(self) -> None:
        clock = FakeClock(100.0)
        fetch_calls = 0

        async def fetch() -> dict:
            nonlocal fetch_calls
            fetch_calls += 1
            return {
                "online": True,
                "models": ["gpt-4o", "internal-secret-model"],
            }

        cache = PublicStatusCache(fetch, ttl_seconds=60.0, clock=clock)
        first = await cache.get_status()
        self.assertEqual(first, {"online": True, "models": ["gpt-4o", "internal-secret-model"]})

        # Tightening allowlist within TTL MUST invalidate cached unfiltered result.
        cache.set_allowlist(["gpt-4o"])
        second = await cache.get_status()
        self.assertEqual(second, {"online": True, "models": ["gpt-4o"]})
        self.assertEqual(fetch_calls, 2)

    async def test_circuit_breaker_half_open_lease_timeout(self) -> None:
        clock = FakeClock(10.0)
        breaker = CircuitBreaker(
            failure_threshold=2,
            recovery_timeout=10.0,
            half_open_lease_timeout=5.0,
            clock=clock,
        )
        breaker.before_call()
        breaker.record_failure()
        breaker.before_call()
        breaker.record_failure()
        self.assertEqual(breaker.state, "open")

        clock.advance(10.0)
        self.assertEqual(breaker.state, "half_open")
        # Probe 1 acquires half-open lease.
        breaker.before_call()
        # Before lease expires, concurrent probe 2 is rejected.
        with self.assertRaises(CircuitOpenError):
            breaker.before_call()

        # After lease timeout expires, fresh probe 2 is admitted and closes breaker on success.
        clock.advance(5.0)
        breaker.before_call()
        breaker.record_success()
        self.assertEqual(breaker.state, "closed")

    def test_extract_model_names_live_sub2api_group_shape_and_inactive_filtering(self) -> None:
        raw_groups = [
            {
                "id": 6,
                "name": "Deepseek Group",
                "platform": "deepseek",
                "status": "active",
                "model_allowlist": {"enabled": False, "models": ["deepseek-v4", "gpt-6.1-sol"]},
                "model_routing": {"claude-opus-4-7": ["acc-1"]},
                "default_mapped_model": "gpt-6.1-sol",
            },
            {
                "id": 99,
                "name": "Disabled Group",
                "platform": "openai",
                "status": "disabled",
                "model_allowlist": {"enabled": True, "models": ["disabled-only-model"]},
            },
        ]
        extracted = Sub2ApiClient._extract_model_names(raw_groups)
        self.assertEqual(extracted, ["claude-opus-4-7", "deepseek-v4", "gpt-6.1-sol"])
        self.assertNotIn("models", extracted)
        self.assertNotIn("enabled", extracted)
        self.assertNotIn("disabled-only-model", extracted)


if __name__ == "__main__":
    unittest.main()
