from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
import re
import time
from typing import Any, Callable, Iterable

if __package__:
    from .branding import (
        SITE_FUHUAYUN,
        SITE_HAINA,
        as_float,
        beijing_timestamp_str,
        beijing_today_str,
        format_duration_ms,
        format_tokens,
        format_usd,
        format_usd_precise,
        is_peak_window_now,
        mask_email,
        resolve_site_alias,
        sanitize_wechat_text,
    )
    from .ttl_cache import AsyncResourceCache, CacheFetchResult
else:
    from branding import (
        SITE_FUHUAYUN,
        SITE_HAINA,
        as_float,
        beijing_timestamp_str,
        beijing_today_str,
        format_duration_ms,
        format_tokens,
        format_usd,
        format_usd_precise,
        is_peak_window_now,
        mask_email,
        resolve_site_alias,
        sanitize_wechat_text,
    )
    from ttl_cache import AsyncResourceCache, CacheFetchResult


PAGE_SIZE = 5
MODEL_LIST_PAGE_SIZE = 10
FOLLOWUP_TTL_SECONDS = 600.0
_TIER_EXPR_RE = re.compile(r'tier\(\s*"([^"]+)"\s*,\s*([^)]+)\)')
_FIXED_EXPR_RE = re.compile(r"fixed\(\s*([0-9]+(?:\.[0-9]+)?)\s*\)")
_VAR_MULT_RE = re.compile(r"\b(p|c|cr|cc|cc12h|img|img_o)\s*\*\s*([0-9]+(?:\.[0-9]+)?)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _normalize_search(text: str) -> str:
    return re.sub(r"[-_\s.:/]+", "", str(text or "").strip().lower())


def _match_score(candidate: str, query: str) -> int:
    c_low = candidate.strip().lower()
    q_low = query.strip().lower()
    if not c_low or not q_low:
        return 0
    if c_low == q_low:
        return 100
    if c_low.startswith(q_low):
        return 80
    if q_low in c_low:
        return 60
    c_norm = _normalize_search(c_low)
    q_norm = _normalize_search(q_low)
    if c_norm == q_norm:
        return 90
    if q_norm and q_norm in c_norm:
        return 45
    return 0


def render_help_menu(
    *,
    is_privileged: bool,
    is_group: bool,
    custom_commands: Iterable[str] = (),
) -> str:
    sections: list[str] = [
        "📖 双站助手指令菜单",
        "🌐 支持站点：站点A、站点B（指令中可附加站点名）",
        "",
        "📌 站点查询",
        "价格 <模型名> [页码]  查看双站模型费率、阶梯价与倍率",
        "模型 [关键词] [页码]  搜索双站全部可用模型",
        "渠道状态 [页码]  查看双站健康评分与渠道运行状态",
        "热门模型 [站点]  查看今日热门模型调用榜",
        "今日排行榜 [站点A|站点B]  查看今日用量与消费榜",
        "公告 [站点]  查看双站最新官方公告",
        "下一页 / 上一页 / 第N页 / 再查一次 / 换成 <模型>  10分钟内快捷翻页",
        "",
        "👤 个人与绑定",
        "绑定 [站点A|站点B] <邮箱>  绑定你的账号",
        "解绑 [站点A|站点B]  解除账号绑定",
        "我的余额（或 余额）  查看账户余额与个人倍率",
        "群内 @机器人 帮我充值到站点A/站点B  备注用户名或登录邮箱，到账后按部署配置的比率加余额",
        "我的订阅  查看站点A有效订阅与限额进度",
        "今日用量  查看今日请求、Token 与消费",
        "我的奖励 [页码]  查看签到/抽奖/任务发放记录",
        "我的优惠券 [页码]  查看官网优惠券与活动兑换码",
        "我的邀请  查看邀请码、人数与累计返利",
        "/压缩（或 /compact）  手动压缩当前对话历史，保持回复轻快",
        "",
        "🎁 社区活动",
        "签到 [站点A|站点B]  每日签到领额度与连签奖励",
        "抽奖 [1-10] [站点]  使用免费/充值赠送次数抽奖",
        "抽奖次数 / 抽奖活动  查看剩余次数、保底与奖池",
        "成长任务 [页码]  查看并结算阶段成长奖励",
        "领取榜单奖励 [站点]  领取今日排行榜前列奖励",
        "邀请奖励  查看双站邀请与活动规则",
        "转账 <金额> <邮箱>  发起站点A好友余额转账（需开启并确认）",
    ]
    custom_list = [str(c).strip() for c in custom_commands if str(c or "").strip()]
    if custom_list:
        sections.extend(["", "⚡ 快捷自定义指令", "  ".join(custom_list)])
    if is_privileged and not is_group:
        sections.extend(
            [
                "",
                "🛠️ 主人运维与管理（仅私聊/WebUI）",
        "/api 状态  |  /站点A 状态/账号/模型  |  /站点B 状态/渠道/令牌",
                "/巡检  |  /日报  |  /机器人总览  |  /奖励报表 [今天|昨天|7天|30天|本月]",
                "/知识库 列表|初始化|添加|删除|清空  管理智能问答参考库",
                "/自定义命令 列表|添加|删除  管理固定快捷回复",
                "/活动配置 查看|预算|签到|绑定模式|转账|榜单奖|模板|开关",
                "/充值核对 <单号>  查询收款、入账及待核对状态（不会重复加额）",
                "/绑定管理 列表|待审|通过 <6位码>|解绑 <wxid> [站点]",
                "/群策略 列表|<群ID> 活动 开|关",
                "/确认 <6位码>  |  /取消 [6位码]  管理写操作二次确认",
            ]
        )
    sections.extend(["", f"🕒 {beijing_timestamp_str()}"])
    return "\n".join(sections)


def _paginate_blocks(
    blocks: list[str],
    *,
    page: int,
    header: str,
    command_hint: str,
    page_size: int = PAGE_SIZE,
) -> str:
    total = len(blocks)
    if total == 0:
        return f"{header}\n暂无匹配结果。\n\n🕒 {beijing_timestamp_str()}"
    pages = max(1, math.ceil(total / page_size))
    if page < 1 or page > pages:
        return f"{header}\n当前共有 {pages} 页，请发送有效页码（例如：第 1 页）。\n\n🕒 {beijing_timestamp_str()}"
    start = (page - 1) * page_size
    end = min(total, start + page_size)
    parts = [header, ""]
    parts.append("\n\n".join(blocks[start:end]))
    if pages > 1:
        nav = f"📄 第 {page}/{pages} 页（共 {total} 条）"
        if page < pages:
            nav += f"\n发送「下一页」或「{command_hint} {page + 1}」继续查看"
        elif page > 1:
            nav += "\n发送「上一页」返回上一页"
        parts.extend(["", nav])
    parts.extend(["", f"🕒 {beijing_timestamp_str()}"])
    return "\n".join(parts)


def _stale_note(results: Iterable[CacheFetchResult]) -> str:
    max_age = 0.0
    any_stale = False
    for r in results:
        if r.is_stale:
            any_stale = True
            max_age = max(max_age, r.age_seconds)
    if not any_stale:
        return ""
    mins = max(1, int(round(max_age / 60.0)))
    return f"⏳ 上游暂波动，当前展示约 {mins} 分钟前缓存快照"


def _has_token_prices(pricing: Any) -> bool:
    if not isinstance(pricing, dict):
        return False
    return any(
        as_float(pricing.get(k), 0.0) > 0
        for k in ("input_price", "output_price", "cache_read_price", "cache_write_price")
    )


def _format_sub2_price_blocks(
    payload: dict[str, Any],
    query: str,
    *,
    user_group_rates: dict[str, float] | None = None,
) -> list[tuple[int, str, str]]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return []

    by_model: dict[str, dict[str, Any]] = {}
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        grp_id = str(grp.get("id") or "")
        grp_name = sanitize_wechat_text(str(grp.get("name") or f"分组#{grp_id or '?'}"))
        platform = str(grp.get("platform") or "").strip()
        rate = as_float(grp.get("rate_multiplier"), 1.0)
        peak_enabled = bool(grp.get("peak_rate_enabled", False))
        peak_start = str(grp.get("peak_start") or "").strip()
        peak_end = str(grp.get("peak_end") or "").strip()
        peak_mult = as_float(grp.get("peak_rate_multiplier"), 1.0)
        peak_now = is_peak_window_now(
            peak_enabled=peak_enabled,
            peak_start=peak_start,
            peak_end=peak_end,
        )
        eff_rate = rate * peak_mult if peak_now else rate
        personal_rate = None
        if user_group_rates and grp_id in user_group_rates:
            personal_rate = as_float(user_group_rates[grp_id], rate)

        models = grp.get("models")
        if not isinstance(models, list):
            continue
        for item in models:
            if isinstance(item, str):
                m_name = item.strip()
                m_plat = platform
                pricing: dict[str, Any] = {}
                official: dict[str, Any] = {}
            elif isinstance(item, dict):
                m_name = str(item.get("name") or item.get("id") or "").strip()
                m_plat = str(item.get("platform") or platform).strip()
                pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
                official = item.get("official_pricing") if isinstance(item.get("official_pricing"), dict) else {}
            else:
                continue
            if not m_name:
                continue
            score = _match_score(m_name, query)
            if score <= 0:
                continue

            slot = by_model.setdefault(
                m_name,
                {
                    "score": score,
                    "model": m_name,
                    "platform": m_plat,
                    "official_pricing": {},
                    "token_pricing": {},
                    "per_req_price": 0.0,
                    "groups": [],
                },
            )
            slot["score"] = max(slot["score"], score)
            if _has_token_prices(official) and not _has_token_prices(slot["official_pricing"]):
                slot["official_pricing"] = official
            if _has_token_prices(pricing) and not _has_token_prices(slot["token_pricing"]):
                slot["token_pricing"] = pricing
            g_billing = str(pricing.get("billing_mode") or "token").strip().lower()
            g_per_req = as_float(pricing.get("per_request_price"), 0.0)
            if g_billing == "per_request" and g_per_req > 0 and slot["per_req_price"] <= 0:
                slot["per_req_price"] = g_per_req

            slot["groups"].append(
                {
                    "name": grp_name,
                    "rate": rate,
                    "eff_rate": eff_rate,
                    "personal_rate": personal_rate,
                    "billing_mode": g_billing,
                    "per_request_price": g_per_req,
                    "has_token_pricing": _has_token_prices(pricing),
                    "peak_enabled": peak_enabled,
                    "peak_start": peak_start,
                    "peak_end": peak_end,
                    "peak_mult": peak_mult,
                    "peak_now": peak_now,
                }
            )

    out: list[tuple[int, str, str]] = []
    for m_name, info in by_model.items():
        base_pricing = info["official_pricing"] if _has_token_prices(info["official_pricing"]) else info["token_pricing"]
        has_tok = _has_token_prices(base_pricing)
        per_req = info["per_req_price"]

        free_groups = [
            g for g in info["groups"]
            if g["billing_mode"] == "per_request" and g["per_request_price"] <= 0 and not g["has_token_pricing"]
        ]
        paid_groups = sorted(
            [g for g in info["groups"] if g not in free_groups],
            key=lambda g: g["personal_rate"] if g["personal_rate"] is not None else g["eff_rate"],
        )

        lines = [f"🌐 站点A | 🤖 {m_name}" + (f"（{info['platform']}）" if info["platform"] else "")]
        if has_tok:
            in_1m = as_float(base_pricing.get("input_price"), 0.0) * 1_000_000.0
            out_1m = as_float(base_pricing.get("output_price"), 0.0) * 1_000_000.0
            cache_r_1m = as_float(base_pricing.get("cache_read_price"), 0.0) * 1_000_000.0
            cache_w_1m = as_float(base_pricing.get("cache_write_price"), 0.0) * 1_000_000.0
            price_parts = [
                f"输入 {format_usd_precise(in_1m)}/1M",
                f"输出 {format_usd_precise(out_1m)}/1M",
            ]
            if cache_r_1m > 0:
                price_parts.append(f"缓存读 {format_usd_precise(cache_r_1m)}/1M")
            if cache_w_1m > 0:
                price_parts.append(f"缓存写 {format_usd_precise(cache_w_1m)}/1M")
            lines.append("官方基准（1x）：" + " | ".join(price_parts))

            intervals = base_pricing.get("intervals")
            if isinstance(intervals, list) and len(intervals) > 1:
                tier_desc = []
                for iv in intervals[:3]:
                    if not isinstance(iv, dict):
                        continue
                    t_lbl = str(iv.get("tier_label") or "").strip()
                    t_in = as_float(iv.get("input_price"), 0.0) * 1_000_000.0
                    t_out = as_float(iv.get("output_price"), 0.0) * 1_000_000.0
                    if t_lbl and (t_in > 0 or t_out > 0):
                        tier_desc.append(f"{t_lbl} {format_usd_precise(t_in)}/{format_usd_precise(t_out)}")
                if tier_desc:
                    lines.append("上下文阶梯：" + "；".join(tier_desc))
        elif per_req > 0:
            lines.append(f"计费方式：按次计费 | 基础 {format_usd_precise(per_req)}/次")
        else:
            lines.append("计费方式：限时福利按次 0.00 USD/次")

        if free_groups:
            fg_names = "、".join(g["name"] for g in free_groups[:2])
            lines.append(f"公益体验：{fg_names}（0 USD/次）")

        target_groups = paid_groups or free_groups
        if paid_groups:
            grp_summaries: list[str] = []
            for g in paid_groups[:3]:
                tag = f"{g['name']}（{g['rate']:g}x"
                if g["peak_enabled"] and g["peak_start"] and g["peak_end"]:
                    peak_state = "高峰中" if g["peak_now"] else "非高峰"
                    tag += f"，高峰 {g['peak_start']}-{g['peak_end']} {g['peak_mult']:g}x/{peak_state}"
                if g["personal_rate"] is not None:
                    tag += f"，专属 {g['personal_rate']:g}x"
                tag += "）"
                grp_summaries.append(tag)
            if len(paid_groups) > 3:
                grp_summaries.append(f"等共 {len(paid_groups)} 个付费分组")
            lines.append("付费分组：" + "；".join(grp_summaries))

            best = paid_groups[0]
            eff = best["personal_rate"] if best["personal_rate"] is not None else best["eff_rate"]
            if has_tok:
                in_1m = as_float(base_pricing.get("input_price"), 0.0) * 1_000_000.0
                out_1m = as_float(base_pricing.get("output_price"), 0.0) * 1_000_000.0
                label_prefix = "专属最低折后" if best["personal_rate"] is not None else "最低折后"
                lines.append(
                    f"{label_prefix}：输入 {format_usd_precise(in_1m * eff)}/1M | 输出 {format_usd_precise(out_1m * eff)}/1M（按「{best['name']}」{eff:g}x）"
                )
            elif per_req > 0:
                lines.append(
                    f"最低折后：{format_usd_precise(per_req * eff)}/次（按「{best['name']}」{eff:g}x）"
                )
        elif not free_groups and target_groups:
            lines.append("可用分组：" + "、".join(g["name"] for g in target_groups[:3]))

        out.append((info["score"], m_name.lower(), "\n".join(lines)))
    return out


def _describe_newapi_price(item: dict[str, Any], group_ratio: dict[str, Any], vendor_map: dict[int, str]) -> str:
    m_name = str(item.get("model_name") or "").strip()
    vendor_id = item.get("vendor_id")
    vendor_name = vendor_map.get(int(vendor_id), "") if isinstance(vendor_id, int) else ""
    lines = [f"🌊 站点B | 🤖 {m_name}" + (f"（{vendor_name}）" if vendor_name else "")]

    quota_type = int(item.get("quota_type") or 0)
    billing_mode = str(item.get("billing_mode") or "").strip().lower()
    billing_expr = str(item.get("billing_expr") or "").strip()

    parsed_expr = False
    if billing_mode == "tiered_expr" and billing_expr:
        fixed_match = _FIXED_EXPR_RE.search(billing_expr)
        tier_matches = _TIER_EXPR_RE.findall(billing_expr)
        if fixed_match:
            val = as_float(fixed_match.group(1), 0.0)
            lines.append(f"计费方式：按次计费 {format_usd_precise(val)}/次")
            parsed_expr = True
        elif tier_matches:
            tier_strs: list[str] = []
            for label, body in tier_matches[:2]:
                vars_map = {k: as_float(v) for k, v in _VAR_MULT_RE.findall(body)}
                parts: list[str] = []
                if "p" in vars_map:
                    parts.append(f"输入 {format_usd_precise(vars_map['p'])}/1M")
                if "c" in vars_map:
                    parts.append(f"输出 {format_usd_precise(vars_map['c'])}/1M")
                if "cr" in vars_map:
                    parts.append(f"缓存读 {format_usd_precise(vars_map['cr'])}/1M")
                if "cc" in vars_map:
                    parts.append(f"缓存写 {format_usd_precise(vars_map['cc'])}/1M")
                if parts:
                    tier_strs.append(f"{label}: " + " / ".join(parts))
            if tier_strs:
                lines.append("阶梯基准（1x）：" + "；".join(tier_strs))
                parsed_expr = True

    if not parsed_expr:
        if quota_type == 1:
            per_call = as_float(item.get("model_price"), 0.0)
            lines.append(f"计费方式：按次计费 {format_usd_precise(per_call)}/次")
        else:
            model_ratio = as_float(item.get("model_ratio"), 0.0)
            comp_ratio = as_float(item.get("completion_ratio"), 1.0)
            in_1m = model_ratio * 2.0
            out_1m = in_1m * comp_ratio
            lines.append(
                f"基准费率（1x）：输入 {format_usd_precise(in_1m)}/1M | 输出 {format_usd_precise(out_1m)}/1M（倍率 {model_ratio:g}，补全 {comp_ratio:g}x）"
            )

    enable_groups = item.get("enable_groups")
    if isinstance(enable_groups, list) and enable_groups:
        grp_strs: list[str] = []
        for g_name in enable_groups[:5]:
            g_str = str(g_name).strip()
            if not g_str:
                continue
            mult = group_ratio.get(g_str)
            if mult is not None:
                grp_strs.append(f"{g_str}({as_float(mult, 1.0):g}x)")
            else:
                grp_strs.append(g_str)
        if len(enable_groups) > 5:
            grp_strs.append(f"等共 {len(enable_groups)} 组")
        if grp_strs:
            lines.append("支持分组：" + "、".join(grp_strs))

    return "\n".join(lines)


def _extract_newapi_model_names(payload: Any) -> list[str]:
    raw_items = payload.get("data") if isinstance(payload, dict) else None
    if raw_items is None and isinstance(payload, dict):
        raw_items = payload.get("models") or payload.get("items") or []
    models: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        text = str(val or "").strip()
        if text and text not in seen:
            seen.add(text)
            models.append(text)

    if isinstance(raw_items, dict):
        for k, v in raw_items.items():
            if isinstance(v, list):
                for item in v:
                    _add(item)
            else:
                _add(k)
    elif isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, str):
                _add(entry)
            elif isinstance(entry, dict):
                _add(entry.get("id") or entry.get("name"))
    return models


