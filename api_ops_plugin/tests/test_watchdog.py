from __future__ import annotations

import asyncio
import unittest

from _stubs import FakeContext, install_astrbot_stubs

install_astrbot_stubs()

from watchdog import ApiOpsWatchdog  # noqa: E402


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class WatchdogTests(unittest.IsolatedAsyncioTestCase):
    async def test_watchdog_defaults_to_disabled_and_is_noop(self) -> None:
        ctx = FakeContext()
        called = False

        async def check_fn():
            nonlocal called
            called = True
            return {"sub2api": {"ok": False, "detail": "down"}}

        wd = ApiOpsWatchdog(
            ctx,
            check_fn=check_fn,
            alert_session="wechat_desktop:FriendMessage:wxid_owner_1",
        )
        self.assertFalse(wd.enabled)
        self.assertFalse(wd.start())
        self.assertFalse(wd.running)

        res = await wd.run_once()
        self.assertEqual(res["enabled"], False)
        self.assertEqual(res["checked"], False)
        self.assertEqual(res["alerts_sent"], 0)
        self.assertFalse(called)
        self.assertEqual(ctx.sent_messages, [])

    async def test_watchdog_alerts_cooldown_recovery_and_redaction(self) -> None:
        ctx = FakeContext()
        clock = FakeClock(1000.0)
        state = {
            "sub2api": {"ok": False, "detail": "HTTP 502 x-api-key: sk-secret-watch-123"},
            "newapi": {"ok": True, "detail": ""},
        }

        async def check_fn():
            return dict(state)

        wd = ApiOpsWatchdog(
            ctx,
            check_fn=check_fn,
            enabled=True,
            interval_seconds=60.0,
            cooldown_seconds=600.0,
            alert_session="wechat_desktop:FriendMessage:wxid_owner_1",
            extra_secrets=("sk-secret-watch-123",),
            clock=clock,
        )

        # First failure triggers alert with redacted detail.
        res1 = await wd.run_once()
        self.assertEqual(res1["alerts_sent"], 1)
        self.assertEqual(len(ctx.sent_messages), 1)
        session, chain = ctx.sent_messages[0]
        self.assertEqual(session, "wechat_desktop:FriendMessage:wxid_owner_1")
        text = chain.text_content()
        self.assertIn("sub2api", text)
        self.assertNotIn("sk-secret-watch-123", text)

        # Within cooldown (300s < 600s) -> suppressed!
        clock.advance(300.0)
        res2 = await wd.run_once()
        self.assertEqual(res2["alerts_sent"], 0)
        self.assertEqual(len(ctx.sent_messages), 1)

        # After cooldown (another 300s -> total 600s) -> re-alerts!
        clock.advance(300.0)
        res3 = await wd.run_once()
        self.assertEqual(res3["alerts_sent"], 1)
        self.assertEqual(len(ctx.sent_messages), 2)

        # Recovery transition sends recovery notification!
        state["sub2api"] = {"ok": True, "detail": ""}
        clock.advance(10.0)
        res4 = await wd.run_once()
        self.assertEqual(res4["alerts_sent"], 1)
        self.assertIn("恢复", ctx.sent_messages[2][1].text_content())

    async def test_watchdog_rejects_group_alert_session_and_lifecycle(self) -> None:
        ctx = FakeContext()

        async def check_fn():
            return {"sub2api": {"ok": False, "detail": "down"}}

        for group_session in (
            "wechat_desktop:GroupMessage:12345@chatroom",
            "webchat:GroupMessage:room1",
            "12345@chatroom",
        ):
            wd = ApiOpsWatchdog(
                ctx,
                check_fn=check_fn,
                enabled=True,
                alert_session=group_session,
            )
            res = await wd.run_once()
            self.assertEqual(res["alerts_sent"], 0)
            self.assertTrue(res["rejected_group_session"])
            self.assertEqual(ctx.sent_messages, [])

        # Lifecycle start/stop when enabled=True.
        wd_live = ApiOpsWatchdog(
            ctx,
            check_fn=check_fn,
            enabled=True,
            interval_seconds=10.0,
            alert_session="wechat_desktop:FriendMessage:wxid_owner_1",
        )
        self.assertTrue(wd_live.start())
        self.assertTrue(wd_live.running)
        await wd_live.stop()
        self.assertFalse(wd_live.running)

    async def test_watchdog_run_loop_survives_transient_send_exception(self) -> None:
        class FlakyContext:
            def __init__(self) -> None:
                self.calls = 0
                self.sent_messages: list[tuple[str, object]] = []

            async def send_message(self, session: str, chain: object) -> bool:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("transient send_message error")
                self.sent_messages.append((session, chain))
                return True

        ctx = FlakyContext()
        clock = FakeClock(1000.0)
        tick_count = 0

        async def check_fn():
            nonlocal tick_count
            tick_count += 1
            clock.advance(700.0)
            return {"sub2api": {"ok": False, "detail": "down"}}

        wd = ApiOpsWatchdog(
            ctx,
            check_fn=check_fn,
            enabled=True,
            interval_seconds=0.05,
            cooldown_seconds=600.0,
            alert_session="wechat_desktop:FriendMessage:wxid_owner_1",
            clock=clock,
        )
        # Override interval_seconds directly for sub-second loop test (constructor clamps >= 1.0).
        wd.interval_seconds = 0.05

        self.assertTrue(wd.start())
        try:
            for _ in range(30):
                if len(ctx.sent_messages) >= 1:
                    break
                await asyncio.sleep(0.03)
            self.assertTrue(wd.running)
            self.assertGreaterEqual(ctx.calls, 2)
            self.assertGreaterEqual(len(ctx.sent_messages), 1)
        finally:
            await wd.stop()
        self.assertFalse(wd.running)

    async def test_watchdog_retries_outage_and_recovery_when_send_fails_with_cooldown(self) -> None:
        class FailingThenHealthyContext:
            def __init__(self) -> None:
                self.should_raise = False
                self.return_false = False
                self.sent_messages: list[tuple[str, str]] = []

            async def send_message(self, session: str, chain: object) -> bool:
                if self.should_raise:
                    raise RuntimeError("transient send_message error")
                if self.return_false:
                    return False
                self.sent_messages.append((session, chain.text_content()))  # type: ignore[attr-defined]
                return True

        ctx = FailingThenHealthyContext()
        clock = FakeClock(0.0)
        healthy = False

        async def check_fn():
            return {"sub2api": {"ok": healthy, "detail": "" if healthy else "down"}}

        wd = ApiOpsWatchdog(
            ctx,
            check_fn=check_fn,
            enabled=True,
            interval_seconds=5.0,
            cooldown_seconds=600.0,
            alert_session="wechat_desktop:FriendMessage:wxid_owner_1",
            clock=clock,
        )

        # Tick 1 at t=0.0: send_message raises -> must NOT commit _last_alert_at or _last_healthy.
        ctx.should_raise = True
        with self.assertRaises(RuntimeError):
            await wd.run_once()
        self.assertEqual(ctx.sent_messages, [])

        # Tick 2 at t=5.0 (< 600s cooldown): send_message recovers -> MUST retry and deliver outage alert.
        clock.now = 5.0
        ctx.should_raise = False
        res2 = await wd.run_once()
        self.assertEqual(res2["alerts_sent"], 1)
        self.assertEqual(len(ctx.sent_messages), 1)
        self.assertIn("健康检查异常", ctx.sent_messages[0][1])

        # Tick 3 at t=10.0 (< 600s cooldown after successful send): suppressed normally.
        clock.now = 10.0
        res3 = await wd.run_once()
        self.assertEqual(res3["alerts_sent"], 0)
        self.assertEqual(len(ctx.sent_messages), 1)

        # Tick 4 at t=15.0: service recovers, send_message returns False -> must retry recovery on tick 5.
        healthy = True
        clock.now = 15.0
        ctx.return_false = True
        res4 = await wd.run_once()
        self.assertEqual(res4["alerts_sent"], 0)
        self.assertEqual(len(ctx.sent_messages), 1)

        clock.now = 20.0
        ctx.return_false = False
        res5 = await wd.run_once()
        self.assertEqual(res5["alerts_sent"], 1)
        self.assertEqual(len(ctx.sent_messages), 2)
        self.assertIn("恢复", ctx.sent_messages[1][1])


if __name__ == "__main__":
    unittest.main()
