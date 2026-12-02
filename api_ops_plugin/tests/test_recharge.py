from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from recharge import RechargeService, recharge_site


RECEIVER = "wxid_recharge_bot"
PAYER = "wxid_payer"
GROUP_ID = "group_red_packet"


class RechargeCommandTests(unittest.TestCase):
    def test_owner_reconcile_command_is_not_a_payment_intent(self):
        self.assertIsNone(recharge_site("/充值核对 " + "a" * 32))

    def test_recharge_discussion_without_a_site_is_not_a_payment_instruction(self):
        for text in ("刚刚充值成功了", "充值系统测试通过了吗", "这次充值多久到账？",
                     "站点B怎么充值？", "站点A充值教程", "刚刚充值到站点A了", "站点B充值成功"):
            self.assertIsNone(recharge_site(text))
        with self.assertRaises(ValueError):
            recharge_site("帮我充值")


class FakePlatform:
    def __init__(self) -> None:
        self.watches: list[tuple[str, str, int]] = []
        self.receipt_calls: list[dict] = []
        self.return_receipt = True

    async def watch_recharge(self, payer: str, group_id: str, expires_at: int) -> None:
        self.watches.append((payer, group_id, expires_at))

    async def receive_recharge_transfer(self, raw: dict, *, session_id: str, self_id: str) -> dict:
        self.receipt_calls.append(
            {"raw": raw, "session_id": session_id, "self_id": self_id}
        )
        if not self.return_receipt:
            return {}
        transfer = raw["app_message"]["transfer"]
        return {
            "evidence": "native-transfer-received",
            "transfer_id": transfer["transferid"],
            "receiver": self_id,
            "receipt_message_id": f"receipt-{transfer['transferid']}",
            "amount_cny": transfer["feedesc"],
            "memo": transfer["pay_memo"],
        }


class FakeRechargeClient:
    def __init__(
        self,
        username: str,
        *,
        user_id: int,
        quota_per_unit: int = 500_000,
    ) -> None:
        self.username = username
        self.user_id = user_id
        self.quota_per_unit = quota_per_unit
        self.user_lookups: list[str] = []
        self.header_calls: list[dict] = []
        self.balance_credits: list[dict] = []
        self.quota_credits: list[dict] = []
        self.balance_error: Exception | None = None

    def _write_headers(self, **kwargs) -> dict[str, str]:
        self.header_calls.append(dict(kwargs))
        return {"Idempotency-Key": str(kwargs.get("idempotency_key", ""))}

    async def find_recharge_user(self, username: str) -> dict | None:
        self.user_lookups.append(username)
        if username != self.username:
            return None
        return {"id": self.user_id, "username": username}

    async def get_recharge_quota_per_unit(self) -> int:
        return self.quota_per_unit

    async def credit_user_balance(
        self,
        user_id,
        amount_usd,
        *,
        notes: str,
        idempotency_key: str,
    ) -> dict:
        self.balance_credits.append(
            {
                "user_id": str(user_id),
                "amount_usd": amount_usd,
                "notes": notes,
                "idempotency_key": idempotency_key,
            }
        )
        if self.balance_error is not None:
            raise self.balance_error
        return {"ok": True}

    async def credit_user_quota(self, user_id, quota: int) -> dict:
        self.quota_credits.append({"user_id": str(user_id), "quota": quota})
        return {"ok": True}


class RechargeServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "recharge.db"
        self.platform = FakePlatform()
        self.sub2 = FakeRechargeClient("alice", user_id=101)
        self.newapi = FakeRechargeClient("alice_haina", user_id=202)
        self.services: list[RechargeService] = []
        self.service = self._new_service()

    def tearDown(self) -> None:
        for service in self.services:
            service.store.conn.close()
        self._tmp.cleanup()

    def _new_service(self) -> RechargeService:
        service = RechargeService(
            self.db_path,
            sub2_getter=lambda: self.sub2,
            newapi_getter=lambda: self.newapi,
            rates={"fuhuayun": 1, "haina": 15},
        )
        self.services.append(service)
        return service

    def _restart_service(self, service: RechargeService) -> RechargeService:
        service.store.conn.close()
        self.services.remove(service)
        return self._new_service()

    def _actor(self) -> SimpleNamespace:
        return SimpleNamespace(
            platform="wechat_desktop",
            actor_id=PAYER,
            role="group_chat",
            group_id=GROUP_ID,
        )

    def _message_event(
        self,
        text: str,
        *,
        at_self: bool = True,
        message_id: str = "text-message",
    ) -> SimpleNamespace:
        raw = {
            "id": message_id,
            "type": 1,
            "sender": PAYER,
            "direction": "incoming",
            "created_at": int(time.time()),
            "mentions": {"at_self": at_self},
        }
        message_obj = SimpleNamespace(
            self_id=RECEIVER,
            session_id=GROUP_ID,
            raw_message=raw,
        )
        return SimpleNamespace(
            platform=self.platform,
            message_obj=message_obj,
            message_str=text,
        )

    def _transfer_event(
        self,
        transfer_id: str,
        memo: str,
        *,
        receiver: str = RECEIVER,
        amount: str = "￥10.01",
        created_at: int | None = None,
        message_id: str | None = None,
    ) -> SimpleNamespace:
        raw = {
            "id": message_id or f"message-{transfer_id}",
            "type": 49,
            "sender": PAYER,
            "direction": "incoming",
            "created_at": int(time.time()) if created_at is None else created_at,
            "app_message": {
                "type": 2000,
                "transfer": {
                    "transferid": transfer_id,
                    "paysubtype": "1",
                    "receiver_username": receiver,
                    "payer_username": PAYER,
                    "feedesc": amount,
                    "pay_memo": memo,
                },
            },
        }
        message_obj = SimpleNamespace(
            self_id=RECEIVER,
            session_id=GROUP_ID,
            raw_message=raw,
        )
        return SimpleNamespace(
            platform=self.platform,
            message_obj=message_obj,
            message_str="微信转账",
        )

    async def _issue_intent(self, service: RechargeService, site_text: str) -> str | None:
        return await service.handle(
            self._message_event(f"帮我充值到{site_text}"),
            self._actor(),
            f"帮我充值到{site_text}",
        )

    async def test_two_sites_create_distinct_financial_credits(self) -> None:
        reply = await self._issue_intent(self.service, "站点A")
        self.assertIn("充值到站点A", reply)

        reply = await self.service.handle(
            self._transfer_event("transfer-fuhua", "alice"),
            self._actor(),
            "微信转账",
        )
        self.assertIn("充值成功", reply)
        self.assertEqual(
            self.sub2.balance_credits[0]["amount_usd"],
            float(Decimal("10.01")),
        )

        reply = await self._issue_intent(self.service, "站点B")
        self.assertIn("充值到站点B", reply)
        reply = await self.service.handle(
            self._transfer_event("transfer-haina", "alice_haina"),
            self._actor(),
            "微信转账",
        )
        self.assertIn("充值成功", reply)

        self.assertEqual(
            self.newapi.quota_credits,
            [{"user_id": "202", "quota": 75_075_000}],
        )
        orders = self.service.store.conn.execute(
            "SELECT site, amount_cny, amount_usd, quota FROM recharge_orders ORDER BY rowid"
        ).fetchall()
        self.assertEqual(
            [tuple(row) for row in orders],
            [
                ("fuhuayun", "10.01", "10.01", None),
                ("haina", "10.01", "150.15", 75_075_000),
            ],
        )
        self.assertEqual(len(self.platform.receipt_calls), 2)

    async def test_slow_credit_does_not_block_another_payers_intent(self) -> None:
        await self._issue_intent(self.service, "站点A")
        credit_started, release = asyncio.Event(), asyncio.Event()
        original = self.sub2.credit_user_balance

        async def slow_credit(*args, **kwargs):
            credit_started.set()
            await release.wait()
            return await original(*args, **kwargs)

        self.sub2.credit_user_balance = slow_credit
        first = asyncio.create_task(self.service.handle(
            self._transfer_event("slow-credit", "alice"), self._actor(), "微信转账"))
        try:
            await asyncio.wait_for(credit_started.wait(), 1)
            other = self._actor()
            other.actor_id = "wxid_other_payer"
            event = self._message_event("帮我充值到站点B")
            event.message_obj.raw_message["sender"] = other.actor_id
            reply = await asyncio.wait_for(self.service.handle(event, other, event.message_str), 1)
            self.assertIn("充值到站点B", reply)
            self.assertFalse(first.done())
        finally:
            release.set()
            await first

    async def test_concurrent_same_transfer_is_claimed_and_credited_once(self) -> None:
        await self._issue_intent(self.service, "站点A")
        event = self._transfer_event("concurrent-same-transfer", "alice")
        replies = await asyncio.gather(*[self.service.handle(event, self._actor(), "微信转账") for _ in range(4)])
        self.assertTrue(all("充值成功" in reply for reply in replies))
        self.assertEqual(len(self.platform.receipt_calls), 1)
        self.assertEqual(len(self.sub2.balance_credits), 1)

    async def test_haina_read_prechecks_overlap_and_record_stage_timings(self) -> None:
        await self._issue_intent(self.service, "站点B")
        user_started, quota_started = asyncio.Event(), asyncio.Event()
        original_lookup = self.newapi.find_recharge_user

        async def lookup(name):
            user_started.set()
            await quota_started.wait()
            return await original_lookup(name)

        async def quota():
            quota_started.set()
            await user_started.wait()
            return 500000

        self.newapi.find_recharge_user = lookup
        self.newapi.get_recharge_quota_per_unit = quota
        reply = await asyncio.wait_for(self.service.handle(
            self._transfer_event("parallel-prechecks", "alice_haina"), self._actor(), "微信转账"), 1)
        self.assertIn("充值成功", reply)
        receipt = json.loads(self.service.store.order(RECEIVER, "parallel-prechecks")["receipt"])
        self.assertEqual(set(receipt["timings_ms"]), {"lock_wait", "preflight", "receipt", "credit", "total"})
        self.assertTrue(all(value >= 0 for value in receipt["timings_ms"].values()))

    async def test_missing_native_receipt_does_not_credit(self) -> None:
        await self._issue_intent(self.service, "站点A")
        self.platform.return_receipt = False

        reply = await self.service.handle(
            self._transfer_event("transfer-no-receipt", "alice"),
            self._actor(),
            "微信转账",
        )

        self.assertIn("未增加余额", reply)
        self.assertEqual(len(self.platform.receipt_calls), 1)
        self.assertEqual(self.sub2.balance_credits, [])
        order = self.service.store.order(RECEIVER, "transfer-no-receipt")
        self.assertEqual(order["phase"], "receipt_uncertain")

    async def test_credit_timeout_then_replay_and_restart_do_not_repeat_claim_or_credit(self) -> None:
        await self._issue_intent(self.service, "站点A")
        self.sub2.balance_error = TimeoutError("credit timed out")
        event = self._transfer_event("transfer-credit-timeout", "alice")

        reply = await self.service.handle(event, self._actor(), "微信转账")
        self.assertIn("不会重复加额", reply)
        order = self.service.store.order(RECEIVER, "transfer-credit-timeout")
        self.assertEqual(order["phase"], "credit_uncertain")

        self.sub2.balance_error = None
        restarted = self._restart_service(self.service)
        reply = await restarted.handle(event, self._actor(), "微信转账")

        self.assertIn("正在处理或待核对", reply)
        self.assertEqual(len(self.platform.receipt_calls), 1)
        self.assertEqual(len(self.sub2.balance_credits), 1)
        self.assertEqual(restarted.store.order(RECEIVER, "transfer-credit-timeout")["phase"], "credit_uncertain")

    async def test_missing_memo_is_rejected_before_claim(self) -> None:
        await self._issue_intent(self.service, "站点A")

        reply = await self.service.handle(
            self._transfer_event("transfer-no-memo", ""),
            self._actor(),
            "微信转账",
        )

        self.assertIn("备注必须", reply)
        self.assertEqual(self.platform.receipt_calls, [])
        self.assertEqual(self.sub2.balance_credits, [])

    async def test_wrong_receiver_is_rejected_before_claim(self) -> None:
        await self._issue_intent(self.service, "站点A")

        reply = await self.service.handle(
            self._transfer_event(
                "transfer-wrong-receiver",
                "alice",
                receiver="wxid_somebody_else",
            ),
            self._actor(),
            "微信转账",
        )

        self.assertIn("不是发给本微信", reply)
        self.assertEqual(self.platform.receipt_calls, [])
        self.assertEqual(self.sub2.balance_credits, [])

    async def test_expired_intent_is_rejected_before_claim(self) -> None:
        await self._issue_intent(self.service, "站点A")
        self.service.store.conn.execute(
            "UPDATE recharge_intents SET expires_at=? WHERE receiver=? AND payer=?",
            (int(time.time()) - 1, RECEIVER, PAYER),
        )

        reply = await self.service.handle(
            self._transfer_event("transfer-expired", "alice"),
            self._actor(),
            "微信转账",
        )

        self.assertIn("没有有效充值请求", reply)
        self.assertEqual(self.platform.receipt_calls, [])
        self.assertEqual(self.sub2.balance_credits, [])

    async def test_group_request_without_real_at_is_rejected(self) -> None:
        event = self._message_event("帮我充值到站点A", at_self=False)

        reply = await self.service.handle(event, self._actor(), event.message_str)

        self.assertIn("真正 @机器人", reply)
        self.assertEqual(self.platform.watches, [])
        self.assertIsNone(self.service.store.intent(RECEIVER, PAYER))

    async def test_ambiguous_site_request_is_rejected(self) -> None:
        text = "帮我充值到站点A和站点B"
        event = self._message_event(text)

        with self.assertRaisesRegex(ValueError, "请明确一个充值站点"):
            await self.service.handle(event, self._actor(), text)

        self.assertEqual(self.platform.watches, [])
        self.assertIsNone(self.service.store.intent(RECEIVER, PAYER))

    async def test_same_transfer_id_cannot_credit_two_sites(self) -> None:
        await self._issue_intent(self.service, "站点A")
        event = self._transfer_event("transfer-shared-id", "alice")
        reply = await self.service.handle(event, self._actor(), "微信转账")
        self.assertIn("充值成功", reply)

        restarted = self._restart_service(self.service)
        await self._issue_intent(restarted, "站点B")
        reply = await restarted.handle(
            self._transfer_event("transfer-shared-id", "alice_haina"),
            self._actor(),
            "微信转账",
        )

        self.assertIn("充值成功", reply)
        self.assertEqual(len(self.platform.receipt_calls), 1)
        self.assertEqual(len(self.sub2.balance_credits), 1)
        self.assertEqual(self.newapi.quota_credits, [])
        count = restarted.store.conn.execute(
            "SELECT COUNT(*) FROM recharge_orders WHERE receiver=? AND transfer_id=?",
            (RECEIVER, "transfer-shared-id"),
        ).fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