def _format_newapi_price_blocks(
    pricing_payload: dict[str, Any],
    raw_models_payload: dict[str, Any] | None,
    query: str,
) -> list[tuple[int, str, str]]:
    items = pricing_payload.get("data") if isinstance(pricing_payload, dict) else None
    group_ratio = pricing_payload.get("group_ratio") if isinstance(pricing_payload.get("group_ratio"), dict) else {}
    vendors_raw = pricing_payload.get("vendors") if isinstance(pricing_payload.get("vendors"), list) else []
    vendor_map = {
        int(v["id"]): str(v.get("name") or "")
        for v in vendors_raw
        if isinstance(v, dict) and isinstance(v.get("id"), int)
    }

    out: list[tuple[int, str, str]] = []
    seen_models: set[str] = set()
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            m_name = str(item.get("model_name") or "").strip()
            if not m_name:
                continue
            seen_models.add(m_name.lower())
            score = _match_score(m_name, query)
            if score <= 0:
                continue
            out.append((score, m_name.lower(), _describe_newapi_price(item, group_ratio, vendor_map)))

    if raw_models_payload is not None:
        for m_name in _extract_newapi_model_names(raw_models_payload):
            if m_name.lower() in seen_models:
                continue
            score = _match_score(m_name, query)
            if score <= 0:
                continue
            # Slightly lower than explicit pricing card scores unless exact match
            out.append(
                (
                    max(1, score - 5),
                    m_name.lower(),
            f"🌊 站点B | 🤖 {m_name}\n计费方式：已上线可用（按所选渠道分组默认费率实时计费）",
                )
            )
    return out


