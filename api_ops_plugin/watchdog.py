from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime
import logging
import time
from typing import Any, Awaitable, Callable, Iterable

try:
    from astrbot.api.event import MessageChain
except ImportError:  # pragma: no cover - fallback when AstrBot is absent
    class MessageChain:  # type: ignore[no-redef]
        def __init__(self) -> None:
            self.chain: list[str] = []

        def message(self, text: str) -> MessageChain:
            self.chain.append(str(text))
            return self

if __package__:
    from .branding import beijing_now
    from .security import is_group_session, redact_secrets
else:
    from branding import beijing_now
    from security import is_group_session, redact_secrets


_LOGGER = logging.getLogger(__name__)

_TARGET_BRAND = {
    "sub2api": "站点A",
    "newapi": "站点B",
}


def _brand_for_target(name: str) -> str:
    return _TARGET_BRAND.get(str(name).strip().lower(), "")


def is_valid_private_alert_session(session: str | None) -> bool:
    value = str(session or "").strip()
    if not value:
        return False
    if is_group_session(value):
        return False
    return ":" in value


class ApiOpsWatchdog:
    """Scheduled health & diff patrol with proactive private-chat alerting (disabled by default)."""

    def __init__(
        self,
        context: Any,
        *,
        sub2_client: Any = None,
        newapi_client: Any = None,
        check_fn: Callable[[], Awaitable[dict[str, dict[str, Any]]]] | None = None,
        enabled: bool = False,
        interval_seconds: float = 300.0,
        cooldown_seconds: float = 600.0,
        alert_session: str = "",
        extra_secrets: Iterable[str] = (),
        clock: Callable[[], float] = time.monotonic,
        confirm_failures: int = 1,
        quiet_hours_start: int | None = None,
        quiet_hours_end: int | None = None,
        diff_notify_enabled: bool = False,
        now_bj_fn: Callable[[], datetime] = beijing_now,
        daily_digest_hour: int | None = None,
        daily_digest_fn: Callable[[], Awaitable[str]] | None = None,
        digest_state_getter: Callable[[], str] | None = None,
        digest_state_setter: Callable[[str], None] | None = None,
    ) -> None:
        self._context = context
        self._sub2_client = sub2_client
        self._newapi_client = newapi_client
        self._check_fn = check_fn
        self.enabled = bool(enabled)
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.alert_session = str(alert_session or "").strip()
        self._extra_secrets = tuple(str(x) for x in extra_secrets if x)
        self._clock = clock
        self.confirm_failures = max(1, int(confirm_failures))
        self.quiet_hours_start = quiet_hours_start
        self.quiet_hours_end = quiet_hours_end
        self.diff_notify_enabled = bool(diff_notify_enabled)
        self._now_bj_fn = now_bj_fn
        self.daily_digest_hour = (int(daily_digest_hour) % 24) if daily_digest_hour is not None else None
        self._daily_digest_fn = daily_digest_fn
        self._digest_state_getter = digest_state_getter
        self._digest_state_setter = digest_state_setter
        self._task: asyncio.Task[None] | None = None
        self._last_healthy: dict[str, bool] = {}
        self._last_alert_at: dict[str, float] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._diff_baseline: dict[str, Any] | None = None
        self._last_digest_date: str = ""

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _in_quiet_hours(self) -> bool:
        if self.quiet_hours_start is None or self.quiet_hours_end is None:
            return False
        s = int(self.quiet_hours_start) % 24
        e = int(self.quiet_hours_end) % 24
        if s == e:
            return False
        hour = self._now_bj_fn().hour
        if s < e:
            return s <= hour < e
        return hour >= s or hour < e

    def start(self) -> bool:
        # Must remain strictly off unless explicitly enabled.
        if not self.enabled:
            return False
        if self.running:
            return True
        self._task = asyncio.create_task(self._run_loop())
        return True

    async def stop(self) -> None:
        if self._task is None:
            return
        task = self._task
        self._task = None
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _run_loop(self) -> None:
        while self.enabled:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.warning(
                    "api_ops watchdog iteration failed: %s",
                    redact_secrets(str(exc), extra_secrets=self._extra_secrets),
                )
            await asyncio.sleep(self.interval_seconds)

    async def _collect_health(self) -> dict[str, dict[str, Any]]:
        if self._check_fn is not None:
            return await self._check_fn()

        results: dict[str, dict[str, Any]] = {}
        for name, client in (("sub2api", self._sub2_client), ("newapi", self._newapi_client)):
            if client is None:
                continue
            try:
                resp = await client.health_check()
                ok = True
                if isinstance(resp, dict) and resp.get("success") is False:
                    ok = False
                if isinstance(resp, dict) and resp.get("ok") is False:
                    ok = False
                if isinstance(resp, dict) and isinstance(resp.get("status"), str):
                    if resp["status"].strip().lower() not in {"ok", "healthy", "up"}:
                        ok = False
                results[name] = {
                    "ok": ok,
                    "detail": "" if ok else str(resp.get("message") or resp.get("error") or "健康检查返回异常"),
                }
            except Exception as exc:
                results[name] = {
                    "ok": False,
                    "detail": str(exc),
                }
        return results

    async def _capture_snapshot(self) -> dict[str, Any]:
        snap: dict[str, Any] = {"sub2_groups": {}, "newapi_channels": {}, "newapi_models": {}}
        if self._sub2_client is not None:
            try:
                plaza = await self._sub2_client.get_model_plaza()
                data = plaza.get("data") if isinstance(plaza.get("data"), dict) else plaza
                for grp in (data.get("groups") or []) if isinstance(data, dict) else []:
                    if not isinstance(grp, dict):
                        continue
                    gid = str(grp.get("id") or grp.get("name") or "")
                    if not gid:
                        continue
                    snap["sub2_groups"][gid] = (
                        str(grp.get("name") or gid),
                        grp.get("rate_multiplier"),
                        bool(grp.get("peak_rate_enabled", False)),
                        grp.get("peak_rate_multiplier"),
                    )
            except Exception:
                pass
        if self._newapi_client is not None:
            try:
                ch_resp = await self._newapi_client.list_channels(page=0, page_size=100)
                data = ch_resp.get("data") if isinstance(ch_resp.get("data"), dict) else ch_resp
                for ch in (data.get("items") or []) if isinstance(data, dict) else []:
                    if not isinstance(ch, dict):
                        continue
                    cid = str(ch.get("id") or "")
                    if cid:
                        snap["newapi_channels"][cid] = (str(ch.get("name") or cid), int(ch.get("status") or 0))
            except Exception:
                pass
            try:
                pr_resp = await self._newapi_client.get_pricing()
                for item in (pr_resp.get("data") or []) if isinstance(pr_resp, dict) else []:
                    if not isinstance(item, dict):
                        continue
                    m_name = str(item.get("model_name") or "")
                    if m_name:
                        snap["newapi_models"][m_name] = (
                            item.get("quota_type"),
                            item.get("model_ratio"),
                            item.get("model_price"),
                            item.get("completion_ratio"),
                            str(item.get("billing_expr") or ""),
                        )
            except Exception:
                pass
        return snap

    @staticmethod
    def _diff_snapshots(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
        alerts: list[str] = []
        old_g = old.get("sub2_groups") or {}
        new_g = new.get("sub2_groups") or {}
        if old_g and new_g:
            g_diffs: list[str] = []
            for gid, cur in new_g.items():
                if gid in old_g and old_g[gid] != cur:
                    g_diffs.append(f"分组「{cur[0]}」倍率 {old_g[gid][1]}x -> {cur[1]}x")
            if g_diffs:
                alerts.append("🔄 站点A倍率变动：" + "；".join(g_diffs[:5]))

        old_c = old.get("newapi_channels") or {}
        new_c = new.get("newapi_channels") or {}
        if old_c and new_c:
            c_diffs: list[str] = []
            for cid, cur in new_c.items():
                if cid in old_c and old_c[cid][1] != cur[1]:
                    st_old = "启用" if old_c[cid][1] == 1 else "禁用"
                    st_new = "启用" if cur[1] == 1 else "禁用"
                    c_diffs.append(f"渠道「{cur[0]}」{st_old} -> {st_new}")
            if c_diffs:
                alerts.append("🔄 站点B渠道状态变动：" + "；".join(c_diffs[:5]))

        old_m = old.get("newapi_models") or {}
        new_m = new.get("newapi_models") or {}
        if old_m and new_m:
            m_diffs = [m for m, cur in new_m.items() if m in old_m and old_m[m] != cur]
            if m_diffs:
                alerts.append(f"🔄 站点B模型价格变动（{len(m_diffs)} 个）：" + "、".join(m_diffs[:6]))
        return alerts

    async def _send_private_alert(self, text: str) -> bool:
        if not is_valid_private_alert_session(self.alert_session):
            return False
        if self._context is None or not hasattr(self._context, "send_message"):
            return False
        redacted = redact_secrets(text, extra_secrets=self._extra_secrets)
        chain = MessageChain().message(redacted)
        result = await self._context.send_message(self.alert_session, chain)
        return True if result is None else bool(result)

    async def run_once(self) -> dict[str, Any]:
        if not self.enabled:
            return {
                "enabled": False,
                "checked": False,
                "alerts_sent": 0,
                "targets": {},
            }

        quiet = self._in_quiet_hours()
        health_map = await self._collect_health()
        now = self._clock()
        alerts_to_send: list[str] = []
        target_summary: dict[str, dict[str, Any]] = {}
        pending_healthy: dict[str, bool] = {}
        pending_alert_at: dict[str, float] = {}

        for target, info in health_map.items():
            ok = bool(info.get("ok", False))
            raw_detail = str(info.get("detail") or info.get("error") or "")
            detail = redact_secrets(raw_detail, extra_secrets=self._extra_secrets)
            prev = self._last_healthy.get(target)
            last_alert = self._last_alert_at.get(target)
            brand = _brand_for_target(target)
            brand_tag = f"（{brand}）" if brand else ""

            target_summary[target] = {"ok": ok, "detail": detail}

            if not ok:
                fail_cnt = self._consecutive_failures.get(target, 0) + 1
                self._consecutive_failures[target] = fail_cnt
                first_confirmed = (prev is None or prev is True) and fail_cnt >= self.confirm_failures
                cooldown_elapsed = (
                    fail_cnt >= self.confirm_failures
                    and (last_alert is None or (now - last_alert) >= self.cooldown_seconds)
                )
                if not quiet and (first_confirmed or cooldown_elapsed):
                    pending_alert_at[target] = now
                    msg = f"⚠️ [API 运维告警] {target}{brand_tag} 健康检查异常"
                    if detail:
                        msg = f"{msg}: {detail}"
                    alerts_to_send.append(msg)
                if fail_cnt >= self.confirm_failures:
                    pending_healthy[target] = False
            else:
                self._consecutive_failures[target] = 0
                if prev is False and not quiet:
                    alerts_to_send.append(f"✅ [API 运维恢复] {target} 已恢复正常。{brand_tag}")
                pending_healthy[target] = True

        new_snapshot: dict[str, Any] | None = None
        if self.diff_notify_enabled:
            new_snapshot = await self._capture_snapshot()
            if self._diff_baseline is None:
                self._diff_baseline = new_snapshot
            elif not quiet:
                alerts_to_send.extend(self._diff_snapshots(self._diff_baseline, new_snapshot))

        alerts_sent = 0
        rejected_group = bool(self.alert_session and is_group_session(self.alert_session))
        if alerts_to_send:
            sent = await self._send_private_alert("\n".join(alerts_to_send))
            if sent:
                self._last_healthy.update(pending_healthy)
                self._last_alert_at.update(pending_alert_at)
                if new_snapshot is not None:
                    self._diff_baseline = new_snapshot
                alerts_sent = len(alerts_to_send)
        else:
            self._last_healthy.update(pending_healthy)
            if new_snapshot is not None and not quiet:
                self._diff_baseline = new_snapshot

        daily_digest_sent = False
        if self.daily_digest_hour is not None and self._daily_digest_fn is not None and not quiet and not rejected_group:
            now_bj = self._now_bj_fn()
            today_str = now_bj.strftime("%Y-%m-%d")
            persisted = str(self._digest_state_getter() if self._digest_state_getter else "" or "").strip()
            last_sent = persisted or self._last_digest_date
            if now_bj.hour >= self.daily_digest_hour and last_sent != today_str:
                try:
                    digest_text = str(await self._daily_digest_fn() or "").strip()
                    if digest_text and await self._send_private_alert(digest_text):
                        self._last_digest_date = today_str
                        if self._digest_state_setter is not None:
                            self._digest_state_setter(today_str)
                        daily_digest_sent = True
                except Exception:
                    pass

        return {
            "enabled": True,
            "checked": True,
            "alerts_sent": alerts_sent,
            "daily_digest_sent": daily_digest_sent,
            "rejected_group_session": rejected_group,
            "quiet_hours": quiet,
            "targets": target_summary,
        }

    tick = run_once
