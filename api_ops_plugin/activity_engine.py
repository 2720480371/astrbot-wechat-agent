from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import math
import re
import secrets
from typing import Any, Callable
import uuid

if __package__:
    from .branding import (
        SITE_FUHUAYUN,
        SITE_HAINA,
        as_float,
        beijing_now,
        beijing_timestamp_str,
        beijing_today_str,
        beijing_day_bounds_ts,
        format_duration_ms,
        format_tokens,
        format_usd,
        format_usd_precise,
        is_valid_email,
        mask_code,
        mask_email,
        normalize_email,
        resolve_site_alias,
        sanitize_wechat_text,
        site_label,
    )
    from .community_store import (
        BudgetExceededError,
        CommunityStore,
        DuplicateRewardError,
    )
    from .knowledge_and_commands import (
        CustomCommandStore,
        SiteKnowledgeStore,
        seed_default_site_content,
    )
    from .security import ActorContext, AuditLogger
    from .ttl_cache import AsyncResourceCache
else:
    from branding import (
        SITE_FUHUAYUN,
        SITE_HAINA,
        as_float,
        beijing_now,
        beijing_timestamp_str,
        beijing_today_str,
        beijing_day_bounds_ts,
        format_duration_ms,
        format_tokens,
        format_usd,
        format_usd_precise,
        is_valid_email,
        mask_code,
        mask_email,
        normalize_email,
        resolve_site_alias,
        sanitize_wechat_text,
        site_label,
    )
    from community_store import (
        BudgetExceededError,
        CommunityStore,
        DuplicateRewardError,
    )
    from knowledge_and_commands import (
        CustomCommandStore,
        SiteKnowledgeStore,
        seed_default_site_content,
    )
    from security import ActorContext, AuditLogger
    from ttl_cache import AsyncResourceCache


