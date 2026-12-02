from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest

from _stubs import FakeContext, FakeEvent, install_astrbot_stubs

install_astrbot_stubs()

from branding import (  # noqa: E402
    SITE_FUHUAYUN,
    SITE_HAINA,
    format_duration_ms,
    format_tokens,
    format_usd,
    format_usd_precise,
    mask_code,
    mask_email,
    resolve_site_alias,
    sanitize_wechat_text,
)
from site_queries import SiteQueryService, render_help_menu  # noqa: E402
from ttl_cache import AsyncResourceCache  # noqa: E402
from main import Main, _normalize_qqbot_input  # noqa: E402


class FakeSub2Queries:
    def __init__(self) -> None:
        self.fail_plaza = False

    async def get_model_plaza(self):
        if self.fail_plaza:
            raise RuntimeError("sub2 unavailable")
        return {
            "data": {
                "groups": [
                    {
                        "id": 1,
                        "name": "公益体验组",
                        "platform": "openai",
                        "rate_multiplier": 0.1,
                        "peak_rate_enabled": False,
                        "models": [
                            {
                                "name": "gpt-6.1-sol",
                                "platform": "openai",
                                "pricing": {
                                    "billing_mode": "token",
                                    "input_price": 2e-6,
                                    "output_price": 8e-6,
                                    "cache_read_price": 2e-7,
                                },
                            },
                            {
                                "name": "gpt-image-gen",
                                "platform": "openai",
                                "pricing": {
                                    "billing_mode": "per_request",
                                    "per_request_price": 0.04,
                                },
                            },
                        ],
                    },
                    {
                        "id": 2,
                        "name": "高速专线",
                        "platform": "openai",
                        "rate_multiplier": 0.5,
                        "peak_rate_enabled": True,
                        "peak_start": "00:00",
                        "peak_end": "23:59",
                        "peak_rate_multiplier": 1.5,
                        "models": [
                            {
                                "name": "gpt-6.1-sol",
                                "platform": "openai",
                                "pricing": {
                                    "billing_mode": "token",
                                    "input_price": 2e-6,
                                    "output_price": 8e-6,
                                },
                            },
                            *[
                                {"name": f"gpt-extra-{i}", "platform": "openai", "pricing": {"input_price": 1e-6, "output_price": 2e-6}}
                                for i in range(6)
                            ],
                        ],
                    },
                ]
            }
        }

    async def get_dashboard_stats(self):
        return {
            "data": {
                "normal_accounts": 48,
                "error_accounts": 1,
                "overload_accounts": 0,
                "ratelimit_accounts": 2,
                "rpm": 120,
                "today_requests": 9500,
                "average_duration_ms": 640,
            }
        }

    async def get_ops_overview(self):
        return {"data": {"health_score": 96}}

    async def get_ops_latency(self):
        return {"data": {"total_requests": 500}}

    async def get_users_ranking(self, **kwargs):
        return {
            "data": {
                "ranking": [
                    {"user_id": 10, "email": "alice_secret@example.com", "actual_cost": 12.34, "tokens": 2_500_000, "requests": 42}
                ]
            }
        }

    async def get_dashboard_models(self, **kwargs):
        return {
            "data": {
                "models": [
                    {"model": "gpt-5.6-luna", "requests": 320, "total_tokens": 5_400_000, "actual_cost": 1.25},
                    {"model": "claude-opus-4-6", "requests": 110, "total_tokens": 1_800_000, "actual_cost": 4.5},
                ]
            }
        }

    async def list_announcements(self, **kwargs):
        return {
            "data": {
                "items": [
                    {"id": 1, "title": "系统维护完成", "content": "<p>全线节点已恢复稳定。</p>", "status": "active"},
                    {"id": 2, "title": "过期公告", "content": "不应显示", "status": "archived"},
                ]
            }
        }


