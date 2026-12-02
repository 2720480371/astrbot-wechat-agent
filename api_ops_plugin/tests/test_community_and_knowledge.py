from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from _stubs import (
    FakeContext,
    FakeEvent,
    FakeFunctionTool,
    FakeProviderRequest,
    FakeToolSet,
    install_astrbot_stubs,
)

install_astrbot_stubs()

from activity_engine import ActivityEngine  # noqa: E402
from branding import SITE_FUHUAYUN, SITE_HAINA  # noqa: E402
from community_store import CommunityStore  # noqa: E402
from knowledge_and_commands import (  # noqa: E402
    CustomCommandStore,
    MAX_KNOWLEDGE_ENTRIES,
    SiteKnowledgeStore,
)
from main import Main  # noqa: E402
from security import classify_actor  # noqa: E402
from watchdog import ApiOpsWatchdog  # noqa: E402


class FakeFixedRng:
    def __init__(self, uniform_val: float = 0.1) -> None:
        self.uniform_val = uniform_val

    def uniform(self, a: float, b: float) -> float:
        return min(max(self.uniform_val, a), b)


class MockSub2Client:
    def __init__(self) -> None:
        self.users = {
            "101": {"id": 101, "email": "alice@example.com", "username": "alice", "balance": 12.5, "frozen_balance": 0.0, "total_recharged": 25.0},
            "102": {"id": 102, "email": "bob@example.com", "username": "bob", "balance": 1.0, "frozen_balance": 0.0, "total_recharged": 0.0},
        }
        self.credits: list[dict] = []
        self.adjustments: list[dict] = []
        self.group_rate = 0.2

    async def health_check(self):
        return {"status": "ok"}

    async def find_user_by_email(self, email: str):
        for u in self.users.values():
            if u["email"].lower() == email.lower():
                return dict(u)
        return None

    async def get_user_by_id(self, user_id):
        return {"data": dict(self.users[str(user_id)])}

    async def get_user_usage(self, user_id, *, period="today"):
        return {"data": {"total_requests": 15, "total_tokens": 120000, "total_cost": 1.25, "avg_duration_ms": 480}}

    async def get_user_balance_history(self, user_id, **kwargs):
        return {"data": {"items": [{"type": "affiliate_balance", "value": 0.8}]}}

    async def list_promo_codes(self, **kwargs):
        return {"data": {"items": [{"code": "VIP888PROMO", "bonus_amount": 5, "min_amount": 20, "expires_at": "2026-12-31"}]}}

    async def get_users_ranking(self, **kwargs):
        return {"data": {"ranking": [{"user_id": 101, "email": "alice@example.com", "actual_cost": 1.25, "tokens": 120000, "requests": 15}]}}

    async def credit_user_balance(self, user_id, amount_usd, *, notes, idempotency_key):
        self.credits.append({"user_id": str(user_id), "amount_usd": amount_usd, "notes": notes, "key": idempotency_key})
        self.users[str(user_id)]["balance"] += float(amount_usd)
        return {"ok": True}

    async def adjust_user_balance(self, user_id, amount_usd, *, operation, notes, idempotency_key):
        self.adjustments.append({"user_id": str(user_id), "amount_usd": amount_usd, "op": operation, "key": idempotency_key})
        if operation == "add":
            self.users[str(user_id)]["balance"] += float(amount_usd)
        else:
            self.users[str(user_id)]["balance"] -= float(amount_usd)
        return {"ok": True}

    async def get_model_plaza(self):
        return {"data": {"groups": [{"id": 1, "name": "VIP", "rate_multiplier": self.group_rate, "peak_rate_enabled": False, "peak_rate_multiplier": 1.0, "models": []}]}}

    async def get_user_subscriptions(self, user_id):
        return {
            "data": [
                {
                    "group_id": 1,
                    "group": {"name": "VIP月卡"},
                    "status": "active",
                    "daily_usage_usd": 0.45,
                    "monthly_usage_usd": 3.20,
                    "expires_at": "2026-12-31T23:59:59Z",
                }
            ]
        }

    async def get_user_platform_quotas(self, user_id):
        return {
            "data": {
                "platform_quotas": [
                    {"platform": "openai", "daily_limit_usd": 10.0, "monthly_limit_usd": None},
                ]
            }
        }

    async def get_ops_account_availability(self):
        return {
            "data": {
                "account": {
                    "1": {"account_id": 1, "account_name": "主号-OpenAI", "is_available": True, "status": "active"},
                    "2": {"account_id": 2, "account_name": "限流号-Claude", "is_available": False, "is_rate_limited": True, "status": "active"},
                }
            }
        }

    async def get_dashboard_groups(self, **kwargs):
        return {"data": {"groups": [{"group_id": 1, "group_name": "VIP", "requests": 240, "actual_cost": 4.2}]}}

    async def get_dashboard_models(self, **kwargs):
        return {"data": {"models": [{"model": "gpt-6.2-sol", "requests": 300, "actual_cost": 5.5}]}}

    async def get_dashboard_stats(self):
        return {"data": {"today_requests": 500, "today_actual_cost": 12.34, "average_duration_ms": 620}}

    async def get_ops_overview(self):
        return {
            "data": {
                "health_score": 98,
                "system_metrics": {"cpu_usage_percent": 15.2, "memory_used_mb": 420, "memory_total_mb": 2048},
            }
        }


