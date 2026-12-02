from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from _stubs import FakeContext, FakeEvent, install_astrbot_stubs

install_astrbot_stubs()

from main import Main  # noqa: E402
from security import AuditLogger, ConfirmationError, ConfirmationStore, REDACTED  # noqa: E402


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ConfirmationStoreAndFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._old_data_dir = os.environ.get("API_OPS_DATA_DIR")
        self._old_secret_file = os.environ.get("API_OPS_SECRET_FILE")
        os.environ["API_OPS_DATA_DIR"] = str(self.tmp_path / "data")

        secret_file = self.tmp_path / "api_ops.json"
        secret_file.write_text(
            json.dumps(
                {
                    "sub2api": {
                        "base_url": "https://sub2.example.com",
                        "read_key": "sk-sub2-read-secret-111",
                        "write_key": "sk-sub2-write-secret-222",
                    },
                    "newapi": {
                        "base_url": "https://newapi.example.com",
                        "admin_token": "sk-newapi-admin-333",
                        "user_id": "9",
                    },
                    "owner_wxids": ["wxid_owner_1"],
                }
            ),
            encoding="utf-8",
        )
        os.environ["API_OPS_SECRET_FILE"] = str(secret_file)

    def tearDown(self) -> None:
        if self._old_data_dir is None:
            os.environ.pop("API_OPS_DATA_DIR", None)
        else:
            os.environ["API_OPS_DATA_DIR"] = self._old_data_dir
        if self._old_secret_file is None:
            os.environ.pop("API_OPS_SECRET_FILE", None)
        else:
            os.environ["API_OPS_SECRET_FILE"] = self._old_secret_file
        self._tmp.cleanup()

    async def test_ttl_expiration_and_strict_actor_platform_binding(self) -> None:
        clock = FakeClock(100.0)
        store = ConfirmationStore(ttl_seconds=60.0, clock=clock)

        entry = await store.create(
            actor_id="wxid_owner_1",
            platform="wechat_desktop",
            action="sub2_toggle_account",
            target_id="acc-7",
            params={"enabled": False},
        )
        self.assertRegex(entry.code, r"^\d{6}$")
        self.assertTrue(entry.idempotency_key)

        # Wrong actor MUST reject WITHOUT consuming the code.
        with self.assertRaises(ConfirmationError):
            await store.consume(entry.code, actor_id="wxid_other", platform="wechat_desktop")

        # Wrong platform MUST reject WITHOUT consuming the code.
        with self.assertRaises(ConfirmationError):
            await store.consume(entry.code, actor_id="wxid_owner_1", platform="webchat")

        # Right actor+platform just before 60s expiry succeeds!
        clock.advance(59.9)
        consumed = await store.consume(entry.code, actor_id="wxid_owner_1", platform="wechat_desktop")
        self.assertEqual(consumed.target_id, "acc-7")

        # Second use fails (single-use).
        with self.assertRaises(ConfirmationError):
            await store.consume(entry.code, actor_id="wxid_owner_1", platform="wechat_desktop")

        # Expiry test at exactly 60.0s.
        entry2 = await store.create(
            actor_id="wxid_owner_1",
            platform="wechat_desktop",
            action="newapi_toggle_channel",
            target_id="12",
            params={"enabled": True},
        )
        clock.advance(60.0)
        with self.assertRaisesRegex(ConfirmationError, "过期"):
            await store.consume(entry2.code, actor_id="wxid_owner_1", platform="wechat_desktop")

    async def test_concurrent_double_confirm_allows_only_one(self) -> None:
        store = ConfirmationStore(ttl_seconds=60.0)
        entry = await store.create(
            actor_id="admin",
            platform="webchat",
            action="sub2_redeem_code",
            target_id="acc-1",
            params={"code": "REDEEM-XYZ"},
        )

        results = await asyncio.gather(
            *[
                store.consume(entry.code, actor_id="admin", platform="webchat")
                for _ in range(10)
            ],
            return_exceptions=True,
        )
        successes = [r for r in results if not isinstance(r, Exception)]
        failures = [r for r in results if isinstance(r, ConfirmationError)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 9)

    async def test_main_tier2_prepare_confirm_cancel_and_redacted_audit(self) -> None:
        plugin = Main(
            context=FakeContext(),
            config={"owner_wxids": ["wxid_owner_1"]},
        )
        await plugin.initialize()
        try:
            plugin._sub2.redeem_code = AsyncMock(return_value={"ok": True, "credits": 100})
            plugin._sub2.set_account_enabled = AsyncMock(return_value={"ok": True, "enabled": False})

            owner_event = FakeEvent(platform="wechat_desktop", sender_id="wxid_owner_1")

            # Tier 2 tool MUST ONLY prepare confirmation, NOT execute write.
            prep_raw = await plugin.api_ops_sub2_redeem_code(owner_event, "SECRET-REDEEM-CODE", "acc-9")
            prep = json.loads(prep_raw)
            self.assertEqual(prep["status"], "pending_confirmation")
            self.assertRegex(prep["confirmation_code"], r"^\d{6}$")
            plugin._sub2.redeem_code.assert_not_awaited()

            # /确认 executes deterministically with idempotency_key.
            confirm_event = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str=f"/确认 {prep['confirmation_code']}",
            )
            confirm_out = [msg async for msg in plugin.confirm_command(confirm_event)]
            self.assertEqual(len(confirm_out), 1)
            confirm_json = json.loads(confirm_out[0])
            self.assertEqual(confirm_json["status"], "executed")
            plugin._sub2.redeem_code.assert_awaited_once()
            _, call_kwargs = plugin._sub2.redeem_code.call_args
            self.assertTrue(call_kwargs["idempotency_key"])

            # /取消 flow.
            prep2 = json.loads(
                await plugin.api_ops_sub2_toggle_account(owner_event, "acc-9", False)
            )
            # Owner attempting /确认 inside group chat MUST reject WITHOUT consuming code.
            group_confirm = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                group_id="room@chatroom",
                is_admin=True,
                message_str=f"/确认 {prep2['confirmation_code']}",
            )
            group_out = [msg async for msg in plugin.confirm_command(group_confirm)]
            self.assertIn("群聊", group_out[0])
            plugin._sub2.set_account_enabled.assert_not_awaited()

            cancel_event = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str=f"/取消 {prep2['confirmation_code']}",
            )
            cancel_out = [msg async for msg in plugin.cancel_command(cancel_event)]
            self.assertIn("已取消", cancel_out[0])
            plugin._sub2.set_account_enabled.assert_not_awaited()

            # New API Tier 2 prepare + confirm flow.
            plugin._newapi.set_channel_enabled = AsyncMock(return_value={"success": True})
            prep_newapi = json.loads(
                await plugin.api_ops_newapi_toggle_channel(owner_event, "15", True)
            )
            plugin._newapi.set_channel_enabled.assert_not_awaited()
            confirm_newapi = FakeEvent(
                platform="wechat_desktop",
                sender_id="wxid_owner_1",
                message_str=f"/确认 {prep_newapi['confirmation_code']}",
            )
            out_newapi = [msg async for msg in plugin.confirm_command(confirm_newapi)]
            self.assertEqual(json.loads(out_newapi[0])["status"], "executed")
            plugin._newapi.set_channel_enabled.assert_awaited_once_with("15", True)

            # Verify audit.jsonl has redacted records.
            audit_path = Path(os.environ["API_OPS_DATA_DIR"]) / "audit.jsonl"
            self.assertTrue(audit_path.is_file())
            lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["action"], "sub2_redeem_code")
            self.assertEqual(lines[0]["status"], "success")
            self.assertEqual(lines[1]["action"], "sub2_toggle_account")
            self.assertEqual(lines[1]["status"], "cancelled")
            self.assertEqual(lines[2]["action"], "newapi_toggle_channel")
            self.assertEqual(lines[2]["status"], "success")

            # Verify AuditLogger redacts secrets written into records.
            logger = AuditLogger(audit_path, extra_secrets=("sk-sub2-write-secret-222",))
            written = await logger.log(
                {
                    "action": "test_redact",
                    "raw": "Authorization: Bearer super-secret-tok sk-sub2-write-secret-222",
                    "api_key": "raw-key-val",
                }
            )
            self.assertNotIn("super-secret-tok", written["raw"])
            self.assertNotIn("sk-sub2-write-secret-222", written["raw"])
            self.assertEqual(written["api_key"], REDACTED)
        finally:
            await plugin.terminate()

    async def test_tier2_prevalidation_rejects_negative_and_bool_before_confirmation(self) -> None:
        plugin = Main(
            context=FakeContext(),
            config={"owner_wxids": ["wxid_owner_1"]},
        )
        await plugin.initialize()
        try:
            owner_event = FakeEvent(platform="wechat_desktop", sender_id="wxid_owner_1")
            invalid_calls = [
                plugin.api_ops_sub2_update_account(owner_event, "acc-1", concurrency=-5),
                plugin.api_ops_sub2_update_account(owner_event, "acc-1", concurrency=True),
                plugin.api_ops_sub2_update_account(owner_event, "acc-1", weight=-1),
                plugin.api_ops_sub2_update_account(owner_event, "acc-1", weight=False),
                plugin.api_ops_newapi_create_token(owner_event, "tok", remain_quota=-10),
                plugin.api_ops_newapi_create_token(owner_event, "tok", remain_quota=True),
                plugin.api_ops_newapi_update_channel(owner_event, "1", weight=-1),
                plugin.api_ops_newapi_update_channel(owner_event, "1", quota=-2),
                plugin.api_ops_newapi_update_channel(owner_event, "1", priority=True),
                plugin.api_ops_sub2_toggle_account(owner_event, True, False),  # type: ignore[arg-type]
                plugin.api_ops_newapi_toggle_channel(owner_event, "../bad", True),
                plugin.api_ops_newapi_toggle_token(owner_event, "1", "yes"),  # type: ignore[arg-type]
            ]
            for coro in invalid_calls:
                with self.assertRaises(ValueError):
                    await coro
            # Zero confirmation codes may be minted for invalid arguments.
            cancelled = await plugin._confirmations.cancel(
                None,
                actor_id="wxid_owner_1",
                platform="wechat_desktop",
            )
            self.assertEqual(cancelled, [])
        finally:
            await plugin.terminate()

    async def test_audit_logger_concurrent_writes(self) -> None:
        audit_path = self.tmp_path / "concurrent_audit.jsonl"
        logger = AuditLogger(audit_path, extra_secrets=("sk-concurrent-secret-999",))

        records = await asyncio.gather(
            *[
                logger.log(
                    {
                        "seq": idx,
                        "detail": f"entry {idx} sk-concurrent-secret-999 eyJhbGciOiJIUzI1NiJ9.eyJzIjoxfQ.sig",
                    }
                )
                for idx in range(25)
            ]
        )
        self.assertEqual(len(records), 25)
        raw_lines = [line for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(raw_lines), 25)
        parsed = [json.loads(line) for line in raw_lines]
        self.assertEqual({item["seq"] for item in parsed}, set(range(25)))
        for item in parsed:
            self.assertNotIn("sk-concurrent-secret-999", item["detail"])
            self.assertNotIn("eyJhbGciOi", item["detail"])


if __name__ == "__main__":
    unittest.main()