class FakeNewApiQueries:
    async def get_pricing(self):
        return {
            "group_ratio": {"pro": 3, "plus": 2},
            "vendors": [{"id": 2, "name": "OpenAI"}],
            "data": [
                {
                    "model_name": "gpt-6-luna",
                    "vendor_id": 2,
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'tier("base", p * 0.5 + c * 1.2 + cr * 0.1)',
                    "enable_groups": ["pro", "plus"],
                },
                {
                    "model_name": "gpt-legacy",
                    "vendor_id": 2,
                    "quota_type": 0,
                    "model_ratio": 2.5,
                    "completion_ratio": 4.0,
                    "enable_groups": ["plus"],
                },
                {
                    "model_name": "claude-sonnet-4",
                    "vendor_id": 2,
                    "quota_type": 1,
                    "model_price": 0.05,
                    "enable_groups": ["pro"],
                },
            ],
        }

    async def list_channels(self, **kwargs):
        return {
            "data": {
                "items": [
                    {"id": 1, "name": "主线路A", "status": 1, "group": "pro", "response_time": 420, "key": "sk-secret-key-should-never-appear"},
                    {"id": 2, "name": "备用线路B", "status": 2, "group": "plus", "response_time": 0, "key": "sk-secret-key-2"},
                ]
            }
        }

    async def get_rankings_users(self, *, period="today", sort="tokens", limit=10):
        return {
            "data": {
                "users": [
                    {
                        "user_id": 88,
                        "username": "bob@qq.com",
                        "display_name": "bob@qq.com",
                        "total_tokens": 3_400_000,
                        "call_count": 77,
                        "total_quota": 1_500_000,
                    }
                ]
            }
        }

    async def get_quota_per_unit(self):
        return 500_000

    async def get_raw_models(self):
        return {"data": [{"id": "gpt-6-luna"}, {"id": "deepseek-v3.2-onlyraw"}, {"id": "qwen-max-raw"}]}

    async def get_rankings_models(self, *, period="today", limit=10):
        return {
            "data": {
                "models": [
                    {"model_name": "deepseek-v3.2", "call_count": 450, "total_tokens": 9_000_000, "total_quota": 1_250_000},
                ]
            }
        }

    async def get_notice(self):
            return {"data": "<div>站点B计划维护公告</div>"}