@dataclass(frozen=True)
class FollowUpState:
    kind: str  # "price" | "channels" | "models"
    query: str
    site_filter: str
    page: int
    updated_at: float


class SiteQueryService:
    """Dual-site cached query service for site A (Sub2API) and site B (New API)."""

    def __init__(
        self,
        *,
        sub2_client_getter: Callable[[], Any],
        newapi_client_getter: Callable[[], Any],
        cache: AsyncResourceCache | None = None,
        clock: Callable[[], float] = time.monotonic,
        followup_ttl: float = FOLLOWUP_TTL_SECONDS,
    ) -> None:
        self._get_sub2 = sub2_client_getter
        self._get_newapi = newapi_client_getter
        self._cache = cache or AsyncResourceCache(clock=clock)
        self._clock = clock
        self._followup_ttl = float(followup_ttl)
        self._followups: dict[str, FollowUpState] = {}

    def _save_followup(self, actor_key: str, *, kind: str, query: str, site_filter: str, page: int) -> None:
        if not actor_key:
            return
        self._followups[actor_key] = FollowUpState(
            kind=kind,
            query=query,
            site_filter=site_filter,
            page=max(1, int(page)),
            updated_at=self._clock(),
        )

    def _get_followup(self, actor_key: str) -> FollowUpState | None:
        if not actor_key:
            return None
        state = self._followups.get(actor_key)
        if state is None:
            return None
        if (self._clock() - state.updated_at) > self._followup_ttl:
            self._followups.pop(actor_key, None)
            return None
        return state

    async def _fetch_sub2_plaza(self, sub2: Any, *, force_refresh: bool) -> CacheFetchResult:
        return await self._cache.get_or_fetch(
            "sub2:model_plaza",
            sub2.get_model_plaza,
            ttl_seconds=60.0,
            force_refresh=force_refresh,
        )

    async def _fetch_newapi_pricing(self, newapi: Any, *, force_refresh: bool) -> CacheFetchResult:
        return await self._cache.get_or_fetch(
            "newapi:pricing",
            newapi.get_pricing,
            ttl_seconds=60.0,
            force_refresh=force_refresh,
        )

    async def _fetch_newapi_models(self, newapi: Any, *, force_refresh: bool) -> CacheFetchResult:
        async def _fetch():
            fn = getattr(newapi, "get_raw_models", None)
            if callable(fn):
                return await fn()
            return {"data": await newapi.list_models()}

        return await self._cache.get_or_fetch(
            "newapi:raw_models",
            _fetch,
            ttl_seconds=120.0,
            force_refresh=force_refresh,
        )

    async def query_model_price(
        self,
        actor_key: str,
        query: str,
        *,
        page: int = 1,
        site_filter: str = "all",
        force_refresh: bool = False,
        user_group_rates: dict[str, float] | None = None,
    ) -> str:
        clean_q = str(query or "").strip()
        if not clean_q:
            return "请在「价格」后提供模型名称，例如：价格 gpt-5 或 价格 claude"
        norm_site = resolve_site_alias(site_filter) or "all"
        sub2 = self._get_sub2() if norm_site in {"all", SITE_FUHUAYUN} else None
        newapi = self._get_newapi() if norm_site in {"all", SITE_HAINA} else None

        coros: list[tuple[str, Any]] = []
        if sub2 is not None:
            coros.append(("sub2_plaza", self._fetch_sub2_plaza(sub2, force_refresh=force_refresh)))
        if newapi is not None:
            coros.append(("newapi_pricing", self._fetch_newapi_pricing(newapi, force_refresh=force_refresh)))
            coros.append(("newapi_models", self._fetch_newapi_models(newapi, force_refresh=force_refresh)))
        if not coros:
            return "当前未配置可用的站点查询客户端。"

        raw_results = await asyncio.gather(*(c[1] for c in coros), return_exceptions=True)
        res_map = {tag: res for (tag, _), res in zip(coros, raw_results)}

        scored_blocks: list[tuple[int, str, str]] = []
        warnings: list[str] = []
        cache_hits: list[CacheFetchResult] = []

        if "sub2_plaza" in res_map:
            r = res_map["sub2_plaza"]
            if isinstance(r, BaseException):
                warnings.append("⚠️ 站点A价格拉取失败，已跳过该站")
            else:
                cache_hits.append(r)
                scored_blocks.extend(
                    _format_sub2_price_blocks(r.value, clean_q, user_group_rates=user_group_rates)
                )

        if "newapi_pricing" in res_map:
            rp = res_map["newapi_pricing"]
            rm = res_map.get("newapi_models")
            if isinstance(rp, BaseException) and isinstance(rm, BaseException):
                warnings.append("⚠️ 站点B价格拉取失败，已跳过该站")
            else:
                p_payload = {} if isinstance(rp, BaseException) else rp.value
                m_payload = None if isinstance(rm, BaseException) or rm is None else rm.value
                if not isinstance(rp, BaseException):
                    cache_hits.append(rp)
                if rm is not None and not isinstance(rm, BaseException):
                    cache_hits.append(rm)
                scored_blocks.extend(_format_newapi_price_blocks(p_payload, m_payload, clean_q))

        scored_blocks.sort(key=lambda item: (-item[0], item[1], item[2]))
        blocks = [item[2] for item in scored_blocks]
        self._save_followup(actor_key, kind="price", query=clean_q, site_filter=norm_site, page=page)
        header = f"💰 模型价格查询：{clean_q}"
        stale = _stale_note(cache_hits)
        if stale:
            warnings.append(stale)
        if warnings:
            header += "\n" + "\n".join(warnings)
        return _paginate_blocks(blocks, page=page, header=header, command_hint=f"价格 {clean_q}")

    async def query_available_models(
        self,
        actor_key: str,
        query: str = "",
        *,
        page: int = 1,
        site_filter: str = "all",
        force_refresh: bool = False,
    ) -> str:
        norm_site = resolve_site_alias(site_filter) or "all"
        sub2 = self._get_sub2() if norm_site in {"all", SITE_FUHUAYUN} else None
        newapi = self._get_newapi() if norm_site in {"all", SITE_HAINA} else None
        clean_q = str(query or "").strip()

        coros: list[tuple[str, Any]] = []
        if sub2 is not None:
            coros.append(("sub2_plaza", self._fetch_sub2_plaza(sub2, force_refresh=force_refresh)))
        if newapi is not None:
            coros.append(("newapi_models", self._fetch_newapi_models(newapi, force_refresh=force_refresh)))
            coros.append(("newapi_pricing", self._fetch_newapi_pricing(newapi, force_refresh=force_refresh)))
        if not coros:
            return "当前未配置可用站点。"

        raw = await asyncio.gather(*(c[1] for c in coros), return_exceptions=True)
        res_map = {tag: res for (tag, _), res in zip(coros, raw)}

        model_sites: dict[str, set[str]] = {}
        display_names: dict[str, str] = {}
        cache_hits: list[CacheFetchResult] = []
        warnings: list[str] = []

        if "sub2_plaza" in res_map:
            r = res_map["sub2_plaza"]
            if isinstance(r, BaseException):
                warnings.append("⚠️ 站点A模型列表拉取失败")
            else:
                cache_hits.append(r)
                groups = (r.value.get("data") or {}).get("groups") or []
                for g in groups:
                    for item in (g.get("models") or []) if isinstance(g, dict) else []:
                        name = item.strip() if isinstance(item, str) else str((item or {}).get("name") or (item or {}).get("id") or "").strip()
                        if name:
                            low = name.lower()
                            display_names.setdefault(low, name)
            model_sites.setdefault(low, set()).add("站点A")

        if "newapi_models" in res_map or "newapi_pricing" in res_map:
            rm = res_map.get("newapi_models")
            rp = res_map.get("newapi_pricing")
            if isinstance(rm, BaseException) and isinstance(rp, BaseException):
                warnings.append("⚠️ 站点B模型列表拉取失败")
            else:
                if rm is not None and not isinstance(rm, BaseException):
                    cache_hits.append(rm)
                    for name in _extract_newapi_model_names(rm.value):
                        low = name.lower()
                        display_names.setdefault(low, name)
                    model_sites.setdefault(low, set()).add("站点B")
                if rp is not None and not isinstance(rp, BaseException):
                    cache_hits.append(rp)
                    for item in rp.value.get("data") or []:
                        if isinstance(item, dict):
                            name = str(item.get("model_name") or "").strip()
                            if name:
                                low = name.lower()
                                display_names.setdefault(low, name)
                model_sites.setdefault(low, set()).add("站点B")

        matched: list[tuple[int, str, str]] = []
        for low, name in display_names.items():
            score = _match_score(name, clean_q) if clean_q else 10
            if score <= 0:
                continue
            sites = model_sites.get(low, set())
            badge = "🌐+🌊 双站" if len(sites) == 2 else ("🌐 站点A" if "站点A" in sites else "🌊 站点B")
            matched.append((score, low, f"  • {name}  [{badge}]"))

        matched.sort(key=lambda x: (-x[0], x[1]))
        blocks = [m[2] for m in matched]
        self._save_followup(actor_key, kind="models", query=clean_q, site_filter=norm_site, page=page)
        title = f"🤖 可用模型目录{f'（搜索：{clean_q}）' if clean_q else ''}"
        stale = _stale_note(cache_hits)
        if stale:
            warnings.append(stale)
        if warnings:
            title += "\n" + "\n".join(warnings)
        hint = f"模型 {clean_q}".strip() if clean_q else "模型"
        return _paginate_blocks(blocks, page=page, header=title, command_hint=hint, page_size=MODEL_LIST_PAGE_SIZE)

    async def query_channel_status(
        self,
        actor_key: str,
        *,
        page: int = 1,
        site_filter: str = "all",
        force_refresh: bool = False,
    ) -> str:
        norm_site = resolve_site_alias(site_filter) or "all"
        sub2 = self._get_sub2() if norm_site in {"all", SITE_FUHUAYUN} else None
        newapi = self._get_newapi() if norm_site in {"all", SITE_HAINA} else None

        blocks: list[str] = []
        warnings: list[str] = []
        cache_hits: list[CacheFetchResult] = []

        async def _fetch_sub2_bundle():
            return await asyncio.gather(
                sub2.get_dashboard_stats(),
                sub2.get_ops_overview(),
                sub2.get_ops_latency(),
                return_exceptions=True,
            )

        coros: list[tuple[str, Any]] = []
        if sub2 is not None:
            coros.append(
                (
                    "sub2",
                    self._cache.get_or_fetch(
                        "sub2:ops_bundle",
                        _fetch_sub2_bundle,
                        ttl_seconds=20.0,
                        force_refresh=force_refresh,
                    ),
                )
            )
        if newapi is not None:
            coros.append(
                (
                    "newapi",
                    self._cache.get_or_fetch(
                        "newapi:channels",
                        lambda: newapi.list_channels(page=0, page_size=100),
                        ttl_seconds=20.0,
                        force_refresh=force_refresh,
                    ),
                )
            )

        results = await asyncio.gather(*(c[1] for c in coros), return_exceptions=True)
        res_map = {tag: res for (tag, _), res in zip(coros, results)}

        if "sub2" in res_map:
            rs = res_map["sub2"]
            if isinstance(rs, BaseException):
                warnings.append("⚠️ 站点A监控状态拉取失败")
            else:
                cache_hits.append(rs)
                sub2_stats, sub2_ops, sub2_lat = rs.value
                if isinstance(sub2_stats, BaseException) and isinstance(sub2_ops, BaseException):
                    warnings.append("⚠️ 站点A监控状态拉取失败")
                else:
                    st_data = (
                        sub2_stats.get("data")
                        if isinstance(sub2_stats, dict) and isinstance(sub2_stats.get("data"), dict)
                        else (sub2_stats if isinstance(sub2_stats, dict) else {})
                    )
                    ops_data = (
                        sub2_ops.get("data")
                        if isinstance(sub2_ops, dict) and isinstance(sub2_ops.get("data"), dict)
                        else (sub2_ops if isinstance(sub2_ops, dict) else {})
                    )
                    lat_data = (
                        sub2_lat.get("data")
                        if isinstance(sub2_lat, dict) and isinstance(sub2_lat.get("data"), dict)
                        else (sub2_lat if isinstance(sub2_lat, dict) else {})
                    )
                    normal = int(st_data.get("normal_accounts") or 0)
                    err_cnt = int(st_data.get("error_accounts") or 0)
                    over_cnt = int(st_data.get("overload_accounts") or 0)
                    rl_cnt = int(st_data.get("ratelimit_accounts") or 0)
                    health_score = ops_data.get("health_score", "-")
                    sys_m = ops_data.get("system_metrics") if isinstance(ops_data.get("system_metrics"), dict) else {}
                    db_txt = "✅" if sys_m.get("db_ok", True) else "❌"
                    redis_txt = "✅" if sys_m.get("redis_ok", True) else "❌"
                    rpm = st_data.get("rpm", "-")
                    today_req = st_data.get("today_requests", "-")
                    avg_dur = format_duration_ms(st_data.get("average_duration_ms"))
                    total_lat = lat_data.get("total_requests", "-")
                    status_icon = "✅" if err_cnt == 0 else "⚠️"
                    blocks.append(
                        "\n".join(
                            [
                                f"{status_icon} 站点A | 上游调度总览",
                                f"健康评分：{health_score} | DB {db_txt} Redis {redis_txt} | RPM：{rpm} | 今日请求：{today_req}",
                                f"账号池：正常 {normal} / 异常 {err_cnt} / 过载 {over_cnt} / 限流 {rl_cnt}",
                                f"平均响应：{avg_dur}（近1小时样本 {total_lat} 次）",
                            ]
                        )
                    )

        if "newapi" in res_map:
            rn = res_map["newapi"]
            if isinstance(rn, BaseException):
                warnings.append("⚠️ 站点B渠道列表拉取失败")
            else:
                cache_hits.append(rn)
                ch_resp = rn.value
                data = ch_resp.get("data") if isinstance(ch_resp.get("data"), dict) else ch_resp
                items = data.get("items") if isinstance(data, dict) else None
                if isinstance(items, list):
                    enabled_list = [c for c in items if isinstance(c, dict) and int(c.get("status") or 0) == 1]
                    disabled_list = [c for c in items if isinstance(c, dict) and int(c.get("status") or 0) != 1]
                    blocks.append(
                        f"🌊 站点B | 渠道总览\n共 {len(items)} 个渠道：✅ 启用 {len(enabled_list)} 个 | ⛔ 禁用 {len(disabled_list)} 个"
                    )
                    for ch in sorted(items, key=lambda x: (int(x.get("status") or 99), str(x.get("name") or ""))):
                        if not isinstance(ch, dict):
                            continue
                        st = int(ch.get("status") or 0)
                        st_label = "✅ 启用" if st == 1 else ("⛔ 手动禁用" if st == 2 else "⚠️ 自动禁用")
                        name = sanitize_wechat_text(str(ch.get("name") or f"渠道#{ch.get('id', '?')}"))
                        grp = sanitize_wechat_text(str(ch.get("group") or "default"))
                        rt_ms = int(ch.get("response_time") or 0)
                        rt_txt = format_duration_ms(rt_ms) if rt_ms > 0 else "未测"
                        blocks.append(
                            f"🌊 站点B | {name}\n状态：{st_label} | 分组：{grp} | 测速：{rt_txt}"
                        )

        self._save_followup(actor_key, kind="channels", query="", site_filter=norm_site, page=page)
        header = "📡 双站渠道运行状态"
        stale = _stale_note(cache_hits)
        if stale:
            warnings.append(stale)
        if warnings:
            header += "\n" + "\n".join(warnings)
        return _paginate_blocks(blocks, page=page, header=header, command_hint="渠道状态")

    async def query_today_ranking(
        self,
        *,
        site_filter: str = "all",
        limit: int = 10,
        force_refresh: bool = False,
    ) -> str:
        norm_site = resolve_site_alias(site_filter) or "all"
        sub2 = self._get_sub2() if norm_site in {"all", SITE_FUHUAYUN} else None
        newapi = self._get_newapi() if norm_site in {"all", SITE_HAINA} else None
        today = beijing_today_str()
        sections: list[str] = [f"🏆 今日排行榜（{today}）"]
        medals = ("🥇", "🥈", "🥉")
        cache_hits: list[CacheFetchResult] = []

        coros: list[tuple[str, Any]] = []
        if sub2 is not None:
            coros.append(
                (
                    "sub2",
                    self._cache.get_or_fetch(
                        f"sub2:ranking:{today}:{limit}",
                        lambda: sub2.get_users_ranking(
                            start_date=today,
                            end_date=today,
                            limit=limit,
                            timezone_name="Asia/Shanghai",
                        ),
                        ttl_seconds=30.0,
                        force_refresh=force_refresh,
                    ),
                )
            )
        if newapi is not None:
            async def _fetch_newapi_rank():
                return await asyncio.gather(
                    newapi.get_rankings_users(period="today", sort="tokens", limit=limit),
                    newapi.get_rankings_users(period="today", sort="quota", limit=limit),
                    newapi.get_quota_per_unit(),
                    return_exceptions=True,
                )

            coros.append(
                (
                    "newapi",
                    self._cache.get_or_fetch(
                        f"newapi:ranking:{today}:{limit}",
                        _fetch_newapi_rank,
                        ttl_seconds=30.0,
                        force_refresh=force_refresh,
                    ),
                )
            )

        raw = await asyncio.gather(*(c[1] for c in coros), return_exceptions=True)
        res_map = {tag: res for (tag, _), res in zip(coros, raw)}

        if "sub2" in res_map:
            rs = res_map["sub2"]
            sections.extend(["", "🌐 站点A消费榜 Top 10"])
            if isinstance(rs, BaseException):
                sections.append("暂不可用")
            else:
                cache_hits.append(rs)
                resp = rs.value
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                ranking = data.get("ranking") if isinstance(data, dict) else []
                if not ranking:
                    sections.append("今日暂无用量数据。")
                else:
                    for idx, row in enumerate(ranking[:limit], start=1):
                        if not isinstance(row, dict):
                            continue
                        prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
                        ident = mask_email(row.get("email") or row.get("username") or f"用户{row.get('user_id', '')}")
                        tokens = format_tokens(row.get("tokens"))
                        cost = format_usd(row.get("actual_cost"))
                        reqs = int(row.get("requests") or 0)
                        sections.append(f"{prefix} {ident}  {cost} | {tokens} ({reqs}次)")

        if "newapi" in res_map:
            rn = res_map["newapi"]
            if isinstance(rn, BaseException):
                sections.extend(["", "🌊 站点B排行榜暂不可用"])
            else:
                cache_hits.append(rn)
                tok_resp, quota_resp, qpu_res = rn.value
                quota_per_unit = int(qpu_res) if not isinstance(qpu_res, BaseException) else 500_000
                if not isinstance(tok_resp, BaseException):
                    users = ((tok_resp.get("data") or {}).get("users") or []) if isinstance(tok_resp, dict) else []
                    sections.extend(["", "🌊 站点B Token 榜 Top 10"])
                    if not users:
                        sections.append("今日暂无 Token 排行数据。")
                    else:
                        for idx, row in enumerate(users[:limit], start=1):
                            if not isinstance(row, dict):
                                continue
                            prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
                            raw_name = str(row.get("display_name") or row.get("username") or f"用户{row.get('user_id', '')}").strip()
                            label = mask_email(raw_name) if "@" in raw_name else sanitize_wechat_text(raw_name)
                            tokens = format_tokens(row.get("total_tokens"))
                            calls = int(row.get("call_count") or 0)
                            sections.append(f"{prefix} {label}  {tokens} ({calls}次)")
                if not isinstance(quota_resp, BaseException):
                    q_users = ((quota_resp.get("data") or {}).get("users") or []) if isinstance(quota_resp, dict) else []
                    if q_users and "total_quota" in q_users[0]:
                        sections.extend(["", "🌊 站点B消费榜 Top 10"])
                        for idx, row in enumerate(q_users[:limit], start=1):
                            if not isinstance(row, dict):
                                continue
                            prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
                            raw_name = str(row.get("display_name") or row.get("username") or f"用户{row.get('user_id', '')}").strip()
                            label = mask_email(raw_name) if "@" in raw_name else sanitize_wechat_text(raw_name)
                            usd = as_float(row.get("total_quota"), 0.0) / float(quota_per_unit)
                            sections.append(f"{prefix} {label}  {format_usd(usd)}")

        stale = _stale_note(cache_hits)
        if stale:
            sections.extend(["", stale])
        sections.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(sections)

    async def query_hot_models(
        self,
        *,
        site_filter: str = "all",
        limit: int = 10,
        force_refresh: bool = False,
    ) -> str:
        norm_site = resolve_site_alias(site_filter) or "all"
        sub2 = self._get_sub2() if norm_site in {"all", SITE_FUHUAYUN} else None
        newapi = self._get_newapi() if norm_site in {"all", SITE_HAINA} else None
        today = beijing_today_str()
        medals = ("🥇", "🥈", "🥉")
        sections: list[str] = [f"🔥 今日热门模型排行（{today}）"]

        coros: list[tuple[str, Any]] = []
        if sub2 is not None and hasattr(sub2, "get_dashboard_models"):
            coros.append(
                (
                    "sub2",
                    self._cache.get_or_fetch(
                        f"sub2:hot_models:{today}",
                        lambda: sub2.get_dashboard_models(
                            start_date=today,
                            end_date=today,
                            timezone_name="Asia/Shanghai",
                        ),
                        ttl_seconds=30.0,
                        force_refresh=force_refresh,
                    ),
                )
            )
        if newapi is not None and hasattr(newapi, "get_rankings_models"):
            async def _fetch_na_m():
                return await asyncio.gather(
                    newapi.get_rankings_models(period="today", limit=limit),
                    newapi.get_quota_per_unit(),
                    return_exceptions=True,
                )

            coros.append(
                (
                    "newapi",
                    self._cache.get_or_fetch(
                        f"newapi:hot_models:{today}:{limit}",
                        _fetch_na_m,
                        ttl_seconds=30.0,
                        force_refresh=force_refresh,
                    ),
                )
            )

        raw = await asyncio.gather(*(c[1] for c in coros), return_exceptions=True)
        res_map = {tag: res for (tag, _), res in zip(coros, raw)}

        if "sub2" in res_map:
            rs = res_map["sub2"]
            sections.extend(["", "🌐 站点A热门模型 Top 10"])
            if isinstance(rs, BaseException):
                sections.append("暂不可用")
            else:
                models = ((rs.value.get("data") or {}).get("models") or []) if isinstance(rs.value, dict) else []
                if not models:
                    sections.append("今日暂无模型统计数据。")
                else:
                    for idx, m in enumerate(models[:limit], start=1):
                        prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
                        name = str(m.get("model") or "未知")
                        reqs = int(m.get("requests") or 0)
                        toks = format_tokens(m.get("total_tokens"))
                        cost = format_usd(m.get("actual_cost"))
                        sections.append(f"{prefix} {name}  {reqs}次 | {toks} | {cost}")

        if "newapi" in res_map:
            rn = res_map["newapi"]
            sections.extend(["", "🌊 站点B热门模型 Top 10"])
            if isinstance(rn, BaseException):
                sections.append("暂不可用")
            else:
                m_resp, qpu_res = rn.value
                qpu = int(qpu_res) if not isinstance(qpu_res, BaseException) else 500_000
                if isinstance(m_resp, BaseException):
                    sections.append("暂不可用")
                else:
                    models = ((m_resp.get("data") or {}).get("models") or []) if isinstance(m_resp, dict) else []
                    if not models:
                        sections.append("今日暂无模型排行数据。")
                    else:
                        for idx, m in enumerate(models[:limit], start=1):
                            prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
                            name = str(m.get("model_name") or "未知")
                            calls = int(m.get("call_count") or 0)
                            toks = format_tokens(m.get("total_tokens"))
                            usd = as_float(m.get("total_quota"), 0.0) / float(qpu)
                            sections.append(f"{prefix} {name}  {calls}次 | {toks} | {format_usd(usd)}")

        sections.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(sections)

    async def query_announcements(
        self,
        *,
        site_filter: str = "all",
        force_refresh: bool = False,
    ) -> str:
        norm_site = resolve_site_alias(site_filter) or "all"
        sub2 = self._get_sub2() if norm_site in {"all", SITE_FUHUAYUN} else None
        newapi = self._get_newapi() if norm_site in {"all", SITE_HAINA} else None
        sections: list[str] = ["📢 双站最新公告"]

        coros: list[tuple[str, Any]] = []
        if sub2 is not None and hasattr(sub2, "list_announcements"):
            coros.append(
                (
                    "sub2",
                    self._cache.get_or_fetch(
                        "sub2:announcements",
                        lambda: sub2.list_announcements(page=1, page_size=5),
                        ttl_seconds=60.0,
                        force_refresh=force_refresh,
                    ),
                )
            )
        if newapi is not None and hasattr(newapi, "get_notice"):
            coros.append(
                (
                    "newapi",
                    self._cache.get_or_fetch(
                        "newapi:notice",
                        newapi.get_notice,
                        ttl_seconds=60.0,
                        force_refresh=force_refresh,
                    ),
                )
            )

        raw = await asyncio.gather(*(c[1] for c in coros), return_exceptions=True)
        res_map = {tag: res for (tag, _), res in zip(coros, raw)}

        if "sub2" in res_map:
            rs = res_map["sub2"]
            sections.extend(["", "🌐 站点A公告"])
            if isinstance(rs, BaseException):
                sections.append("暂不可用")
            else:
                items = ((rs.value.get("data") or {}).get("items") or []) if isinstance(rs.value, dict) else []
                active = [a for a in items if isinstance(a, dict) and str(a.get("status") or "active") == "active"]
                if not active:
                    sections.append("暂无生效中公告。")
                else:
                    for a in active[:3]:
                        title = sanitize_wechat_text(str(a.get("title") or "公告"))
                        body = sanitize_wechat_text(_HTML_TAG_RE.sub("", str(a.get("content") or "")))
                        sections.append(f"• {title}\n  {body[:240]}")

        if "newapi" in res_map:
            rn = res_map["newapi"]
            sections.extend(["", "🌊 站点B公告"])
            if isinstance(rn, BaseException):
                sections.append("暂不可用")
            else:
                raw_notice = str(rn.value.get("data") or "").strip() if isinstance(rn.value, dict) else ""
                cleaned = sanitize_wechat_text(_HTML_TAG_RE.sub("", raw_notice))
                if not cleaned:
                    sections.append("暂无公告。")
                else:
                    sections.append(cleaned[:500])

        sections.extend(["", f"🕒 {beijing_timestamp_str()}"])
        return "\n".join(sections)

    async def handle_followup(
        self,
        actor_key: str,
        text: str,
        *,
        user_group_rates: dict[str, float] | None = None,
    ) -> str | None:
        raw = str(text or "").strip()
        if not raw:
            return None
        state = self._get_followup(actor_key)
        if state is None:
            return None

        target_page: int | None = None
        new_query: str | None = None
        force_refresh = False

        if raw in {"下一页", "下页"}:
            target_page = state.page + 1
        elif raw in {"上一页", "上页"}:
            target_page = max(1, state.page - 1)
        elif raw in {"再查一次", "刷新", "重新查询"}:
            target_page = state.page
            force_refresh = True
        else:
            m_page = re.fullmatch(r"第\s*(\d+)\s*页", raw)
            if m_page:
                target_page = max(1, int(m_page.group(1)))
            else:
                m_switch = re.fullmatch(r"(?:换成|查下|改查)\s+(.+)", raw)
                if m_switch and state.kind in {"price", "models"}:
                    new_query = m_switch.group(1).strip()
                    target_page = 1

        if target_page is None:
            return None
        if state.kind == "price":
            return await self.query_model_price(
                actor_key,
                new_query or state.query,
                page=target_page,
                site_filter=state.site_filter,
                force_refresh=force_refresh,
                user_group_rates=user_group_rates,
            )
        if state.kind == "channels":
            return await self.query_channel_status(
                actor_key,
                page=target_page,
                site_filter=state.site_filter,
                force_refresh=force_refresh,
            )
        if state.kind == "models":
            return await self.query_available_models(
                actor_key,
                new_query if new_query is not None else state.query,
                page=target_page,
                site_filter=state.site_filter,
                force_refresh=force_refresh,
            )
        return None