class MockNewApiClient:
    def __init__(self) -> None:
        self.users = {
            "201": {
                "id": 201,
                "email": "alice@example.com",
                "username": "alice_n",
                "quota": 2_500_000,
                "used_quota": 500_000,
                "request_count": 30,
                "group": "pro",
                "aff_code": "AL88",
                "aff_count": 3,
                "aff_quota": 250_000,
                "aff_history_quota": 1_000_000,
            }
        }
        self.redemptions: list[dict] = []
        self.channel_status = 1

    async def health_check(self):
        return {"success": True}

    async def get_quota_per_unit(self):
        return 500_000

    async def find_user_by_email(self, email: str):
        for u in self.users.values():
            if u["email"].lower() == email.lower():
                return dict(u)
        return None

    async def get_user_by_id(self, user_id):
        return {"data": dict(self.users[str(user_id)])}

    async def get_user_log_stat(self, **kwargs):
        return {"data": {"quota": 600_000}}

    async def get_user_logs(self, **kwargs):
        return {"data": {"total": 2, "items": [{"model_name": "gpt-6-luna", "prompt_tokens": 1000, "completion_tokens": 500, "quota": 600_000}]}}

    async def create_redemption_code(self, *, name, quota, count=1, expired_time=0):
        codes: list[str] = []
        base = len(self.redemptions) * 10
        for idx in range(max(1, int(count))):
            codes.append(f"redemp_{base + idx + 1}_secretcode")
        self.redemptions.append({"name": name, "quota": quota, "count": count, "codes": codes})
        return {"success": True, "data": codes}

    async def list_channels(self, **kwargs):
        return {"data": {"items": [{"id": 7, "name": "专线7", "status": self.channel_status}]}}

    async def get_global_log_stat(self, **kwargs):
        return {"data": {"quota": 1_250_000, "rpm": 12, "tpm": 85_000}}

    async def get_rankings_models(self, **kwargs):
        return {"data": {"models": [{"model_name": "deepseek-v3.2", "call_count": 120, "total_quota": 500_000}]}}

    async def get_pricing(self):
        return {"data": [{"model_name": "gpt-6-luna", "quota_type": 0, "model_ratio": 1.0, "model_price": 0, "completion_ratio": 2.0, "billing_expr": ""}]}


class CommunityAndKnowledgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = CommunityStore(self.tmp_path / "community.db")
        self.kb = SiteKnowledgeStore(self.store.conn)
        self.cmds = CustomCommandStore(self.store.conn)
        self.sub2 = MockSub2Client()
        self.newapi = MockNewApiClient()
        self.rng = FakeFixedRng(0.1)
        self.engine = ActivityEngine(
            store=self.store,
            knowledge=self.kb,
            custom_commands=self.cmds,
            sub2_client_getter=lambda: self.sub2,
            newapi_client_getter=lambda: self.newapi,
            rng=self.rng,
        )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _actor(self, wxid: str = "wxid_u1", *, group_id: str = "", owner: bool = False):
        return classify_actor(
            FakeEvent(platform="wechat_desktop", sender_id=wxid, group_id=group_id),
            owner_wxids={"wxid_owner"} if owner or wxid == "wxid_owner" else set(),
        )

    def test_knowledge_and_custom_command_limits_and_collision(self) -> None:
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.cmds.set_command("价格", "不允许覆盖内置命令")
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.cmds.set_command("/签到", "冲突")

        cmd = self.cmds.set_command("官网", "站点A与站点B官网请见置顶公告！")
        self.assertEqual(cmd.command, "官网")
        self.assertEqual(self.cmds.match("/官网"), "站点A与站点B官网请见置顶公告！")
        self.assertIsNone(self.cmds.match("不存在"))

        for i in range(MAX_KNOWLEDGE_ENTRIES):
            self.kb.add_entry(title=f"规则{i}", keywords=f"充值{i},费率", content=f"详细说明内容第{i}条")
        with self.assertRaisesRegex(ValueError, "上限"):
            self.kb.add_entry(title="第41条", content="超出条目上限")

        hits = self.kb.match_top("充值 费率 规则2", limit=3)
        self.assertEqual(len(hits), 3)
        self.assertEqual(hits[0].title, "规则2")

    async def test_on_llm_request_preserves_prompt_when_kb_empty_and_injects_on_match(self) -> None:
        secret_file = self.tmp_path / "api_ops.json"
        secret_file.write_text(
            json.dumps(
                {
                    "sub2api": {"base_url": "https://sub2.example.com", "read_key": "sk-read-secret"},
                    "newapi": {"base_url": "https://newapi.example.com", "admin_token": "tok-secret", "user_id": "4"},
                    "owner_wxids": ["wxid_owner"],
                }
            ),
            encoding="utf-8",
        )
        old_data, old_sec = os.environ.get("API_OPS_DATA_DIR"), os.environ.get("API_OPS_SECRET_FILE")
        os.environ["API_OPS_DATA_DIR"] = str(self.tmp_path / "plugin_data")
        os.environ["API_OPS_SECRET_FILE"] = str(secret_file)
        try:
            plugin = Main(context=FakeContext(), config={"owner_wxids": ["wxid_owner"]})
            await plugin.initialize()
            try:
                req_empty = FakeProviderRequest(func_tool=FakeToolSet(["api_ops_public_status"]), system_prompt="原提示词")
                await plugin.on_llm_request(
                    FakeEvent(platform="wechat_desktop", sender_id="wxid_owner", message_str="怎么充值"),
                    req_empty,
                )
                self.assertEqual(req_empty.system_prompt, "原提示词")

                plugin._get_knowledge().add_entry(title="充值指南", keywords="充值,支付宝", content="官网个人中心支持扫码充值。")
                req_hit = FakeProviderRequest(func_tool=FakeToolSet(["api_ops_public_status"]), system_prompt="原提示词")
                await plugin.on_llm_request(
                    FakeEvent(platform="wechat_desktop", sender_id="wxid_owner", message_str="请问怎么充值？"),
                    req_hit,
                )
                self.assertIn("原提示词", req_hit.system_prompt)
                self.assertIn("【站点知识参考", req_hit.system_prompt)
                self.assertIn("官网个人中心支持扫码充值", req_hit.system_prompt)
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

    async def test_binding_uniqueness_approval_balance_and_usage(self) -> None:
        user1 = self._actor("wxid_u1")
        user2 = self._actor("wxid_u2")
        owner = self._actor("wxid_owner", owner=True)

        # Public user binding defaults to owner_approve pending code
        pending_msg = await self.engine.handle_bind(user1, ["alice@example.com"])
        self.assertIn("确认码：", pending_msg)
        # Before approval, balance denies access
        self.assertIn("尚未绑定", await self.engine.handle_balance(user1, []))

        pending_rows = self.store.list_all_bindings(status="pending")
        self.assertEqual(len(pending_rows), 2)
        for row in pending_rows:
            approve_out = await self.engine.admin_bindings(["通过", row["verify_code"]])
            self.assertIn("已通过绑定", approve_out)

        # Prevent second wxid from stealing alice's already active account!
        steal_msg = await self.engine.handle_bind(user2, ["alice@example.com"])
        self.assertIn("已被其他微信绑定", steal_msg)

        bal = await self.engine.handle_balance(user1, [])
        self.assertIn("站点A", bal)
        self.assertIn("站点B", bal)
        self.assertIn("12.50 USD", bal)
        self.assertIn("5.00 USD", bal)

        usage = await self.engine.handle_today_usage(user1, [])
        self.assertIn("1.25 USD", usage)
        self.assertIn("1.20 USD", usage)
        self.assertIn("gpt-6-luna", usage)

        # Owner binds instantly without approval step
        owner_bind = await self.engine.handle_bind(owner, ["站点A", "bob@example.com"])
        self.assertIn("绑定成功", owner_bind)

    async def test_checkin_budget_cap_lottery_pity_and_group_masking(self) -> None:
        self.store.update_setting("binding_mode", "instant")
        user_dm = self._actor("wxid_u1")
        user_grp = self._actor("wxid_u1", group_id="room1@chatroom")
        await self.engine.handle_bind(user_dm, ["alice@example.com"])

        # Daily check-in on site A credits balance and growth milestones.
        res_chk = await self.engine.handle_checkin(user_dm, ["站点A"])
        self.assertIn("站点A签到成功", res_chk)
        self.assertIn("0.10 USD", res_chk)
        self.assertIn("达成成长任务", res_chk)
        self.assertGreaterEqual(len(self.sub2.credits), 2)

        # Double checkin rejected on same day
        res_dup = await self.engine.handle_checkin(user_dm, ["站点A"])
        self.assertIn("已经", res_dup)

        # Recharge 25 USD + 10.0/draw -> 2 extra draws + 1 daily free = 3 draws available
        cnt_msg = await self.engine.handle_lottery_count(user_dm, ["站点A"])
        self.assertIn("今日免费剩余：1 次", cnt_msg)
        self.assertIn("额外/充值赠送剩余：2 次", cnt_msg)

        # Set tight remaining budget -> budget exceeded rolls back batch cleanly without losing draws!
        self.store.update_setting("daily_hard_budget_usd", 0.30)
        # Set rng so it hits 0.50 grand prize (over remaining budget)
        self.rng.uniform_val = 97.0
        # Configure deterministic 2-prize lottery to test budget exceeded rollback
        self.store.update_setting(
            "lottery_prizes",
            [{"id": "p1", "name": "大红包", "kind": "balance", "amount_usd": 1.00, "weight": 100, "is_grand_prize": True}],
        )
        over_msg = await self.engine.handle_lottery(user_dm, ["1", "站点A"])
        self.assertIn("预算已达上限", over_msg)
        # Verify draws STILL 3 after rollback!
        cnt_after = await self.engine.handle_lottery_count(user_dm, ["站点A"])
        self.assertIn("当前总可用次数：3 次", cnt_after)

        # Restore budget and test site B redemption codes with group masking.
        self.store.update_setting("daily_hard_budget_usd", 50.0)
        self.store.update_setting(
            "lottery_prizes",
            [{"id": "p1", "name": "必中红包", "kind": "balance", "amount_usd": 0.20, "weight": 100, "is_grand_prize": True}],
        )
        grp_win = await self.engine.handle_lottery(user_grp, ["1", "站点B"])
        self.assertIn("兑换码（已隐藏", grp_win)
        self.assertNotIn("redemp_1_secretcode", grp_win)

        # In private chat, 我的奖励 reveals full code!
        my_rew = await self.engine.handle_my_rewards(user_dm, [])
        self.assertIn("redemp_1_secretcode", my_rew)

    async def test_transfers_reports_templates_and_group_policies(self) -> None:
        self.store.update_setting("binding_mode", "instant")
        u1 = self._actor("wxid_u1")
        u2 = self._actor("wxid_u2")
        await self.engine.handle_bind(u1, ["站点A", "alice@example.com"])
        await self.engine.handle_bind(u2, ["站点A", "bob@example.com"])

        # Disabled by default
        self.assertIn("未开启好友余额转账", await self.engine.handle_transfer_request(u1, ["2", "bob@example.com"]))

        # Enable via admin command
        self.assertIn("已开启", self.engine.admin_activity_config(["转账", "开"]))
        req_msg = await self.engine.handle_transfer_request(u1, ["2.0", "bob@example.com"])
        self.assertIn("请确认站点A余额转账", req_msg)
        code = [line.split("确认转账 ")[1].strip() for line in req_msg.splitlines() if "确认转账 " in line][0]

        # Another user cannot confirm u1's transfer
        self.assertIn("无权确认", await self.engine.handle_transfer_confirm(u2, [code]))

        # Sender confirms -> debit + credit executed
        ok_msg = await self.engine.handle_transfer_confirm(u1, [code])
        self.assertIn("转账成功", ok_msg)
        self.assertAlmostEqual(self.sub2.users["101"]["balance"], 10.5, places=4)
        self.assertAlmostEqual(self.sub2.users["102"]["balance"], 3.0, places=4)

        # Group policy disabling blocks group checkin cleanly
        self.assertIn("已设置群", self.engine.admin_group_policy(["room_off@chatroom", "活动", "关"]))
        u1_off = self._actor("wxid_u1", group_id="room_off@chatroom")
        self.assertIn("未开启活动奖励", await self.engine.handle_checkin(u1_off, ["站点A"]))

        # Template + report check
        self.assertIn("已应用「轻量」", self.engine.admin_activity_config(["模板", "轻量", "0.8"]))
        await self.engine.handle_bind(u1, ["站点B", "alice@example.com"])
        await self.engine.handle_checkin(u1, ["站点B"])
        rep = self.engine.admin_reward_report(["今天"])
        self.assertIn("活动奖励报表", rep)
        self.assertIn("站点B兑换码发放：3 个", rep)

    async def test_upgraded_watchdog_quiet_hours_confirm_and_diff_patrol(self) -> None:
        ctx = FakeContext()
        sub2 = MockSub2Client()
        newapi = MockNewApiClient()
        now_bj = [datetime(2026, 12, 2, 14, 0, tzinfo=timezone(timedelta(hours=8)))]

        wd = ApiOpsWatchdog(
            ctx,
            sub2_client=sub2,
            newapi_client=newapi,
            enabled=True,
            confirm_failures=2,
            quiet_hours_start=23,
            quiet_hours_end=8,
            diff_notify_enabled=True,
            alert_session="wechat_desktop:FriendMessage:wxid_owner",
            now_bj_fn=lambda: now_bj[0],
        )

        # Tick 1: establishes diff baseline silently (0 alerts)
        r1 = await wd.run_once()
        self.assertEqual(r1["alerts_sent"], 0)

        # Simulate a site A rate change and a site B channel disable.
        sub2.group_rate = 0.35
        newapi.channel_status = 2
        r2 = await wd.run_once()
        self.assertEqual(r2["alerts_sent"], 2)
        alert_txt = ctx.sent_messages[0][1].text_content()
        self.assertIn("站点A倍率变动", alert_txt)
        self.assertIn("站点B渠道状态变动", alert_txt)

        # Quiet hours (02:00 BJ) suppresses alerts
        now_bj[0] = datetime(2026, 12, 2, 2, 0, tzinfo=timezone(timedelta(hours=8)))
        sub2.group_rate = 0.5
        r3 = await wd.run_once()
        self.assertTrue(r3["quiet_hours"])
        self.assertEqual(r3["alerts_sent"], 0)

    async def test_subscriptions_batched_newapi_lottery_and_admin_diagnostics(self) -> None:
        self.store.update_setting("binding_mode", "instant")
        u1 = self._actor("wxid_u1")

        # Unbound subscription request asks the user to bind site A.
        self.assertIn("绑定 站点A", await self.engine.handle_my_subscriptions(u1))

        await self.engine.handle_bind(u1, ["alice@example.com"])
        sub_out = await self.engine.handle_my_subscriptions(u1)
        self.assertIn("VIP月卡", sub_out)
        self.assertIn("0.45 USD", sub_out)
        self.assertIn("3.20 USD", sub_out)
        self.assertIn("openai：日限 10.00 USD | 月限 不限", sub_out)

        # Two deterministic site B wins are batched into one redemption call.
        self.store.update_setting("lottery_daily_free_draws", 2)
        self.store.update_setting(
            "lottery_prizes",
            [{"id": "p1", "name": "固定红包", "kind": "balance", "amount_usd": 0.25, "weight": 100, "is_grand_prize": True}],
        )
        self.newapi.redemptions.clear()
        lot_out = await self.engine.handle_lottery(u1, ["2", "站点B"])
        self.assertIn("站点B 2 连抽结果", lot_out)
        self.assertEqual(len(self.newapi.redemptions), 1)
        self.assertEqual(self.newapi.redemptions[0]["count"], 1)
        self.assertEqual(self.newapi.redemptions[0]["quota"], 250_000)
        self.assertIn("redemp_1_secretcode", lot_out)

        # Owner diagnostics (/巡检) aggregates both sites cleanly
        self.newapi.channel_status = 2
        diag = await self.engine.admin_diagnostics(self.sub2, self.newapi)
        self.assertIn("双站运维深度巡检", diag)
        self.assertIn("健康评分：98", diag)
        self.assertIn("限流号-Claude[限流]", diag)
        self.assertIn("繁忙分组 Top 3：VIP(240次/4.20 USD)", diag)
        self.assertIn("今日实耗：2.50 USD | RPM：12 | TPM：85.0K", diag)
        self.assertIn("禁用渠道列表：#7 专线7", diag)

    async def test_kb_seeding_idempotent_daily_digest_and_watchdog_schedule(self) -> None:
        # 1. Seed default site KB + custom commands idempotently via /知识库 初始化
        first = self.engine.admin_knowledge(["初始化"])
        self.assertIn("新增知识：7 条", first)
        self.assertIn("新增指令：5 条", first)
        self.assertEqual(self.kb.count_entries(), 7)
        self.assertEqual(len(self.cmds.list_commands()), 5)

        second = self.engine.admin_knowledge(["初始化"])
        self.assertIn("新增知识：0 条", second)
        self.assertIn("新增指令：0 条", second)

        # KB hits factual double-site questions
        hits = self.kb.match_top("模型和分组怎么选，接口地址在哪里")
        titles = [e.title for e in hits]
        self.assertIn("模型与分组选择", titles)

        # 2. admin_daily_digest summarizes both sites + community budget cleanly
        digest = await self.engine.admin_daily_digest(self.sub2, self.newapi)
        self.assertIn("双站每日运维日报", digest)
        self.assertIn("站点A今日概况", digest)
        self.assertIn("gpt-6.2-sol(300次/5.50 USD)", digest)
        self.assertIn("站点B今日概况", digest)
        self.assertIn("deepseek-v3.2(120次/1.00 USD)", digest)
        self.assertIn("微信社区活动", digest)
        self.assertNotIn("sk-", digest)

        # 3. Watchdog daily digest fires once at/after configured hour and persists date across restarts
        ctx = FakeContext()
        now_bj = [datetime(2026, 12, 2, 20, 30, tzinfo=timezone(timedelta(hours=8)))]
        wd = ApiOpsWatchdog(
            ctx,
            sub2_client=self.sub2,
            newapi_client=self.newapi,
            enabled=True,
            quiet_hours_start=23,
            quiet_hours_end=8,
            alert_session="wechat_desktop:FriendMessage:wxid_owner",
            now_bj_fn=lambda: now_bj[0],
            daily_digest_hour=21,
            daily_digest_fn=lambda: self.engine.admin_daily_digest(self.sub2, self.newapi),
            digest_state_getter=lambda: str(self.store.get_settings().get("last_daily_digest_date") or ""),
            digest_state_setter=lambda day: self.store.update_setting("last_daily_digest_date", day),
        )
        r_before = await wd.run_once()
        self.assertFalse(r_before["daily_digest_sent"])

        now_bj[0] = datetime(2026, 12, 2, 21, 5, tzinfo=timezone(timedelta(hours=8)))
        r_fire = await wd.run_once()
        self.assertTrue(r_fire["daily_digest_sent"])
        self.assertEqual(len(ctx.sent_messages), 1)
        self.assertIn("双站每日运维日报", ctx.sent_messages[0][1].text_content())

        # New watchdog instance on same Beijing day does not duplicate!
        wd2 = ApiOpsWatchdog(
            ctx,
            sub2_client=self.sub2,
            newapi_client=self.newapi,
            enabled=True,
            quiet_hours_start=23,
            quiet_hours_end=8,
            alert_session="wechat_desktop:FriendMessage:wxid_owner",
            now_bj_fn=lambda: now_bj[0],
            daily_digest_hour=21,
            daily_digest_fn=lambda: self.engine.admin_daily_digest(self.sub2, self.newapi),
            digest_state_getter=lambda: str(self.store.get_settings().get("last_daily_digest_date") or ""),
            digest_state_setter=lambda day: self.store.update_setting("last_daily_digest_date", day),
        )
        r_dup = await wd2.run_once()
        self.assertFalse(r_dup["daily_digest_sent"])
        self.assertEqual(len(ctx.sent_messages), 1)

        # Next day during quiet hours (02:00 BJ, digest hour 21 already unmet anyway; test digest_hour=1 in quiet hours)
        now_bj[0] = datetime(2026, 12, 3, 2, 0, tzinfo=timezone(timedelta(hours=8)))
        wd2.daily_digest_hour = 1
        r_quiet = await wd2.run_once()
        self.assertTrue(r_quiet["quiet_hours"])
        self.assertFalse(r_quiet["daily_digest_sent"])


if __name__ == "__main__":
    unittest.main()