class BrandingAndSiteQueriesTests(unittest.IsolatedAsyncioTestCase):
    def test_branding_helpers_and_help_menu_rbac(self) -> None:
        self.assertEqual(resolve_site_alias("站点A"), SITE_FUHUAYUN)
        self.assertEqual(resolve_site_alias("sub2api"), SITE_FUHUAYUN)
        self.assertEqual(resolve_site_alias("站点B"), SITE_HAINA)
        self.assertEqual(resolve_site_alias("New-Api"), SITE_HAINA)
        self.assertEqual(format_usd(0.25), "0.25 USD")
        self.assertEqual(format_tokens(1_250_000), "1.25M")
        self.assertEqual(mask_email("abcdefg@qq.com"), "abc****fg@qq.com")
        self.assertEqual(mask_code("1234567890abcdef"), "1234****cdef")
        self.assertNotIn("**", sanitize_wechat_text("### **标题**\n- `条目`"))

        public_help = render_help_menu(is_privileged=False, is_group=False, custom_commands=["站点官网"])
        self.assertIn("站点A", public_help)
        self.assertIn("站点B", public_help)
        self.assertIn("站点官网", public_help)
        self.assertNotIn("/活动配置", public_help)
        self.assertNotIn("**", public_help)
        self.assertNotIn("```", public_help)

        owner_help = render_help_menu(is_privileged=True, is_group=False)
        self.assertIn("主人运维与管理", owner_help)
        self.assertIn("/活动配置", owner_help)

        group_owner_help = render_help_menu(is_privileged=True, is_group=True)
        self.assertNotIn("/活动配置", group_owner_help)

    async def test_price_query_pagination_followups_and_partial_failure(self) -> None:
        now_t = [1000.0]
        sub2 = FakeSub2Queries()
        newapi = FakeNewApiQueries()
        svc = SiteQueryService(
            sub2_client_getter=lambda: sub2,
            newapi_client_getter=lambda: newapi,
            clock=lambda: now_t[0],
            followup_ttl=600.0,
        )

        # Page 1 covers both sites, sorted by relevance.
        page1 = await svc.query_model_price("actor1", "gpt", page=1)
        self.assertIn("站点A", page1)
        self.assertIn("站点B", page1)
        self.assertIn("第 1/2 页", page1)
        self.assertIn("gpt-6-luna", page1)
        self.assertIn("输入 0.50 USD/1M", page1)
        self.assertNotIn("**", page1)

        # Follow-up 下一页 -> 第 2 页 -> 上一页 -> 换成 claude
        page2 = await svc.handle_followup("actor1", "下一页")
        self.assertIsNotNone(page2)
        self.assertIn("第 2/2 页", page2)

        switched = await svc.handle_followup("actor1", "换成 claude")
        self.assertIsNotNone(switched)
        self.assertIn("claude-sonnet-4", switched)
        self.assertIn("按次计费 0.05 USD/次", switched)

        # Expiration > 600s returns None
        now_t[0] += 601.0
        self.assertIsNone(await svc.handle_followup("actor1", "下一页"))

        # Graceful partial fallback when Sub2API fails
        sub2.fail_plaza = True
        degraded = await svc.query_model_price("actor1", "gpt-legacy", page=1)
        self.assertIn("站点A价格拉取失败", degraded)
        self.assertIn("gpt-legacy", degraded)
        self.assertIn("输入 5.00 USD/1M", degraded)

    async def test_channel_status_and_rankings_redact_secrets_and_mask_emails(self) -> None:
        sub2 = FakeSub2Queries()
        newapi = FakeNewApiQueries()
        svc = SiteQueryService(
            sub2_client_getter=lambda: sub2,
            newapi_client_getter=lambda: newapi,
        )
        ch_text = await svc.query_channel_status("actor1", page=1)
        self.assertIn("站点A | 上游调度总览", ch_text)
        self.assertIn("健康评分：96", ch_text)
        self.assertIn("站点B | 主线路A", ch_text)
        self.assertIn("站点B | 备用线路B", ch_text)
        self.assertNotIn("sk-secret-key", ch_text)

        rank_text = await svc.query_today_ranking()
        self.assertIn("站点A消费榜 Top 10", rank_text)
        self.assertIn("站点B Token 榜 Top 10", rank_text)
        self.assertIn("站点B消费榜 Top 10", rank_text)
        self.assertNotIn("alice_secret@example.com", rank_text)
        self.assertNotIn("bob@qq.com", rank_text)
        self.assertIn("ali****et@example.com", rank_text)

    async def test_main_deterministic_router_stops_matched_and_ignores_normal_chat(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        secret_file = Path(tmp.name) / "api_ops.json"
        secret_file.write_text(
            json.dumps(
                {
                    "sub2api": {"base_url": "https://sub2.example.com", "read_key": "sk-read-123456"},
                    "newapi": {"base_url": "https://newapi.example.com", "admin_token": "tok-123456", "user_id": "4"},
                    "owner_wxids": ["wxid_owner_1"],
                }
            ),
            encoding="utf-8",
        )
        old_data = os.environ.get("API_OPS_DATA_DIR")
        old_sec = os.environ.get("API_OPS_SECRET_FILE")
        os.environ["API_OPS_DATA_DIR"] = str(Path(tmp.name) / "data")
        os.environ["API_OPS_SECRET_FILE"] = str(secret_file)
        try:
            plugin = Main(context=FakeContext(), config={"owner_wxids": ["wxid_owner_1"]})
            await plugin.initialize()
            try:
                ev_help = FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", message_str="帮助")
                out = [m async for m in plugin.on_qqbot_message(ev_help)]
                self.assertEqual(len(out), 1)
                self.assertTrue(getattr(ev_help, "_stopped", False))
                self.assertIn("双站助手指令菜单", out[0])

                ev_chat = FakeEvent(platform="wechat_desktop", sender_id="wxid_friend", message_str="你好，今天过得怎么样？")
                out_chat = [m async for m in plugin.on_qqbot_message(ev_chat)]
                self.assertEqual(out_chat, [])
                self.assertFalse(getattr(ev_chat, "_stopped", False))
            finally:
                await plugin.terminate()
        finally:
            if old_data is None:
                os.environ.pop("API_OPS_DATA_DIR", None)
            else:
                os.environ["API_OPS_DATA_DIR"] = old_data
            if old_sec is None:
                os.environ.pop("API_OPS_SECRET_FILE", None)
            else:
                os.environ["API_OPS_SECRET_FILE"] = old_sec

    async def test_async_resource_cache_single_flight_retry_and_stale_fallback(self) -> None:
        now = [100.0]
        cache = AsyncResourceCache(clock=lambda: now[0], retry_delay=0.0)
        calls = 0

        async def fetch_ok():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return {"count": calls}

        # 10 concurrent misses coalesce into 1 upstream call (single-flight)
        results = await asyncio.gather(
            *[cache.get_or_fetch("k1", fetch_ok, ttl_seconds=30.0) for _ in range(10)]
        )
        self.assertEqual(calls, 1)
        self.assertEqual({r.value["count"] for r in results}, {1})

        # Fresh hit within TTL does not call upstream
        hit = await cache.get_or_fetch("k1", fetch_ok, ttl_seconds=30.0)
        self.assertTrue(hit.from_cache)
        self.assertFalse(hit.is_stale)
        self.assertEqual(calls, 1)

        # force_refresh bypasses fresh entry
        refreshed = await cache.get_or_fetch("k1", fetch_ok, ttl_seconds=30.0, force_refresh=True)
        self.assertFalse(refreshed.from_cache)
        self.assertEqual(calls, 2)

        # Transient 502 retries once and succeeds; non-retryable 400 fails immediately and falls back to stale
        now[0] += 40.0
        transient_attempts = 0

        async def fetch_flaky():
            nonlocal transient_attempts
            transient_attempts += 1
            if transient_attempts == 1:
                raise RuntimeError("HTTP 502 Bad Gateway")
            return {"count": 99}

        recovered = await cache.get_or_fetch("k1", fetch_flaky, ttl_seconds=30.0, stale_ttl_seconds=300.0)
        self.assertEqual(transient_attempts, 2)
        self.assertEqual(recovered.value["count"], 99)

        now[0] += 40.0
        bad_attempts = 0

        class CircuitOpenError(Exception):
            pass

        async def fetch_circuit_open():
            nonlocal bad_attempts
            bad_attempts += 1
            raise CircuitOpenError("circuit open")

        stale_res = await cache.get_or_fetch("k1", fetch_circuit_open, ttl_seconds=30.0, stale_ttl_seconds=300.0)
        self.assertEqual(bad_attempts, 1)  # Never retried non-transient CircuitOpenError
        self.assertTrue(stale_res.from_cache)
        self.assertTrue(stale_res.is_stale)
        self.assertEqual(stale_res.value["count"], 99)

    async def test_sub2_luna_pricing_intervals_user_rates_models_hot_and_announcements(self) -> None:
        self.assertEqual(format_usd_precise(0.006), "0.0060 USD")
        self.assertEqual(format_usd_precise(0.05), "0.05 USD")
        self.assertEqual(format_duration_ms(640), "640 ms")
        self.assertEqual(format_duration_ms(2450), "2.45s")

        self.assertEqual(_normalize_qqbot_input("价格gpt-5"), "价格 gpt-5")
        self.assertEqual(_normalize_qqbot_input("绑定站点A alice@example.com"), "绑定 站点A alice@example.com")
        self.assertEqual(_normalize_qqbot_input("查余额？"), "我的余额")
        self.assertEqual(_normalize_qqbot_input("查订阅"), "我的订阅")
        # Long natural prose must NOT be hijacked
        self.assertEqual(_normalize_qqbot_input("今天你们价格为什么这么优惠呀？"), "今天你们价格为什么这么优惠呀？")

        class LunaSub2(FakeSub2Queries):
            async def get_model_plaza(self):
                return {
                    "data": {
                        "groups": [
                            {
                                "id": 1,
                                "name": "公益模型分组-free",
                                "platform": "openai",
                                "rate_multiplier": 0.001,
                                "peak_rate_enabled": False,
                                "models": [
                                    {
                                        "name": "gpt-5.6-luna",
                                        "platform": "openai",
                                        "pricing": {"billing_mode": "per_request", "input_price": None, "per_request_price": 0},
                                        "official_pricing": {
                                            "input_price": 2e-6,
                                            "output_price": 1.2e-5,
                                            "intervals": [
                                                {"min_tokens": 0, "max_tokens": 272000, "tier_label": "≤272K", "input_price": 2e-6, "output_price": 1.2e-5},
                                                {"min_tokens": 272001, "max_tokens": None, "tier_label": ">272K", "input_price": 4e-6, "output_price": 1.8e-5},
                                            ],
                                        },
                                    }
                                ],
                            },
                            {
                                "id": 2,
                                "name": "高速分组",
                                "platform": "openai",
                                "rate_multiplier": 0.1,
                                "peak_rate_enabled": False,
                                "models": [
                                    {
                                        "name": "gpt-5.6-luna",
                                        "platform": "openai",
                                        "pricing": {"billing_mode": "token", "input_price": 2e-6, "output_price": 1.2e-5},
                                        "official_pricing": {
                                            "intervals": [
                                                {"min_tokens": 0, "max_tokens": 272000, "tier_label": "≤272K", "input_price": 2e-6, "output_price": 1.2e-5},
                                                {"min_tokens": 272001, "max_tokens": None, "tier_label": ">272K", "input_price": 4e-6, "output_price": 1.8e-5},
                                            ],
                                        },
                                    }
                                ],
                            },
                        ]
                    }
                }

        svc = SiteQueryService(sub2_client_getter=lambda: LunaSub2(), newapi_client_getter=lambda: FakeNewApiQueries())
        luna_out = await svc.query_model_price(
            "actor_luna",
            "gpt-5.6-luna",
            user_group_rates={"2": 0.08},
        )
        self.assertIn("专属最低折后：输入 0.16 USD/1M", luna_out)
        self.assertIn("≤272K", luna_out)
        self.assertIn(">272K", luna_out)
        self.assertIn("公益体验：公益模型分组-free（0 USD/次）", luna_out)
        self.assertIn("专属 0.08x", luna_out)
        self.assertNotIn("输入 0.00 USD/1M", luna_out)

        # Raw /api/models fallback surfaces deepseek-v3.2-onlyraw even when absent from /api/pricing
        raw_price = await svc.query_model_price("actor_luna", "onlyraw")
        self.assertIn("deepseek-v3.2-onlyraw", raw_price)
        self.assertIn("已上线可用", raw_price)

        models_out = await svc.query_available_models("actor_luna", "raw", page=1)
        self.assertIn("可用模型目录（搜索：raw）", models_out)
        self.assertIn("deepseek-v3.2-onlyraw", models_out)
        self.assertIn("qwen-max-raw", models_out)

        hot_out = await svc.query_hot_models()
        self.assertIn("站点A热门模型 Top 10", hot_out)
        self.assertIn("gpt-5.6-luna", hot_out)
        self.assertIn("站点B热门模型 Top 10", hot_out)
        self.assertIn("deepseek-v3.2", hot_out)

        ann_out = await svc.query_announcements()
        self.assertIn("系统维护完成", ann_out)
        self.assertNotIn("过期公告", ann_out)
        self.assertIn("站点B计划维护公告", ann_out)

    async def test_group_at_and_quote_wrapper_deterministic_routing(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        secret_file = Path(tmp.name) / "api_ops.json"
        secret_file.write_text(
            json.dumps(
                {
                    "sub2api": {"base_url": "https://sub2.example.com", "read_key": "sk-read-123456"},
                    "newapi": {"base_url": "https://newapi.example.com", "admin_token": "tok-123456", "user_id": "4"},
                    "owner_wxids": ["wxid_owner_1"],
                }
            ),
            encoding="utf-8",
        )
        old_data, old_sec = os.environ.get("API_OPS_DATA_DIR"), os.environ.get("API_OPS_SECRET_FILE")
        os.environ["API_OPS_DATA_DIR"] = str(Path(tmp.name) / "data")
        os.environ["API_OPS_SECRET_FILE"] = str(secret_file)
        try:
            plugin = Main(context=FakeContext(), config={"owner_wxids": ["wxid_owner_1"]})
            await plugin.initialize()
            try:
                # Group @mention with thin space (\u2005) triggers deterministic help menu cleanly
                ev_at = FakeEvent(
                    platform="wechat_desktop",
                    sender_id="wxid_member",
                    group_id="room1@chatroom",
                    message_str="@示例机器人\u2005帮助",
                )
                out_at = [m async for m in plugin.on_qqbot_message(ev_at)]
                self.assertEqual(len(out_at), 1)
                self.assertTrue(getattr(ev_at, "_stopped", False))
                self.assertIn("双站助手指令菜单", out_at[0])
                self.assertNotIn("/活动配置", out_at[0])

                # Quoted wrapper + command triggers seeded/custom or builtin command cleanly
                plugin._get_custom_cmds().set_command("官网", "官方网址：https://site-a.example.com")
                ev_quote_cmd = FakeEvent(
                    platform="wechat_desktop",
                    sender_id="wxid_member",
                    message_str="[引用消息 | 发送者: 小明 | 内容: 地址在哪]\n官网",
                )
                out_qc = [m async for m in plugin.on_qqbot_message(ev_quote_cmd)]
                self.assertEqual(len(out_qc), 1)
                self.assertTrue(getattr(ev_quote_cmd, "_stopped", False))
                self.assertIn("https://site-a.example.com", out_qc[0])

                # Quoted normal prose still passes through to LLM untouched
                ev_quote_chat = FakeEvent(
                    platform="wechat_desktop",
                    sender_id="wxid_member",
                    message_str="[引用消息 | 发送者: 小明 | 内容: 429 Too Many Requests]\n帮我看看这段报错怎么回事？",
                )
                out_qchat = [m async for m in plugin.on_qqbot_message(ev_quote_chat)]
                self.assertEqual(out_qchat, [])
                self.assertFalse(getattr(ev_quote_chat, "_stopped", False))
            finally:
                await plugin.terminate()
        finally:
            if old_data is None:
                os.environ.pop("API_OPS_DATA_DIR", None)
            else:
                os.environ["API_OPS_DATA_DIR"] = old_data
            if old_sec is None:
                os.environ.pop("API_OPS_SECRET_FILE", None)
            else:
                os.environ["API_OPS_SECRET_FILE"] = old_sec


if __name__ == "__main__":
    unittest.main()