def _unwrap_data(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _extract_redemption_code(payload: Any) -> str:
    data = _unwrap_data(payload)
    if isinstance(data, list) and data:
        return str(data[0] or "").strip()
    if isinstance(data, dict):
        for key in ("key", "code", "redemption_code"):
            val = str(data.get(key) or "").strip()
            if val:
                return val
        keys = data.get("keys") or data.get("items")
        if isinstance(keys, list) and keys:
            first = keys[0]
            if isinstance(first, str):
                return first.strip()
            if isinstance(first, dict):
                return str(first.get("key") or first.get("code") or "").strip()
    if isinstance(data, str):
        return data.strip()
    return ""


class ActivityEngine:
    """Member binding, balance/usage, checkin, lottery, growth, coupons, invites, transfer & admin ops."""

    def __init__(
        self,
        *,
        store: CommunityStore,
        knowledge: SiteKnowledgeStore,
        custom_commands: CustomCommandStore,
        sub2_client_getter: Callable[[], Any],
        newapi_client_getter: Callable[[], Any],
        audit: AuditLogger | None = None,
        cache: AsyncResourceCache | None = None,
        rng: Any = None,
    ) -> None:
        self._store = store
        self._kb = knowledge
        self._custom_cmds = custom_commands
        self._get_sub2 = sub2_client_getter
        self._get_newapi = newapi_client_getter
        self._audit = audit
        self._cache = cache or AsyncResourceCache()
        self._rng = rng or secrets.SystemRandom()

    async def _audit_event(self, record: dict[str, Any]) -> None:
        if self._audit is not None:
            await self._audit.log(record)

    @staticmethod
    def _is_group(actor: ActorContext) -> bool:
        return actor.role == "group_chat"

    def _select_binding(
        self,
        actor: ActorContext,
        site_hint: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve active binding for sender, or return descriptive error message."""
        bindings = self._store.get_bindings(actor.actor_id, include_pending=False)
        if not bindings:
            return None, "你尚未绑定网站账号。请发送：绑定 站点A 你的邮箱（或 绑定 站点B 你的邮箱）"
        if site_hint in {SITE_FUHUAYUN, SITE_HAINA}:
            for b in bindings:
                if b["site"] == site_hint:
                    return b, None
            return None, f"你尚未绑定「{site_label(site_hint)}」账号，请发送：绑定 {site_label(site_hint)} 你的邮箱"
        if len(bindings) == 1:
            return bindings[0], None
        # Default to site A when both accounts are bound unless the user specifies a site.
        for b in bindings:
            if b["site"] == SITE_FUHUAYUN:
                return b, None
        return bindings[0], None

    def _parse_site_and_int(self, tokens: list[str], *, default_num: int = 1) -> tuple[str | None, int]:
        site: str | None = None
        num = default_num
        for tok in tokens:
            alias = resolve_site_alias(tok)
            if alias in {SITE_FUHUAYUN, SITE_HAINA, "all"}:
                site = alias
            elif re.fullmatch(r"\d+", tok):
                num = int(tok)
        return site, num

    def _ensure_activity_allowed(self, actor: ActorContext, *, require_lottery: bool = False, require_checkin: bool = False) -> str | None:
        settings = self._store.get_settings()
        if not settings.get("enabled", True):
            return "当前社区活动总开关已关闭。"
        if self._is_group(actor) and not self._store.is_group_activities_enabled(actor.group_id):
            return "当前群未开启活动奖励功能。"
        if require_checkin and not settings.get("checkin_enabled", True):
            return "每日签到活动暂未开启。"
        if require_lottery and not settings.get("lottery_enabled", True):
            return "抽奖活动暂未开启。"
        return None

    # --- Account Binding ---

    async def handle_bind(self, actor: ActorContext, tokens: list[str]) -> str:
        if not tokens:
                return "用法：绑定 [站点A|站点B] <邮箱>\n例如：绑定 站点A user@example.com"

        site_pref: str | None = None
        email_arg = ""
        for tok in tokens:
            alias = resolve_site_alias(tok)
            if alias in {SITE_FUHUAYUN, SITE_HAINA}:
                site_pref = alias
            elif "@" in tok:
                email_arg = normalize_email(tok)

        if not email_arg or not is_valid_email(email_arg):
                    return "请提供有效的注册邮箱，例如：绑定 站点A user@example.com"

        sub2 = self._get_sub2()
        newapi = self._get_newapi()
        candidates: list[tuple[str, dict[str, Any]]] = []
        lookup_errors: list[str] = []

        async def _check_sub2() -> None:
            if sub2 is None:
                return
            try:
                user = await sub2.find_user_by_email(email_arg)
                if user is not None:
                    candidates.append((SITE_FUHUAYUN, user))
            except Exception:
                lookup_errors.append("站点A")

        async def _check_newapi() -> None:
            if newapi is None:
                return
            try:
                user = await newapi.find_user_by_email(email_arg)
                if user is not None:
                    candidates.append((SITE_HAINA, user))
            except Exception:
                lookup_errors.append("站点B")

        if site_pref == SITE_FUHUAYUN:
            await _check_sub2()
        elif site_pref == SITE_HAINA:
            await _check_newapi()
        else:
            await asyncio.gather(_check_sub2(), _check_newapi())

        if not candidates:
            warn = f"（注：{'、'.join(lookup_errors)} 暂不可达）" if lookup_errors else ""
            return f"未在{'对应站点' if site_pref else '站点A或站点B'}找到邮箱 {mask_email(email_arg)}。请核对注册邮箱是否正确。{warn}"

        settings = self._store.get_settings()
        auto_verify = actor.is_privileged or str(settings.get("binding_mode") or "owner_approve") == "instant"

        lines: list[str] = []
        for site_key, user_obj in candidates:
            uid = str(user_obj.get("id") or "").strip()
            uname = str(user_obj.get("username") or user_obj.get("display_name") or "").strip()
            u_email = str(user_obj.get("email") or email_arg).strip()
            verify_code = "" if auto_verify else f"{secrets.randbelow(900_000) + 100_000}"
            try:
                binding = self._store.upsert_binding(
                    wxid=actor.actor_id,
                    site=site_key,
                    site_user_id=uid,
                    email=u_email,
                    username=uname,
                    active=auto_verify,
                    verify_code=verify_code,
                )
            except ValueError as exc:
                lines.append(f"⚠️ {site_label(site_key)}：{exc}")
                continue

            await self._audit_event(
                {
                    "tier": "community",
                    "action": "bind_account",
                    "status": binding["status"],
                    "actor_id": actor.actor_id,
                    "site": site_key,
                    "site_user_id": uid,
                }
            )
            if binding["status"] == "active":
                lines.append(f"✅ {site_label(site_key)}绑定成功！账号：{mask_email(u_email)}")
            else:
                lines.append(
                    f"⏳ {site_label(site_key)}已提交绑定申请（{mask_email(u_email)}）\n"
                    f"📌 确认码：{verify_code}（10分钟内有效）\n"
                    f"请管理员发送「/绑定管理 通过 {verify_code}」完成审核后即可查询与领奖。"
                )

        if len(candidates) > 1 and site_pref is None:
            lines.append("💡 检测到你在双站均有账号，已同时处理。之后可在指令后加「站点A」或「站点B」指定站点。")
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    async def handle_unbind(self, actor: ActorContext, tokens: list[str]) -> str:
        site_hint, _ = self._parse_site_and_int(tokens)
        target_site = site_hint if site_hint in {SITE_FUHUAYUN, SITE_HAINA} else None
        removed = self._store.remove_binding(actor.actor_id, target_site)
        if removed <= 0:
            return "你当前没有可解除的绑定记录。"
        await self._audit_event(
            {
                "tier": "community",
                "action": "unbind_account",
                "actor_id": actor.actor_id,
                "site": target_site or "all",
                "removed": removed,
            }
        )
        scope = site_label(target_site) if target_site else "全部站点"
        return f"✅ 已解除你在「{scope}」的账号绑定。"

    # --- Balance & Today Usage ---

    async def get_user_group_rates(self, actor: ActorContext) -> dict[str, float] | None:
        binding = self._store.get_binding(actor.actor_id, SITE_FUHUAYUN, include_pending=False)
        sub2 = self._get_sub2()
        if binding is None or sub2 is None:
            return None
        uid = binding["site_user_id"]
        try:
            res = await self._cache.get_or_fetch(
                f"sub2:user_profile:{uid}",
                lambda: sub2.get_user_by_id(uid),
                ttl_seconds=60.0,
            )
            u = _unwrap_data(res.value)
            raw_rates = u.get("group_rates") if isinstance(u, dict) else None
            if isinstance(raw_rates, dict) and raw_rates:
                return {str(k): as_float(v, 1.0) for k, v in raw_rates.items() if v is not None}
        except Exception:
            return None
        return None

    async def handle_balance(self, actor: ActorContext, tokens: list[str]) -> str:
        site_hint, _ = self._parse_site_and_int(tokens)
        bindings = self._store.get_bindings(actor.actor_id, include_pending=False)
        if not bindings:
            return "你尚未绑定网站账号。请先发送：绑定 站点A 你的邮箱"
        if site_hint in {SITE_FUHUAYUN, SITE_HAINA}:
            bindings = [b for b in bindings if b["site"] == site_hint]
            if not bindings:
                return f"你尚未绑定「{site_label(site_hint)}」账号。"

        sub2 = self._get_sub2()
        newapi = self._get_newapi()
        lines = ["💳 我的账户余额"]

        async def _fetch_block(b: dict[str, Any]) -> str:
            if b["site"] == SITE_FUHUAYUN and sub2 is not None:
                try:
                    resp = await sub2.get_user_by_id(b["site_user_id"])
                    user = _unwrap_data(resp)
                    bal = as_float(user.get("balance"), 0.0)
                    frozen = as_float(user.get("frozen_balance"), 0.0)
                    rech = as_float(user.get("total_recharged"), 0.0)
                    ident = "" if self._is_group(actor) else f"\n绑定邮箱：{mask_email(b['email'])}"
                    rates_txt = ""
                    raw_rates = user.get("group_rates") if isinstance(user, dict) else None
                    if isinstance(raw_rates, dict) and raw_rates:
                        pairs = [f"组{k}:{as_float(v):g}x" for k, v in list(raw_rates.items())[:4]]
                        rates_txt = "\n专属倍率：" + " | ".join(pairs)
                    return (
                        f"\n🌐 站点A{ident}\n当前可用：{format_usd(bal)} | 冻结：{format_usd(frozen)}\n累计充值：{format_usd(rech)}{rates_txt}"
                    )
                except Exception:
                    return "\n⚠️ 站点A余额查询失败，请稍后重试。"
            if b["site"] == SITE_HAINA and newapi is not None:
                try:
                    resp, qpu = await asyncio.gather(
                        newapi.get_user_by_id(b["site_user_id"]),
                        newapi.get_quota_per_unit(),
                    )
                    user = _unwrap_data(resp)
                    rem_usd = as_float(user.get("quota"), 0.0) / float(qpu)
                    used_usd = as_float(user.get("used_quota"), 0.0) / float(qpu)
                    req_cnt = int(user.get("request_count") or 0)
                    grp = str(user.get("group") or "default")
                    ident = "" if self._is_group(actor) else f"\n绑定账号：{mask_email(b['email'])}"
                    return (
                        f"\n🌊 站点B（分组：{grp}）{ident}\n当前可用：{format_usd(rem_usd)} | 累计已用：{format_usd(used_usd)}\n累计请求：{req_cnt} 次"
                    )
                except Exception:
                    return "\n⚠️ 站点B余额查询失败，请稍后重试。"
            return ""

        blocks = await asyncio.gather(*(_fetch_block(b) for b in bindings))
        lines.extend(blk for blk in blocks if blk)
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    async def handle_my_subscriptions(self, actor: ActorContext) -> str:
        binding = self._store.get_binding(actor.actor_id, SITE_FUHUAYUN, include_pending=False)
        if binding is None:
            return "订阅与平台限额目前归属站点A账号，请先发送：绑定 站点A 你的邮箱"
        sub2 = self._get_sub2()
        if sub2 is None:
            return "站点A服务暂不可用。"

        uid = binding["site_user_id"]
        sub_res, quota_res, plaza_res = await asyncio.gather(
            sub2.get_user_subscriptions(uid),
            sub2.get_user_platform_quotas(uid),
            sub2.get_model_plaza(),
            return_exceptions=True,
        )
        group_names: dict[str, str] = {}
        if not isinstance(plaza_res, BaseException) and isinstance(plaza_res, dict):
            for grp in ((plaza_res.get("data") or {}).get("groups") or []):
                if isinstance(grp, dict) and grp.get("id") is not None:
                    group_names[str(grp["id"])] = sanitize_wechat_text(str(grp.get("name") or ""))

        lines = ["📦 我的站点A订阅与限额"]
        if isinstance(sub_res, BaseException):
            lines.append("\n⚠️ 订阅记录读取失败，请稍后重试。")
        else:
            subs = _unwrap_data(sub_res)
            if not isinstance(subs, list) or not subs:
                lines.append("\n当前暂无有效订阅记录。")
            else:
                for sub in subs[:6]:
                    if not isinstance(sub, dict):
                        continue
                    gid = str(sub.get("group_id") or "")
                    g_obj = sub.get("group") if isinstance(sub.get("group"), dict) else {}
                    g_name = sanitize_wechat_text(str(g_obj.get("name") or group_names.get(gid) or f"分组#{gid}"))
                    st = str(sub.get("status") or "active")
                    st_icon = "✅" if st == "active" else "⛔"
                    daily_u = as_float(sub.get("daily_usage_usd"), 0.0)
                    monthly_u = as_float(sub.get("monthly_usage_usd"), 0.0)
                    exp = str(sub.get("expires_at") or "长期")[:10]
                    lines.append(
                        f"\n{st_icon} {g_name}（{st}）\n今日已用：{format_usd_precise(daily_u)} | 本月已用：{format_usd(monthly_u)}\n到期时间：{exp}"
                    )

        if not isinstance(quota_res, BaseException) and isinstance(quota_res, dict):
            pq = (_unwrap_data(quota_res) or {}).get("platform_quotas") or []
            if isinstance(pq, list) and pq:
                lines.append("\n🎛️ 平台限额配置：")
                for item in pq[:5]:
                    if not isinstance(item, dict):
                        continue
                    plat = str(item.get("platform") or "-")
                    d_lim = item.get("daily_limit_usd")
                    m_lim = item.get("monthly_limit_usd")
                    lines.append(
                        f"  • {plat}：日限 {'不限' if d_lim is None else format_usd(d_lim)} | 月限 {'不限' if m_lim is None else format_usd(m_lim)}"
                    )

        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    async def handle_today_usage(self, actor: ActorContext, tokens: list[str]) -> str:
        site_hint, _ = self._parse_site_and_int(tokens)
        bindings = self._store.get_bindings(actor.actor_id, include_pending=False)
        if not bindings:
            return "你尚未绑定网站账号。请先发送：绑定 站点A 你的邮箱"
        if site_hint in {SITE_FUHUAYUN, SITE_HAINA}:
            bindings = [b for b in bindings if b["site"] == site_hint]
            if not bindings:
                return f"你尚未绑定「{site_label(site_hint)}」账号。"

        sub2 = self._get_sub2()
        newapi = self._get_newapi()
        s_ts, e_ts = beijing_day_bounds_ts()
        lines = [f"📊 今日用量统计（{beijing_today_str()}）"]

        async def _fetch_usage_block(b: dict[str, Any]) -> str:
            if b["site"] == SITE_FUHUAYUN and sub2 is not None:
                try:
                    resp = await sub2.get_user_usage(b["site_user_id"], period="today")
                    d = _unwrap_data(resp) if isinstance(_unwrap_data(resp), dict) else {}
                    reqs = int(d.get("total_requests") or 0)
                    toks = int(d.get("total_tokens") or 0)
                    cost = as_float(d.get("total_cost") or d.get("actual_cost"), 0.0)
                    avg_dur = format_duration_ms(d.get("avg_duration_ms"))
                    return (
                        f"\n🌐 站点A\n请求：{reqs} 次 | Token：{format_tokens(toks)}\n今日消费：{format_usd(cost)} | 平均耗时：{avg_dur}"
                    )
                except Exception:
                    return "\n⚠️ 站点A今日用量查询失败。"
            if b["site"] == SITE_HAINA and newapi is not None:
                try:
                    uname = b["username"] or b["email"]
                    stat_resp, logs_resp, qpu = await asyncio.gather(
                        newapi.get_user_log_stat(username=uname, start_timestamp=s_ts, end_timestamp=e_ts),
                        newapi.get_user_logs(username=uname, start_timestamp=s_ts, end_timestamp=e_ts, page=0, page_size=50),
                        newapi.get_quota_per_unit(),
                    )
                    stat_d = _unwrap_data(stat_resp) if isinstance(_unwrap_data(stat_resp), dict) else {}
                    log_d = _unwrap_data(logs_resp) if isinstance(_unwrap_data(logs_resp), dict) else {}
                    items = log_d.get("items") if isinstance(log_d.get("items"), list) else []
                    total_reqs = int(log_d.get("total") or len(items))
                    total_usd = as_float(stat_d.get("quota"), 0.0) / float(qpu)

                    model_stats: dict[str, dict[str, float]] = {}
                    total_toks = 0
                    for entry in items:
                        if not isinstance(entry, dict):
                            continue
                        p_t = int(entry.get("prompt_tokens") or 0)
                        c_t = int(entry.get("completion_tokens") or 0)
                        total_toks += p_t + c_t
                        m_name = str(entry.get("model_name") or "未知模型").strip()
                        slot = model_stats.setdefault(m_name, {"usd": 0.0, "reqs": 0})
                        slot["usd"] += as_float(entry.get("quota"), 0.0) / float(qpu)
                        slot["reqs"] += 1

                    block = (
                        f"\n🌊 站点B\n请求：{total_reqs} 次 | 样本 Token：{format_tokens(total_toks)}\n"
                        f"今日消费：{format_usd(total_usd)}"
                    )
                    if model_stats:
                        top_m = sorted(model_stats.items(), key=lambda kv: -kv[1]["usd"])[:5]
                        m_lines = [f"  • {m}：{format_usd(v['usd'])}（{int(v['reqs'])}次）" for m, v in top_m]
                        block += "\n常用模型：\n" + "\n".join(m_lines)
                    return block
                except Exception:
                    return "\n⚠️ 站点B今日用量查询失败。"
            return ""

        blocks = await asyncio.gather(*(_fetch_usage_block(b) for b in bindings))
        lines.extend(blk for blk in blocks if blk)
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    # --- Delivery helper (Atomic reward delivery) ---

    async def _deliver_ledger_item(
        self,
        *,
        ledger_id: int,
        site: str,
        site_user_id: str,
        amount_usd: float,
        title: str,
        reward_key: str,
    ) -> tuple[bool, str, str]:
        """Deliver reserved USD reward to site. Returns (ok, redemption_code, error_msg)."""
        if amount_usd <= 0:
            self._store.mark_reward_issued(ledger_id)
            return True, "", ""

        if site == SITE_FUHUAYUN:
            sub2 = self._get_sub2()
            if sub2 is None:
                self._store.mark_reward_failed(ledger_id, error_detail="站点A客户端不可用")
                return False, "", "站点A服务暂不可用"
            try:
                await sub2.credit_user_balance(
                    site_user_id,
                    amount_usd,
                    notes=f"微信助手活动: {title}",
                    idempotency_key=reward_key,
                )
                self._store.mark_reward_issued(ledger_id)
                return True, "", ""
            except Exception as exc:
                msg = str(exc)
                # Keep 'reserved' on ambiguous timeout so budget isn't double-spent!
                if "超时" not in msg:
                    self._store.mark_reward_failed(ledger_id, error_detail=msg)
                return False, "", msg

        newapi = self._get_newapi()
        if newapi is None:
            self._store.mark_reward_failed(ledger_id, error_detail="站点B客户端不可用")
            return False, "", "站点B服务暂不可用"
        try:
            qpu = await newapi.get_quota_per_unit()
            quota_val = max(1, int(round(amount_usd * qpu)))
            resp = await newapi.create_redemption_code(
                name=f"WeChat-{title}"[:60],
                quota=quota_val,
                count=1,
            )
            code = _extract_redemption_code(resp)
            self._store.mark_reward_issued(ledger_id, redemption_code=code)
            return True, code, ""
        except Exception as exc:
            msg = str(exc)
            if "超时" not in msg:
                self._store.mark_reward_failed(ledger_id, error_detail=msg)
            return False, "", msg

    # --- Check-in ---

    async def handle_checkin(self, actor: ActorContext, tokens: list[str]) -> str:
        denied = self._ensure_activity_allowed(actor, require_checkin=True)
        if denied:
            return denied
        site_hint, _ = self._parse_site_and_int(tokens)
        binding, err = self._select_binding(actor, site_hint)
        if err or binding is None:
            return err or "请先绑定账号。"

        site = binding["site"]
        today = beijing_today_str()
        stats = self._store.get_checkin_stats(actor.actor_id, site, bj_date=today)
        if stats["checked_today"]:
            return f"📅 你今天已经在「{site_label(site)}」签到过了（当前连签 {stats['current_streak']} 天）。明天再来吧！"

        settings = self._store.get_settings()
        min_u = float(settings.get("checkin_min_usd") or 0.01)
        max_u = max(min_u, float(settings.get("checkin_max_usd") or min_u))
        daily_usd = round(self._rng.uniform(min_u, max_u), 2)

        new_streak = stats["current_streak"] + 1
        streak_cycle = max(0, int(settings.get("streak_days") or 7))
        streak_bonus = float(settings.get("streak_bonus_usd") or 0.0)
        hit_streak = streak_cycle > 0 and streak_bonus > 0 and (new_streak % streak_cycle == 0)

        delivery_mode = "balance" if site == SITE_FUHUAYUN else "redemption"
        rewards_batch = [
            {
                "reward_key": f"checkin:{site}:{binding['site_user_id']}:{today}",
                "wxid": actor.actor_id,
                "site": site,
                "site_user_id": binding["site_user_id"],
                "category": "checkin",
                "title": f"每日签到({site_label(site)})",
                "amount_usd": daily_usd,
                "delivery_mode": delivery_mode,
            }
        ]
        if hit_streak:
            rewards_batch.append(
                {
                    "reward_key": f"streak:{site}:{binding['site_user_id']}:{today}",
                    "wxid": actor.actor_id,
                    "site": site,
                    "site_user_id": binding["site_user_id"],
                    "category": "streak",
                    "title": f"连续签到{new_streak}天加码",
                    "amount_usd": streak_bonus,
                    "delivery_mode": delivery_mode,
                }
            )

        try:
            ledger_ids = self._store.reserve_reward_batch(
                rewards=rewards_batch,
                bj_date=today,
                checkin_spec={
                    "wxid": actor.actor_id,
                    "site": site,
                    "streak_count": new_streak,
                    "reward_usd": daily_usd + (streak_bonus if hit_streak else 0.0),
                },
            )
        except (BudgetExceededError, DuplicateRewardError) as exc:
            return str(exc)

        codes: list[str] = []
        fail_notes: list[str] = []
        for idx, item in enumerate(rewards_batch):
            ok, r_code, r_err = await self._deliver_ledger_item(
                ledger_id=ledger_ids[idx],
                site=site,
                site_user_id=binding["site_user_id"],
                amount_usd=float(item["amount_usd"]),
                title=item["title"],
                reward_key=item["reward_key"],
            )
            if ok and r_code:
                codes.append(r_code)
            elif not ok:
                fail_notes.append(r_err)

        lines = [
            f"📅 {site_label(site)}签到成功！",
            f"🎁 今日获得：{format_usd(daily_usd)}",
            f"🔥 连续签到：{new_streak} 天 | 累计签到：{stats['total_days'] + 1} 天",
        ]
        if hit_streak:
            lines.append(f"🏆 触发连续 {streak_cycle} 天里程碑额外奖励：+{format_usd(streak_bonus)}！")
        if codes:
            if self._is_group(actor):
                masked = "、".join(mask_code(c) for c in codes)
                lines.append(f"🎫 站点B兑换码已生成：{masked}（请私聊发送「我的奖励」查看完整兑换码）")
            else:
                lines.append("🎫 站点B兑换码（请在网站兑换页面使用）：\n" + "\n".join(codes))
        elif not fail_notes:
            lines.append("✅ 奖励已自动充入你的账户余额！")
        if fail_notes:
            lines.append("⚠️ 上游发奖暂遇波动，系统已记录流水，请联系管理员核对。")

        # Try settling newly unlocked growth milestones
        auto_settled = await self._auto_settle_growth(actor, binding, today=today)
        if auto_settled:
            lines.extend(["", *auto_settled])

        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    # --- Lottery ---

    def _pick_prize(self, prizes: list[dict[str, Any]], *, force_grand: bool) -> dict[str, Any]:
        if force_grand:
            grands = [p for p in prizes if p.get("is_grand_prize") or float(p.get("amount_usd") or 0) > 0]
            if grands:
                grands.sort(key=lambda x: -float(x.get("amount_usd") or 0))
                return grands[0]
        weights = [max(0.0, float(p.get("weight") or 0.0)) for p in prizes]
        total_w = sum(weights)
        if total_w <= 0:
            return prizes[0]
        roll = self._rng.uniform(0.0, total_w)
        upto = 0.0
        for p, w in zip(prizes, weights):
            upto += w
            if roll <= upto:
                return p
        return prizes[-1]

    async def _sync_lottery_state(self, actor: ActorContext, binding: dict[str, Any]) -> dict[str, Any]:
        recharged: float | None = None
        if binding["site"] == SITE_FUHUAYUN and self._get_sub2() is not None:
            try:
                u = _unwrap_data(await self._get_sub2().get_user_by_id(binding["site_user_id"]))
                recharged = as_float(u.get("total_recharged"), 0.0)
            except Exception:
                recharged = None
        return self._store.get_or_sync_lottery_state(
            actor.actor_id,
            binding["site"],
            total_recharged_usd=recharged,
        )

    async def handle_lottery_count(self, actor: ActorContext, tokens: list[str]) -> str:
        denied = self._ensure_activity_allowed(actor, require_lottery=True)
        if denied:
            return denied
        site_hint, _ = self._parse_site_and_int(tokens)
        binding, err = self._select_binding(actor, site_hint)
        if err or binding is None:
            return err or "请先绑定账号。"

        st = await self._sync_lottery_state(actor, binding)
        pity_max = max(0, int(self._store.get_settings().get("lottery_pity_threshold") or 0))
        pity_line = f"\n✨ 保底进度：{st['pity_counter']}/{pity_max}（满 {pity_max} 抽必出大奖）" if pity_max > 0 else ""
        return (
            f"🎰 {site_label(binding['site'])}抽奖次数查询\n"
            f"今日免费剩余：{st['free_remaining']} 次\n"
            f"额外/充值赠送剩余：{st['extra_draws']} 次\n"
            f"当前总可用次数：{st['total_available']} 次{pity_line}\n\n"
            f"发送「抽奖」或「抽奖 5」即可开始！\n\n🕒 {beijing_timestamp_str()}"
        )

    async def handle_lottery_info(self) -> str:
        s = self._store.get_settings()
        prizes = s.get("lottery_prizes") or []
        total_w = sum(max(0.0, float(p.get("weight") or 0.0)) for p in prizes) or 1.0
        lines = [
            "🎰 社区抽奖活动说明",
            f"活动状态：{'开启中' if s.get('enabled') and s.get('lottery_enabled') else '已关闭'}",
            f"每日免费次数：{int(s.get('lottery_daily_free_draws') or 0)} 次（北京时间 0 点刷新）",
                f"充值赠送规则：站点A每累计充值 {format_usd(s.get('lottery_recharge_unit_usd'))} 赠送 1 次额外抽奖",
            f"保底机制：连续 {int(s.get('lottery_pity_threshold') or 0)} 次未出大奖时，第 {int(s.get('lottery_pity_threshold') or 0)} 次触发保底大奖！",
            "",
            "🎁 奖池列表：",
        ]
        for p in prizes:
            pct = max(0.0, float(p.get("weight") or 0.0)) / total_w * 100.0
            amt = float(p.get("amount_usd") or 0.0)
            amt_txt = format_usd(amt) if amt > 0 else "积攒保底"
            tag = " 🌟保底大奖" if p.get("is_grand_prize") else ""
            lines.append(f"  • {p['name']}（{amt_txt}，概率 {pct:.1f}%{tag}）")
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    async def handle_lottery(self, actor: ActorContext, tokens: list[str]) -> str:
        denied = self._ensure_activity_allowed(actor, require_lottery=True)
        if denied:
            return denied
        site_hint, count = self._parse_site_and_int(tokens, default_num=1)
        if count < 1 or count > 10:
            return "单次抽奖次数支持 1 到 10 次，例如：抽奖 或 抽奖 5"
        binding, err = self._select_binding(actor, site_hint)
        if err or binding is None:
            return err or "请先绑定账号。"

        site = binding["site"]
        st = await self._sync_lottery_state(actor, binding)
        if st["total_available"] < count:
            return (
                f"🎰 剩余抽奖次数不足（当前可用 {st['total_available']} 次，请求抽 {count} 次），"
                f"整批抽奖已取消，未扣除任何次数。"
            )

        settings = self._store.get_settings()
        prizes = settings.get("lottery_prizes") or []
        if not prizes:
            return "当前奖池尚未配置奖品。"
        pity_threshold = max(0, int(settings.get("lottery_pity_threshold") or 0))
        use_free = min(st["free_remaining"], count)
        use_extra = count - use_free

        pity = int(st["pity_counter"])
        drawn: list[dict[str, Any]] = []
        batch_token = uuid.uuid4().hex[:8]
        today = beijing_today_str()
        delivery_mode = "balance" if site == SITE_FUHUAYUN else "redemption"

        for i in range(count):
            force_grand = pity_threshold > 0 and (pity + 1) >= pity_threshold
            prize = self._pick_prize(prizes, force_grand=force_grand)
            if prize.get("is_grand_prize"):
                pity = 0
            else:
                pity += 1
            drawn.append(
                {
                    "prize": prize,
                    "force_grand": force_grand,
                    "reward_key": f"lottery:{site}:{binding['site_user_id']}:{batch_token}:{i}",
                    "wxid": actor.actor_id,
                    "site": site,
                    "site_user_id": binding["site_user_id"],
                    "category": "lottery" if float(prize.get("amount_usd") or 0.0) > 0 else "lottery_thanks",
                    "title": str(prize.get("name") or "抽奖奖品"),
                    "amount_usd": round(float(prize.get("amount_usd") or 0.0), 6),
                    "delivery_mode": delivery_mode if float(prize.get("amount_usd") or 0.0) > 0 else "none",
                }
            )

        try:
            ledger_ids = self._store.reserve_reward_batch(
                rewards=drawn,
                bj_date=today,
                lottery_consume={
                    "wxid": actor.actor_id,
                    "site": site,
                    "count": count,
                    "use_free": use_free,
                    "use_extra": use_extra,
                    "new_pity": pity,
                },
            )
        except (BudgetExceededError, DuplicateRewardError, ValueError) as exc:
            return str(exc)

        total_win_usd = round(sum(float(d["amount_usd"]) for d in drawn), 6)
        codes: list[str] = []
        delivery_failed = False
        win_indices = [idx for idx, item in enumerate(drawn) if float(item["amount_usd"]) > 0]
        if site == SITE_HAINA and len(win_indices) > 1 and total_win_usd > 0:
            # Batch multiple site B wins into one redemption code.
            newapi = self._get_newapi()
            first_idx = win_indices[0]
            if newapi is None:
                delivery_failed = True
                for idx in win_indices:
                    self._store.mark_reward_failed(ledger_ids[idx], error_detail="站点B客户端不可用")
            else:
                try:
                    qpu = await newapi.get_quota_per_unit()
                    quota_val = max(1, int(round(total_win_usd * qpu)))
                    resp = await newapi.create_redemption_code(
                        name=f"WeChat-抽奖{count}连抽-{today}"[:60],
                        quota=quota_val,
                        count=1,
                    )
                    code = _extract_redemption_code(resp)
                    for idx in win_indices:
                        self._store.mark_reward_issued(
                            ledger_ids[idx],
                            redemption_code=code if idx == first_idx else "",
                        )
                    if code:
                        codes.append(code)
                    else:
                        delivery_failed = True
                except Exception as exc:
                    delivery_failed = True
                    msg = str(exc)
                    if "超时" not in msg:
                        for idx in win_indices:
                            self._store.mark_reward_failed(ledger_ids[idx], error_detail=msg)
        else:
            for idx in win_indices:
                item = drawn[idx]
                ok, r_code, _ = await self._deliver_ledger_item(
                    ledger_id=ledger_ids[idx],
                    site=site,
                    site_user_id=binding["site_user_id"],
                    amount_usd=float(item["amount_usd"]),
                    title=item["title"],
                    reward_key=item["reward_key"],
                )
                if not ok:
                    delivery_failed = True
                elif r_code:
                    codes.append(r_code)

        lines = [f"🎰 {site_label(site)} {count} 连抽结果"]
        for idx, item in enumerate(drawn, start=1):
            p = item["prize"]
            amt = float(item["amount_usd"])
            p_tag = " [保底触发]" if item["force_grand"] else ""
            amt_txt = f" (+{format_usd(amt)})" if amt > 0 else ""
            lines.append(f"  {idx}. {p['name']}{amt_txt}{p_tag}")
        lines.append(f"\n💰 本次累计中奖：{format_usd(total_win_usd)} | 剩余次数：{st['total_available'] - count} 次")
        if pity_threshold > 0:
            lines.append(f"✨ 当前保底计数：{pity}/{pity_threshold}")
        if codes:
            if self._is_group(actor):
                lines.append(
                    f"🎫 共生成 {len(codes)} 个站点B兑换码（已隐藏，请私聊发送「我的奖励」查看完整兑换码）"
                )
            else:
                lines.append("🎫 站点B兑换码：\n" + "\n".join(codes))
        elif total_win_usd > 0 and delivery_failed:
            lines.append("⚠️ 部分或全部奖励发放异常，请稍后私聊「我的奖励」核对或联系管理员。")
        elif total_win_usd > 0:
            lines.append("✅ 中奖余额已自动充入你的账户！")
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    # --- Growth Tasks ---

    async def _collect_growth_metrics(self, actor: ActorContext, binding: dict[str, Any]) -> dict[str, float]:
        site = binding["site"]
        chk = self._store.get_checkin_stats(actor.actor_id, site)
        today_spend = 0.0
        if site == SITE_FUHUAYUN and self._get_sub2() is not None:
            try:
                u = _unwrap_data(await self._get_sub2().get_user_usage(binding["site_user_id"], period="today"))
                if isinstance(u, dict):
                    today_spend = as_float(u.get("total_cost") or u.get("actual_cost"), 0.0)
            except Exception:
                today_spend = 0.0
        elif site == SITE_HAINA and self._get_newapi() is not None:
            try:
                newapi = self._get_newapi()
                s_ts, e_ts = beijing_day_bounds_ts()
                st, qpu = await asyncio.gather(
                    newapi.get_user_log_stat(
                        username=binding["username"] or binding["email"],
                        start_timestamp=s_ts,
                        end_timestamp=e_ts,
                    ),
                    newapi.get_quota_per_unit(),
                )
                d = _unwrap_data(st) if isinstance(_unwrap_data(st), dict) else {}
                today_spend = as_float(d.get("quota"), 0.0) / float(qpu)
            except Exception:
                today_spend = 0.0
        return {
            "bound": 1.0,
            "streak_days": float(chk["current_streak"]),
            "total_checkin_days": float(chk["total_days"]),
            "today_spend_usd": float(today_spend),
        }

    async def _auto_settle_growth(
        self,
        actor: ActorContext,
        binding: dict[str, Any],
        *,
        today: str,
        metrics: dict[str, float] | None = None,
    ) -> list[str]:
        settings = self._store.get_settings()
        tasks = [t for t in (settings.get("growth_tasks") or []) if t.get("enabled", True)]
        if not tasks:
            return []
        m = metrics if metrics is not None else await self._collect_growth_metrics(actor, binding)
        site = binding["site"]
        settled_msgs: list[str] = []
        today_ord = beijing_now().date().fromisoformat(today).toordinal()
        delivery_mode = "balance" if site == SITE_FUHUAYUN else "redemption"

        for task in tasks:
            t_id = str(task["id"])
            mode = str(task.get("mode") or "once")
            metric = str(task.get("metric") or "")
            target = float(task.get("target") or 1)
            reward_usd = round(float(task.get("reward_usd") or 0.0), 6)
            cur_val = float(m.get(metric, 0.0))
            if target <= 0 or reward_usd <= 0 or cur_val < target:
                continue

            if mode == "once":
                rounds = [1] if not self._store.has_growth_claim(actor.actor_id, site, t_id, 1) else []
            elif mode == "daily":
                rounds = [today_ord] if not self._store.has_growth_claim(actor.actor_id, site, t_id, today_ord) else []
            elif mode == "periodic":
                max_round = int(cur_val // target)
                rounds = [
                    r
                    for r in range(1, max_round + 1)
                    if not self._store.has_growth_claim(actor.actor_id, site, t_id, r)
                ][:5]
            else:
                rounds = []

            for r_idx in rounds:
                r_key = f"growth:{site}:{binding['site_user_id']}:{t_id}:{r_idx}"
                try:
                    lids = self._store.reserve_reward_batch(
                        rewards=[
                            {
                                "reward_key": r_key,
                                "wxid": actor.actor_id,
                                "site": site,
                                "site_user_id": binding["site_user_id"],
                                "category": "growth",
                                "title": str(task["name"]),
                                "amount_usd": reward_usd,
                                "delivery_mode": delivery_mode,
                            }
                        ],
                        bj_date=today,
                        growth_claims=[
                            {
                                "wxid": actor.actor_id,
                                "site": site,
                                "task_id": t_id,
                                "round_index": r_idx,
                            }
                        ],
                    )
                except (BudgetExceededError, DuplicateRewardError):
                    break
                ok, code, _ = await self._deliver_ledger_item(
                    ledger_id=lids[0],
                    site=site,
                    site_user_id=binding["site_user_id"],
                    amount_usd=reward_usd,
                    title=str(task["name"]),
                    reward_key=r_key,
                )
                if ok:
                    extra = f"（兑换码 {mask_code(code) if self._is_group(actor) else code}）" if code else ""
                    settled_msgs.append(f"🎉 达成成长任务「{task['name']}」，自动发放 {format_usd(reward_usd)}{extra}")
        return settled_msgs

    async def handle_growth_tasks(self, actor: ActorContext, tokens: list[str]) -> str:
        denied = self._ensure_activity_allowed(actor)
        if denied:
            return denied
        site_hint, page = self._parse_site_and_int(tokens, default_num=1)
        binding, err = self._select_binding(actor, site_hint)
        if err or binding is None:
            return err or "请先绑定账号。"

        today = beijing_today_str()
        metrics = await self._collect_growth_metrics(actor, binding)
        newly = await self._auto_settle_growth(actor, binding, today=today, metrics=metrics)

        settings = self._store.get_settings()
        tasks = [t for t in (settings.get("growth_tasks") or []) if t.get("enabled", True)]
        today_ord = beijing_now().date().fromisoformat(today).toordinal()

        blocks: list[str] = []
        for t in tasks:
            t_id = str(t["id"])
            mode = str(t.get("mode") or "once")
            metric = str(t.get("metric") or "")
            target = float(t.get("target") or 1)
            cur_val = float(metrics.get(metric, 0.0))
            if mode == "once":
                done = self._store.has_growth_claim(actor.actor_id, binding["site"], t_id, 1)
                state = "✅ 已领" if done else f"进行中 ({min(cur_val, target):g}/{target:g})"
            elif mode == "daily":
                done = self._store.has_growth_claim(actor.actor_id, binding["site"], t_id, today_ord)
                state = "✅ 今日已领" if done else f"今日进度 ({min(cur_val, target):g}/{target:g})"
            else:
                rounds = int(cur_val // target) if target > 0 else 0
                state = f"循环任务（已达 {rounds} 轮，当前 {cur_val:g}）"
            blocks.append(f"🎯 {t['name']}\n奖励：{format_usd(t['reward_usd'])} | 状态：{state}")

        pages = max(1, math.ceil(len(blocks) / 5))
        if page < 1 or page > pages:
            return f"成长任务共 {pages} 页，请发送有效页码。"
        start = (page - 1) * 5
        lines = [f"🌱 {site_label(binding['site'])}成长任务"]
        if newly:
            lines.extend(["", *newly])
        lines.extend(["", "\n\n".join(blocks[start : start + 5])])
        if pages > 1:
            lines.append(f"\n📄 第 {page}/{pages} 页（发送「成长任务 {page + 1 if page < pages else 1}」翻页）")
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    # --- My Rewards, Coupons, Invites, Ranking Reward ---

    async def handle_my_rewards(self, actor: ActorContext, tokens: list[str]) -> str:
        _, page = self._parse_site_and_int(tokens, default_num=1)
        data = self._store.get_user_rewards(actor.actor_id, page=page, page_size=5)
        if data["total"] == 0:
            return f"🎁 你还没有活动领奖记录。发送「签到」或「抽奖」试试手气吧！\n\n🕒 {beijing_timestamp_str()}"

        cat_names = {
            "checkin": "每日签到",
            "streak": "连续签到加码",
            "lottery": "幸运抽奖",
            "growth": "成长任务",
            "ranking": "排行榜奖励",
        }
        summary = " | ".join(
            f"{cat_names.get(k, k)} {format_usd(v['usd'])}({v['count']}次)"
            for k, v in data["by_category"].items()
            if v["usd"] > 0
        )
        lines = [
            f"🎁 我的累计活动奖励（合计 {format_usd(data['total_usd'])}）",
            summary or "暂未领取余额奖励",
            "",
            f"📜 最近明细（第 {page} 页，共 {data['total']} 条）：",
        ]
        for item in data["items"]:
            amt_txt = format_usd(item["amount_usd"]) if item["amount_usd"] > 0 else "未中奖"
            line = f"  • [{item['bj_date']}] {site_label(item['site'])} | {item['title']}：{amt_txt}"
            if item["redemption_code"]:
                shown_code = mask_code(item["redemption_code"]) if self._is_group(actor) else item["redemption_code"]
                line += f" | 兑换码：{shown_code}"
            lines.append(line)
        if self._is_group(actor):
            lines.append("\n💡 群聊中兑换码已自动脱敏，私聊发送「我的奖励」可查看完整兑换码。")
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    async def handle_my_coupons(self, actor: ActorContext, tokens: list[str]) -> str:
        _, page = self._parse_site_and_int(tokens, default_num=1)
        blocks: list[str] = []
        sub2 = self._get_sub2()
        if sub2 is not None:
            try:
                resp = await sub2.list_promo_codes(page=page, page_size=10)
                data = _unwrap_data(resp) if isinstance(_unwrap_data(resp), dict) else {}
                items = data.get("items") if isinstance(data.get("items"), list) else []
                for p in items:
                    if not isinstance(p, dict):
                        continue
                    code = str(p.get("code") or p.get("name") or "").strip()
                    shown = mask_code(code) if self._is_group(actor) else code
                    amt = p.get("bonus_amount") or p.get("value") or p.get("discount") or "-"
                    min_req = p.get("min_amount") or p.get("threshold") or 0
                    exp = str(p.get("expires_at") or "长期有效")
                    blocks.append(f"🌐 站点A优惠券：{shown}\n优惠/面额：{amt} | 门槛：{min_req} | 有效期：{exp}")
            except Exception:
                blocks.append("⚠️ 站点A优惠券拉取失败")

        rewards = self._store.get_user_rewards(actor.actor_id, page=1, page_size=20)
        redemptions = [r for r in rewards["items"] if r.get("redemption_code")]
        for r in redemptions[:5]:
            code = mask_code(r["redemption_code"]) if self._is_group(actor) else r["redemption_code"]
            blocks.append(f"🌊 站点B活动兑换码：{code}\n来源：{r['title']} | 额度：{format_usd(r['amount_usd'])}（{r['bj_date']}）")

        if not blocks:
            return f"🎟️ 暂无可用优惠券或未使用的活动兑换码。\n\n🕒 {beijing_timestamp_str()}"
        lines = ["🎟️ 我的优惠券与活动兑换码", "", "\n\n".join(blocks[:5]), "", f"🕒 {beijing_timestamp_str()}"]
        return "\n".join(lines)

    async def handle_my_invites(self, actor: ActorContext) -> str:
        bindings = self._store.get_bindings(actor.actor_id, include_pending=False)
        if not bindings:
            return "你尚未绑定网站账号。请先发送：绑定 站点A 你的邮箱"

        sub2 = self._get_sub2()
        newapi = self._get_newapi()
        lines = ["🤝 我的邀请与返利状态"]
        for b in bindings:
            if b["site"] == SITE_FUHUAYUN and sub2 is not None:
                try:
                    hist = await sub2.get_user_balance_history(b["site_user_id"], page=1, page_size=20)
                    data = _unwrap_data(hist) if isinstance(_unwrap_data(hist), dict) else {}
                    items = data.get("items") if isinstance(data.get("items"), list) else []
                    aff_items = [x for x in items if isinstance(x, dict) and str(x.get("type")) == "affiliate_balance"]
                    aff_sum = sum(as_float(x.get("value"), 0.0) for x in aff_items)
                    lines.append(f"\n🌐 站点A\n近期邀请返利入账：{len(aff_items)} 笔，累计 {format_usd(aff_sum)}")
                except Exception:
                    lines.append("\n⚠️ 站点A邀请记录读取失败。")
            elif b["site"] == SITE_HAINA and newapi is not None:
                try:
                    u_resp, qpu = await asyncio.gather(
                        newapi.get_user_by_id(b["site_user_id"]),
                        newapi.get_quota_per_unit(),
                    )
                    u = _unwrap_data(u_resp) if isinstance(_unwrap_data(u_resp), dict) else {}
                    aff_code = str(u.get("aff_code") or "-")
                    aff_cnt = int(u.get("aff_count") or 0)
                    aff_q = as_float(u.get("aff_quota"), 0.0) / float(qpu)
                    aff_hist = as_float(u.get("aff_history_quota"), 0.0) / float(qpu)
                    lines.append(
                        f"\n🌊 站点B\n邀请码：{aff_code} | 邀请人数：{aff_cnt} 人\n待转出佣金：{format_usd(aff_q)} | 累计邀请收益：{format_usd(aff_hist)}"
                    )
                except Exception:
                    lines.append("\n⚠️ 站点B邀请状态读取失败。")
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    async def handle_invite_rules(self) -> str:
        return (
            "🤝 邀请奖励与活动规则\n\n"
            "🌐 站点A：在网站个人中心获取专属邀请链接，具体规则以站点页面为准。\n\n"
            "🌊 站点B：在网站邀请页面获取邀请码或链接，具体规则以站点页面为准。\n\n"
            "💡 注：个人微信平台暂不自动监听群成员入群邀请关系，因此不以入群事件发奖，所有返利均以官网实时结算为准。\n\n"
            f"🕒 {beijing_timestamp_str()}"
        )

    async def handle_claim_ranking_reward(self, actor: ActorContext, tokens: list[str]) -> str:
        settings = self._store.get_settings()
        if not settings.get("enabled") or not settings.get("ranking_rewards_enabled"):
            return "当前未开启排行榜领奖活动。"
        site_hint, _ = self._parse_site_and_int(tokens)
        binding, err = self._select_binding(actor, site_hint)
        if err or binding is None:
            return err or "请先绑定账号。"

        site = binding["site"]
        today = beijing_today_str()
        rewards_tiers = [float(x) for x in (settings.get("ranking_top_rewards") or [0.10, 0.05, 0.02])]
        rank_idx: int | None = None

        if site == SITE_FUHUAYUN and self._get_sub2() is not None:
            resp = await self._get_sub2().get_users_ranking(start_date=today, end_date=today, limit=10)
            ranking = (_unwrap_data(resp) or {}).get("ranking") or []
            for idx, row in enumerate(ranking[: len(rewards_tiers)], start=1):
                if str(row.get("user_id")) == str(binding["site_user_id"]):
                    rank_idx = idx
                    break
        elif site == SITE_HAINA and self._get_newapi() is not None:
            resp = await self._get_newapi().get_rankings_users(period="today", sort="tokens", limit=10)
            ranking = (_unwrap_data(resp) or {}).get("users") or []
            for idx, row in enumerate(ranking[: len(rewards_tiers)], start=1):
                if str(row.get("user_id")) == str(binding["site_user_id"]):
                    rank_idx = idx
                    break

        if rank_idx is None:
            return f"你当前尚未进入「{site_label(site)}」今日榜单前 {len(rewards_tiers)} 名，继续加油！"

        amt = round(rewards_tiers[rank_idx - 1], 6)
        r_key = f"ranking:{site}:{binding['site_user_id']}:{today}"
        delivery_mode = "balance" if site == SITE_FUHUAYUN else "redemption"
        try:
            lids = self._store.reserve_reward_batch(
                rewards=[
                    {
                        "reward_key": r_key,
                        "wxid": actor.actor_id,
                        "site": site,
                        "site_user_id": binding["site_user_id"],
                        "category": "ranking",
                        "title": f"今日榜单第{rank_idx}名奖励",
                        "amount_usd": amt,
                        "delivery_mode": delivery_mode,
                    }
                ],
                bj_date=today,
            )
        except (BudgetExceededError, DuplicateRewardError) as exc:
            return str(exc)

        ok, code, r_err = await self._deliver_ledger_item(
            ledger_id=lids[0],
            site=site,
            site_user_id=binding["site_user_id"],
            amount_usd=amt,
            title=f"今日榜单第{rank_idx}名",
            reward_key=r_key,
        )
        if not ok:
            return f"⚠️ 排行榜奖励发放失败：{r_err}"
        extra = f"\n🎫 兑换码：{mask_code(code) if self._is_group(actor) else code}" if code else "\n✅ 已自动充入你的账户！"
        return f"🏆 恭喜获得 {site_label(site)} 今日第 {rank_idx} 名奖励：{format_usd(amt)}！{extra}\n\n🕒 {beijing_timestamp_str()}"

        # --- Safe confirmed transfers (site A) ---

    async def handle_transfer_request(self, actor: ActorContext, tokens: list[str]) -> str:
        settings = self._store.get_settings()
        if not settings.get("transfer_enabled", False):
            return "当前未开启好友余额转账功能（管理员可通过 /活动配置 转账 开 启用）。"
        if len(tokens) < 2:
            return "用法：转账 <金额USD> <接收方邮箱>\n例如：转账 1.5 friend@example.com"

        try:
            amount = round(float(tokens[0]), 4)
        except ValueError:
            return "转账金额格式无效，请填写数字（单位 USD）。"
        target_email = normalize_email(tokens[1])
        if not is_valid_email(target_email):
            return "接收方邮箱格式无效。"

        min_u = float(settings.get("transfer_min_usd") or 0.1)
        max_u = float(settings.get("transfer_max_usd") or 50.0)
        daily_cap = float(settings.get("transfer_daily_limit_usd") or 100.0)
        fee_rate = max(0.0, min(0.5, float(settings.get("transfer_fee_rate") or 0.0)))
        if amount < min_u or amount > max_u:
            return f"单笔转账金额须在 {format_usd(min_u)} ~ {format_usd(max_u)} 之间。"

        binding = self._store.get_binding(actor.actor_id, SITE_FUHUAYUN, include_pending=False)
        if binding is None:
            return "余额转账目前仅支持站点A账号，请先发送：绑定 站点A 你的邮箱"
        if normalize_email(binding["email"]) == target_email:
            return "不能给自己转账。"

        used_today = self._store.get_sender_daily_transferred_usd(actor.actor_id)
        if used_today + amount > daily_cap + 1e-9:
            return f"超出每日转账限额（今日已转 {format_usd(used_today)} / 上限 {format_usd(daily_cap)}）。"

        sub2 = self._get_sub2()
        if sub2 is None:
            return "站点A服务暂不可用。"
        sender_u, recv_u = await asyncio.gather(
            sub2.get_user_by_id(binding["site_user_id"]),
            sub2.find_user_by_email(target_email),
        )
        sender_data = _unwrap_data(sender_u)
        if recv_u is None:
            return f"未找到站点A接收方账号：{mask_email(target_email)}"
        if as_float(sender_data.get("balance"), 0.0) < amount:
            return "你的站点A余额不足。"

        fee = round(amount * fee_rate, 6)
        net = round(amount - fee, 6)
        if net <= 0:
            return "扣除手续费后到账金额必须大于 0。"

        code = f"{secrets.randbelow(900_000) + 100_000}"
        self._store.create_transfer_request(
            code=code,
            sender_wxid=actor.actor_id,
            site=SITE_FUHUAYUN,
            from_user_id=binding["site_user_id"],
            from_email=binding["email"],
            to_user_id=str(recv_u["id"]),
            to_email=str(recv_u.get("email") or target_email),
            amount_usd=amount,
            fee_usd=fee,
            net_usd=net,
        )
        return (
                f"💸 请确认站点A余额转账（120秒内有效）\n"
            f"转出金额：{format_usd(amount)} | 手续费：{format_usd(fee)} | 对方实到：{format_usd(net)}\n"
            f"接收账号：{mask_email(target_email)}\n"
            f"确认请发送：确认转账 {code}\n"
            f"取消请发送：取消转账 {code}"
        )

    async def handle_transfer_confirm(self, actor: ActorContext, tokens: list[str]) -> str:
        if not tokens:
            return "用法：确认转账 <6位确认码>"
        try:
            req = self._store.consume_transfer_request(tokens[0], sender_wxid=actor.actor_id)
        except ValueError as exc:
            return str(exc)

        sub2 = self._get_sub2()
        if sub2 is None:
            self._store.finalize_transfer_request(req["code"], status="failed")
            return "站点A服务暂不可用。"

        debit_key = f"transfer:debit:{req['code']}"
        credit_key = f"transfer:credit:{req['code']}"
        try:
            await sub2.adjust_user_balance(
                req["from_user_id"],
                req["amount_usd"],
                operation="subtract",
                notes=f"微信转账转出至 {mask_email(req['to_email'])}",
                idempotency_key=debit_key,
            )
            await sub2.adjust_user_balance(
                req["to_user_id"],
                req["net_usd"],
                operation="add",
                notes=f"微信转账收款自 {mask_email(req['from_email'])}",
                idempotency_key=credit_key,
            )
        except Exception as exc:
            self._store.finalize_transfer_request(req["code"], status="failed")
            await self._audit_event(
                {"tier": "community", "action": "transfer_failed", "code": req["code"], "error": str(exc)}
            )
            return f"⚠️ 转账执行异常：{exc}"

        self._store.finalize_transfer_request(req["code"], status="completed")
        await self._audit_event(
            {
                "tier": "community",
                "action": "transfer_completed",
                "sender_wxid": actor.actor_id,
                "amount_usd": req["amount_usd"],
                "net_usd": req["net_usd"],
            }
        )
        return (
            f"✅ 转账成功！\n"
            f"已转出 {format_usd(req['amount_usd'])} 至 {mask_email(req['to_email'])}（实到 {format_usd(req['net_usd'])}）。\n\n"
            f"🕒 {beijing_timestamp_str()}"
        )

    async def handle_transfer_cancel(self, actor: ActorContext, tokens: list[str]) -> str:
        if not tokens:
            return "用法：取消转账 <6位确认码>"
        if self._store.cancel_transfer_request(tokens[0], sender_wxid=actor.actor_id):
            return "✅ 已取消该笔待确认转账。"
        return "未找到对应待确认的转账请求。"

    # --- Owner-Only Admin Management Commands ---

    def admin_knowledge(self, tokens: list[str]) -> str:
        op = (tokens[0] if tokens else "列表").strip()
        if op in {"列表", "list"}:
            entries = self._kb.list_entries()
            if not entries:
                return f"📚 知识库当前为空（上限 40 条 / 12000 字）。\n添加用法：/知识库 添加 <标题>|<关键词>|<正文>"
            lines = [f"📚 站点知识库（共 {len(entries)}/40 条，{self._kb.total_chars()}/12000 字）"]
            for e in entries[:15]:
                lines.append(f"  #{e.id} [{e.category}] {e.title}（关键词：{e.keywords or '无'}）")
            return "\n".join(lines)
        if op in {"添加", "add"}:
            raw = " ".join(tokens[1:]).strip()
            parts = [p.strip() for p in raw.split("|")]
            if len(parts) < 2:
                return "用法：/知识库 添加 标题|关键词(逗号分隔)|正文"
            title = parts[0]
            keywords = parts[1] if len(parts) >= 3 else ""
            content = parts[2] if len(parts) >= 3 else parts[1]
            entry = self._kb.add_entry(title=title, keywords=keywords, content=content)
            return f"✅ 已添加知识库条目 #{entry.id}：{entry.title}"
        if op in {"删除", "del"} and len(tokens) >= 2:
            if not tokens[1].isdigit():
                return "用法：/知识库 删除 <条目ID>"
            ok = self._kb.delete_entry(int(tokens[1]))
            return "✅ 已删除。" if ok else "未找到该知识条目。"
        if op in {"清空", "clear"}:
            cnt = self._kb.clear_entries()
            return f"✅ 已清空知识库（共移除 {cnt} 条）。"
        if op in {"初始化", "seed"}:
            st = seed_default_site_content(self._kb, self._custom_cmds)
            return (
                "✅ 已幂等初始化双站知识库与快捷指令：\n"
                f"新增知识：{st['knowledge_added']} 条（当前 {st['knowledge_total']}/40）\n"
                f"新增指令：{st['commands_added']} 条（当前 {st['commands_total']}/20）"
            )
        return "用法：/知识库 [列表 | 初始化 | 添加 标题|关键词|正文 | 删除 <ID> | 清空]"

    def admin_custom_commands(self, tokens: list[str]) -> str:
        op = (tokens[0] if tokens else "列表").strip()
        if op in {"列表", "list"}:
            cmds = self._custom_cmds.list_commands()
            if not cmds:
                return "⚡ 当前暂无自定义快捷指令。\n添加用法：/自定义命令 添加 <指令名> <回复内容>"
            lines = [f"⚡ 自定义快捷指令（{len(cmds)}/20）"]
            for c in cmds:
                lines.append(f"  • {c.command} -> {c.reply_text[:40]}")
            return "\n".join(lines)
        if op in {"初始化", "seed"}:
            st = seed_default_site_content(self._kb, self._custom_cmds)
            return (
                "✅ 已幂等初始化快捷指令与知识库：\n"
                f"新增指令：{st['commands_added']} 条（当前 {st['commands_total']}/20）\n"
                f"新增知识：{st['knowledge_added']} 条（当前 {st['knowledge_total']}/40）"
            )
        if op in {"添加", "add"} and len(tokens) >= 3:
            cmd = self._custom_cmds.set_command(tokens[1], " ".join(tokens[2:]))
            return f"✅ 已保存自定义指令「{cmd.command}」（0 Token 固定回复）。"
        if op in {"删除", "del"} and len(tokens) >= 2:
            ok = self._custom_cmds.delete_command(tokens[1])
            return "✅ 已删除该自定义指令。" if ok else "未找到该自定义指令。"
        return "用法：/自定义命令 [列表 | 初始化 | 添加 <指令名> <回复内容> | 删除 <指令名>]"

    def admin_activity_config(self, tokens: list[str]) -> str:
        op = (tokens[0] if tokens else "查看").strip()
        s = self._store.get_settings()
        if op in {"查看", "view"}:
            spent = self._store.get_today_spent_usd()
            return (
                "⚙️ 社区活动当前配置\n"
                f"总开关：{'开启' if s['enabled'] else '关闭'} | 绑定模式：{s['binding_mode']}\n"
                f"今日硬预算：{format_usd(spent)} / {format_usd(s['daily_hard_budget_usd'])}\n"
                f"签到：{'开启' if s['checkin_enabled'] else '关闭'}（{format_usd(s['checkin_min_usd'])} ~ {format_usd(s['checkin_max_usd'])}，{s['streak_days']}天连签 +{format_usd(s['streak_bonus_usd'])}）\n"
                f"抽奖：{'开启' if s['lottery_enabled'] else '关闭'}（日免 {s['lottery_daily_free_draws']} 次，充值每 {format_usd(s['lottery_recharge_unit_usd'])} 送 1 次，保底 {s['lottery_pity_threshold']} 抽）\n"
                f"榜单奖：{'开启' if s['ranking_rewards_enabled'] else '关闭'} | 好友转账：{'开启' if s['transfer_enabled'] else '关闭'}"
            )
        if op in {"预算", "budget"} and len(tokens) >= 2:
            val = float(tokens[1])
            if val < 0:
                return "预算不能为负数。"
            self._store.update_setting("daily_hard_budget_usd", val)
            return f"✅ 已将北京时间每日奖励硬预算设为 {format_usd(val)}。"
        if op in {"签到", "checkin"} and len(tokens) >= 3:
            v_min, v_max = float(tokens[1]), float(tokens[2])
            if v_min < 0 or v_max < v_min:
                return "签到金额范围无效。"
            self._store.update_setting("checkin_min_usd", v_min)
            self._store.update_setting("checkin_max_usd", v_max)
            return f"✅ 已设置每日签到范围：{format_usd(v_min)} ~ {format_usd(v_max)}。"
        if op in {"绑定模式", "bindmode"} and len(tokens) >= 2:
            mode = {"审批": "owner_approve", "审核": "owner_approve", "即时": "instant", "自动": "instant"}.get(tokens[1], tokens[1])
            if mode not in {"owner_approve", "instant"}:
                return "绑定模式仅支持：审批 | 即时"
            self._store.update_setting("binding_mode", mode)
            return f"✅ 绑定审核模式已更新为：{mode}"
        if op in {"转账", "transfer"} and len(tokens) >= 2:
            on = tokens[1] in {"开", "开启", "on", "true", "1"}
            self._store.update_setting("transfer_enabled", on)
            return f"✅ 站点A好友余额转账已{'开启' if on else '关闭'}。"
        if op in {"榜单奖", "ranking"} and len(tokens) >= 2:
            on = tokens[1] in {"开", "开启", "on", "true", "1"}
            self._store.update_setting("ranking_rewards_enabled", on)
            return f"✅ 今日榜单自动领奖已{'开启' if on else '关闭'}。"
        if op in {"开关", "toggle"} and len(tokens) >= 2:
            on = tokens[1] in {"开", "开启", "on", "true", "1"}
            self._store.update_setting("enabled", on)
            return f"✅ 社区活动总开关已{'开启' if on else '关闭'}。"
        if op in {"模板", "template"} and len(tokens) >= 2:
            budget = float(tokens[2]) if len(tokens) >= 3 else None
            ns = self._store.apply_template(tokens[1], daily_hard_budget_usd=budget)
            return f"✅ 已应用「{tokens[1]}」活动模板！当前每日硬预算：{format_usd(ns['daily_hard_budget_usd'])}。"
        return "用法：/活动配置 [查看 | 预算 <USD> | 签到 <min> <max> | 绑定模式 <审批|即时> | 转账 <开|关> | 榜单奖 <开|关> | 模板 <轻量|活跃> [预算] | 开关 <开|关>]"

    async def admin_bindings(self, tokens: list[str]) -> str:
        op = (tokens[0] if tokens else "列表").strip()
        if op in {"列表", "list"}:
            items = self._store.list_all_bindings(status="active", limit=20)
            if not items:
                return "👥 当前暂无已激活的微信账号绑定。"
            lines = [f"👥 已激活绑定（共展示最近 {len(items)} 条）"]
            for b in items:
                lines.append(f"  • {b['wxid']} | {site_label(b['site'])} | {b['email']} (UID:{b['site_user_id']})")
            return "\n".join(lines)
        if op in {"待审", "pending"}:
            items = self._store.list_all_bindings(status="pending", limit=20)
            if not items:
                return "✅ 当前没有待审核的绑定申请。"
            lines = ["⏳ 待审核绑定列表："]
            for b in items:
                lines.append(f"  • 码 {b['verify_code']} | {b['wxid']} | {site_label(b['site'])} | {b['email']}")
            return "\n".join(lines)
        if op in {"通过", "approve"} and len(tokens) >= 2:
            approved = self._store.approve_binding_code(tokens[1])
            await self._audit_event(
                {"tier": "admin", "action": "approve_binding", "wxid": approved["wxid"], "site": approved["site"]}
            )
            return f"✅ 已通过绑定：{approved['wxid']} -> {site_label(approved['site'])} ({approved['email']})"
        if op in {"解绑", "unbind"} and len(tokens) >= 2:
            site = resolve_site_alias(tokens[2]) if len(tokens) >= 3 else None
            cnt = self._store.remove_binding(tokens[1], site if site in {SITE_FUHUAYUN, SITE_HAINA} else None)
            await self._audit_event({"tier": "admin", "action": "admin_unbind", "wxid": tokens[1], "removed": cnt})
            return f"✅ 已解除 {tokens[1]} 的 {cnt} 条绑定记录。"
        return "用法：/绑定管理 [列表 | 待审 | 通过 <6位码> | 解绑 <wxid> [站点]]"

    def admin_reward_report(self, tokens: list[str]) -> str:
        scope = (tokens[0] if tokens else "7天").strip()
        today_dt = beijing_now().date()
        if scope in {"今天", "today"}:
            start_d = end_d = today_dt
        elif scope in {"昨天", "yesterday"}:
            start_d = end_d = today_dt - timedelta(days=1)
        elif scope in {"30天", "30d"}:
            end_d = today_dt
            start_d = today_dt - timedelta(days=29)
        elif scope in {"本月", "month"}:
            end_d = today_dt
            start_d = today_dt.replace(day=1)
        else:
            end_d = today_dt
            start_d = today_dt - timedelta(days=6)
        rep = self._store.query_reward_report(start_date=start_d.isoformat(), end_date=end_d.isoformat())
        lines = [
            f"📊 活动奖励报表（{rep['start_date']} ~ {rep['end_date']}）",
            f"实发余额：{format_usd(rep['total_usd'])} | 领奖人数：{rep['unique_users']} 人 | 记录数：{rep['entry_count']} 条",
            f"站点B兑换码发放：{rep['redemption_count']} 个",
        ]
        if rep["by_category"]:
            lines.append("\n按来源分布：")
            for row in rep["by_category"]:
                lines.append(f"  • {row['category']}：{format_usd(row['usd'])}（{row['count']} 笔）")
        if rep["top_users"]:
            lines.append("\n领取 Top 5：")
            for u in rep["top_users"][:5]:
                lines.append(f"  • {u['wxid']}：{format_usd(u['usd'])}（{u['count']} 笔）")
        lines.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(lines)

    async def admin_overview(self, sub2: Any, newapi: Any) -> str:
        s = self._store.get_settings()
        spent = self._store.get_today_spent_usd()
        active_b = len(self._store.list_all_bindings(status="active", limit=200))
        pending_b = len(self._store.list_all_bindings(status="pending", limit=200))
        kb_cnt = self._kb.count_entries()
        cmd_cnt = len(self._custom_cmds.list_commands())

        async def _chk(cli: Any) -> str:
            if cli is None:
                return "❌"
            try:
                await cli.health_check()
                return "✅"
            except Exception:
                return "⚠️"

        sub2_ok, newapi_ok = await asyncio.gather(_chk(sub2), _chk(newapi))
        return (
            "🧭 微信双站机器人运行总览\n\n"
            f"站点连通性：站点A {sub2_ok}  |  站点B {newapi_ok}\n"
            f"绑定模式：{s['binding_mode']}  |  活动总开关：{'开启' if s['enabled'] else '关闭'}\n"
            f"今日活动预算：{format_usd(spent)} / {format_usd(s['daily_hard_budget_usd'])}\n"
            f"已激活绑定：{active_b} 条  |  待审核绑定：{pending_b} 条\n"
            f"知识库：{kb_cnt}/40 条  |  自定义指令：{cmd_cnt}/20 条\n"
            "开群提示：/微信白名单 加群 <群ID> 与 /微信白名单 群回复 开\n\n"
            f"🕒 {beijing_timestamp_str()}"
        )

    async def admin_daily_digest(self, sub2: Any, newapi: Any) -> str:
        today = beijing_today_str()
        s_ts, e_ts = beijing_day_bounds_ts()
        settings = self._store.get_settings()
        spent = self._store.get_today_spent_usd()
        active_b = len(self._store.list_all_bindings(status="active", limit=500))
        lines = [f"📅 双站每日运维日报（{today}）"]

        sub2_coro = (
            asyncio.gather(
                sub2.get_dashboard_stats(),
                sub2.get_ops_overview(),
                sub2.get_ops_account_availability(),
                sub2.get_dashboard_models(start_date=today, end_date=today, timezone_name="Asia/Shanghai"),
                return_exceptions=True,
            )
            if sub2 is not None
            else None
        )
        newapi_coro = (
            asyncio.gather(
                newapi.list_channels(page=0, page_size=100),
                newapi.get_global_log_stat(start_timestamp=s_ts, end_timestamp=e_ts),
                newapi.get_quota_per_unit(),
                newapi.get_rankings_models(period="today", limit=3),
                return_exceptions=True,
            )
            if newapi is not None
            else None
        )
        gathered = await asyncio.gather(
            sub2_coro if sub2_coro is not None else asyncio.sleep(0),
            newapi_coro if newapi_coro is not None else asyncio.sleep(0),
            return_exceptions=True,
        )

        if sub2 is not None and isinstance(gathered[0], (list, tuple)) and len(gathered[0]) == 4:
            st_r, ov_r, av_r, mod_r = gathered[0]
            lines.extend(["", "🌐 站点A今日概况"])
            if not isinstance(st_r, BaseException) and not isinstance(ov_r, BaseException):
                st = _unwrap_data(st_r) if isinstance(_unwrap_data(st_r), dict) else {}
                ov = _unwrap_data(ov_r) if isinstance(_unwrap_data(ov_r), dict) else {}
                lines.append(
                    f"健康评分：{ov.get('health_score', '-')} | 请求：{st.get('today_requests', 0)} 次 | 实收：{format_usd(st.get('today_actual_cost'))} | 平均耗时：{format_duration_ms(st.get('average_duration_ms'))}"
                )
            else:
                lines.append("⚠️ 核心指标拉取异常")
            if not isinstance(av_r, BaseException) and isinstance(av_r, dict):
                acc_map = (_unwrap_data(av_r) or {}).get("account") or {}
                unhealthy_cnt = sum(
                    1
                    for info in (acc_map.values() if isinstance(acc_map, dict) else [])
                    if isinstance(info, dict)
                    and (
                        not info.get("is_available", True)
                        or info.get("has_error")
                        or info.get("is_rate_limited")
                        or info.get("is_overloaded")
                    )
                )
                lines.append(f"异常/限流账号：{unhealthy_cnt} 个")
            if not isinstance(mod_r, BaseException) and isinstance(mod_r, dict):
                models = ((_unwrap_data(mod_r) or {}).get("models") or [])[:3]
                if models:
                    top_txt = "、".join(
                        f"{sanitize_wechat_text(str(m.get('model') or '?'))}({m.get('requests', 0)}次/{format_usd(m.get('actual_cost'))})"
                        for m in models
                        if isinstance(m, dict)
                    )
                    if top_txt:
                        lines.append(f"热门模型 Top 3：{top_txt}")

        if newapi is not None and isinstance(gathered[1], (list, tuple)) and len(gathered[1]) == 4:
            ch_r, stat_r, qpu_r, rank_r = gathered[1]
            lines.extend(["", "🌊 站点B今日概况"])
            qpu = int(qpu_r) if not isinstance(qpu_r, BaseException) else 500_000
            if not isinstance(stat_r, BaseException) and isinstance(stat_r, dict):
                sd = _unwrap_data(stat_r) if isinstance(_unwrap_data(stat_r), dict) else {}
                today_usd = as_float(sd.get("quota"), 0.0) / float(qpu)
                lines.append(
                    f"今日实耗：{format_usd(today_usd)} | RPM：{sd.get('rpm', '-')} | TPM：{format_tokens(sd.get('tpm'))}"
                )
            if not isinstance(ch_r, BaseException) and isinstance(ch_r, dict):
                items = ((_unwrap_data(ch_r) or {}).get("items") or [])
                en_cnt = sum(1 for c in items if isinstance(c, dict) and int(c.get("status") or 0) == 1)
                dis_cnt = sum(1 for c in items if isinstance(c, dict) and int(c.get("status") or 0) != 1)
                lines.append(f"渠道状态：✅ 启用 {en_cnt} / ⛔ 禁用 {dis_cnt}")
            if not isinstance(rank_r, BaseException) and isinstance(rank_r, dict):
                r_models = ((_unwrap_data(rank_r) or {}).get("models") or [])[:3]
                if r_models:
                    top_na = "、".join(
                        f"{sanitize_wechat_text(str(m.get('model_name') or '?'))}({m.get('call_count', 0)}次/{format_usd(as_float(m.get('total_quota'), 0.0) / float(qpu))})"
                        for m in r_models
                        if isinstance(m, dict)
                    )
                    if top_na:
                        lines.append(f"热门模型 Top 3：{top_na}")

        lines.extend(
            [
                "",
                "🎁 微信社区活动",
                f"今日预算：{format_usd(spent)} / {format_usd(settings['daily_hard_budget_usd'])} | 已激活绑定：{active_b} 条",
                "",
                f"🕒 {beijing_timestamp_str()}",
            ]
        )
        return "\n".join(lines)

    async def admin_diagnostics(self, sub2: Any, newapi: Any) -> str:
        today = beijing_today_str()
        s_ts, e_ts = beijing_day_bounds_ts()
        sections = [f"🩺 双站运维深度巡检（{today}）"]

        sub2_tasks = (
            asyncio.gather(
                sub2.get_dashboard_stats(),
                sub2.get_ops_overview(),
                sub2.get_ops_account_availability(),
                sub2.get_dashboard_groups(start_date=today, end_date=today, timezone_name="Asia/Shanghai"),
                return_exceptions=True,
            )
            if sub2 is not None
            else None
        )
        newapi_tasks = (
            asyncio.gather(
                newapi.list_channels(page=0, page_size=100),
                newapi.get_global_log_stat(start_timestamp=s_ts, end_timestamp=e_ts),
                newapi.get_quota_per_unit(),
                return_exceptions=True,
            )
            if newapi is not None
            else None
        )

        gathered = await asyncio.gather(
            sub2_tasks if sub2_tasks is not None else asyncio.sleep(0),
            newapi_tasks if newapi_tasks is not None else asyncio.sleep(0),
            return_exceptions=True,
        )

        if sub2 is not None and isinstance(gathered[0], (list, tuple)) and len(gathered[0]) == 4:
            st_r, ov_r, av_r, grp_r = gathered[0]
            sections.extend(["", "🌐 站点A巡检"])
            if not isinstance(st_r, BaseException) and not isinstance(ov_r, BaseException):
                st = _unwrap_data(st_r) if isinstance(_unwrap_data(st_r), dict) else {}
                ov = _unwrap_data(ov_r) if isinstance(_unwrap_data(ov_r), dict) else {}
                sys_m = ov.get("system_metrics") if isinstance(ov.get("system_metrics"), dict) else {}
                sections.append(
                    f"健康评分：{ov.get('health_score', '-')} | CPU {sys_m.get('cpu_usage_percent', '-')}% | 内存 {sys_m.get('memory_used_mb', '-')}/{sys_m.get('memory_total_mb', '-')}MB"
                )
                sections.append(
                    f"今日请求：{st.get('today_requests', 0)} | 实收：{format_usd(st.get('today_actual_cost'))} | 平均耗时：{format_duration_ms(st.get('average_duration_ms'))}"
                )
            else:
                sections.append("⚠️ 站点A核心指标拉取异常")

            if not isinstance(av_r, BaseException) and isinstance(av_r, dict):
                acc_map = (_unwrap_data(av_r) or {}).get("account") or {}
                unhealthy: list[str] = []
                if isinstance(acc_map, dict):
                    for info in acc_map.values():
                        if not isinstance(info, dict):
                            continue
                        bad = (
                            not info.get("is_available", True)
                            or info.get("has_error")
                            or info.get("is_rate_limited")
                            or info.get("is_overloaded")
                        )
                        if bad:
                            reasons = []
                            if info.get("has_error"):
                                reasons.append("异常")
                            if info.get("is_rate_limited"):
                                reasons.append("限流")
                            if info.get("is_overloaded"):
                                reasons.append("过载")
                            if info.get("status") not in {None, "active"}:
                                reasons.append(str(info.get("status")))
                            r_str = "/".join(reasons) or "不可用"
                            name = sanitize_wechat_text(str(info.get("account_name") or f"账号#{info.get('account_id')}"))
                            unhealthy.append(f"{name}[{r_str}]")
                if unhealthy:
                    sections.append("⚠️ 异常/受限账号：" + "、".join(unhealthy[:8]) + (f" 等共{len(unhealthy)}个" if len(unhealthy) > 8 else ""))
                else:
                    sections.append("✅ 所有上游调度账号可用")

            if not isinstance(grp_r, BaseException) and isinstance(grp_r, dict):
                groups = (_unwrap_data(grp_r) or {}).get("groups") or []
                if groups:
                    top3 = [
                        f"{sanitize_wechat_text(str(g.get('group_name') or g.get('group_id')))}({g.get('requests', 0)}次/{format_usd(g.get('actual_cost'))})"
                        for g in groups[:3]
                        if isinstance(g, dict)
                    ]
                    if top3:
                        sections.append("繁忙分组 Top 3：" + "；".join(top3))

        if newapi is not None and isinstance(gathered[1], (list, tuple)) and len(gathered[1]) == 3:
            ch_r, stat_r, qpu_r = gathered[1]
            sections.extend(["", "🌊 站点B巡检"])
            qpu = int(qpu_r) if not isinstance(qpu_r, BaseException) else 500_000
            if not isinstance(stat_r, BaseException) and isinstance(stat_r, dict):
                sd = _unwrap_data(stat_r) if isinstance(_unwrap_data(stat_r), dict) else {}
                today_usd = as_float(sd.get("quota"), 0.0) / float(qpu)
                sections.append(
                    f"今日实耗：{format_usd(today_usd)} | RPM：{sd.get('rpm', '-')} | TPM：{format_tokens(sd.get('tpm'))}"
                )
            if not isinstance(ch_r, BaseException) and isinstance(ch_r, dict):
                items = ((_unwrap_data(ch_r) or {}).get("items") or [])
                enabled = [c for c in items if isinstance(c, dict) and int(c.get("status") or 0) == 1]
                disabled = [c for c in items if isinstance(c, dict) and int(c.get("status") or 0) != 1]
                sections.append(f"渠道状态：✅ 启用 {len(enabled)} / ⛔ 禁用 {len(disabled)}（共 {len(items)}）")
                if disabled:
                    d_list = [f"#{c.get('id')} {sanitize_wechat_text(str(c.get('name') or ''))}" for c in disabled[:8]]
                    sections.append("禁用渠道列表：" + "、".join(d_list) + (f" 等共{len(disabled)}个" if len(disabled) > 8 else ""))
            else:
                sections.append("⚠️ 站点B渠道巡检异常")

        sections.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(sections)

    def admin_group_policy(self, tokens: list[str]) -> str:
        op = (tokens[0] if tokens else "列表").strip()
        if op in {"列表", "list"}:
            policies = self._store.get_settings().get("group_policies") or {}
            if not policies:
                return "📌 当前所有群默认开启活动与查询（未配置单独群策略）。\n用法：/群策略 <群ID> 活动 开|关"
            lines = ["📌 已配置的群策略："]
            for gid, cfg in policies.items():
                act = cfg.get("activities_enabled", True) if isinstance(cfg, dict) else True
                lines.append(f"  • {gid}：活动奖励={'开启' if act else '关闭'}")
            return "\n".join(lines)
        if len(tokens) >= 3 and tokens[1] in {"活动", "activity"}:
            on = tokens[2] in {"开", "开启", "on", "true", "1"}
            self._store.set_group_activity_enabled(tokens[0], on)
            return f"✅ 已设置群 {tokens[0]} 活动奖励为{'开启' if on else '关闭'}。"
        return "用法：/群策略 [列表 | <群ID> 活动 <开|关>]"
